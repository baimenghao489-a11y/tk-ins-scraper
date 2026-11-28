"""OSS 异地备份：本地磁盘是主存储，OSS 只做第二份。

为什么不让 OSS 当主存储：
  现在播放走本地磁盘，Range 直读几十毫秒；换成 OSS 就变成公网回源，拖动进度条
  会是一串公网请求，还要出流量费。备份要解决的是「机器挂了、盘坏了，原片还能
  拿回来」，不是替代磁盘。

设计：
  - 单线程顺序上传，不跟采集抢网络；
  - 每个对象上传后回读 content-length 校验，避免「传上去是 0 字节」；
  - 失败退避重试 3 次，最终失败只记 oss_status='failed'，不影响本地数据；
  - 未配置时全部接口降级为 disabled，主流程完全不受影响。
"""
from __future__ import annotations

import logging
import threading
import time
from pathlib import Path
from typing import Any

from socialscrape.config import settings

from . import store

ROOT = Path(__file__).resolve().parents[1]
MIN_BYTES = 8 * 1024

log = logging.getLogger("backup")

_state: dict[str, Any] = {
    "running": False, "total": 0, "done": 0, "ok": 0, "fail": 0,
    "bytes": 0, "last_error": "", "started_at": 0.0, "finished_at": 0.0,
}
_lock = threading.RLock()
_bucket_obj: Any = None


def ready() -> tuple[bool, str]:
    return settings.oss_ready()


def _bucket() -> Any:
    global _bucket_obj
    with _lock:
        if _bucket_obj is not None:
            return _bucket_obj
        import oss2

        auth = oss2.Auth(settings.oss_key_id, settings.oss_key_secret)
        _bucket_obj = oss2.Bucket(auth, settings.oss_endpoint, settings.oss_bucket)
        return _bucket_obj


def key_for(platform: str, vid: str, suffix: str = ".mp4") -> str:
    return f"{settings.oss_prefix}/media/{platform}/{vid}{suffix}"


def thumb_key_for(platform: str, vid: str) -> str:
    return f"{settings.oss_prefix}/thumbs/{platform}/{vid}.jpg"


def _local(row: dict[str, Any]) -> Path | None:
    p = (row.get("media_path") or "").strip()
    if not p:
        return None
    path = Path(p)
    if not path.is_absolute():
        path = ROOT / path
    return path if path.exists() else None


def upload_one(row: dict[str, Any], log_fn=None) -> dict[str, Any]:
    """上传一条作品的原片（有封面就顺带传），返回结果字典。"""
    ok, why = ready()
    if not ok:
        return {"status": "disabled", "error": why}

    path = _local(row)
    if not path:
        store.set_oss(int(row["id"]), status="failed", error="本地文件不存在")
        return {"status": "failed", "error": "本地文件不存在"}

    size = path.stat().st_size
    if size < MIN_BYTES:
        store.set_oss(int(row["id"]), status="failed", error=f"文件过小（{size}B）")
        return {"status": "failed", "error": f"文件过小（{size}B）"}

    platform = row.get("platform") or "tiktok"
    vid = str(row.get("video_id") or row["id"])
    key = key_for(platform, vid)

    last = ""
    for attempt in range(1, 4):
        try:
            bk = _bucket()
            bk.put_object_from_file(key, str(path))
            remote = bk.head_object(key).content_length
            if int(remote) != size:
                raise RuntimeError(f"大小不一致：本地 {size} / 云端 {remote}")

            # 封面属于附属资源，失败不算本条失败
            tpath = ROOT / "out" / "media" / "thumbs" / f"{platform}_{vid}.jpg"
            if tpath.exists() and tpath.stat().st_size > 1024:
                try:
                    bk.put_object_from_file(thumb_key_for(platform, vid), str(tpath))
                except Exception:  # noqa: BLE001
                    pass

            store.set_oss(int(row["id"]), key=key, status="ok", size=size, clear_error=True)
            if settings.oss_delete_local:
                try:
                    path.unlink()          # 云端已校验通过，才允许释放本地磁盘
                except OSError:
                    pass
            if log_fn:
                log_fn(f"    ⇡ OSS 已备份 {key}（{size / 1048576:.1f}MB）")
            return {"status": "ok", "key": key, "bytes": size}
        except Exception as exc:  # noqa: BLE001
            last = f"{type(exc).__name__}: {str(exc)[:160]}"
            if attempt < 3:
                time.sleep(attempt * 2)

    store.set_oss(int(row["id"]), status="failed", error=last)
    _state["last_error"] = last
    log.warning("OSS 备份失败 %s: %s", vid, last)
    return {"status": "failed", "error": last}


def _run(limit: int, log_fn=None) -> None:
    rows = store.oss_pending(max(1, limit))
    with _lock:
        _state.update({"running": True, "total": len(rows), "done": 0, "ok": 0,
                       "fail": 0, "bytes": 0, "last_error": "", "started_at": time.time()})
    for row in rows:
        try:
            res = upload_one(row, log_fn)
        except Exception as exc:  # noqa: BLE001
            res = {"status": "failed", "error": str(exc)[:200]}
        with _lock:
            _state["done"] += 1
            if res.get("status") == "ok":
                _state["ok"] += 1
                _state["bytes"] += int(res.get("bytes") or 0)
            elif res.get("status") == "failed":
                _state["fail"] += 1
    with _lock:
        _state["running"] = False
        _state["finished_at"] = time.time()


def start(limit: int = 20, log_fn=None) -> dict[str, Any]:
    """后台起一批备份，立即返回；已有批次在跑时直接返回 busy。"""
    ok, why = ready()
    if not ok:
        return {"status": "disabled", "note": why}
    with _lock:
        if _state["running"]:
            return {"status": "busy", "done": _state["done"], "total": _state["total"]}
    pending = store.count_oss_pending()
    if pending == 0:
        return {"status": "empty", "note": "本地文件都已备份"}
    threading.Thread(target=_run, args=(limit, log_fn), name="oss-backup", daemon=True).start()
    return {"status": "started", "pending": pending, "limit": limit}


def auto_kick(limit: int = 20) -> None:
    """采集任务结束后自动补一批，失败静默（备份不该影响主流程）。"""
    if not settings.oss_auto:
        return
    try:
        start(limit)
    except Exception:  # noqa: BLE001
        pass


def status() -> dict[str, Any]:
    ok, why = ready()
    s = store.oss_stats()
    s.update({
        "ready": ok, "reason": why,
        "endpoint": settings.oss_endpoint, "bucket": settings.oss_bucket,
        "prefix": settings.oss_prefix, "delete_local": settings.oss_delete_local,
        "auto": settings.oss_auto, "batch": dict(_state),
    })
    return s


def probe() -> dict[str, Any]:
    """连通性自检：写一个 1KB 探针对象再删掉，确认 AK/权限/地域都对。"""
    ok, why = ready()
    if not ok:
        return {"ok": False, "error": why}
    key = f"{settings.oss_prefix}/_health/probe.txt"
    try:
        bk = _bucket()
        body = f"probe {time.strftime('%Y-%m-%d %H:%M:%S')}".encode()
        bk.put_object(key, body)
        size = bk.head_object(key).content_length
        bk.delete_object(key)
        return {"ok": size == len(body), "bytes": size, "endpoint": settings.oss_endpoint}
    except Exception as exc:  # noqa: BLE001
        return {"ok": False, "error": f"{type(exc).__name__}: {str(exc)[:200]}"}
