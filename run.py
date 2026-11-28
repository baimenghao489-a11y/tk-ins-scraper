#!/usr/bin/env python
"""CLI 入口。

常用：
  python run.py --check                       # 只测网络与凭据，不抓数据
  python run.py --platform all                # 全量抓取
  python run.py --platform tiktok --videos 6  # 每个主页只抓 6 条作品
  python run.py --self-test                   # 离线自检解析逻辑（不需要网络）
"""
from __future__ import annotations

import argparse
import asyncio
import json
import sys
from dataclasses import asdict
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent / "src"))

import yaml  # noqa: E402

from socialscrape import instagram, tiktok  # noqa: E402
from socialscrape.config import settings  # noqa: E402
from socialscrape.export import export  # noqa: E402
from socialscrape.models import VideoRecord  # noqa: E402
from socialscrape.utils import log, setup_logging, sleep_jitter  # noqa: E402

ROOT = Path(__file__).parent
CKPT = ".checkpoint.jsonl"


# ------------------------------------------------------------------ 目标清单
def load_targets(path: Path, only_brand: str = "", only_platform: str = "") -> list[tuple[str, str, str]]:
    data = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
    out: list[tuple[str, str, str]] = []
    for g in data.get("groups", []):
        brand, platform = g["brand"], g["platform"]
        if only_brand and only_brand.lower() not in brand.lower():
            continue
        if only_platform and platform != only_platform:
            continue
        for link in g.get("links", []):
            out.append((brand, platform, str(link).strip()))
    return out


# ------------------------------------------------------------------ 断点续跑
def load_checkpoint(out_dir: Path) -> list[VideoRecord]:
    p = out_dir / CKPT
    if not p.exists():
        return []
    recs: list[VideoRecord] = []
    for line in p.read_text(encoding="utf-8").splitlines():
        try:
            d = json.loads(line)
        except json.JSONDecodeError:
            continue
        recs.append(VideoRecord(**{k: v for k, v in d.items() if k in VideoRecord.__dataclass_fields__}))
    return recs


def append_checkpoint(out_dir: Path, recs: list[VideoRecord]) -> None:
    out_dir.mkdir(parents=True, exist_ok=True)
    with (out_dir / CKPT).open("a", encoding="utf-8") as f:
        for r in recs:
            f.write(json.dumps(asdict(r), ensure_ascii=False) + "\n")


def dedupe(recs: list[VideoRecord]) -> list[VideoRecord]:
    """断点是追加写的，重复跑同一个链接会产生多行，导出前按 url+video_id 去重。

    保留最后一条：重跑通常比首次抓到的字段更全（例如补上了评论）。
    """
    latest: dict[str, VideoRecord] = {}
    for r in recs:
        latest[f"{r.url}|{r.video_id}"] = r
    uniq = list(latest.values())

    # 主页兜底行（url 就是主页、没有任何数据）：只要该主页已经抓到作品级数据，就不再保留
    covered = {r.url.split("/video/")[0] for r in uniq if r.video_id and "/video/" in r.url}
    return [r for r in uniq if not (r.url in covered and not r.play_count)]


# ------------------------------------------------------------------ 网络预检
def preflight(platforms: set[str]) -> bool:
    import requests

    targets = [("TikTok", "https://www.tiktok.com/"), ("Instagram", "https://www.instagram.com/")]
    ok = True
    for name, url in targets:
        if name.lower() not in platforms and "all" not in platforms:
            continue
        try:
            r = requests.get(url, headers={"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64)"},
                             timeout=15, proxies={"http": settings.proxy, "https": settings.proxy}
                             if settings.proxy else None)
            log.info("%-10s 可访问 HTTP %s（%s）", name, r.status_code,
                     "走代理" if settings.proxy else "直连")
        except Exception as exc:  # noqa: BLE001
            ok = False
            log.error("%-10s 不可访问：%s", name, str(exc)[:160])
    if not settings.proxy:
        log.warning("未配置 PROXY。国内网络直连这两个站点会失败，请在 .env 里填 PROXY")
    return ok


