"""网络探针：回答「这台机器现在到底能不能干活」。

分三层，从下到上，每层失败指向的修法完全不同：

  1. 直连（DNS + TCP 443）  失败 → 本机断网 / DNS 坏了 / 防火墙拦了出站
  2. 出口（经代理取回显 IP） 失败 → 代理挂了或账号过期；成功还能记下真实出口 IP
  3. 目标站（经出口访问 TikTok）失败 → 出口被目标站封，换 IP 才有用

为什么不用真实采集来判断：一条链接 20~60 秒，还要付风控代价。探针 3~8 秒出结果，
而且能抓到「心跳正常、任务在跑、其实一条也没成功」这种半死状态——这正是失联回收
发现不了的那类故障：机器活着，出不去。

约定：所有函数都不抛异常，失败体现在返回值里。探针本身不该成为新的故障源。
"""
from __future__ import annotations

import ipaddress
import json
import os
import re
import socket
import time
from typing import Any

# 直连只测「能否解析并连上 443」，不拉内容：这样不会被页面体积和内容策略干扰，
# 也顺手覆盖了 DNS —— 出网故障里 DNS 坏掉的比例不低。
#
# 这里**不能用被墙的域名**。socket.create_connection 是裸 TCP，不走系统代理，
# 拿 www.tiktok.com 当判据的后果是：机器明明靠代理/TUN 出网、任务跑得好好的，
# 探针却每次 TCP 超时 12 秒后判「本机出不了网」。这一层要回答的只是「本机有没有
# 基础出网能力」，所以用国内必达的站点；目标站能不能访问是第三层的事。
LOCAL_HOST = os.getenv("PROBE_LOCAL_HOST", "www.baidu.com")
LOCAL_PORT = 443

# 回显 IP 的服务按「国内可达性」排序，前一个失败就换下一个。
# 只用来拿 IP，不做连通性结论，所以多试几个没有副作用。
IP_ECHO = (
    "https://api.ipify.org?format=json",
    "http://ip-api.com/json/?fields=query",
    "https://icanhazip.com",
)

# 目标站探测用一个固定的小文件：TikTok 的 favicon 稳定存在、体积小、不触发登录墙。
TARGET_URL = "https://www.tiktok.com/favicon.ico"

UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
      "(KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36")

_IP_SPLIT = re.compile(r"[\s,;\"'<>\[\]]+")


def _ms(t0: float) -> int:
    return max(int((time.time() - t0) * 1000), 1)


def _err(exc: BaseException) -> str:
    """压成一句能放进表格的短话，别把整段堆栈塞进数据库。"""
    name = type(exc).__name__
    text = str(exc).strip().replace("\n", " ")
    return f"{name}: {text}"[:140]


def _tcp(host: str, port: int, timeout: float) -> dict[str, Any]:
    t0 = time.time()
    try:
        with socket.create_connection((host, port), timeout=timeout):
            return {"ok": True, "ms": _ms(t0), "err": ""}
    except Exception as exc:  # noqa: BLE001
        return {"ok": False, "ms": _ms(t0), "err": _err(exc)}


def _http(url: str, proxy: str = "", timeout: float = 8.0) -> dict[str, Any]:
    """发一个 GET。

    proxy 非空 → 只走这个代理，并且**忽略系统代理环境变量**：两重代理会让
    耗时和出口 IP 都变得没法解释，排障时最忌讳这种叠加。

    proxy 为空 → 允许继承系统代理。不少采集机本身就是靠 http_proxy 出网的，
    这时「直连」的真实含义就是「走系统代理直连」，屏蔽掉反而会误报断网。
    """
    import requests

    t0 = time.time()
    s = requests.Session()
    s.trust_env = not bool(proxy)
    if proxy:
        s.proxies = {"http": proxy, "https": proxy}
        via = "proxy"
    else:
        # 标一下「这次到底是直连还是借了系统代理」，否则报告里说不清出口 IP 是从哪来的
        env = requests.utils.getproxies()
        via = "direct" if requests.utils.should_bypass_proxies(url, None) else (
            "system" if (env.get("https") or env.get("http")) else "direct")
    try:
        r = s.get(url, timeout=(min(3.0, timeout), timeout),
                  headers={"User-Agent": UA}, allow_redirects=True)
        body = (r.text or "")[:600]
        ok = r.status_code < 400
        return {"ok": ok, "ms": _ms(t0), "status": r.status_code, "body": body,
                "via": via, "err": "" if ok else f"HTTP {r.status_code}"}
    except Exception as exc:  # noqa: BLE001
        return {"ok": False, "ms": _ms(t0), "status": 0, "body": "",
                "via": via, "err": _err(exc)}
    finally:
        s.close()


