"""远端节点用的「store 替身」：函数名与 app/store.py 一致，实现走 HTTP。

为什么要做成模块替身而不是改 worker：
  worker 里几十处 `store.xxx` 已经跑得很稳，重写一遍等于把风险最高的部分
  推倒重来。这里保持同样的函数名，agent 启动时把 `worker.store` 换成这个
  模块，worker 一行不改就能在「没有本地库」的机器上跑。

哪些函数是真的实现了：
  get_job / update_job / next_targets / set_target / retry_target / touch_job
  add_log / upsert_video / replace_comments / set_media / claim_next_job
哪些是空实现（远端不该做的事）：
  stalled_jobs（本机看门狗，服务端有自己的 node-reaper）
  all_records（导出留在服务端做，远端只有自己的那一份）
"""
from __future__ import annotations

import time
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[1]

REMOTE = True                      # 让 worker 知道「这不是本地库」
BASE = ""
TOKEN = ""
NODE = ""                          # 领任务时要把自己是谁报上去，服务端据此记租约
BATCH = 20
LAST_QUEUE: dict[str, Any] = {}    # 最近一次领任务时服务端报的队列情况（本机页展示用）
LAST_PAUSE: dict[str, Any] = {}    # 服务端为什么暂时不发活（停用 / 探针失败）
_S = None                          # requests.Session


def configure(base: str, token: str, node: str = "") -> None:
    global BASE, TOKEN, NODE, _S
    import requests

    BASE = base.rstrip("/")
    TOKEN = token or ""
    NODE = node or NODE
    _S = requests.Session()
    _S.headers.update({"X-Node-Token": TOKEN})


def _s():
    if _S is None:
        raise RuntimeError("remote_store 还没 configure()")
    return _S


def _call(method: str, path: str, payload: dict | None = None,
          timeout: float = 30.0) -> dict[str, Any]:
    r = _s().request(method, BASE + path, json=payload, timeout=timeout)
    if r.status_code == 401:
        raise RuntimeError("业务端拒绝了节点令牌：检查 --token 是否与注册中心页里的一致")
    if r.status_code >= 400:
        detail = ""
        try:
            detail = r.json().get("detail") or ""
        except Exception:  # noqa: BLE001
            detail = r.text[:120]
        raise RuntimeError(f"{method} {path} -> HTTP {r.status_code}: {detail}")
    return r.json()


def now() -> str:
    return time.strftime("%Y-%m-%d %H:%M:%S")


def init() -> None:
    return None


# ------------------------------------------------------------------ 任务
def claim_next_job(node_id: str) -> dict[str, Any] | None:
    global LAST_QUEUE, LAST_PAUSE
    d = _call("POST", "/api/node/claim", {"node_id": node_id})
    LAST_QUEUE = d.get("queue") or {}
    # 服务端主动不发活（节点被停用 / 探针连续失败）时把原因带回来：
    # 否则节点那边只会显示「队列空」，运维会以为是没任务，实际是被暂停了。
    LAST_PAUSE = ({"reason": d.get("reason") or "disabled",
                   "note": d.get("note") or ""} if d.get("paused") else {})
    return d.get("job")


def get_job(jid: str) -> dict[str, Any] | None:
    try:
        return _call("GET", f"/api/node/jobs/{jid}")["job"]
    except RuntimeError as exc:
        if "404" in str(exc):
            return None
        raise


def update_job(jid: str, **fields: Any) -> None:
    if fields:
        _call("POST", f"/api/node/jobs/{jid}/patch", {"fields": fields})


def touch_job(jid: str) -> None:
    _call("POST", f"/api/node/jobs/{jid}/touch", {})


def next_targets(jid: str, node_id: str = "", limit: int = 0) -> list[dict[str, Any]]:
    """领一批待跑链接（会改状态、盖租约），不是「读全部待跑」。

    原来是 GET 出全部 pending，多台机器同时跑同一单时会抓到同一批链接。
    现在统一成 POST 领取：服务端原子地把这批改成 running 并记下是谁领的，
    别的机器再领就是下一批。
    """
    who = node_id or NODE
    if not who:
        return []
    d = _call("POST", f"/api/node/jobs/{jid}/targets",
              {"node_id": who, "limit": int(limit or BATCH)})
    return d.get("targets") or []


def release(node_id: str = "") -> list[dict[str, Any]]:
    """退出前把手上没跑完的链接退回去，别占着让看门狗等三分钟。"""
    try:
        d = _call("POST", "/api/node/release", {"node_id": node_id or NODE})
        return d.get("released") or []
    except Exception:  # noqa: BLE001
        return []


