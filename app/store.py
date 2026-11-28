"""SQLite 存储层。

设计取舍：
  - 不引 ORM。表结构就五张，手写 SQL 比引 SQLAlchemy 更轻，也方便直接 sqlite3 排查；
  - 每次操作开新连接（WAL 模式），后台抓取线程与 HTTP 请求线程互不干扰；
  - 作品以 (platform, video_id) 为唯一键，重抓同一条会更新而不是堆行。
"""
from __future__ import annotations

import json
import random
import sqlite3
import string
import threading
import time
from contextlib import contextmanager
from datetime import datetime
from pathlib import Path
from typing import Any, Iterable

ROOT = Path(__file__).resolve().parents[1]
OUT_DIR = ROOT / "out"
DB_PATH = OUT_DIR / "system.db"

_LOCK = threading.RLock()

SCHEMA = """
CREATE TABLE IF NOT EXISTS jobs (
    id          TEXT PRIMARY KEY,
    created_at  TEXT NOT NULL,
    started_at  TEXT,
    ended_at    TEXT,
    status      TEXT NOT NULL DEFAULT 'queued',
    total       INTEGER NOT NULL DEFAULT 0,
    done        INTEGER NOT NULL DEFAULT 0,
    params      TEXT NOT NULL DEFAULT '{}',
    note        TEXT DEFAULT '',
    heartbeat_at TEXT,
    attempts    INTEGER NOT NULL DEFAULT 0,
    resumed     INTEGER NOT NULL DEFAULT 0
);

-- node_id / claimed_at 是「多节点并行」的租约：哪台机器领走了这条链接。
-- 没有它就只能按整单分配，一个几千条的账号清单会全部压在最先启动的那台机器上。
CREATE TABLE IF NOT EXISTS targets (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    job_id      TEXT NOT NULL,
    brand       TEXT NOT NULL DEFAULT '',
    platform    TEXT NOT NULL,
    url         TEXT NOT NULL,
    status      TEXT NOT NULL DEFAULT 'pending',
    videos      INTEGER NOT NULL DEFAULT 0,
    error       TEXT DEFAULT '',
    attempts    INTEGER NOT NULL DEFAULT 0,
    updated_at  TEXT,
    node_id     TEXT DEFAULT '',
    claimed_at  TEXT
);
CREATE INDEX IF NOT EXISTS idx_targets_job ON targets(job_id);

CREATE TABLE IF NOT EXISTS videos (
    id              INTEGER PRIMARY KEY AUTOINCREMENT,
    job_id          TEXT,
    target_id       INTEGER,
    platform        TEXT NOT NULL,
    brand           TEXT NOT NULL DEFAULT '',
    url             TEXT NOT NULL,
    video_id        TEXT NOT NULL,
    author          TEXT DEFAULT '',
    author_followers INTEGER,
    caption         TEXT DEFAULT '',
    published_at    TEXT DEFAULT '',
    published_ts    INTEGER,
    duration_s      REAL,
    play_count      INTEGER,
    like_count      INTEGER,
    comment_count   INTEGER,
    share_count     INTEGER,
    collect_count   INTEGER,
    engagement_rate REAL,
    method          TEXT DEFAULT '',
    error           TEXT DEFAULT '',
    scraped_at      TEXT DEFAULT '',
    video_url       TEXT DEFAULT '',
    thumb_url       TEXT DEFAULT '',
    media_path      TEXT DEFAULT '',
    media_bytes     INTEGER,
    media_status    TEXT DEFAULT '',
    media_error     TEXT DEFAULT '',
    oss_key         TEXT DEFAULT '',
    oss_status      TEXT DEFAULT '',
    oss_bytes       INTEGER,
    oss_at          TEXT,
    oss_error       TEXT DEFAULT '',
    UNIQUE(platform, video_id)
);
CREATE INDEX IF NOT EXISTS idx_videos_brand ON videos(brand);
CREATE INDEX IF NOT EXISTS idx_videos_play ON videos(play_count DESC);

CREATE TABLE IF NOT EXISTS comments (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    video_ref   INTEGER NOT NULL,
    video_id    TEXT,
    text        TEXT,
    likes       INTEGER,
    user        TEXT,
    created_at  INTEGER
);
CREATE INDEX IF NOT EXISTS idx_comments_ref ON comments(video_ref);

CREATE TABLE IF NOT EXISTS logs (
    id      INTEGER PRIMARY KEY AUTOINCREMENT,
    job_id  TEXT,
    ts      TEXT NOT NULL,
    level   TEXT NOT NULL DEFAULT 'info',
    message TEXT NOT NULL,
    node_id TEXT DEFAULT ''
);
CREATE INDEX IF NOT EXISTS idx_logs_job ON logs(job_id, id);

-- 采集节点注册表：谁在跑、心跳几秒前、手上是哪个任务。
-- 单机时只有一行，多机时它就是「有哪些机器活着」的唯一事实来源。
CREATE TABLE IF NOT EXISTS nodes (
    node_id      TEXT PRIMARY KEY,
    host         TEXT DEFAULT '',
    ip           TEXT DEFAULT '',   -- 注册时看到的来源 IP（跨机排障第一眼要看的就是它）
    os           TEXT DEFAULT '',
    version      TEXT DEFAULT '',
    pid          INTEGER,
    first_seen   TEXT,              -- 第一次注册的时间：区分「新机器」和「老机器重启」
    started_at   TEXT,
    heartbeat_at TEXT,
    status       TEXT NOT NULL DEFAULT 'idle',
    current_job  TEXT DEFAULT '',
    proxy        TEXT DEFAULT '',
    note         TEXT DEFAULT ''
);

-- 节点配置（注册中心）：每个节点一条，字段留空表示「继承服务端默认」。
-- 这样新节点上线不用预先建记录，注册时自动插一条空记录即可继承，
-- 想单独指定出口再在管理端改——和 Nacos 的「默认配置 + 实例覆盖」是一个思路。
CREATE TABLE IF NOT EXISTS node_configs (
    node_id        TEXT PRIMARY KEY,
    proxy_pool     TEXT NOT NULL DEFAULT '',
    polite_delay   REAL,
    headless       INTEGER,
    enabled        INTEGER NOT NULL DEFAULT 1,
    note           TEXT NOT NULL DEFAULT '',
    config_version INTEGER NOT NULL DEFAULT 1,
    updated_at     TEXT
);

-- 网络探针结果：解决「心跳正常但活干不了」这类故障。
-- 失联回收只能发现机器死了；这台表能发现机器活着却出不去（代理挂了、出口被封）。
-- 只保留每节点最近若干条（写入时清理），页面与决策只看最新一条 + 最近几天的连续失败。
CREATE TABLE IF NOT EXISTS node_probes (
    id            INTEGER PRIMARY KEY AUTOINCREMENT,
    node_id       TEXT NOT NULL,
    ts            INTEGER NOT NULL,
    verdict       TEXT NOT NULL DEFAULT 'ok',   -- ok | degraded | down
    local_ok      INTEGER NOT NULL DEFAULT 0,
    local_ms      INTEGER NOT NULL DEFAULT 0,
    exit_ok       INTEGER NOT NULL DEFAULT 0,
    exit_ms       INTEGER NOT NULL DEFAULT 0,
    exit_ip       TEXT DEFAULT '',
    exit_via      TEXT DEFAULT '',
    target_ok     INTEGER NOT NULL DEFAULT 0,
    target_ms     INTEGER NOT NULL DEFAULT 0,
    target_status INTEGER NOT NULL DEFAULT 0,
    proxy         TEXT DEFAULT '',
    note          TEXT DEFAULT '',
    detail        TEXT DEFAULT ''
);
CREATE INDEX IF NOT EXISTS idx_probes_node ON node_probes(node_id, id DESC);
"""


