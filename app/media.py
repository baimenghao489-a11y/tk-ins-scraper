"""视频 / 封面落盘。

三条通道，按可靠性排序：
  1. 抓取时截获的直链（playAddr / video_versions）——最快，但签名有时效；
  2. 直链失效时回浏览器/接口现取一次新直链（TikTok 走视频页 XHR，IG 走 media/info）；
  3. 仍失败则交给 yt-dlp 兜底（它对平台改版最不敏感，但慢）。

所有文件都落在 out/media/ 下，库里只存相对路径，换机器不受影响。
"""
from __future__ import annotations

import os
import re
import shutil
import time
from pathlib import Path
from typing import Any

import requests

ROOT = Path(__file__).resolve().parents[1]
MEDIA_DIR = ROOT / "out" / "media"
THUMB_DIR = MEDIA_DIR / "thumbs"

UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
      "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36")

MAX_BYTES = 400 * 1024 * 1024        # 单条 400MB 上限，防跑飞
MIN_BYTES = 8 * 1024                 # 小于 8KB 基本是错误页


def _safe(name: str, fallback: str) -> str:
    name = re.sub(r"[^\w.\-]+", "_", (name or "").strip())[:40].strip("._")
    return name or fallback


def adopt_stream(platform: str, video_id: str, author: str, src: Any,
                 kind: str = "video") -> dict[str, Any]:
    """接收远端节点上传的文件，落到本机与 grab()/thumb() 完全相同的位置。

    远端机器上抓到的原片只有它自己能看到。与其让页面去那台机器取，
    不如让它在下载完就推回来——路径规则复用这里的，前端播放逻辑不用改。

    src 是二进制文件对象（FastAPI 的 UploadFile.file 或普通 file）。
    先写 .part 再原子替换，避免别处读到半个文件。
    """
    safe_vid = _safe(str(video_id), "unknown")
    if kind == "thumb":
        dest = THUMB_DIR / f"{_safe(platform, 'x')}_{safe_vid}.jpg"
    else:
        dest = MEDIA_DIR / _safe(platform, "tiktok") / f"{_safe(author, 'unknown')}_{safe_vid}.mp4"
    dest.parent.mkdir(parents=True, exist_ok=True)
    tmp = dest.with_suffix(dest.suffix + ".part")
    with open(tmp, "wb") as fh:
        shutil.copyfileobj(src, fh, 1024 * 1024)
    if tmp.stat().st_size < (MIN_BYTES if kind == "video" else 1024):
        tmp.unlink(missing_ok=True)
        raise ValueError(f"文件太小（{tmp.name}），可能不是有效内容")
    os.replace(tmp, dest)
    return {"path": dest.relative_to(ROOT).as_posix(), "bytes": dest.stat().st_size}


def _proxy() -> dict[str, str] | None:
    from socialscrape.config import settings

    return {"http": settings.proxy, "https": settings.proxy} if settings.proxy else None


def _http_download(url: str, dest: Path, referer: str = "", extra: dict[str, str] | None = None) -> int:
    headers = {"User-Agent": UA, "Accept": "*/*"}
    if referer:
        headers["Referer"] = referer
    headers.update(extra or {})
    dest.parent.mkdir(parents=True, exist_ok=True)
    tmp = dest.with_suffix(dest.suffix + ".part")

    with requests.get(url, headers=headers, stream=True, timeout=(10, 90),
                      proxies=_proxy(), allow_redirects=True) as r:
        if r.status_code not in (200, 206):
            raise RuntimeError(f"HTTP {r.status_code}")
        ctype = (r.headers.get("content-type") or "").lower()
        if "text/html" in ctype or "application/json" in ctype:
            raise RuntimeError(f"返回的不是视频（{ctype}）")

        size = 0
        with tmp.open("wb") as f:
            for chunk in r.iter_content(chunk_size=256 * 1024):
                if not chunk:
                    continue
                f.write(chunk)
                size += len(chunk)
                if size > MAX_BYTES:
                    raise RuntimeError("超过 400MB 上限")
    if size < MIN_BYTES:
        tmp.unlink(missing_ok=True)
        raise RuntimeError(f"文件过小（{size}B），可能被拦截")
    tmp.replace(dest)
    return size


