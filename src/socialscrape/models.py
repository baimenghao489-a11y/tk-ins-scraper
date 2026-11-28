"""统一数据模型：TikTok 与 Instagram 归一到同一张宽表。"""
from __future__ import annotations

from dataclasses import dataclass, field, asdict
from datetime import datetime, timezone
from typing import Any


def _pct(num: float | None, den: float | None) -> float | None:
    if num is None or not den:
        return None
    return round(num / den * 100, 4)


@dataclass
class VideoRecord:
    """一条作品（TikTok video / Instagram reel）。"""

    platform: str                     # tiktok | instagram
    brand: str                        # 分组名，如 DEMO-A / DEMO-B
    url: str                          # 原始链接
    video_id: str = ""
    author: str = ""
    author_followers: int | None = None
    caption: str = ""
    published_at: str = ""            # 本地时区 ISO 字符串
    published_ts: int | None = None    # Unix 秒
    duration_s: float | None = None
    play_count: int | None = None      # 播放量
    like_count: int | None = None      # 点赞
    comment_count: int | None = None   # 评论总数
    share_count: int | None = None     # 分享（IG 不公开）
    collect_count: int | None = None   # 收藏（IG 不公开）
    engagement_rate: float | None = None  # (赞+评+转)/播放 *100
    comments: list[dict[str, Any]] = field(default_factory=list)
    method: str = ""                   # 实际命中的抓取通道
    error: str = ""
    scraped_at: str = ""
    # ---- 媒体（视频本体 / 封面）----
    video_url: str = ""                # 抓取时截获的媒体直链，下载用
    thumb_url: str = ""
    media_path: str = ""               # 本地视频相对路径（out/media/...）
    media_bytes: int | None = None
    media_status: str = ""             # ok | failed | skipped
    media_error: str = ""

    def finalize(self) -> "VideoRecord":
        if not self.scraped_at:
            self.scraped_at = datetime.now(timezone.utc).astimezone().strftime("%Y-%m-%d %H:%M:%S")
        if self.published_ts and not self.published_at:
            self.published_at = (
                datetime.fromtimestamp(self.published_ts, tz=timezone.utc)
                .astimezone()
                .strftime("%Y-%m-%d %H:%M:%S")
            )
        if self.engagement_rate is None:
            interactions = sum(x for x in (self.like_count, self.comment_count, self.share_count) if x)
            self.engagement_rate = _pct(interactions or None, self.play_count)
        return self

    # ---------- 输出相关 ----------
    def comments_summary(self, limit: int = 3) -> str:
        texts = [str(c.get("text", "")).replace("\n", " ")[:80] for c in self.comments[:limit]]
        return " | ".join(t for t in texts if t)

    def to_row(self) -> dict[str, Any]:
        """导出用的一行；comments 不内联，另存 CSV。"""
        d = asdict(self)
        for k in ("comments", "video_url", "thumb_url"):
            d.pop(k, None)
        d["comments_sampled"] = len(self.comments)
        d["top_comments"] = self.comments_summary()
        return d


COMMENT_FIELDS = [
    "platform", "brand", "video_id", "author", "comment_text",
    "comment_likes", "comment_author", "comment_created_at", "url",
]


def comment_row(rec: VideoRecord, c: dict[str, Any]) -> dict[str, Any]:
    return {
        "platform": rec.platform,
        "brand": rec.brand,
        "video_id": rec.video_id,
        "author": rec.author,
        "comment_text": (c.get("text") or "").replace("\n", " "),
        "comment_likes": c.get("likes"),
        "comment_author": c.get("user"),
        "comment_created_at": c.get("created_at"),
        "url": rec.url,
    }
