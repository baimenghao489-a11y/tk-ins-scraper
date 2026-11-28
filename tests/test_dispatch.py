"""多节点分批领取的自检：不重复、不遗漏、异常能回收。

不用 pytest 也能直接跑：python tests/test_dispatch.py
"""
from __future__ import annotations

import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from app import store  # noqa: E402


def _fresh_db() -> Path:
    tmp = Path(tempfile.mkdtemp(prefix="scope-test-")) / "system.db"
    store.DB_PATH = tmp
    store.OUT_DIR = tmp.parent
    store.init()
    return tmp


def test_batches_cover_everything_once() -> None:
    _fresh_db()
    targets = [{"brand": f"b{i}", "platform": "tiktok",
                "url": f"https://www.tiktok.com/@u{i}"} for i in range(57)]
    jid = store.create_job(targets, {"videos": 3, "comments": 0,
                                     "download": False, "thumbnail": False})

    # 三个节点轮流领，每次 10 条
    got: dict[int, str] = {}
    for _ in range(50):
        node = f"win-0{(_ % 3) + 1}"
        job = store.acquire_job(node)
        if not job:
            break
        batch = store.next_targets(jid, node, 10)
        if not batch:
            break
        for t in batch:
            assert t["id"] not in got, f"链接 {t['id']} 被两批同时领到"
            got[t["id"]] = node

    assert len(got) == 57, f"应领满 57 条，实际 {len(got)}"
    assert set(got.values()) == {"win-01", "win-02", "win-03"}, "三台机器都应分到活"

    counts = store.sync_job_progress(jid)
    assert counts["running"] == 57 and counts["pending"] == 0

    # 全部跑完 → 任务自动结束
    for tid, node in got.items():
        store.set_target(tid, "done", "", 1)
    job = store.get_job(jid)
    assert job["status"] == "done", job["status"]
    assert job["done"] == 57


def test_release_only_own_batch() -> None:
    _fresh_db()
    targets = [{"brand": "", "platform": "tiktok", "url": f"https://tiktok.com/@x{i}"}
               for i in range(30)]
    jid = store.create_job(targets, {})
    a = store.next_targets(jid, "win-01", 10)
    b = store.next_targets(jid, "win-02", 10)
    assert len(a) == 10 and len(b) == 10

    store.set_target(a[0]["id"], "done", "", 0)
    # win-01 挂了：只退它手上的，win-02 的不动
    out = store.release_node_targets("win-01", "节点失联")
    assert out and out[0]["released"] == 9

    c = store.next_targets(jid, "win-03", 20)
    assert len(c) == 10 + 9, f"应剩 10(未领) + 9(退回)，实际 {len(c)}"
    still_b = store.get_job(jid)["targets"]
    assert sum(1 for t in still_b if t["node_id"] == "win-02") == 10, "别人的租约被动了"


def test_cancel_stops_new_claims() -> None:
    _fresh_db()
    targets = [{"brand": "", "platform": "tiktok", "url": f"https://tiktok.com/@c{i}"}
               for i in range(12)]
    jid = store.create_job(targets, {})
    store.next_targets(jid, "win-01", 5)
    res = store.cancel_job(jid)
    assert res["skipped"] == 12, res
    assert store.get_job(jid)["status"] == "cancelled"
    assert store.next_targets(jid, "win-02", 5) == [], "取消后不应还能领到活"


if __name__ == "__main__":
    for name, fn in list(globals().items()):
        if name.startswith("test_") and callable(fn):
            fn()
            print("✓", name)
    print("全部通过")