def _valid_ip(s: str) -> bool:
    try:
        ipaddress.ip_address(s.strip())
        return True
    except ValueError:
        return False


def _ip_of(body: str) -> str:
    """回显服务的返回有 json 也有纯文本（还可能是 IPv6），统一抠出第一个地址。"""
    body = (body or "").strip()
    if body.startswith("{"):
        try:
            d = json.loads(body)
            for k in ("ip", "query", "origin"):
                v = str(d.get(k) or "").split(",")[0].strip()
                if _valid_ip(v):
                    return v
        except Exception:  # noqa: BLE001
            pass
    for tok in _IP_SPLIT.split(body):
        if _valid_ip(tok):
            return tok
    return ""


def _exit_ip(proxy: str, timeout: float) -> dict[str, Any]:
    """经当前出口问「我出去是什么 IP」。这也是代理是否真的可用的判据。"""
    last: dict[str, Any] = {"ok": False, "ms": 0, "ip": "", "via": "",
                            "err": "所有回显服务都没通"}
    for url in IP_ECHO:
        r = _http(url, proxy, timeout)
        if not r["ok"]:
            last = {"ok": False, "ms": r["ms"], "ip": "", "via": r["via"],
                    "err": r["err"]}
            continue
        ip = _ip_of(r["body"])
        if ip:
            return {"ok": True, "ms": r["ms"], "ip": ip, "via": r["via"], "err": ""}
        last = {"ok": False, "ms": r["ms"], "ip": "", "via": r["via"],
                "err": "回显内容里没有 IP"}
    return last


def probe(proxy: str = "", timeout: float = 6.0,
          target_url: str = TARGET_URL) -> dict[str, Any]:
    """跑三层探测。proxy 为空表示直连（未配置出口池的情况）。

    返回结构固定，字段名直接对应数据库列，方便存和展示：
      local  {ok, ms, err}                  直连基础出网
      exit   {ok, ms, ip, via, err}         当前出口是否可用 + 出口 IP
      target {ok, ms, status, err}          经出口访问目标站
      verdict/note                          汇总结论
    """
    t0 = time.time()
    local = _tcp(LOCAL_HOST, LOCAL_PORT, timeout)
    exit_ = _exit_ip(proxy, timeout)
    # 出口不通就没必要再打目标站：那只会多等一个超时，结论还是「出口的问题」。
    # 目标站用更短的超时：它只是一个「能不能打开」的采样，慢到 8 秒本身就说明
    # 这条出口不适合跑采集，没必要让它把整轮探测拖到 20 秒。
    if exit_["ok"]:
        r = _http(target_url, proxy, min(timeout, 5.0))
        target = {"ok": r["ok"], "ms": r["ms"], "status": r["status"], "err": r["err"]}
    else:
        target = {"ok": False, "ms": 0, "status": 0, "err": "出口不可用，未探测"}
    verdict, note = judge(local, exit_, target)
    return {"ts": int(time.time()), "elapsed_ms": _ms(t0),
            "local": local, "exit": exit_, "target": target,
            "verdict": verdict, "note": note,
            "proxy": "proxy" if proxy else "direct"}


def judge(local: dict[str, Any], exit_: dict[str, Any],
          target: dict[str, Any]) -> tuple[str, str]:
    """把三层结果压成一个结论。

    判定顺序跟排查顺序一致，但**只有「直连和出口同时不通」才判 down**：
    采集机靠代理出网是常态，此时裸 TCP 不通、进程却在正常干活，判 down 就是
    每天几十次误报，人很快就会把这条红色当成噪音不再看。
    """
    if not local["ok"] and not exit_["ok"]:
        return "down", f"本机出不了网（{LOCAL_HOST}:{LOCAL_PORT} 与出口都不通）：查网络 / DNS / 防火墙出站"
    if not exit_["ok"]:
        return "degraded", f"出口不可用（{exit_.get('err') or '未知'}）：换出口或检查代理账号"
    ip = _short_ip(exit_.get("ip") or "")
    if not target["ok"]:
        note = _target_note(ip or "?", target)
        if not local["ok"]:
            note = f"直连不通（靠代理出网），且{note}"
        return "degraded", note
    if not local["ok"]:
        return "ok", f"直连不通，实际经出口 {ip or '—'} 出网（能干活，属正常）"
    return "ok", ""


