"""客户端本机状态页：只监听 127.0.0.1:8791，给守着那台机器的人看。

为什么不是「把客户端做成一个网页」：
  采集节点必须自己开浏览器抓数据、留在前台跑；它本质是个进程，不是一个
  站点。真正缺的是「这台机器在干什么」——黑窗口一滚屏，昨天的报错就看不见
  了，运维还得远程登进去翻日志。所以这里给进程配一个只读的本机页：当前
  任务、跑到哪个链接、出口 IP、心跳多久前、最近日志，刷新就行。

为什么用标准库而不是 FastAPI：
  这段代码会随部署包发到一堆采集机上，多一个 Web 框架依赖就多一种装不上
  的可能。http.server + 一个静态页足够，而且它永远不该被外网访问——只绑
  回环，连登录都省了。

安全边界：绑 127.0.0.1，别人连不进来；页面上令牌只显示掩码。
"""
from __future__ import annotations

import json
import threading
import time
from collections import deque
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any

_LOCK = threading.Lock()
_LOGS: deque[dict[str, Any]] = deque(maxlen=300)
_STATE: dict[str, Any] = {
    "node": "", "server": "", "api": "", "version": "", "token": "",
    "status": "starting", "current_job": "", "exit": "", "queue": 0,
    "started_at": time.time(), "last_beat": 0.0, "claimed": 0,
    "note": "", "remote": False, "ui_port": 0,
    # 探针：这台机器最近一次网络自检的结论
    "probe": "", "probe_state": "", "probe_note": "", "probe_age": 0.0,
    "probe_ttl": 0.0,
    # 采集实况：最近一次真正抓到数据的时间。探针是猜测，这个是事实——
    # 两者矛盾时以它为准，页面要把这层矛盾直接说给人听。
    "last_ok": 0.0,
}
_SERVER: ThreadingHTTPServer | None = None


def set(**kw: Any) -> None:
    """更新状态。字段随便加，页面只认它认识的几个。"""
    with _LOCK:
        _STATE.update(kw)


def log(line: str, level: str = "info") -> None:
    with _LOCK:
        _LOGS.append({"t": time.time(), "m": str(line)[:500], "lv": level})


def snapshot() -> dict[str, Any]:
    with _LOCK:
        d = dict(_STATE)
        d["logs"] = list(_LOGS)[-150:]
        d["now"] = time.time()
        d["uptime_s"] = int(time.time() - float(_STATE.get("started_at") or time.time()))
    return d