def now() -> str:
    return datetime.now().strftime("%Y-%m-%d %H:%M:%S")


# 老库升级用：CREATE TABLE IF NOT EXISTS 不会给已存在的表加列，
# 所以新字段一律走这里补齐（幂等，可反复执行）。
_MIGRATIONS: dict[str, list[tuple[str, str]]] = {
    "jobs": [
        ("heartbeat_at", "TEXT"),
        ("attempts", "INTEGER NOT NULL DEFAULT 0"),
        ("resumed", "INTEGER NOT NULL DEFAULT 0"),
        # 多机：任务归属哪个采集节点、什么时候被领走
        ("node_id", "TEXT DEFAULT ''"),
        ("claimed_at", "TEXT"),
    ],
    "targets": [
        ("attempts", "INTEGER NOT NULL DEFAULT 0"),
        # 租约：这条链接被哪台机器领走、什么时候领的。节点失联时只回收它手上的。
        ("node_id", "TEXT DEFAULT ''"),
        ("claimed_at", "TEXT"),
    ],
    # 日志要记「谁写的」。没有这一列时，多机并联的日志是一锅粥，
    # 报错后不知道该远程登哪台机器；补上它才能按节点筛、按节点下钻。
    "logs": [
        ("node_id", "TEXT DEFAULT ''"),
    ],
    # 老库的 nodes 只有 node_id/host/pid，注册信息补这几个字段才能在页面上
    # 看出「哪台机器、什么系统、什么时候第一次连上来的」。
    "nodes": [
        ("ip", "TEXT DEFAULT ''"),
        ("os", "TEXT DEFAULT ''"),
        ("version", "TEXT DEFAULT ''"),
        ("first_seen", "TEXT"),
    ],
    "videos": [
        ("oss_key", "TEXT DEFAULT ''"),
        ("oss_status", "TEXT DEFAULT ''"),
        ("oss_bytes", "INTEGER"),
        ("oss_at", "TEXT"),
        ("oss_error", "TEXT DEFAULT ''"),
    ],
}


def _migrate(conn: sqlite3.Connection) -> list[str]:
    added: list[str] = []
    for table, cols in _MIGRATIONS.items():
        have = {r[1] for r in conn.execute(f"PRAGMA table_info({table})")}
        for name, decl in cols:
            if name not in have:
                conn.execute(f"ALTER TABLE {table} ADD COLUMN {name} {decl}")
                added.append(f"{table}.{name}")
    return added


@contextmanager
def db():
    OUT_DIR.mkdir(parents=True, exist_ok=True)
    with _LOCK:
        conn = sqlite3.connect(DB_PATH, timeout=30)
        conn.row_factory = sqlite3.Row
        # WAL 让「抓取线程写」与「HTTP 线程读」不互相阻塞；
        # busy_timeout 兜住写锁竞争，synchronous=NORMAL 在 WAL 下仍安全且快得多。
        conn.execute("PRAGMA journal_mode=WAL")
        conn.execute("PRAGMA busy_timeout=30000")
        conn.execute("PRAGMA synchronous=NORMAL")
        try:
            yield conn
            conn.commit()
        finally:
            conn.close()


def init() -> None:
    OUT_DIR.mkdir(parents=True, exist_ok=True)
    with db() as conn:
        conn.executescript(SCHEMA)
        _migrate(conn)


# ------------------------------------------------------------------ 任务
def _new_id() -> str:
    return datetime.now().strftime("%m%d-%H%M") + "-" + "".join(
        random.choices(string.ascii_lowercase + string.digits, k=3))


def create_job(targets: list[dict[str, str]], params: dict[str, Any]) -> str:
    jid = _new_id()
    with db() as conn:
        conn.execute(
            "INSERT INTO jobs(id, created_at, status, total, params) VALUES(?,?,?,?,?)",
            (jid, now(), "queued", len(targets), json.dumps(params, ensure_ascii=False)),
        )
        for t in targets:
            conn.execute(
                "INSERT INTO targets(job_id, brand, platform, url, status, updated_at)"
                " VALUES(?,?,?,?, 'pending', ?)",
                (jid, t.get("brand", ""), t["platform"], t["url"], now()),
            )
    return jid


def get_job(jid: str) -> dict[str, Any] | None:
    with db() as conn:
        row = conn.execute("SELECT * FROM jobs WHERE id=?", (jid,)).fetchone()
        if not row:
            return None
        job = dict(row)
        job["params"] = json.loads(job.get("params") or "{}")
        job["targets"] = [dict(r) for r in conn.execute(
            "SELECT * FROM targets WHERE job_id=? ORDER BY id", (jid,))]
    return job


def list_jobs(limit: int = 30) -> list[dict[str, Any]]:
    with db() as conn:
        rows = conn.execute("SELECT * FROM jobs ORDER BY created_at DESC LIMIT ?", (limit,)).fetchall()
        out = []
        for r in rows:
            d = dict(r)
            d["params"] = json.loads(d.get("params") or "{}")
            # 多机并行跑同一单时，"这单是谁在跑"不再是一个值。
            d["nodes"] = [x["node_id"] for x in conn.execute(
                "SELECT DISTINCT node_id FROM targets WHERE job_id=?"
                " AND COALESCE(node_id,'')<>'' ORDER BY node_id", (d["id"],))]
            c = conn.execute(
                "SELECT SUM(status='pending') p, SUM(status='running') r,"
                " SUM(status='failed') f, SUM(status='done') o"
                " FROM targets WHERE job_id=?", (d["id"],)).fetchone()
            d["t_pending"], d["t_running"] = int(c["p"] or 0), int(c["r"] or 0)
            d["t_failed"], d["t_done"] = int(c["f"] or 0), int(c["o"] or 0)
            out.append(d)
    return out


def update_job(jid: str, **fields: Any) -> None:
    if not fields:
        return
    cols = ", ".join(f"{k}=?" for k in fields)
    with db() as conn:
        conn.execute(f"UPDATE jobs SET {cols} WHERE id=?", (*fields.values(), jid))


def set_target(tid: int, status: str, error: str = "", videos: int | None = None) -> str:
    """更新一条链接的状态，顺手把所属任务的进度收敛一次，返回 job_id。

    进度在这里聚合而不是留给 worker 上报，是因为多机并行时「我跑了 7 条」这种
    局部计数没有意义；以 targets 为准算一次，谁写都一样。
    """
    with db() as conn:
        if videos is None:
            conn.execute("UPDATE targets SET status=?, error=?, updated_at=? WHERE id=?",
                         (status, error[:400], now(), tid))
        else:
            conn.execute("UPDATE targets SET status=?, error=?, videos=?, updated_at=? WHERE id=?",
                         (status, error[:400], videos, now(), tid))
        row = conn.execute("SELECT job_id FROM targets WHERE id=?", (tid,)).fetchone()
    jid = row["job_id"] if row else ""
    if jid:
        sync_job_progress(jid)
    return jid


def next_targets(jid: str, node_id: str = "", limit: int = 0) -> list[dict[str, Any]]:
    """待跑链接。

    带 node_id 时是「领一批」（把状态改成 running 并盖章归属），不带时是纯读，
    保持老行为给列表 / 调试用。worker 走前者，才能多机并行且不重复抓。
    """
    if node_id:
        return claim_targets(jid, node_id, limit or TARGET_BATCH)
    with db() as conn:
        return [dict(r) for r in conn.execute(
            "SELECT * FROM targets WHERE job_id=? AND status='pending' ORDER BY id", (jid,))]


