"""后台采集执行器。

为什么是「单线程队列」而不是线程池：
  TikTok 对同一出口 IP 的连续主页扫描非常敏感（25s 内二次请求大概率返回空 body），
  并发只会互相拖死。所以任务串行执行、目标之间强制留间隔，靠队列承接多个任务。

单机健壮性加固（2026-11）：
  1. 目标级重试：单个链接失败会退避重试 2 次，不再一次失败就判死；
  2. 心跳：每推进一点就盖时间戳，看门狗据此区分「慢」和「卡死」；
  3. 磁盘保护：剩余空间不足时只采元数据、不下载，避免把磁盘写满拖垮整机；
  4. 优雅停止：当前目标跑完就停，任务标 interrupted 而非 failed，重启自动续跑。
"""
from __future__ import annotations

import queue
import shutil
import sys
import threading
import time
import traceback
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT / "src") not in sys.path:
    sys.path.insert(0, str(ROOT / "src"))

from socialscrape import instagram, tiktok          # noqa: E402
from socialscrape.config import settings            # noqa: E402
from socialscrape.proxypool import mask, pool       # noqa: E402

from . import media, store                          # noqa: E402

# embedded：采集线程跑在 API 进程里（单机默认，双击 启动系统.bat 就是这个）
# external ：API 只负责入队，真正开浏览器的是 agent.py 那个独立进程
MODE = settings.worker_mode if settings.worker_mode in ("embedded", "external") else "embedded"


# 日志写谁的名下：单进程模式下就是本机节点；外部模式下 store 是 remote_store，
# 它会用自己 configure 过的节点名，所以留空。
_LOG_NODE = settings.node_id if MODE == "embedded" else ""


def _log(jid: str, msg: str, level: str = "info") -> None:
    # 远端模式下 store 是 remote_store，多传一个 node_id 它接受但以自己的节点名为准
    store.add_log(jid, msg, level, node_id=_LOG_NODE)
    print(f"[{jid}] {msg}", flush=True)
    # 单机模式下没有 agent.py 那个黑窗口，本机页（8791）就是唯一的实时视图。
    # 日志镜像过去，否则页面上只有状态没有事件，排查还是得翻 app.log。
    try:
        from . import agent_ui

        agent_ui.log(f"[{jid}] {msg}", level)
    except Exception:  # noqa: BLE001
        pass


def _mark_ok() -> None:
    """记下「刚刚真的抓到数据了」。

    探针每几分钟才跑一次，中间断网又恢复它根本发现不了，本机页就会红着
    好几分钟而日志在飞快下载。每成功入库一条，就是一次「网络此刻是通的」
    的实证，页面拿它跟探针结论对质。失败不抛：这个标记不该影响采集。
    """
    try:
        from . import agent_ui

        agent_ui.set(last_ok=time.time())
    except Exception:  # noqa: BLE001
        pass


# 出口/网络类错误：重试一两次没意义，原样重试只是把时间烧掉
_NET_SIGNS = ("connection reset", "connectionreset", "connection aborted",
              "err_connection_reset", "econnreset", "max retries exceeded",
              "timed out", "timeout", "proxyerror", "err_proxy", "err_tunnel",
              "getaddrinfo", "connection refused", "ssl", "eof occurred")


def _is_net_error(msg: str) -> bool:
    low = (msg or "").lower()
    return any(s in low for s in _NET_SIGNS)


