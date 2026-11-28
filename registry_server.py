#!/usr/bin/env python
"""启动注册中心（独立服务）。

    python registry_server.py              # 默认 http://127.0.0.1:8778
    python registry_server.py --port 9000

它和业务端（serve.py，8777）是两个进程、两个端口：
  - 业务端只管采集任务、数据、导出，不再内置注册中心；
  - 注册中心只管「谁在线、各自什么配置」，不跑采集。

为什么要分开：改采集逻辑要重启业务端，独立后节点不会跟着一起掉线；
反过来注册中心升级也不影响正在跑的任务。

单实例锁：同一个库上不允许跑两个注册中心（会互相覆盖配置版本号）。
"""
from __future__ import annotations

import argparse
import atexit
import logging
import os
import sys
from logging.handlers import RotatingFileHandler
from pathlib import Path

ROOT = Path(__file__).resolve().parent
for p in (ROOT, ROOT / "src"):
    if str(p) not in sys.path:
        sys.path.insert(0, str(p))

OUT = ROOT / "out"
LOCK_PATH = OUT / ".registry.lock"
LOG_DIR = OUT / "logs"

_lock_fh = None


def _acquire_lock() -> bool:
    """跨平台单实例锁：Windows 用 msvcrt，POSIX 用 fcntl。"""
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
    _lock_fh.write(f"pid={os.getpid()}\n")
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
    LOG_DIR.mkdir(parents=True, exist_ok=True)
    fmt = logging.Formatter("%(asctime)s %(levelname)-7s %(name)s: %(message)s",
                            "%Y-%m-%d %H:%M:%S")
    root = logging.getLogger()
    root.setLevel(logging.INFO)
    fh = RotatingFileHandler(LOG_DIR / "registry.log", maxBytes=5 * 1024 * 1024,
                             backupCount=3, encoding="utf-8")
    fh.setFormatter(fmt)
    root.addHandler(fh)
    sh = logging.StreamHandler()
    sh.setFormatter(fmt)
    sh.setLevel(logging.WARNING)
    root.addHandler(sh)


def main() -> int:
    ap = argparse.ArgumentParser(description="Scope 注册中心")
    ap.add_argument("--host", default="127.0.0.1",
                    help="监听地址。默认 127.0.0.1：只给同机的管理端用，客户端统一连节点接口 8779。"
                         "要把注册中心单独放到另一台机器时写 0.0.0.0")
    ap.add_argument("--port", type=int, default=int(os.getenv("REGISTRY_PORT", "8778")))
    ap.add_argument("--reload", action="store_true", help="改代码自动重载（开发用）")
    args = ap.parse_args()

    os.environ["REGISTRY_PORT"] = str(args.port)
    _setup_logging()
    if not _acquire_lock():
        print("\n  注册中心已经在运行了。\n"
              f"  锁文件：{LOCK_PATH}\n"
              "  确认没有实例的话，删掉这个文件再启动。\n", flush=True)
        return 2
    atexit.register(_release_lock)

    from app import registry_cfg

    cfg = registry_cfg.ensure()
    registry_cfg.set_bind_host(args.host)      # 业务端靠它判断客户端该填哪个口
    base = registry_cfg.client_base(args.port)
    state = "已初始化" if cfg.get("setup_done") else "等待页面初始化"
    local = "127.0.0.1" if args.host in ("0.0.0.0", "::", "") else args.host
    print(f"\n  Scope · 注册中心\n"
          f"  http://{local}:{args.port}\n"
          f"  节点接入地址：{base}（{state}）\n"
          f"  日志：{LOG_DIR / 'registry.log'}\n"
          f"  Ctrl+C 结束\n", flush=True)

    import uvicorn

    try:
        uvicorn.run("app.registry_app:app", host=args.host, port=args.port,
                    reload=args.reload, log_level="warning")
    except KeyboardInterrupt:
        pass
    finally:
        _release_lock()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
