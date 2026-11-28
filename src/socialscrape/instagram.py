"""Instagram 抓取：多级降级通道。

L0  Web 内部接口（登录 cookie + x-ig-app-id）→ 播放量/点赞/评论数/评论正文，最完整
L1  instagrapi（sessionid）→ 曾是最全通道，但 IG 改版后 media/info 返回 400、GraphQL doc_id 失效
L2  真实浏览器 og:description（免登录）→ 点赞/评论数/时间，无播放量
L3  yt-dlp（免登录）→ 部分指标，无评论正文
L4  embed 页正则（多数已失效，仅兜底）
"""
from __future__ import annotations

import json
import re
from typing import Any

import requests

from .config import ROOT, settings
from .models import VideoRecord
from .utils import log, parse_count

UA = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
)
_RE_SHORTCODE = re.compile(r"instagram\.com/(?:reel|reels|p|tv)/([A-Za-z0-9_-]+)")


def shortcode_from_url(url: str) -> str:
    m = _RE_SHORTCODE.search(url)
    return m.group(1) if m else ""


# ------------------------------------------------- L0 IG Web 内部接口（首选）
# shortcode 与 media_id 是同一串数字的两种进制，IG 用 base64 变体编码
_IG_ALPHABET = "ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789-_"
_IG_APP_ID = "936619743392459"     # 网页版固定 app id


def shortcode_to_pk(shortcode: str) -> int:
    pk = 0
    for ch in shortcode:
        pk = pk * 64 + _IG_ALPHABET.index(ch)
    return pk


def _load_cookies() -> list[dict]:
    """优先用 login.py 落盘的完整 cookie（含 csrftoken），否则退回 .env 里的 sessionid。"""
    p = ROOT / "sessions" / "instagram_cookies.json"
    if p.exists():
        try:
            return json.loads(p.read_text(encoding="utf-8"))
        except Exception:  # noqa: BLE001
            pass
    if settings.ig_sessionid:
        return [{"name": "sessionid", "value": settings.ig_sessionid,
                 "domain": ".instagram.com", "path": "/"}]
    return []


def _web_session() -> requests.Session:
    s = requests.Session()
    s.headers.update({"User-Agent": UA, "Accept-Language": "en-US,en;q=0.9"})
    if settings.proxy:
        s.proxies = {"http": settings.proxy, "https": settings.proxy}
    for c in _load_cookies():
        try:
            s.cookies.set(c["name"], c.get("value", ""),
                          domain=c.get("domain") or ".instagram.com",
                          path=c.get("path") or "/")
        except Exception:  # noqa: BLE001
            continue

    # csrftoken 是评论接口的硬门槛：只有 sessionid 时先访问一次首页把它领回来
    if not any(c.name == "csrftoken" for c in s.cookies):
        try:
            s.get("https://www.instagram.com/", timeout=20)
        except Exception as exc:  # noqa: BLE001
            log.debug("  取 csrftoken 失败：%s", exc)
    return s


def _web_headers(s: requests.Session, shortcode: str) -> dict[str, str]:
    """这组头是实测出来的最小可用集合。

    少任何一个（尤其是 x-csrftoken / x-ig-www-claim / x-asbd-id），
    评论接口都会退化成返回 550KB 的 HTML，而不是 JSON。
    """
    csrf = next((c.value for c in s.cookies if c.name == "csrftoken"), "")
    return {
        "Accept": "*/*",
        "Referer": f"https://www.instagram.com/reel/{shortcode}/",
        "Origin": "https://www.instagram.com",
        "x-ig-app-id": _IG_APP_ID,
        "x-csrftoken": csrf,
        "x-requested-with": "XMLHttpRequest",
        "x-ig-www-claim": "0",
        "x-asbd-id": "129477",
        "sec-fetch-site": "same-origin",
        "sec-fetch-mode": "cors",
        "sec-fetch-dest": "empty",
    }