def cancel_job(jid: str) -> dict[str, Any]:
    """取消任务：把还没跑完的链接直接标成 skipped。

    以前只是给本进程的 worker 打个标记，多机时远端节点根本看不到，
    点「取消」之后页面上还在一条条往前跑。取消是控制面的意图，
    必须落到库里，所有节点下一批就领不到活了。
    """
    with db() as conn:
        cur = conn.execute(
            "UPDATE targets SET status='skipped', error='任务被取消',"
            " node_id='', claimed_at=NULL, updated_at=?"
            " WHERE job_id=? AND status IN ('pending','running')", (now(), jid))
        conn.execute("UPDATE jobs SET status='cancelled', ended_at=? WHERE id=?", (now(), jid))
        skipped = cur.rowcount
    return {"ok": True, "skipped": skipped}


def retry_failed_targets(jid: str) -> dict[str, Any]:
    """把失败/跳过的链接放回队列，成功的保持不动 —— 网络恢复后一键补跑。

    比「重新粘一遍链接」可靠：不会重复抓已经成功的账号，也不会因为手滑漏掉几个。
    """
    with db() as conn:
        job = conn.execute("SELECT * FROM jobs WHERE id=?", (jid,)).fetchone()
        if not job:
            return {"ok": False, "note": "任务不存在"}
        if job["status"] in ("running", "queued"):
            return {"ok": False, "note": "任务还在跑，先取消或等它结束"}
        retryable = conn.execute(
            "SELECT COUNT(*) c FROM targets WHERE job_id=? AND status IN ('failed','skipped')",
            (jid,)).fetchone()["c"]
        if not retryable:
            return {"ok": False, "note": "没有需要重试的链接"}
        conn.execute("UPDATE targets SET status='pending', error='', attempts=0,"
                     " node_id='', claimed_at=NULL"
                     " WHERE job_id=? AND status IN ('failed','skipped')", (jid,))
        finished = conn.execute(
            "SELECT COUNT(*) c FROM targets WHERE job_id=? AND status='done'", (jid,)
        ).fetchone()["c"]
        conn.execute("UPDATE jobs SET status='queued', ended_at=NULL, done=?, note=?,"
                     " heartbeat_at=? WHERE id=?",
                     (finished, f"手动重试 {retryable} 个失败链接", now(), jid))
    return {"ok": True, "retried": retryable, "kept": finished}


# ------------------------------------------------------------------ 作品
VIDEO_COLS = (
    "job_id", "target_id", "platform", "brand", "url", "video_id", "author",
    "author_followers", "caption", "published_at", "published_ts", "duration_s",
    "play_count", "like_count", "comment_count", "share_count", "collect_count",
    "engagement_rate", "method", "error", "scraped_at", "video_url", "thumb_url",
)


def upsert_video_data(data: dict[str, Any]) -> int:
    """按字段字典写入一条作品，返回 videos.id。

    独立出来是给远端节点用的：那边的抓取结果要通过 HTTP 送回来，
    在服务端拿到的是 JSON 字典而不是 VideoRec 对象。两边共用这一段 SQL，
    避免「远端入库」和「本地入库」慢慢长出两套行为。
    """
    data = {k: data.get(k) for k in VIDEO_COLS}
    data["video_id"] = data["video_id"] or data["url"]
    with db() as conn:
        conn.execute(
            f"INSERT INTO videos({', '.join(VIDEO_COLS)}) VALUES({', '.join('?' * len(VIDEO_COLS))})"
            " ON CONFLICT(platform, video_id) DO UPDATE SET "
            + ", ".join(f"{k}=excluded.{k}" for k in VIDEO_COLS if k not in ("platform", "video_id")),
            tuple(data[k] for k in VIDEO_COLS),
        )
        row = conn.execute("SELECT id FROM videos WHERE platform=? AND video_id=?",
                           (data["platform"], data["video_id"])).fetchone()
    return int(row["id"])


def upsert_video(rec: Any, job_id: str, target_id: int) -> int:
    """写入/更新一条作品，返回 videos.id。媒体字段单独由 set_media 更新。"""
    data = {k: getattr(rec, k, None) for k in VIDEO_COLS}
    data["job_id"], data["target_id"] = job_id, target_id
    return upsert_video_data(data)


def set_media(vid: int, *, path: str = "", size: int | None = None,
              status: str = "", error: str = "", video_url: str = "", thumb_url: str = "",
              clear_error: bool = False, platform: str = "", video_id: str = "") -> None:
    """更新媒体状态。

    platform / video_id 本地用不到（只有 path 就够），是给远端节点回传用的：
    remote_store 需要这两个值才能把文件放到服务端正确的目录里。
    """
    sets, vals = [], []
    if path:
        sets.append("media_path=?"); vals.append(path)
    if size is not None:
        sets.append("media_bytes=?"); vals.append(size)
    if status:
        sets.append("media_status=?"); vals.append(status)
    if error:
        sets.append("media_error=?"); vals.append(error[:400])
    elif clear_error:
        sets.append("media_error=''")
    if video_url:
        sets.append("video_url=?"); vals.append(video_url)
    if thumb_url:
        sets.append("thumb_url=?"); vals.append(thumb_url)
    if not sets:
        return
    with db() as conn:
        conn.execute(f"UPDATE videos SET {', '.join(sets)} WHERE id=?", (*vals, vid))


def replace_comments(video_ref: int, video_id: str, comments: Iterable[dict[str, Any]]) -> int:
    rows = list(comments)
    with db() as conn:
        conn.execute("DELETE FROM comments WHERE video_ref=?", (video_ref,))
        conn.executemany(
            "INSERT INTO comments(video_ref, video_id, text, likes, user, created_at) VALUES(?,?,?,?,?,?)",
            [(video_ref, video_id, (c.get("text") or "")[:2000], c.get("likes"),
              c.get("user"), c.get("created_at")) for c in rows],
        )
    return len(rows)


SORTABLE = {
    "play_count", "like_count", "comment_count", "share_count", "engagement_rate",
    "published_ts", "scraped_at", "author", "brand", "platform", "author_followers",
    "duration_s", "media_bytes", "id",
}


def query_videos(*, platform: str = "", brand: str = "", q: str = "", only_media: bool = False,
                 status: str = "", sort: str = "play_count", order: str = "desc",
                 limit: int = 60, offset: int = 0) -> dict[str, Any]:
    where, params = ["1=1"], []
    if platform:
        where.append("platform=?"); params.append(platform)
    if brand:
        where.append("brand=?"); params.append(brand)
    if q:
        where.append("(author LIKE ? OR caption LIKE ? OR brand LIKE ?)")
        params += [f"%{q}%"] * 3
    if only_media:
        where.append("media_status='ok'")
    if status == "fail":
        where.append("play_count IS NULL")
    elif status == "ok":
        where.append("play_count IS NOT NULL")
    sort = sort if sort in SORTABLE else "play_count"
    order = "ASC" if str(order).lower() == "asc" else "DESC"
    w = " AND ".join(where)
    with db() as conn:
        total = conn.execute(f"SELECT COUNT(*) c FROM videos WHERE {w}", params).fetchone()["c"]
        rows = conn.execute(
            f"SELECT * FROM videos WHERE {w} ORDER BY {sort} IS NULL, {sort} {order} LIMIT ? OFFSET ?",
            (*params, limit, offset),
        ).fetchall()
        items = []
        for r in rows:
            d = dict(r)
            d["comment_samples"] = conn.execute(
                "SELECT COUNT(*) c FROM comments WHERE video_ref=?", (d["id"],)).fetchone()["c"]
            items.append(d)
    return {"total": total, "items": items}


