#!/usr/bin/env python
"""独立采集节点进程（执行面）。

    python agent.py                              # 用 .env 里的出口，节点名取主机名
    python agent.py --node-id win-01
    python agent.py --node-id win-01 --proxy http://127.0.0.1:7897
    python agent.py --node-id win-02 --proxy-pool "http://ip1:8000,http://ip2:8000"
    python agent.py --once                       # 只跑一个任务就退出（测试/定时用）

接入服务端（推荐，新机器只抄一条命令）：
    python agent.py --server http://192.168.1.10:8779 --token <令牌> --node-id win-02
  启动后会注册并领到「这台机器该用哪几个出口、主页间隔多少」。
  管理端改完配置，节点在 15 秒内自动生效，不用重启、不用登录每台机器改文件。

  端口分工（别填错）：
    8777  管理页，只对内，客户端不该连
    8778  注册中心，只绑回环，客户端不知道它存在
    8779  节点接口 —— --server 填这个：注册、心跳、领任务、回传全走它
    8791  本机状态页（--ui-port），只绑回环，浏览器打开看这台机器在跑什么

和 serve.py 的分工：
  serve.py 是控制面（页面 + 节点接口 + 数据库），agent.py 是执行面（真正开浏览器抓）。
  同一台机器上，agent 直接读本地 SQLite（快，也不用多一次 HTTP）；
  别的机器上没有这个库，于是走 /api/node/* 这套 HTTP 队列：
    领任务 → 跑 → 作品与媒体推回服务端 → 更新进度。
  数据库始终只有一份（业务端那台机器），所以不需要 Postgres。

单机用法：
    python serve.py --no-worker      # 控制面
    python agent.py --node-id win-01 # 执行面
  不传 --no-worker 时 serve.py 仍是老行为（API 进程内跑采集），双击 bat 即可。
"""
from __future__ import annotations

import argparse
import atexit
import os
import platform
import signal
import socket
import sys
import threading
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent
for p in (ROOT, ROOT / "src"):
    if str(p) not in sys.path:
        sys.path.insert(0, str(p))

try:                                  # 本机状态页是可选的，导入失败不能拖垮采集
    from app import agent_ui as _ui
except Exception:  # noqa: BLE001
    _ui = None

OUT = ROOT / "out"
AGENT_VERSION = "2.8"        # 注册中心页面上显示的客户端版本
UI_PORT = 8791               # 本机状态页：只绑回环，给守着这台机器的人看
_lock_fh = None


def _os_name() -> str:
    """"Windows 11" 这种短描述，页面上能一眼看出是哪类机器。"""
    try:
        return f"{platform.system()} {platform.release()}".strip()
    except Exception:  # noqa: BLE001
        return ""


# ---------------------------------------------------------------- 单实例锁
def _lock_path(node_id: str) -> Path:
    safe = "".join(c if c.isalnum() or c in "-_." else "_" for c in node_id)
    return OUT / f".agent-{safe}.lock"


