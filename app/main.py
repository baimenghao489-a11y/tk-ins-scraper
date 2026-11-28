"""FastAPI 应用：任务调度、数据查询、媒体流、导出。

启动：python serve.py    （或 uvicorn app.main:app --port 8777）
"""
from __future__ import annotations

import asyncio
import csv
import io
import json
import logging
import os
import platform
import re
import shutil
import socket
import subprocess
import sys
import threading
import time
import zipfile
from pathlib import Path
from typing import Any
from urllib.parse import quote

from fastapi import FastAPI, File, Form, HTTPException, Query, Request, UploadFile
from fastapi.responses import (FileResponse, HTMLResponse, JSONResponse,
                               RedirectResponse, Response, StreamingResponse)
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT / "src") not in sys.path:
    sys.path.insert(0, str(ROOT / "src"))

from socialscrape.config import settings            # noqa: E402
from socialscrape.proxypool import pool             # noqa: E402

from . import auth, backup, media, reg_forward, store, worker   # noqa: E402

log = logging.getLogger("app")
STARTED_AT = time.time()

app = FastAPI(title="TK / IG 采集系统", version="2.8")
STATIC = Path(__file__).parent / "static"

# ------------------------------------------------------------------ 登录
# 8777 上全是写接口，而它必须监听 0.0.0.0 才能让局域网打开页面。
# 端口拆分解决的是「谁连得进来」，登录解决的是「连进来的人是谁」。
# 行数少是有意的：这段代码要在每台部署机上被信任，越简单越容易看明白。
_LOGIN_HTML = """<!DOCTYPE html><html lang="zh-CN"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1"><title>登录 · Scope</title>
<style>
:root{--bg:#0a0b10;--panel:#12141c;--line:#222736;--text:#e9edf6;--muted:#8b93a7;
--dim:#5f677b;--accent:#7c5cff;--err:#f87171}
*{box-sizing:border-box}
body{margin:0;min-height:100vh;display:grid;place-items:center;background:
radial-gradient(900px 500px at 70% -10%,rgba(124,92,255,.18),transparent 60%),var(--bg);
color:var(--text);font:13px/1.6 -apple-system,BlinkMacSystemFont,"Segoe UI","Microsoft YaHei",sans-serif}
.card{width:min(360px,92vw);background:var(--panel);border:1px solid var(--line);
border-radius:16px;padding:26px 24px;box-shadow:0 24px 60px -30px #000}
h1{margin:0 0 4px;font-size:16px;font-weight:600;letter-spacing:.3px}
.sub{color:var(--muted);font-size:12px;margin-bottom:18px}
label{display:block;font-size:12px;color:var(--muted);margin:12px 0 5px}
input{width:100%;padding:9px 11px;border-radius:9px;border:1px solid var(--line);
background:#0c0e15;color:var(--text);font-size:13px;font-family:inherit}
input:focus{outline:none;border-color:var(--accent)}
button{width:100%;margin-top:18px;padding:10px;border:none;border-radius:9px;
background:var(--accent);color:#fff;font-size:13px;font-weight:600;cursor:pointer}
button:hover{filter:brightness(1.08)}
.err{margin-top:12px;font-size:12px;color:var(--err)}
.tip{margin-top:16px;font-size:11.5px;color:var(--dim);line-height:1.7}
code{background:rgba(255,255,255,.06);padding:1px 5px;border-radius:5px;font-size:11px;
color:#b9b2ff}
</style></head><body><form class="card" method="post" action="/login">
<h1>Scope · 社媒采集系统</h1>
<div class="sub">管理端需要登录。采集节点走 8779，不受影响。</div>
<label for="u">用户名</label>
<input id="u" name="username" value="admin" autocomplete="username" autofocus>
<label for="p">密码</label>
<input id="p" name="password" type="password" autocomplete="current-password" required>
<input type="hidden" name="next" value="__NEXT__">
<button type="submit">登录</button>
__ERR__
<div class="tip">第一次启动时密码打印在控制台，也写在 <code>out/初始密码.txt</code>。<br>
忘了密码：关服务、删除 <code>out/auth.json</code>、重启会重新生成。</div>
</form></body></html>"""


def _login_html(nxt: str, err: str = "") -> str:
    import html as _html

    safe_next = _html.escape(nxt or "/", quote=True)
    errbox = f'<div class="err">{_html.escape(err)}</div>' if err else ""
    return _LOGIN_HTML.replace("__NEXT__", safe_next).replace("__ERR__", errbox)


# 公开路径：登录页本身、静态资源、健康检查。
# 健康检查必须公开——客户端和监控探的是「服务活着吗」，不该要密码；
# /api/health 里有节点数与队列数，但不含令牌与配置，泄露面可以接受。
_PUBLIC_PATHS = ("/login", "/health", "/api/health", "/favicon.ico")


def _cookie_secure() -> bool:
    """内网是 http，加 Secure 会导致 cookie 根本发不出去。要走 https 时置 AUTH_SECURE=1。"""
    return (os.getenv("AUTH_SECURE", "0") or "0").strip().lower() in ("1", "true", "on")


@app.middleware("http")
async def _auth_gate(request: Request, call_next):
    if not auth.enabled():
        return await call_next(request)
    path = request.url.path
    if path in _PUBLIC_PATHS or path.startswith("/static/"):
        return await call_next(request)
    # 旧版客户端的迁移通道：/api/node/* 在 8777 上只剩一个「请改成 8779」的 410。
    # 这些路由不读写任何数据，放行才能让还在用旧地址的采集机看懂该改什么；
    # 拦成 401 的话，运维只会看到「未登录」，反而查不到真正原因。
    if path.startswith("/api/node/"):
        return await call_next(request)
    if auth.check_session(request.cookies.get(auth.COOKIE, "")):
        return await call_next(request)
    if path.startswith("/api/"):
        # 前端统一按 401 处理：跳登录页并带回跳地址，而不是弹一个看不懂的红条
        return JSONResponse({"detail": "未登录或会话已过期"}, status_code=401)
    nxt = request.url.path + (("?" + request.url.query) if request.url.query else "")
    return RedirectResponse("/login?next=" + quote(nxt, safe=""), status_code=302)


@app.get("/login", response_class=HTMLResponse)
def login_page(nxt: str = Query("/", alias="next"), err: str = "") -> HTMLResponse:
    return HTMLResponse(_login_html(nxt, err))


@app.post("/login")
def login_submit(request: Request,
                 username: str = Form(""),
                 password: str = Form(""),
                 nxt: str = Form("/", alias="next")) -> RedirectResponse:
    """表单登录。成功下发 HttpOnly 签名 cookie，失败回登录页并说明原因。

    SameSite=Lax：跨站表单 POST 不会带 cookie，等于顺手挡掉了 CSRF；
    顶层 GET 导航仍会带，所以点链接进页面不用重新登录。
    """
    nxt = nxt or "/"
    if not nxt.startswith("/") or nxt.startswith("//"):
        nxt = "/"           # 防开放重定向：只跳本站路径
    if (username or "").strip() not in ("", "admin"):
        return RedirectResponse("/login?err=" + quote("用户名是 admin") +
                                "&next=" + quote(nxt, safe=""), status_code=303)
    if not auth.verify(password):
        return RedirectResponse("/login?err=" + quote("密码不对") +
                                "&next=" + quote(nxt, safe=""), status_code=303)
    resp = RedirectResponse(nxt, status_code=303)
    resp.set_cookie(auth.COOKIE, auth.make_session(), max_age=auth.session_max_age(),
                    httponly=True, samesite="lax", secure=_cookie_secure(), path="/")
    log.info("管理端登录成功 来自 %s", request.client.host if request.client else "?")
    return resp


@app.get("/logout")
def logout() -> RedirectResponse:
    resp = RedirectResponse("/login", status_code=303)
    resp.delete_cookie(auth.COOKIE, path="/")
    return resp


