"""执行面接口：给远端采集节点用的 HTTP 队列。

跨机执行原来的断点很具体：agent 用的是 `store.claim_next_job()`，读本机
SQLite。别的机器上没有这个库——于是「注册上了、配置也领到了，却永远领不到
任务」。这里把队列和回传都搬到 HTTP 上，而数据库仍然只有一份（业务端那台
机器的 SQLite），所以不需要 Postgres。

    agent  --POST /api/node/claim------>  业务端原子领取（UPDATE ... WHERE id=(子查询)）
    agent  --POST /api/node/jobs/... -->  进度、日志、目标状态
    agent  --POST /api/node/videos ---->  作品与评论（字段与本地入库完全一致）
    agent  --POST /api/node/upload ---->  原片 / 封面推回服务端

鉴权沿用注册中心那一个令牌（X-Node-Token）。业务端和注册中心同机时直接读
out/registry.json；不在一台机器上时向注册中心校验，结果缓存 2 分钟，
避免每写一条作品就多一次跨机往返。
"""
from __future__ import annotations

import hmac
import logging
import os
import time
from typing import Any

from fastapi import APIRouter, File, Form, HTTPException, Request, UploadFile
from pydantic import BaseModel

from . import media, store

log = logging.getLogger("app.node")

REGISTRY_URL = (os.getenv("REGISTRY_URL", "")
                or f"http://127.0.0.1:{os.getenv('REGISTRY_PORT', '8778')}").rstrip("/")

router = APIRouter(prefix="/api/node", tags=["node"])

# 远端节点每写一条作品都会带令牌，校验结果短缓存一下，别把这变成新的瓶颈
_VERIFIED: dict[str, Any] = {"token": "", "at": 0.0}


# ------------------------------------------------------------------ 鉴权
def _local_token() -> str:
    try:
        from . import registry_cfg

        return registry_cfg.token()
    except Exception:  # noqa: BLE001
        return ""


def _verify_remote(token: str) -> bool:
    """业务端和注册中心不在同一台机器时，问注册中心这个令牌对不对。"""
    import requests

    try:
        r = requests.post(REGISTRY_URL + "/api/registry/verify", json={"token": token}, timeout=4)
        return r.status_code == 200 and bool(r.json().get("ok"))
    except Exception as exc:  # noqa: BLE001
        log.warning("注册中心校验令牌失败：%s", exc)
        return False


def _auth(request: Request) -> str:
    got = (request.headers.get("x-node-token") or "").strip()
    if not got:
        raise HTTPException(401, "缺少 X-Node-Token：节点启动时要带 --token")
    want = _local_token()
    if want and hmac.compare_digest(got, want):
        return got
    now = time.time()
    if _VERIFIED["token"] and hmac.compare_digest(got, _VERIFIED["token"]) \
            and now - _VERIFIED["at"] < 120:
        return got
    if _verify_remote(got):
        _VERIFIED.update(token=got, at=now)
        return got
    raise HTTPException(401, "节点令牌无效：与注册中心页里的令牌不一致")


# ------------------------------------------------------------------ 模型
class ClaimIn(BaseModel):
    node_id: str


class TargetsIn(BaseModel):
    node_id: str
    limit: int = 20


class PatchIn(BaseModel):
    fields: dict[str, Any] = {}


class TouchIn(BaseModel):
    pass


class LogIn(BaseModel):
    message: str
    level: str = "info"
    node: str = ""          # 谁写的。缺了就只能记成「未知节点」，页面上照样能看


class TargetIn(BaseModel):
    status: str
    error: str = ""
    videos: int | None = None


class VideoIn(BaseModel):
    job_id: str
    target_id: int
    data: dict[str, Any]


class CommentsIn(BaseModel):
    video_id: str
    comments: list[dict[str, Any]] = []


class MediaIn(BaseModel):
    path: str = ""
    size: int | None = None
    status: str = ""
    error: str = ""
    video_url: str = ""
    thumb_url: str = ""


class ProbeIn(BaseModel):
    node_id: str
    result: dict[str, Any] = {}


# 远端允许改的任务字段。故意用白名单：这些是执行面该关心的，
# 别让人从外部把 params / total 之类的调度字段改掉。
_JOB_FIELDS = {"status", "started_at", "ended_at", "done", "note", "heartbeat_at", "node_id"}