def _ytdlp(url: str, dest: Path, cookiefile: str = "") -> int:
    import yt_dlp

    dest.parent.mkdir(parents=True, exist_ok=True)
    opts: dict[str, Any] = {
        "outtmpl": str(dest.with_suffix("")) + ".%(ext)s",
        "quiet": True, "no_warnings": True, "noprogress": True,
        "nocheckcertificate": True, "retries": 2,
        "format": "mp4/bv*+ba/b",
    }
    if _proxy():
        opts["proxy"] = _proxy()["http"]
    if cookiefile and Path(cookiefile).exists():
        opts["cookiefile"] = cookiefile
    with yt_dlp.YoutubeDL(opts) as ydl:
        ydl.download([url])

    made = [p for p in dest.parent.glob(dest.stem + ".*") if p.suffix != ".part"]
    if not made:
        raise RuntimeError("yt-dlp 未产出文件")
    made[0].replace(dest)
    return dest.stat().st_size


def _cookie_file(name: str) -> str:
    p = ROOT / "sessions" / name
    return str(p) if p.exists() else ""


# ------------------------------------------------------------------ 公开入口
def grab(rec: dict[str, Any], log=print) -> dict[str, Any]:
    """按一条作品记录下载视频与封面。

    rec 需含 platform / video_id / author / url / video_url / thumb_url。
    返回 {status, path, bytes, error, video_url, thumb_path}。
    """
    platform = rec.get("platform") or "tiktok"
    vid = str(rec.get("video_id") or "").strip()
    if not vid:
        return {"status": "skipped", "error": "没有 video_id"}

    author = _safe(rec.get("author") or "", platform)
    sub = MEDIA_DIR / platform
    dest = sub / f"{author}_{vid}.mp4"
    rel = dest.relative_to(ROOT).as_posix()

    if dest.exists() and dest.stat().st_size > MIN_BYTES:
        _try_thumb(platform, vid, rec.get("thumb_url") or "")
        return {"status": "ok", "path": rel, "bytes": dest.stat().st_size,
                "video_url": rec.get("video_url") or "", "error": ""}

    errors: list[str] = []
    direct = (rec.get("video_url") or "").strip()
    referer = "https://www.tiktok.com/" if platform == "tiktok" else "https://www.instagram.com/"

    if direct:
        try:
            size = _http_download(direct, dest, referer)
            _try_thumb(platform, vid, rec.get("thumb_url") or "")
            return {"status": "ok", "path": rel, "bytes": size, "video_url": direct, "error": ""}
        except Exception as exc:  # noqa: BLE001
            errors.append(f"直链: {str(exc)[:120]}")
            log(f"    直链下载失败（{str(exc)[:60]}），尝试刷新地址…")

    # 通道 2：现取新直链
    fresh, fresh_thumb = "", ""
    try:
        if platform == "tiktok":
            from socialscrape.browser import media_urls, tiktok_video_struct

            item = tiktok_video_struct(rec.get("url", ""))
            fresh, fresh_thumb = media_urls(item)
        else:
            from socialscrape.instagram import _fetch_via_webapi, shortcode_to_pk

            code = vid
            rec2 = _fetch_via_webapi(rec.get("url", ""), "tmp", 0)
            fresh = rec2.video_url
            fresh_thumb = rec2.thumb_url
            _ = shortcode_to_pk(code)
        if fresh:
            size = _http_download(fresh, dest, referer)
            _try_thumb(platform, vid, fresh_thumb or rec.get("thumb_url") or "")
            return {"status": "ok", "path": rel, "bytes": size, "video_url": fresh, "error": ""}
    except Exception as exc:  # noqa: BLE001
        errors.append(f"刷新直链: {str(exc)[:120]}")

    # 通道 3：yt-dlp
    try:
        cf = _cookie_file("instagram_cookies.txt" if platform == "instagram" else "tiktok_cookies.txt")
        size = _ytdlp(rec.get("url", ""), dest, cf)
        _try_thumb(platform, vid, fresh_thumb or rec.get("thumb_url") or "")
        return {"status": "ok", "path": rel, "bytes": size, "video_url": fresh, "error": ""}
    except Exception as exc:  # noqa: BLE001
        errors.append(f"yt-dlp: {str(exc)[:160]}")

    return {"status": "failed", "path": "", "bytes": None,
            "video_url": fresh, "error": " | ".join(errors)[:400]}


def _try_thumb(platform: str, vid: str, url: str) -> str:
    """封面失败不能影响视频本身的成败判定，所以单独兜一层。"""
    try:
        return thumb(platform, vid, url)
    except Exception:  # noqa: BLE001
        return ""