def _ig_media_urls(it: dict[str, Any]) -> tuple[str, str]:
    """取 IG 作品的视频直链与封面。

    webapi 的 video_versions 只在登录态下返回；图片帖（非 Reel）没有 video_versions，
    这时只留封面，由下载层判定为「无视频」。
    """
    play = ""
    for v in (it.get("video_versions") or []):
        u = (v or {}).get("url") or ""
        if u:
            play = u
            break
    thumb = ""
    for c in ((it.get("image_versions2") or {}).get("candidates") or []):
        u = (c or {}).get("url") or ""
        if u:
            thumb = u          # 第一个通常分辨率最高
            break
    return play, thumb


def _fetch_via_webapi(url: str, brand: str, comments_n: int = 20) -> VideoRecord:
    shortcode = shortcode_from_url(url)
    if not shortcode:
        raise ValueError("URL 里找不到 shortcode")
    if not _load_cookies():
        raise RuntimeError("没有 IG 登录态，L0 不可用")

    s = _web_session()
    h = _web_headers(s, shortcode)
    pk = shortcode_to_pk(shortcode)

    r = s.get(f"https://www.instagram.com/api/v1/media/{pk}/info/", headers=h, timeout=25)
    if r.status_code != 200 or not r.text.strip().startswith("{"):
        raise RuntimeError(f"media/info 返回 {r.status_code}")
    items = (r.json() or {}).get("items") or []
    if not items:
        raise RuntimeError("media/info 没有 items（可能已删除/私密）")
    it = items[0]

    user = it.get("user") or {}
    play, thumb = _ig_media_urls(it)
    rec = VideoRecord(
        platform="instagram", brand=brand, url=url,
        video_id=it.get("code") or shortcode,
        author=user.get("username") or "",
        author_followers=parse_count(user.get("follower_count")),
        caption=((it.get("caption") or {}).get("text") or ""),
        published_ts=it.get("taken_at") or 0,
        duration_s=float(it.get("video_duration") or 0) or None,
        play_count=it.get("play_count") or it.get("view_count"),
        like_count=it.get("like_count"),
        comment_count=it.get("comment_count"),
        share_count=it.get("share_count"),
        collect_count=it.get("save_count"),
        video_url=play,
        thumb_url=thumb,
        method="ig.webapi",
    )

    if comments_n:
        rec.comments = _web_comments(s, h, pk, comments_n)
    return rec.finalize()


def _web_comments(s: requests.Session, h: dict[str, str], pk: int, want: int) -> list[dict[str, Any]]:
    """取评论正文。next_max_id 翻页，拿满 want 条即停。"""
    out: list[dict[str, Any]] = []
    cursor = None
    for _ in range(10):
        params = {"can_support_threading": "true", "permalink_enabled": "false"}
        if cursor:
            params["min_id"] = cursor
        try:
            r = s.get(f"https://www.instagram.com/api/v1/media/{pk}/comments/",
                      params=params, headers=h, timeout=25)
            if r.status_code != 200 or not r.text.strip().startswith("{"):
                break
            d = r.json()
        except Exception as exc:  # noqa: BLE001
            log.debug("  评论翻页中断：%s", exc)
            break

        for c in d.get("comments") or []:
            out.append({
                "text": (c.get("text") or "").strip(),
                "likes": c.get("comment_like_count") or 0,
                "user": (c.get("user") or {}).get("username") or "",
                "created_at": c.get("created_at") or 0,
            })
            if len(out) >= want:
                return out
        cursor = d.get("next_max_id")
        if not cursor:
            break
    return out


# ---------------------------------------------------------------- L1 instagrapi

def _client():
    from instagrapi import Client

    cl = Client()
    cl.delay_range = [2, 5]          # 随机延迟，降低风控
    if settings.proxy:
        cl.set_proxy(settings.proxy)
    if settings.ig_sessionid:
        cl.login_by_sessionid(settings.ig_sessionid)
    else:
        cl.login(settings.ig_username, settings.ig_password)
    return cl


