"""注册中心（独立服务）：节点注册、心跳、配置下发。

它只做控制面，不碰采集、不碰任务队列：
  - 谁在线（nodes）
  - 每台机器拿到什么配置（node_configs + 版本号）
  - 令牌校验

任务队列仍然在管理端（8777）的库里。两边共用同一个 SQLite 文件
（out/system.db，WAL 模式），所以注册中心写节点表、业务端读节点表都
不会互相阻塞；但「回收死节点手上的任务」这类动作要改 jobs 表，属于
业务端职责，留在那边做。

启动：python registry_server.py    （默认 http://127.0.0.1:8778）
"""
from __future__ import annotations

import os
import re
import time
from pathlib import Path
from typing import Any

from fastapi import FastAPI, HTTPException, Request
from fastapi.responses import HTMLResponse
from pydantic import BaseModel, Field

ROOT = Path(__file__).resolve().parents[1]
import sys                                   # noqa: E402

if str(ROOT / "src") not in sys.path:
    sys.path.insert(0, str(ROOT / "src"))

from socialscrape.config import settings     # noqa: E402

from . import registry_cfg, store            # noqa: E402

PORT = registry_cfg.DEFAULT_PORT
app = FastAPI(title="Scope 注册中心", version="1.0")
STARTED_AT = time.time()

store.init()


# ------------------------------------------------------------------ 模型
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
    public_url: str | None = None
    api_url: str | None = None
    token: str | None = None
    default_proxy_pool: str | None = None
    proxy_mode: str | None = None          # all | split
    default_polite_delay: float | None = None
    default_headless: bool | None = None
    setup_done: bool | None = None


class HeartbeatIn(BaseModel):
    status: str = "idle"
    current_job: str = ""
    proxy: str = ""
    host: str = ""
    pid: int | None = None
    note: str = ""
    os: str = ""
    version: str = ""


class VerifyIn(BaseModel):
    token: str = ""


# ------------------------------------------------------------------ 配置解析
def _defaults() -> dict[str, Any]:
    """服务端默认值：注册中心页里配的优先，没配就回落到 .env 那套。"""
    cfg = registry_cfg.load()
    pool = (cfg.get("default_proxy_pool") or "").strip()
    if not pool:
        pool = ",".join(settings.proxy_pool) if settings.proxy_pool else settings.proxy_default
    delay = cfg.get("default_polite_delay")
    headless = cfg.get("default_headless")
    return {
        "proxy_pool": pool,
        "polite_delay": float(settings.polite_delay if delay is None else delay),
        "headless": bool(settings.headless if headless is None else headless),
    }


def _pool_entries() -> list[str]:
    """共享出口池：一行一个，也接受逗号 / 分号分隔（和 .env 的写法一致）。"""
    raw = _defaults()["proxy_pool"]
    return [p.strip() for p in re.split(r"[\n,;]+", raw or "") if p.strip()]


def _assign_mode() -> str:
    return "split" if (registry_cfg.load().get("proxy_mode") or "all") == "split" else "all"


def assign_map() -> dict[str, list[str]]:
    """每个节点分到哪几条出口。

    all   —— 每台机器都拿到整池（适合「一个本地代理网关，各节点自己轮换」）；
    split —— 按 node_id 排序后均分，互不重叠（同一个出口 IP 被两台机器同时打，
             是最容易触发风控的用法）。
    机器多于出口时循环共用，页面上会标出来，不做静默降级。
    分配是纯函数：同样的节点 + 同样的池子，结果稳定，节点端不需要记任何状态。
    """
    pool = _pool_entries()
    nodes = sorted({r["node_id"] for r in store.list_node_configs()})
    if not pool or not nodes:
        return {}
    if _assign_mode() != "split":
        return {n: list(pool) for n in nodes}
    k, m = len(nodes), len(pool)
    out: dict[str, list[str]] = {}
    if m >= k:
        base, extra = divmod(m, k)
        i = 0
        for idx, n in enumerate(nodes):
            size = base + (1 if idx < extra else 0)
            out[n] = pool[i:i + size]
            i += size
    else:
        for idx, n in enumerate(nodes):
            out[n] = [pool[idx % m]]
    return out