def get_video(vid: int) -> dict[str, Any] | None:
    with db() as conn:
        row = conn.execute("SELECT * FROM videos WHERE id=?", (vid,)).fetchone()
        if not row:
            return None
        d = dict(row)
        d["comments"] = [dict(c) for c in conn.execute(
            "SELECT text, likes, user, created_at FROM comments WHERE video_ref=?"
            " ORDER BY likes DESC, id ASC", (vid,))]
    return d


def get_video_by_code(platform: str, video_id: str) -> dict[str, Any] | None:
    with db() as conn:
        row = conn.execute("SELECT * FROM videos WHERE platform=? AND video_id=?",
                           (platform, video_id)).fetchone()
    return dict(row) if row else None


def distinct(field: str) -> list[str]:
    field = field if field in ("brand", "platform") else "brand"
    with db() as conn:
        return [r[field] for r in conn.execute(
            f"SELECT DISTINCT {field} FROM videos WHERE {field}<>'' ORDER BY {field}")]


def stats() -> dict[str, Any]:
    with db() as conn:
        overall = conn.execute(
            "SELECT COUNT(*) n, COALESCE(SUM(play_count),0) play, COALESCE(SUM(like_count),0) likes,"
            " COALESCE(SUM(comment_count),0) cmts, COALESCE(SUM(media_bytes),0) bytes,"
            " SUM(CASE WHEN media_status='ok' THEN 1 ELSE 0 END) with_media,"
            " SUM(CASE WHEN play_count IS NULL THEN 1 ELSE 0 END) failed FROM videos").fetchone()
        by_brand = [dict(r) for r in conn.execute(
            "SELECT brand, platform, COUNT(*) n, COALESCE(SUM(play_count),0) play,"
            " COALESCE(AVG(NULLIF(play_count,0)),0) avg_play,"
            " COALESCE(AVG(engagement_rate),0) er,"
            " SUM(CASE WHEN media_status='ok' THEN 1 ELSE 0 END) with_media"
            " FROM videos GROUP BY brand, platform ORDER BY play DESC")]
        jobs = conn.execute("SELECT COUNT(*) c FROM jobs").fetchone()["c"]
        comments = conn.execute("SELECT COUNT(*) c FROM comments").fetchone()["c"]
    d = dict(overall)
    d.update({"by_brand": by_brand, "jobs": jobs, "comments_saved": comments})
    return d


# ------------------------------------------------------------------ 日志
def add_log(job_id: str, message: str, level: str = "info", node_id: str = "") -> None:
    """写一条任务日志。node_id 记「谁写的」，多机时是唯一能定位到机器的手段。"""
    with db() as conn:
        conn.execute("INSERT INTO logs(job_id, ts, level, message, node_id) VALUES(?,?,?,?,?)",
                     (job_id, now(), level, message[:2000], (node_id or "")[:64]))


def list_logs(job_id: str, after_id: int = 0, limit: int = 300) -> list[dict[str, Any]]:
    with db() as conn:
        return [dict(r) for r in conn.execute(
            "SELECT id, ts, level, message, node_id FROM logs WHERE job_id=? AND id>?"
            " ORDER BY id LIMIT ?", (job_id, after_id, limit))]


def node_recent_logs(node_id: str, limit: int = 80) -> list[dict[str, Any]]:
    """某台机器最近的日志，跨任务。

    节点抽屉里要回答的是「这台机器刚才在干嘛、为什么报错」，
    而不是「某个任务的全部日志」，所以按 node_id 查、不带 job 条件。
    """
    with db() as conn:
        return [dict(r) for r in conn.execute(
            "SELECT id, job_id, ts, level, message FROM logs WHERE node_id=?"
            " ORDER BY id DESC LIMIT ?", (node_id, limit))][::-1]


def job_node_breakdown(job_id: str) -> list[dict[str, Any]]:
    """整单按节点切片：每台机器领了多少、跑完多少、手上正在跑哪条。

    数据本来就在 targets.node_id 里，只是从来没聚合出来给页面看。
    集群形态下「整单进度 120/3000」说明不了问题——得知道是 3 台各跑 40，
    还是 1 台跑 120、另外两台在空转。
    """
    with db() as conn:
        rows = [dict(r) for r in conn.execute(
            "SELECT COALESCE(NULLIF(node_id,''),'') AS node_id,"
            " COUNT(*) AS total,"
            " SUM(status='pending') AS pending,"
            " SUM(status='running') AS running,"
            " SUM(status='done') AS done,"
            " SUM(status='failed') AS failed,"
            " SUM(status='skipped') AS skipped"
            " FROM targets WHERE job_id=? GROUP BY COALESCE(NULLIF(node_id,''),'')"
            " ORDER BY running DESC, done DESC", (job_id,))]
        for r in rows:
            for k in ("total", "pending", "running", "done", "failed", "skipped"):
                r[k] = int(r.get(k) or 0)
            # 正在跑的那条链接：抽屉/分片里显示「它现在卡在哪」比数字更有用
            cur = conn.execute(
                "SELECT url, brand FROM targets WHERE job_id=? AND node_id=? AND status='running'"
                " ORDER BY claimed_at DESC LIMIT 1", (job_id, r["node_id"])).fetchone()
            r["current_url"] = cur["url"] if cur else ""
            r["current_brand"] = cur["brand"] if cur else ""
    return rows


def node_task_stats(node_id: str) -> dict[str, Any]:
    """单台机器的累计账：一共领过多少条、跑成多少、失败多少、在跑几个任务。"""
    with db() as conn:
        t = conn.execute(
            "SELECT COUNT(*) total, SUM(status='done') done, SUM(status='failed') failed,"
            " SUM(status='running') running FROM targets WHERE node_id=?", (node_id,)).fetchone()
        j = conn.execute(
            "SELECT COUNT(DISTINCT job_id) c FROM targets WHERE node_id=?", (node_id,)).fetchone()
    return {"targets": int(t["total"] or 0), "done": int(t["done"] or 0),
            "failed": int(t["failed"] or 0), "running": int(t["running"] or 0),
            "jobs": int(j["c"] or 0)}


def node_jobs(node_id: str, limit: int = 8) -> list[dict[str, Any]]:
    """这台机器碰过的任务，每个带它自己那一份的进度（不是整单进度）。

    节点抽屉里问的是「这台机器在哪些单子里出过力、各干了多少」，
    所以 done/total 都按 node_id 过滤后算，跟概览里的整单数字刻意不同。
    """
    with db() as conn:
        rows = [dict(r) for r in conn.execute(
            "SELECT job_id, COUNT(*) total, SUM(status='done') done,"
            " SUM(status='failed') failed, SUM(status='running') running,"
            " MAX(COALESCE(claimed_at,'')) last_at"
            " FROM targets WHERE node_id=? GROUP BY job_id"
            " ORDER BY last_at DESC LIMIT ?", (node_id, limit))]
        for r in rows:
            job_row = conn.execute("SELECT status FROM jobs WHERE id=?",
                                   (r["job_id"],)).fetchone()
            r["status"] = job_row["status"] if job_row else ""
    for r in rows:
        for k in ("total", "done", "failed", "running"):
            r[k] = int(r.get(k) or 0)
    return rows


# ------------------------------------------------------------------ 导出
def all_records(job_id: str = "") -> list[Any]:
    """还原成 VideoRecord 列表，复用原有 export.py 出 Excel/CSV。"""
    import sys

    src = str(ROOT / "src")
    if src not in sys.path:
        sys.path.insert(0, src)
    from socialscrape.models import VideoRecord

    with db() as conn:
        sql = "SELECT * FROM videos"
        params: tuple = ()
        if job_id:
            sql += " WHERE job_id=?"
            params = (job_id,)
        sql += " ORDER BY play_count DESC"
        rows = [dict(r) for r in conn.execute(sql, params)]
        recs = []
        for r in rows:
            rec = VideoRecord(**{k: r.get(k) for k in VideoRecord.__dataclass_fields__ if k in r})
            rec.comments = [dict(c) for c in conn.execute(
                "SELECT text, likes, user, created_at FROM comments WHERE video_ref=? ORDER BY likes DESC",
                (r["id"],))]
            recs.append(rec)
    return recs