# ------------------------------------------------------------------ 主流程
def run(args: argparse.Namespace) -> int:
    targets = load_targets(ROOT / args.targets, args.brand, args.platform if args.platform != "all" else "")
    if not targets:
        log.error("目标清单为空，检查 %s", args.targets)
        return 1

    out_dir = Path(args.out)
    done: list[VideoRecord] = []
    seen: set[str] = set()
    if args.resume:
        done = load_checkpoint(out_dir)
        seen = {f"{r.url}|{r.video_id}" for r in done}
        log.info("断点续跑：已有 %d 条记录", len(done))

    log.info("共 %d 条链接待处理", len(targets))
    for idx, (brand, platform, url) in enumerate(targets, 1):
        if url in {r.url.split("|")[0] for r in done} and args.resume:
            log.info("[%d/%d] 跳过（已完成）%s", idx, len(targets), url)
            continue
        log.info("[%d/%d] %s  %s", idx, len(targets), brand, url)
        try:
            if platform == "tiktok":
                recs = tiktok.fetch(url, brand, args.videos, args.comments)
            else:
                recs = instagram.fetch(url, brand, args.comments)
        except SystemExit:
            raise
        except Exception as exc:  # noqa: BLE001
            log.exception("抓取异常：%s", exc)
            recs = [VideoRecord(platform=platform, brand=brand, url=url,
                                method="none", error=str(exc)[:300]).finalize()]

        recs = [r.finalize() for r in recs]
        done.extend(recs)
        append_checkpoint(out_dir, recs)
        log.info("  -> %d 条，播放量 %s", len(recs), [r.play_count for r in recs][:5])

        if idx < len(targets):
            sleep_jitter(settings.delay)

    # 导出以断点全量为准：分平台跑的时候，后一次运行不能把前一次的结果挤掉
    all_recs = dedupe(load_checkpoint(out_dir)) or done
    paths = export(all_recs, out_dir)
    log.info("==== 完成 ====")
    for k, v in paths.items():
        log.info("%-14s %s", k, v)

    failed = [r for r in done if r.error and not r.play_count]
    log.info("记录 %d 条，其中无有效数据 %d 条", len(done), len(failed))
    if failed:
        log.info("失败样例：%s", failed[0].error[:200])
    return 0


