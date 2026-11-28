"""执行面服务：只给采集节点用的那个端口（默认 8779）。

为什么要单独一个端口，而不是跟管理页共用 8777：
  管理页必须在内网、以后还要加登录；采集机可能在别的网段、甚至公网。
  两者绑在一个端口上，防火墙只能整开整关——为了放采集机进来，等于把
  建任务、删节点这些写接口一起开了。拆开之后：8777 只对内，8779 只对外，
  而且 8779 上没有一个管理接口，全是节点该干的事。

这个服务提供的全部接口：
    GET  /health                        我是谁（客户端向导第一步）
    POST /api/nodes/register            注册并领配置      ┐
    GET  /api/nodes/{id}/config         拉最新配置        ├ 转发给注册中心
    POST /api/nodes/{id}/heartbeat      心跳              ┘
    POST /api/node/claim                领一单还有活的
    POST /api/node/jobs/{id}/targets    领一批链接
    POST /api/node/release              退出时归还租约
    ...                                进度、作品、评论、媒体上传（见 node_api）

注意：它跟管理端读写同一个 SQLite（业务端那台机器上的 out/system.db），
所以必须跑在同一台机器上。不要单独把它放到另一台机器上跑——那边没有库。
"""
from __future__ import annotations

import time
from typing import Any

from fastapi import FastAPI, Request

from . import node_api, reg_forward, registry_cfg, store

STARTED_AT = time.time()

app = FastAPI(title="Scope 节点接口", version="2.8")
app.include_router(node_api.router)

# 和管理端同一份库。管理端先启动时会建好表；这里再 init 一次是幂等的，
# 单独起 8779 调接口时也不至于第一次写就 file-not-found。
store.init()


@app.get("/health")
def health() -> dict[str, Any]:
    """客户端向导的探针：能连通、是节点接口、队列里还压着多少活。

    不带令牌也允许访问：这一步还没到鉴权，只是确认地址填对了。
    """
    try:
        q = store.queue_depth()
    except Exception:  # noqa: BLE001
        q = {}
    return {"ok": True, "service": "scope-node", "role": "exec",
            "port": registry_cfg.node_port(), "accepts_nodes": True,
            "queue": q, "registry": reg_forward.REGISTRY_URL,
            "uptime_s": int(time.time() - STARTED_AT)}


@app.post("/api/nodes/register")
def node_register(body: dict[str, Any], request: Request) -> dict[str, Any]:
    """注册 + 领配置。节点令牌由注册中心校验，这里只转发。"""
    return reg_forward.reg_call("POST", "/api/nodes/register", request=request, body=body)


@app.get("/api/nodes/{node_id}/config")
def node_config(node_id: str, request: Request, version: int = 0) -> dict[str, Any]:
    return reg_forward.reg_call("GET", f"/api/nodes/{node_id}/config", request=request,
                                params={"version": version})


@app.post("/api/nodes/{node_id}/heartbeat")
def node_heartbeat(node_id: str, body: dict[str, Any], request: Request) -> dict[str, Any]:
    return reg_forward.reg_call("POST", f"/api/nodes/{node_id}/heartbeat",
                                request=request, body=body)