_PAGE = """<!DOCTYPE html>
<html lang="zh-CN"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>采集节点 · __NODE__</title>
<style>
:root{--bg:#f6f6f4;--panel:#fff;--line:rgba(0,0,0,.10);--tx:#1c1c1a;--mu:#6b6b66;
--ok:#0f6e56;--okbg:#e1f5ee;--warn:#854f0b;--warnbg:#faeeda;--err:#a32d2d;--errbg:#fcebeb;
--code:#f1efe8;--mono:ui-monospace,SFMono-Regular,Consolas,monospace}
@media (prefers-color-scheme:dark){:root{--bg:#17171a;--panel:#1e1e22;--line:rgba(255,255,255,.12);
--tx:#ececea;--mu:#a3a39d;--okbg:#0d3d31;--warnbg:#3d2f10;--errbg:#3d1a1a;--code:#26262b}}
*{box-sizing:border-box}
body{margin:0;padding:24px;background:var(--bg);color:var(--tx);
font:13px/1.6 -apple-system,BlinkMacSystemFont,"Segoe UI","PingFang SC","Microsoft YaHei",sans-serif}
.wrap{max-width:860px;margin:0 auto}
h1{font-size:15px;font-weight:500;margin:0}
.hd{display:flex;align-items:center;gap:10px;margin-bottom:16px;flex-wrap:wrap}
.pill{font-size:11.5px;padding:2px 9px;border-radius:999px;background:var(--okbg);color:var(--ok)}
.pill.idle{background:var(--warnbg);color:var(--warn)}
.pill.err{background:var(--errbg);color:var(--err)}
.sub{color:var(--mu);font-size:12px}
.card{background:var(--panel);border:1px solid var(--line);border-radius:12px;padding:14px 16px;margin-bottom:12px}
.grid{display:grid;grid-template-columns:repeat(auto-fit,minmax(180px,1fr));gap:12px 20px}
.k{color:var(--mu);font-size:11.5px;margin-bottom:2px}
.v{font-size:13px;word-break:break-all}
code{font-family:var(--mono);font-size:12px;background:var(--code);padding:1px 5px;border-radius:5px}
pre{margin:0;background:var(--code);border-radius:8px;padding:10px 12px;height:300px;overflow:auto;
font-family:var(--mono);font-size:11.5px;line-height:1.65;white-space:pre-wrap;word-break:break-all}
.lv-warn{color:var(--warn)}.lv-error{color:var(--err)}.lv-mu{color:var(--mu)}
.hint{color:var(--mu);font-size:11.5px;margin-top:8px}
</style></head><body><div class="wrap">
<div class="hd"><h1>采集节点 __NODE__</h1><span class="pill" id="status">启动中</span>
<span class="sub" id="role"></span></div>
<div class="card"><div class="grid">
<div><div class="k">接入地址</div><div class="v"><code id="server">—</code></div></div>
<div><div class="k">当前任务</div><div class="v" id="job">空闲</div></div>
<div><div class="k">出口</div><div class="v" id="exit">—</div></div>
<div><div class="k">队列（待领 / 在跑）</div><div class="v" id="queue">—</div></div>
<div><div class="k">最近心跳</div><div class="v" id="beat">—</div></div>
<div><div class="k">已领任务</div><div class="v" id="claimed">0</div></div>
<div><div class="k">版本</div><div class="v" id="version">—</div></div>
<div><div class="k">运行时长</div><div class="v" id="uptime">—</div></div>
</div></div>
<div class="card"><div class="k" style="margin-bottom:6px">网络自检</div>
<div class="v" id="probe">还没探测</div>
<div class="hint" id="probe-note"></div>
<div class="hint" id="probe-live"></div></div>
<div class="card"><div class="k" style="margin-bottom:8px">最近日志</div>
<pre id="logs"></pre>
<div class="hint">只监听本机 127.0.0.1，不对外；令牌不在这里显示。</div></div>
</div>
<script>
const $=s=>document.getElementById(s);
function age(s){if(!s||s<=0)return"—";if(s<60)return Math.round(s)+" 秒前";
if(s<3600)return Math.round(s/60)+" 分钟前";return (s/3600).toFixed(1)+" 小时前";}
function dur(s){if(s<60)return s+" 秒";if(s<3600)return Math.floor(s/60)+" 分 "+s%60+" 秒";
return Math.floor(s/3600)+" 小时 "+Math.floor(s%3600/60)+" 分";}
function hm(t){const d=new Date(t*1000);return String(d.getHours()).padStart(2,"0")+":"+
String(d.getMinutes()).padStart(2,"0")+":"+String(d.getSeconds()).padStart(2,"0");}
let stick=true;
$("logs").addEventListener("scroll",e=>{const el=e.target;
stick = el.scrollHeight-el.scrollTop-el.clientHeight < 40;});
async function tick(){
  let d; try{ d=await (await fetch("/api/state",{cache:"no-store"})).json(); }catch(e){ return; }
  const st=$("status");
  st.textContent = d.status==="running"?"采集中":d.status==="paused"?"已停用":
                   d.status==="offline"?"已断开":"空闲";
  st.className = "pill "+(d.status==="running"?"":d.status==="paused"||d.status==="offline"?"err":"idle");
  $("role").textContent = (d.remote?"远程队列":"本地库")+" · "+(d.node||"—");
  $("server").textContent = d.server||"—";
  $("job").textContent = d.current_job||"空闲";
  $("exit").textContent = d.exit||"—";
  $("queue").textContent = (d.queue&&typeof d.queue==="object")?
    ((d.queue.queued??0)+" / "+(d.queue.running??0)):(d.queue??"—");
  $("beat").textContent = d.last_beat?age(d.now-d.last_beat):"—";
  $("claimed").textContent = d.claimed||0;
  $("version").textContent = d.version||"—";
  $("uptime").textContent = dur(d.uptime_s||0);
  // 网络自检：心跳只能说明进程活着，这一行说明「还能不能真的抓」
  const pe=$("probe"), pnote=$("probe-note"), plive=$("probe-live");
  const live = d.last_ok ? d.now-d.last_ok : -1;   // 最近一次真抓到东西，秒
  if(d.probe){
    const ageS = d.probe_age ? d.now-d.probe_age : 0;
    const stale = d.probe_ttl>0 && ageS>d.probe_ttl;
    const cls = stale ? "var(--mu)"
      : ({ok:"var(--ok)",degraded:"var(--warn)",down:"var(--err)"}[d.probe_state]||"var(--tx)");
    const label = stale ? "数据已过期（正在重测）"
      : d.probe_state==="ok"?"正常":d.probe_state==="down"?"出不了网":"出口异常";
    pe.innerHTML='<span style="color:'+cls+'">'+label+"</span> · "+d.probe
      + (d.probe_age?" · "+age(ageS):"");
    pnote.textContent=d.probe_note||"";
  }else{
    pe.textContent="还没探测（启动约 8 秒后开始，常规每 5 分钟一次）";
    pnote.textContent="";
  }
  // 探针是「猜」，采集产出口是「事实」。两者打架时别让人只看红字：
  // 任务正在出数据，就说明网络此刻是通的，探针结论只是还没轮到重测。
  if(live>=0){
    let t="最近一次成功产出 "+age(live)+"（"+hm(d.last_ok)+"）";
    if(d.probe_state && d.probe_state!=="ok" && live<180)
      t+=" · 采集仍在正常出数据，网络此刻是通的，上面的结论可能已过期";
    plive.textContent=t;
  }else plive.textContent="";
  const box=$("logs");
  if(!(d.logs||[]).length){
    box.innerHTML='<span class="lv-mu">暂无活动。有新任务时这里会持续刷新——'
      +'跑到哪个链接、走的哪个出口、报了什么错，都在这里留痕。</span>';
    return;
  }
  box.innerHTML=(d.logs||[]).map(l=>'<span class="lv-'+l.lv+'">'+hm(l.t)+"  "+
    l.m.replace(/[&<>]/g,c=>({"&":"&amp;","<":"&lt;",">":"&gt;"}[c]))+"</span>").join("\\n");
  if(stick) box.scrollTop=box.scrollHeight;
}
tick(); setInterval(tick,2000);
</script></body></html>"""


