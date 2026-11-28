"""注册中心自己的配置：接入地址、令牌、默认出口池。

为什么不放 .env：
  这三项是「第一次打开页面就该能改」的运行期参数。写进 .env 意味着用户
  得去翻项目目录、找文件、改一行、再重启；而且 .env 里已经有端口、
  WORKER_MODE 这类部署参数，混在一起容易改错。
  放 out/registry.json 的好处是：页面保存即生效，注册中心重启不丢，
  也不污染部署配置。

为什么不放数据库：
  令牌要在连库之前就要能读到（比如库还没建、或者库文件被换掉），
  而且它是「谁能注册」的唯一凭据，放在文件里更容易备份和手工恢复。

多进程约定：
  只有注册中心进程写这个文件；业务端（8777）一律通过 HTTP 读，
  所以不需要文件锁，用「临时文件 + 原子替换」避免读到半截 JSON。
"""
from __future__ import annotations

import ipaddress
import json
import os
import secrets
import socket
import time
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[1]
PATH = ROOT / "out" / "registry.json"
DEFAULT_PORT = int(os.getenv("REGISTRY_PORT", "8778") or 8778)
DEFAULT_APP_PORT = int(os.getenv("APP_PORT", "8777") or 8777)
# 节点接口（执行面）：/api/node/* 与节点注册心跳都搬到这里，单独对外。
# 管理页留在 8777 不再暴露节点接口，这样防火墙只需要放行这一个口给采集机。
DEFAULT_NODE_PORT = int(os.getenv("NODE_PORT", "8779") or 8779)

_DEFAULTS: dict[str, Any] = {
    "setup_done": False,      # 页面上的初始化向导是否走完
    "public_url": "",         # 节点接入地址（8779）；留空 = 自动探测局域网 IP
    "api_url": "",            # 领任务、回传结果的地址；留空 = 跟节点接口同一个
    "node_url": "",           # 节点接口的公网/域名地址，优先级高于 public_url
    "node_port": DEFAULT_NODE_PORT,
    # 注册中心实际监听在哪个地址。绑回环 = 收口模式：只暴露业务端那一个端口，
    # 客户端统一连节点接口（8779），注册请求由它转发过来。由 registry_server 启动时写入。
    "bind_host": "",
    "token": "",              # 节点令牌；首次启动自动生成
    "default_proxy_pool": "",  # 共享出口池；新节点默认继承这一份
    "proxy_mode": "all",       # all = 每台机器都用整池；split = 按节点均分，互不重叠
    "default_polite_delay": None,
    "default_headless": None,
    "created_at": "",
    "updated_at": "",
}


# 本机上「看着像内网、其实别的机器连不上」的地址段。
# 198.18.0.0/15 尤其要排掉：机器装了 Clash/Surge 这类 TUN 代理后，默认路由的
# 源地址会落到这一段（fake-ip），复制出去的命令别的机器必然连不上。
_UNREACHABLE = (
    ipaddress.ip_network("198.18.0.0/15"),
    ipaddress.ip_network("169.254.0.0/16"),
    ipaddress.ip_network("127.0.0.0/8"),
    ipaddress.ip_network("0.0.0.0/8"),
)


def _reachable(ip: str) -> bool:
    try:
        a = ipaddress.ip_address(ip)
    except ValueError:
        return False
    return a.version == 4 and not any(a in n for n in _UNREACHABLE)


def _rank(ip: str) -> int:
    """越小越优先。办公/家用局域网基本是 192.168，虚拟网卡多在 172.16/12。"""
    if ip.startswith("192.168."):
        return 0
    if ip.startswith("10."):
        return 1
    if ip.startswith("172."):
        return 2
    return 3


def lan_ip() -> str:
    """默认路由的源地址，也就是别的机器能连过来的那个 IP。

    直接解析主机名不可靠：本机上 Hyper-V / WSL / Docker 的虚拟网卡常常排在
    前面（如 172.20.112.1），复制出去的命令在别的机器上连不通。

    也不能全信「默认路由的源地址」：TUN 类代理会把源地址变成 fake-ip 段里的
    198.18.x.x，长得像内网地址，实际只有本机自己认得。所以把两个来源的候选
    合起来过滤，再按「哪个最像真实局域网」排序取第一个。
    """
    cands: list[str] = []
    try:
        s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        try:
            s.connect(("223.5.5.5", 80))          # 不真发包，只为拿路由源地址
            cands.append(s.getsockname()[0])
        finally:
            s.close()
    except Exception:  # noqa: BLE001
        pass
    try:
        cands += socket.gethostbyname_ex(socket.gethostname())[2]
    except Exception:  # noqa: BLE001
        pass
    usable = [c for c in cands if _reachable(c)]
    if usable:
        return sorted(set(usable), key=_rank)[0]
    return "127.0.0.1"


def suggest_url(port: int | None = None) -> str:
    """给页面用的「建议接入地址」，用户可以改成域名 / 公网地址。"""
    return f"http://{lan_ip()}:{port or DEFAULT_PORT}"


def suggest_api_url(port: int | None = None) -> str:
    """节点领任务、回传结果的地址。现在与节点接口同口（8779）。"""
    return suggest_node_url(port)


def suggest_node_url(port: int | None = None) -> str:
    """节点接口的建议地址（客户端要填的那一个）。"""
    return f"http://{lan_ip()}:{port or node_port()}"