class Runner:
    MAX_TARGET_RETRIES = 2          # 首次 + 2 次重试
    RETRY_BACKOFF = (20, 60)        # 秒，与风控间隔同量级，别急着立刻重试
    MIN_FREE_GB = 2.0               # 低于这个剩余空间就不再下载
    BEAT_EVERY = 30.0               # 心跳最小间隔，避免频繁写库
    # 连续几个链接都是网络错误 → 判定出口挂了，暂停队列，别拿剩下的账号空跑
    NET_BREAK_AFTER = 3
    NET_PAUSE = 300

    def __init__(self) -> None:
        self.q: "queue.Queue[str]" = queue.Queue()
        self.cancelled: set[str] = set()
        self.current: str | None = None
        self._stop = threading.Event()
        self._last_beat = 0.0
        self._disk_warned = False
        self._net_streak = 0
        self._paused_until = 0.0
        self.started_at = time.time()
        self._thread = threading.Thread(target=self._loop, name="scrape-worker", daemon=True)
        self._dog = threading.Thread(target=self._watch, name="scrape-watchdog", daemon=True)

    # ------------------------------------------------------------ 生命周期
    def start(self) -> None:
        if MODE == "external":
            print("[worker] 外部采集模式：本进程只入队，任务由 agent.py 领取执行", flush=True)
            return
        if not self._thread.is_alive():
            self._thread.start()
        if not self._dog.is_alive():
            self._dog.start()

    def submit(self, job_id: str) -> None:
        if MODE == "external":
            depth = store.queue_depth()
            _log(job_id, f"已入队，等待采集节点领取（排队 {depth['queued']} 个）")
            return
        self.q.put(job_id)

    def run_once(self, job_id: str) -> None:
        """给独立采集进程用：跑一个已经领到手上的任务，不碰内存队列。"""
        self.current = job_id
        try:
            self._run(job_id)
        except Exception:  # noqa: BLE001
            _log(job_id, "任务异常终止：" + traceback.format_exc()[-800:], "error")
            store.update_job(job_id, status="failed", ended_at=store.now())
        finally:
            self.current = None

    def cancel(self, job_id: str) -> None:
        self.cancelled.add(job_id)
        _log(job_id, "收到取消指令，当前目标结束后停止", "warn")

    def stop(self, timeout: float = 25.0) -> bool:
        """服务退出前调用：让当前目标跑完，把进度落盘后再走。"""
        self._stop.set()
        if self.current:
            print(f"[{self.current}] 正在收尾，最多等 {timeout:.0f}s …", flush=True)
        if self._thread.is_alive():
            self._thread.join(timeout)
        return not self._thread.is_alive()

    def request_stop(self) -> None:
        """只置停止标志、不 join —— 给独立采集进程的信号处理用。

        agent.py 里 `_run` 就跑在主线程，join 自己会死锁，
        所以只需要让目标循环在下一个检查点停下。
        """
        self._stop.set()

    def status(self) -> dict[str, Any]:
        paused = max(0, int(self._paused_until - time.time()))
        return {
            "alive": self._thread.is_alive(),
            "current": self.current,
            "queued": self.q.qsize(),
            "stopping": self._stop.is_set(),
            "net_paused_s": paused,
            "uptime_s": int(time.time() - self.started_at),
            "mode": MODE,
            "node_id": settings.node_id,
            "exit": pool.current_label() if MODE == "external" else mask(pool.current()),
            "exits": pool.snapshot()["size"],
        }

    # ------------------------------------------------------------ 主循环
    def _loop(self) -> None:
        while not self._stop.is_set():
            try:
                job_id = self.q.get(timeout=1.0)
            except queue.Empty:
                continue
            self.current = job_id
            try:
                self._run(job_id)
            except Exception:  # noqa: BLE001
                _log(job_id, "任务异常终止：" + traceback.format_exc()[-800:], "error")
                store.update_job(job_id, status="failed", ended_at=store.now())
            finally:
                self.current = None
                self.q.task_done()

    def _watch(self) -> None:
        """看门狗：只负责「让人知道它卡了」，不强行杀线程（杀不干净反而更乱）。"""
        while not self._stop.wait(60):
            try:
                for j in store.stalled_jobs(30):
                    if j["id"] != self.current:
                        continue
                    _log(j["id"], f"心跳已停 {j.get('heartbeat_at') or '—'}，采集可能卡住；"
                                  "可取消后重新提交（已完成的链接不会重抓）", "error")
            except Exception:  # noqa: BLE001
                continue

    # ------------------------------------------------------------ 工具
    def _beat(self, jid: str, force: bool = False) -> None:
        t = time.time()
        if force or t - self._last_beat > self.BEAT_EVERY:
            self._last_beat = t
            store.touch_job(jid)

    def _disk_ok(self) -> bool:
        try:
            free_gb = shutil.disk_usage(str(ROOT)).free / 1073741824
        except OSError:
            return True
        if free_gb < self.MIN_FREE_GB:
            if not self._disk_warned:
                self._disk_warned = True
                print(f"磁盘剩余仅 {free_gb:.1f}GB，暂停视频下载", flush=True)
            return False
        self._disk_warned = False
        return True

    def _fetch(self, t: dict[str, Any], jid: str, videos_n: int, comments_n: int
               ) -> tuple[list[Any], str]:
        """带退避重试的抓取。凭据类错误（SystemExit）不重试，重试也没用。"""
        platform = t["platform"]
        attempt = 0
        last = ""
        while True:
            attempt += 1
            store.retry_target(t["id"])
            self._beat(jid, force=True)
            try:
                if platform == "tiktok":
                    recs = tiktok.fetch(t["url"], t["brand"], videos_n, comments_n)
                else:
                    recs = instagram.fetch(t["url"], t["brand"], comments_n)
                if not recs:
                    raise RuntimeError("未解析到任何作品（可能是空主页或已被限流）")
                pool.report(True)                     # 这个出口通了，清掉它的冷却
                return recs, ""
            except SystemExit as exc:
                return [], str(exc)[:200]
            except Exception as exc:  # noqa: BLE001
                last = str(exc)[:200]
                # 网络类错误只再试一次：底层已经重试过 3 轮，这里再堆只会拖长时间
                budget = 1 + (1 if _is_net_error(last) else self.MAX_TARGET_RETRIES)
                if _is_net_error(last):
                    pool.report(False, last)          # 记一笔，该出口进冷却
                if attempt >= budget or self._stop.is_set() or jid in self.cancelled:
                    return [], last
                backoff = self.RETRY_BACKOFF[min(attempt - 1, len(self.RETRY_BACKOFF) - 1)]
                _log(jid, f"  第 {attempt} 次失败：{last[:100]}；{backoff}s 后重试", "warn")
                if self._stop.wait(backoff):
                    return [], "服务停止，已中断"
                # 重试前先换出口：同一个坏出口重试多少次都是同一个结果
                if _is_net_error(last) and pool.size > 1:
                    old = pool.current_label()
                    new = pool.rotate()
                    if new != old:
                        _log(jid, f"  出口 {old} 异常，切换到 {new} 重试", "warn")

    # ------------------------------------------------------------ 单任务
    def _run(self, job_id: str) -> None:
        job = store.get_job(job_id)
        if not job:
            return
        p = job["params"]
        videos_n = int(p.get("videos", 12))
        comments_n = int(p.get("comments", 20))
        want_media = bool(p.get("download", True))
        want_thumb = bool(p.get("thumbnail", True))

        store.update_job(job_id, status="running", started_at=job.get("started_at") or store.now())
        self._beat(job_id, force=True)

        resumed = int(job.get("resumed") or 0)
        _log(job_id, f"开始采集：整单 {job['total']} 个链接（已完成 {job.get('done') or 0}），"
                     f"主页最多 {videos_n} 条作品，每作品 {comments_n} 条评论，"
                     f"{'下载视频' if want_media else '不下载视频'}"
                     f"；节点 {settings.node_id} · {settings.exits_summary()}"
                     + (f"（第 {resumed} 次续跑）" if resumed else ""))

        done = 0
        ok_targets = 0
        total_videos = 0
        stopped = False
        batch_limit = int(getattr(store, "BATCH", 20) or 20)
        batch_no = 0

        def _batches():
            """分批领链接，领一批跑一批，直到没人再给。

            几千条链接时这样才不会把自己锁成唯一执行者：别的机器随时能领到
            下一批，自己半路挂了也只丢手上这一批，其余人接着跑。
            """
            nonlocal batch_no
            while True:
                b = store.next_targets(job_id, settings.node_id, batch_limit)
                if not b:
                    return
                batch_no += 1
                yield from b

        for idx, t in enumerate(_batches(), 1):
            if job_id in self.cancelled:
                store.set_target(t["id"], "skipped", "任务被取消")
                continue
            if self._stop.is_set():
                stopped = True
                break

            # 熔断：出口整个不通时，先让队列歇一会儿，别把几百个账号空跑一遍
            if self._paused_until and time.time() < self._paused_until:
                wait = self._paused_until - time.time()
                _log(job_id, f"出口网络异常，队列暂停中，约 {int(wait)}s 后继续", "warn")
                if self._stop.wait(wait):
                    stopped = True
                    break
                self._paused_until = 0.0

            brand, platform, url = t["brand"], t["platform"], t["url"]
            self._beat(job_id, force=True)
            # 一个账号从头到尾只走一个出口；池里有多个时才轮着用，把请求摊到不同 IP 上
            exit_label = mask(pool.bind())
            _log(job_id, f"[第{batch_no}批·{idx}] {brand or '未分组'} · {platform}"
                         + (f" · 出口 {exit_label}" if pool.size > 1 else "")
                         + f" · {url}")

            recs, err = self._fetch(t, job_id, videos_n, comments_n)
            if not recs:
                store.set_target(t["id"], "failed", err or "抓取失败")
                _log(job_id, f"  ✗ {err[:160]}", "error")
                if _is_net_error(err):
                    self._net_streak += 1
                    if self._net_streak >= self.NET_BREAK_AFTER:
                        snap = pool.snapshot()
                        if pool.size > 1 and snap["healthy"] > 0:
                            # 还有能用的出口：换一个接着跑，不浪费 5 分钟
                            new = pool.rotate(err)
                            _log(job_id, f"连续 {self.NET_BREAK_AFTER} 个链接网络异常，"
                                         f"已切到出口 {new} 继续", "warn")
                        else:
                            self._paused_until = time.time() + self.NET_PAUSE
                            _log(job_id,
                                 f"连续 {self.NET_BREAK_AFTER} 个链接都是网络错误，且没有可用出口："
                                 f"暂停 {self.NET_PAUSE}s（建议检查代理 / 补充出口 IP）", "error")
                        self._net_streak = 0
                else:
                    self._net_streak = 0
                done += 1
                continue
            self._net_streak = 0

            saved = 0
            for r in recs:
                if job_id in self.cancelled or self._stop.is_set():
                    break
                r.brand = r.brand or brand
                try:
                    vid = store.upsert_video(r, job_id, t["id"])
                    if r.comments:
                        store.replace_comments(vid, r.video_id, r.comments)
                    saved += 1
                    _mark_ok()
                except Exception as exc:  # noqa: BLE001
                    _log(job_id, f"  入库失败 {r.video_id}: {str(exc)[:120]}", "error")
                    continue

                if not want_media or not self._disk_ok():
                    continue
                if not r.video_url and not r.play_count:
                    continue          # 连数据都没抓到，别浪费一次下载
                _log(job_id, f"  ↓ 下载 {r.author or ''} {r.video_id} …")
                try:
                    res = media.grab({
                        "platform": r.platform, "video_id": r.video_id, "author": r.author,
                        "url": r.url, "video_url": r.video_url, "thumb_url": r.thumb_url,
                    }, log=lambda m: _log(job_id, m))
                    store.set_media(vid, path=res["path"], size=res["bytes"],
                                    status=res["status"], error=res.get("error", ""),
                                    video_url=res.get("video_url", ""),
                                    platform=r.platform, video_id=r.video_id)
                    if res["status"] == "ok":
                        _log(job_id, f"    ✓ {res['bytes'] / 1048576:.1f}MB  {res['path']}")
                    else:
                        _log(job_id, f"    ✗ 下载失败：{res.get('error', '')[:160]}", "warn")
                except Exception as exc:  # noqa: BLE001
                    store.set_media(vid, status="failed", error=str(exc)[:300])
                    _log(job_id, f"    ✗ 下载异常：{str(exc)[:160]}", "warn")
                self._beat(job_id)

            if want_thumb:
                # 不下载视频时，至少把封面抓到本地，列表里才有图可看
                for r in recs:
                    if r.thumb_url and not media.thumb_file(r.video_id, r.platform):
                        media.thumb(r.platform, r.video_id, r.thumb_url)
                if getattr(store, "REMOTE", False):
                    # 远端节点：封面落在它自己的盘上，页面看不到，顺手推回服务端
                    try:
                        store.push_thumbs(recs)
                    except Exception as exc:  # noqa: BLE001
                        _log(job_id, f"封面回传失败：{str(exc)[:120]}", "warn")

            # 只抓封面时不算成功目标
            bad = [r for r in recs if not r.play_count and r.error]
            status = "failed" if recs and len(bad) == len(recs) else "done"
            store.set_target(t["id"], status,
                             bad[0].error if status == "failed" and bad else "", saved)
            if status == "done":
                ok_targets += 1
            total_videos += saved
            done += 1
            self._beat(job_id, force=True)

            plays = [r.play_count for r in recs if r.play_count]
            _log(job_id, f"  → {saved} 条作品"
                         + (f"，最高播放 {max(plays):,}" if plays else "，无播放数据"),
                 "info" if status == "done" else "warn")

        cancelled = job_id in self.cancelled
        run_sync = getattr(store, "sync_job_progress", None)
        counts = run_sync(job_id) if callable(run_sync) else {}

        if stopped and not cancelled:
            # 不是失败：本节点停了，但整单可能还有别的机器在跑、也还有没领的链接。
            # 已领未跑的由 agent 退出时 release 回队列（或心跳超时后由看门狗回收）。
            left = int(counts.get("pending", 0)) + int(counts.get("running", 0))
            _log(job_id, f"本节点已停下：本次完成 {done} 个链接、作品 {total_videos} 条；"
                         f"整单仍有 {left} 个待处理，由其他节点或下次启动继续", "warn")
            self.cancelled.discard(job_id)
            return

        if cancelled:
            store.update_job(job_id, status="cancelled", ended_at=store.now())

        total = int(counts.get("total", job.get("total") or 0))
        succeeded = int(counts.get("done", 0))
        tail = "（部分链接失败）" if total and succeeded < total else ""
        _log(job_id, f"本节点结束：本次 {done} 个链接中成功 {ok_targets} 个、作品 {total_videos} 条；"
                     f"整单进度 {succeeded}/{total}{tail}",
             "warn" if ok_targets == 0 and done else "info")

        # 导出与 OSS 备份只在服务端做：远端节点既没有全量数据，也不该有自己的
        # report.xlsx（不然两份文件谁新谁旧说不清）。
        if getattr(store, "REMOTE", False):
            self.cancelled.discard(job_id)
            return

        # 同步刷新 out/report.xlsx（全量，不限于本任务），保证和 CLI 产物一致
        try:
            from socialscrape.export import export

            recs = store.all_records()
            paths = export(recs, store.OUT_DIR)
            _log(job_id, f"已刷新导出：{', '.join(p.name for p in paths.values())}")
        except Exception as exc:  # noqa: BLE001
            _log(job_id, f"导出失败：{str(exc)[:200]}", "warn")

        # 收尾后顺带把新下到的原片备份一份到 OSS；失败不影响任务结果
        if status == "done":
            try:
                from . import backup

                backup.auto_kick()
            except Exception:  # noqa: BLE001
                pass

        self.cancelled.discard(job_id)


runner = Runner()
