"""出口 IP 池。

为什么要有这一层：
  单出口是整个系统最脆的地方 —— 出口一抖，TikTok 全线 connection reset，
  剩下的几百个账号就只是挨个撞墙。原来代码里 `settings.proxy` 是个字符串常量，
  连「换个出口重试」都做不到。

这里的做法：
  - `PROXY_POOL` 支持多条（逗号 / 换行 / 分号分隔），单条 `PROXY` 也兼容；
  - 出口按线程绑定（`threading.local`），一个采集线程从头到尾只走一个出口，
    不会出现「同一个账号一半请求走 A、一半走 B」这种最容易触发风控的情况；
  - 失败上报后该出口进入冷却（默认 180s），冷却期内不再被选中；
  - 采集侧网络类失败会自动 `rotate()` 到下一个出口，不用等熔断的 5 分钟；
  - 全部出口都冷却时，选冷却最早结束的那个顶上去，而不是干等。

`settings.proxy` 已经改成动态属性，读到的是「当前线程绑定的出口」，
所以 collect / media / instagram / tiktok 里原来那些 `settings.proxy` 一行都不用改。
"""
from __future__ import annotations

import os
import re
import threading
import time
from dataclasses import dataclass, field
from urllib.parse import urlsplit

_SPLIT = re.compile(r"[,;\n\r]+")


def normalize(url: str) -> str:
    """补协议头：`127.0.0.1:7897` → `http://127.0.0.1:7897`。"""
    u = (url or "").strip()
    if not u:
        return ""
    if "://" not in u:
        u = "http://" + u
    return u


def mask(url: str) -> str:
    """快照会进 /api/health 和设置页，账号密码必须打码。"""
    if not url:
        return "直连"
    try:
        p = urlsplit(url)
    except ValueError:
        return "***"
    host = p.hostname or "?"
    port = f":{p.port}" if p.port else ""
    auth = "***@" if p.username else ""
    return f"{p.scheme or 'http'}://{auth}{host}{port}"


def _ts() -> str:
    return time.strftime("%H:%M:%S")


@dataclass
class Exit:
    url: str
    ok: int = 0
    fail: int = 0
    cooldown_until: float = 0.0
    last_ok_at: str = ""
    last_error: str = ""

    @property
    def label(self) -> str:
        return mask(self.url)

    def available(self, now: float | None = None) -> bool:
        return (now or time.time()) >= self.cooldown_until

    def cooldown_left(self) -> int:
        return max(0, int(self.cooldown_until - time.time()))

    def snapshot(self) -> dict:
        return {"exit": self.label, "url": self.url, "ok": self.ok, "fail": self.fail,
                "cooldown_s": self.cooldown_left(), "last_ok_at": self.last_ok_at,
                "last_error": self.last_error[:160]}


class ProxyPool:
    """线程安全的出口池。空池 = 直连（url 为空串）。"""

    def __init__(self, cooldown: float = 180.0) -> None:
        self._lock = threading.RLock()
        self._exits: list[Exit] = [Exit(url="")]
        self._idx = 0
        self._local = threading.local()
        self.cooldown = cooldown
        self.reload()

    # ------------------------------------------------------------ 配置
    def reload(self) -> int:
        """重新从环境变量读池。已有的出口保留统计，只增删差异项。"""
        raw = []
        pool_raw = os.getenv("PROXY_POOL", "")
        if pool_raw.strip():
            raw = [normalize(u) for u in _SPLIT.split(pool_raw) if u.strip()]
        else:
            single = normalize(os.getenv("PROXY", ""))
            if single:
                raw = [single]

        seen, urls = set(), []
        for u in raw:
            if u and u not in seen:
                seen.add(u)
                urls.append(u)

        with self._lock:
            old = {e.url: e for e in self._exits}
            exits = [old.get(u) or Exit(url=u) for u in urls]
            if not exits:
                exits = [Exit(url="")]
            self._exits = exits
            self._idx = 0
            # 出口变了，之前绑定的线程要重新绑定
            self._local.__dict__.clear()
        return len([e for e in exits if e.url])

    @property
    def size(self) -> int:
        """真实出口数量（不含直连占位）。"""
        with self._lock:
            return len([e for e in self._exits if e.url])

    def _exits_copy(self) -> list[Exit]:
        with self._lock:
            return list(self._exits)

    # ------------------------------------------------------------ 线程绑定
    def _pick(self, exclude: set[str] | None = None) -> Exit:
        exits = self._exits_copy()
        now = time.time()
        cand = [e for e in exits if e.url not in (exclude or set())]
        if not cand:
            cand = exits
        fresh = [e for e in cand if e.available(now)]
        if fresh:
            with self._lock:
                self._idx = (self._idx + 1) % len(fresh)
                return fresh[self._idx % len(fresh)]
        # 全部在冷却：挑最早恢复的那个，别让队列干等
        return min(cand, key=lambda e: e.cooldown_until)

    def bind(self, url: str | None = None) -> str:
        """把当前线程绑到一个出口，返回出口 url（空串=直连）。"""
        if url is not None:
            chosen = Exit(url=normalize(url)) if url else self._first_match("")
        else:
            chosen = self._pick()
        self._local.url = chosen.url
        return chosen.url

    def _first_match(self, url: str) -> Exit:
        for e in self._exits_copy():
            if e.url == url:
                return e
        return Exit(url=url)

    def current(self) -> str:
        """当前线程的出口；没绑定过就绑一个（同一线程后续调用结果稳定）。"""
        url = getattr(self._local, "url", None)
        if url is not None:
            return url
        return self.bind()

    def current_label(self) -> str:
        return mask(self.current())

    def rotate(self, reason: str = "") -> str:
        """当前出口判失败 → 冷却 + 换下一个，返回新出口标签。"""
        cur = getattr(self._local, "url", None)
        if cur is None:
            cur = self.current()
        if reason:
            self.report(False, reason)
        nxt = self.bind()
        return mask(nxt) if nxt != cur else mask(cur)

    # ------------------------------------------------------------ 结果上报
    def report(self, ok: bool, error: str = "") -> None:
        url = getattr(self._local, "url", None)
        if url is None:
            url = self.current()
        with self._lock:
            target = None
            for e in self._exits:
                if e.url == url:
                    target = e
                    break
            if target is None:
                target = Exit(url=url)
                self._exits.append(target)
            if ok:
                target.ok += 1
                target.last_ok_at = _ts()
                target.cooldown_until = 0.0
                target.last_error = ""
            else:
                target.fail += 1
                target.last_error = error[:160]
                if target.url:              # 直连没有「换掉」的概念，不设冷却
                    target.cooldown_until = time.time() + self.cooldown

    def mark_ok(self) -> None:
        self.report(True)

    def mark_bad(self, error: str = "") -> None:
        self.report(False, error)

    # ------------------------------------------------------------ 快照
    def snapshot(self) -> dict:
        exits = self._exits_copy()
        now = time.time()
        real = [e for e in exits if e.url]
        cur = getattr(self._local, "url", None)
        return {
            "mode": "pool" if len(real) > 1 else ("single" if real else "direct"),
            "size": len(real),
            "cooldown_s": int(self.cooldown),
            "healthy": len([e for e in real if e.available(now)]),
            "current": mask(cur if cur is not None else self.current()),
            "exits": [e.snapshot() for e in exits],
        }


pool = ProxyPool(cooldown=float(os.getenv("PROXY_COOLDOWN", "180") or 180))