@app.post("/api/auth/password")
def api_change_password(body: dict[str, Any]) -> dict[str, Any]:
    """改密码。改完旧会话自动失效（会话密钥一起换了），所以要重新登录。"""
    old = str(body.get("old") or "")
    new = str(body.get("new") or "")
    if not auth.verify(old):
        raise HTTPException(400, "原密码不对")
    try:
        auth.set_password(new)
    except ValueError as exc:
        raise HTTPException(400, str(exc)) from exc
    return {"ok": True, "relogin": True, "note": "密码已更新，请用新密码重新登录"}


@app.get("/api/auth/state")
def api_auth_state() -> dict[str, Any]:
    return auth.describe()


_BOOT_AUTH = auth.ensure() if auth.enabled() else {}
if _BOOT_AUTH.get("_initial_password"):
    _pw = _BOOT_AUTH["_initial_password"]
    print(f"\n  ⚠ 已生成管理端初始密码：{_pw}", flush=True)
    print("    同时写在 out/初始密码.txt，登录后可在「设置」页修改。\n", flush=True)
    log.warning("已生成管理端初始密码（见 out/初始密码.txt）")


store.init()
_imported = store.bootstrap_from_checkpoint()
_parts = media.cleanup_parts()                       # 清掉上次强杀留下的半截文件
# 外部采集模式下，别的节点手上的任务不能抢，只捡没人认领的（旧版本遗留 / 节点已经死了的）
_resumed = store.resume_interrupted_jobs(local_only=(worker.MODE == "external"))
worker.runner.start()
for _r in _resumed:
    worker.runner.submit(_r["id"])
    if _r.get("resumed"):
        store.add_log(_r["id"], f"服务重启，自动续跑：剩余 {_r['pending']}/{_r['total']} 个链接"
                               f"（已完成 {_r['finished']} 个）", "warn")
    elif worker.MODE == "embedded":
        store.add_log(_r["id"], f"服务重启，重新入队：剩余 {_r['pending']} 个链接")
if _parts or _resumed:
    log.warning("启动自愈：清理半截文件 %d 个，续跑任务 %d 个", _parts, len(_resumed))


def _node_reaper() -> None:
    """回收失联节点手上的任务。

    节点被 kill、机器重启、或断网太久，任务会停在 running；
    不回收的话页面上永远显示「运行中」，实际一行没动。
    独立采集模式下由 API 进程统一做，只由一个进程执行，不会互相打架。
    """
    while True:
        time.sleep(60)
        try:
            for r in store.requeue_dead_nodes(settings.node_lease_min):
                c = r.get("counts") or {}
                store.add_log(r["job"],
                              f"节点 {r.get('node') or '—'} 失联，{r.get('released', 0)} 个链接退回队列"
                              f"（整单 {c.get('done', 0)}/{c.get('total', 0)} 已完成）", "warn")
        except Exception:  # noqa: BLE001
            log.exception("回收失联节点任务失败")


if worker.MODE == "external":
    threading.Thread(target=_node_reaper, name="node-reaper", daemon=True).start()
else:
    # 单进程模式也注册一个「本机节点」，页面上的节点视图才有东西可看；
    # 否则用户会以为「节点列表空 = 采集没跑」。
    def _node_beater() -> None:
        import socket

        from . import agent_ui

        beats = 0
        while True:
            try:
                cur = worker.runner.current
                store.node_heartbeat(
                    settings.node_id,
                    status="running" if cur else "idle",
                    current_job=cur or "",
                    proxy=pool.current_label(),
                    host=socket.gethostname(), pid=os.getpid(),
                    os_name=f"{platform.system()} {platform.release()}",
                    version=app.version,
                    note="单进程模式（页面与采集同进程）")
                beats += 1
                # 本机页要的字段跟心跳不完全一样：队列是给守着这台机器的人
                # 判断「还要等多久」的，心跳里没有。顺手一起更新。
                agent_ui.set(status="running" if cur else "idle",
                             current_job=cur or "",
                             exit=pool.current_label(),
                             last_beat=time.time(), claimed=beats,
                             queue=store.queue_depth())
            except Exception:  # noqa: BLE001
                pass
            time.sleep(30)

    threading.Thread(target=_node_beater, name="node-beater", daemon=True).start()

    # 网络探针：心跳只能证明「进程活着」，证明不了「这条出口还能出网」。
    # 探针连续两次判定出口/目标站不可用，就把该出口放进冷却，worker 下一轮
    # 会自动换一条 —— 这是「机器活着但活干不了」唯一的自动恢复路径。
    def _node_prober() -> None:
        from . import agent_ui
        from . import probe as probe_mod

        every = max(float(os.getenv("PROBE_EVERY", "300") or 300), 60.0)
        # 失败之后不能还按常规间隔干等。断网十几秒又恢复是最常见的情况，若继续
        # 睡 5 分钟，本机页会红着好几分钟、而任务其实早就在正常下载了——用户看到的
        # 就是「网络恢复了，状态没刷新」。所以失败后先密集重测，稳定了再退回常规节奏。
        fast = max(float(os.getenv("PROBE_FAST", "30") or 30), 10.0)
        fast_tries = max(int(os.getenv("PROBE_FAST_TRIES", "6") or 6), 1)
        fails = 0
        while True:
            try:
                exit_url = pool.current()          # 本线程绑定一条；不影响 worker 线程
                res = probe_mod.probe(exit_url)
                saved = store.save_probe(settings.node_id, res)
                drift_txt = probe_mod.drift(saved["prev_ip"],
                                            (res.get("exit") or {}).get("ip") or "")
                agent_ui.set(probe=probe_mod.summary(res), probe_state=res["verdict"],
                             probe_note=res["note"], probe_age=time.time(),
                             probe_ttl=every * 2)
                fails = 0 if res["verdict"] == "ok" else fails + 1
                if res["verdict"] != "ok":
                    log.warning("网络探针 %s：%s", res["verdict"], res["note"])
                    st = store.probe_streak(settings.node_id, 2)
                    if st["fails"] >= 2 and exit_url:
                        label = pool.current_label()
                        pool.rotate(f"探针连续 {st['fails']} 次失败")
                        log.warning("出口 %s 连续 %d 次不可用，已冷却并切换", label, st["fails"])
                elif fails == 0 and drift_txt:
                    log.warning("%s（同一账号短时间跨地区最容易触发风控）", drift_txt)
            except Exception:  # noqa: BLE001
                log.exception("网络探针异常")
                fails += 1
            time.sleep(probe_mod.next_interval(fails, every, fast, fast_tries))

    threading.Thread(target=_node_prober, name="node-prober", daemon=True).start()

    # 单机模式没有 agent.py，本机页就没人起。可这台机器同样在采集，
    # 「跑到哪个链接、出口是什么、刚才报了什么错」一样需要有个地方看。
    # 端口用 AGENT_UI_PORT 覆盖，设 0 = 不起。
    def _start_agent_ui() -> None:
        from . import agent_ui, registry_cfg

        port = int(os.getenv("AGENT_UI_PORT", "8791") or 0)
        if port <= 0:
            return
        if not agent_ui.start(port):
            log.warning("本机状态页 %s 起不来（端口被占用？），不影响采集", port)
            return
        agent_ui.set(node=settings.node_id, server=registry_cfg.node_base(),
                     api=registry_cfg.node_base(), version=app.version,
                     status="idle", remote=False, exit=pool.current_label(),
                     queue=store.queue_depth(), started_at=time.time(),
                     note="单进程模式：页面与采集同进程")
        log.info("本机状态页 http://127.0.0.1:%s", port)

    threading.Thread(target=_start_agent_ui, name="agent-ui", daemon=True).start()


@app.exception_handler(Exception)
async def _unhandled(request: Request, exc: Exception) -> JSONResponse:
    """兜底：任何没接住的异常都要进日志文件，而不是只在控制台闪一下。"""
    log.exception("未处理异常 %s %s", request.method, request.url.path)
    return JSONResponse(status_code=500,
                        content={"detail": "服务内部错误", "error": f"{type(exc).__name__}: {exc}"[:300]})


# ------------------------------------------------------------------ 链接解析
_RE_TT = re.compile(r"(tiktok\.com|vm\.tiktok\.com|vt\.tiktok\.com)", re.I)
_RE_IG = re.compile(r"instagram\.com", re.I)