def _from_media(m: Any, url: str, brand: str) -> VideoRecord:
    author = getattr(m, "user", None)
    taken = getattr(m, "taken_at", None)
    play = getattr(m, "play_count", None) or getattr(m, "view_count", None)
    return VideoRecord(
        platform="instagram",
        brand=brand,
        url=url,
        video_id=getattr(m, "code", "") or getattr(m, "pk", ""),
        author=getattr(author, "username", "") or "",
        author_followers=getattr(author, "follower_count", None),
        caption=(getattr(m, "caption_text", "") or "").strip()[:500],
        published_ts=int(taken.timestamp()) if taken else None,
        duration_s=float(getattr(m, "video_duration", 0) or 0) or None,
        play_count=play,
        like_count=getattr(m, "like_count", None),
        comment_count=getattr(m, "comment_count", None),
        video_url=getattr(m, "video_url", "") or "",
        thumb_url=getattr(m, "thumbnail_url", "") or "",
        method="instagrapi",
    )


def _fetch_via_instagrapi(url: str, brand: str, comments_n: int) -> VideoRecord:
    cl = _client()
    pk = cl.media_pk_from_url(url)
    m = cl.media_info(pk)
    rec = _from_media(m, url, brand)
    if comments_n:
        try:
            for c in cl.media_comments(pk, amount=comments_n):
                rec.comments.append({
                    "text": (getattr(c, "text", "") or "").strip(),
                    "likes": getattr(c, "like_count", None),
                    "user": getattr(getattr(c, "user", None), "username", None),
                    "created_at": int(c.created_at_utc.timestamp()) if getattr(c, "created_at_utc", None) else None,
                })
        except Exception as exc:  # noqa: BLE001
            log.warning("  IG 评论抓取失败：%s", exc)
    return rec


# ---------------------------------------------------------------- L2 yt-dlp
def _cookiefile() -> str | None:
    """login.py 存下的 Netscape cookie，yt-dlp 直接用，免登录通道也能拿到更多字段。"""
    p = ROOT / "sessions" / "instagram_cookies.txt"
    return str(p) if p.exists() else None


def _fetch_via_ytdlp(url: str, brand: str) -> VideoRecord:
    import yt_dlp

    opts: dict[str, Any] = {"quiet": True, "no_warnings": True, "skip_download": True,
                            "noprogress": True, "timeout": 25,
                            # 本机 certifi 路径 curl 加载失败会报 CURLE_SSL_CACERT_BADFILE(77)
                            "nocheckcertificate": True}
    if settings.proxy:
        opts["proxy"] = settings.proxy
    cf = _cookiefile()
    if cf:
        opts["cookiefile"] = cf
    with yt_dlp.YoutubeDL(opts) as ydl:
        info = ydl.extract_info(url, download=False)

    return VideoRecord(
        platform="instagram",
        brand=brand,
        url=url,
        video_id=info.get("id") or shortcode_from_url(url),
        author=info.get("uploader_id") or info.get("uploader") or "",
        caption=(info.get("description") or info.get("title") or "").strip()[:500],
        published_ts=int(info["timestamp"]) if info.get("timestamp") else None,
        duration_s=float(info.get("duration") or 0) or None,
        play_count=info.get("view_count"),
        like_count=info.get("like_count"),
        comment_count=info.get("comment_count"),
        video_url=info.get("url") or "",
        thumb_url=info.get("thumbnail") or "",
        method="yt-dlp",
    )


# ---------------------------------------------------------------- L3 embed
def parse_embed(html: str) -> dict[str, Any]:
    """embed 页里仍带 edge_media 结构，正则抠关键字段。"""
    out: dict[str, Any] = {}
    m = re.search(r'"edge_media_preview_like":\{"count":(\d+)', html)
    if m:
        out["like_count"] = int(m.group(1))
    m = re.search(r'"edge_media_to_(?:parent_)?comment":\{"count":(\d+)', html)
    if m:
        out["comment_count"] = int(m.group(1))
    m = re.search(r'"taken_at_timestamp":(\d+)', html)
    if m:
        out["published_ts"] = int(m.group(1))
    m = re.search(r'"owner":\{[^}]*"username":"([^"]+)"', html)
    if m:
        out["author"] = m.group(1)
    m = re.search(r'"video_view_count":(\d+)', html)
    if m:
        out["play_count"] = int(m.group(1))
    return out