# ------------------------------------------------------------------ 历史迁移
def bootstrap_from_checkpoint() -> int:
    """首次启动时把之前 CLI 抓的 .checkpoint.jsonl 导入，界面不至于空白。"""
    ckpt = OUT_DIR / ".checkpoint.jsonl"
    if not ckpt.exists():
        return 0
    with db() as conn:
        if conn.execute("SELECT COUNT(*) c FROM videos").fetchone()["c"] > 0:
            return 0

    jid = "legacy-" + datetime.now().strftime("%m%d")
    with db() as conn:
        conn.execute("INSERT OR IGNORE INTO jobs(id, created_at, status, total, done, params, note)"
                     " VALUES(?,?,?,?,?,?,?)",
                     (jid, now(), "done", 0, 0, "{}", "历史 CLI 抓取结果导入"))
    n = 0
    for line in ckpt.read_text(encoding="utf-8").splitlines():
        try:
            d = json.loads(line)
        except json.JSONDecodeError:
            continue
        cols = [c for c in VIDEO_COLS if c in d]
        d.setdefault("job_id", jid)
        d["job_id"] = jid
        d["target_id"] = None
        d["video_id"] = d.get("video_id") or d.get("url")
        with db() as conn:
            conn.execute(
                f"INSERT INTO videos({', '.join(VIDEO_COLS)})"
                f" VALUES({', '.join('?' * len(VIDEO_COLS))})"
                " ON CONFLICT(platform, video_id) DO NOTHING",
                tuple(d.get(c) for c in VIDEO_COLS),
            )
            row = conn.execute("SELECT id FROM videos WHERE platform=? AND video_id=?",
                               (d.get("platform"), d.get("video_id"))).fetchone()
        if row:
            replace_comments(int(row["id"]), d.get("video_id", ""), d.get("comments") or [])
        n += 1
    update_job(jid, total=n, done=n)
    return n


def videos_missing_media(limit: int = 50) -> list[dict[str, Any]]:
    """还没落到本地的作品，按播放量优先补下。"""
    with db() as conn:
        return [dict(r) for r in conn.execute(
            "SELECT * FROM videos WHERE COALESCE(media_status,'')<>'ok'"
            " ORDER BY play_count DESC LIMIT ?", (limit,))]


def count_missing_media() -> int:
    with db() as conn:
        return conn.execute(
            "SELECT COUNT(*) c FROM videos WHERE COALESCE(media_status,'')<>'ok'").fetchone()["c"]


def touch_job(jid: str) -> None:
    """心跳：worker 每推进一点就盖个时间戳，看门狗据此判断「卡死」而不是「慢」。"""
    with db() as conn:
        conn.execute("UPDATE jobs SET heartbeat_at=? WHERE id=?", (now(), jid))


# ------------------------------------------------------------------ 节点 / 任务认领
def _parse_ts(ts: str | None) -> datetime | None:
    if not ts:
        return None
    try:
        return datetime.strptime(ts, "%Y-%m-%d %H:%M:%S")
    except (ValueError, TypeError):
        return None


def node_heartbeat(node_id: str, *, status: str = "idle", current_job: str = "",
                   proxy: str = "", note: str = "", host: str = "",
                   pid: int | None = None, ip: str = "", os_name: str = "",
                   version: str = "") -> None:
    """节点每转一圈盖一次心跳。API 与 agent 共用一个库，页面据此判断谁在线。

    注册时额外带上 ip / 系统 / 客户端版本；心跳只带状态。用 NULLIF 而不是直接
    =excluded 是为了让「心跳没带这些字段」时不会把注册时存下的信息抹成空串。
    """
    t = now()
    for attempt in (0, 1):
        try:
            with db() as conn:
                conn.execute(
                    "INSERT INTO nodes(node_id, host, ip, os, version, pid, first_seen,"
                    " started_at, heartbeat_at, status, current_job, proxy, note)"
                    " VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?)"
                    " ON CONFLICT(node_id) DO UPDATE SET heartbeat_at=excluded.heartbeat_at,"
                    " status=excluded.status, current_job=excluded.current_job,"
                    " proxy=excluded.proxy, note=excluded.note,"
                    " pid=COALESCE(excluded.pid, nodes.pid),"
                    " host=COALESCE(NULLIF(excluded.host, ''), nodes.host),"
                    " ip=COALESCE(NULLIF(excluded.ip, ''), nodes.ip),"
                    " os=COALESCE(NULLIF(excluded.os, ''), nodes.os),"
                    " version=COALESCE(NULLIF(excluded.version, ''), nodes.version),"
                    " first_seen=COALESCE(nodes.first_seen, excluded.first_seen)",
                    (node_id, host, ip, os_name, version, pid, t, t, t, status,
                     current_job, proxy, note[:200]))
            return
        except sqlite3.OperationalError:
            # 刚重启时第一次写偶尔会拿到 readonly（旧 WAL 句柄未释放），重试一次即可；
            # 心跳丢一次还能等下一轮，但连丢两轮节点就会被判失联，所以值得重试。
            if attempt:
                raise
            time.sleep(0.2)


def list_nodes(lease_min: float = 3.0) -> list[dict[str, Any]]:
    """节点列表，附带「心跳距今多少秒 / 是否在线」。"""
    cutoff = datetime.now().timestamp() - lease_min * 60
    with db() as conn:
        rows = [dict(r) for r in conn.execute("SELECT * FROM nodes ORDER BY node_id")]
        for r in rows:
            n = conn.execute("SELECT COUNT(*) c FROM jobs WHERE node_id=? AND status='running'",
                             (r["node_id"],)).fetchone()["c"]
            r["running_jobs"] = n
            # 手上压着多少条链接 —— 判断「这台机器是不是真在干活」比看任务数准
            r["running_targets"] = conn.execute(
                "SELECT COUNT(*) c FROM targets WHERE node_id=? AND status='running'",
                (r["node_id"],)).fetchone()["c"]
    for r in rows:
        ts = _parse_ts(r.get("heartbeat_at"))
        age = int(datetime.now().timestamp() - ts.timestamp()) if ts else None
        r["age_s"] = age
        r["online"] = bool(age is not None and ts.timestamp() >= cutoff)
    return rows


# 一次领多少条链接。太小 → 每个批次都要一次跨机往返；太大 → 节点被 kill 时
# 手上压着的未跑完链接就多，回收后重跑的浪费也大。20 条在「几千条任务 + 十台
# 机器」的量级下，往返开销和浪费都比较平衡。
TARGET_BATCH = 20


# ------------------------------------------------------------------ 探针
# 每节点保留多少条历史。探针默认 5 分钟一次，200 条 ≈ 16 小时，足够看「什么时候
# 开始坏的」；不清理的话一年下来这张表会是几十万行，而没人会去看那么早的记录。
PROBE_KEEP = 200
# 超过这么久没探测过，结论就不再可信。网络状态变得比这快，拿 3 小时前的
# 「出口正常」去下判断，比没有结论更糟。
PROBE_STALE_S = 900


