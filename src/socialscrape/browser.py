"""真实浏览器通道：目前最可靠的一级。

为什么需要它：
  - TikTok 的 HTML 会被 WAF 拦，页面数据全靠 JS 渲染，签名（msToken/X-Bogus）由浏览器现场算；
  - 所以让浏览器自己发请求，我们只截获它返回的 JSON —— 不碰签名逻辑，也不怕改版。

反爬应对（实测有效）：
  - 必须用 page.wait_for_timeout 驱动事件循环，time.sleep 会让 response 回调跑不起来；
  - 用 persistent context 保留 cookie（ttwid/msToken），第二次起成功率明显提高；
  - TikTok 会间歇性返回 HTTP 200 + 空 body，识别后按 15s/30s 退避重试。

TikTok：截 /api/post/item_list/、/api/user/detail/、/api/comment/list/
Instagram：读 og:description（免登录唯一稳定来源）
"""
from __future__ import annotations

import json
import os
import re
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from .config import ROOT, settings
from .models import VideoRecord
from .utils import log, parse_count

UA = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
)
_ARGS = ["--disable-blink-features=AutomationControlled", "--disable-dev-shm-usage"]

_TZ_CACHE: str | None = None
_CHANNEL_CACHE: str | None | bool = False   # False = 还没探测过


def _channel() -> str | None:
    """优先用本机真实 Chrome / Edge。

    Playwright 自带的 Chromium 指纹（UA 里带 HeadlessChrome、缺少 Widevine 等）
    在 IG 登录时会被直接判成自动化，跳到 auth_platform/afad 风控页；
    换成真实 Chrome 后这一步基本不会触发。可用 BROWSER_CHANNEL 强制指定。
    """
    global _CHANNEL_CACHE
    if _CHANNEL_CACHE is not False:
        return _CHANNEL_CACHE  # type: ignore[return-value]

    want = (os.getenv("BROWSER_CHANNEL") or "chrome").strip().lower()
    result: str | None = None
    if want not in ("", "none", "chromium", "0"):
        candidates = {
            "chrome": [
                r"C:\Program Files\Google\Chrome\Application\chrome.exe",
                r"C:\Program Files (x86)\Google\Chrome\Application\chrome.exe",
            ],
            "msedge": [r"C:\Program Files (x86)\Microsoft\Edge\Application\msedge.exe"],
        }
        paths = candidates.get(want, [])
        for p in paths:
            if Path(p).exists():
                result = want
                break
        if result is None and want in candidates:
            log.debug("  未找到 %s，回退到自带 Chromium", want)
    _CHANNEL_CACHE = result
    return result


def _detect_tz() -> str:
    """按出口 IP 推断时区。

    这是实测踩出来的坑：把时区写死成 America/Los_Angeles、而出口在日本时，
    TikTok 会把 /api/post/item_list/ 判成机器人流量，返回 HTTP 200 + 空 body。
    时区与 IP 地区一致（哪怕是日本节点配 Asia/Tokyo）就正常返回 500KB 数据。
    可用环境变量 BROWSER_TZ 强制指定。
    """
    global _TZ_CACHE
    if _TZ_CACHE is not None:
        return _TZ_CACHE

    tz = (os.getenv("BROWSER_TZ") or "").strip()
    if not tz:
        try:
            import requests

            r = requests.get(
                "http://ip-api.com/json/", timeout=8,
                proxies={"http": settings.proxy, "https": settings.proxy} if settings.proxy else None,
            )
            tz = (r.json() or {}).get("timezone") or ""
        except Exception:  # noqa: BLE001
            tz = ""
    _TZ_CACHE = tz
    if tz:
        log.debug("  浏览器时区按出口 IP 推断为 %s", tz)
    else:
        log.debug("  时区推断失败，沿用系统默认（可能触发 TikTok 风控）")
    return tz


def _ctx_kwargs() -> dict:
    kw: dict[str, Any] = dict(user_agent=UA, locale="en-US",
                              viewport={"width": 1440, "height": 900})
    tz = _detect_tz()
    if tz:
        kw["timezone_id"] = tz
    return kw


REGION_HINTS = (
    "discontinued operating tiktok in hong kong",
    "not available in your country",
    "not available in your region",
    "tiktok is not available",
)


class RegionBlocked(RuntimeError):
    """出口 IP 所在地区被平台封禁（香港节点抓 TikTok 必然命中）。"""


class EmptyPage(RuntimeError):
    """TikTok 返回 200 但页面/接口是空的，属于反爬限流，需要退避重试。"""


