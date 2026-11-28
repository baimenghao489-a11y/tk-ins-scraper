"""导出：CSV（Excel 友好） / Excel（含汇总页） / 原始 JSON。"""
from __future__ import annotations

import json
from collections import defaultdict
from pathlib import Path
from typing import Any, Iterable

from .models import VideoRecord, comment_row
from .utils import log

MAIN_COLUMNS = [
    ("platform", "平台"), ("brand", "分组"), ("author", "账号"),
    ("author_followers", "粉丝数"), ("play_count", "播放量"),
    ("like_count", "点赞"), ("comment_count", "评论数"),
    ("share_count", "分享"), ("collect_count", "收藏"),
    ("engagement_rate", "互动率%"), ("published_at", "发布时间"),
    ("duration_s", "时长(s)"), ("caption", "文案"),
    ("comments_sampled", "已采评论数"), ("top_comments", "评论样例"),
    ("method", "抓取通道"), ("error", "备注"), ("url", "链接"),
    ("video_id", "作品ID"), ("scraped_at", "抓取时间"),
]


def _write_csv(path: Path, headers: list[str], rows: Iterable[dict[str, Any]]) -> None:
    import csv

    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("w", newline="", encoding="utf-8-sig") as f:
        w = csv.DictWriter(f, fieldnames=headers, extrasaction="ignore")
        w.writeheader()
        w.writerows(rows)
    log.info("已写出 %s", path)


def export(records: list[VideoRecord], out_dir: Path) -> dict[str, Path]:
    out_dir.mkdir(parents=True, exist_ok=True)
    rows = [r.to_row() for r in records]
    cmt_rows = [comment_row(r, c) for r in records for c in r.comments]

    main_csv = out_dir / "videos.csv"
    cmt_csv = out_dir / "comments.csv"
    raw_json = out_dir / "raw.json"
    xlsx = out_dir / "report.xlsx"

    _write_csv(main_csv, [c[0] for c in MAIN_COLUMNS], rows)
    _write_csv(cmt_csv, ["platform", "brand", "video_id", "author", "comment_text",
                         "comment_likes", "comment_author", "comment_created_at", "url"], cmt_rows)

    raw_json.write_text(
        json.dumps([{**r.to_row(), "comments": r.comments} for r in records],
                   ensure_ascii=False, indent=2),
        encoding="utf-8",
    )

    try:
        _export_xlsx(xlsx, rows, cmt_rows)
    except ModuleNotFoundError:
        log.warning("未安装 openpyxl，跳过 Excel 导出（CSV 已生成）")
        xlsx = Path()

    paths = {"videos_csv": main_csv, "comments_csv": cmt_csv, "raw_json": raw_json}
    if xlsx.exists():
        paths["xlsx"] = xlsx
    return paths


def _export_xlsx(path: Path, rows: list[dict[str, Any]], cmt_rows: list[dict[str, Any]]) -> None:
    from openpyxl import Workbook
    from openpyxl.styles import Alignment, Font, PatternFill
    from openpyxl.utils import get_column_letter

    wb = Workbook()
    ws = wb.active
    ws.title = "作品数据"

    header_fill = PatternFill("solid", fgColor="1F3864")
    header_font = Font(color="FFFFFF", bold=True, size=10)

    def style_header(sheet, headers: list[str]) -> None:
        sheet.append(headers)
        for i, _ in enumerate(headers, 1):
            c = sheet.cell(row=1, column=i)
            c.fill, c.font = header_fill, header_font
            c.alignment = Alignment(horizontal="center", vertical="center")
        sheet.freeze_panes = "A2"

    style_header(ws, [c[1] for c in MAIN_COLUMNS])
    for r in rows:
        ws.append([r.get(c[0]) for c in MAIN_COLUMNS])

    widths = {"平台": 10, "分组": 10, "账号": 18, "文案": 40, "评论样例": 45, "链接": 45, "备注": 30}
    for i, (_, label) in enumerate(MAIN_COLUMNS, 1):
        ws.column_dimensions[get_column_letter(i)].width = widths.get(label, 12)

    # 汇总页
    ws2 = wb.create_sheet("分组合计")
    agg: dict[str, dict[str, Any]] = defaultdict(lambda: {"n": 0, "play": 0, "like": 0, "cmt": 0})
    for r in rows:
        k = f"{r['platform']}/{r['brand']}"
        a = agg[k]
        a["n"] += 1
        a["play"] += r.get("play_count") or 0
        a["like"] += r.get("like_count") or 0
        a["cmt"] += r.get("comment_count") or 0
    style_header(ws2, ["分组", "作品数", "播放合计", "点赞合计", "评论合计", "平均播放"])
    for k, a in sorted(agg.items()):
        ws2.append([k, a["n"], a["play"], a["like"], a["cmt"],
                    round(a["play"] / a["n"]) if a["n"] else 0])
    for i in range(1, 7):
        ws2.column_dimensions[get_column_letter(i)].width = 16

    # 评论页
    ws3 = wb.create_sheet("评论")
    heads = ["platform", "brand", "video_id", "author", "comment_text",
             "comment_likes", "comment_author", "comment_created_at", "url"]
    style_header(ws3, heads)
    for c in cmt_rows:
        ws3.append([c.get(h) for h in heads])
    ws3.column_dimensions["E"].width = 80

    wb.save(path)
    log.info("已写出 %s", path)
