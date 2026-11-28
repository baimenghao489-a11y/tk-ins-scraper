#!/usr/bin/env python
"""启动 Web 系统。

    python serve.py                # 默认 http://127.0.0.1:8777
    python serve.py --port 9000 --no-open

为什么要有单实例锁：
  SQLite 是单写多读的，两个进程同时跑采集会互相抢锁、重复下载同一批视频，
  还容易出现「界面在 A 进程、任务在 B 进程」的鬼现象。所以启动前先抢文件锁，
  抢不到就明确告诉用户「已经在 xxx 端口跑着」，而不是默默起第二个。
"""
from __future__ import annotations

import argparse
import atexit
import logging
import os
import socket
import subprocess
import sys
import threading
import time
import urllib.request
import webbrowser
from logging.handlers import RotatingFileHandler
from pathlib import Path

ROOT = Path(__file__).resolve().parent
for p in (ROOT, ROOT / "src"):
    if str(p) not in sys.path:
        sys.path.insert(0, str(p))

OUT = ROOT / "out"
LOCK_PATH = OUT / ".server.lock"
LOG_DIR = OUT / "logs"

_lock_fh = None
_stopped = False


def _lan_ip() -> str:
    """默认路由的源地址：别的机器能连过来的那个 IP（避开 Hyper-V/WSL 虚拟网卡）。"""
    try:
        s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        try:
            s.connect(("223.5.5.5", 80))
            ip = s.getsockname()[0]
        finally:
            s.close()
        if ip and not ip.startswith("127."):
            return ip
    except Exception:  # noqa: BLE001
        pass
    return "127.0.0.1"


def _acquire_lock() -> bool:
    """跨平台的单实例锁：Windows 用 msvcrt，POSIX 用 fcntl。"""
    global _lock_fh
    OUT.mkdir(parents=True, exist_ok=True)
    _lock_fh = open(LOCK_PATH, "a+", encoding="utf-8")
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
    _lock_fh.write(f"pid={os.getpid()} started={time.strftime('%Y-%m-%d %H:%M:%S')}\n")
    _lock_fh.flush()
    return True


def _release_lock() -> None:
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


def _setup_logging() -> None:
    """控制台 + 滚动文件。出问题时至少有 out/logs/app.log 可回溯。"""
    LOG_DIR.mkdir(parents=True, exist_ok=True)
    fmt = logging.Formatter("%(asctime)s %(levelname)-7s %(name)s: %(message)s",
                            "%Y-%m-%d %H:%M:%S")
    root = logging.getLogger()
    root.setLevel(logging.INFO)
    fh = RotatingFileHandler(LOG_DIR / "app.log", maxBytes=5 * 1024 * 1024,
                             backupCount=3, encoding="utf-8")
    fh.setFormatter(fmt)
    root.addHandler(fh)
    sh = logging.StreamHandler()
    sh.setFormatter(fmt)
    sh.setLevel(logging.WARNING)          # 控制台只要警告以上，别把终端刷满
    root.addHandler(sh)

    def _hook(exc_type, exc, tb):
        logging.getLogger("uncaught").error("未捕获异常", exc_info=(exc_type, exc, tb))

    sys.excepthook = _hook
    if hasattr(threading, "excepthook"):
        threading.excepthook = lambda a: _hook(a.exc_type, a.exc_value, a.exc_traceback)


def _graceful_stop() -> None:
    """退出前给 worker 留时间跑完当前目标，把进度写进库（否则只能重跑）。"""
    global _stopped
    if _stopped:
        return
    _stopped = True
    try:
        from app import worker

        busy = bool(worker.runner.current or worker.runner.q.qsize())
        if busy:
            print("\n  正在收尾：等当前目标跑完 …", flush=True)
        ok = worker.runner.stop(timeout=25)
        if busy:
            print(f"  {'已安全挂起' if not ok else '已停止'}"
                  "（未完成的链接下次启动自动续跑）\n", flush=True)
    except Exception:  # noqa: BLE001
        pass
    finally:
        _stop_node_api()
        _release_lock()


def _probe(url: str, timeout: float = 1.2) -> bool:
    try:
        with urllib.request.urlopen(url, timeout=timeout) as r:
            return 200 <= r.status < 500
    except Exception:  # noqa: BLE001
        return False