def _read() -> dict[str, Any]:
    if not PATH.exists():
        return {}
    try:
        data = json.loads(PATH.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else {}
    except Exception:  # noqa: BLE001
        return {}


def load() -> dict[str, Any]:
    """读配置。文件不存在时返回一份「未初始化」的默认值，但不落盘。"""
    data = _read()
    out = dict(_DEFAULTS)
    out.update({k: v for k, v in data.items() if k in _DEFAULTS})
    if not out["token"]:
        out["token"] = secrets.token_urlsafe(12)
    return out


def ensure() -> dict[str, Any]:
    """第一次启动时把文件建出来（含自动生成的令牌），之后只读。

    注意：这里生成令牌不等于「初始化完成」。setup_done 仍然为 False，
    页面打开时会让用户确认接入地址和令牌，避免拿默认值直接上线。
    """
    if not PATH.exists():
        cfg = dict(_DEFAULTS)
        cfg["token"] = secrets.token_urlsafe(12)
        cfg["created_at"] = cfg["updated_at"] = time.strftime("%Y-%m-%d %H:%M:%S")
        _write(cfg)
        return cfg
    return load()


def _write(cfg: dict[str, Any]) -> None:
    PATH.parent.mkdir(parents=True, exist_ok=True)
    tmp = PATH.with_suffix(".json.tmp")
    tmp.write_text(json.dumps(cfg, ensure_ascii=False, indent=2), encoding="utf-8")
    os.replace(tmp, PATH)                     # 原子替换：读的一方永远看到完整 JSON


def save(**kw: Any) -> dict[str, Any]:
    """保存用户改的项。只认白名单字段，其它忽略。"""
    cfg = load()
    for k, v in kw.items():
        if k not in _DEFAULTS or k in ("created_at", "updated_at"):
            continue
        if k == "token":
            v = (v or "").strip()
            if not v:                          # 传空 = 保留原令牌
                continue
        if k in ("public_url", "api_url", "node_url"):
            v = (v or "").strip().rstrip("/")
        if k == "node_port":
            try:
                n = int(v)
            except (TypeError, ValueError):
                continue
            v = n if 0 < n < 65536 else DEFAULT_NODE_PORT
        if k in ("default_polite_delay",):
            v = None if v in (None, "") else float(v)
        if k in ("default_headless",):
            v = None if v in (None, "") else bool(v)
        if k == "proxy_mode":
            v = "split" if str(v) == "split" else "all"
        cfg[k] = v
    cfg["updated_at"] = time.strftime("%Y-%m-%d %H:%M:%S")
    if not cfg.get("created_at"):
        cfg["created_at"] = cfg["updated_at"]
    _write(cfg)
    return cfg


def public_base(port: int | None = None) -> str:
    """注册中心自己的地址（控制面）。只在注册中心单独部署时对外。"""
    cfg = load()
    url = (cfg.get("public_url") or "").strip().rstrip("/")
    return url or suggest_url(port)


def node_port() -> int:
    """节点接口实际监听端口。配置里改了就以配置为准，非法值回落默认。"""
    try:
        p = int(load().get("node_port") or DEFAULT_NODE_PORT)
    except (TypeError, ValueError):
        return DEFAULT_NODE_PORT
    return p if 0 < p < 65536 else DEFAULT_NODE_PORT


def node_base(port: int | None = None) -> str:
    """节点接口地址：客户端注册、心跳、领任务、回传全走这一个。

    优先级：node_url（专门为公网/域名留的）> public_url（页面里改的接入地址）
    > 自动探测局域网 IP + 节点端口。
    """
    cfg = load()
    for key in ("node_url", "public_url"):
        url = (cfg.get(key) or "").strip().rstrip("/")
        if url:
            return url
    return suggest_node_url(port)


def api_base(port: int | None = None) -> str:
    """领任务、回传结果的地址。默认与节点接口同一个，不再单独配置。"""
    cfg = load()
    url = (cfg.get("api_url") or "").strip().rstrip("/")
    return url or node_base(port)


def set_bind_host(host: str) -> None:
    """注册中心进程启动时记下自己绑在哪，业务端据此决定客户端该填哪个地址。

    这是「收口模式」的唯一判据：绑回环说明注册中心不对外，客户端必须走
    业务端那个口。写文件而不是放环境变量，是因为业务端要跨进程读它。
    """
    host = (host or "").strip()
    cfg = load()
    if (cfg.get("bind_host") or "") == host:
        return
    cfg["bind_host"] = host
    cfg["updated_at"] = time.strftime("%Y-%m-%d %H:%M:%S")
    if not cfg.get("created_at"):
        cfg["created_at"] = cfg["updated_at"]
    _write(cfg)


def collapsed() -> bool:
    """注册中心只绑回环 = 注册中心不外露，节点一律走节点接口。

    留空也算：配置文件还没写过 bind_host 时，serve.py 拉起的注册中心
    默认就是回环。
    """
    host = (load().get("bind_host") or "").strip().lower()
    return host in ("", "127.0.0.1", "localhost", "::1")


def client_base(port: int | None = None) -> str:
    """客户端真正要填的那一个地址 —— 节点接口（默认 8779）。

    管理页在 8777，注册中心在 8778（只回环），客户端都不该连。这里刻意
    忽略传进来的 port：调用方手里往往只有注册中心端口（8778），透下去会
    拼出 http://ip:8778，那是客户端连不上也不该连的地方。
    """
    return node_base()


def token() -> str:
    return (load().get("token") or "").strip()


def mask(t: str | None) -> str:
    t = t or ""
    if not t:
        return ""
    if len(t) <= 8:
        return "*" * len(t)
    return t[:4] + "*" * (len(t) - 8) + t[-4:]
