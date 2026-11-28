"""TikTok 抓取：三级降级通道。

L1  TikTokApi（Playwright + msToken 签名）→ 主页作品列表 / 单视频 / 评论
L2  页面内嵌 __UNIVERSAL_DATA_FOR_REHYDRATION__ JSON → 单视频完整 stats（无评论）
L3  oEmbed 接口 → 仅标题/作者（兜底确认链接有效）
"""
from __future__ import annotations

import json
import os
import re
import time
from typing import Any, Iterable

import requests

from .config import settings
from .models import VideoRecord
from .utils import log, parse_count, retry, sleep_jitter

UA = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
)
BASE_HEADERS = {
    "User-Agent": UA,
    "Accept-Language": "en-US,en;q=0.9",
    "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
}


def _headers() -> dict[str, str]:
    """带上 login.py 抓到的登录态，L2 的 HTML 通道成功率会明显提升。"""
    h = dict(BASE_HEADERS)
    if settings.tiktok_cookie:
        h["Cookie"] = settings.tiktok_cookie
    return h

_RE_UNIVERSAL = re.compile(
    r'<script id="__UNIVERSAL_DATA_FOR_REHYDRATION__"[^>]*>(.*?)</script>', re.S
)


# ---------------------------------------------------------------- L2 / 解析层
def extract_universal_data(html: str) -> dict[str, Any]:
    m = _RE_UNIVERSAL.search(html)
    if not m:
        return {}
    try:
        return json.loads(m.group(1))
    except json.JSONDecodeError:
        return {}


def _int(value: Any) -> int | None:
    if value is None or value == "":
        return None
    try:
        return int(str(value))
    except ValueError:
        return parse_count(value)


def parse_item_struct(item: dict[str, Any]) -> dict[str, Any]:
    """把 TikTok 的 itemStruct 映射成统一字段。

    注意 statsV2 里的值是字符串，stats 里是数字，两者都要兼容。
    """
    stats = item.get("statsV2") or item.get("stats") or {}
    author = item.get("author") or {}
    return {
        "video_id": str(item.get("id") or ""),
        "author": author.get("uniqueId") or author.get("nickname") or "",
        "author_followers": _int(author.get("followerCount") or (author.get("stats") or {}).get("followerCount")),
        "caption": (item.get("desc") or "").strip(),
        "published_ts": _int(item.get("createTime")),
        "duration_s": round(_int(item.get("video", {}).get("duration")) or 0, 1) or None,
        "play_count": _int(stats.get("playCount")),
        "like_count": _int(stats.get("diggCount")),
        "comment_count": _int(stats.get("commentCount")),
        "share_count": _int(stats.get("shareCount")),
        "collect_count": _int(stats.get("collectCount")),
    }


def parse_video_page(html: str) -> dict[str, Any]:
    """从单视频页 HTML 里取 itemStruct。"""
    data = extract_universal_data(html)
    scope = data.get("__DEFAULT_SCOPE__", {}) if data else {}
    detail = scope.get("webapp.video-detail") or {}
    item = (detail.get("itemInfo") or {}).get("itemStruct")
    if not item:
        return {}
    parsed = parse_item_struct(item)
    parsed["_status"] = detail.get("statusCode")
    return parsed


def parse_user_page(html: str) -> dict[str, Any]:
    """从主页 HTML 里取作者信息（作品列表仍需签名接口）。"""
    data = extract_universal_data(html)
    scope = data.get("__DEFAULT_SCOPE__", {}) if data else {}
    user_info = (scope.get("webapp.user-detail") or {}).get("userInfo") or {}
    user = user_info.get("user") or {}
    stats = user_info.get("stats") or {}
    if not user:
        return {}
    return {
        "author": user.get("uniqueId") or "",
        "author_followers": _int(stats.get("followerCount")),
        "author_likes": _int(stats.get("heartCount")),
        "author_videos": _int(stats.get("videoCount")),
        "nickname": user.get("nickname") or "",
        "signature": (user.get("signature") or "").strip(),
    }


# ---------------------------------------------------------------- L3 兜底
def oembed(url: str) -> dict[str, Any]:
    r = requests.get(
        "https://www.tiktok.com/oembed",
        params={"url": url},
        headers=_headers(),
        timeout=(6, 15),
        proxies={"http": settings.proxy, "https": settings.proxy} if settings.proxy else None,
    )
    r.raise_for_status()
    d = r.json()
    return {
        "author": (d.get("author_unique_id") or d.get("author_name") or ""),
        "caption": (d.get("title") or "").strip(),
        "video_id": (d.get("embed_product_id") or ""),
    }


def fetch_html(url: str) -> str:
    r = requests.get(
        url,
        headers=_headers(),
        timeout=(6, 15),   # 连接 6s / 读取 15s：代理不通时快速失败
        proxies={"http": settings.proxy, "https": settings.proxy} if settings.proxy else None,
    )
    r.raise_for_status()
    return r.text


