"""节点侧：把注册中心下发的配置应用到本地进程。

注册中心本体已经是独立服务（app/registry_app.py + registry_server.py）。
这个文件只剩「拿到配置之后怎么用」：出口池热替换、主页间隔、无头开关。

为什么单独一个模块：
  agent.py 要用这几个函数，但不该为了一个函数把整个注册中心服务加载进来
  （那会连带 import fastapi 路由、令牌校验、管理端逻辑）。边界清晰一点，
  以后把注册中心换成别的实现，这个文件一行都不用改。
"""
from __future__ import annotations

import os
from typing import Any

from socialscrape.config import settings

# 上次真正应用过的值。用它判断「配置是否变了」，避免每轮都重载出口池。
_APPLIED: dict[str, Any] = {}


def apply_local(cfg: dict[str, Any]) -> list[str]:
    """把下发的配置应用到当前进程，返回变化项（用于日志）。

    只改运行期变量，不写 .env —— 节点本地文件应保持干净，
    下次启动仍然从注册中心拉，避免「本地旧值把服务端新值盖回去」。
    """
    from socialscrape.proxypool import pool

    changed: list[str] = []

    pool_str = (cfg.get("proxy_pool") or "").strip()
    if _APPLIED.get("proxy_pool") != pool_str:
        os.environ["PROXY_POOL"] = pool_str
        if pool_str:
            os.environ["PROXY"] = ""
        n = pool.reload()
        # 同步 settings 里的快照，否则启动横幅/状态接口还显示改之前的「直连」
        parts = [p.strip() for p in pool_str.replace("\n", ",").replace(";", ",").split(",") if p.strip()]
        settings.proxy_pool = parts
        if parts:
            settings.proxy_default = ""
        _APPLIED["proxy_pool"] = pool_str
        changed.append(f"出口池 {n} 条" if n else "直连")

    delay = float(cfg.get("polite_delay") or settings.polite_delay)
    if _APPLIED.get("polite_delay") != delay:
        settings.polite_delay = delay
        _APPLIED["polite_delay"] = delay
        changed.append(f"主页间隔 {delay:g}s")

    headless = bool(cfg.get("headless", settings.headless))
    if _APPLIED.get("headless") != headless:
        settings.headless = headless
        _APPLIED["headless"] = headless
        changed.append("无头" if headless else "显示浏览器窗口")

    return changed