def _ensure_registry(port: int, host: str = "127.0.0.1") -> subprocess.Popen | None:
    """注册中心是独立进程。用户不用记两条命令：这里没探测到就顺手拉起来。

    已经是独立服务的好处不会因为「自动拉起」而打折——它仍然有自己的进程、
    自己的端口、自己的锁和日志，业务端重启时它不受影响（除非一起退出）。
    如果 REGISTRY_URL 指向别的机器（多机部署），这里不会去拉本地进程。
    """
    url = f"http://127.0.0.1:{port}"
    remote = (os.getenv("REGISTRY_URL", "") or "").strip().rstrip("/")
    if remote and "127.0.0.1" not in remote and "localhost" not in remote:
        print(f"  注册中心使用远端：{remote}", flush=True)
        return None
    if _probe(url + "/health"):
        print(f"  注册中心已在运行：{url}", flush=True)
        return None

    print(f"  启动注册中心：{url}", flush=True)
    try:
        proc = subprocess.Popen(
            [sys.executable, str(ROOT / "registry_server.py"),
             "--host", host, "--port", str(port)],
            cwd=str(ROOT),
            stdin=subprocess.DEVNULL,
        )
    except Exception as exc:  # noqa: BLE001
        print(f"  注册中心启动失败：{exc}\n  页面会显示离线，可单独运行 python registry_server.py",
              flush=True)
        return None

    for _ in range(48):                     # 最多等 12 秒
        if _probe(url + "/health", timeout=0.8):
            return proc
        if proc.poll() is not None:         # 子进程已经退了，别死等
            break
        time.sleep(0.25)
    print("  注册中心没有按时就绪，页面会显示离线；"
          "单独运行 python registry_server.py 可以看到报错", flush=True)
    return proc


def _stop_registry(proc: subprocess.Popen | None) -> None:
    if not proc or proc.poll() is not None:
        return
    try:
        proc.terminate()
        propc = getattr(proc, "wait", None)
        if propc:
            propc(timeout=5)
    except Exception:  # noqa: BLE001
        try:
            proc.kill()
        except Exception:  # noqa: BLE001
            pass


_node_srv = None


def _start_node_api(host: str, port: int) -> None:
    """在同一个进程里再起一个 HTTP 服务，只挂节点接口。

    为什么不另开一个进程：节点接口和管理端写同一个 SQLite，同进程可以共享
    store 模块的写锁与连接参数；多一个进程就多一套「谁先建库、谁持有锁」的
    麻烦，而这层本来就不需要隔离（都在同一台机器上）。
    线程里跑 uvicorn 是安全的：它只在主线程安装信号处理器，子线程会跳过。
    """
    global _node_srv
    import uvicorn

    from app.node_service import app as node_app

    cfg = uvicorn.Config(node_app, host=host, port=port, log_level="warning")
    _node_srv = uvicorn.Server(cfg)
    threading.Thread(target=_node_srv.run, name="node-api", daemon=True).start()


def _stop_node_api() -> None:
    if _node_srv is not None:
        _node_srv.should_exit = True


def _wait_node_api(port: int, timeout: float = 8.0) -> bool:
    deadline = time.time() + timeout
    while time.time() < deadline:
        if _probe(f"http://127.0.0.1:{port}/health", timeout=0.6):
            return True
        time.sleep(0.2)
    return False