# ---------------------------------------------------------------- L1 TikTokApi
def _comment_to_dict(c: Any) -> dict[str, Any]:
    """优先用库暴露的友好属性，缺失时回落到原始 dict。"""
    raw = getattr(c, "as_dict", {}) or {}
    return {
        "text": (getattr(c, "text", None) or raw.get("text") or "").strip(),
        "likes": _int(getattr(c, "likes_count", None) or raw.get("diggCount")),
        "user": getattr(getattr(c, "author", None), "username", None)
        or ((raw.get("user") or {}).get("uniqueId")),
        "created_at": _int(raw.get("createTime")),
    }


async def _fetch_via_api(
    url: str,
    videos_per_profile: int,
    comments_per_video: int,
) -> list[VideoRecord]:
    """用 TikTokApi 抓单条视频或整个主页。"""
    from TikTokApi import TikTokApi  # 延迟导入：没装也不影响其它通道

    username = username_from_url(url)
    video_id = video_id_from_url(url)
    results: list[VideoRecord] = []

    # 注意：TikTokApi 7.x 的参数名是 proxies（复数，列表形式）
    proxy = {"server": settings.proxy} if settings.proxy else None
    async with TikTokApi() as api:
        kwargs: dict[str, Any] = {
            "num_sessions": 1,
            "sleep_after": 3,
            "headless": settings.headless,
        }
        if settings.ms_tokens:
            kwargs["ms_tokens"] = settings.ms_tokens
        if proxy:
            kwargs["proxies"] = [proxy]
        await api.create_sessions(**kwargs)

        # 单视频：必须用 url 构造，Video.info() 依赖 self.url
        if video_id and not username:
            v = api.video(url=url)
            data = await v.info()
            rec = _record_from_item(data, url, "TikTokApi.video")
            if comments_per_video:
                rec.comments = await _collect_comments(v, comments_per_video)
            return [rec.finalize()]

        # 主页 -> 作品列表
        user = api.user(username=username)
        info = await user.info()
        u = (info or {}).get("userInfo", {}).get("user", {}) or (info or {}).get("user", {})
        stats = (info or {}).get("userInfo", {}).get("stats", {}) or (info or {}).get("stats", {})
        followers = _int(stats.get("followerCount"))

        async for video in user.videos(count=videos_per_profile):
            item = video.as_dict
            rec = _record_from_item(item, f"https://www.tiktok.com/@{username}/video/{item.get('id')}", "TikTokApi.user.videos")
            if followers is not None:
                rec.author_followers = followers
            if comments_per_video:
                rec.comments = await _collect_comments(video, comments_per_video)
                sleep_jitter(settings.delay)
            results.append(rec.finalize())
        return results


def _record_from_item(item: dict[str, Any], url: str, method: str) -> VideoRecord:
    parsed = parse_item_struct(item or {})
    return VideoRecord(
        platform="tiktok",
        brand="",
        url=url,
        method=method,
        **{k: v for k, v in parsed.items() if k in VideoRecord.__dataclass_fields__},
    )


async def _collect_comments(video: Any, count: int) -> list[dict[str, Any]]:
    out: list[dict[str, Any]] = []
    try:
        async for c in video.comments(count=count):
            out.append(_comment_to_dict(c))
    except Exception as exc:  # noqa: BLE001 评论接口最容易失效
        log.warning("  评论抓取失败（TikTok 常改签名，可降低条数或换通道）：%s", exc)
    return out


# ---------------------------------------------------------------- 对外入口
_LAST_CALL = 0.0


def _pace(min_gap: float) -> None:
    """两次主页扫描之间强制拉开间隔。

    实测 TikTok 对同一 IP 的连续主页扫描会返回 HTTP 200 + 空 body（作品列表），
    间隔 25s 以上基本不触发；一次性连跑十几个主页则几乎必然被限。
    """
    global _LAST_CALL
    if _LAST_CALL and min_gap > 0:
        gap = time.time() - _LAST_CALL
        if gap < min_gap:
            wait = min_gap - gap
            log.info("  礼貌间隔：等待 %.0fs 再抓下一个主页", wait)
            time.sleep(wait)
    _LAST_CALL = time.time()