def detect_platform(url: str) -> str:
    if _RE_TT.search(url):
        return "tiktok"
    if _RE_IG.search(url):
        return "instagram"
    return ""


def parse_links(text: str, default_brand: str = "") -> list[dict[str, str]]:
    """一行一个链接；可选前缀 "品牌 | 链接"，也认 Tab / 逗号分隔。

    这样用户可以直接从表格里两列粘贴过来，不用手改格式。
    """
    out: list[dict[str, str]] = []
    seen: set[str] = set()
    for raw in (text or "").splitlines():
        line = raw.strip().strip("，,;；")
        if not line or line.startswith("#"):
            continue
        brand = default_brand.strip()
        url = line
        m = re.match(r"^(.{1,40}?)\s*[|,\t]\s*(https?://\S+)$", line)
        if m:
            brand, url = m.group(1).strip(), m.group(2).strip()
        elif not line.startswith("http"):
            m2 = re.search(r"(https?://\S+)", line)
            if not m2:
                continue
            url = m2.group(1)
            head = line[:m2.start()].strip(" |,，\t")
            if head:
                brand = head
        url = url.rstrip(")）]】,，")
        plat = detect_platform(url)
        if not plat or url in seen:
            continue
        seen.add(url)
        out.append({"brand": brand or ("未分组" if plat == "instagram" else "未命名"), "platform": plat, "url": url})
    return out


# ------------------------------------------------------------------ 批量导入
# 几千条链接靠手粘是不现实的，而且粘贴框塞几千行浏览器也会卡。
# 这里读表格：认表头、认「品牌 + 链接」两列，最后统一交给 parse_links 去重。
_HEADER_URL = {"链接", "链接地址", "url", "link", "主页", "主页链接", "账号链接", "账号", "profile"}
_HEADER_BRAND = {"品牌", "brand", "客户", "客户名", "品牌名", "公司"}


def _decode_text(raw: bytes) -> str:
    """Excel 导出的 CSV 在中文 Windows 上通常是 GBK，先按 UTF-8 试再退。"""
    for enc in ("utf-8-sig", "gbk", "utf-16"):
        try:
            return raw.decode(enc)
        except UnicodeDecodeError:
            continue
    return raw.decode("utf-8", "ignore")


def _sheet_rows(raw: bytes, name: str) -> list[list[str]]:
    if name.lower().endswith((".xlsx", ".xlsm")):
        from openpyxl import load_workbook

        wb = load_workbook(io.BytesIO(raw), read_only=True, data_only=True)
        ws = wb[wb.sheetnames[0]]
        rows = [[("" if c is None else str(c)) for c in r] for r in ws.iter_rows(values_only=True)]
        wb.close()
        return rows
    text = _decode_text(raw)
    try:
        dialect = csv.Sniffer().sniff(text[:8192], delimiters=",;\t")
    except Exception:  # noqa: BLE001
        dialect = csv.excel
    return [list(r) for r in csv.reader(io.StringIO(text), dialect)]


def _rows_to_links(rows: list[list[str]], brand: str = "") -> list[str]:
    """表格 → 「品牌 | 链接」行。

    有表头按列名找；没有表头就退化成「哪格是 http 哪格是链接、同行另一个
    非空单元格当品牌」—— 大多数人导出的就是这种两列表。
    """
    url_col = brand_col = None
    if rows:
        head = [(c or "").strip().lower() for c in rows[0]]
        for i, h in enumerate(head):
            if url_col is None and h in _HEADER_URL:
                url_col = i
            if brand_col is None and h in _HEADER_BRAND:
                brand_col = i
        if url_col is not None:
            rows = rows[1:]
    lines: list[str] = []
    for r in rows:
        cells = [(c or "").strip() for c in r]
        if not any(cells):
            continue
        if url_col is not None:
            url = cells[url_col] if url_col < len(cells) else ""
            b = cells[brand_col] if brand_col is not None and brand_col < len(cells) else ""
        else:
            urls = [c for c in cells if c.lower().startswith("http")]
            if not urls:
                continue
            url = urls[0]
            b = next((c for c in cells if c and not c.lower().startswith("http")), "")
        if not url:
            continue
        lines.append(f"{b or brand} | {url}".strip(" |"))
    return lines


# ------------------------------------------------------------------ 模型
class ProbeIn(BaseModel):
    """连通性探测：节点接入地址（注册中心）或业务端地址。"""
    url: str
    kind: str = "registry"          # registry | api


class JobIn(BaseModel):
    links: str = Field(..., description="每行一个链接，可带『品牌 |』前缀")
    brand: str = ""
    videos: int = 12
    comments: int = 20
    download: bool = True
    thumbnail: bool = True


class SettingsIn(BaseModel):
    proxy: str | None = None
    proxy_pool: str | None = None
    polite_delay: float | None = None
    headless: bool | None = None
    ig_sessionid: str | None = None


class PoolIn(BaseModel):
    pool: str = Field("", description="出口列表，逗号或换行分隔；留空则回落到单条 PROXY")


class RegisterIn(BaseModel):
    node_id: str = ""
    host: str = ""
    pid: int | None = None
    os: str = ""
    version: str = ""


class NodeConfigIn(BaseModel):
    node_id: str
    proxy_pool: str | None = None
    polite_delay: float | None = None
    headless: bool | None = None
    enabled: bool = True
    note: str = ""


class SetupIn(BaseModel):
    """注册中心初始化：接入地址、业务端地址、令牌、共享出口池与分配方式。"""
    public_url: str | None = None
    api_url: str | None = None
    token: str | None = None
    default_proxy_pool: str | None = None
    proxy_mode: str | None = None          # all | split
    default_polite_delay: float | None = None
    default_headless: bool | None = None
    setup_done: bool | None = None


# ------------------------------------------------------------------ 任务
@app.post("/api/jobs")
def create_job(body: JobIn) -> dict[str, Any]:
    targets = parse_links(body.links, body.brand)
    if not targets:
        raise HTTPException(400, "没有解析到有效的 TikTok / Instagram 链接")
    jid = store.create_job(targets, {
        "videos": max(1, min(body.videos, 100)),
        "comments": max(0, min(body.comments, 200)),
        "download": body.download,
        "thumbnail": body.thumbnail,
        "brand": body.brand,
    })
    store.add_log(jid, f"任务已创建，共 {len(targets)} 个链接")
    worker.runner.submit(jid)
    return {"id": jid, "targets": targets}


@app.get("/api/jobs")
def api_jobs(limit: int = 30) -> dict[str, Any]:
    return {"items": store.list_jobs(limit)}


@app.post("/api/jobs/import")
async def import_jobs(file: UploadFile = File(...),
                      brand: str = Form(""),
                      videos: int = Form(12),
                      comments: int = Form(20),
                      download: bool = Form(True),
                      thumbnail: bool = Form(True),
                      preview: bool = Form(False)) -> dict[str, Any]:
    """上传 CSV / XLSX 批量建任务；preview=true 只回预览不落库。

    先预览再建单是刻意的：几千条链接里有几条是重复的、有几条是短链、
    有几行是表头说明——这些都可以在页面上一眼确认，比建完单再发现问题好。
    """
    raw = await file.read()
    if len(raw) > 20 * 1024 * 1024:
        raise HTTPException(413, "文件超过 20MB，请拆成多个文件导入")
    try:
        rows = _sheet_rows(raw, file.filename or "")
    except Exception as exc:  # noqa: BLE001
        raise HTTPException(400, f"读不出表格内容：{type(exc).__name__}: {exc}") from exc
    targets = parse_links("\n".join(_rows_to_links(rows, brand)), brand)
    if not targets:
        raise HTTPException(400, "没解析到有效链接：确认表里有一列是完整的 https 链接"
                                 "（支持 tiktok.com / instagram.com）")
    head = {"total": len(targets), "rows": len(rows), "sample": targets[:20]}
    if preview:
        return head
    jid = store.create_job(targets, {
        "videos": max(1, min(videos, 100)),
        "comments": max(0, min(comments, 200)),
        "download": bool(download),
        "thumbnail": bool(thumbnail),
        "brand": brand,
    })
    store.add_log(jid, f"文件导入 {file.filename}：{len(rows)} 行 → 去重后 {len(targets)} 个链接，"
                       f"将按每批 {store.TARGET_BATCH} 条分给采集节点")
    worker.runner.submit(jid)
    return {"id": jid, **head}