def main() -> int:
    ap = argparse.ArgumentParser(description="TikTok / Instagram 采集系统")
    ap.add_argument("--host", default="0.0.0.0",
                    help="监听地址。默认 0.0.0.0，局域网的采集节点才连得上；"
                         "只想本机用就写 127.0.0.1")
    ap.add_argument("--port", type=int, default=8777, help="管理页端口（只对内）")
    ap.add_argument("--node-port", type=int, default=int(os.getenv("NODE_PORT", "8779") or 8779),
                    help="节点接口端口（采集机连这个，对外只放行它）")
    ap.add_argument("--node-host", default="0.0.0.0",
                    help="节点接口监听地址；只给本机调试就写 127.0.0.1")
    ap.add_argument("--no-node-api", action="store_true",
                    help="不起节点接口（只开管理页，采集机暂时连不进来）")
    ap.add_argument("--no-open", action="store_true", help="不自动打开浏览器")
    ap.add_argument("--reload", action="store_true", help="改代码自动重载（开发用）")
    ap.add_argument("--no-worker", action="store_true",
                    help="只跑控制面：任务只入队，由 agent.py 领取执行")
    ap.add_argument("--no-registry", action="store_true",
                    help="不自动拉起注册中心（已在别处运行时用）")
    args = ap.parse_args()

    # 必须赶在 uvicorn 导入 app.main 之前落到环境变量里
    if args.no_worker:
        os.environ["WORKER_MODE"] = "external"
    mode = "external" if args.no_worker else os.environ.get("WORKER_MODE", "embedded")

    _setup_logging()
    if not _acquire_lock():
        print("\n  已经有实例在运行了。\n"
              f"  锁文件：{LOCK_PATH}\n"
              "  如果确认没有实例（比如上次异常退出），删掉这个文件再启动。\n", flush=True)
        return 2

    atexit.register(_graceful_stop)

    reg_port = int(os.getenv("REGISTRY_PORT", "8778") or 8778)
    os.environ.setdefault("REGISTRY_PORT", str(reg_port))
    # 注册中心默认只绑回环：它只在管理机内部用，客户端连的是节点接口（8779）。
    # 要把注册中心单独放到别的机器，启动前设 REGISTRY_HOST=0.0.0.0。
    reg_host = (os.getenv("REGISTRY_HOST", "") or "127.0.0.1").strip()
    reg_proc = None if args.no_registry else _ensure_registry(reg_port, reg_host)
    atexit.register(_stop_registry, reg_proc)

    # 节点接口先起来，这样启动信息能一次性按「给人看的 / 给机器连的」讲清楚，
    # 而不是先说完再补一句。
    node_where = ""
    if not args.no_node_api:
        os.environ.setdefault("NODE_PORT", str(args.node_port))
        _start_node_api(args.node_host, args.node_port)
        atexit.register(_stop_node_api)
        if _wait_node_api(args.node_port):
            node_where = (f"http://{_lan_ip()}:{args.node_port}"
                          if args.node_host in ("0.0.0.0", "::")
                          else f"http://{args.node_host}:{args.node_port}")
        else:
            print(f"  ⚠ 节点接口 {args.node_port} 没能就绪（端口被占用？），"
                  f"采集机会连不上；管理页不受影响。", flush=True)

    local = "127.0.0.1" if args.host in ("0.0.0.0", "::", "") else args.host
    url = f"http://{local}:{args.port}"
    tip = ("\n  采集由 agent.py 承担（另开一个窗口：python agent.py）" if mode == "external"
           else "\n  采集在本进程内运行（单机模式）")
    # 本机状态页只有「这台机器在采集」时才有意义：单机模式由本进程起，
    # 独立采集模式由各自的 agent.py 起（每台机器看自己的）。
    ui_port = int(os.getenv("AGENT_UI_PORT", "8791") or 0)
    ui_line = (f"  本机状态页 http://127.0.0.1:{ui_port}（这台机器在跑什么、出口、日志）\n"
               if mode != "external" and ui_port > 0
               else "  本机状态页 在各采集机上由 agent 提供：http://127.0.0.1:8791\n"
               if ui_port > 0 else "")
    print(f"\n  Scope · 社媒采集系统\n"
          f"  管理页    {url}"
          + (f"   局域网 http://{_lan_ip()}:{args.port}" if args.host in ("0.0.0.0", "::") else "")
          + f"   只对内\n"
          + (f"  节点接口  {node_where}   ← 客户端填这个，防火墙只放行它\n" if node_where else "")
          + ui_line
          + f"  日志      {LOG_DIR / 'app.log'}{tip}\n  Ctrl+C 结束\n", flush=True)
    if not args.no_open:
        threading.Timer(1.2, lambda: webbrowser.open(url)).start()

    import uvicorn

    try:
        uvicorn.run("app.main:app", host=args.host, port=args.port,
                    reload=args.reload, log_level="warning")
    except KeyboardInterrupt:
        pass
    finally:
        _graceful_stop()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