def save_probe(node_id: str, res: dict[str, Any], keep: int = PROBE_KEEP) -> dict[str, Any]:
    """存一次探测结果；返回上一条的出口 IP，供调用方判断出口漂移。"""
    loc = res.get("local") or {}
    ex = res.get("exit") or {}
    tg = res.get("target") or {}
    ts = int(res.get("ts") or time.time())
    with db() as conn:
        prev = conn.execute(
            "SELECT exit_ip FROM node_probes WHERE node_id=? ORDER BY id DESC LIMIT 1",
            (node_id,)).fetchone()
        conn.execute(
            "INSERT INTO node_probes(node_id, ts, verdict, local_ok, local_ms, exit_ok,"
            " exit_ms, exit_ip, exit_via, target_ok, target_ms, target_status,"
            " proxy, note, detail) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (node_id, ts, res.get("verdict") or "ok",
             int(bool(loc.get("ok"))), int(loc.get("ms") or 0),
             int(bool(ex.get("ok"))), int(ex.get("ms") or 0),
             ex.get("ip") or "", ex.get("via") or "",
             int(bool(tg.get("ok"))), int(tg.get("ms") or 0),
             int(tg.get("status") or 0),
             res.get("proxy") or "", (res.get("note") or "")[:300],
             json.dumps(res, ensure_ascii=False)[:4000]))
        # 只留最近 keep 条：探针每几分钟一条，不清理就是无限增长
        conn.execute(
            "DELETE FROM node_probes WHERE node_id=? AND id <= ("
            " SELECT id FROM node_probes WHERE node_id=?"
            " ORDER BY id DESC LIMIT 1 OFFSET ?)", (node_id, node_id, keep))
    return {"prev_ip": (prev["exit_ip"] if prev else "") or "", "ts": ts}


def latest_probes() -> dict[str, dict[str, Any]]:
    """每个节点最新一条探测结果，并带「上一条」的出口 IP（页面据此提示漂移）。

    一次取全部而不是每节点查一次：节点是十台量级，全表按 node_id,id 倒序扫一遍
    比十次单节点查询更省，也保证看到的是同一时点的快照。
    """
    with db() as conn:
        rows = [dict(r) for r in conn.execute(
            "SELECT * FROM node_probes ORDER BY node_id, id DESC")]
    out: dict[str, dict[str, Any]] = {}
    for d in rows:
        nid = d["node_id"]
        if nid not in out:
            out[nid] = d
        elif not out[nid].get("prev_ip"):
            # 同一节点第二次遇到 = 上一条记录，它的出口 IP 正是「上一次」
            out[nid]["prev_ip"] = d.get("exit_ip") or ""
    now_ts = time.time()
    for d in out.values():
        d.setdefault("prev_ip", "")
        d["age_s"] = max(int(now_ts - int(d.get("ts") or 0)), 0)
        d["stale"] = d["age_s"] > PROBE_STALE_S
    return out


def probe_streak(node_id: str, limit: int = 3) -> dict[str, Any]:
    """最近几次探测：连续失败才算真故障，单次抖动不该停任务。

    同时给出最新一条距今多久（age_s）——过期的结论不能拿来停任务，
    否则昨天代理挂过一次，今天恢复了两小时还领不到活。
    """
    with db() as conn:
        rows = [dict(r) for r in conn.execute(
            "SELECT verdict, ts FROM node_probes WHERE node_id=?"
            " ORDER BY id DESC LIMIT ?", (node_id, limit))]
    fails = 0
    for r in rows:
        if r["verdict"] == "ok":
            break
        fails += 1
    return {"verdicts": [r["verdict"] for r in rows], "fails": fails,
            "last_ok": bool(rows) and rows[0]["verdict"] == "ok",
            "age_s": max(int(time.time() - int(rows[0]["ts"])), 0) if rows else None}


def probe_history(node_id: str, limit: int = 60) -> list[dict[str, Any]]:
    with db() as conn:
        return [dict(r) for r in conn.execute(
            "SELECT ts, verdict, exit_ip, exit_ok, target_ok, target_status, note"
            " FROM node_probes WHERE node_id=? ORDER BY id DESC LIMIT ?",
            (node_id, limit))]


def acquire_job(node_id: str) -> dict[str, Any] | None:
    """找一单「还有链接没跑」的任务，标成运行中并返回。

    和原来的 claim_next_job 的区别：不再要求任务处于 queued。多台机器并行跑同一
    单任务时必须这样——否则谁先领走，任务就变成 running，第二台机器看到没有
    queued 就永远闲着，几千条链接全压在第一名手里。
    """
    t = now()
    with db() as conn:
        row = conn.execute(
            "SELECT t.job_id AS jid FROM targets t JOIN jobs j ON j.id = t.job_id"
            " WHERE t.status='pending' AND j.status IN ('queued','running','interrupted')"
            " GROUP BY t.job_id ORDER BY MIN(t.id) LIMIT 1").fetchone()
        if not row:
            return None
        jid = row["jid"]
        conn.execute(
            "UPDATE jobs SET status='running', node_id=?, heartbeat_at=?,"
            " started_at=COALESCE(started_at, ?) WHERE id=?", (node_id, t, t, jid))
    return get_job(jid)


def claim_targets(jid: str, node_id: str, limit: int = TARGET_BATCH) -> list[dict[str, Any]]:
    """从这单任务里原子领一批 pending 链接，返回真正抢到的那些。

    「先 SELECT 再 UPDATE」在这里是安全的：SQLite 单条 UPDATE 会拿写锁，而
    UPDATE 里带了 `AND status='pending'`——两台机器同时看中同一批时，第二台的
    rowcount 是 0，改选出来的行也就查不到，返回空批次，等下一轮再领。
    """
    t = now()
    with db() as conn:
        ids = [r["id"] for r in conn.execute(
            "SELECT id FROM targets WHERE job_id=? AND status='pending' ORDER BY id LIMIT ?",
            (jid, max(1, int(limit))))]
        if not ids:
            return []
        q = ",".join("?" * len(ids))
        conn.execute(
            f"UPDATE targets SET status='running', node_id=?, claimed_at=?, updated_at=?"
            f" WHERE id IN ({q}) AND status='pending'", (node_id, t, t, *ids))
        rows = [dict(r) for r in conn.execute(
            f"SELECT * FROM targets WHERE id IN ({q}) AND node_id=? AND status='running'",
            (*ids, node_id))]
    return rows


def sync_job_progress(jid: str) -> dict[str, int]:
    """按 targets 的真实状态回写 jobs.done / status。

    多节点时不能再让某个节点把自己看到的条数直接写进 jobs.done —— 那是局部视角，
    两边会互相覆盖，页面上进度就会来回跳。以 targets 为准做一次聚合并覆盖，
    谁写都一样，永远收敛到同一个值。
    """
    with db() as conn:
        rows = conn.execute(
            "SELECT status, COUNT(*) n FROM targets WHERE job_id=? GROUP BY status",
            (jid,)).fetchall()
        c = {r["status"]: int(r["n"]) for r in rows}
        pending, running = c.get("pending", 0), c.get("running", 0)
        done = c.get("done", 0)
        finished = done + c.get("failed", 0) + c.get("skipped", 0)
        total = sum(c.values())
        job = conn.execute("SELECT status FROM jobs WHERE id=?", (jid,)).fetchone()
        if not job:
            return c
        if pending == 0 and running == 0:
            if job["status"] not in ("cancelled", "done", "failed"):
                new = "done" if done else ("failed" if finished else "queued")
                conn.execute("UPDATE jobs SET done=?, status=?, ended_at=COALESCE(ended_at, ?)"
                             " WHERE id=?", (finished, new, now(), jid))
            else:
                conn.execute("UPDATE jobs SET done=? WHERE id=?", (finished, jid))
        else:
            conn.execute("UPDATE jobs SET done=? WHERE id=?", (finished, jid))
    return {"total": total, "pending": pending, "running": running,
            "done": done, "finished": finished}