def resolve(row: dict[str, Any] | None, node_id: str = "") -> dict[str, Any]:
    """「默认 + 节点覆盖」合并，并标出哪些字段是继承来的。"""
    out = _defaults()
    nid = (node_id or (row or {}).get("node_id") or "").strip()
    inherited: list[str] = []
    if row:
        if row.get("polite_delay") is None:
            inherited.append("polite_delay")
        else:
            out["polite_delay"] = float(row["polite_delay"])

        if row.get("headless") is None:
            inherited.append("headless")
        else:
            out["headless"] = bool(row["headless"])

        out["enabled"] = bool(row.get("enabled", 1))
        out["version"] = int(row.get("config_version") or 1)
        out["note"] = row.get("note") or ""
    else:
        inherited = ["polite_delay", "headless"]
        out["enabled"] = True
        out["version"] = 0
        out["note"] = ""

    # 出口三选一：节点单独指定 > 共享池按节点分配 > 服务端默认整池。
    # 节点自带的出口永远优先：代理常常只能在自己的网络里用（家宽 / 本地网关）。
    own = ((row or {}).get("proxy_pool") or "").strip()
    source = "default"
    if own:
        out["proxy_pool"] = own
        source = "own"
    else:
        inherited.append("proxy_pool")
        if _assign_mode() == "split" and nid:
            got = assign_map().get(nid) or []
            if got:
                out["proxy_pool"] = "\n".join(got)
                source = "assigned"

    out["inherited"] = inherited
    out["proxy_source"] = source
    out["proxy_mode"] = _assign_mode()
    out["proxy_count"] = len([p for p in re.split(r"[\n,;]+", out["proxy_pool"] or "") if p.strip()])
    out["pool_size"] = len(_pool_entries())
    # 业务端地址随配置一起下发：节点不用再记第二个参数，改了地址 15 秒内生效
    out["api_url"] = registry_cfg.api_base()
    return out


def _auth(request: Request) -> None:
    import hmac

    want = registry_cfg.token()
    got = (request.headers.get("x-node-token") or "").strip()
    if not want or not hmac.compare_digest(got, want):
        raise HTTPException(401, "节点令牌无效：启动参数 --token 与服务端注册中心页里的令牌不一致")


def _client_ip(request: Request) -> str:
    """节点真正的来源 IP。

    走管理端 / 节点接口（8777 / 8779）转发时，TCP 对端是回环，只有 X-Forwarded-For
    里才有那台机器的地址；直连 8778 时两者一致。
    """
    xff = (request.headers.get("x-forwarded-for") or "").split(",")[0].strip()
    if xff:
        return xff
    return request.client.host if request.client else ""


