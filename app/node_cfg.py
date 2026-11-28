"""节点侧本地配置：out/node.json。

为什么节点要自己存一份：
  别的机器上跑 agent 时，本地既没有数据库也没有注册中心的 registry.json，
  每次启动都靠命令行拼一长串 --server/--token 很容易抄错（尤其令牌）。
  第一次填一次，之后双击 bat 就能跑；换地址再跑一次 --setup。

放在 out/ 而不是 .env：
  out/ 是运行产物目录，节点上本来就会生成；.env 属于「项目级部署配置」，
  同一份拷贝分发到多台机器时，节点专属的东西不该混进去。
"""
from __future__ import annotations

import json
import os
import time
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[1]
PATH = ROOT / "out" / "node.json"

_DEFAULTS: dict[str, Any] = {
    "server": "",       # 注册中心（注册 / 心跳 / 配置下发）
    "api": "",          # 业务端（领任务 / 回传结果）
    "token": "",        # 节点令牌
    "node_id": "",      # 节点名，多机时区分谁在跑
    "saved_at": "",
}


def load() -> dict[str, Any]:
    if not PATH.exists():
        return dict(_DEFAULTS)
    try:
        data = json.loads(PATH.read_text(encoding="utf-8"))
    except Exception:  # noqa: BLE001
        return dict(_DEFAULTS)
    out = dict(_DEFAULTS)
    if isinstance(data, dict):
        out.update({k: data.get(k) or out[k] for k in _DEFAULTS})
    return out


def save(**kw: Any) -> dict[str, Any]:
    cfg = load()
    for k, v in kw.items():
        if k in _DEFAULTS and k != "saved_at":
            cfg[k] = (v or "").strip() if isinstance(v, str) else v
    cfg["saved_at"] = time.strftime("%Y-%m-%d %H:%M:%S")
    PATH.parent.mkdir(parents=True, exist_ok=True)
    tmp = PATH.with_suffix(".json.tmp")
    tmp.write_text(json.dumps(cfg, ensure_ascii=False, indent=2), encoding="utf-8")
    os.replace(tmp, PATH)
    return cfg


def exists() -> bool:
    return PATH.exists()