def claim_next_job(node_id: str) -> dict[str, Any] | None:
    """兼容旧调用名：agent / remote_store 都还在用这个名字。"""
    return acquire_job(node_id)


def queue_depth() -> dict[str, int]:
    with db() as conn:
        q = conn.execute("SELECT COUNT(*) c FROM jobs WHERE status='queued'").fetchone()["c"]
        r = conn.execute("SELECT COUNT(*) c FROM jobs WHERE status='running'").fetchone()["c"]
        p = conn.execute("SELECT COUNT(*) c FROM targets WHERE status='pending'").fetchone()["c"]
        w = conn.execute("SELECT COUNT(*) c FROM targets WHERE status='running'").fetchone()["c"]
    return {"queued": q, "running": r, "pending_targets": p, "running_targets": w}


# ---------------------------------------------------------------- 节点配置
# 空字段 = 继承服务端默认。所以「新节点注册」不需要管理员先建记录：
# ensure_node_config 插一条全空的即可，改的时候只改差异。
def ensure_node_config(node_id: str) -> dict[str, Any]:
    """给节点补一条「全继承」配置；已经有了就什么都不做。

    写入失败不抛异常：注册中心和业务端共用这个库，两边同时启动时，上一次进程
    残留的 WAL 句柄偶尔会让新进程第一次写拿到 `readonly database`（Windows 上
    共享冲突的表现）。补配置行不是关键路径——读的时候会按「全继承」兜底，
    等用户真的改配置时还会再写一次，所以这里静默降级比让注册接口 500 好。
    """
    try:
        with db() as conn:
            conn.execute(
                "INSERT INTO node_configs (node_id, updated_at) VALUES (?, ?)"
                " ON CONFLICT(node_id) DO NOTHING", (node_id, now()))
    except sqlite3.OperationalError:
        pass
    return get_node_config(node_id) or {}


def get_node_config(node_id: str) -> dict[str, Any] | None:
    with db() as conn:
        row = conn.execute("SELECT * FROM node_configs WHERE node_id=?", (node_id,)).fetchone()
    return dict(row) if row else None


def list_node_configs() -> list[dict[str, Any]]:
    with db() as conn:
        return [dict(r) for r in conn.execute("SELECT * FROM node_configs ORDER BY node_id")]


def save_node_config(node_id: str, *, proxy_pool: str | None = None,
                     polite_delay: float | None = None, headless: bool | None = None,
                     enabled: bool = True, note: str = "") -> dict[str, Any]:
    """全量覆盖式保存，并把 config_version +1，让节点知道该重新拉了。"""
    t = now()
    hp = None if headless is None else (1 if headless else 0)
    with db() as conn:
        conn.execute(
            "INSERT INTO node_configs (node_id, proxy_pool, polite_delay, headless,"
            " enabled, note, config_version, updated_at) VALUES (?,?,?,?,?,?,1,?)"
            " ON CONFLICT(node_id) DO UPDATE SET proxy_pool=excluded.proxy_pool,"
            " polite_delay=excluded.polite_delay, headless=excluded.headless,"
            " enabled=excluded.enabled, note=excluded.note,"
            " config_version=node_configs.config_version+1, updated_at=excluded.updated_at",
            (node_id, (proxy_pool or "").strip(), polite_delay, hp,
             1 if enabled else 0, note[:200], t))
    return get_node_config(node_id) or {}


def delete_node_config(node_id: str) -> None:
    """删掉单独配置，回到继承默认。"""
    with db() as conn:
        conn.execute("DELETE FROM node_configs WHERE node_id=?", (node_id,))


def drop_node(node_id: str) -> None:
    """把节点从列表里摘掉（只删注册痕迹，不动它的任务与作品）。"""
    with db() as conn:
        conn.execute("DELETE FROM nodes WHERE node_id=?", (node_id,))
        conn.execute("DELETE FROM node_configs WHERE node_id=?", (node_id,))


def release_node_targets(node_id: str, note: str = "") -> list[dict[str, Any]]:
    """把某台机器手上的链接退回队列，并刷新受影响任务的进度。

    只退「它自己领走的那几条」，不碰别的机器正在跑的 —— 这是目标级租约相对
    「整单回收」最实际的收益：一台机器挂了，最多浪费它手上那 20 条，
    而不是把一单几千条全部推倒重来。
    """
    t = now()
    with db() as conn:
        jids = [r["job_id"] for r in conn.execute(
            "SELECT DISTINCT job_id FROM targets WHERE node_id=? AND status='running'",
            (node_id,))]
        if not jids:
            return []
        cur = conn.execute(
            "UPDATE targets SET status='pending', error=?, node_id='', claimed_at=NULL,"
            " updated_at=? WHERE node_id=? AND status='running'",
            (note[:200], t, node_id))
        released = cur.rowcount
    out: list[dict[str, Any]] = []
    for j in jids:
        c = sync_job_progress(j)
        out.append({"job": j, "node": node_id, "released": released, "counts": c})
    return out


def requeue_dead_nodes(lease_min: float = 3.0) -> list[dict[str, Any]]:
    """心跳断了的节点 → 标离线，把它手上的链接退回队列。

    没有这一步，机器被 kill 或重启后那几条链接会永久停在 running，
    页面上看着「一直在跑」，实际一行没动。由 API 进程每 60s 调一次。
    """
    cutoff = datetime.now().timestamp() - lease_min * 60
    dead: list[dict[str, Any]] = []
    with db() as conn:
        nodes = [dict(r) for r in conn.execute("SELECT * FROM nodes")]
        for n in nodes:
            ts = _parse_ts(n.get("heartbeat_at"))
            if ts is None or ts.timestamp() >= cutoff:
                continue
            if n.get("status") == "offline":
                continue
            dead.append(n)
        for n in dead:
            conn.execute("UPDATE nodes SET status='offline', current_job='' WHERE node_id=?",
                         (n["node_id"],))
    out: list[dict[str, Any]] = []
    for n in dead:
        out.extend(release_node_targets(
            n["node_id"], f"节点 {n['node_id']} 心跳中断（{n.get('heartbeat_at')}），任务退回队列"))
    # 没有归属节点的 running 是历史遗留（旧版本没有 targets.node_id）。
    # 只在「一个节点都没注册」时回收，避免误伤刚起来还没写心跳的节点。
    if not nodes:
        with db() as conn:
            orphan = conn.execute(
                "UPDATE targets SET status='pending', error='无归属节点的中断任务，自动续跑'"
                " WHERE status='running' AND COALESCE(node_id,'')=''")
            released = orphan.rowcount
            jids = [r["job_id"] for r in conn.execute(
                "SELECT DISTINCT job_id FROM targets WHERE status='pending'"
                " AND error LIKE '%无归属节点%'")] if released else []
        # 聚合要另开连接：这里还握着写事务，嵌套写会互相等锁
        for j in jids:
            out.append({"job": j, "node": "", "released": released,
                        "counts": sync_job_progress(j)})
    return out


def requeue_node_jobs(node_id: str) -> list[dict[str, Any]]:
    """节点自己重启时，把上次没跑完的链接捡回来重跑（不用等心跳超时）。"""
    return release_node_targets(node_id, f"节点 {node_id} 重启，任务退回队列")


def retry_target(tid: int) -> int:
    """目标级重试计数，返回累计尝试次数（含首次）。"""
    with db() as conn:
        conn.execute("UPDATE targets SET attempts=attempts+1, updated_at=? WHERE id=?",
                     (now(), tid))
        row = conn.execute("SELECT attempts FROM targets WHERE id=?", (tid,)).fetchone()
    return int(row["attempts"]) if row else 1