def _acquire(node_id: str) -> bool:
    global _lock_fh
    OUT.mkdir(parents=True, exist_ok=True)
    p = _lock_path(node_id)
    _lock_fh = open(p, "a+", encoding="utf-8")
    try:
        if os.name == "nt":
            import msvcrt

            _lock_fh.seek(0)
            msvcrt.locking(_lock_fh.fileno(), msvcrt.LK_NBLCK, 1)
        else:
            import fcntl

            fcntl.flock(_lock_fh.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        return False
    _lock_fh.seek(0)
    _lock_fh.truncate()
    _lock_fh.write(f"pid={os.getpid()} node={node_id} started={time.strftime('%Y-%m-%d %H:%M:%S')}\n")
    _lock_fh.flush()
    return True


def _release() -> None:
    global _lock_fh
    if not _lock_fh:
        return
    try:
        if os.name == "nt":
            import msvcrt

            _lock_fh.seek(0)
            msvcrt.locking(_lock_fh.fileno(), msvcrt.LK_UNLCK, 1)
        else:
            import fcntl

            fcntl.flock(_lock_fh.fileno(), fcntl.LOCK_UN)
    except OSError:
        pass
    finally:
        try:
            _lock_fh.close()
        except OSError:
            pass
        _lock_fh = None


def _p(msg: str, level: str = "info") -> None:
    print(f"{time.strftime('%H:%M:%S')} {msg}", flush=True)
    # 顺手留一份给本机状态页：黑窗口滚过去的报错，回头还能在页面上看到
    if _ui:
        try:
            _ui.log(msg, level)
        except Exception:  # noqa: BLE001
            pass


# ---------------------------------------------------------------- 注册中心客户端
class RegistryError(RuntimeError):
    """控制面明确拒绝（令牌不对等）：带着错配置跑没意义，直接退出。"""


class RegistryOffline(RuntimeError):
    """连不上控制面：先用本地配置继续，恢复后自动接上。"""


def _http(method: str, server: str, path: str, token: str, *,
          payload: dict | None = None, params: dict | None = None,
          timeout: float = 8.0) -> dict:
    import requests

    url = server.rstrip("/") + path
    try:
        r = requests.request(method, url, json=payload, params=params,
                             headers={"X-Node-Token": token or ""}, timeout=timeout)
    except Exception as exc:  # noqa: BLE001
        raise RegistryOffline(f"{type(exc).__name__}: {str(exc)[:80]}") from exc
    if r.status_code == 401:
        detail = ""
        try:
            detail = r.json().get("detail") or ""
        except Exception:  # noqa: BLE001
            detail = r.text[:100]
        raise RegistryError("控制面拒绝了令牌：" + detail)
    if r.status_code >= 400:
        raise RegistryOffline(f"HTTP {r.status_code}: {r.text[:100]}")
    try:
        return r.json()
    except Exception as exc:  # noqa: BLE001
        raise RegistryOffline("返回不是 JSON：" + r.text[:100]) from exc


def _apply_env(args: argparse.Namespace) -> None:
    """参数转环境变量。

    必须在 import app.* 之前设置（config 是 import 时读环境的），
    而 .env 的加载也发生在 import config 时，且用的是 setdefault，
    所以这里会被调用两次：import 之前一次，import 之后再压一次，防止被 .env 覆盖。
    """
    os.environ["WORKER_MODE"] = "external"
    os.environ["NODE_ID"] = args.node_id
    if getattr(args, "server", ""):
        os.environ["NODE_SERVER"] = args.server
    if getattr(args, "token", ""):
        os.environ["NODE_TOKEN"] = args.token
    if args.proxy:
        os.environ["PROXY"] = args.proxy
        os.environ["PROXY_POOL"] = ""
    if args.proxy_pool:
        os.environ["PROXY_POOL"] = args.proxy_pool
        os.environ["PROXY"] = ""
    if args.cooldown is not None:
        os.environ["PROXY_COOLDOWN"] = str(args.cooldown)


def _local_token() -> str:
    """本机跑着注册中心时，直接从 out/registry.json 读令牌。

    这样单机调试 `python agent.py --node-id xxx` 不用手抄令牌。
    跨机部署时那个文件不存在（或者不是这台机器的注册中心），返回空，
    仍然必须显式传 --token，鉴权不会因为方便而放松。
    """
    try:
        from app import registry_cfg

        return registry_cfg.token()
    except Exception:  # noqa: BLE001
        return ""


def _is_self(url: str) -> bool:
    """这个地址是不是本机？是的话没必要绕 HTTP，直接用本地库更快。"""
    from urllib.parse import urlparse

    try:
        host = (urlparse(url).hostname or "").lower()
    except Exception:  # noqa: BLE001
        return False
    if not host:
        return False
    if host in ("127.0.0.1", "localhost", "::1"):
        return True
    if host == socket.gethostname().lower():
        return True
    try:
        from app import registry_cfg

        if host == registry_cfg.lan_ip():
            return True
    except Exception:  # noqa: BLE001
        pass
    return False


def _interactive() -> bool:
    """有人在终端前吗？后台/服务方式启动时不要卡在 input() 上。"""
    try:
        return bool(sys.stdin and sys.stdin.isatty())
    except Exception:  # noqa: BLE001
        return False


def _local_server() -> str:
    """本机就跑着这套服务时，直接给一个能连的地址，不必问。

    取 client_base() 的端口（节点接口 8779），主机固定回环，避免拿到
    192.168.x.x 之后本机反而连不上（防火墙/多网卡）。
    """
    from urllib.parse import urlparse

    try:
        from app import registry_cfg

        if not registry_cfg.PATH.exists():
            return ""
        parsed = urlparse(registry_cfg.client_base())
        port = parsed.port or registry_cfg.DEFAULT_NODE_PORT
        return f"http://127.0.0.1:{port}"
    except Exception:  # noqa: BLE001
        return ""


def _default_api(server: str) -> str:
    """领任务的地址：现在就是节点接口本身，跟注册地址同一个。"""
    return server.rstrip("/") if server else ""


def _node_url_of(health: dict, fallback: str) -> str:
    """从管理页的 /health 里推出节点接口地址。

    用户最容易犯的错就是填 8777（那是他在浏览器里打开的那个页面）。
    这里不让他重填：管理页会告诉我们节点接口在哪个端口，直接换过去再探一次。
    """
    from urllib.parse import urlparse, urlunparse

    guess = (health.get("node_url") or "").strip().rstrip("/")
    if guess:
        return guess
    port = health.get("node_port") or os.getenv("NODE_PORT", "8779")
    try:
        p = urlparse(fallback)
        host = p.hostname or "127.0.0.1"
        return urlunparse(p._replace(netloc=f"{host}:{port}"))
    except Exception:  # noqa: BLE001
        return fallback


def main() -> int:
    ap = argparse.ArgumentParser(description="独立采集节点")
    ap.add_argument("--node-id", default=os.getenv("NODE_ID", ""),
                    help="节点名，多机时用来区分谁在跑；不填取 out/node.json 或主机名")
    ap.add_argument("--proxy", default="", help="本节点的出口（单条，覆盖 .env）")
    ap.add_argument("--proxy-pool", default="", help="本节点的出口池，逗号分隔（覆盖 .env）")
    ap.add_argument("--cooldown", type=float, default=None, help="出口失败后的冷却秒数，默认 180")
    ap.add_argument("--poll", type=float, default=0.0, help="空闲时轮询队列的间隔秒数，默认 3")
    ap.add_argument("--once", action="store_true", help="只跑一个任务就退出")
    ap.add_argument("--server", default=os.getenv("NODE_SERVER", ""),
                    help="节点接口地址，如 http://192.168.1.10:8779（不是管理页 8777）")
    ap.add_argument("--api", default=os.getenv("NODE_API", ""),
                    help="领任务的地址；现在已经和 --server 同一个，保留只为兼容旧脚本")
    ap.add_argument("--token", default=os.getenv("NODE_TOKEN", ""),
                    help="节点令牌，在页面「节点管理」页复制")
    ap.add_argument("--setup", action="store_true",
                    help="重新填接入地址与令牌（首次启动且没有本地配置时会自动进入）")
    ap.add_argument("--no-config", action="store_true",
                    help="不向服务端领配置，只用本地 .env（调试用）")
    ap.add_argument("--ui-port", type=int, default=UI_PORT,
                    help=f"本机状态页端口（只绑 127.0.0.1，默认 {UI_PORT}）")
    ap.add_argument("--no-ui", action="store_true", help="不起本机状态页")
    args = ap.parse_args()

    from app import node_cfg                            # noqa: E402
    loc = node_cfg.load()                               # 这台机器上次填的
    args.node_id = args.node_id or loc.get("node_id", "") or socket.gethostname()
    args.server = (args.server or loc.get("server", "")).rstrip("/")
    args.api = (args.api or loc.get("api", "")).rstrip("/")
    args.token = args.token or loc.get("token", "")

    _apply_env(args)
    from socialscrape import config                  # noqa: E402  触发 .env 加载

    _apply_env(args)                                  # 再压一次，防止 .env 里的值覆盖命令行

    from app import registry, remote_store, store, worker   # noqa: E402
    from socialscrape.proxypool import pool           # noqa: E402

    node = config.settings.node_id
    poll = args.poll or config.settings.job_poll
    server = ("" if args.no_config
              else (args.server or config.settings.node_server or _local_server())).rstrip("/")
    token = args.token or config.settings.node_token or _local_token()

    def wizard(srv: str, tok: str, nid: str, api: str) -> dict[str, str]:
        """首次运行时的最小向导：一个地址 + 令牌 + 节点名，并当场验证。

        注册、心跳、领任务现在都走节点接口（8779）这一个地址，所以只问一个。
        「连不上」「令牌不对」「填成管理页」给的提示不同，因为修法不同；
        填成 8777 时不用重填——管理页的 /health 会告诉我们节点接口在哪。
        """
        print("\n  第一次在这台机器上运行，先填接入信息（只问这一次）。")
        print("  填节点接口地址，端口 8779；填成管理页 8777 会自动纠正。\n", flush=True)
        default_srv = srv or _local_server() or f"http://127.0.0.1:{os.getenv('NODE_PORT', '8779')}"
        for attempt in range(1, 4):
            s = (input(f"  接入地址 [{default_srv}]: ").strip() or default_srv).rstrip("/")
            if not s.lower().startswith(("http://", "https://")):
                s = "http://" + s
            print(f"  → 正在连接 {s} …", flush=True)
            try:
                h = _http("GET", s, "/health", "", timeout=5)
            except RegistryOffline as exc:
                print(f"  ✗ 连不上：{exc}")
                print("    检查 IP / 端口 8779、服务是否在跑、Windows 防火墙是否放行。\n")
                continue
            if h.get("service") == "scope-app":
                # 管理页端口。节点接口是另一个口，自动切过去，别让用户重填
                alt = _node_url_of(h, s)
                print(f"  → {s} 是管理页面（8777），节点接口在 {alt}，自动改用后者")
                s = alt
                try:
                    h = _http("GET", s, "/health", "", timeout=5)
                except RegistryOffline as exc:
                    print(f"  ✗ 节点接口连不上：{exc}")
                    print("    管理页在跑但节点接口没起来，检查 serve.py 是否报「节点接口没能就绪」。\n")
                    continue
            if h.get("service") != "scope-node":
                print(f"  ✗ {s} 有响应，但不是节点接口——确认端口是 8779。\n")
                continue
            a = s                                   # 注册与领任务同一个地址
            t = input("  接入令牌（页面「节点管理」页可复制）: ").strip() or tok
            n = input(f"  节点名 [{nid}]: ").strip() or nid
            try:
                data = _http("POST", s, "/api/nodes/register", t, timeout=8, payload={
                    "node_id": n, "host": socket.gethostname(), "pid": os.getpid(),
                    "os": _os_name(), "version": AGENT_VERSION})
            except RegistryError as exc:
                print(f"  ✗ {exc}")
                print("    令牌要和页面「接入令牌」完全一致（区分大小写），别带空格。\n")
                continue
            except RegistryOffline as exc:
                print(f"  ✗ 注册失败：{exc}\n")
                continue
            node_cfg.save(server=s, api=a, token=t, node_id=n)
            print(f"  ✓ 已接入 {s}，配置 v{data['version']}")
            print(f"  ✓ 已保存到 {node_cfg.PATH}，以后直接启动就行\n", flush=True)
            return {"server": s, "api": a, "token": t, "node_id": n}
        print("  连续 3 次没连上。修好网络后重跑，或加 --setup 重新填。\n", flush=True)
        return {"server": "", "api": "", "token": tok, "node_id": nid}

    if not args.no_config and (args.setup or (not server and _interactive())):
        got = wizard(server, token, node, args.api)
        server, token = got["server"], got["token"]
        args.api = got["api"] or args.api
        if got["node_id"] != node:
            node = got["node_id"]
            config.settings.node_id = node
            os.environ["NODE_ID"] = node
    # 本机状态页尽早起：向导、注册、领任务这些早期动作也要留痕。
    # 它只绑 127.0.0.1，和「对外只有一个节点接口」的边界不冲突。
    if _ui and not args.no_ui:
        try:
            if _ui.start(args.ui_port):
                _p(f"本机状态页：http://127.0.0.1:{args.ui_port}（只本机可访问）")
            else:
                _p(f"本机状态页端口 {args.ui_port} 被占用，跳过（不影响采集）", "warn")
        except Exception as exc:  # noqa: BLE001
            _p(f"本机状态页启动失败：{type(exc).__name__}: {exc}", "warn")
    if _ui:
        _ui.set(node=node, server=server, api=args.api, version=AGENT_VERSION,
                started_at=time.time(), status="starting", ui_port=args.ui_port)

    reg = {"version": -1, "enabled": True, "last": 0.0, "ok": False}
    # 任务来源：False = 本机 SQLite；True = 业务端的 HTTP 队列
    remote = {"on": False, "api": ""}

    def apply_api(url: str) -> None:
        """决定这个进程从哪儿领任务。

        本机地址（127.0.0.1 / 本机局域网 IP）直接用本地库：少一次 HTTP，
        而且单机场景下本来就只有一份数据。别的机器上跑，本地库是空的，
        必须走 HTTP，否则永远领不到任务。
        """
        url = (url or "").rstrip("/")
        want_remote = bool(url) and not _is_self(url)
        if url == remote["api"] and want_remote == remote["on"] \
                and (not want_remote or remote_store.BASE == url):
            return                            # 没变就别重配，免得打断进行中的任务
        remote["api"] = url
        if not want_remote:
            remote["on"] = False
            return
        remote_store.configure(url, token, node)
        worker.store = remote_store          # worker 里几十处 store.xxx 全部改走 HTTP
        remote["on"] = True

    # 最近一次「这台机器在干什么」，给独立心跳线程复用。
    # 为什么需要它：run_once 会占住主循环几十分钟，期间一条心跳都发不出去，
    # 服务端 3 分钟收不到就把节点判失联、把它正攥着的链接收回队列——两边会
    # 重复采同一批。心跳必须与「任务是否阻塞」解耦。
    _hb = {"status": "idle", "job": "", "note": ""}

    def beat(status: str = "idle", current_job: str = "", note: str = "") -> None:
        """心跳统一发给节点接口；没有服务端才写本地库。"""
        _hb.update(status=status or "idle", job=current_job or "", note=note or "")
        proxy = pool.current_label()
        if _ui:
            _ui.set(status=status, current_job=current_job, exit=proxy,
                    last_beat=time.time(), note=note)
        if server:
            try:
                _http("POST", server, f"/api/nodes/{node}/heartbeat", token, timeout=5,
                      payload={"status": status, "current_job": current_job, "proxy": proxy,
                               "host": socket.gethostname(), "pid": os.getpid(), "note": note,
                               "os": _os_name(), "version": AGENT_VERSION})
                return
            except Exception:  # noqa: BLE001
                pass
        try:
            store.node_heartbeat(node, status=status, current_job=current_job, proxy=proxy,
                                 host=socket.gethostname(), pid=os.getpid(), note=note)
        except Exception:  # noqa: BLE001
            pass

    if args.api:
        apply_api(args.api)                  # 显式给了就按它来，不等注册中心

    def register() -> None:
        """启动时自报家门，并领到这台机器该用的配置。"""
        data = _http("POST", server, "/api/nodes/register", token, payload={
            "node_id": node, "host": socket.gethostname(), "pid": os.getpid(),
            "os": _os_name(), "version": AGENT_VERSION,
        })
        reg.update(ok=True, version=data["version"],
                   enabled=bool(data["config"].get("enabled", True)))
        changed = registry.apply_local(data["config"])
        apply_api(args.api or data["config"].get("api_url", ""))
        if _ui:
            _ui.set(server=server, api=remote["api"], remote=remote["on"],
                    node=node, version=AGENT_VERSION)
        _p(f"✓ 节点接口已连接 {server} · 配置 v{data['version']}"
           + (f" · 已应用 {'，'.join(changed)}" if changed else " · 与本地一致")
           + (f" · 任务走 {remote['api']}" if remote["on"] else " · 任务读本地库"))

    def sync(force: bool = False) -> None:
        """问控制面配置变没变。15s 一次，避免把接口打爆。"""
        if not server:
            return
        now = time.time()
        if not force and now - reg["last"] < 15:
            return
        reg["last"] = now
        try:
            data = _http("GET", server, f"/api/nodes/{node}/config", token,
                         params={"version": reg["version"]})
        except RegistryOffline as exc:
            if reg["ok"]:
                reg["ok"] = False
                _p(f"✗ 注册中心连不上（{exc}）：继续用当前配置跑，恢复后自动接上")
            return
        except RegistryError as exc:
            _p("✗ " + str(exc))
            raise SystemExit(3) from exc
        if not reg["ok"]:
            _p(f"✓ 注册中心已恢复连接 {server}")
        reg["ok"] = True
        reg["enabled"] = bool(data["config"].get("enabled", True))
        if data.get("changed"):
            changed = registry.apply_local(data["config"])
            reg["version"] = data["version"]
            before = remote["api"]
            apply_api(args.api or data["config"].get("api_url", ""))
            _p(f"配置更新到 v{data['version']}：" + ("，".join(changed) or "无实际变化"))
            if remote["api"] != before:
                _p(f"业务端地址变更为 {remote['api'] or '（本机）'}，已切换任务来源")
            if not reg["enabled"]:
                _p("服务端已把本节点停用：跑完当前任务后不再领新任务")

    if not _acquire(node):
        print(f"\n  节点 {node} 已经有一个进程在跑了。\n"
              f"  锁文件：{_lock_path(node)}\n"
              "  确认没有在跑（比如上次异常退出）就删掉这个文件再启动。\n", flush=True)
        return 2

    # 注册要在 init 之前做：跨机时本地库是空的，得先知道任务该去哪儿领
    if server:
        try:
            register()
        except RegistryError as exc:
            print(f"\n  ✗ {exc}\n  → 令牌在管理页「节点管理」里看，或点节点卡片的「复制启动命令」直接拿全\n"
                  "  → 也可以重跑：python agent.py --setup\n", flush=True)
            return 3
        except RegistryOffline as exc:
            _p(f"✗ 节点接口 {server} 连不上（{exc}）", "warn")
            _p("  检查地址/端口（节点接口 8779，不是管理页 8777）、serve.py 是否在跑；"
               "先用本地配置继续，恢复后自动接上", "warn")

    if remote["on"]:
        recovered = []
        _p(f"任务来源：{remote['api']}（HTTP 队列，本机不需要数据库）")
    else:
        store.init()
        recovered = store.requeue_node_jobs(node)     # 自己上次没跑完的，捡回来
    beat("idle", note="刚启动")

    print(f"\n  采集节点 {node}\n"
          f"  出口：{config.settings.exits_summary()} · 当前 {pool.current_label()}\n"
          + (f"  节点接口：{'✓' if reg['ok'] else '✗'} {server} · 配置 v{reg['version']}"
             + ("" if reg["enabled"] else " · 已被服务端停用") + "\n" if server else "")
          + (f"  任务来源：{remote['api']}\n" if remote["on"] else f"  数据库：{store.DB_PATH}\n")
          + (f"  本机状态页：http://127.0.0.1:{args.ui_port}\n" if _ui and not args.no_ui else "")
          + f"  轮询：{poll}s · Ctrl+C 结束（当前链接跑完才退，进度不丢）\n", flush=True)
    if recovered:
        for r in recovered:
            c = r.get("counts") or {}
            _p(f"收回上次遗留的领取：任务 {r.get('job')} 退回 {r.get('released', 0)} 个链接，"
               f"整单 {c.get('done', 0)}/{c.get('total', 0)} 已完成")

    stop = threading.Event()
    runner = worker.runner

    def _on_signal(signum, frame):                   # noqa: ARG001
        _p("收到退出信号：当前链接跑完就停（未完成的链接下次启动自动续跑）")
        runner.request_stop()
        stop.set()

    for sig in (signal.SIGINT, signal.SIGTERM):
        try:
            signal.signal(sig, _on_signal)
        except (ValueError, OSError):
            pass
    atexit.register(_release)

    # worker 里每条目标都有一行日志（含品牌、出口、URL），顺手镜像到本机页。
    # 这样机器上没人盯着的时候，第二天打开 8791 还能看到它跑到哪儿、报了什么错。
    if _ui and not args.no_ui:
        _orig_log = worker._log

        def _ui_log(jid: str, msg: str, level: str = "info") -> None:
            _orig_log(jid, msg, level)
            try:
                _ui.log(msg, level)
            except Exception:  # noqa: BLE001
                pass

        worker._log = _ui_log                                    # noqa: SLF001

    # 独立心跳：主循环一旦开始跑任务就会被 run_once 占住，几十秒到几十分钟
    # 不等；没有这条线程，服务端会把这台「正在干活」的机器判成失联。
    def _heartbeat_loop() -> None:
        while not stop.is_set():
            try:
                beat(_hb["status"], current_job=_hb["job"], note=_hb["note"])
            except Exception:  # noqa: BLE001
                pass
            stop.wait(20)

    threading.Thread(target=_heartbeat_loop, name="node-heartbeat", daemon=True).start()

    claimed = 0
    _pause_told = False       # 「已被服务端暂停」只提示一次，别每 3 秒刷一行

    # 网络探针：每 PROBE_EVERY 秒自检一次，结果上报服务端。
    # 为什么单开线程：三层最坏要 20 秒（每层独立超时），塞进主循环会让「领取
    # 任务」也跟着卡住，看起来就像节点死了——而这正是探针要区分的两种状态。
    def _probe_loop() -> None:
        from app import probe as probe_mod

        every = max(float(os.getenv("PROBE_EVERY", "300") or 300), 60.0)
        stop.wait(8)          # 先让注册与配置同步完成：出口池是服务端下发的
        while not stop.is_set():
            try:
                res = probe_mod.probe(pool.current())
                if _ui:
                    _ui.set(probe=probe_mod.summary(res), probe_state=res["verdict"],
                            probe_note=res["note"], probe_age=time.time())
                if res["verdict"] != "ok":
                    _p(f"网络探针 {res['verdict']}：{res['note']}", "warn")
                drift_txt = ""
                if remote["on"]:
                    d = _http("POST", remote["api"], "/api/node/probe", token,
                              payload={"node_id": node, "result": res}, timeout=20)
                    drift_txt = d.get("drift") or ""
                else:
                    saved = store.save_probe(node, res)
                    drift_txt = probe_mod.drift(
                        saved["prev_ip"], (res.get("exit") or {}).get("ip") or "")
                if drift_txt:
                    _p(f"{drift_txt}（同一账号短时间跨地区最容易触发风控）", "warn")
            except RegistryError as exc:
                _p(f"探针上报被拒：{exc}", "warn")
            except Exception as exc:  # noqa: BLE001
                _p(f"探针异常：{type(exc).__name__}: {exc}", "warn")
            stop.wait(every)

    threading.Thread(target=_probe_loop, name="node-probe", daemon=True).start()

    while not stop.is_set():
        sync()                                        # 顺手看看配置有没有被改
        if not reg["enabled"]:
            # 服务端停用：还活着、还报心跳，但不领新任务（正在跑的会先跑完）
            beat("paused", note=f"服务端停用 · v{reg['version']}")
            if args.once:
                _p("节点已被服务端停用，--once 直接退出")
                break
            stop.wait(poll)
            continue

        try:
            job = (remote_store if remote["on"] else store).claim_next_job(node)
        except Exception as exc:  # noqa: BLE001
            _p(f"领取任务失败：{type(exc).__name__}: {exc}；5s 后重试", "warn")
            stop.wait(5)
            continue

        if _ui:
            _ui.set(queue=remote_store.LAST_QUEUE if remote["on"] else store.queue_depth(),
                    claimed=claimed)

        if not job:
            # 空闲时也要报心跳，否则 API 侧会把这个节点判成失联，把任务抢回去。
            # 被服务端主动暂停（停用 / 探针失败）时报 paused，本机页和节点列表
            # 就能区分「没活了」和「有活但不给我」——这两种情况的处理完全不同。
            pause = remote_store.LAST_PAUSE if remote["on"] else {}
            if pause:
                if _ui:
                    _ui.set(status="paused", note=pause.get("note") or "")
                beat("paused", note=pause.get("note") or "")
                if not _pause_told:
                    _p(f"服务端暂停派活：{pause.get('note') or pause.get('reason')}", "warn")
                    _pause_told = True
            else:
                if _pause_told:
                    _p("服务端恢复派活")
                    _pause_told = False
                beat("idle")
            if args.once:
                _p("队列为空，--once 直接退出")
                break
            stop.wait(poll)
            continue
        if _pause_told:
            _pause_told = False

        claimed += 1
        _p(f"领取任务 {job['id']}（{job['total']} 个链接，第 {job.get('attempts', 1)} 次领取）")
        if _ui:
            _ui.set(claimed=claimed, current_job=job["id"])
        try:
            beat("running", current_job=job["id"])
            runner.run_once(job["id"])
        finally:
            beat("idle")
        if args.once:
            break

    # 退出前把手上的租约还回去：多机并行时那些链接别的机器马上能接着跑，
    # 不用等心跳超时（3 分钟）才被看门狗捡走。
    try:
        if remote["on"]:
            remote_store.release(node)
        else:
            store.requeue_node_jobs(node)
    except Exception:  # noqa: BLE001
        pass

    beat("offline", note="已退出")
    _release()
    _p(f"节点 {node} 已退出（本次处理 {claimed} 个任务）")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