@app.get("/api/jobs/{jid}")
def api_job(jid: str) -> dict[str, Any]:
    job = store.get_job(jid)
    if not job:
        raise HTTPException(404, "任务不存在")
    job["shards"] = store.job_node_breakdown(jid)
    return job


@app.post("/api/jobs/{jid}/cancel")
def api_cancel(jid: str) -> dict[str, Any]:
    """取消要落到库里：别的机器上的节点看不到这个进程的内存标记。"""
    worker.runner.cancel(jid)
    res = store.cancel_job(jid)
    store.add_log(jid, f"任务已取消：{res['skipped']} 个未完成链接标记为跳过", "warn")
    return res


@app.post("/api/jobs/{jid}/retry")
def api_retry(jid: str) -> dict[str, Any]:
    """把这条任务里失败/跳过的链接重新排队，已成功的保持不动。"""
    res = store.retry_failed_targets(jid)
    if not res.get("ok"):
        raise HTTPException(409, res.get("note") or "无法重试")
    store.add_log(jid, f"手动重试：{res['retried']} 个链接重新入队，"
                       f"已完成 {res['kept']} 个保持不动", "warn")
    worker.runner.submit(jid)
    return res


@app.get("/api/logs/{jid}")
def api_logs(jid: str, after: int = 0, limit: int = 300) -> dict[str, Any]:
    job = store.get_job(jid)
    return {
        "items": store.list_logs(jid, after, limit),
        "status": job["status"] if job else "unknown",
        "done": job["done"] if job else 0,
        "total": job["total"] if job else 0,
    }