def sync_job_progress(jid: str) -> dict[str, Any]:
    """服务端在 set_target 里已经聚合过了，节点侧不用再算。"""
    return {}


def set_target(tid: int, status: str, error: str = "",
               videos: int | None = None) -> str:
    _call("POST", f"/api/node/targets/{tid}",
          {"status": status, "error": error, "videos": videos})
    return ""


def retry_target(tid: int) -> int:
    return int(_call("POST", f"/api/node/targets/{tid}/retry", {})["attempts"])


def stalled_jobs(minutes: int = 20) -> list[dict[str, Any]]:      # noqa: ARG001
    return []


def add_log(job_id: str, message: str, level: str = "info", node_id: str = "") -> None:
    # node_id 由服务端从这条请求的上下文里认，客户端自己传的只作兜底；
    # 这样 worker 里那句 `store.add_log(...)` 在本地和远端行为一致。
    try:
        _call("POST", f"/api/node/jobs/{job_id}/log",
              {"message": message, "level": level, "node": NODE or node_id})
    except Exception:  # noqa: BLE001
        pass                      # 日志不能反过来把采集搞挂


# ------------------------------------------------------------------ 结果
def upsert_video(rec: Any, job_id: str, target_id: int) -> int:
    from .store import VIDEO_COLS

    data = {k: getattr(rec, k, None) for k in VIDEO_COLS}
    data.pop("job_id", None)
    data.pop("target_id", None)
    return int(_call("POST", "/api/node/videos",
                     {"job_id": job_id, "target_id": target_id, "data": data})["id"])


def replace_comments(video_ref: int, video_id: str,
                     comments: Any) -> int:
    rows = list(comments)
    if not rows:
        return 0
    return int(_call("POST", f"/api/node/videos/{video_ref}/comments",
                     {"video_id": video_id, "comments": rows})["comments"])


def _upload(kind: str, platform: str, video_id: str, author: str, path: Path) -> dict[str, Any]:
    """把本地文件推回服务端。超时给得很宽：一条原片几十上百 MB。"""
    with open(path, "rb") as fh:
        r = _s().post(BASE + "/api/node/upload",
                      data={"kind": kind, "platform": platform,
                            "video_id": video_id, "author": author},
                      files={"file": (path.name, fh)}, timeout=1800)
    if r.status_code >= 400:
        raise RuntimeError(f"上传 {path.name} 失败：HTTP {r.status_code} {r.text[:120]}")
    return r.json()


def set_media(vid: int, *, path: str = "", size: int | None = None,
              status: str = "", error: str = "", video_url: str = "",
              thumb_url: str = "", clear_error: bool = False,
              platform: str = "", video_id: str = "") -> None:
    """先在本地把文件推回服务端，再更新媒体字段。

    推不回去就把这条标记成 failed，而不是把「本地有、服务端没有」的路径
    写进库——那种状态前端会一直 404，比直接失败更难查。
    """
    body: dict[str, Any] = {"size": size, "status": status, "error": error,
                            "video_url": video_url, "thumb_url": thumb_url}
    if path:
        p = Path(path)
        if not p.is_absolute():
            p = ROOT / path
        if p.exists():
            author = p.stem.rsplit("_", 1)[0] if "_" in p.stem else ""
            try:
                up = _upload("video", platform or "tiktok", video_id or p.stem.rsplit("_", 1)[-1],
                             author, p)
                body["path"] = up["path"]
                body["size"] = up["bytes"]
            except Exception as exc:  # noqa: BLE001
                body["status"] = "failed"
                body["error"] = f"上传到服务端失败：{str(exc)[:200]}"
        else:
            body["status"] = "failed"
            body["error"] = f"本地文件不存在：{path}"
    _call("POST", f"/api/node/videos/{vid}/media", body)


def push_thumbs(recs: Any) -> int:
    """封面单独补推：worker 里抓封面是顺手做的，返回值没人用，所以这里补一刀。"""
    from . import media

    n = 0
    for r in recs or []:
        try:
            p = media.thumb_file(r.video_id, r.platform)
            if not p:
                continue
            _upload("thumb", r.platform, r.video_id, getattr(r, "author", "") or "", p)
            n += 1
        except Exception:  # noqa: BLE001
            continue
    return n


def all_records(job_id: str = "") -> list[Any]:                    # noqa: ARG001
    return []
