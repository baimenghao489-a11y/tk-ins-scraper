"""配置加载：.env / 环境变量，不把凭据写进代码。"""
from __future__ import annotations

import os
import socket
from dataclasses import dataclass, field
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]


def _load_dotenv(path: Path) -> None:
    """极简 .env 解析，避免为一个文件引入额外依赖。"""
    if not path.exists():
        return
    for raw in path.read_text(encoding="utf-8").splitlines():
        line = raw.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, _, val = line.partition("=")
        key, val = key.strip(), val.strip().strip('"').strip("'")
        os.environ.setdefault(key, val)


_load_dotenv(ROOT / ".env")

# 统一由 .env 的 PROXY / PROXY_POOL 决定走不走代理。
# 否则 shell 里残留的 http_proxy/https_proxy 会覆盖一切，导致明明配了 TUN 却全部超时。
if not (os.getenv("PROXY", "").strip() or os.getenv("PROXY_POOL", "").strip()):
    for _k in ("http_proxy", "https_proxy", "HTTP_PROXY", "HTTPS_PROXY",
               "all_proxy", "ALL_PROXY"):
        os.environ.pop(_k, None)
    os.environ["no_proxy"] = "*"
    os.environ["NO_PROXY"] = "*"


def _fix_ca_bundle() -> None:
    """让 curl_cffi（libcurl）能找到 CA 证书。

    实测坑：Windows 用户名含中文时（如 C:/Users/白梦浩/...），libcurl 打不开
    certifi 提供的 cacert.pem，所有 TLS 请求直接报
    `curl: (77) error adding trust anchors from locations`。
    instagrapi 2.x 默认走 curl_cffi，于是登录明明成功、一取数据就 SSLError。
    对策：证书路径只要含非 ASCII 就复制到纯英文目录再指过去。
    """
    if os.getenv("CURL_CA_BUNDLE"):
        return
    try:
        import certifi

        src = Path(certifi.where())
    except Exception:  # noqa: BLE001
        return

    if str(src).isascii():
        os.environ["CURL_CA_BUNDLE"] = str(src)
        return

    for base in (os.getenv("PROGRAMDATA") or r"C:\ProgramData", r"C:\temp"):
        try:
            d = Path(base) / "socialscrape-ca"
            d.mkdir(parents=True, exist_ok=True)
            dst = d / "cacert.pem"
            if not dst.exists() or dst.stat().st_size != src.stat().st_size:
                dst.write_bytes(src.read_bytes())
            os.environ["CURL_CA_BUNDLE"] = str(dst)
            os.environ.setdefault("SSL_CERT_FILE", str(dst))
            return
        except Exception:  # noqa: BLE001
            continue


_fix_ca_bundle()


def _split_tokens(raw: str) -> list[str]:
    return [t.strip() for t in raw.split(",") if t.strip()]


