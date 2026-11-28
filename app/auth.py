"""管理页登录：一个文件、只用标准库、不引依赖。

为什么需要它：8777 上全是写接口（建任务、删节点、改出口配置），而它为了
让局域网里的浏览器能打开，必须监听 0.0.0.0。没有登录就等于「任何能连上
这个端口的人都是管理员」。端口拆开只解决了「谁连得进来」，没有解决「连进来
的人是谁」。

为什么不用 JWT 库 / OAuth：这套系统要能拷到一台只装了 Python 的机器上跑，
多一个依赖就多一种装不上的可能。签名 cookie 用 hmac 手写 15 行就够了，
它要防的是「随手改 cookie 冒充管理员」，不是国家级攻击。

存储：out/auth.json
  password_hash  pbkdf2_sha256$迭代次数$salt$hash
  secret         会话签名密钥
忘记密码就删掉这个文件重启，会重新生成一个并打印在控制台。
"""
from __future__ import annotations

import base64
import hashlib
import hmac
import json
import os
import secrets
import time
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[1]
PATH = ROOT / "out" / "auth.json"
PW_FILE = ROOT / "out" / "初始密码.txt"

COOKIE = "scope_sess"
ITER = 200_000                 # 约 80ms/次，够挡住离线爆破，又不拖慢登录
SESSION_DAYS = 30
MIN_LEN = 8

_LOCK_FILE = PATH


def enabled() -> bool:
    """AUTH=off 可以关掉登录（只在完全隔离的本机调试时用）。"""
    return (os.getenv("AUTH", "on") or "on").strip().lower() not in (
        "off", "0", "false", "no", "none")


def _load() -> dict[str, Any]:
    try:
        return json.loads(PATH.read_text(encoding="utf-8"))
    except Exception:  # noqa: BLE001
        return {}


def _save(d: dict[str, Any]) -> None:
    PATH.parent.mkdir(parents=True, exist_ok=True)
    PATH.write_text(json.dumps(d, ensure_ascii=False, indent=2), encoding="utf-8")
    try:
        os.chmod(PATH, 0o600)      # Windows 上是空操作，Linux/mac 上能挡住同机其他用户
    except Exception:  # noqa: BLE001
        pass


def _hash(pw: str, salt: bytes) -> bytes:
    return hashlib.pbkdf2_hmac("sha256", pw.encode("utf-8"), salt, ITER)


def set_password(pw: str) -> dict[str, Any]:
    """设新密码。返回新的配置（含会话密钥，旧会话立即失效）。"""
    pw = (pw or "").strip()
    if len(pw) < MIN_LEN:
        raise ValueError(f"密码至少 {MIN_LEN} 位")
    salt = secrets.token_bytes(16)
    d = _load()
    d.update({
        "password_hash": "$".join([
            "pbkdf2_sha256", str(ITER),
            base64.b64encode(salt).decode(),
            base64.b64encode(_hash(pw, salt)).decode(),
        ]),
        # 换密码顺手换会话密钥：这样「改密码后其他设备被踢下线」是自动的
        "secret": secrets.token_hex(32),
        "updated_at": int(time.time()),
    })
    d.setdefault("created_at", int(time.time()))
    _save(d)
    try:
        if PW_FILE.exists():
            PW_FILE.unlink()       # 用户改过密码，初始密码文件就不该再留着
    except Exception:  # noqa: BLE001
        pass
    return d


def verify(pw: str) -> bool:
    d = _load()
    stored = d.get("password_hash") or ""
    if not stored:
        return False
    try:
        algo, iters, salt_b64, hash_b64 = stored.split("$")
        salt = base64.b64decode(salt_b64)
        want = base64.b64decode(hash_b64)
        got = hashlib.pbkdf2_hmac(algo.replace("pbkdf2_", ""), (pw or "").encode("utf-8"),
                                  salt, int(iters))
    except Exception:  # noqa: BLE001
        return False
    # 常数时间比较：普通 == 会随「前几位对上了」耗时变长，等于把哈希一位位试出来
    return hmac.compare_digest(got, want)


def ensure() -> dict[str, Any]:
    """确保有密码。第一次启动生成一个随机密码并落盘 + 写一份给人抄的文件。"""
    d = _load()
    if d.get("password_hash") and d.get("secret"):
        return d
    pw = secrets.token_urlsafe(9)          # 12 个字符，字母数字混排，手抄不容易错
    d = set_password(pw)
    try:
        PW_FILE.write_text(
            "Scope 采集系统 · 管理端初始密码\n"
            "================================\n\n"
            f"  用户名：admin\n  密码：  {pw}\n\n"
            "登录地址：http://127.0.0.1:8777/login\n"
            "登录后在「设置」页可以改成自己的密码，改完这个文件会被自动删除。\n"
            "忘了密码：关掉服务，删除 out\\auth.json，重启会重新生成一个。\n",
            encoding="utf-8")
    except Exception:  # noqa: BLE001
        pass
    d["_initial_password"] = pw
    return d


def _secret() -> str:
    d = _load()
    if not d.get("secret"):
        d = ensure()
    return d.get("secret") or ""


def make_session(ttl_s: float = SESSION_DAYS * 86400) -> str:
    """签名 cookie：过期时间 + HMAC。改不动，因为改了就验不过。"""
    exp = int(time.time() + ttl_s)
    sig = hmac.new(_secret().encode(), str(exp).encode(), hashlib.sha256).hexdigest()[:40]
    return f"{exp}.{sig}"


def check_session(tok: str) -> bool:
    if not tok or "." not in tok:
        return False
    exp_s, sig = tok.split(".", 1)
    try:
        exp = int(exp_s)
    except ValueError:
        return False
    if exp < time.time():
        return False
    want = hmac.new(_secret().encode(), exp_s.encode(), hashlib.sha256).hexdigest()[:40]
    return hmac.compare_digest(sig, want)


def session_max_age() -> int:
    return SESSION_DAYS * 86400


def describe() -> dict[str, Any]:
    d = _load()
    return {
        "enabled": enabled(),
        "configured": bool(d.get("password_hash")),
        "updated_at": d.get("updated_at"),
        "session_days": SESSION_DAYS,
        "min_len": MIN_LEN,
    }