# ------------------------------------------------------------------ 基础
@app.get("/", response_class=HTMLResponse)
def index() -> str:
    """注册中心自己的状态页。

    它不是一个管理后台（改配置在业务端的「节点管理」页做），但把注册中心
    单独放到另一台机器时，总得有个能打开的地方确认「它活着、令牌是什么、
    谁连上来了、谁分到了哪个出口」。不引模板引擎，一页内联 HTML 足够。
    """
    cfg = registry_cfg.load()
    nodes = store.list_nodes(settings.node_lease_min)
    total = len(nodes)
    online = sum(1 for n in nodes if n["online"])
    cfgs = {r["node_id"]: r for r in store.list_node_configs()}
    assignment = assign_map()

    def exit_text(nid: str) -> str:
        """这条连接实际用几个出口：节点单独指定优先，其次共享池分配。"""
        own = ((cfgs.get(nid) or {}).get("proxy_pool") or "").strip()
        cnt = len([p for p in re.split(r"[\n,;]+", own) if p.strip()]) if own \
            else len(assignment.get(nid, []))
        return f"{cnt} 条" if cnt else "直连"

    rows = "".join(
        f"<tr><td><b>{n['node_id']}</b></td>"
        f"<td>{n.get('host') or '—'}</td>"
        f"<td><code>{n.get('ip') or '—'}</code></td>"
        f"<td>{n.get('os') or '—'}</td>"
        f"<td>{('v' + str(n['version'])) if n.get('version') else '—'}</td>"
        f"<td class='{'ok' if n['online'] else 'off'}'>{'在线' if n['online'] else '失联'}</td>"
        f"<td>{n.get('status') or '—'}</td>"
        f"<td>{n.get('current_job') or '—'}</td>"
        f"<td>{exit_text(n['node_id'])}</td>"
        f"<td>{n.get('age_s') if n.get('age_s') is not None else '—'}s</td>"
        f"<td>{n.get('first_seen') or '—'}</td></tr>"
        for n in nodes) or "<tr><td colspan='11' class='off'>还没有节点注册</td></tr>"
    done = bool(cfg.get("setup_done"))
    app_url = registry_cfg.api_base()
    one_door = registry_cfg.collapsed()
    if one_door:
        cmd_line = (f"python agent.py --server {registry_cfg.client_base(PORT)} "
                    f"--token &lt;令牌&gt; --node-id win-02")
    else:
        cmd_line = (f"python agent.py --server {registry_cfg.public_base(PORT)} "
                    f"--api {app_url} --token &lt;令牌&gt; --node-id win-02")

    pool = _pool_entries()
    mode = _assign_mode()
    if pool and mode == "split":
        by_proxy: dict[str, list[str]] = {p: [] for p in pool}
        for nid, got in assignment.items():
            for p in got:
                by_proxy.setdefault(p, []).append(nid)
        pool_rows = ""
        for p, ns in by_proxy.items():
            who = "、".join(ns) if ns else "<span class=off>未分配</span>"
            if len(ns) > 1:
                who += ' <span class="badge warn">共用</span>'
            pool_rows += f"<div class='kv'><span><code>{p}</code></span><b>{who}</b></div>"
        pool_note = f"按节点均分 · {len(pool)} 条出口 / {len(assignment)} 台机器"
    elif pool:
        pool_rows = f"<div class='kv'><span>下发方式</span><b>整池下发，每台机器都用这 {len(pool)} 条</b></div>"
        pool_note = f"整池下发 · {len(pool)} 条出口"
    else:
        pool_rows = "<div class='kv'><span>出口池</span><b class=off>未配置，节点一律直连</b></div>"
        pool_note = "未配置"

    return f"""<!DOCTYPE html><html lang="zh-CN"><head><meta charset="utf-8">
<title>Scope · 注册中心</title><meta name="viewport" content="width=device-width,initial-scale=1">
<style>
:root{{--bg:#0a0b10;--panel:#12141c;--line:#222736;--text:#e9edf6;--muted:#8b93a7;
--ok:#34d399;--warn:#fbbf24;--err:#f87171;--accent:#7c5cff}}
*{{box-sizing:border-box}}
body{{margin:0;background:var(--bg);color:var(--text);
font:14px/1.65 -apple-system,"Segoe UI","Microsoft YaHei",sans-serif;padding:34px 22px}}
.wrap{{max-width:1120px;margin:0 auto}}
.brand{{display:flex;align-items:center;gap:12px;margin-bottom:22px}}
.mark{{width:38px;height:38px;border-radius:11px;display:grid;place-items:center;font-weight:700;
color:#0b0d12;background:linear-gradient(140deg,var(--accent),#22d3ee)}}
h1{{font-size:17px;margin:0}} .sub{{color:var(--muted);font-size:12px;margin:2px 0 0}}
.panel{{background:var(--panel);border:1px solid var(--line);border-radius:12px;padding:16px 18px;margin-bottom:14px}}
.panel h2{{font-size:12.5px;margin:0 0 8px;color:var(--muted);font-weight:500}}
.kv{{display:flex;justify-content:space-between;gap:14px;padding:7px 0;font-size:12.5px;
border-bottom:1px solid rgba(34,39,54,.7)}} .kv:last-child{{border-bottom:none}}
.kv span{{color:var(--muted)}} .kv b{{font-weight:500;word-break:break-all;text-align:right}}
.tblwrap{{overflow-x:auto}}
table{{width:100%;border-collapse:collapse;font-size:12.5px;white-space:nowrap}}
th,td{{text-align:left;padding:8px 10px 8px 6px;border-bottom:1px solid rgba(34,39,54,.7)}}
th{{color:var(--muted);font-weight:500;font-size:11.5px}}
td.ok{{color:var(--ok)}} td.off{{color:var(--muted)}}
code{{background:rgba(255,255,255,.06);padding:2px 6px;border-radius:4px;
font-family:ui-monospace,Menlo,monospace;font-size:11.5px}}
.badge{{font-size:11px;padding:2px 9px;border-radius:99px;border:1px solid}}
.badge.ok{{color:var(--ok);border-color:rgba(52,211,153,.35);background:rgba(52,211,153,.08)}}
.badge.warn{{color:var(--warn);border-color:rgba(251,191,36,.35);background:rgba(251,191,36,.08)}}
.tip{{color:var(--muted);font-size:11.5px;line-height:1.75}}
a{{color:#8ab4ff}}
</style></head><body><div class="wrap">
<div class="brand"><div class="mark">R</div>
  <div><h1>Scope · 注册中心 <span class="badge ok">运行中</span></h1>
  <div class="sub">节点注册 / 心跳 / 配置下发 · 端口 {PORT} · 已运行 {int(time.time() - STARTED_AT) // 60} 分钟</div></div></div>

<div class="panel">
  <div class="kv"><span>节点</span><b>{online} 在线 / 共 {total} 台</b></div>
  <div class="kv"><span>节点接入地址</span><b><code>{registry_cfg.client_base(PORT)}</code></b></div>
  <div class="kv"><span>业务端地址</span><b><code>{app_url}</code></b></div>
  <div class="kv"><span>令牌</span><b><code>{registry_cfg.mask(registry_cfg.token())}</code></b></div>
  <div class="kv"><span>出口池</span><b>{pool_note}</b></div>
  <div class="kv"><span>初始化</span><b>{'已完成' if done else '待配置（打开业务端页面完成）'}</b></div>
</div>

<div class="panel">
  <h2>已注册的客户端（{total}）</h2>
  <div class="tblwrap"><table><thead><tr>
    <th>节点</th><th>主机</th><th>来源 IP</th><th>系统</th><th>客户端</th><th>状态</th>
    <th>当前动作</th><th>正在跑</th><th>出口</th><th>心跳</th><th>首次注册</th>
  </tr></thead><tbody>{rows}</tbody></table></div>
</div>

<div class="panel">
  <h2>出口分配</h2>
  {pool_rows}
</div>

<p class="tip">这个页面只读：改节点配置、加机器、改令牌/地址/出口池，在业务端的
<a href="{app_url}/#/registry">「节点管理」页</a>。<br>
节点命令：<code>{cmd_line}</code></p>
</div></body></html>"""