@dataclass
class Settings:
    # TikTok
    ms_tokens: list[str] = field(default_factory=lambda: _split_tokens(os.getenv("TIKTOK_MS_TOKEN", "")))
    tiktok_cookie: str = os.getenv("TIKTOK_COOKIE", "")
    headless: bool = os.getenv("HEADLESS", "1") not in ("0", "false", "False")
    # Instagram
    ig_sessionid: str = os.getenv("IG_SESSIONID", "")
    ig_username: str = os.getenv("IG_USERNAME", "")
    ig_password: str = os.getenv("IG_PASSWORD", "")
    # 网络：出口可以是单条 PROXY，也可以是 PROXY_POOL 里的多条（逗号/换行分隔）。
    # 注意 proxy 不是字段而是属性 —— 读到的是「当前线程绑定的出口」，
    # 这样采集线程被切到另一个 IP 后，下游所有 `settings.proxy` 自动跟着变。
    proxy_default: str = field(default_factory=lambda: os.getenv("PROXY", "").strip())
    proxy_pool: list[str] = field(default_factory=lambda: _split_tokens(
        os.getenv("PROXY_POOL", "").replace("\n", ",").replace(";", ",")))
    proxy_cooldown: float = float(os.getenv("PROXY_COOLDOWN", "180") or 180)
    # 执行面：embedded = 采集跑在 API 进程里；external = API 只入队，由 agent.py 领取
    worker_mode: str = field(
        default_factory=lambda: (os.getenv("WORKER_MODE", "embedded").strip() or "embedded").lower())
    node_id: str = field(
        default_factory=lambda: os.getenv("NODE_ID", "").strip() or socket.gethostname())
    job_poll: float = float(os.getenv("JOB_POLL", "3") or 3)
    node_lease_min: float = float(os.getenv("NODE_LEASE_MIN", "3") or 3)
    # 注册中心：节点向控制面注册、领配置都要带这个令牌。
    # 服务端首次启动会自动生成并写回 .env，节点复制同一串即可接入。
    node_token: str = field(default_factory=lambda: os.getenv("NODE_TOKEN", "").strip())
    # 节点侧填节点接口地址（如 http://192.168.1.10:8779），留空表示不启用服务端
    node_server: str = field(default_factory=lambda: os.getenv("NODE_SERVER", "").strip().rstrip("/"))
    # 节奏
    delay: float = float(os.getenv("REQUEST_DELAY", "3.5"))
    # TikTok 对同一指纹/同 IP 的连续主页扫描很敏感，实测间隔 25s 以上才稳
    polite_delay: float = float(os.getenv("POLITE_DELAY", "25"))
    # 输出
    out_dir: Path = field(default_factory=lambda: Path(os.getenv("OUT_DIR", str(ROOT / "out"))))
    # OSS 异地备份（本地仍是主存储）
    oss_enabled: bool = os.getenv("OSS_ENABLED", "0").strip() not in ("0", "false", "False", "")
    oss_endpoint: str = os.getenv("OSS_ENDPOINT", "").strip()
    oss_bucket: str = os.getenv("OSS_BUCKET", "").strip()
    oss_key_id: str = os.getenv("OSS_ACCESS_KEY_ID", "").strip()
    oss_key_secret: str = os.getenv("OSS_ACCESS_KEY_SECRET", "").strip()
    oss_prefix: str = os.getenv("OSS_PREFIX", "socialscrape").strip().strip("/")
    oss_delete_local: bool = os.getenv("OSS_DELETE_LOCAL", "0").strip() in ("1", "true", "True")
    oss_auto: bool = os.getenv("OSS_AUTO", "1").strip() not in ("0", "false", "False")

    @property
    def proxy(self) -> str:
        """当前线程的出口。没配池就是单条 PROXY（或空=直连）。

        这里用延迟 import：proxypool 反过来要用到本模块，顶层互相 import 会成环。
        属性第一次被访问时模块早已加载完，延迟 import 是安全的。
        """
        try:
            from .proxypool import pool

            return pool.current()
        except Exception:  # noqa: BLE001
            return self.proxy_default

    def exits_summary(self) -> str:
        if self.proxy_pool:
            return f"{len(self.proxy_pool)} 个出口（池）"
        if self.proxy_default:
            return "1 个出口（单代理）"
        return "直连"

    def oss_ready(self) -> tuple[bool, str]:
        if not self.oss_enabled:
            return False, "未开启（OSS_ENABLED=0）"
        missing = [k for k, v in (
            ("OSS_ENDPOINT", self.oss_endpoint), ("OSS_BUCKET", self.oss_bucket),
            ("OSS_ACCESS_KEY_ID", self.oss_key_id),
            ("OSS_ACCESS_KEY_SECRET", self.oss_key_secret)) if not v]
        if missing:
            return False, "缺少配置：" + "、".join(missing)
        return True, ""

    def require_tiktok_ready(self) -> None:
        if not self.ms_tokens:
            raise SystemExit(
                "缺少 TIKTOK_MS_TOKEN。\n"
                "获取方式：浏览器登录 tiktok.com → F12 → Application → Cookies → 复制 msToken 的值，\n"
                "写入 .env：TIKTOK_MS_TOKEN=xxxxx（多个用英文逗号分隔）"
            )

    def require_ig_ready(self) -> None:
        if not (self.ig_sessionid or (self.ig_username and self.ig_password)):
            raise SystemExit(
                "缺少 Instagram 凭据。推荐用 sessionid（不需要密码，风险更低）：\n"
                "浏览器登录 instagram.com → F12 → Application → Cookies → 复制 sessionid 的值，\n"
                "写入 .env：IG_SESSIONID=xxxxx"
            )


settings = Settings()
