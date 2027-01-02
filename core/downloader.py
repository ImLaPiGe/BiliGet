# -*- coding: utf-8 -*-
"""下载任务队列：yt-dlp 子进程 + 实时进度解析 + 并发/暂停/取消/重试。"""
from __future__ import annotations

import json
import os
import re
import subprocess
import sys
import threading
import time
import uuid
from collections import deque
from dataclasses import dataclass, field, asdict
from pathlib import Path

CREATE_NO_WINDOW = 0x08000000 if os.name == "nt" else 0

QUALITIES = {
    "8k":     {"label": "8K",       "height": 4320, "fps": None},
    "4k":     {"label": "4K",       "height": 2160, "fps": None},
    "1080p60": {"label": "1080P60", "height": 1080, "fps": 50},
    "1080p":  {"label": "1080P",    "height": 1080, "fps": None},
    "720p60": {"label": "720P60",   "height": 720,  "fps": 50},
    "720p":   {"label": "720P",     "height": 720,  "fps": None},
    "480p":   {"label": "480P",     "height": 480,  "fps": None},
    "360p":   {"label": "360P",     "height": 360,  "fps": None},
    "best":   {"label": "最高可用",  "height": None, "fps": None},
}

CODECS = {
    "auto": {"label": "自动（不限制编码）", "filter": ""},
    "h264": {"label": "H.264 / AVC（兼容性最好）", "filter": "[vcodec~='^avc']"},
    "h265": {"label": "H.265 / HEVC（体积更小）", "filter": "[vcodec~='^(hev|hvc)']"},
    "av1":  {"label": "AV1（压缩率最高）", "filter": "[vcodec~='^av01']"},
}

STATUS_LABEL = {
    "queued": "排队中", "running": "下载中", "paused": "已暂停",
    "done": "已完成", "failed": "失败", "canceled": "已取消", "skipped": "已存在",
}


def build_format(codec: str, quality: str) -> str:
    q = QUALITIES.get(quality) or QUALITIES["1080p"]
    vf = ""
    if q["height"]:
        vf += f"[height<={q['height']}]"
    if q["fps"]:
        vf += f"[fps>={q['fps']}]"
    cf = (CODECS.get(codec) or CODECS["auto"])["filter"]
    chain: list[str] = []
    if cf:
        chain.append(f"bv{cf}{vf}+ba")
        chain.append(f"bv{cf}+ba")
    chain.append(f"bv{vf}+ba")
    chain.append("bv+ba")
    chain.append("b")
    return "/".join(chain)


@dataclass
class Task:
    id: str
    url: str
    title: str
    sub: str = ""
    bvid: str = ""
    page: int = 0
    duration: int = 0
    cover: str = ""
    status: str = "queued"
    progress: float = 0.0
    speed: float = 0.0
    eta: int = 0
    got: int = 0
    total: int = 0
    filepath: str = ""
    files: list = field(default_factory=list)
    error: str = ""
    added: float = field(default_factory=time.time)
    started: float = 0.0
    finished: float = 0.0
    attempts: int = 0
    playlist: bool = False
    entries: int = 0
    cur_index: int = 0
    # 右键「重新下载」时为 True：绕过跳过已存在/下载存档并强制覆盖旧文件
    force: bool = False
    # 内部进度累加器
    _acc: int = 0
    _cur_total: int = 0
    _last_fid: str = ""
    _stream_frac: float = 0.0
    # 被"低速休息"主动停掉时置位：子进程非 0 退出不算失败，而是重新排队
    _requeued: bool = False

    def public(self) -> dict:
        d = asdict(self)
        for k in ("_acc", "_cur_total", "_last_fid", "_stream_frac", "_requeued", "_proc"):
            d.pop(k, None)
        d["status_label"] = STATUS_LABEL.get(self.status, self.status)
        # options 是动态属性（不在 dataclass 字段里），必须显式带上，否则重启后丢失
        d["options"] = dict(getattr(self, "options", {}) or {})
        return d