class _Handler(BaseHTTPRequestHandler):
    def do_GET(self) -> None:                                  # noqa: N802
        path = self.path.split("?")[0]
        if path in ("/api/state", "/state.json"):
            body = json.dumps(snapshot(), ensure_ascii=False).encode("utf-8")
            ctype = "application/json; charset=utf-8"
        elif path in ("/", "/index.html"):
            with _LOCK:
                node = _STATE.get("node") or ""
            body = _PAGE.replace("__NODE__", node).encode("utf-8")
            ctype = "text/html; charset=utf-8"
        elif path == "/favicon.ico":
            self.send_response(204)
            self.end_headers()
            return
        else:
            self.send_response(404)
            self.end_headers()
            return
        self.send_response(200)
        self.send_header("Content-Type", ctype)
        self.send_header("Cache-Control", "no-store")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, *args: Any) -> None:                  # 别往控制台刷访问日志
        return


def start(port: int = 8791, host: str = "127.0.0.1") -> bool:
    """起本机页。端口被占（比如这台机器跑了两个节点）就安静放弃，不影响采集。"""
    global _SERVER
    if _SERVER is not None:
        return True
    try:
        srv = ThreadingHTTPServer((host, port), _Handler)
    except OSError:
        return False
    srv.daemon_threads = True
    _SERVER = srv
    set(ui_port=port)
    threading.Thread(target=srv.serve_forever, name="agent-ui", daemon=True).start()
    return True


def stop() -> None:
    global _SERVER
    if _SERVER is None:
        return
    try:
        _SERVER.shutdown()
        _SERVER.server_close()
    except Exception:  # noqa: BLE001
        pass
    _SERVER = None