# ------------------------------------------------------------------ 队列
@router.get("/ping")
def node_ping(request: Request) -> dict[str, Any]:
    """节点启动前探一下：业务端活着吗、令牌对吗、队列里有多少活。"""
    _auth(request)
    return {"ok": True, "queue": store.queue_depth(), "now": store.now()}


@router.post("/claim")
def node_claim(body: ClaimIn, request: Request) -> dict[str, Any]:
    """领一单「还有链接没跑完」的任务。

    注意这里不要求任务处于 queued：多台机器并行跑同一单，各自再去
    /jobs/{id}/targets 领批次，谁快谁多干。只有整单跑完才会退出 running。
    """
    _auth(request)
    node = (body.node_id or "").strip()[:60]
    if not node:
        raise HTTPException(400, "node_id 不能为空")
    cfg = store.get_node_config(node)
    if cfg and not int(cfg.get("enabled", 1)):
        return {"job": None, "paused": True, "queue": store.queue_depth(),
                "note": "服务端已停用该节点，不领新任务"}
    # 探针连续失败就暂时别发活：机器还活着（心跳正常）但出口不通，派给它
    # 只会把链接一条条跑成失败。判定规则在 probe.should_pause，含三条门槛。
    from . import probe as probe_mod

    st = store.probe_streak(node, 2)
    latest = store.latest_probes().get(node)
    pause, why = probe_mod.should_pause(latest, st, store.PROBE_STALE_S)
    if pause:
        return {"job": None, "paused": True, "reason": "probe",
                "queue": store.queue_depth(), "note": why, "probe": st}
    job = store.claim_next_job(node)
    return {"job": job, "paused": False, "queue": store.queue_depth()}


@router.post("/probe")
def node_probe_report(body: ProbeIn, request: Request) -> dict[str, Any]:
    """节点自己探测完网络后上报结果。

    为什么必须由节点探测：出口在采集机那台机器上。服务端去连 TikTok 只能
    证明「服务端能出网」，对采集机有没有出口毫无意义——这是探针最容易做错的地方。

    返回出口漂移和连续失败次数，节点可以据此立刻换出口（而不是等下一个人工指令）。
    """
    from . import probe as probe_mod

    _auth(request)
    node = (body.node_id or "").strip()[:60]
    if not node:
        raise HTTPException(400, "node_id 不能为空")
    res = body.result or {}
    if not res.get("local") and not res.get("exit"):
        raise HTTPException(400, "结果为空：至少要带 local / exit 两层")
    saved = store.save_probe(node, res)
    cur_ip = (res.get("exit") or {}).get("ip") or ""
    text = probe_mod.drift(saved["prev_ip"], cur_ip)
    # 漂移不写进任务的 logs 表：那里是按 job_id 检索的，塞全局事件会出现
    # 一堆「不属于任何任务」的行。历史上每条探针都留了 exit_ip，页面自己比对。
    return {"ok": True, "drift": text, "prev_ip": saved["prev_ip"],
            "streak": store.probe_streak(node)}


@router.post("/release")
def node_release(body: ClaimIn, request: Request) -> dict[str, Any]:
    """节点正常退出时，把手上没跑完的链接立刻退回队列。

    不调这个也行——心跳超时后看门狗会回收；但那样要白等两三分钟，
    而且页面上会先显示成「卡住了」。
    """
    _auth(request)
    node = (body.node_id or "").strip()[:60]
    if not node:
        raise HTTPException(400, "node_id 不能为空")
    return {"released": store.release_node_targets(node, f"节点 {node} 退出，任务退回队列")}


@router.get("/jobs/{jid}")
def job_get(jid: str, request: Request) -> dict[str, Any]:
    _auth(request)
    job = store.get_job(jid)
    if not job:
        raise HTTPException(404, f"任务 {jid} 不存在")
    return {"job": job}


@router.get("/jobs/{jid}/targets")
def job_targets(jid: str, request: Request) -> dict[str, Any]:
    """只读：看还有哪些待跑（调试用，不领走）。"""
    _auth(request)
    return {"targets": store.next_targets(jid)}


