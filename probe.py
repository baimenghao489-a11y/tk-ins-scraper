#!/usr/bin/env python
"""探测本机代理端口，自动写入 .env。

用 Kumiryo / Clash / v2rayN 这类客户端时，不用自己去翻设置找端口。

  python probe.py            # 只探测，报告中用哪个
  python probe.py --apply    # 探到可用的就自动写进 .env 的 PROXY

探测顺序：直连(TUN) → 系统代理注册表 → 常见端口逐个试 HTTP/SOCKS5。
判定标准：能连通 TikTok 的 oEmbed 接口（对代理是否真的翻出去最灵敏）。
"""
from __future__ import annotations

import argparse
import re
import socket
from pathlib import Path

ROOT = Path(__file__).resolve().parent
ENV = ROOT / ".env"
TEST_URL = "https://www.tiktok.com/oembed?url=https://www.tiktok.com/@tiktok"

# 常见客户端默认端口
CANDIDATE_PORTS = [
    7890, 7891, 7892, 7897, 7898,        # Clash / Clash Verge / mihomo
    1080, 1081, 10808, 10809,            # v2rayN / v2rayA
    2080, 2081, 20171, 20172,            # 其它常见 mixed 端口
    8888, 8889, 9090,                    # 部分客户端
    6152, 6153, 12334, 12335,            # Surge / 其它
    65383, 65397, 52369,                 # 本机 Kumiryo 实际监听（实测非代理时会失败）
]


def system_proxy() -> tuple[str, str]:
    """读 Windows 注册表里的系统代理。"""
    try:
        import winreg
        k = winreg.OpenKey(winreg.HKEY_CURRENT_USER,
                           r"Software\Microsoft\Windows\CurrentVersion\Internet Settings")
        enable, _ = winreg.QueryValueEx(k, "ProxyEnable")
        server, _ = winreg.QueryValueEx(k, "ProxyServer")
        return (server if enable else "", server)
    except Exception:
        return "", ""


def port_open(host: str, port: int, timeout: float = 1.0) -> bool:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.settimeout(timeout)
        return s.connect_ex((host, port)) == 0


def _session():
    """trust_env=False：不让 shell 里的 http_proxy 环境变量干扰探测结果。"""
    import requests

    s = requests.Session()
    s.trust_env = False
    s.headers["User-Agent"] = "Mozilla/5.0 (Windows NT 10.0; Win64; x64)"
    return s


def test_proxy(scheme: str, host: str, port: int) -> bool:
    """用该代理访问测试 URL，返回是否真的通了。"""
    proxy = f"{scheme}://{host}:{port}"
    try:
        r = _session().get(TEST_URL, proxies={"http": proxy, "https": proxy}, timeout=12)
        if r.status_code == 200:
            try:
                return bool(r.json().get("title") or r.json().get("html"))
            except ValueError:
                return True
        return r.status_code in (200, 403)   # 403 说明出网成功、只是被风控
    except Exception:
        return False


def test_direct() -> bool:
    try:
        r = _session().get(TEST_URL, timeout=12)
        return r.status_code in (200, 403)
    except Exception:
        return False


def upsert_env(key: str, value: str) -> None:
    lines = ENV.read_text(encoding="utf-8").splitlines() if ENV.exists() else []
    pat = re.compile(rf"^\s*{re.escape(key)}\s*=")
    for i, line in enumerate(lines):
        if pat.match(line):
            lines[i] = f"{key}={value}"
            break
    else:
        lines.append(f"{key}={value}")
    ENV.write_text("\n".join(lines) + "\n", encoding="utf-8")


def main() -> int:
    ap = argparse.ArgumentParser(description="探测本机代理端口")
    ap.add_argument("--apply", action="store_true", help="探到可用代理就写入 .env")
    ap.add_argument("--host", default="127.0.0.1")
    args = ap.parse_args()

    print("== 1/3 直连（TUN 模式会在这里就通） ==")
    if test_direct():
        print("  ✓ 直连可用，不需要配代理（Kumiryo 应该处在 TUN/全局模式）")
        if args.apply:
            upsert_env("PROXY", "")
            print("  已清空 .env 里的 PROXY")
        return 0
    print("  x 直连不通")

    print("\n== 2/3 系统代理注册表 ==")
    enabled, server = system_proxy()
    print(f"  当前值：{server or '(空)'}  {'[已启用]' if enabled else '[未启用]'}")
    if enabled and server:
        host, _, port = server.partition(":")
        if port.isdigit() and test_proxy("http", host, int(port)):
            print(f"  ✓ 系统代理 {server} 可用")
            if args.apply:
                upsert_env("PROXY", f"http://{server}")
            return 0
        print("  x 系统代理配了但走不通")
    elif server and server != "":
        host, _, port = server.partition(":")
        if port.isdigit() and port_open(host, int(port)):
            print(f"  ! 注册表里写着 {server}，端口是开的但系统代理没启用（TUN 客户端常这样）")
            if test_proxy("http", host, int(port)):
                print(f"  ✓ {server} 其实可用")
                if args.apply:
                    upsert_env("PROXY", f"http://{server}")
                return 0
        else:
            print(f"  ! 注册表写着 {server}，但这个端口没在监听（客户端可能没连上节点）")

    print("\n== 3/3 扫描常见端口 ==")
    hits: list[str] = []
    for port in CANDIDATE_PORTS:
        if not port_open(args.host, port):
            continue
        for scheme in ("http", "socks5"):
            if test_proxy(scheme, args.host, port):
                url = f"{scheme}://{args.host}:{port}"
                hits.append(url)
                print(f"  ✓ {url}")
                break
        else:
            print(f"  - {args.host}:{port} 端口开着，但不是可用代理（可能是本地 API）")

    if not hits:
        print("\n没找到可用代理。检查：")
        print("  1) Kumiryo 客户端里是否已经『连接/开启』并选中了节点")
        print("  2) 是否处在 TUN 模式但虚拟网卡没起来（设备管理器看有没有 TUN 适配器）")
        print("  3) 客户端『局域网代理/系统代理』开关是否关着")
        return 2

    print(f"\n找到 {len(hits)} 个可用代理，推荐用第一个：{hits[0]}")
    if args.apply:
        upsert_env("PROXY", hits[0])
        print(f"已写入 .env：PROXY={hits[0]}")
        print("接着跑：python run.py --check")
    else:
        print(f"加 --apply 可自动写入，或手动在 .env 填 PROXY={hits[0]}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