class DownloadManager:
    def __init__(self, settings_provider, data_dir: Path, python_exe: str,
                 ffmpeg: str, on_log=None):
        self.settings = settings_provider
        self.data_dir = Path(data_dir)
        self.data_dir.mkdir(parents=True, exist_ok=True)
        self.python = python_exe
        self.ffmpeg = ffmpeg
        self.on_log = on_log

        self.lock = threading.RLock()
        self.cond = threading.Condition(self.lock)
        self.tasks: dict[str, Task] = {}
        self.procs: dict[str, subprocess.Popen] = {}
        # 每个任务当前 proc 所属的运行令牌：旧 worker 收尾时不能误删新进程的句柄
        self._proc_token: dict[str, object] = {}
        self.running = False
        self.active = 0
        self.workers: list[threading.Thread] = []
        self.rev = 0
        self.logs: deque = deque(maxlen=800)
        self._log_seq = 0
        self._save_at = 0.0
        self._save_lock = threading.Lock()
        self._history_lock = threading.Lock()
        self.history: list[dict] = []
        self._load_history()

        # 低速自动暂停
        self._watchdog: threading.Thread | None = None
        self._low_since = 0.0
        self._cooling = False
        self._cooldown_left = 0

    # ---------------- 日志 ----------------
    def log(self, msg: str) -> None:
        with self.lock:
            self._log_seq += 1
            self.logs.append({"seq": self._log_seq, "t": time.time(), "msg": msg})
        if self.on_log:
            try:
                self.on_log(msg)
            except Exception:  # noqa: BLE001
                pass

    def logs_since(self, since: int) -> dict:
        with self.lock:
            items = [x for x in self.logs if x["seq"] > since]
            return {"items": items, "seq": self._log_seq}

    # ---------------- 队列操作 ----------------
    def add(self, items: list[dict], options: dict) -> list[dict]:
        added = []
        with self.lock:
            for it in items:
                t = Task(
                    id=uuid.uuid4().hex[:12],
                    url=it.get("url") or "",
                    title=it.get("title") or it.get("bvid") or "未命名",
                    sub=it.get("sub") or "",
                    bvid=it.get("bvid") or "",
                    page=int(it.get("page") or 0),
                    duration=int(it.get("duration") or 0),
                    cover=it.get("cover") or "",
                    playlist=bool(it.get("playlist", False)),
                    entries=int(it.get("entries") or 0),
                    force=bool(it.get("force", False)),
                )
                t.options = dict(options)  # type: ignore[attr-defined]
                self.tasks[t.id] = t
                added.append(t.public())
            self._bump()
        if added:
            self.log(f"加入队列 {len(added)} 个任务")
            self.start()
        return added

    def start(self) -> None:
        with self.lock:
            if self.running:
                self._ensure_workers()
                self.cond.notify_all()
                return
            self.running = True
            self._ensure_workers()
            self._ensure_watchdog()
            self.cond.notify_all()
        self.log("队列已启动")

    # ---------------- 低速自动暂停 ----------------
    def _ensure_watchdog(self) -> None:
        if self._watchdog and self._watchdog.is_alive():
            return
        self._watchdog = threading.Thread(target=self._watchdog_loop,
                                          daemon=True, name="dl-watchdog")
        self._watchdog.start()

    def _watchdog_loop(self) -> None:
        while True:
            time.sleep(1.0)
            try:
                self._check_low_speed()
            except Exception:  # noqa: BLE001
                pass

    def _total_speed(self) -> float:
        with self.lock:
            return sum(t.speed for t in self.tasks.values() if t.status == "running")

    def _check_low_speed(self) -> None:
        cfg = self.settings()
        if not cfg.get("auto_pause_low_speed"):
            self._low_since = 0.0
            return
        if self._cooling or not self.running:
            self._low_since = 0.0
            return

        with self.lock:
            running = [t for t in self.tasks.values() if t.status == "running"]
            total = sum(t.speed for t in running)
            conc = max(1, int(cfg.get("concurrency") or 3))
        if not running:
            self._low_since = 0.0
            return

        # 刚开始下载时速度还没上来，给 8 秒缓冲
        if not self._low_since:
            with self.lock:
                youngest = max((t.started for t in running), default=0)
            if time.time() - youngest < 8:
                return

        # 剩余任务少于并发数时（快下完了），总速度天然会低，
        # 这时不能再用正常阈值反复触发休息，只有真的卡死（<10 KB/s）才休息。
        if len(running) < conc:
            thr = 10 * 1024
            label = "收尾阶段"
        else:
            thr = float(cfg.get("low_speed_kbps") or 100) * 1024
            label = ""

        dur = float(cfg.get("low_speed_secs") or 20)
        if total < thr:
            if not self._low_since:
                self._low_since = time.time()
            elif time.time() - self._low_since >= dur:
                self._cooldown(total, thr, label)
        else:
            self._low_since = 0.0

    def _cooldown(self, speed: float, threshold: float, label: str = "") -> None:
        """总速度过低：暂停所有任务、休息一会儿、自动恢复。"""
        if self._cooling:
            return
        self._cooling = True
        cfg = self.settings()
        rest = max(5, int(cfg.get("rest_secs") or 30))
        self._low_since = 0.0
        tag = f"{label}，" if label else ""
        self.log(f"网速过低（{tag}{speed / 1024:.0f} KB/s < {threshold / 1024:.0f} KB/s），"
                 f"暂停 {rest} 秒休息…")

        with self.lock:
            targets = [t.id for t in self.tasks.values() if t.status == "running"]
        self.pause()
        for tid in targets:
            self._requeue_running(tid, keep_progress=True)

        # 分段睡眠，期间可被"手动开始"打断
        for left in range(rest, 0, -1):
            self._cooldown_left = left
            time.sleep(1.0)
            if self.running:  # 用户手动点了开始
                break
        self._cooldown_left = 0

        self._cooling = False
        if not self.running:
            self.start()
        self.log("休息结束，恢复下载")
        self._bump()

    def _requeue_running(self, task_id: str, keep_progress: bool = False) -> None:
        """把正在下载的任务停掉并放回队列。

        keep_progress=True：休息结束后原地续传，保留进度显示。
        """
        with self.lock:
            t = self.tasks.get(task_id)
            if not t:
                return
            proc = self.procs.get(task_id)
            if t.status in ("running", "queued"):
                t.status = "queued"
                t._requeued = True
                t.speed = 0.0
                t.eta = 0
                t._acc = 0
                t._cur_total = 0
                t._last_fid = ""
                if not keep_progress:
                    t.progress = 0.0
                    t.got = 0
                    t.total = 0
                    t._stream_frac = 0.0
                # keep_progress=True 时保留 _stream_frac 作为进度下限，
                # 续传后的百分比只增不减，不会回到 0
            self._bump()
        if proc:
            self._kill(proc)

    def pause(self) -> None:
        with self.lock:
            self.running = False
            self.cond.notify_all()
        self.log("队列调度已暂停（进行中的任务会继续完成）")

    def pause_task(self, task_id: str) -> bool:
        """暂停单个任务：排队中的直接改为已暂停，正在下载的终止进程并保留断点。"""
        proc = None
        title = ""
        with self.lock:
            t = self.tasks.get(task_id)
            if not t or t.status not in ("running", "queued"):
                return False
            title = t.title
            was_running = t.status == "running"
            t.status = "paused"
            t.speed = 0.0
            t.eta = 0
            t.finished = 0.0
            if was_running:
                proc = self.procs.get(task_id)
            self._bump()
        if proc:
            self._kill(proc)
        self.log(f"已暂停：{title}")
        return True

    def resume_task(self, task_id: str, autostart: bool = True) -> bool:
        """继续一个已暂停的任务（保留当前进度显示，yt-dlp 从 .part 续传）。"""
        with self.lock:
            t = self.tasks.get(task_id)
            if not t or t.status != "paused":
                return False
            t.status = "queued"
            t.speed = 0.0
            t.eta = 0
            t.finished = 0.0
            t._requeued = False
            self._bump()
        if autostart:
            self.start()
        self.log(f"继续下载：{t.title}")
        return True

    def resume_paused(self) -> int:
        """把所有「已暂停」任务放回排队（供「开始全部」调用）。"""
        n = 0
        with self.lock:
            for t in self.tasks.values():
                if t.status == "paused":
                    t.status = "queued"
                    t.speed = 0.0
                    t.eta = 0
                    t.finished = 0.0
                    t._requeued = False
                    n += 1
            if n:
                self._bump()
        return n

    def pause_and_stop_children(self) -> None:
        """退出程序时调用：暂停队列并终止所有正在运行的 yt-dlp 子进程。

        运行中的任务会被放回 queued（不标记失败/取消），下次启动可继续。
        """
        procs = []
        with self.lock:
            self.running = False
            for tid, t in self.tasks.items():
                if t.status == "running":
                    t.status = "queued"
                    t._requeued = True
                    t.speed = 0.0
                    t.eta = 0
                    proc = self.procs.get(tid)
                    if proc is not None:
                        procs.append(proc)
            self.cond.notify_all()
            self._bump()
        for proc in procs:
            self._kill(proc)

    def cancel(self, task_id: str) -> None:
        with self.lock:
            t = self.tasks.get(task_id)
            if not t:
                return
            proc = self.procs.get(task_id)
            if t.status in ("queued", "running"):
                t.status = "canceled"
                t.finished = time.time()
            self._bump()
        if proc:
            self._kill(proc)
        self.log(f"已取消：{t.title if t else task_id}")

    def retry(self, task_id: str, force: bool = False) -> bool:
        """重新排队一个失败/完成/暂停的任务。运行中的任务必须先取消，不能直接重试，
        否则旧进程还在写同一个文件，新进程又起来会冲突。
        force=True 用于右键「重新下载」：绕过跳过已存在/下载存档并覆盖旧文件。"""
        with self.lock:
            t = self.tasks.get(task_id)
            if not t:
                return False
            if t.status == "running":
                return False
            t.status = "queued"
            t.force = bool(force)
            t.progress = 0.0
            t.error = ""
            t.speed = 0.0
            t.eta = 0
            t.got = 0
            t.total = 0
            t._acc = 0
            t._cur_total = 0
            t._last_fid = ""
            t._stream_frac = 0.0
            t._requeued = False
            t.attempts = 0
            t.started = 0.0
            t.finished = 0.0
            self._bump()
        self.start()
        return True

    def remove(self, task_id: str) -> None:
        proc = None
        with self.lock:
            t = self.tasks.pop(task_id, None)
            if t and t.status in ("running", "queued", "paused"):
                t.status = "canceled"
            if t and t.status == "canceled":
                proc = self.procs.get(task_id)
            self._bump()
        if proc:
            self._kill(proc)

    def clear(self, which: str = "finished") -> int:
        with self.lock:
            if which == "finished":
                drop = [k for k, t in self.tasks.items()
                        if t.status in ("done", "failed", "canceled", "skipped")]
            elif which == "all":
                drop = [k for k, t in self.tasks.items() if t.status != "running"]
            else:
                drop = []
            for k in drop:
                self.tasks.pop(k, None)
            self._bump()
        self.log(f"已清除 {len(drop)} 个任务")
        return len(drop)

    def retry_failed(self) -> int:
        n = 0
        with self.lock:
            for t in self.tasks.values():
                if t.status == "failed":
                    n += 1
        for tid in [k for k, t in list(self.tasks.items()) if t.status == "failed"]:
            self.retry(tid)
        return n

    def move(self, task_id: str, delta: int) -> None:
        with self.lock:
            keys = list(self.tasks.keys())
            if task_id not in keys:
                return
            i = keys.index(task_id)
            j = max(0, min(len(keys) - 1, i + delta))
            if i == j:
                return
            # 重建有序字典
            items = list(self.tasks.items())
            item = items.pop(i)
            items.insert(j, item)
            self.tasks = dict(items)
            self._bump()

    def clear_all_queued(self) -> None:
        with self.lock:
            for k, t in list(self.tasks.items()):
                if t.status == "queued":
                    self.tasks.pop(k, None)
            self._bump()

    # ---------------- 快照 ----------------
    def _bump(self) -> None:
        # RLock 可重入，所以持有锁时调用也没问题；不持有时这里自己加锁，
        # 避免 notify_all 抛 "cannot notify on un-acquired lock"。
        with self.lock:
            self.rev += 1
            self.cond.notify_all()
        self._maybe_save()

    def filter_existing(self, items: list[dict]) -> tuple[list[dict], list[dict]]:
        """剔除队列中已存在的同 (bvid, page) 任务，防止重复下载。

        返回 (可加入的, 已存在的)。
        """
        with self.lock:
            taken: set[tuple[str, int]] = set()
            for t in self.tasks.values():
                taken.add((t.bvid or "", int(t.page or 1)))
        fresh, dup = [], []
        for it in items:
            key = ((it.get("bvid") or "").strip(), int(it.get("page") or 1))
            if key[0] and key in taken:
                dup.append(it)
                continue
            if key[0]:
                taken.add(key)
            fresh.append(it)
        return fresh, dup

    def snapshot_ids(self) -> list[str]:
        """当前所有任务 id（按队列顺序）。"""
        with self.lock:
            return list(self.tasks.keys())

    def snapshot(self) -> dict:
        with self.lock:
            tasks = [t.public() for t in self.tasks.values()]
            counts: dict[str, int] = {}
            for t in self.tasks.values():
                counts[t.status] = counts.get(t.status, 0) + 1
            done = [t for t in self.tasks.values() if t.status in ("done", "skipped")]
            return {
                "rev": self.rev,
                "running": self.running,
                "active": self.active,
                "tasks": tasks,
                "counts": counts,
                "cooling": self._cooling,
                "cooldown_left": self._cooldown_left,
                "stats": {
                    "total": len(tasks),
                    "done": len(done),
                    "failed": counts.get("failed", 0),
                    "queued": counts.get("queued", 0),
                    "running": counts.get("running", 0),
                    "paused": counts.get("paused", 0),
                    "bytes": sum(t.total for t in done),
                    "speed_total": sum(t.speed for t in self.tasks.values()
                                       if t.status == "running"),
                    "got_total": sum(t.got for t in self.tasks.values()
                                     if t.status == "running"),
                },
            }

    # ---------------- 持久化 ----------------
    def _maybe_save(self) -> None:
        now = time.time()
        with self.lock:
            if now - self._save_at < 2.0:
                return
            self._save_at = now
            data = [t.public() for t in self.tasks.values()
                    if t.status in ("queued", "running", "failed", "paused")]
        with self._save_lock:
            p = self.data_dir / "queue.json"
            try:
                tmp = self.data_dir / "queue.json.tmp"
                tmp.write_text(json.dumps(data, ensure_ascii=False, indent=1),
                               encoding="utf-8")
                os.replace(tmp, p)
            except OSError:
                pass

    def load_saved(self) -> int:
        p = self.data_dir / "queue.json"
        if not p.exists():
            return 0
        try:
            rows = json.loads(p.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            return 0
        n = 0
        with self.lock:
            for r in rows:
                t = Task(
                    id=r.get("id") or uuid.uuid4().hex[:12],
                    url=r.get("url", ""), title=r.get("title", ""),
                    sub=r.get("sub", ""), bvid=r.get("bvid", ""),
                    page=int(r.get("page") or 0),
                    duration=int(r.get("duration") or 0),
                    cover=r.get("cover", ""),
                    playlist=bool(r.get("playlist", False)),
                    entries=int(r.get("entries") or 0),
                )
                # 上次运行时正在下载的任务恢复为排队；失败、已暂停保留原状态
                status = r.get("status")
                if status in ("failed", "paused"):
                    t.status = status
                else:
                    t.status = "queued"
                t.force = bool(r.get("force", False))
                t.error = r.get("error") or ""
                try:
                    t.progress = float(r.get("progress") or 0)
                    t.got = int(r.get("got") or 0)
                    t.total = int(r.get("total") or 0)
                    t.attempts = int(r.get("attempts") or 0)
                except (TypeError, ValueError):
                    pass
                t.options = dict(r.get("options") or {})  # type: ignore[attr-defined]
                self.tasks[t.id] = t
                n += 1
        return n

    # ---------------- 下载历史 ----------------
    def _load_history(self) -> None:
        p = self.data_dir / "history.json"
        try:
            if p.exists():
                rows = json.loads(p.read_text(encoding="utf-8"))
                if isinstance(rows, list):
                    self.history = rows
        except (OSError, json.JSONDecodeError):
            self.history = []

    def _record_history(self, task: Task) -> None:
        rec = {
            "title": task.title,
            "bvid": task.bvid,
            "page": task.page,
            "url": task.url,
            "filepath": task.filepath,
            "size": task.total or task.got,
            "finished": task.finished or time.time(),
            "sub": task.sub,
        }
        with self._history_lock:
            self.history.append(rec)
            if len(self.history) > 500:
                self.history = self.history[-500:]
            try:
                tmp = self.data_dir / "history.json.tmp"
                tmp.write_text(json.dumps(self.history, ensure_ascii=False, indent=1),
                               encoding="utf-8")
                os.replace(tmp, self.data_dir / "history.json")
            except OSError:
                pass

    def get_history(self) -> list[dict]:
        with self._history_lock:
            return list(reversed(self.history))

    def clear_history(self) -> None:
        with self._history_lock:
            self.history = []
            try:
                (self.data_dir / "history.json").unlink(missing_ok=True)
            except OSError:
                pass

    # ---------------- 工作线程 ----------------
    def _ensure_workers(self) -> None:
        want = 8
        while len(self.workers) < want:
            idx = len(self.workers) + 1
            th = threading.Thread(target=self._worker, args=(idx,), daemon=True,
                                  name=f"dl-{idx}")
            th.start()
            self.workers.append(th)

    def _concurrency(self) -> int:
        try:
            return max(1, min(8, int(self.settings().get("concurrency") or 3)))
        except Exception:  # noqa: BLE001
            return 3

    def _pick_locked(self) -> Task | None:
        if not self.running or self.active >= self._concurrency():
            return None
        for t in self.tasks.values():
            if t.status == "queued":
                return t
        return None

    def _worker(self, wid: int) -> None:
        while True:
            with self.cond:
                task = self._pick_locked()
                while task is None:
                    self.cond.wait(timeout=1.0)
                    task = self._pick_locked()
                task.status = "running"
                task.started = time.time()
                task.attempts += 1
                self.active += 1
                self._bump()
            token = object()
            try:
                self._run(task, token)
            except Exception as exc:  # noqa: BLE001
                with self.lock:
                    if task.status != "paused":
                        task.status = "failed"
                        task.error = f"内部错误：{exc}"
                        task.finished = time.time()
                    self._bump()
            finally:
                with self.lock:
                    self.active = max(0, self.active - 1)
                    # 只清理本次运行注册的进程句柄，避免旧 worker 误删重试后的新进程
                    if self._proc_token.get(task.id) is token:
                        self._proc_token.pop(task.id, None)
                        self.procs.pop(task.id, None)
                    self._bump()

    # ---------------- 执行单个任务 ----------------
    def _run(self, task: Task, token: object = None) -> None:
        cfg = dict(self.settings())
        cfg.update(getattr(task, "options", {}) or {})
        outdir = Path(cfg.get("download_dir") or ".")
        if task.sub:
            outdir = outdir / _sanitize(task.sub)
        outdir.mkdir(parents=True, exist_ok=True)

        # 清理本任务这个分P 残留的中间碎片（只动自己的，不碰其他分P）
        if task.bvid:
            _cleanup_fragments(outdir, task.bvid, task.page)

        if cfg.get("skip_existing", True) and task.bvid and not task.playlist and not task.force:
            found = _find_existing(outdir, task.bvid, task.page)
            if not found:
                # 目录结构可能变过（例如之前直接下在主目录、现在按合集分子目录），
                # 所以顺带查一下上级目录，避免"明明下过却又要重下"
                parent_dir = outdir.parent
                if parent_dir != outdir and parent_dir.is_dir():
                    found = _find_existing(parent_dir, task.bvid, task.page)
            if found:
                with self.lock:
                    task.status = "skipped"
                    task.filepath = str(found)
                    task.progress = 1.0
                    task.finished = time.time()
                    self._bump()
                self.log(f"已存在，跳过：{task.title}")
                return

        cmd = self._build_cmd(task, cfg, outdir)
        self.log(f"开始：{task.title} → {outdir}")
        env = dict(os.environ, PYTHONIOENCODING="utf-8", PYTHONUTF8="1")
        proc = subprocess.Popen(
            cmd, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
            text=True, encoding="utf-8", errors="replace", bufsize=1,
            env=env, creationflags=CREATE_NO_WINDOW,
        )
        # 注册进程前先复核任务状态：在 Popen 完成前用户可能已经取消/删除任务，
        # 或者低速冷却已经把它放回队列。此时不能让进程继续跑，必须立即终止。
        with self.lock:
            abort = (bool(task._requeued)
                     or task.status in ("canceled", "paused")
                     or task.id not in self.tasks)
            if not abort:
                self.procs[task.id] = proc
                if token is not None:
                    self._proc_token[task.id] = token
        if abort:
            if task._requeued:
                task._requeued = False
            self._kill(proc)
            try:
                proc.stdout and proc.stdout.close()
            except Exception:  # noqa: BLE001
                pass
            return

        tail: deque[str] = deque(maxlen=12)
        try:
            assert proc.stdout is not None
            for raw in proc.stdout:
                line = raw.rstrip("\r\n")
                if not line:
                    continue
                if line.startswith("__P__|"):
                    self._on_progress(task, line)
                elif line.startswith("__F__|"):
                    path = line[6:].strip()
                    with self.lock:
                        task.filepath = path
                        if path and path not in task.files:
                            task.files.append(path)
                        self._bump()
                elif line.startswith("__T__|"):
                    parts = line[6:].split("|", 3)
                    with self.lock:
                        try:
                            task.cur_index = int(parts[0])
                        except (ValueError, IndexError):
                            task.cur_index = 0
                        try:
                            n = int(parts[1])
                            if n > 0:
                                task.entries = n
                        except (ValueError, IndexError):
                            pass
                        task._acc = 0
                        task._cur_total = 0
                        task._last_fid = ""
                        task._stream_frac = 0.0
                        self._bump()
                else:
                    tail.append(line)
                    if "ERROR" in line or "error" in line:
                        self.log(f"[{task.title[:24]}] {line[:200]}")
            rc = proc.wait()
        finally:
            try:
                proc.stdout and proc.stdout.close()
            except Exception:  # noqa: BLE001
                pass

        with self.lock:
            # 被"低速休息"主动停掉的，已经放回队列了，不算失败也不算取消
            if task._requeued:
                task._requeued = False
                return
            canceled = task.status == "canceled" or task.id not in self.tasks
            paused = task.status == "paused"
            if paused:
                task.speed = 0.0
                task.eta = 0
        if canceled or paused:
            return
        if rc == 0:
            # 校验：真的落盘了才算完成（归档跳过时会返回 0 但没文件）
            real_file = task.filepath
            if real_file:
                try:
                    ok_file = (Path(real_file).exists()
                               and Path(real_file).stat().st_size > 0
                               and not _is_fragment(Path(real_file).name))
                except OSError:
                    ok_file = False
                if not ok_file:
                    real_file = ""
            if not real_file and task.bvid:
                found = _find_existing(outdir, task.bvid, task.page)
                if found:
                    real_file = str(found)
            if not real_file:
                low = "\n".join(tail).lower()
                if ("already been downloaded" in low
                        or "has already been recorded" in low):
                    err = ("归档记录显示已下载过，但目标目录里找不到文件。"
                           "（可关闭「记录下载存档」，或换目录后重试）")
                else:
                    err = "下载进程正常退出，但没有找到输出文件"
                with self.lock:
                    task.status = "failed"
                    task.error = err
                    task.finished = time.time()
                    self._bump()
                self.log(f"失败：{task.title} :: {err}")
                return
            with self.lock:
                task.filepath = real_file
                task.status = "done"
                task.progress = 1.0
                task.speed = 0.0
                task.eta = 0
                task.finished = time.time()
                self._bump()
            self._record_history(task)
            self.log(f"完成：{task.title}")
        else:
            err = " | ".join(list(tail)[-4:])[:600] or f"退出码 {rc}"
            low = err.lower()
            if "already been downloaded" in low or "has already been recorded" in low:
                with self.lock:
                    task.status = "skipped"
                    task.progress = 1.0
                    task.finished = time.time()
                    self._bump()
                self.log(f"已存在，跳过：{task.title}")
                return
            with self.lock:
                task.status = "failed"
                task.error = err
                task.finished = time.time()
                self._bump()
            self.log(f"失败：{task.title} :: {err[:200]}")

    def _on_progress(self, task: Task, line: str) -> None:
        parts = line.split("|")
        if len(parts) < 7:
            return

        def num(x):
            try:
                v = float(x)
                return v if v > 0 else 0
            except (TypeError, ValueError):
                return 0

        got = int(num(parts[1]))
        tot = int(num(parts[2])) or int(num(parts[3]))
        speed = num(parts[4])
        eta = int(num(parts[5]))
        fid = parts[6].strip()

        with self.lock:
            if task._last_fid and fid != task._last_fid:
                task._acc += task._cur_total
                task._cur_total = 0
            task._last_fid = fid
            if tot:
                task._cur_total = tot
            # 分母：已完成的流 + 当前流。切换流时旧流按"已完成"计入。
            denom = task._acc + (task._cur_total or 0)
            frac = 0.0
            if denom > 0:
                frac = min(1.0, (task._acc + got) / denom)
            # 进度只增不减：音视频分两条流下载时，切换会让"当前总大小"变小，
            # 直接按字节算会出现百分比回退，观感很差。
            if frac > task._stream_frac:
                task._stream_frac = frac
            frac = task._stream_frac
            if task.entries and task.cur_index:
                task.progress = min(0.999, (task.cur_index - 1) / task.entries
                                    + frac / task.entries)
            else:
                task.progress = frac
            # 已下载量也只增不减，避免显示倒退
            task.got = max(task.got, task._acc + got)
            task.total = max(denom, task.got)
            task.speed = speed
            task.eta = eta
            self._bump()

    # ---------------- 命令行 ----------------
    def _ytdlp_prefix(self) -> list[str]:
        """构造启动 yt-dlp 的命令前缀。

        源码运行时是 `python -m yt_dlp`；PyInstaller 冻结后 sys.executable 是
        程序自身，必须走隐藏入口 `--run-ytdlp`（由 bili_gui.py 转发给 yt_dlp）。
        """
        if getattr(sys, "frozen", False):
            return [self.python, "--run-ytdlp"]
        return [self.python, "-m", "yt_dlp"]

    def _build_cmd(self, task: Task, cfg: dict, outdir: Path) -> list[str]:
        audio_only = bool(cfg.get("audio_only"))
        if audio_only:
            fmt = "ba[ext=m4a]/ba/b"
        else:
            fmt = build_format(cfg.get("codec") or "auto", cfg.get("quality") or "1080p")
        name_tpl = cfg.get("filename_template") or "%(title).80B [%(id)s]"
        cmd = [
            *self._ytdlp_prefix(),
            "--ignore-config", "--no-warnings", "--no-color", "--newline",
            "--progress", "--windows-filenames", "--trim-filenames", "160",
            "--progress-template",
            "download:__P__|%(progress.downloaded_bytes)s|%(progress.total_bytes)s"
            "|%(progress.total_bytes_estimate)s|%(progress.speed)s|%(progress.eta)s"
            "|%(info.format_id)s",
            "--print", "after_move:__F__|%(filepath)s",
            "--print", "before_dl:__T__|%(playlist_index)s|%(n_entries)s|%(title)s",
            "--format", fmt,
            "--retries", str(cfg.get("retries") or 10),
            "--fragment-retries", "10",
            "--retry-sleep", "exp=1:20",
            "--socket-timeout", "30",
            "--concurrent-fragments", "4",
            # 用 .part 临时文件而不是直接写目标文件：
            # 被"低速休息"打断时能真正断点续传，避免 HTTP 416（Range 越界）
            "--no-mtime",
            "-P", f"home:{outdir}",
            "-o", name_tpl + ".%(ext)s",
        ]
        if self.ffmpeg:
            cmd += ["--ffmpeg-location", self.ffmpeg]
        if audio_only:
            afmt = (cfg.get("audio_format") or "m4a").lower()
            if afmt not in ("m4a", "mp3"):
                afmt = "m4a"
            cmd += ["-x", "--audio-format", afmt, "--audio-quality", "0"]
        else:
            cmd += ["--merge-output-format", "mp4"]
        if task.force:
            # 强制重新下载：必须覆盖旧成品文件，且不能命中下载存档
            cmd.append("--force-overwrites")
        if not task.playlist:
            cmd.append("--no-playlist")
        if cfg.get("archive") and not task.force:
            # 归档按下载目录隔离：否则换了目录后，yt-dlp 会因为"已记录"直接跳过，
            # 任务显示完成但目标位置根本没有文件。
            archive_dir = Path(cfg.get("download_dir") or self.data_dir)
            try:
                archive_dir.mkdir(parents=True, exist_ok=True)
                archive_path = archive_dir / ".biliget-archive.txt"
            except OSError:
                archive_path = self.data_dir / "archive.txt"
            cmd += ["--download-archive", str(archive_path)]
        cookie = cfg.get("cookie_path")
        if cookie:
            cmd += ["--cookies", str(cookie)]
        if cfg.get("embed_subs"):
            cmd += ["--write-subs", "--sub-langs", "all,-live_chat", "--embed-subs"]
        if cfg.get("embed_thumb"):
            cmd += ["--write-thumbnail", "--embed-thumbnail", "--convert-thumbnails", "jpg"]
        if cfg.get("add_metadata"):
            cmd += ["--embed-metadata"]
        cmd += ["--", task.url]
        return cmd

    def _kill(self, proc: subprocess.Popen) -> None:
        try:
            if os.name == "nt":
                subprocess.run(["taskkill", "/F", "/T", "/PID", str(proc.pid)],
                               capture_output=True, creationflags=CREATE_NO_WINDOW)
            else:
                proc.kill()
        except Exception:  # noqa: BLE001
            try:
                proc.kill()
            except Exception:  # noqa: BLE001
                pass


def _sanitize(name: str, limit: int = 86) -> str:
    name = re.sub(r'[<>:"/\\|?*\x00-\x1f]', "_", name or "")
    name = re.sub(r"\s+", " ", name).strip(" .")
    if len(name) > limit:
        name = name[:limit].rstrip(" .")
    return name or "untitled"


def _cleanup_fragments(outdir: Path, bvid: str, page: int = 0) -> int:
    """删除**本任务这个分P**残留的 yt-dlp 中间碎片。

    重要：以前按 bvid 匹配，会把同一个视频其他分P的碎片一起删掉。
    多P 并发下载时，p6 正在用 [BVxxx_p6].f30016.mp4，p7 启动清理就把它删了，
    yt-dlp 随后报 "WinError 2 系统找不到指定的文件"。
    所以这里必须精确到分P，且只删当前任务自己的。
    """
    if not bvid:
        return 0
    page = int(page or 0)
    if page > 0:
        # 精确到分P：只匹配 [BVxxx_pN]；第 1 集同时兼容单P/多P命名 [BVxxx]
        if page == 1:
            tag_re = re.compile(rf"\[{re.escape(bvid)}(?:_p1)?\]")
        else:
            tag_re = re.compile(rf"\[{re.escape(bvid)}_p{page}\]")
    else:
        # 不知道分P：保守起见只清 [BVxxx]（单P）的碎片，不碰 _pN
        tag_re = re.compile(rf"\[{re.escape(bvid)}\]")

    n = 0
    for cand in outdir.iterdir():
        try:
            if not cand.is_file():
                continue
            name = cand.name
            if not tag_re.search(name):
                continue
            if not _is_fragment(name):
                continue
            # 再稳一点：只删超过 20 秒没被改动的（避免误删正在写入的）
            try:
                if time.time() - cand.stat().st_mtime < 20:
                    continue
            except OSError:
                continue
            cand.unlink()
            n += 1
        except OSError:
            continue
    return n


def _is_fragment(name: str) -> bool:
    """yt-dlp 的中间文件：<标题> [BVxxx].f30016.mp4 或 .f30080.m4a 等。

    这类文件只是单独的视频/音频流，还没合并成成品，绝不能算"已下载"。
    .part / .ytdl 这类下载中的临时文件同理。
    """
    if name.endswith((".part", ".ytdl", ".tmp")):
        return True
    return bool(re.search(r"\]\.f\d+\.(mp4|mkv|webm|m4a|flv)$", name, re.I))


def _find_existing(outdir: Path, bvid: str, page: int = 0) -> Path | None:
    """查找该视频（指定分P）是否已完整下载。

    匹配规则（必须同时满足）：
      · 文件名里带 [BVxxx] 或 [BVxxx_pN]（精确到分P，不能拿 p1 当 p2 已下载）
      · 不是 yt-dlp 的中间碎片（.fNNNN.mp4）
      · 文件大小 > 0（排除空文件）
      · 排除临时文件（.part / .ytdl / .tmp）
    """
    if not outdir.is_dir():
        return None

    page = int(page or 0)

    exts = {".mp4", ".mkv", ".flv", ".webm", ".m4a", ".mp3"}
    for cand in outdir.iterdir():
        try:
            if not cand.is_file():
                continue
            if cand.suffix.lower() not in exts:
                continue
            if _is_fragment(cand.name):
                continue
            if cand.suffix.lower() in (".part", ".ytdl", ".tmp"):
                continue
            if cand.stat().st_size <= 0:
                continue
        except OSError:
            continue

        name = cand.name
        if page > 0:
            # 明确知道是第几P：必须精确命中该P
            if f"[{bvid}_p{page}]" in name:
                return cand
            # 单P视频（非多P）yt-dlp 不加 _p 后缀，允许 page==1 时匹配 [BVxxx]
            if page == 1 and f"[{bvid}]" in name:
                return cand
        else:
            # 不知道分P（合集/收藏夹条目没页码）：只认单P成品 [BVxxx] 或第一集 [BVxxx_p1]，
            # 不能因为任意一集（比如只下过 p5）就判定整条视频已经下过
            if (f"[{bvid}]" in name
                    or f"[{bvid}_p1]" in name):
                return cand
    return None