def _short_ip(ip: str, width: int = 26) -> str:
    """IPv6 有 39 个字符，整条塞进 note 会把正文挤到看不见，截前段就够认了。"""
    ip = (ip or "").strip()
    return ip if len(ip) <= width else ip[:width] + "…"


def _target_note(ip: str, target: dict[str, Any]) -> str:
    """目标站失败的三种成因修法完全不同，别混成一句「网络错误」。"""
    low = (target.get("err") or "").lower()
    status = int(target.get("status") or 0)
    if status in (403, 429):
        return f"出口 {ip} 被目标站拒绝（HTTP {status}）：这个 IP 已被风控，换出口"
    if any(s in low for s in ("ssl", "eof", "reset", "aborted", "tunnel")):
        return (f"出口 {ip} 的 TLS 连接被中断：出口被拦、或链路上有中间设备在干扰，"
                "换一条出口再试")
    if "timeout" in low or "timed out" in low:
        return f"出口 {ip} 访问目标站超时：出口太慢或被限速，换出口"
    return f"出口 {ip} 打不开目标站（{target.get('err') or '未知'}）"


def next_interval(fails: int, every: float, fast: float = 30.0,
                  fast_tries: int = 6) -> float:
    """这一轮探测之后该睡多久。

    断网十几秒又恢复是最常见的情况。失败后若还按常规间隔（默认 5 分钟）等，
    本机页会继续红着好几分钟，而任务其实早就在正常下载了 —— 用户看到的正是
    「网络恢复了，状态没刷新」。所以失败后先按 fast 密集重测，连续失败超过
    fast_tries 次（真的坏了，不是抖动）再退回常规节奏，免得把日志刷满。
    """
    return fast if 0 < fails <= fast_tries else every


def drift(prev_ip: str, cur_ip: str) -> str:
    """出口 IP 变了就是风控信号：同一账号上一秒在 A 地、下一秒在 B 地，最容易被封。"""
    if prev_ip and cur_ip and prev_ip != cur_ip:
        return f"出口 IP 变化：{prev_ip} → {cur_ip}"
    return ""


def summary(res: dict[str, Any] | None) -> str:
    """一行给人看的摘要，管理页和本机页共用。"""
    if not res:
        return "未探测"
    loc, ex, tg = res.get("local") or {}, res.get("exit") or {}, res.get("target") or {}
    parts = [
        f"直连 {'✓' if loc.get('ok') else '✗'} {loc.get('ms', 0)}ms",
        f"出口 {'✓' if ex.get('ok') else '✗'} {ex.get('ip') or '—'} {ex.get('ms', 0)}ms",
        f"目标站 {'✓' if tg.get('ok') else '✗'} {tg.get('ms', 0)}ms",
    ]
    return " · ".join(parts)


def is_fresh(res: dict[str, Any] | None, max_age_s: int = 600) -> bool:
    """探针结果超过 10 分钟就不该再拿来下判断——网络状况变得比这快。"""
    if not res:
        return False
    return (time.time() - float(res.get("ts") or 0)) <= max_age_s


def should_pause(latest: dict[str, Any] | None, streak: dict[str, Any],
                 stale_s: int = 900) -> tuple[bool, str]:
    """该不该因为探针结果暂停给这台机器发活？

    三条同时成立才停，任何一条不成立都继续发：
      1. 最近连着两次以上不是 ok       —— 单次抖动不算
      2. 结论是新鲜的（没超过 stale_s） —— 半小时前的结论不作数
      3. 最新一条的**出口层**不通       —— 目标站探测失败可能只是被拦一下，
                                          用它停任务会把整批链接晾在那儿

    这个函数被单独抽出来是因为它很容易被改成「一失败就停」，那种实现上线后
    的表现是：目标站抽风 30 秒，所有机器集体停摆，比不停更糟。
    """
    if not latest or not streak:
        return False, ""
    if int(streak.get("fails") or 0) < 2:
        return False, ""
    age = streak.get("age_s")
    if age is None or int(age) > stale_s:
        return False, ""
    if latest.get("exit_ok"):
        return False, ""
    return True, (f"网络探针连续 {streak['fails']} 次失败，已暂停发活："
                  f"{latest.get('note') or '出口不可用'}")