def _inject_cookies(ctx, profile: str) -> None:
    """把 login.py 存下的 cookie 灌进浏览器上下文。

    持久化 profile 已带登录态时要冗余注入一次也没坏处；
    但如果是全新的 profile（或 cookie 快过期），这一步能让登录态立刻生效。
    """
    p = ROOT / "sessions" / f"{profile}_cookies.json"
    if not p.exists():
        return
    try:
        raw = json.loads(p.read_text(encoding="utf-8"))
    except Exception:
        return

    out = []
    for c in raw if isinstance(raw, list) else []:
        if not (c.get("name") and c.get("domain")):
            continue
        ck = {"name": c["name"], "value": c.get("value", ""),
              "domain": c["domain"], "path": c.get("path") or "/"}
        if c.get("secure"):
            ck["secure"] = True
        if c.get("httpOnly"):
            ck["httpOnly"] = True
        exp = c.get("expires")
        if isinstance(exp, (int, float)) and exp > 0:
            ck["expires"] = float(exp)
        if c.get("sameSite") in ("Strict", "Lax", "None"):
            ck["sameSite"] = c["sameSite"]
        out.append(ck)
    if out:
        try:
            ctx.add_cookies(out)
            log.debug("  已注入 %d 条 %s cookie", len(out), profile)
        except Exception as exc:  # noqa: BLE001
            log.debug("  cookie 注入失败：%s", exc)


def _open(pw, profile: str = ""):
    """返回 (browser, ctx)。传 profile 就用持久化配置，cookie 落盘复用。

    注意：这里**故意不注入 navigator.webdriver 补丁**。实测加了这个
    Object.defineProperty 之后 TikTok 反而稳定返回空 item_list（属性篡改本身就是特征），
    而 --disable-blink-features=AutomationControlled 已经足够隐藏 webdriver。
    """
    ctx_kw = _ctx_kwargs()          # 上下文参数
    ch = _channel()
    if ch:
        ctx_kw["channel"] = ch      # 用真实 Chrome，指纹比自带 Chromium 干净得多
    if profile:
        d = ROOT / "sessions" / f"{profile}_browser"
        d.mkdir(parents=True, exist_ok=True)
        ctx = pw.chromium.launch_persistent_context(
            str(d), headless=settings.headless, args=_ARGS, **ctx_kw)
        _inject_cookies(ctx, profile)
        return ctx, ctx           # 持久化上下文本身可当 browser 用，close 一次即可

    # 注意：channel 只属于 launch，new_context 不认识它，混在一起会直接 TypeError
    launch_kw = {"headless": settings.headless, "args": _ARGS}
    if ch:
        launch_kw["channel"] = ch
    browser = pw.chromium.launch(**launch_kw)
    ctx_kw.pop("channel", None)
    ctx = browser.new_context(**ctx_kw)
    _inject_cookies(ctx, profile)
    return browser, ctx


def _check_region(body_text: str, platform: str) -> None:
    low = body_text.lower()
    for hint in REGION_HINTS:
        if hint in low:
            raise RegionBlocked(
                f"{platform} 在当前出口 IP 所在地区不可用。\n"
                "抓 TikTok 必须用 美国 / 新加坡 / 日本 / 台湾 等节点，"
                "香港节点会返回『已停止在香港运营』公告页，中国大陆同理。"
            )


# ============================================================ TikTok
def _logged_in(profile: str) -> bool:
    """有没有登录态。有登录态就绝不能丢 profile，否则要重新登录。"""
    if profile == "tiktok" and (os.getenv("TIKTOK_COOKIE") or "").strip():
        return True
    return (ROOT / "sessions" / f"{profile}_cookies.json").exists()


def media_urls(item: dict[str, Any]) -> tuple[str, str]:
    """从 itemStruct 里取出可直连下载的视频地址与封面。

    优先 playAddr：downloadAddr 虽然带水印、但 playAddr 才是网页播放器用的那条，
    两者都可能过期，所以下载失败时调用方还会再回浏览器现取一次。
    """
    v = item.get("video") or {}
    play = (v.get("playAddr") or "").strip()
    if not play:
        for b in (v.get("bitrateInfo") or []):
            urls = ((b.get("PlayAddr") or {}).get("UrlList") or [])
            if urls:
                play = urls[0]
                break
    if not play:
        play = (v.get("downloadAddr") or "").strip()
    thumb = (v.get("cover") or v.get("originCover") or v.get("dynamicCover") or "").strip()
    return play, thumb