def resume_interrupted_jobs(local_only: bool = False) -> list[dict[str, Any]]:
    """服务重启后把没跑完的任务捡回来，而不是整单判死。

    原来的做法是「重启即 failed」，等于一次 Ctrl+C 就废掉一个跑了两小时的
    任务。这里改成：撤销 running 目标（没写完的不算数），保留 done 的，
    把任务重新置为 queued，由调用方重新入队 —— 已完成的链接不会重抓。

    注意区分两种 queued：
      - 真正在排队等 worker 的（外部模式下可能正等 agent 来领）→ 原样返回即可，
        不改 note、不动 resumed，否则每重启一次就假报一次「续跑」；
      - 被中断过的（interrupted / running）→ 才做退回重建。
    """
    out: list[dict[str, Any]] = []
    with db() as conn:
        sql = "SELECT id, total, status FROM jobs WHERE status IN ('running','queued','interrupted')"
        if local_only:
            # 外部采集模式下，别的节点手上的任务不能抢，只捡没人认领的
            sql += " AND COALESCE(node_id,'')=''"
        rows = conn.execute(sql).fetchall()
        for r in rows:
            jid = r["id"]
            if r["status"] == "queued":
                pending = conn.execute(
                    "SELECT COUNT(*) c FROM targets WHERE job_id=? AND status='pending'",
                    (jid,)).fetchone()["c"]
                finished = conn.execute(
                    "SELECT COUNT(*) c FROM targets WHERE job_id=? AND status IN"
                    " ('done','failed','skipped')", (jid,)).fetchone()["c"]
                if pending:
                    out.append({"id": jid, "pending": pending, "finished": finished,
                                "total": r["total"], "note": "重启前就在排队，继续等待",
                                "resumed": False})
                continue
            # 断电/强杀时停在 running 的目标：结果不完整，退回 pending 重跑
            conn.execute("UPDATE targets SET status='pending', error=''"
                         " WHERE job_id=? AND status='running'", (jid,))
            conn.execute("UPDATE targets SET status='pending', error=''"
                         " WHERE job_id=? AND status='skipped' AND error LIKE '%重启%'", (jid,))
            pending = conn.execute(
                "SELECT COUNT(*) c FROM targets WHERE job_id=? AND status='pending'",
                (jid,)).fetchone()["c"]
            finished = conn.execute(
                "SELECT COUNT(*) c FROM targets WHERE job_id=? AND status IN ('done','failed','skipped')",
                (jid,)).fetchone()["c"]
            if pending == 0:
                conn.execute("UPDATE jobs SET status='done', ended_at=?, note='重启时已无待跑目标'"
                             " WHERE id=?", (now(), jid))
                continue
            conn.execute(
                "UPDATE jobs SET status='queued', note=?, heartbeat_at=?,"
                " resumed=resumed+1 WHERE id=?",
                (f"服务重启，自动续跑剩余 {pending} 个链接", now(), jid))
            out.append({"id": jid, "pending": pending, "finished": finished,
                        "total": r["total"], "note": "服务重启，自动续跑", "resumed": True})
    return out


def stalled_jobs(minutes: int = 20) -> list[dict[str, Any]]:
    """心跳超时的 running 任务（进程还在但线程已挂/浏览器卡死）。"""
    cutoff = datetime.now().timestamp() - minutes * 60
    with db() as conn:
        rows = [dict(r) for r in conn.execute("SELECT * FROM jobs WHERE status='running'")]
    out = []
    for r in rows:
        ts = r.get("heartbeat_at") or r.get("started_at")
        if not ts:
            continue
        try:
            if datetime.strptime(ts, "%Y-%m-%d %H:%M:%S").timestamp() < cutoff:
                out.append(r)
        except ValueError:
            continue
    return out


def videos_missing_comments(limit: int = 30) -> list[dict[str, Any]]:
    """原帖有评论、但库里一条评论都没存的作品；按播放量优先补。

    只挑 TikTok：IG 的评论走登录态接口，需要另一条通道，这里不混着做。
    """
    with db() as conn:
        return [dict(r) for r in conn.execute(
            "SELECT v.* FROM videos v"
            " WHERE v.platform='tiktok' AND COALESCE(v.comment_count,0)>0"
            "   AND v.url LIKE '%/video/%'"
            "   AND NOT EXISTS (SELECT 1 FROM comments c WHERE c.video_ref=v.id)"
            " ORDER BY v.play_count DESC LIMIT ?", (limit,))]


def count_missing_comments() -> int:
    with db() as conn:
        return conn.execute(
            "SELECT COUNT(*) c FROM videos v"
            " WHERE v.platform='tiktok' AND COALESCE(v.comment_count,0)>0"
            "   AND v.url LIKE '%/video/%'"
            "   AND NOT EXISTS (SELECT 1 FROM comments c WHERE c.video_ref=v.id)"
        ).fetchone()["c"]


def all_media_rows() -> list[dict[str, Any]]:
    """校验用：所有作品的媒体记录（只取需要的列，几百条也很轻）。"""
    with db() as conn:
        return [dict(r) for r in conn.execute(
            "SELECT id, platform, video_id, author, url, media_path, media_bytes,"
            " media_status, media_error, oss_key, oss_status, oss_bytes"
            " FROM videos ORDER BY play_count DESC")]


# ------------------------------------------------------------------ OSS 备份
def oss_pending(limit: int = 30) -> list[dict[str, Any]]:
    """本地已下载、但还没成功备份到 OSS 的作品。"""
    with db() as conn:
        return [dict(r) for r in conn.execute(
            "SELECT id, platform, video_id, author, media_path, media_bytes, oss_status"
            " FROM videos WHERE media_status='ok' AND COALESCE(media_path,'')<>''"
            "   AND COALESCE(oss_status,'')<>'ok'"
            " ORDER BY play_count DESC LIMIT ?", (limit,))]


def count_oss_pending() -> int:
    with db() as conn:
        return conn.execute(
            "SELECT COUNT(*) c FROM videos WHERE media_status='ok'"
            " AND COALESCE(media_path,'')<>'' AND COALESCE(oss_status,'')<>'ok'"
        ).fetchone()["c"]


def set_oss(vid: int, *, key: str = "", status: str = "", size: int | None = None,
            error: str = "", clear_error: bool = False) -> None:
    sets, vals = [], []
    if key:
        sets.append("oss_key=?"); vals.append(key)
    if status:
        sets.append("oss_status=?"); vals.append(status)
    if size is not None:
        sets.append("oss_bytes=?"); vals.append(size)
    if error:
        sets.append("oss_error=?"); vals.append(error[:400])
    elif clear_error:
        sets.append("oss_error=''")
    if not sets:
        return
    sets.append("oss_at=?")
    vals.append(now())
    with db() as conn:
        conn.execute(f"UPDATE videos SET {', '.join(sets)} WHERE id=?", (*vals, vid))


def oss_stats() -> dict[str, Any]:
    with db() as conn:
        row = conn.execute(
            "SELECT COUNT(*) n,"
            " SUM(CASE WHEN oss_status='ok' THEN 1 ELSE 0 END) ok,"
            " SUM(CASE WHEN oss_status='failed' THEN 1 ELSE 0 END) failed,"
            " COALESCE(SUM(CASE WHEN oss_status='ok' THEN oss_bytes ELSE 0 END),0) bytes"
            " FROM videos WHERE media_status='ok'").fetchone()
        last = conn.execute(
            "SELECT oss_at FROM videos WHERE oss_status='ok' ORDER BY oss_at DESC LIMIT 1"
        ).fetchone()
    return {"local": row["n"] or 0, "ok": row["ok"] or 0, "failed": row["failed"] or 0,
            "bytes": row["bytes"] or 0, "pending": count_oss_pending(),
            "last_at": (last["oss_at"] if last else "") or ""}