# ------------------------------------------------------------------ 离线自检
def self_test() -> int:
    from socialscrape.instagram import parse_embed, shortcode_from_url
    from socialscrape.tiktok import (
        extract_universal_data, parse_item_struct, parse_user_page,
        parse_video_page, username_from_url, video_id_from_url,
    )
    from socialscrape.utils import parse_count

    failures: list[str] = []

    def check(name: str, got, want) -> None:
        if got != want:
            failures.append(f"{name}: got={got!r} want={want!r}")
        else:
            print(f"  ok  {name} -> {got!r}")

    print("[1] 数值解析")
    check("parse_count('1.2M')", parse_count("1.2M"), 1_200_000)
    check("parse_count('3.4w')", parse_count("3.4w"), 34_000)
    check("parse_count('12,345')", parse_count("12,345"), 12_345)
    check("parse_count(88)", parse_count(88), 88)

    print("[2] URL 解析")
    check("tiktok username", username_from_url("https://www.tiktok.com/@irma.finds"), "irma.finds")
    check("tiktok user 带点号", username_from_url("https://www.tiktok.com/@grammie.of.10"), "grammie.of.10")
    check("tiktok video id", video_id_from_url("https://www.tiktok.com/@a/video/7300000000000000000"),
          "7300000000000000000")
    check("ig shortcode", shortcode_from_url("https://www.instagram.com/reel/DdO6y3MSSGk/"), "DdO6y3MSSGk")

    print("[3] TikTok itemStruct 映射（合成样例，字段名对齐真实结构）")
    item = {
        "id": "7300000000000000001",
        "desc": "test caption",
        "createTime": 1732000000,
        "author": {"uniqueId": "demo_account", "nickname": "Demo", "followerCount": 125000},
        "statsV2": {"playCount": "2400000", "diggCount": "188000",
                    "commentCount": "3120", "shareCount": "9400", "collectCount": "22000"},
        "video": {"duration": 31},
    }
    d = parse_item_struct(item)
    check("play_count", d["play_count"], 2_400_000)
    check("like_count", d["like_count"], 188_000)
    check("comment_count", d["comment_count"], 3_120)
    check("share_count", d["share_count"], 9_400)
    check("collect_count", d["collect_count"], 22_000)
    check("published_ts", d["published_ts"], 1_732_000_000)
    check("duration_s", d["duration_s"], 31.0)
    check("author", d["author"], "demo_account")

    rec = VideoRecord(platform="tiktok", brand="DEMO-A", url="u", **d).finalize()
    check("engagement_rate", rec.engagement_rate, round((188000 + 3120 + 9400) / 2400000 * 100, 4))
    check("published_at 非空", bool(rec.published_at), True)

    print("[4] 页面 JSON 提取")
    html = ('<html><script id="__UNIVERSAL_DATA_FOR_REHYDRATION__" type="application/json">'
            '{"__DEFAULT_SCOPE__":{"webapp.video-detail":{"statusCode":0,"itemInfo":'
            '{"itemStruct":' + json.dumps(item) + '}}}}</script></html>')
    check("universal_data", bool(extract_universal_data(html)), True)
    check("video page play", parse_video_page(html)["play_count"], 2_400_000)

    uhtml = ('<script id="__UNIVERSAL_DATA_FOR_REHYDRATION__" type="application/json">'
             '{"__DEFAULT_SCOPE__":{"webapp.user-detail":{"userInfo":{"user":'
             '{"uniqueId":"irma.finds","nickname":"Irma","signature":"hi"},'
             '"stats":{"followerCount":88000,"heartCount":900000,"videoCount":140}}}}}\n</script>')
    u = parse_user_page(uhtml)
    check("user followers", u["author_followers"], 88_000)
    check("user videoCount", u["author_videos"], 140)

    print("[5] Instagram embed 解析")
    ehtml = ('<script>{"edge_media_preview_like":{"count":4521},'
             '"edge_media_to_parent_comment":{"count":37},'
             '"taken_at_timestamp":1731500000,"owner":{"username":"somebrand"},'
             '"video_view_count":120345}</script>')
    e = parse_embed(ehtml)
    check("ig like", e["like_count"], 4_521)
    check("ig comment", e["comment_count"], 37)
    check("ig play", e["play_count"], 120_345)
    check("ig ts", e["published_ts"], 1_731_500_000)
    check("ig author", e["author"], "somebrand")

    print()
    if failures:
        print(f"自检失败 {len(failures)} 项：")
        for f in failures:
            print("  x", f)
        return 1
    print("全部自检通过（仅验证解析逻辑，不代表线上可抓取）")
    return 0


def main() -> int:
    ap = argparse.ArgumentParser(description="TikTok / Instagram 公开数据抓取")
    ap.add_argument("--platform", default="all", choices=["all", "tiktok", "instagram"])
    ap.add_argument("--brand", default="", help="只抓某个分组，如 DEMO-A")
    ap.add_argument("--videos", type=int, default=12, help="每个 TikTok 主页抓多少条作品")
    ap.add_argument("--comments", type=int, default=20, help="每条作品抓多少条评论，0 表示不抓")
    ap.add_argument("--out", default=str(settings.out_dir))
    ap.add_argument("--targets", default="targets.yaml")
    ap.add_argument("--resume", action="store_true", help="从断点继续，跳过已抓链接")
    ap.add_argument("--check", action="store_true", help="只做网络与凭据预检")
    ap.add_argument("--self-test", action="store_true", help="离线自检解析逻辑")
    ap.add_argument("-v", "--verbose", action="store_true")
    args = ap.parse_args()

    setup_logging(args.verbose)

    if args.self_test:
        return self_test()

    plat = {args.platform} if args.platform != "all" else {"tiktok", "instagram"}
    reachable = preflight(plat)

    if args.check:
        if "tiktok" in plat and not settings.ms_tokens:
            log.warning("TikTok 缺 msToken，L1 通道不可用（仅能走 HTML/oEmbed）")
        if "instagram" in plat and not (settings.ig_sessionid or settings.ig_username):
            log.warning("Instagram 缺 sessionid，L1 通道不可用（仅能走 yt-dlp/embed）")
        log.info("预检结束：%s", "可继续抓取" if reachable else "站点不可达，先解决网络")
        return 0 if reachable else 2

    if not reachable:
        log.error("目标站点不可达，已中止。检查 .env 里的 PROXY 或换网络环境。")
        return 2

    return run(args)


if __name__ == "__main__":
    raise SystemExit(main())