@app.get("/health")
def health() -> dict[str, Any]:
    cfg = registry_cfg.load()
    nodes = store.list_nodes(settings.node_lease_min)
    return {
        "ok": True,
        "service": "scope-registry",
        "port": PORT,
        "uptime_s": int(time.time() - STARTED_AT),
        "setup_done": bool(cfg.get("setup_done")),
        "token_set": bool((cfg.get("token") or "").strip()),
        "public_url": registry_cfg.public_base(PORT),
        "client_url": registry_cfg.client_base(PORT),
        "collapsed": registry_cfg.collapsed(),
        "lease_min": settings.node_lease_min,
        "nodes": len(nodes),
        "online": sum(1 for n in nodes if n["online"]),
    }


# ------------------------------------------------------------------ 初始化向导
@app.get("/api/registry/setup")
def get_setup() -> dict[str, Any]:
    """页面初始化时读这个：还没配好就把建议值一起给它。"""
    cfg = registry_cfg.load()
    tok = (cfg.get("token") or "").strip()
    return {
        "setup_done": bool(cfg.get("setup_done")),
        "public_url": cfg.get("public_url") or "",
        "suggested_url": registry_cfg.client_base(PORT),
        "effective_url": registry_cfg.client_base(PORT),
        "api_url": cfg.get("api_url") or "",
        "suggested_api_url": registry_cfg.suggest_api_url(),
        "effective_api_url": registry_cfg.api_base(),
        "collapsed": registry_cfg.collapsed(),     # true = 只有一个入口，不显示业务端地址
        "token": tok if not cfg.get("setup_done") else "",
        "token_masked": registry_cfg.mask(tok),
        "token_set": bool(tok),
        "default_proxy_pool": cfg.get("default_proxy_pool") or "",
        "proxy_mode": _assign_mode(),
        "pool_size": len(_pool_entries()),
        "default_polite_delay": cfg.get("default_polite_delay"),
        "default_headless": cfg.get("default_headless"),
        "port": PORT,
        "updated_at": cfg.get("updated_at", ""),
    }