def fetch(url: str, brand: str, videos_per_profile: int = 12,
          comments_per_video: int = 20) -> list[VideoRecord]:
    """抓一个 TikTok 链接，返回若干 VideoRecord（主页会返回多条）。"""
    username, video_id = username_from_url(url), video_id_from_url(url)
    reasons: list[str] = []   # 累加各通道失败原因

    if username:
        _pace(settings.polite_delay)

    # L0 真实浏览器（最可靠：签名由浏览器算，不怕 WAF）
    from .browser import (RegionBlocked, tiktok_comments,
                          tiktok_comments_batch, tiktok_profile)

    if username:
        try:
            recs = tiktok_profile(url, brand, videos_per_profile)
            # 评论是加分项，绝不能因为评论页失败而丢掉已经抓到的作品数据
            if comments_per_video and recs:
                # 只抓播放量最高的几条的评论：一个主页开太多页面会显著抬高被限流的概率
                top_n = int(os.getenv("COMMENT_TOP_N", "3"))
                top = sorted(recs, key=lambda x: x.play_count or 0, reverse=True)[:top_n]
                try:
                    # 批量抓：共用一次浏览器启动，3 条约省 20s
                    got_map = tiktok_comments_batch([r.url for r in top], comments_per_video)
                except Exception as exc:  # noqa: BLE001
                    got_map = {}
                    log.warning("    评论通道异常（作品数据保留）：%s", str(exc)[:90])
                got = 0
                for r in top:
                    r.comments = got_map.get(str(r.video_id)) or []
                    got += len(r.comments)
                    if r.comments:
                        log.info("    评论 %d 条 <- %s", len(r.comments), r.video_id)
                    r.finalize()
                if got == 0:
                    log.info("    评论接口没回数据（可能被限流），仅保留作品级指标")
            return recs
        except RegionBlocked as exc:
            log.error("  %s", exc)
            return [VideoRecord(platform="tiktok", brand=brand, url=url,
                                method="browser.region_blocked",
                                error=str(exc)[:300]).finalize()]
        except ModuleNotFoundError:
            log.info("  未安装 playwright，跳过浏览器通道")
        except Exception as exc:  # noqa: BLE001
            log.warning("  L0 浏览器通道失败：%s", str(exc)[:200])

    # L1
    # 实测 TikTokApi 7.x 现在每次都要 30s 超时才失败（首页 ERR_HTTP_RESPONSE_CODE_FAILURE），
    # 12 个主页光等超时就十几分钟，默认跳过；需要时 TIKTOK_L1=1 打开。
    if os.getenv("TIKTOK_L1", "0") == "1":
        try:
            import asyncio

            recs = asyncio.run(_fetch_via_api(url, videos_per_profile, comments_per_video))
            for r in recs:
                r.brand = brand
            if recs:
                log.info("  L1 TikTokApi 成功，拿到 %d 条作品", len(recs))
                return recs
        except ModuleNotFoundError:
            log.info("  未安装 TikTokApi，跳过 L1")
            reasons.append("TikTokApi 未安装")
        except SystemExit:
            raise
        except Exception as exc:  # noqa: BLE001
            log.warning("  L1 TikTokApi 失败：%s", str(exc)[:200])
            reasons.append(f"TikTokApi: {str(exc)[:100]}")

    # L2 单视频页
    if video_id:
        try:
            html = retry(lambda: fetch_html(url), attempts=2, what=f"L2 {url}")
            parsed = parse_video_page(html)
            if parsed.get("play_count") is not None:
                parsed.pop("_status", None)
                rec = VideoRecord(platform="tiktok", brand=brand, url=url, method="html.universal_data",
                                  **{k: v for k, v in parsed.items() if k in VideoRecord.__dataclass_fields__})
                log.info("  L2 页面内嵌 JSON 成功")
                return [rec.finalize()]
            reasons.append("L2 页面无内嵌数据(WAF?)")
        except Exception as exc:  # noqa: BLE001
            log.warning("  L2 失败：%s", str(exc)[:160])
            reasons.append(f"L2: {str(exc)[:100]}")

    # L2' 主页信息（只能拿粉丝量，作品列表拿不到）
    if username:
        try:
            html = retry(lambda: fetch_html(f"https://www.tiktok.com/@{username}"), attempts=2,
                         what=f"L2 {username}")
            u = parse_user_page(html)
            if u:
                rec = VideoRecord(
                    platform="tiktok", brand=brand, url=url, method="html.user-page",
                    author=u["author"], author_followers=u["author_followers"],
                    caption=u.get("signature", ""),
                    error="仅取到主页资料，作品列表需登录态/官方 API",
                )
                log.info("  L2' 仅取到主页资料（粉丝 %s）", u["author_followers"])
                return [rec.finalize()]
            reasons.append("L2' 主页无内嵌数据(WAF?)")
        except Exception as exc:  # noqa: BLE001
            log.warning("  L2' 失败：%s", str(exc)[:160])
            reasons.append(f"L2': {str(exc)[:100]}")

    # L3 oEmbed
    try:
        d = oembed(url)
        rec = VideoRecord(platform="tiktok", brand=brand, url=url, method="oembed",
                          error="仅确认链接存在，无播放/互动数据", **d)
        return [rec.finalize()]
    except Exception as exc:  # noqa: BLE001
        reasons.append(f"oembed: {str(exc)[:80]}")

    msg = " | ".join(dict.fromkeys(reasons)) if reasons else "所有通道均无数据"
    log.error("  全部通道失败：%s", msg[:200])
    return [VideoRecord(platform="tiktok", brand=brand, url=url, method="none",
                        error=msg[:400]).finalize()]


# ---------------------------------------------------------------- URL 解析
_RE_VIDEO = re.compile(r"/video/(\d+)")
_RE_USER = re.compile(r"tiktok\.com/@([\w.\-]+)")


def video_id_from_url(url: str) -> str:
    m = _RE_VIDEO.search(url)
    return m.group(1) if m else ""


def username_from_url(url: str) -> str:
    m = _RE_USER.search(url)
    if not m:
        return ""
    name = m.group(1)
    return "" if name in ("video", "explore", "discover") else name
