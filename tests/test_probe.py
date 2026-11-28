"""探针判定规则自检：不管网络环境如何，这几条判断必须稳定。

重点不是「能不能连通外网」——那取决于跑测试的机器；而是「拿到什么样的
三层结果，该得出什么结论、该不该停发任务」。规则错了，上线后的表现是
所有机器一起停摆，比没有探针更糟。

跑法：python tests/test_probe.py
"""
from __future__ import annotations

import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from app import probe  # noqa: E402

OK_LAYERS = {
    "local": {"ok": True, "ms": 40, "err": ""},
    "exit": {"ok": True, "ms": 300, "ip": "1.1.1.1", "via": "proxy", "err": ""},
    "target": {"ok": True, "ms": 500, "status": 200, "err": ""},
}
DOWN_LOCAL = {**OK_LAYERS, "local": {"ok": False, "ms": 9000, "err": "timeout"}}
BAD_EXIT = {**OK_LAYERS, "exit": {"ok": False, "ms": 9000, "ip": "", "err": "proxy 502"},
            "target": {"ok": False, "ms": 0, "status": 0, "err": "出口不可用，未探测"}}
BAD_TARGET = {**OK_LAYERS, "target": {"ok": False, "ms": 8000, "status": 403,
                                      "err": "HTTP 403"}}


def judge_case(name: str, layers: dict, want_verdict: str, want_in: str = "") -> None:
    v, note = probe.judge(layers["local"], layers["exit"], layers["target"])
    assert v == want_verdict, f"{name}: 期望 {want_verdict}，得到 {v}（{note}）"
    if want_in:
        assert want_in in note, f"{name}: 说明里该提到「{want_in}」，实际是 {note}"
    print(f"  ✓ {name} → {v}：{note[:60]}")


def latest(verdict: str, exit_ok: bool, age_s: int = 30) -> dict:
    return {"verdict": verdict, "exit_ok": exit_ok,
            "note": "出口不可用（proxy 502）", "ts": int(time.time()) - age_s,
            "age_s": age_s}


def streak(fails: int, age_s: int = 30) -> dict:
    return {"fails": fails, "age_s": age_s,
            "verdicts": ["degraded"] * fails + ["ok"]}


def main() -> int:
    print("判定：三层结果 → 结论")
    judge_case("三层全通", OK_LAYERS, "ok")
    # 裸 TCP 直连被墙、但靠代理出网且目标站能打开：这就是能干活，不能判 down。
    # 早期版本这里判 down，结果中国大陆的采集机每条探针都红一次。
    judge_case("直连不通但出口可用", DOWN_LOCAL, "ok", "经出口")
    judge_case("本机彻底断网", {**BAD_EXIT, "local": {"ok": False, "ms": 9000,
                                                  "err": "timeout"}}, "down", "本机")
    judge_case("直连不通且目标站被拦", {**DOWN_LOCAL, "target": {"ok": False, "ms": 800,
                                                        "status": 403, "err": "HTTP 403"}},
               "degraded", "风控")
    judge_case("代理挂了", BAD_EXIT, "degraded", "出口")
    judge_case("出口被 403", BAD_TARGET, "degraded", "风控")
    judge_case("TLS 被中断", {**OK_LAYERS, "target": {"ok": False, "ms": 300, "status": 0,
                                                    "err": "SSLError: EOF occurred"}},
               "degraded", "TLS")

    print("暂停发活：只有「连续失败 + 新鲜 + 出口不通」才停")
    cases = [
        ("连续 2 次失败、出口不通", latest("degraded", False), streak(2), True),
        ("只失败 1 次", latest("degraded", False), streak(1), False),
        ("出口其实还通（只是目标站失败）", latest("degraded", True), streak(3), False),
        ("结论已过期（1 小时前）", latest("degraded", False, 3600), streak(2, 3600), False),
        ("最近一次恢复 ok", latest("ok", True), streak(0), False),
        ("从未探测", None, {}, False),
        ("连续 5 次失败", latest("down", False), streak(5), True),
    ]
    for name, lat, st, want in cases:
        got, why = probe.should_pause(lat, st, 900)
        assert got == want, f"{name}: 期望 {want}，得到 {got}（{why}）"
        print(f"  ✓ {name} → {'暂停' if got else '继续发活'}"
              + (f"：{why[:50]}" if got else ""))

    print("重测节奏：失败要快、稳定放慢")
    assert probe.next_interval(0, 300, 30, 6) == 300      # 正常 → 常规间隔
    assert probe.next_interval(1, 300, 30, 6) == 30       # 刚失败 → 30 秒后重测
    assert probe.next_interval(6, 300, 30, 6) == 30       # 还在密集期
    assert probe.next_interval(7, 300, 30, 6) == 300      # 真的坏了 → 别刷屏
    print("  ✓ 0 次→300s，1~6 次→30s，7 次以上→300s")

    print("其他")
    assert probe.drift("1.1.1.1", "2.2.2.2").startswith("出口 IP 变化")
    assert probe.drift("1.1.1.1", "1.1.1.1") == ""
    assert probe.drift("", "1.1.1.1") == ""
    assert probe._ip_of('{"ip":"8.8.8.8"}') == "8.8.8.8"          # noqa: SLF001
    assert probe._ip_of("2408:8207:1834::1\n") == "2408:8207:1834::1"  # noqa: SLF001
    assert probe._ip_of("garbage") == ""                          # noqa: SLF001
    print("  ✓ 漂移判定与 IP 解析（含 IPv6）")

    print("\n全部通过")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