def thumb(platform: str, vid: str, url: str) -> str:
    """封面：能下就下（本地可预览），下不动就留空，由前端画渐变占位。"""
    if not url:
        return ""
    dest = THUMB_DIR / f"{platform}_{vid}.jpg"
    if dest.exists() and dest.stat().st_size > 1024:
        return dest.relative_to(ROOT).as_posix()
    try:
        _http_download(url, dest, "https://www.tiktok.com/" if platform == "tiktok" else "https://www.instagram.com/")
        return dest.relative_to(ROOT).as_posix()
    except Exception:  # noqa: BLE001
        return ""


def media_file(video_id: str, platform: str) -> Path | None:
    """按 id 找已下载文件（前端播放用）。"""
    d = MEDIA_DIR / platform
    for p in d.glob(f"*_{video_id}.mp4"):
        if p.exists():
            return p
    return None


def thumb_file(video_id: str, platform: str) -> Path | None:
    p = THUMB_DIR / f"{platform}_{video_id}.jpg"
    return p if p.exists() else None


def disk_usage() -> dict[str, int]:
    total, count = 0, 0
    if MEDIA_DIR.exists():
        for p in MEDIA_DIR.rglob("*"):
            if p.is_file():
                total += p.stat().st_size
                count += 1
    return {"bytes": total, "files": count}


# ------------------------------------------------------------------ 校验
_FTYP = (b"ftyp", b"moov", b"mdat")          # mp4 常见起始 box
_WEBM = b"\x1a\x45\xdf\xa3"                  # EBML（webm/mkv）


def _looks_like_video(p: Path) -> bool:
    """只看文件头，不调 ffprobe —— 153 条要跑到秒级。"""
    try:
        with p.open("rb") as f:
            head = f.read(16)
    except OSError:
        return False
    if head[:4] == _WEBM:
        return True
    return any(tag in head[:12] for tag in _FTYP)


def verify_one(platform: str, vid: str, path: str, size: int | None) -> dict[str, Any]:
    """核对一条记录与磁盘文件是否对得上。

    state 取值：
      ok         文件和记录都正常
      missing    库里说有、磁盘上找不到
      broken     文件在，但大小/文件头不对（多半是下到一半或存了错误页）
      size_diff  大小和记录差得较多（可能被别的文件覆盖）
      relinked   记录里的路径失效（换机器/换盘），但按 id 在 media/ 下又找到了
      untried    从没尝试下载（media_status 为空）
    """
    if not path:
        return {"state": "untried", "path": "", "bytes": 0}
    p = Path(path)
    if not p.is_absolute():
        p = ROOT / p
    if not p.exists():
        alt = media_file(vid, platform)
        if alt:
            return {"state": "relinked", "path": str(alt), "bytes": alt.stat().st_size}
        return {"state": "missing", "path": "", "bytes": 0}
    real = p.stat().st_size
    if real < MIN_BYTES:
        return {"state": "broken", "path": str(p), "bytes": real,
                "why": f"只有 {real} 字节，多半是错误页"}
    if not _looks_like_video(p):
        return {"state": "broken", "path": str(p), "bytes": real, "why": "文件头不是 mp4/webm"}
    if size and abs(real - int(size)) > 4096:
        return {"state": "size_diff", "path": str(p), "bytes": real,
                "why": f"记录 {int(size)} vs 实际 {real}"}
    return {"state": "ok", "path": str(p), "bytes": real}


def orphan_files(referenced: set[str]) -> list[Path]:
    """media/ 下有、但库里没记录的视频文件（例如换库、手工拷进来的）。"""
    out: list[Path] = []
    if not MEDIA_DIR.exists():
        return out
    for p in MEDIA_DIR.rglob("*"):
        if p.is_file() and p.suffix.lower() in (".mp4", ".webm", ".mkv") \
                and p.parent.name != "thumbs":
            if str(p.resolve()) not in referenced:
                out.append(p)
    return out


def cleanup_parts(max_age_h: float = 6.0) -> int:
    """清理上次崩溃/强杀留下的半截下载文件。

    .part 是「先写临时文件再原子改名」的中间态，正常流程不会留下；
    一旦进程被强杀，它们会一直占着磁盘且永远不会被复用。
    """
    n = 0
    if not MEDIA_DIR.exists():
        return n
    cutoff = time.time() - max_age_h * 3600
    for p in MEDIA_DIR.rglob("*.part"):
        try:
            if p.stat().st_mtime < cutoff:
                p.unlink()
                n += 1
        except OSError:
            continue
    return n
