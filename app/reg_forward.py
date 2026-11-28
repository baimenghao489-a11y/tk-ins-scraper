"""把请求转发给注册中心（8778）。

为什么单独抽一个模块：
  管理端（8777）和节点接口（8779）都要转发「注册 / 拉配置 / 心跳」，而这段
  逻辑里有一处安全细节——X-Client-Local 必须由服务端按 TCP 对端签发。
  两处各写一份，早晚会有一处忘记更新，变成「远程能拿到明文令牌」。所以
  只留这一份实现，两边都从这里导。

为什么鉴权不在这里做：
  令牌只在注册中心校验。这里只负责把节点带来的 X-Node-Token 原样传下去，
  外加真实的来源 IP，页面上的「来源 IP」才不会退化成 127.0.0.1。
"""
from __future__ import annotations

import logging
import os
from typing import Any

from fastapi import HTTPException, Request

log = logging.getLogger("app.reg")

REGISTRY_URL = (os.getenv("REGISTRY_URL", "")
                or f"http://127.0.0.1:{os.getenv('REGISTRY_PORT', '8778')}").rstrip("/")


def reg_down() -> HTTPException:
    """只给一句人话。原始异常写日志，别把 ConnectionPool 堆栈甩到页面上。"""
    return HTTPException(503, f"注册中心未连接（{REGISTRY_URL}）：请先运行 python registry_server.py")


def reg_call(method: str, path: str, *, request: Request | None = None,
             body: dict | None = None, params: dict | None = None,
             timeout: float = 6.0) -> dict[str, Any]:
    """转发到注册中心。节点侧的 X-Node-Token 原样带过去，鉴权只在注册中心做。"""
    import requests

    headers: dict[str, str] = {}
    if request is not None:
        tok = request.headers.get("x-node-token")
        if tok:
            headers["X-Node-Token"] = tok
        # 节点连的是本服务（8777 / 8779），注册中心看到的是本机 IP。
        # 带上原始来源，页面上的「来源 IP」才是那台机器真正的地址。
        peer = request.client.host if request.client else ""
        if peer:
            headers["X-Forwarded-For"] = peer
        # 注册中心据此决定「能不能给明文令牌」。不能只看 XFF——那个头客户端
        # 可以随便伪造，填个 127.0.0.1 就能把令牌骗到手。这里用 TCP 对端判断，
        # 由本服务自己签发，客户端改不了。
        headers["X-Client-Local"] = "1" if peer in ("127.0.0.1", "::1", "") else "0"
    try:
        r = requests.request(method, REGISTRY_URL + path, json=body, params=params,
                             headers=headers, timeout=timeout)
    except Exception as exc:  # noqa: BLE001
        log.warning("注册中心请求失败 %s %s：%s", method, path, exc)
        raise reg_down() from exc
    if r.status_code >= 400:
        try:
            detail = r.json().get("detail") or r.text
        except Exception:  # noqa: BLE001
            detail = r.text
        raise HTTPException(r.status_code, detail)
    return r.json()
