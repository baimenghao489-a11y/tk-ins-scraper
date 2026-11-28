"""通用工具：数值解析、限速、重试、日志。"""
from __future__ import annotations

import logging
import random
import re
import sys
import time
from typing import Any, Callable, TypeVar

T = TypeVar("T")

_LOG_FORMAT = "%(asctime)s  %(levelname)-7s %(message)s"


def setup_logging(verbose: bool = False) -> None:
    logging.basicConfig(
        level=logging.DEBUG if verbose else logging.INFO,
        format=_LOG_FORMAT,
        datefmt="%H:%M:%S",
        stream=sys.stdout,
    )


log = logging.getLogger("socialscrape")

_SUFFIX = {"k": 1_000, "m": 1_000_000, "b": 1_000_000_000, "w": 10_000}


def parse_count(value: Any) -> int | None:
    """把 1234 / '1,234' / '1.2M' / '1.2万' / '3.4w' 统一成 int。"""
    if value is None or value == "":
        return None
    if isinstance(value, (int, float)):
        return int(value)
    s = str(value).strip().replace(",", "").replace("+", "")
    m = re.match(r"^([\d.]+)\s*([kKmMbBwW万]?)$", s)
    if not m:
        digits = re.sub(r"[^\d]", "", s)
        return int(digits) if digits else None
    num = float(m.group(1))
    unit = m.group(2).lower()
    if unit == "万":
        unit = "w"
    return int(num * _SUFFIX.get(unit, 1))


def sleep_jitter(base: float, spread: float = 0.6) -> None:
    """base 秒上下浮动，避免固定节奏被风控识别。"""
    time.sleep(max(0.2, base + random.uniform(-spread, spread)))


def retry(fn: Callable[..., T], attempts: int = 3, backoff: float = 4.0,
          what: str = "") -> T:
    """指数退避重试，最后一次失败直接抛。"""
    last: Exception | None = None
    for i in range(1, attempts + 1):
        try:
            return fn()
        except Exception as exc:  # noqa: BLE001 - 需要兜住第三方库各种异常
            last = exc
            if i == attempts:
                break
            wait = backoff * (2 ** (i - 1)) + random.uniform(0, 2)
            log.warning("%s 第 %d/%d 次失败：%s，%.1fs 后重试", what or "任务", i, attempts, exc, wait)
            time.sleep(wait)
    assert last is not None
    raise last


def human_time_ago(ts: int | None) -> str:
    if not ts:
        return ""
    delta = int(time.time()) - int(ts)
    for unit, sec in (("天", 86400), ("小时", 3600), ("分钟", 60)):
        if delta >= sec:
            return f"{delta // sec}{unit}前"
    return "刚刚"