def tiktok_profile(url: str, brand: str, limit: int = 12) -> list[VideoRecord]:
    """打开主页截获作品列表。

    关键实测结论：**必须用持久化上下文**。同样的代码换成非持久化上下文，
    TikTok 会稳定返回空 item_list；持久化上下文即使是全新目录也能拿到 500KB 数据。
    命中空响应时不再原地重试同一个目录，而是轮换到新目录（换指纹）。
    """
    last: Exception | None = None
    attempts = max(1, int(os.getenv("TIKTOK_ATTEMPTS", "3")))
    names, waits = ["tiktok", "tiktok2", "tiktok3"], [0, 10, 25]
    for i in range(attempts):
        if waits[i]:
            log.info("  第 %d 次重试（换新 profile，等待 %ds）…", i + 1, waits[i])
            time.sleep(waits[i])
        prof = "tiktok" if _logged_in("tiktok") else names[i % len(names)]
        try:
            return _profile_once(url, brand, limit, prof)
        except RegionBlocked:
            raise
        except Exception as exc:  # noqa: BLE001
            last = exc
    assert last is not None
    raise last


def _profile_once(url: str, brand: str, limit: int = 12,
                  prof: str = "tiktok") -> list[VideoRecord]:
    from playwright.sync_api import sync_playwright

    items: list[dict[str, Any]] = []
    user_info: dict[str, Any] = {}
    seen_ids: set[str] = set()
    empty_hits = 0

    with sync_playwright() as p:
        browser, ctx = _open(p, prof)
        page = ctx.pages[0] if ctx.pages else ctx.new_page()

        def on_response(resp):
            nonlocal empty_hits
            u = resp.url
            try:
                if "/api/post/item_list/" in u:
                    body = resp.text()
                    if not body.strip():
                        empty_hits += 1
                        return
                    for it in (json.loads(body).get("itemList") or []):
                        if it.get("id") not in seen_ids:
                            seen_ids.add(it.get("id"))
                            items.append(it)
                elif "/api/user/detail/" in u:
                    body = resp.text()
                    if body.strip():
                        user_info.update(json.loads(body).get("userInfo") or {})
            except Exception:
                pass  # 已消费 / 非 JSON，忽略

        page.on("response", on_response)
        page.goto(url, wait_until="domcontentloaded", timeout=60_000)

        # 必须用 page.wait_for_timeout 驱动事件循环，time.sleep 会让回调跑不起来
        page.wait_for_timeout(3_500)

        body = page.inner_text("body")[:600]
        _check_region(body, "TikTok")

        deadline = time.time() + 50
        idle = 0
        while time.time() < deadline and len(items) < limit and idle < 4:
            before = len(items)
            page.mouse.wheel(0, 2600)
            page.wait_for_timeout(2_500)
            idle = idle + 1 if len(items) == before else 0

        page_empty = not body.strip()
        browser.close()

    if page_empty and not items:
        raise EmptyPage(f"页面与接口均为空响应（空响应 {empty_hits} 次），判定为限流")

    followers = (user_info.get("stats") or {}).get("followerCount")
    if followers is None and items:
        # user/detail 接口常常不返回（或晚于作品列表），作品自带 author.stats 可以兜底
        a = items[0].get("author") or {}
        followers = ((a.get("stats") or {}).get("followerCount")
                     or (items[0].get("authorStats") or {}).get("followerCount"))
    username = url.rstrip("/").split("@")[-1].split("?")[0]

    recs: list[VideoRecord] = []
    for it in items[:limit]:
        from .tiktok import parse_item_struct
        d = parse_item_struct(it)
        play, thumb = media_urls(it)
        r = VideoRecord(platform="tiktok", brand=brand,
                        url=f"https://www.tiktok.com/@{username}/video/{d['video_id']}",
                        video_url=play, thumb_url=thumb,
                        method="browser.xhr", **{k: v for k, v in d.items()
                                                 if k in VideoRecord.__dataclass_fields__})
        if followers:
            r.author_followers = parse_count(followers)
        recs.append(r.finalize())

    if not recs:
        raise EmptyPage(f"页面已打开但作品列表为空（粉丝数={followers}）")
    log.info("  browser.xhr 截到 %d 条作品，粉丝 %s", len(recs), followers)
    return recs


def _aweme_id(video_url: str) -> str:
    m = re.search(r"/video/(\d{10,25})", video_url or "")
    vid = m.group(1) if m else (video_url or "").strip()
    if not vid.isdigit():
        raise EmptyPage(f"拿不到作品 id：{video_url}")
    return vid