@app.post("/api/registry/setup")
def post_setup(body: SetupIn) -> dict[str, Any]:
    """保存接入地址 / 令牌 / 默认出口池。第一次保存即视为初始化完成。"""
    kw = body.model_dump(exclude_none=True)
    kw.setdefault("setup_done", True)
    cfg = registry_cfg.save(**kw)
    try:
        store.add_log("nodes", "注册中心配置已更新"
                               f"（接入地址 {registry_cfg.client_base(PORT)}，"
                               f"{'令牌已更新' if body.token else '令牌未变'}）", "info")
    except Exception:  # noqa: BLE001
        pass
    return {"status": "saved", "setup": get_setup(), "updated_at": cfg.get("updated_at", "")}


# ------------------------------------------------------------------ 节点侧
@app.post("/api/nodes/register")
def node_register(body: RegisterIn, request: Request) -> dict[str, Any]:
    """节点上线自报家门。重复注册幂等：只更新心跳与主机信息。

    注册信息（主机名 / 来源 IP / 系统 / 客户端版本 / 首次注册时间）是页面上
    「这台机器是谁」的唯一依据，所以在这里落库，而不是只拼进 note。
    """
    _auth(request)
    node = (body.node_id or "").strip()[:60] or "unnamed"
    ip = _client_ip(request)
    store.ensure_node_config(node)
    store.node_heartbeat(node, status="idle", host=body.host or ip, ip=ip,
                         os_name=body.os, version=body.version, pid=body.pid,
                         note=f"注册 · {body.os}".strip(" ·"))
    cfg = resolve(store.get_node_config(node), node)
    return {"node_id": node, "version": cfg["version"], "config": cfg,
            "server": registry_cfg.client_base(PORT),
            "lease_min": settings.node_lease_min}


@app.get("/api/nodes/{node_id}/config")
def node_config(node_id: str, request: Request, version: int = 0) -> dict[str, Any]:
    """节点定期来问「配置变了没」。版本没变只回 changed=false。"""
    _auth(request)
    store.ensure_node_config(node_id)
    cfg = resolve(store.get_node_config(node_id), node_id)
    return {"node_id": node_id, "version": cfg["version"],
            "changed": cfg["version"] != version, "config": cfg}


@app.post("/api/nodes/{node_id}/heartbeat")
def node_heartbeat(node_id: str, body: HeartbeatIn, request: Request) -> dict[str, Any]:
    """节点每转一圈报一次。远端节点没有本地库，心跳只能走这里。"""
    _auth(request)
    ip = _client_ip(request)
    store.node_heartbeat(node_id, status=body.status, current_job=body.current_job,
                         proxy=body.proxy, host=body.host or ip, ip=ip, pid=body.pid,
                         note=body.note, os_name=body.os, version=body.version)
    return {"ok": True, "now": store.now()}


@app.post("/api/registry/verify")
def verify_token(body: VerifyIn) -> dict[str, Any]:
    """业务端与注册中心不同机时，用它确认节点令牌。

    这个接口本身不要求令牌——要验的就是令牌。只回答「对/不对」，
    不返回任何别的信息，避免变成令牌探测之外的旁路。
    """
    import hmac

    want = registry_cfg.token()
    got = (body.token or "").strip()
    return {"ok": bool(want) and bool(got) and hmac.compare_digest(got, want)}


