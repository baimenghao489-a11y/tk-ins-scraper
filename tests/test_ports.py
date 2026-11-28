"""端口分工自检：管理端和节点接口必须是两个口，客户端地址只能指向节点接口。

为什么值得测：这不是「代码写没写对」，而是「边界有没有被悄悄合并回去」。
只要有人图省事把 node_api 再挂回 8777，或者把 client_base 改回页面端口，
采集机就会在领任务时撞 410——而且是上线之后才发现。这里把这条线焊住。
"""
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))


def main() -> int:
    from app import registry_cfg, store

    # 别碰真实库：下面 import node_service 会 init 一次
    tmp = Path(tempfile.mkdtemp()) / "ports.db"
    store.DB_PATH = tmp
    store.OUT_DIR = tmp.parent

    fails = []

    port = registry_cfg.node_port()
    base = registry_cfg.client_base()
    api = registry_cfg.api_base()
    if port != registry_cfg.DEFAULT_NODE_PORT:
        fails.append(f"node_port 与默认不一致：{port} vs {registry_cfg.DEFAULT_NODE_PORT}")
    if not base.endswith(f":{port}"):
        fails.append(f"client_base 没指向节点接口端口 {port}：{base}")
    if api != base:
        fails.append(f"api_base 应等于 client_base：{api} vs {base}")
    if base.endswith((":8777", ":8778")):
        fails.append(f"client_base 指到了管理端/注册中心：{base}")

    from app import node_service

    # 用 OpenAPI 而不是遍历 app.routes：新版 FastAPI 把 include_router 收成了
    # 一个惰性节点，routes 里看不到子路由，直接读会误判成「一条都没挂上」。
    paths = set(node_service.app.openapi().get("paths", {}))
    need = {"/health", "/api/nodes/register", "/api/nodes/{node_id}/config",
            "/api/nodes/{node_id}/heartbeat", "/api/node/claim",
            "/api/node/jobs/{jid}/targets", "/api/node/release"}
    missing = need - paths
    if missing:
        fails.append(f"节点接口缺少路由：{sorted(missing)}")

    # 节点接口上不该出现任何管理/数据接口
    leaks = [p for p in paths
             if p.startswith(("/api/jobs", "/api/videos", "/api/registry",
                              "/api/export", "/api/settings", "/api/oss"))]
    if leaks:
        fails.append(f"节点接口暴露了管理接口：{leaks}")

    print(f"node_port={port} client_base={base}")
    print(f"节点接口路由 {len(paths)} 条，无管理模式泄漏")
    if fails:
        for f in fails:
            print("FAIL", f)
        return 1
    print("OK 端口分工自检通过")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