def _comments_in_page(page, vid: str, count: int) -> list[dict[str, Any]]:
    """在一个已就绪的浏览器页面里翻页取评论。"""
    out: list[dict[str, Any]] = []
    seen: set[str] = set()
    page.goto(f"https://www.tiktok.com/embed/v2/{vid}",
              wait_until="domcontentloaded", timeout=45_000)
    page.wait_for_timeout(1_500)
    _check_region(page.inner_text("body")[:400], "TikTok")

    cursor, page_no = 0, 0
    while len(out) < count and page_no < 8:
        # 参数必须保持极简：多带 app_language / device_platform 之类
        # 会得到 200 + 空 body（实测），反而拿不到数据
        api = f"/api/comment/list/?aweme_id={vid}&count=20&cursor={cursor}&aid=1988"
        got = page.evaluate(
            """async (u) => {
                const r = await fetch(u, {headers: {'accept': 'application/json'}});
                return [r.status, await r.text()];
            }""", api)
        if not got or got[0] != 200:
            break
        try:
            data = json.loads(got[1])
        except Exception:
            break
        items = data.get("comments") or []
        if not items:
            break
        for c in items:
            cid = str(c.get("cid") or "")
            if cid and cid in seen:
                continue
            if cid:
                seen.add(cid)
            u = c.get("user") or {}
            # 这个接口返回 snake_case（digg_count / unique_id / create_time），
            # 老 itemStruct 是驼峰，两套都兜一下
            out.append({
                "text": (c.get("text") or "").strip(),
                "likes": parse_count(c.get("digg_count", c.get("diggCount"))),
                "user": u.get("unique_id") or u.get("uniqueId") or "",
                "nickname": u.get("nickname") or "",
                "created_at": c.get("create_time") or c.get("createTime"),
                "replies": parse_count(c.get("reply_comment_total")),
                "cid": cid,
            })
        cursor = data.get("cursor") or (cursor + len(items))
        page_no += 1
        if not data.get("has_more") or len(out) >= count:
            break
        page.wait_for_timeout(600)
    return out[:count]


def tiktok_comments(video_url: str, count: int = 20) -> list[dict[str, Any]]:
    """取单条作品的 TikTok 评论，**不需要登录**。

    做法：先开公开的 embed 页把 ttwid / msToken 种进上下文，
    再在这个浏览器上下文里 fetch `/api/comment/list/`。

    关键在"请求由浏览器发出"：直接 requests 会被 X-Bogus 挡，
    浏览器自带合法 cookie 与 UA，TikTok 直接放行（实测 200 + 真实评论）。
    """
    from playwright.sync_api import sync_playwright

    vid = _aweme_id(video_url)
    with sync_playwright() as p:
        browser, ctx = _open(p, "tiktok")
        page = ctx.pages[0] if ctx.pages else ctx.new_page()
        try:
            return _comments_in_page(page, vid, count)
        finally:
            browser.close()


def tiktok_comments_batch(urls: list[str], count: int = 20) -> dict[str, list[dict[str, Any]]]:
    """一次开浏览器抓多条作品的评论。

    每条都重启浏览器要多花 6~8s 的启动开销，一个主页 3 条视频就白扔 20s；
    复用同一个页面既省时间，请求也更像正常浏览。
    """
    from playwright.sync_api import sync_playwright

    pairs = [(u, _aweme_id(u)) for u in urls]
    res: dict[str, list[dict[str, Any]]] = {}
    if not pairs:
        return res
    with sync_playwright() as p:
        browser, ctx = _open(p, "tiktok")
        page = ctx.pages[0] if ctx.pages else ctx.new_page()
        try:
            for url, vid in pairs:
                try:
                    res[vid] = _comments_in_page(page, vid, count)
                except Exception as exc:  # noqa: BLE001
                    log.warning("  评论失败 %s：%s", vid, str(exc)[:80])
                    res[vid] = []
        finally:
            browser.close()
    return res