def _probe_view(p: dict[str, Any] | None) -> dict[str, Any]:
    """把探针记录压成页面要的那几个字段。

    页面不需要知道 detail 里存了什么，只需要「哪层坏了、出口 IP、多久前」。
    stale 很重要：一条三小时前的「一切正常」比没有结论更容易误导人。
    """
    if not p:
        return {"state": "none"}
    return {
        "state": "stale" if p.get("stale") else (p.get("verdict") or "ok"),
        "age_s": p.get("age_s"),
        "local_ok": bool(p.get("local_ok")),
        "local_ms": p.get("local_ms") or 0,
        "exit_ok": bool(p.get("exit_ok")),
        "exit_ms": p.get("exit_ms") or 0,
        "exit_ip": p.get("exit_ip") or "",
        "exit_via": p.get("exit_via") or "",
        "prev_ip": p.get("prev_ip") or "",
        "drift": bool(p.get("prev_ip")) and p.get("prev_ip") != p.get("exit_ip"),
        "target_ok": bool(p.get("target_ok")),
        "target_ms": p.get("target_ms") or 0,
        "target_status": p.get("target_status") or 0,
        "note": p.get("note") or "",
        "ts": p.get("ts"),
    }


# ------------------------------------------------------------------ 管理端
@app.get("/api/registry/nodes")
def list_node_items() -> dict[str, Any]:
    """所有客户端 + 每台分到的出口。

    列表来自 nodes ∪ node_configs：注册过就一定出现，哪怕管理员还没给它建配置；
    反过来，预先建好配置但机器还没上线的记录也保留，方便按名字发命令。

    这个接口**只读**：早先它会对每个在线节点补一条空配置，注册中心刚重启、上一次
    进程的 WAL 句柄还没完全释放时，写入会偶发 `readonly database`，把整个列表打成
    500。读路径不该依赖写成功，所以缺配置行就按「全继承」渲染，等用户真去改时再建。
    """
    lease = settings.node_lease_min
    live = {n["node_id"]: n for n in store.list_nodes(lease)}
    rows = {r["node_id"]: r for r in store.list_node_configs()}
    probes = store.latest_probes()
    assignment = assign_map()
    items = []
    for nid in sorted(set(live) | set(rows)):
        row = rows.get(nid) or {
            "node_id": nid, "proxy_pool": "", "polite_delay": None, "headless": None,
            "enabled": 1, "note": "", "config_version": 0, "updated_at": None,
        }
        n = live.get(nid, {})
        cfg = resolve(row, nid)
        assigned = assignment.get(nid, [])
        items.append({
            "node_id": nid,
            "online": bool(n.get("online")),
            "age_s": n.get("age_s"),
            "status": n.get("status", ""),
            "current_job": n.get("current_job", ""),
            "reported_proxy": n.get("proxy", ""),
            # 注册信息：页面上的「这台机器是谁」全靠这几个字段
            "host": n.get("host", ""),
            "ip": n.get("ip", ""),
            "os": n.get("os", ""),
            "version": n.get("version", ""),
            "pid": n.get("pid"),
            "first_seen": n.get("first_seen") or "",
            "heartbeat_at": n.get("heartbeat_at") or "",
            "started_at": n.get("started_at") or "",
            "proxy_pool": row.get("proxy_pool") or "",
            "proxy_source": cfg["proxy_source"],      # own | assigned | default
            "assigned": assigned,
            "proxy_count": cfg["proxy_count"],
            "polite_delay": row.get("polite_delay"),
            "headless": row.get("headless"),
            "enabled": bool(row.get("enabled", 1)),
            "note": row.get("note", ""),
            "version_cfg": cfg["version"],
            "inherited": cfg["inherited"],
            "effective": {k: cfg[k] for k in ("proxy_pool", "polite_delay", "headless")},
            "updated_at": row.get("updated_at"),
            # 网络探针：心跳说「机器活着」，探针说「它能不能干活」
            "probe": _probe_view(probes.get(nid)),
        })
    pool = _pool_entries()
    by_proxy: dict[str, list[str]] = {p: [] for p in pool}
    for nid, got in assignment.items():
        for p in got:
            by_proxy.setdefault(p, []).append(nid)
    return {"items": items, "defaults": _defaults(),
            "pool": {
                "mode": _assign_mode(),
                "entries": pool,
                "assignment": assignment,
                "by_proxy": by_proxy,
                "shared": {p: nodes for p, nodes in by_proxy.items() if len(nodes) > 1},
            },
            "token_masked": registry_cfg.mask(registry_cfg.token()),
            "token_set": bool(registry_cfg.token()),
            "server": registry_cfg.client_base(PORT),
            "collapsed": registry_cfg.collapsed(),
            "api": registry_cfg.api_base(),
            "lease_min": lease,
            "setup_done": bool(registry_cfg.load().get("setup_done"))}