@router.post("/jobs/{jid}/targets")
def job_claim_targets(jid: str, body: TargetsIn, request: Request) -> dict[str, Any]:
    """领一批待跑链接：原子改成 running 并记下是哪台机器领走的。

    节点侧 worker 每跑完一批就来领下一批，所以「任务量几千条」不会压在一台
    机器上；某台机器半路挂了，服务端只回收它手上这一批，其余仍由别人跑。
    """
    _auth(request)
    node = (body.node_id or "").strip()[:60]
    if not node:
        raise HTTPException(400, "node_id 不能为空")
    rows = store.next_targets(jid, node, max(1, min(int(body.limit or 20), 200)))
    return {"targets": rows, "queue": store.queue_depth()}


@router.post("/jobs/{jid}/patch")
def job_patch(jid: str, body: PatchIn, request: Request) -> dict[str, Any]:
    """更新任务进度。字段白名单，其余忽略。"""
    _auth(request)
    kw = {k: v for k, v in (body.fields or {}).items() if k in _JOB_FIELDS}
    if kw:
        store.update_job(jid, **kw)
    return {"ok": True, "changed": sorted(kw)}


@router.post("/jobs/{jid}/touch")
def job_touch(jid: str, request: Request) -> dict[str, Any]:
    _auth(request)
    store.touch_job(jid)
    return {"ok": True}


@router.post("/jobs/{jid}/log")
def job_log(jid: str, body: LogIn, request: Request) -> dict[str, Any]:
    """远端节点的日志进同一条 SSE 流，但带上 node_id——
    不然三千条链接并联跑起来，报错后不知道该远程登哪台机器。"""
    _auth(request)
    store.add_log(jid, body.message[:2000],
                  body.level if body.level in ("info", "warn", "error") else "info",
                  node_id=(body.node or "")[:64])
    return {"ok": True}


@router.post("/targets/{tid}")
def target_set(tid: int, body: TargetIn, request: Request) -> dict[str, Any]:
    _auth(request)
    store.set_target(tid, body.status, body.error, body.videos)
    return {"ok": True}


@router.post("/targets/{tid}/retry")
def target_retry(tid: int, request: Request) -> dict[str, Any]:
    _auth(request)
    return {"attempts": store.retry_target(tid)}


# ------------------------------------------------------------------ 结果
@router.post("/videos")
def video_upsert(body: VideoIn, request: Request) -> dict[str, Any]:
    """远端抓到的作品写回服务端库，返回 videos.id（后续评论/媒体要用）。"""
    _auth(request)
    data = dict(body.data or {})
    data["job_id"], data["target_id"] = body.job_id, body.target_id
    if not data.get("platform") or not (data.get("video_id") or data.get("url")):
        raise HTTPException(400, "作品缺少 platform / video_id")
    vid = store.upsert_video_data(data)
    return {"id": vid}


@router.post("/videos/{vid}/comments")
def video_comments(vid: int, body: CommentsIn, request: Request) -> dict[str, Any]:
    _auth(request)
    n = store.replace_comments(vid, body.video_id, body.comments)
    return {"ok": True, "comments": n}


@router.post("/videos/{vid}/media")
def video_media(vid: int, body: MediaIn, request: Request) -> dict[str, Any]:
    _auth(request)
    store.set_media(vid, path=body.path, size=body.size, status=body.status,
                    error=body.error, video_url=body.video_url, thumb_url=body.thumb_url)
    return {"ok": True}


@router.post("/upload")
def node_upload(request: Request,
                file: UploadFile = File(...),
                kind: str = Form("video"),
                platform: str = Form("tiktok"),
                video_id: str = Form(""),
                author: str = Form("")) -> dict[str, Any]:
    """远端节点的原片 / 封面推回来，落到与本地下载完全相同的位置。"""
    _auth(request)
    if not video_id:
        raise HTTPException(400, "缺少 video_id")
    try:
        res = media.adopt_stream(platform, video_id, author, file.file,
                                 kind="thumb" if kind == "thumb" else "video")
    except ValueError as exc:
        raise HTTPException(400, str(exc)) from exc
    finally:
        try:
            file.file.close()
        except Exception:  # noqa: BLE001
            pass
    return res