@app.get("/api/events/{jid}")
async def api_events(jid: str) -> StreamingResponse:
    """SSE：把数据库里的运行日志按增量推给前端。

    没在内存里维护订阅表——多进程/刷新页面都不会丢日志，代价只是 0.6s 一次轮询。
    """
    async def gen():
        last = 0
        idle = 0
        while True:
            job = store.get_job(jid)
            if not job:
                yield "data: " + json.dumps({"type": "error", "message": "任务不存在"}) + "\n\n"
                return
            rows = store.list_logs(jid, last)
            for r in rows:
                last = r["id"]
                yield "data: " + json.dumps({"type": "log", **r}, ensure_ascii=False) + "\n\n"
            yield "data: " + json.dumps({
                "type": "job", "status": job["status"], "done": job["done"],
                "total": job["total"], "targets": job["targets"],
                # 按节点切片：集群形态下光看整单进度，分不清是「三台各跑一份」
                # 还是「一台在跑、两台在睡」。这个聚合就是给那个问题准备的。
                "shards": store.job_node_breakdown(jid),
            }, ensure_ascii=False) + "\n\n"
            if job["status"] in ("done", "failed", "cancelled") and not rows:
                idle += 1
                if idle > 2:
                    yield "data: " + json.dumps({"type": "end"}) + "\n\n"
                    return
            await asyncio.sleep(0.6)

    return StreamingResponse(gen(), media_type="text/event-stream",
                             headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"})


# ------------------------------------------------------------------ 数据
@app.get("/api/stats")
def api_stats() -> dict[str, Any]:
    d = store.stats()
    d["disk"] = media.disk_usage()
    d["boot"] = {"imported": _imported, "proxy": bool(settings.proxy)}
    # 概览页在集群形态下要回答「几台在干、一共压了多少活」，
    # 这些数字单看作品总数看不出来。
    nodes = store.list_nodes(settings.node_lease_min)
    q = store.queue_depth()
    d["cluster"] = {
        "online": sum(1 for n in nodes if n.get("online")),
        "total": len(nodes),
        "pending_targets": q["pending_targets"],
        "running_targets": q["running_targets"],
        "queued_jobs": q["queued"],
        "running_jobs": q["running"],
    }
    return d


@app.get("/api/health")
def api_health() -> dict[str, Any]:
    """一眼看出「机器还健康吗」：库能不能写、盘还剩多少、worker 卡没卡。

    放在这里而不是只写日志，是因为单机部署没人会天天看日志文件。
    """
    out: dict[str, Any] = {"version": app.version, "pid": os.getpid(),
                           "uptime_s": int(time.time() - STARTED_AT)}
    try:
        with store.db() as conn:
            conn.execute("SELECT 1").fetchone()
        out["db"] = {"ok": True, "bytes": store.DB_PATH.stat().st_size if store.DB_PATH.exists() else 0}
    except Exception as exc:  # noqa: BLE001
        out["db"] = {"ok": False, "error": f"{type(exc).__name__}: {exc}"[:200]}

    du = shutil.disk_usage(str(ROOT))
    media_du = media.disk_usage()
    free_gb = du.free / 1073741824
    out["disk"] = {"free_gb": round(free_gb, 1), "total_gb": round(du.total / 1073741824, 1),
                   "media_bytes": media_du["bytes"], "media_files": media_du["files"],
                   "low": free_gb < worker.Runner.MIN_FREE_GB}
    out["worker"] = worker.runner.status()
    out["jobs"] = {"stalled": len(store.stalled_jobs(20))}
    out["queue"] = store.queue_depth()
    out["mode"] = worker.MODE
    out["nodes"] = store.list_nodes(settings.node_lease_min)
    out["exits"] = pool.snapshot()
    out["gaps"] = {"media": store.count_missing_media(),
                   "comments": store.count_missing_comments(),
                   "oss": store.count_oss_pending()}
    out["oss"] = backup.status()
    out["registry"] = _registry_health()
    out["ok"] = bool(out["db"].get("ok")) and not out["disk"]["low"]
    return out


@app.get("/health")
def health_probe() -> dict[str, Any]:
    """这个端口是谁：管理端（8777），不是节点接入点。

    客户端首次向导会打这里做判断——如果填的是管理端口，就明确告诉它
    节点接口在 8779，而不是让它注册成功却在领任务时 410。
    和 /api/health 的分工：这个不查库、不查磁盘，只回答「我是谁」。
    """
    from app import registry_cfg

    return {"ok": True, "service": "scope-app", "role": "control",
            "port": int(os.getenv("APP_PORT", "8777") or 8777),
            "accepts_nodes": False,
            "node_url": registry_cfg.client_base(),
            "node_port": registry_cfg.node_port(),
            "collapsed": registry_cfg.collapsed(),
            "registry": REGISTRY_URL}


@app.api_route("/api/node/{rest:path}", methods=["GET", "POST", "PUT", "DELETE"])
def node_api_moved(rest: str) -> None:                        # noqa: ARG001
    """节点接口已拆到 8779：这里只回一句能直接照做的提示。

    旧部署包 / 旧 node.json 里写的还是 8777，客户端升级前一定会撞上。
    给 404 太含糊（像是路径写错），410 + 新地址，改个端口就能跑。
    """
    from app import registry_cfg

    raise HTTPException(
        410, f"节点接口已拆到独立端口：接入地址请改成 {registry_cfg.client_base()}，"
             f"管理页面仍然是 8777")


# ------------------------------------------------------------------ 节点与出口
@app.get("/api/meta")
def api_meta() -> dict[str, Any]:
    """页面形态的唯一依据：谁在执行采集、现在有几台机器。

    同一套前端要同时伺候两种部署：单机（这个进程既建任务又采集）和集群
    （这个进程只建任务，采集分散在 agent 上）。界面差别不该让用户去设置里
    手动切——「加了第二台机器」本身就是信号。
    """
    nodes = store.list_nodes(settings.node_lease_min)
    online = [n for n in nodes if n.get("online")]
    embedded = worker.MODE == "embedded"
    return {
        "mode": worker.MODE,
        "node_id": settings.node_id,
        "version": app.version,
        "online_nodes": len(online),
        "total_nodes": len(nodes),
        "embedded": embedded,
        # solo：本机就是执行者，页面上「运行状态」讲的就是这台机器；
        # cluster：页面只负责入队与汇总，进度得按节点拆开看。
        "form": "solo" if (embedded and len(online) <= 1) else "cluster",
    }


@app.get("/api/nodes")
def api_nodes() -> dict[str, Any]:
    """有哪些采集节点活着、它们各走了哪个出口、队列里还压着几个任务。"""
    items = store.list_nodes(settings.node_lease_min)
    # 节点卡片上那行「探针 正常/出口异常」要的就是这个。之前只从表里取节点、
    # 忘了把 node_probes 的最新一条并进来，前端拿到 undefined 就一律显示
    # 「未探测」——探针在跑，页面却像没这个功能。
    probes = store.latest_probes()
    for it in items:
        p = probes.get(it["node_id"])
        if not p:
            it["probe"] = {"state": "none"}
            continue
        it["probe"] = {
            "state": "stale" if p.get("stale") else (p.get("verdict") or "ok"),
            "age_s": p.get("age_s"),
            "local_ok": bool(p.get("local_ok")), "local_ms": p.get("local_ms") or 0,
            "exit_ok": bool(p.get("exit_ok")), "exit_ms": p.get("exit_ms") or 0,
            "exit_ip": p.get("exit_ip") or "",
            "target_ok": bool(p.get("target_ok")), "target_ms": p.get("target_ms") or 0,
            "note": p.get("note") or "",
            "prev_ip": p.get("prev_ip") or "",
            "drift": bool(p.get("prev_ip") and p.get("exit_ip")
                          and p.get("prev_ip") != p.get("exit_ip")),
        }
    return {
        "mode": worker.MODE,
        "current_node": settings.node_id,
        "lease_min": settings.node_lease_min,
        "items": items,
        "queue": store.queue_depth(),
        "exits": pool.snapshot(),
    }


@app.get("/api/nodes/{node_id}/detail")
def api_node_detail(node_id: str) -> dict[str, Any]:
    """节点下钻：这台机器领了多少、最近在跑什么、出过什么错。

    为什么不在页面里直接开客户端的 8791：那页只绑回环，是给站在机器前的人
    看的，管理端永远够不着。所以下钻必须由服务端自己回答——任务、日志、
    探针历史本来都在这个库里，只是以前没聚合出来。
    """
    nid = (node_id or "").strip()[:64]
    if not nid:
        raise HTTPException(400, "缺少节点名")
    node = next((n for n in store.list_nodes(settings.node_lease_min)
                 if n.get("node_id") == nid), None)
    return {
        "node": node or {"node_id": nid, "online": False},
        "stats": store.node_task_stats(nid),
        "jobs": store.node_jobs(nid, 8),
        "probes": store.probe_history(nid, 20),
        "logs": store.node_recent_logs(nid, 80),
    }


@app.get("/api/nodes/{node_id}/bundle")
def api_node_bundle(node_id: str) -> Response:
    """给一台机器打「一键部署」接入包：源码 + 预填 node.json + 双击就能跑的 bat。

    在一台新 Windows 机器上装节点，原来要：拷整个项目、装依赖、记令牌、
    把一条很长的命令抄对。这里把前面三步都塞进 zip，解压后只需装依赖、双击。
    包里不带 out/ 里的数据库、不带 sessions / 媒体文件，避免把数据带到别的机器。
    """
    from app import registry_cfg

    node = (node_id or "").strip()[:60]
    if not node or not re.fullmatch(r"[A-Za-z0-9_.\-]{1,60}", node):
        raise HTTPException(400, "节点名只能用字母、数字、下划线、点和短横线")

    base = registry_cfg.client_base()
    tok = registry_cfg.token()
    mgmt = f"http://{registry_cfg.lan_ip()}:{registry_cfg.DEFAULT_APP_PORT}"
    cfg = {
        "server": base, "api": base, "token": tok, "node_id": node,
        "saved_at": time.strftime("%Y-%m-%d %H:%M:%S"),
    }
    bat = f"""@echo off
chcp 65001 >nul
cd /d "%~dp0"
title Scope - 采集节点 {node}
echo.
echo   采集节点 {node}（已预填接入地址与令牌，配置在 out\\node.json）
echo   接入地址：{base}
echo   本机状态页：http://127.0.0.1:8791   （启动后可用浏览器打开）
echo   首次运行前：python -m pip install -r requirements.txt
echo   浏览器内核：python -m playwright install chromium
echo.
python agent.py --node-id {node} %*
set RC=%errorlevel%
if not "%RC%"=="0" (
  echo.
  echo 已退出（代码 %RC%）。检查：节点接口 {base} 是否可达、依赖是否装全。
  pause
)
"""
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as z:
        for name in ("agent.py", "requirements.txt", "启动采集节点.bat"):
            p = ROOT / name
            if p.is_file():
                z.write(p, name)
        for sub in ("app", "src"):
            for p in (ROOT / sub).rglob("*.py"):
                if "__pycache__" in p.parts:
                    continue
                z.writestr(p.relative_to(ROOT).as_posix(), p.read_bytes())
        z.writestr("out/node.json", json.dumps(cfg, ensure_ascii=False, indent=2))
        z.writestr(f"启动 {node}.bat", bat)
        z.writestr("README-接入.txt",
                   f"节点：{node}\n节点接口（客户端填这个）：{base}\n"
                   f"管理页面（不用填）：{mgmt}\n"
                   f"令牌：{tok[:4]}…（已写进 out/node.json，勿外传）\n\n"
                   "1) 装 Python 3.10+\n"
                   "2) 解压到任意目录，在该目录执行：\n"
                   "   python -m pip install -r requirements.txt\n"
                   "   python -m playwright install chromium\n"
                   f"3) 双击「启动 {node}.bat」\n"
                   "4) 想知道这台机器在跑什么，浏览器打开 http://127.0.0.1:8791\n"
                   "   （只监听本机，不用登录，也不对外）\n")
    buf.seek(0)
    fname = f"scope-node-{node}.zip"
    return Response(buf.getvalue(), media_type="application/zip",
                    headers={"Content-Disposition": f'attachment; filename="{fname}"'})


@app.get("/api/proxy/pool")
def api_pool() -> dict[str, Any]:
    return pool.snapshot()


@app.post("/api/proxy/pool")
def api_pool_save(body: PoolIn) -> dict[str, Any]:
    """运行期改出口池：写 .env 后立即重载，下一个目标就按新池分配。"""
    pool_txt = ",".join(t.strip() for t in re.split(r"[,;\n]+", body.pool) if t.strip())
    _env_write({"PROXY_POOL": pool_txt})
    os.environ["PROXY_POOL"] = pool_txt
    if pool_txt:
        os.environ["PROXY"] = ""
    n = pool.reload()
    store.add_log("nodes", f"出口池已更新：{n} 个出口", "info")
    return {"status": "saved", "size": n, "snapshot": pool.snapshot()}


# ------------------------------------------------------------------ 注册中心（代理）
# 真正的注册中心是独立服务（registry_server.py，默认 8778）。这里只做转发：
# 前端仍然只跟一个源打交道（不用 CORS、不用记两个端口），业务端一行节点
# 逻辑都不留。控制面和数据面的边界因此变得明确。
REGISTRY_URL = reg_forward.REGISTRY_URL


# 转发实现放在 reg_forward：节点接口（8779）用的是同一份，避免两处漂移。
_reg_call = reg_forward.reg_call
_reg_down = reg_forward.reg_down


def _registry_health() -> dict[str, Any]:
    """health 里的注册中心一栏：连不上不算业务挂，但要如实标出来。"""
    t0 = time.perf_counter()
    try:
        h = _reg_call("GET", "/health", timeout=2.5)
        return {"ok": True, "url": REGISTRY_URL,
                "ms": int((time.perf_counter() - t0) * 1000),
                # 页面上的「节点接入」应该是客户端真正要填的地址，不是注册中心
                # 自己的监听地址。收口模式下两者不同（8777 vs 8778）。
                "public_url": h.get("client_url") or h.get("public_url", ""),
                "nodes": h.get("nodes", 0), "online": h.get("online", 0),
                "setup_done": h.get("setup_done", False),
                "token_set": h.get("token_set", False)}
    except Exception as exc:  # noqa: BLE001
        return {"ok": False, "url": REGISTRY_URL,
                "ms": int((time.perf_counter() - t0) * 1000),
                "nodes": 0, "online": 0,
                "error": str(getattr(exc, "detail", exc))[:200]}


@app.post("/api/nodes/register")
def api_node_register(body: RegisterIn, request: Request) -> dict[str, Any]:
    return _reg_call("POST", "/api/nodes/register", request=request,
                     body=body.model_dump())


@app.get("/api/nodes/{node_id}/config")
def api_node_config(node_id: str, request: Request, version: int = 0) -> dict[str, Any]:
    return _reg_call("GET", f"/api/nodes/{node_id}/config", request=request,
                     params={"version": version})


@app.post("/api/nodes/{node_id}/heartbeat")
def api_node_heartbeat(node_id: str, body: dict[str, Any], request: Request) -> dict[str, Any]:
    """客户端只连 8777 时，心跳由这里转发给注册中心。

    收口模式下客户端不知道 8778 的存在，注册/拉配置/心跳全走业务端；
    来源 IP 靠 _reg_call 带的 X-Forwarded-For 传下去，页面上仍是真实地址。
    """
    return _reg_call("POST", f"/api/nodes/{node_id}/heartbeat", request=request, body=body)


@app.get("/api/registry/nodes")
def api_registry_nodes() -> dict[str, Any]:
    """转发节点列表，再补上只属于本进程的运行态（队列、出口、模式）。

    这样前端拿到的结构跟「注册中心还没拆出去」时完全一样，页面不用改。
    """
    d = _reg_call("GET", "/api/registry/nodes")
    d.update({"mode": worker.MODE, "current_node": settings.node_id,
              "queue": store.queue_depth(), "exits": pool.snapshot(),
              "registry_url": REGISTRY_URL})
    return d


@app.post("/api/registry/config")
def api_registry_save(body: NodeConfigIn) -> dict[str, Any]:
    return _reg_call("POST", "/api/registry/config", body=body.model_dump())


@app.delete("/api/registry/config/{node_id}")
def api_registry_reset(node_id: str) -> dict[str, Any]:
    return _reg_call("DELETE", f"/api/registry/config/{node_id}")


@app.delete("/api/registry/nodes/{node_id}")
def api_registry_drop_node(node_id: str) -> dict[str, Any]:
    """把一台节点从注册中心摘掉（只删注册痕迹，不动作品与任务）。"""
    return _reg_call("DELETE", f"/api/registry/nodes/{node_id}")


@app.post("/api/nodes/{node_id}/probe")
def api_node_probe(node_id: str) -> dict[str, Any]:
    """立即探测一次网络。

    只能探本机：出口在那台机器上，服务端替别人探测得到的是服务端自己的网络，
    那种数据比没有更坏——看着「一切正常」，实际每台采集机都出不去。
    远端节点由它自己的 agent 定时上报，页面等它下一轮即可。
    """
    from . import probe as probe_mod

    if node_id != settings.node_id:
        raise HTTPException(
            409, f"只有节点 {node_id} 自己才能探测它的出口："
                 f"在采集机上打开 http://127.0.0.1:8791 点「立即探测」，或等它自动上报")
    exit_url = pool.current()
    res = probe_mod.probe(exit_url)
    saved = store.save_probe(node_id, res)
    drift_txt = probe_mod.drift(saved["prev_ip"], (res.get("exit") or {}).get("ip") or "")
    log.info("手动探针 %s：%s %s", node_id, res["verdict"], res["note"] or "")
    return {"ok": True, "result": res, "summary": probe_mod.summary(res),
            "drift": drift_txt, "streak": store.probe_streak(node_id),
            "exit": pool.current_label()}


@app.get("/api/registry/token")
def api_registry_token(request: Request) -> dict[str, Any]:
    """转发令牌查询。必须带上 request：注册中心靠它判断「是不是本机」，
    决定给明文还是掩码。"""
    return _reg_call("GET", "/api/registry/token", request=request)


@app.get("/api/registry/command")
def api_registry_command(node_id: str, request: Request) -> dict[str, Any]:
    return _reg_call("GET", "/api/registry/command", request=request,
                     params={"node_id": node_id})


@app.get("/api/registry/setup")
def api_registry_setup() -> dict[str, Any]:
    """页面初始化要用的接入地址 / 令牌 / 建议值。"""
    return _reg_call("GET", "/api/registry/setup")


@app.post("/api/registry/setup")
def api_registry_setup_save(body: SetupIn) -> dict[str, Any]:
    """保存接入地址与令牌；第一次保存即视为初始化完成。"""
    return _reg_call("POST", "/api/registry/setup",
                     body=body.model_dump(exclude_none=True))


@app.post("/api/registry/probe")
def api_registry_probe(body: ProbeIn) -> dict[str, Any]:
    """探测一个地址通不通，用来在保存前发现「地址写错」。

    为什么不从浏览器探：跨域会被 CORS 挡掉；而且浏览器在你自己电脑上，
    探到的结果不代表别的机器能连。服务端跟注册中心通常同机，探得更准。
    """
    import requests

    url = (body.url or "").strip().rstrip("/")
    if not url:
        raise HTTPException(400, "地址为空")
    if not re.match(r"^https?://", url, re.I):
        url = "http://" + url
    path = "/api/health" if body.kind == "api" else "/health"
    t0 = time.perf_counter()
    try:
        r = requests.get(url + path, timeout=3.5)
        ms = int((time.perf_counter() - t0) * 1000)
        try:
            data: dict[str, Any] = r.json()
        except Exception:  # noqa: BLE001
            data = {}
        if r.status_code == 200 and body.kind != "api":
            svc = data.get("service")
            # 兼容旧版注册中心（没有 service 字段，但有 nodes/lease_min）
            looks_node = (svc in ("scope-node", "scope-registry")
                          or ("nodes" in data and "lease_min" in data))
            if not looks_node:
                hint = ("这是管理页端口 8777，采集机要连的是节点接口 8779"
                        if svc == "scope-app" else "这个地址有响应，但不是节点接口")
                return {"ok": False, "url": url, "ms": ms, "error": hint}
        return {"ok": r.status_code == 200, "url": url, "ms": ms, "http": r.status_code,
                "service": data.get("service", ""), "setup_done": data.get("setup_done"),
                "error": "" if r.status_code == 200 else f"HTTP {r.status_code}"}
    except Exception as exc:  # noqa: BLE001
        return {"ok": False, "url": url, "ms": int((time.perf_counter() - t0) * 1000),
                "error": f"{type(exc).__name__}: {str(exc)[:120]}"}

@app.get("/api/oss/status")
def api_oss_status() -> dict[str, Any]:
    return backup.status()


@app.post("/api/oss/backup")
def api_oss_backup(limit: int = 20) -> dict[str, Any]:
    """把本地已下载、但还没备份的作品传一批到 OSS。"""
    return backup.start(max(1, min(limit, 100)),
                        log_fn=lambda m: store.add_log("oss", m, "info"))


@app.post("/api/oss/probe")
def api_oss_probe() -> dict[str, Any]:
    return backup.probe()


@app.get("/api/videos")
def api_videos(platform: str = "", brand: str = "", q: str = "",
               only_media: bool = False, status: str = "",
               sort: str = "play_count", order: str = "desc",
               limit: int = Query(60, le=300), offset: int = 0) -> dict[str, Any]:
    res = store.query_videos(platform=platform, brand=brand, q=q, only_media=only_media,
                             status=status, sort=sort, order=order, limit=limit, offset=offset)
    res["brands"] = store.distinct("brand")
    return res


@app.get("/api/videos/{vid}")
def api_video(vid: int) -> dict[str, Any]:
    v = store.get_video(vid)
    if not v:
        raise HTTPException(404, "作品不存在")
    v["has_media"] = bool(v.get("media_path")) and (ROOT / v["media_path"]).exists()
    v["has_thumb"] = media.thumb_file(v["video_id"], v["platform"]) is not None
    return v


@app.post("/api/videos/{vid}/download")
def api_download(vid: int) -> dict[str, str]:
    v = store.get_video(vid)
    if not v:
        raise HTTPException(404, "作品不存在")

    def task(v: dict[str, Any]) -> None:
        store.set_media(v["id"], status="")
        res = media.grab(v, log=lambda m: store.add_log(v.get("job_id") or "", m, "info"))
        store.set_media(v["id"], path=res["path"], size=res["bytes"], status=res["status"],
                        error=res.get("error", ""), video_url=res.get("video_url", ""))
        store.add_log(v.get("job_id") or "",
                      f"{'✓' if res['status']=='ok' else '✗'} 手动下载 {v['video_id']} "
                      f"{res['path'] if res['status']=='ok' else res.get('error','')}",
                      "info" if res["status"] == "ok" else "warn")

    threading.Thread(target=task, args=(v,), daemon=True).start()
    return {"status": "started"}


_BACKFILL: dict[str, Any] = {"running": False, "total": 0, "done": 0, "ok": 0, "fail": 0}


@app.get("/api/media/missing")
def api_missing() -> dict[str, Any]:
    return {"missing": store.count_missing_media(), "backfill": _BACKFILL}


@app.post("/api/media/backfill")
def api_backfill(limit: int = 30) -> dict[str, Any]:
    """把库里还没落到本地的作品排队补下（按播放量优先）。

    单独一条通道，不占采集队列：补下载不需要开主页扫描，也就没有 TikTok 的
    主页风控间隔，但仍串行执行，避免同时开十几个浏览器页。
    """
    if _BACKFILL["running"]:
        raise HTTPException(409, "已有补下任务在跑")
    rows = store.videos_missing_media(max(1, min(limit, 200)))
    if not rows:
        return {"status": "empty", "note": "所有作品都已下载"}

    _BACKFILL.update({"running": True, "total": len(rows), "done": 0, "ok": 0, "fail": 0})

    def run() -> None:
        for v in rows:
            try:
                res = media.grab(v, log=lambda m: None)
                store.set_media(v["id"], path=res["path"], size=res["bytes"],
                                status=res["status"], error=res.get("error", ""),
                                video_url=res.get("video_url", ""))
                if res["status"] == "ok":
                    _BACKFILL["ok"] += 1
                else:
                    _BACKFILL["fail"] += 1
            except Exception as exc:  # noqa: BLE001
                store.set_media(v["id"], status="failed", error=str(exc)[:300])
                _BACKFILL["fail"] += 1
            finally:
                _BACKFILL["done"] += 1
        _BACKFILL["running"] = False

    threading.Thread(target=run, daemon=True).start()
    return {"status": "started", "total": len(rows)}


@app.post("/api/media/verify")
def api_media_verify(repair: bool = True) -> dict[str, Any]:
    """检查下载：把库里的记录和磁盘上的文件对一遍。

    只核对已经标记过下载的记录（media_path 非空），从没下过的不算问题。
    发现"文件没了/坏了/大小不对"时，默认把它们标回未完成，这样「补下缺失视频」
    会重新把它们捡起来 —— 否则界面显示已下载、点开却是黑屏。
    """
    res: dict[str, Any] = {"checked": 0, "ok": 0, "relinked": 0, "missing": 0,
                           "broken": 0, "size_diff": 0, "untried": 0,
                           "repaired": 0, "bytes": 0, "items": []}
    referenced: set[str] = set()
    for r in store.all_media_rows():
        if r["media_status"] == "ok" or r["media_path"]:
            o = media.verify_one(r["platform"], str(r["video_id"]), r["media_path"] or "",
                                 r["media_bytes"])
        else:
            o = {"state": "untried", "path": "", "bytes": 0}
        st = o["state"]
        res["untried" if st == "untried" else "checked"] += 1
        if st == "untried":
            continue
        res[st] = res.get(st, 0) + 1
        res["bytes"] += o.get("bytes") or 0
        if o.get("path"):
            referenced.add(str(Path(o["path"]).resolve()))

        if st in ("ok", "relinked"):
            # 记录和文件对得上：顺手把路径/大小/状态修正过来（换盘、手工拷入都能自愈）
            if repair and (st == "relinked" or r["media_status"] != "ok"
                           or not r["media_bytes"]):
                store.set_media(int(r["id"]), path=o["path"], size=o["bytes"],
                                status="ok", clear_error=True)
                res["repaired"] += 1
            continue

        if repair:
            store.set_media(int(r["id"]), status="failed",
                            error=f"校验未通过：{o.get('why') or st}")
            res["repaired"] += 1
        if len(res["items"]) < 20:
            res["items"].append({
                "id": r["id"], "platform": r["platform"], "author": r["author"],
                "video_id": r["video_id"], "state": st,
                "why": o.get("why", ""), "bytes": o.get("bytes", 0),
            })

    orph = media.orphan_files(referenced)
    res["orphan_files"] = len(orph)
    res["orphan_bytes"] = sum(p.stat().st_size for p in orph)
    return res


_CMT_BACKFILL: dict[str, Any] = {"running": False, "total": 0, "done": 0,
                                 "ok": 0, "comments": 0}


@app.get("/api/comments/missing")
def api_comments_missing() -> dict[str, Any]:
    return {"missing": store.count_missing_comments(), "backfill": _CMT_BACKFILL}


@app.post("/api/comments/backfill")
def api_comments_backfill(limit: int = 30) -> dict[str, Any]:
    """给"有评论数但没存评论"的作品补抓评论。

    和历史作品一样走免登录通道，一次开浏览器抓 5 条，比逐条开快 3 倍。
    """
    if _CMT_BACKFILL["running"]:
        return {"status": "busy", "note": "还在补抓上一批"}
    rows = store.videos_missing_comments(max(1, min(limit, 120)))
    if not rows:
        return {"status": "empty", "note": "所有作品都有评论存档"}
    _CMT_BACKFILL.update({"running": True, "total": len(rows), "done": 0,
                          "ok": 0, "comments": 0})

    def run() -> None:
        from socialscrape.browser import tiktok_comments_batch

        try:
            for i in range(0, len(rows), 5):
                chunk = rows[i:i + 5]
                got = tiktok_comments_batch([r["url"] for r in chunk], 20)
                for r in chunk:
                    cs = got.get(str(r["video_id"])) or []
                    if cs:
                        store.replace_comments(int(r["id"]), str(r["video_id"]), cs)
                        _CMT_BACKFILL["ok"] += 1
                        _CMT_BACKFILL["comments"] += len(cs)
                    _CMT_BACKFILL["done"] += 1
        except Exception:  # noqa: BLE001
            pass
        finally:
            _CMT_BACKFILL["running"] = False

    threading.Thread(target=run, daemon=True).start()
    return {"status": "started", "total": len(rows)}


def _range_response(path: Path, request: Request, mime: str) -> Response:
    """<video> 拖动进度条依赖 Range，必须返回 206，否则只能从头播。"""
    size = path.stat().st_size
    rng = request.headers.get("range") or request.headers.get("Range")
    headers = {"Accept-Ranges": "bytes", "Cache-Control": "public, max-age=86400"}
    if not rng:
        return FileResponse(path, media_type=mime, headers=headers)

    m = re.match(r"bytes=(\d*)-(\d*)", rng)
    start = int(m.group(1) or 0) if m else 0
    end = int(m.group(2)) if (m and m.group(2)) else size - 1
    end = min(end, size - 1)
    if start > end:
        return Response(status_code=416, headers={"Content-Range": f"bytes */{size}"})
    length = end - start + 1

    def gen():
        with path.open("rb") as f:
            f.seek(start)
            left = length
            while left > 0:
                chunk = f.read(min(256 * 1024, left))
                if not chunk:
                    break
                left -= len(chunk)
                yield chunk

    return StreamingResponse(gen(), status_code=206, media_type=mime, headers={
        **headers, "Content-Range": f"bytes {start}-{end}/{size}", "Content-Length": str(length)})


@app.get("/api/videos/{vid}/file")
def api_file(vid: int, request: Request) -> Response:
    v = store.get_video(vid)
    if not v:
        raise HTTPException(404, "作品不存在")
    p = (ROOT / v["media_path"]) if v.get("media_path") else None
    if not p or not p.exists():
        p = media.media_file(v["video_id"], v["platform"])
    if not p or not p.exists():
        raise HTTPException(404, "本地没有该视频，先点『下载』")
    return _range_response(p, request, "video/mp4")


@app.get("/api/videos/{vid}/thumb")
def api_thumb(vid: int) -> Response:
    v = store.get_video(vid)
    if not v:
        raise HTTPException(404, "作品不存在")
    p = media.thumb_file(v["video_id"], v["platform"])
    if not p:
        raise HTTPException(404, "没有封面")
    return FileResponse(p, media_type="image/jpeg")


@app.get("/api/export")
def api_export(fmt: str = "xlsx") -> Response:
    from socialscrape.export import export

    try:
        paths = export(store.all_records(), store.OUT_DIR)
    except Exception as exc:  # noqa: BLE001
        raise HTTPException(500, f"导出失败：{exc}")
    key = {"xlsx": "xlsx", "csv": "videos_csv", "json": "raw_json"}.get(fmt, "xlsx")
    p = paths.get(key)
    if not p or not Path(p).exists():
        raise HTTPException(404, "该格式未生成（可能缺 openpyxl）")
    return FileResponse(p, filename=Path(p).name, media_type="application/octet-stream")


# ------------------------------------------------------------------ 设置 / 登录
ENV_PATH = ROOT / ".env"


def _env_read() -> dict[str, str]:
    out: dict[str, str] = {}
    if ENV_PATH.exists():
        for line in ENV_PATH.read_text(encoding="utf-8").splitlines():
            if "=" in line and not line.strip().startswith("#"):
                k, _, v = line.partition("=")
                out[k.strip()] = v.strip()
    return out


def _env_write(updates: dict[str, str]) -> None:
    # 值里绝不能带换行：.env 是一行一个 K=V，带换行会把文件写坏（多出一条裸链接）
    clean = {k: str(v).replace("\r", "").replace("\n", ",").strip() for k, v in updates.items()}
    lines = ENV_PATH.read_text(encoding="utf-8").splitlines() if ENV_PATH.exists() else []
    seen = set()
    for i, line in enumerate(lines):
        if "=" in line and not line.strip().startswith("#"):
            k = line.partition("=")[0].strip()
            if k in clean:
                lines[i] = f"{k}={clean[k]}"
                seen.add(k)
    for k, v in clean.items():
        if k not in seen:
            lines.append(f"{k}={v}")
    ENV_PATH.write_text("\n".join(lines) + "\n", encoding="utf-8")


def _mask(s: str) -> str:
    return (s[:6] + "…" + s[-4:]) if len(s) > 12 else ("已配置" if s else "")


def _check_registry() -> None:
    """启动时看一眼注册中心在不在。

    令牌由注册中心生成并保管（out/registry.json），业务端不再自己造一个——
    否则会出现「页面显示的令牌」和「注册中心实际校验的令牌」不一致，
    节点怎么都注不进来，还很难查。
    """
    h = _registry_health()
    if h.get("ok"):
        log.info("注册中心已连接：%s（节点 %s，在线 %s）",
                 REGISTRY_URL, h.get("nodes"), h.get("online"))
    else:
        log.warning("注册中心未连接（%s）：页面会显示离线；"
                    "运行 python registry_server.py，或用启动脚本自动拉起", REGISTRY_URL)


_check_registry()


@app.get("/api/settings")
def api_settings() -> dict[str, Any]:
    env = _env_read()
    sess = env.get("IG_SESSIONID") or settings.ig_sessionid
    return {
        "proxy": env.get("PROXY", "") or settings.proxy_default,
        "proxy_pool": env.get("PROXY_POOL", "") or ",".join(settings.proxy_pool),
        "worker_mode": worker.MODE,
        "node_id": settings.node_id,
        "exits": pool.snapshot(),
        "polite_delay": float(env.get("POLITE_DELAY", settings.polite_delay)),
        "headless": (env.get("HEADLESS", "1") not in ("0", "false", "False")),
        "ig_sessionid_masked": _mask(sess),
        "has_ig_login": bool(sess),
        "has_tiktok_cookie": bool(env.get("TIKTOK_COOKIE")),
        "sessions": {
            "instagram_cookies": (ROOT / "sessions" / "instagram_cookies.json").exists(),
            "tiktok_cookies": (ROOT / "sessions" / "tiktok_cookies.json").exists(),
        },
        "out_dir": str(store.OUT_DIR),
    }


@app.post("/api/settings")
def api_settings_save(body: SettingsIn) -> dict[str, str]:
    updates: dict[str, str] = {}
    if body.proxy is not None:
        updates["PROXY"] = body.proxy.strip()
    if body.proxy_pool is not None:
        pool_txt = ",".join(t.strip() for t in re.split(r"[,;\n]+", body.proxy_pool) if t.strip())
        updates["PROXY_POOL"] = pool_txt
        if pool_txt:
            updates["PROXY"] = ""          # 配了池就以池为准，单代理留空免得混淆
    if body.polite_delay is not None:
        updates["POLITE_DELAY"] = str(max(0, body.polite_delay))
    if body.headless is not None:
        updates["HEADLESS"] = "1" if body.headless else "0"
    if body.ig_sessionid:
        updates["IG_SESSIONID"] = body.ig_sessionid.strip()
    if updates:
        _env_write(updates)
        os.environ.update(updates)
        if "PROXY" in updates or "PROXY_POOL" in updates:
            pool.reload()                  # 立即生效，不用重启
    return {"status": "saved",
            "note": "代理/出口对下一个目标立即生效；节奏类设置对下一个任务生效"}


@app.post("/api/login/{platform}")
def api_login(platform: str, mode: str = "login") -> dict[str, str]:
    if platform not in ("tiktok", "instagram"):
        raise HTTPException(400, "平台参数错误")
    script = ROOT / "login.py"
    if not script.exists():
        raise HTTPException(404, "login.py 不存在")
    cmd = [sys.executable, str(script), "--platform", platform]
    if mode == "signup":
        cmd.append("--signup")
    try:
        subprocess.Popen(cmd, cwd=str(ROOT),
                         creationflags=getattr(subprocess, "CREATE_NEW_CONSOLE", 0))
    except Exception as exc:  # noqa: BLE001
        raise HTTPException(500, f"无法启动登录窗口：{exc}")
    note = ("已打开 TikTok 注册页：选「使用手机号码或电子邮箱」用邮箱注册，"
            "或在窗口里按提示走，完成后窗口会自己关掉" if mode == "signup"
            else "已弹出浏览器窗口，登录完成后关闭窗口即可")
    return {"status": "opened", "note": note}


# ------------------------------------------------------------------ 静态页
class NoCacheStatic(StaticFiles):
    """静态文件每次都回源校验（no-cache + ETag）。

    前端没有构建步骤，改完 js 刷新就该生效；不加这个头，浏览器会拿旧脚本
    配新 HTML，出现「面板全空、按钮点了没反应」，很难排查。
    """

    def file_response(self, *args: Any, **kwargs: Any) -> Response:
        resp = super().file_response(*args, **kwargs)
        resp.headers["Cache-Control"] = "no-cache, must-revalidate"
        return resp


app.mount("/static", NoCacheStatic(directory=str(STATIC)), name="static")


@app.get("/")
def index() -> Response:
    f = STATIC / "index.html"
    if not f.exists():
        return JSONResponse({"error": "前端文件缺失"}, status_code=500)
    return FileResponse(f, media_type="text/html; charset=utf-8",
                        headers={"Cache-Control": "no-cache, must-revalidate"})