@app.delete("/api/registry/nodes/{node_id}")
def drop_node(node_id: str) -> dict[str, Any]:
    """把一台失联机器从列表里摘掉。

    只删注册痕迹与配置，不动它抓下来的作品和任务：错删了最多是重新注册一次，
    不会丢数据。在线节点也允许删（下次心跳会自己回来），但页面会先问一句。
    """
    store.drop_node(node_id)
    try:
        store.add_log("nodes", f"节点 {node_id} 已从注册中心移除", "warn")
    except Exception:  # noqa: BLE001
        pass
    return {"status": "dropped", "node_id": node_id}


@app.post("/api/registry/config")
def save_node_config(body: NodeConfigIn) -> dict[str, Any]:
    row = store.save_node_config(
        body.node_id, proxy_pool=body.proxy_pool, polite_delay=body.polite_delay,
        headless=body.headless, enabled=body.enabled, note=body.note)
    cfg = resolve(row, body.node_id)
    try:
        store.add_log("nodes", f"节点 {body.node_id} 配置更新到 v{cfg['version']}"
                               f"（{'启用' if cfg['enabled'] else '停用'}）", "info")
    except Exception:  # noqa: BLE001
        pass
    return {"status": "saved", "version": cfg["version"], "config": cfg}


@app.delete("/api/registry/config/{node_id}")
def reset_node_config(node_id: str) -> dict[str, Any]:
    store.delete_node_config(node_id)
    store.ensure_node_config(node_id)
    cfg = resolve(store.get_node_config(node_id), node_id)
    return {"status": "reset", "version": cfg["version"], "config": cfg}


def _is_local(request: Request) -> bool:
    """请求是不是从服务端本机发起的。

    令牌是「允许入队执行」的钥匙，页面上要能复制给新机器；但同一张页面
    局域网里谁都能打开。所以明文只给本机：远程请求一律只看到掩码。

    判断依据是业务端转发时写下的 X-Client-Local，而不是 X-Forwarded-For：
    XFF 是客户端可以自己填的头，伪造一个 127.0.0.1 就能把令牌骗走。
    """
    flag = (request.headers.get("x-client-local") or "").strip()
    if flag == "1":
        return True
    if flag == "0":
        return False
    ip = _client_ip(request)          # 直连 8778 时没有业务端签名，看真实对端
    return ip in ("", "127.0.0.1", "::1", "localhost")


@app.get("/api/registry/token")
def get_token(request: Request) -> dict[str, Any]:
    tok = registry_cfg.token()
    if _is_local(request):
        return {"token": tok, "masked": False}
    return {"token": registry_cfg.mask(tok), "masked": True,
            "hint": "远程访问只显示掩码；要复制完整令牌，请在服务端本机打开页面"}


@app.get("/api/registry/command")
def get_command(node_id: str, request: Request) -> dict[str, Any]:
    base = registry_cfg.client_base(PORT)
    api = registry_cfg.api_base()
    tok = registry_cfg.token()
    local = _is_local(request)
    # 远程只给掩码：命令里的令牌换成占位符，避免复制出去是一条连不上的命令
    shown = tok if local else "<令牌>"
    if registry_cfg.collapsed():
        # 收口模式只需要一个地址；令牌仍然要带，注册接口认它
        cmd = f'python agent.py --server {base} --token {shown} --node-id {node_id}'
    else:
        cmd = (f'python agent.py --server {base} --api {api} '
               f'--token {shown} --node-id {node_id}')
    return {"server": base, "api": api,
            "token": tok if local else registry_cfg.mask(tok),
            "masked": not local, "command": cmd}