def _fetch_via_embed(url: str, brand: str) -> VideoRecord:
    code = shortcode_from_url(url)
    r = requests.get(
        f"https://www.instagram.com/p/{code}/embed/captioned/",
        headers={"User-Agent": UA, "Accept-Language": "en-US,en;q=0.9"},
        timeout=(6, 15),
        proxies={"http": settings.proxy, "https": settings.proxy} if settings.proxy else None,
    )
    r.raise_for_status()
    d = parse_embed(r.text)
    if not d:
        raise RuntimeError("embed 页未解析到字段（可能需要登录）")
    return VideoRecord(platform="instagram", brand=brand, url=url,
                       video_id=code, method="embed", **d)


# ---------------------------------------------------------------- 对外入口
def fetch(url: str, brand: str, comments_n: int = 20) -> list[VideoRecord]:
    reasons: list[str] = []   # 累加各通道失败原因，最终拼进 error，避免丢掉关键信息

    # L0 Web 内部接口（带登录 cookie）：唯一能同时拿到播放量 + 评论正文的通道
    try:
        rec = _fetch_via_webapi(url, brand, comments_n)
        log.info("  L0 ig.webapi 成功（播放 %s / 赞 %s / 评 %s / 评论 %d 条）",
                 rec.play_count, rec.like_count, rec.comment_count, len(rec.comments))
        return [rec]
    except Exception as exc:  # noqa: BLE001
        log.warning("  L0 ig.webapi 失败：%s", str(exc)[:160])
        reasons.append(f"webapi: {str(exc)[:110]}")

    # L1 instagrapi
    try:
        rec = _fetch_via_instagrapi(url, brand, comments_n)
        log.info("  L1 instagrapi 成功（播放 %s / 赞 %s / 评 %s）",
                 rec.play_count, rec.like_count, rec.comment_count)
        return [rec.finalize()]
    except ModuleNotFoundError:
        log.info("  未安装 instagrapi，跳过 L1")
        reasons.append("instagrapi 未安装")
    except SystemExit:
        raise
    except Exception as exc:  # noqa: BLE001
        log.warning("  L1 instagrapi 失败：%s", str(exc)[:200])
        reasons.append(f"instagrapi: {str(exc)[:120]}")

    # L2 真实浏览器读 og:description
    # 放在 yt-dlp 前面：og 里带的是用户名，yt-dlp 只给数字 uploader_id
    try:
        from .browser import instagram_reel

        rec = instagram_reel(url, brand, comments_n)
        log.info("  L2 浏览器 og 成功（赞 %s / 评 %s / %s）",
                 rec.like_count, rec.comment_count, rec.published_at[:10])
        return [rec]
    except Exception as exc:  # noqa: BLE001
        log.warning("  L2 浏览器失败：%s", str(exc)[:160])
        reasons.append(str(exc)[:150])

    # L3 yt-dlp（免登录，能补上时长）
    try:
        rec = _fetch_via_ytdlp(url, brand)
        if rec.play_count or rec.like_count:
            log.info("  L3 yt-dlp 成功（播放 %s / 赞 %s）", rec.play_count, rec.like_count)
            return [rec.finalize()]
        log.warning("  L3 yt-dlp 返回空统计")
        reasons.append("yt-dlp 无统计")
    except Exception as exc:  # noqa: BLE001
        log.warning("  L3 yt-dlp 失败：%s", str(exc)[:200])
        reasons.append(f"yt-dlp: {str(exc)[:100]}")

    # L4 embed 页（多数情况已失效，仅作最后兜底）
    try:
        rec = _fetch_via_embed(url, brand)
        log.info("  L4 embed 成功（仅部分字段）")
        return [rec.finalize()]
    except Exception as exc:  # noqa: BLE001
        reasons.append(f"embed: {str(exc)[:80]}")

    msg = " | ".join(dict.fromkeys(reasons)) if reasons else "所有通道均无数据"
    log.error("  全部通道失败：%s", msg[:200])
    return [VideoRecord(platform="instagram", brand=brand, url=url, method="none",
                        error=msg[:400]).finalize()]