def tiktok_video_struct(video_url: str) -> dict[str, Any]:
    """打开单条视频页，取回原始 itemStruct（含 playAddr）。

    用途：主页扫描时截到的 playAddr 有签名时效，几小时后下载会 403/410。
    这时回到视频页重新取一次最新直链，比走 yt-dlp 稳定。
    """
    from playwright.sync_api import sync_playwright

    holder: dict[str, Any] = {}
    with sync_playwright() as p:
        browser, ctx = _open(p, "tiktok")
        page = ctx.pages[0] if ctx.pages else ctx.new_page()

        def on_response(resp):
            if holder:
                return
            u = resp.url
            if "/api/item/detail/" not in u and "/api/post/item_list/" not in u:
                return
            try:
                body = resp.text()
                if not body.strip():
                    return
                j = json.loads(body)
                it = ((j.get("itemInfo") or {}).get("itemStruct")
                      or (j.get("itemList") or [None])[0])
                if it:
                    holder.update(it)
            except Exception:
                pass

        page.on("response", on_response)
        try:
            page.goto(video_url, wait_until="domcontentloaded", timeout=60_000)
            page.wait_for_timeout(2_500)
            if not holder:
                from .tiktok import extract_universal_data

                data = extract_universal_data(page.content())
                scope = (data or {}).get("__DEFAULT_SCOPE__", {})
                it = ((scope.get("webapp.video-detail") or {}).get("itemInfo")
                      or {}).get("itemStruct")
                if it:
                    holder.update(it)
        finally:
            browser.close()
    return holder


# ============================================================ Instagram
_RE_OG = re.compile(
    r"([\d.,]+[KMB]?)\s+likes?,\s*([\d.,]+[KMB]?)\s+comments?\s*-\s*(\S+?)\s+on\s+"
    r"([A-Za-z]+\s+\d{1,2},\s+\d{4})",
    re.I,
)
_RE_OG_NOCOMMENT = re.compile(
    r"([\d.,]+[KMB]?)\s+likes?\s*-\s*(\S+?)\s+on\s+([A-Za-z]+\s+\d{1,2},\s+\d{4})", re.I)


def parse_og_description(text: str) -> dict[str, Any]:
    """解析 IG 的 og:description，免登录唯一稳定来源。

    典型："154 likes, 0 comments - quangphamvs660 on September 13, 2026: \\"文案\\""
    """
    out: dict[str, Any] = {}
    m = _RE_OG.search(text)
    if m:
        out["like_count"] = parse_count(m.group(1))
        out["comment_count"] = parse_count(m.group(2))
        out["author"] = m.group(3)
        date_s = m.group(4)
    else:
        m = _RE_OG_NOCOMMENT.search(text)
        if not m:
            return out
        out["like_count"] = parse_count(m.group(1))
        out["author"] = m.group(2)
        date_s = m.group(3)

    try:
        out["published_ts"] = int(
            datetime.strptime(date_s, "%B %d, %Y").replace(tzinfo=timezone.utc).timestamp())
    except ValueError:
        pass

    cap = re.search(r"on [A-Za-z]+ \d{1,2}, \d{4}:\s*[\"“](.*?)[\"”]?\s*$", text, re.S)
    if cap:
        out["caption"] = cap.group(1).strip().strip('"“”')[:500]
    return out


def instagram_reel(url: str, brand: str, comments_n: int = 0) -> VideoRecord:
    """打开 Reel 页读 og:description。

    免登录能拿到：点赞、评论数、发布时间、作者、文案。
    拿不到：播放量（IG 只对登录用户展示）、评论正文（需登录）。
    """
    from playwright.sync_api import sync_playwright

    with sync_playwright() as p:
        browser, ctx = _open(p, "instagram")
        page = ctx.pages[0] if ctx.pages else ctx.new_page()
        page.goto(url, wait_until="domcontentloaded", timeout=60_000)
        page.wait_for_timeout(2_500)

        og = ""
        el = page.query_selector('meta[property="og:description"]')
        if el:
            og = el.get_attribute("content") or ""
        title = page.title()
        body = page.inner_text("body")[:400]
        browser.close()

    # 已删除 / 私密：给出明确原因，别让调用方以为是抓取失败
    low = (title + " " + body).lower()
    if "isn't available" in low or "may have been removed" in low or "link may be broken" in low:
        raise RuntimeError("该 Reel 已被删除或设为私密（Instagram 返回『Profile isn't available』）")

    data = parse_og_description(og) if og else {}
    if not data:
        raise RuntimeError("og:description 未解析到互动数据（可能需要登录或无此字段）")

    rec = VideoRecord(platform="instagram", brand=brand, url=url,
                      method="browser.og", **{k: v for k, v in data.items()
                                              if k in VideoRecord.__dataclass_fields__})
    rec.video_id = url.rstrip("/").rstrip("?").rsplit("/", 1)[-1]
    return rec.finalize()
