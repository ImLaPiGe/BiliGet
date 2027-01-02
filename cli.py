# -*- coding: utf-8 -*-
"""BiliGet 命令行入口（面向 AI / 脚本的可调用 CLI）。

设计目标：
- 不依赖 PySide6，可在无界面环境运行；
- 所有命令都支持 `--json`，stdout 只输出一份 JSON（进度/日志走 stderr）；
- 解析复用 core.bili_api，下载复用 core.downloader 的队列与 yt-dlp 参数构造；
- 默认读取 GUI 保存的设置与 cookies，也允许全部通过参数覆盖；
- CLI 使用临时数据目录，不读写 GUI 的 queue.json/history.json，避免互相干扰。
"""
from __future__ import annotations

import argparse
import contextlib
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import time
from pathlib import Path

HERE = Path(__file__).resolve().parent
if str(HERE) not in sys.path:
    sys.path.insert(0, str(HERE))

from core import downloader as dl  # noqa: E402
from core.bili_api import BiliClient, BiliError, resolve_many  # noqa: E402

VERSION = "1.3.0"
DEFAULT_TEMPLATE = "%(title).80B [%(id)s]"
CREATE_NO_WINDOW = 0x08000000 if os.name == "nt" else 0

_JSON_MODE = False
_COMMAND_HINT: str | None = None


class CliError(Exception):
    def __init__(self, message: str, code: str = "error"):
        super().__init__(message)
        self.code = code


class UsageError(CliError):
    def __init__(self, message: str):
        super().__init__(message, code="invalid_arguments")


# ---------------------------------------------------------------- 基础路径 / IO
def _here() -> Path:
    if getattr(sys, "frozen", False):
        return Path(sys.executable).resolve().parent
    return Path(__file__).resolve().parent


def _data_dir() -> Path:
    if getattr(sys, "frozen", False):
        return Path(os.environ.get("LOCALAPPDATA") or Path.home()) / "BiliGet"
    return _here() / "data"


def _cookie_dir() -> Path:
    return _data_dir() / "cookies"


def _configure_stdio() -> None:
    """Windows 下强制 UTF-8，避免中文标题在管道里乱码。"""
    for stream in (sys.stdout, sys.stderr):
        if stream is None:
            continue
        try:
            stream.reconfigure(encoding="utf-8", errors="replace")  # type: ignore[union-attr]
        except Exception:  # noqa: BLE001
            pass


def _write(text: str, stream=None) -> None:
    target = sys.stdout if stream is None else stream
    if target is None:
        return
    try:
        target.write(text)
        target.flush()
    except Exception:  # noqa: BLE001
        pass


def _emit_json(payload: dict) -> None:
    _write(json.dumps(payload, ensure_ascii=False, indent=2) + "\n")


def _ok_envelope(command: str, data) -> dict:
    return {"ok": True, "command": command, "version": VERSION, "data": data}


def _err_envelope(command: str | None, message: str, exc_type: str = "CliError",
                  code: str = "error") -> dict:
    return {
        "ok": False,
        "command": command,
        "version": VERSION,
        "error": {"type": exc_type, "code": code, "message": message},
    }


def _fail(message: str, command: str | None, exc_type: str = "CliError",
          code: str = "error") -> None:
    if _JSON_MODE:
        _emit_json(_err_envelope(command, message, exc_type=exc_type, code=code))
    else:
        _write(f"错误：{message}\n", sys.stderr)


def _default_dir() -> str:
    for cand in (_here() / "downloads", Path.home() / "Downloads" / "bilibili",
                 Path.home() / "bilibili"):
        try:
            cand.mkdir(parents=True, exist_ok=True)
            probe = cand / f".biliget_probe_{os.getpid()}"
            probe.write_text("1", encoding="utf-8")
            probe.unlink(missing_ok=True)
            return str(cand)
        except OSError:
            continue
    return str(_here() / "downloads")


def _default_settings() -> dict:
    return {
        "download_dir": _default_dir(),
        "codec": "h264",
        "quality": "1080p",
        "cookie": "",
        "concurrency": 3,
        "filename_template": DEFAULT_TEMPLATE,
        "archive": True,
        "skip_existing": True,
        "embed_subs": False,
        "embed_thumb": False,
        "add_metadata": True,
        "audio_only": False,
        "audio_format": "m4a",
        "playlist_all": False,
        "auto_pause_low_speed": False,
        "low_speed_kbps": 100,
        "low_speed_secs": 20,
        "rest_secs": 30,
    }


def _load_settings() -> dict:
    cfg = _default_settings()
    f = _data_dir() / "settings.json"
    if f.is_file():
        try:
            loaded = json.loads(f.read_text(encoding="utf-8"))
            if isinstance(loaded, dict):
                cfg.update(loaded)
        except (OSError, ValueError):
            pass
    return cfg


# ---------------------------------------------------------------- cookies / 环境
def _list_cookies() -> list[dict]:
    out: list[dict] = []
    legacy = _here() / "cookies.txt"
    try:
        if legacy.is_file() and legacy.stat().st_size > 0:
            out.append({
                "name": "默认 cookies.txt",
                "path": str(legacy),
                "builtin": True,
                "size": legacy.stat().st_size,
            })
    except OSError:
        pass
    cdir = _cookie_dir()
    if cdir.is_dir():
        for p in sorted(cdir.glob("*.txt")):
            try:
                if not p.is_file():
                    continue
                out.append({
                    "name": p.stem,
                    "path": str(p),
                    "builtin": False,
                    "size": p.stat().st_size,
                })
            except OSError:
                continue
    return out


def _resolve_cookie_argument(cookie_arg: str | None, settings: dict) -> Path | None:
    """返回 cookies 文件路径；'none' 明确不用，空值沿用 GUI 默认规则（有则用第一个）。"""
    name = cookie_arg
    if name is None or name == "":
        name = str(settings.get("cookie") or "")
        if not name:
            entries = _list_cookies()
            return Path(entries[0]["path"]) if entries else None
    if name.lower() in ("none", "__none__"):
        return None
    # 允许直接传 cookies.txt 路径
    p = Path(name).expanduser()
    if p.is_file():
        return p
    for c in _list_cookies():
        if c["name"] == name:
            return Path(c["path"])
    names = "、".join(c["name"] for c in _list_cookies()) or "无"
    raise CliError(f"找不到 cookies：{name}（可用：{names}；或 --cookie none 不使用）",
                   code="cookie_not_found")


def _find_ffmpeg() -> str:
    meipass = getattr(sys, "_MEIPASS", "")
    if meipass:
        for p in (Path(meipass) / "ffmpeg.exe", Path(meipass) / "bin" / "ffmpeg.exe"):
            if p.exists():
                return str(p)
    found = shutil.which("ffmpeg")
    if found:
        return found
    here = _here()
    cands = [
        here / "ffmpeg.exe", here / "bin" / "ffmpeg.exe",
        Path(r"C:\ProgramData\chocolatey\bin\ffmpeg.exe"),
        Path(r"C:\ffmpeg\bin\ffmpeg.exe"),
    ]
    for p in cands:
        if p.exists():
            return str(p)
    return ""


def _find_ffprobe(ffmpeg: str = "") -> str:
    meipass = getattr(sys, "_MEIPASS", "")
    cands: list[Path] = []
    if meipass:
        cands += [Path(meipass) / "ffprobe.exe", Path(meipass) / "bin" / "ffprobe.exe"]
    if ffmpeg:
        fp = Path(ffmpeg).with_name("ffprobe.exe")
        cands.append(fp)
    found = shutil.which("ffprobe")
    if found:
        return found
    here = _here()
    cands += [
        here / "ffprobe.exe", here / "bin" / "ffprobe.exe",
        Path(r"C:\ProgramData\chocolatey\bin\ffprobe.exe"),
        Path(r"C:\ffmpeg\bin\ffprobe.exe"),
    ]
    for p in cands:
        try:
            if p.is_file():
                return str(p)
        except OSError:
            continue
    return ""


def _tool_version(exe: str) -> str:
    if not exe:
        return ""
    try:
        r = subprocess.run(
            [exe, "-version"], stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
            text=True, encoding="utf-8", errors="replace", timeout=10,
            creationflags=CREATE_NO_WINDOW,
        )
        for line in (r.stdout or "").splitlines():
            if line.strip():
                return line.strip()
    except Exception:  # noqa: BLE001
        pass
    return ""


def _ytdlp_version() -> str:
    try:
        import yt_dlp  # noqa: PLC0415
        ver = getattr(yt_dlp, "version", None)
        return str(getattr(ver, "__version__", "") or "")
    except Exception:  # noqa: BLE001
        return ""


# ---------------------------------------------------------------- 解析结果整理
def _sanitize_dir(name: str) -> str:
    name = re.sub(r'[<>:"/\\|?*\x00-\x1f]', "_", (name or "").strip())
    name = re.sub(r"\s+", " ", name).strip(" .")
    if len(name) > 80:
        name = name[:80].rstrip(" .")
    return name


def _normalize_items(meta: dict) -> list[dict]:
    out: list[dict] = []
    for it in meta.get("items") or []:
        row = dict(it)
        bvid = row.get("bvid") or ""
        if bvid and not row.get("url"):
            page = row.get("page")
            row["url"] = (f"https://www.bilibili.com/video/{bvid}?p={page}"
                          if page else f"https://www.bilibili.com/video/{bvid}")
        out.append(row)
    return out


def _select_items(meta: dict, bvid_filter: list[str] | None = None,
                  limit: int | None = None) -> tuple[list[dict], int]:
    """从解析结果里筛出可下载条目，返回 (items, 被跳过的不可用条目数)。"""
    items = meta.get("items") or []
    if meta.get("kind") == "favlist-list":
        raise CliError(
            "这是收藏夹列表链接，不能直接下载视频；请改用具体收藏夹链接（带 fid）",
            code="not_downloadable")
    if limit is not None and limit < 1:
        raise UsageError("--limit 必须是正整数")
    valid = [it for it in items if it.get("valid", True) and it.get("bvid")]
    invalid_skipped = len(items) - len(valid)
    if bvid_filter:
        wanted: set[str] = set()
        for raw in bvid_filter:
            for part in re.split(r"[\s,，;；]+", raw or ""):
                if part.strip():
                    wanted.add(part.strip().lower())
        valid = [it for it in valid if (it.get("bvid") or "").lower() in wanted]
    if limit is not None:
        valid = valid[:limit]
    return valid, invalid_skipped


def _sub_for(it: dict, picked: list[dict], meta: dict) -> str:
    """与 GUI 的 MainWindow._sub_for 保持一致，避免同一视频落到不同目录。"""
    kind = meta.get("kind")
    if kind in ("favlist", "season", "series", "space"):
        return _sanitize_dir(meta.get("title") or "")
    if kind == "multi":
        sources = {(x.get("source") or "").strip() for x in picked}
        sources.discard("")
        if len(sources) == 1:
            name = next(iter(sources))
            if name:
                return _sanitize_dir(name)
        return _sanitize_dir("批量下载")
    if kind == "video":
        pages = (meta.get("extra") or {}).get("pages") or 0
        if pages > 1:
            return _sanitize_dir(meta.get("title") or "")
    return ""


def _build_task_items(meta: dict, picked: list[dict], all_pages: bool,
                      force: bool = False) -> list[dict]:
    """把解析条目转成 DownloadManager.add 需要的任务描述（与 GUI on_add 同口径）。"""
    tasks: list[dict] = []
    seen_bvid: set[str] = set()
    for it in picked:
        bvid = it.get("bvid") or ""
        sub = _sub_for(it, picked, meta)
        if all_pages:
            if not bvid or bvid in seen_bvid:
                continue
            seen_bvid.add(bvid)
            title = it.get("title") or bvid
            if meta.get("kind") == "video" and (meta.get("extra") or {}).get("pages", 0) > 1:
                title = meta.get("title") or title
            tasks.append({
                "url": f"https://www.bilibili.com/video/{bvid}",
                "title": title,
                "sub": sub,
                "bvid": bvid,
                "page": 0,
                "duration": int(it.get("duration") or 0),
                "playlist": True,
                "force": bool(force),
            })
        else:
            page = int(it.get("page") or 0)
            url = it.get("url") or ""
            if bvid:
                url = (f"https://www.bilibili.com/video/{bvid}?p={page}"
                       if page else f"https://www.bilibili.com/video/{bvid}")
            if not url:
                continue
            tasks.append({
                "url": url,
                "title": it.get("title") or bvid or "未命名",
                "sub": sub,
                "bvid": bvid,
                "page": page,
                "duration": int(it.get("duration") or 0),
                "playlist": False,
                "force": bool(force),
            })
    return tasks


def _ensure_writable_dir(path: str) -> Path:
    p = Path(path).expanduser()
    try:
        p.mkdir(parents=True, exist_ok=True)
        probe = p / f".biliget_cli_{os.getpid()}.tmp"
        probe.write_text("1", encoding="utf-8")
        probe.unlink(missing_ok=True)
    except OSError as exc:
        raise CliError(f"保存目录不可写：{p}（{exc}）", code="dir_not_writable") from exc
    try:
        return p.resolve()
    except OSError:
        return p


def _fmt_dur(sec) -> str:
    try:
        s = max(0, int(float(sec or 0)))
    except (TypeError, ValueError):
        s = 0
    h, m, x = s // 3600, (s % 3600) // 60, s % 60
    return f"{h}:{m:02d}:{x:02d}" if h else f"{m}:{x:02d}"


def _format_size(n) -> str:
    try:
        v = float(n or 0)
    except (TypeError, ValueError):
        v = 0.0
    if v <= 0:
        return "-"
    for unit in ("B", "KB", "MB", "GB", "TB"):
        if v < 1024:
            return f"{v:.0f} {unit}" if unit == "B" else f"{v:.1f} {unit}"
        v /= 1024
    return f"{v:.1f} PB"


# ---------------------------------------------------------------- 各子命令
def _cmd_env(args, json_mode: bool) -> int:
    settings = _load_settings()
    ffmpeg = _find_ffmpeg()
    ffprobe = _find_ffprobe(ffmpeg)
    cookies = _list_cookies()
    data = {
        "version": VERSION,
        "frozen": bool(getattr(sys, "frozen", False)),
        "python": sys.version.split()[0],
        "executable": sys.executable,
        "here": str(_here()),
        "data_dir": str(_data_dir()),
        "settings_file": str(_data_dir() / "settings.json"),
        "download_dir": str(settings.get("download_dir") or ""),
        "cookie_dir": str(_cookie_dir()),
        "cookies": [{"name": c["name"], "path": c["path"], "builtin": c["builtin"]} for c in cookies],
        "ffmpeg": {"found": bool(ffmpeg), "path": ffmpeg, "version": _tool_version(ffmpeg)},
        "ffprobe": {"found": bool(ffprobe), "path": ffprobe, "version": _tool_version(ffprobe)},
        "yt_dlp": _ytdlp_version(),
    }
    if json_mode:
        _emit_json(_ok_envelope("env", data))
    else:
        _write(f"BiliGet {VERSION} ({'冻结版' if data['frozen'] else '源码版'})\n")
        _write(f"数据目录：{data['data_dir']}\n")
        _write(f"默认下载目录：{data['download_dir']}\n")
        _write(f"FFmpeg：{ffmpeg or '未找到'}\n")
        _write(f"FFprobe：{ffprobe or '未找到'}\n")
        _write(f"yt-dlp：{data['yt_dlp'] or '未知'}\n")
        _write(f"Cookies：{len(cookies)} 个\n")
    return 0


def _cmd_resolve(args, json_mode: bool) -> int:
    settings = _load_settings()
    raw = "\n".join(args.links or [])
    cookie_path = _resolve_cookie_argument(args.cookie, settings)
    client = BiliClient(cookie_path)
    try:
        result = resolve_many(raw, client)
    except BiliError:
        raise
    result = dict(result)
    result["items"] = _normalize_items(result)
    result["count"] = len(result["items"])
    result["cookie_used"] = str(cookie_path) if cookie_path else None
    if json_mode:
        _emit_json(_ok_envelope("resolve", result))
        return 0

    _write(f"类型：{result.get('kind')}　标题：{result.get('title') or ''}　共 {result.get('count', 0)} 条\n")
    if result.get("kind") == "favlist-list":
        for f in result.get("items") or []:
            vis = "公开" if f.get("public") else "私密"
            _write(f"  [{f.get('media_id')}] {f.get('title') or ''}（{f.get('count', 0)} 个视频，{vis}）\n")
        return 0
    for i, it in enumerate(result.get("items") or [], 1):
        page = it.get("page")
        p_txt = f" P{page}" if page else ""
        dur = _fmt_dur(it.get("duration"))
        upper = f" — {it.get('upper')}" if it.get("upper") else ""
        valid = "" if it.get("valid", True) else " [不可用]"
        _write(f"  {i:>3}. {it.get('bvid') or ''}{p_txt} [{dur}] {it.get('title') or ''}{upper}{valid}\n")
    for err in result.get("errors") or []:
        _write(f"  警告：{err}\n")
    return 0


def _cmd_download(args, json_mode: bool) -> int:
    settings = _load_settings()
    quality = args.quality or str(settings.get("quality") or "1080p")
    codec = args.codec or str(settings.get("codec") or "h264")
    if quality not in dl.QUALITIES:
        raise UsageError(f"不支持的清晰度：{quality}")
    if codec not in dl.CODECS:
        raise UsageError(f"不支持的编码：{codec}")

    def pick(arg_val, key: str, default):
        return default if arg_val is None else arg_val

    skip_existing = pick(args.skip_existing, "skip_existing", bool(settings.get("skip_existing", True)))
    archive = pick(args.archive, "archive", bool(settings.get("archive", True)))
    embed_subs = pick(args.subs, "embed_subs", bool(settings.get("embed_subs", False)))
    embed_thumb = pick(args.thumb, "embed_thumb", bool(settings.get("embed_thumb", False)))
    add_metadata = pick(args.metadata, "add_metadata", bool(settings.get("add_metadata", True)))
    audio_only = pick(args.audio_only, "audio_only", bool(settings.get("audio_only", False)))
    audio_format = args.audio_format or str(settings.get("audio_format") or "m4a").lower()
    if audio_format not in ("m4a", "mp3"):
        raise UsageError("--audio-format 只支持 m4a 或 mp3")
    filename_template = (args.template or str(settings.get("filename_template") or DEFAULT_TEMPLATE)).strip()
    if not filename_template:
        filename_template = DEFAULT_TEMPLATE
    outdir = _ensure_writable_dir(args.out or str(settings.get("download_dir") or _default_dir()))
    concurrency = args.concurrency
    if concurrency is None:
        try:
            concurrency = int(settings.get("concurrency") or 3)
        except (TypeError, ValueError):
            concurrency = 3
    if concurrency < 1 or concurrency > 8:
        raise UsageError("--concurrency 必须在 1 到 8 之间")

    cookie_path = _resolve_cookie_argument(args.cookie, settings)
    client = BiliClient(cookie_path)
    raw = "\n".join(args.links or [])
    resolved = resolve_many(raw, client)
    resolved = dict(resolved)
    resolved["items"] = _normalize_items(resolved)
    resolved["count"] = len(resolved["items"])
    picked, invalid_skipped = _select_items(resolved, args.bvid, args.limit)
    if not picked:
        hint = ""
        if args.bvid:
            hint = f"（--bvid 过滤条件：{', '.join(args.bvid)}）"
        raise CliError(f"没有可下载的视频：解析结果共 {resolved.get('count', 0)} 条{hint}",
                       code="no_items")
    task_items = _build_task_items(resolved, picked, bool(args.all_pages), force=bool(args.force))
    if not task_items:
        raise CliError("没有可下载的视频", code="no_items")

    ffmpeg = _find_ffmpeg()
    warnings: list[str] = []
    if not ffmpeg:
        need_msg = "未找到 ffmpeg：无法合并高清视频/音频，也无法使用 --audio-only"
        if audio_only or args.subs is True or args.thumb is True:
            raise CliError(need_msg + "。请安装 ffmpeg 或使用内置 FFmpeg 的 Release 版本。",
                           code="ffmpeg_missing")
        warnings.append(need_msg + "；将继续尝试下载可能可用的低清晰度单流文件")
    if resolved.get("errors"):
        warnings.extend(str(e) for e in resolved["errors"])
    if invalid_skipped:
        warnings.append(f"已跳过 {invalid_skipped} 个失效/不可用条目")

    options = {
        "codec": codec,
        "quality": quality,
        "concurrency": concurrency,
        "download_dir": str(outdir),
        "filename_template": filename_template,
        "cookie_path": str(cookie_path) if cookie_path else None,
        "archive": bool(archive),
        "skip_existing": bool(skip_existing),
        "embed_subs": bool(embed_subs),
        "embed_thumb": bool(embed_thumb),
        "add_metadata": bool(add_metadata),
        "audio_only": bool(audio_only),
        "audio_format": audio_format,
    }
    base_cfg = {
        **settings,
        "download_dir": str(outdir),
        "concurrency": concurrency,
        "auto_pause_low_speed": False,
    }

    results: list[dict] = []
    interrupted = False
    terminal = {"done", "skipped", "failed", "canceled"}
    with tempfile.TemporaryDirectory(prefix="biliget-cli-") as tmp:
        manager = dl.DownloadManager(
            lambda: base_cfg, Path(tmp), sys.executable, ffmpeg,
            on_log=None,
        )
        manager.add(task_items, options)
        last_progress = 0.0
        try:
            while True:
                snap = manager.snapshot()
                tasks = snap.get("tasks") or []
                if all(t.get("status") in terminal for t in tasks):
                    break
                now = time.time()
                if args.progress and now - last_progress >= 1.0:
                    last_progress = now
                    _emit_download_progress(tasks, json_mode)
                time.sleep(0.2)
        except KeyboardInterrupt:
            interrupted = True
            manager.pause_and_stop_children()
        finally:
            try:
                manager.pause_and_stop_children()
            except Exception:  # noqa: BLE001
                pass
            snap = manager.snapshot()
            results = [_result_row(t) for t in (snap.get("tasks") or [])]

    summary = {
        "total": len(results),
        "done": sum(1 for r in results if r["status"] == "done"),
        "skipped": sum(1 for r in results if r["status"] == "skipped"),
        "failed": sum(1 for r in results if r["status"] == "failed"),
        "canceled": sum(1 for r in results if r["status"] == "canceled"),
        "invalid_skipped": invalid_skipped,
        "dropped": int(resolved.get("dropped") or 0),
        "invalid_or_pending": sum(1 for r in results if r["status"] not in terminal),
    }
    all_ok = (not interrupted and results
              and all(r["status"] in ("done", "skipped") for r in results))
    data = {
        "kind": resolved.get("kind"),
        "title": resolved.get("title") or "",
        "download_dir": str(outdir),
        "summary": summary,
        "tasks": results,
        "errors": resolved.get("errors") or [],
        "warnings": warnings,
        "options": {
            "quality": quality,
            "codec": codec,
            "audio_only": audio_only,
            "audio_format": audio_format if audio_only else None,
            "all_pages": bool(args.all_pages),
            "force": bool(args.force),
            "skip_existing": bool(skip_existing),
            "archive": bool(archive),
            "embed_subs": bool(embed_subs),
            "embed_thumb": bool(embed_thumb),
            "add_metadata": bool(add_metadata),
            "concurrency": concurrency,
        },
    }
    if interrupted:
        payload = _err_envelope("download", "下载被用户中断", exc_type="KeyboardInterrupt",
                                code="interrupted")
        payload["data"] = data
        if json_mode:
            _emit_json(payload)
        else:
            _write("下载被中断\n", sys.stderr)
        return 130
    if json_mode:
        payload = _ok_envelope("download", data) if all_ok else _err_envelope(
            "download", "存在下载失败或未完成的任务", code="download_failed")
        if not all_ok:
            payload["data"] = data
        _emit_json(payload)
    else:
        for r in results:
            if r["status"] in ("done", "skipped"):
                _write(f"[{r['status']}] {r['title']} -> {r.get('filepath') or ''}\n")
            else:
                _write(f"[{r['status']}] {r['title']} :: {r.get('error') or ''}\n", sys.stderr)
        for w in warnings:
            _write(f"提示：{w}\n", sys.stderr)
        _write(f"完成：{summary['done']}　跳过：{summary['skipped']}　失败：{summary['failed']}\n")
    return 0 if all_ok else 1


def _result_row(t: dict) -> dict:
    keys = ("id", "url", "title", "sub", "bvid", "page", "status", "status_label",
            "progress", "speed", "eta", "got", "total", "filepath", "files",
            "error", "duration", "playlist", "entries", "cur_index", "attempts", "force")
    row = {k: t.get(k) for k in keys if k in t}
    if isinstance(row.get("files"), list):
        row["files"] = list(row["files"])
    return row


def _emit_download_progress(tasks: list[dict], json_mode: bool) -> None:
    if json_mode:
        payload = {
            "event": "progress",
            "tasks": [{
                "id": t.get("id"),
                "title": t.get("title"),
                "status": t.get("status"),
                "progress": round(float(t.get("progress") or 0) * 100, 1),
                "speed": t.get("speed"),
                "error": t.get("error") or "",
                "filepath": t.get("filepath") or "",
            } for t in tasks],
        }
        _write(json.dumps(payload, ensure_ascii=False) + "\n", sys.stderr)
    else:
        parts = []
        for t in tasks:
            pct = int(float(t.get("progress") or 0) * 100)
            parts.append(f"{t.get('title') or t.get('id')} {pct}% ({t.get('status')})")
        _write("[progress] " + " | ".join(parts) + "\n", sys.stderr)


def _cmd_cookies(args, json_mode: bool) -> int:
    sub = getattr(args, "cookies_command", None)
    if not sub:
        raise UsageError("请指定 cookies 子命令：list / test / add / remove")
    if sub == "list":
        entries = _list_cookies()
        data = {"cookies": entries, "cookie_dir": str(_cookie_dir())}
        if json_mode:
            _emit_json(_ok_envelope("cookies list", data))
        else:
            if not entries:
                _write("没有可用的 cookies 文件\n")
            for c in entries:
                tag = "内置" if c["builtin"] else "已保存"
                _write(f"{c['name']}（{tag}，{c['size']} 字节）：{c['path']}\n")
        return 0

    if sub == "test":
        settings = _load_settings()
        path = _resolve_cookie_argument(args.name, settings)
        if path is None:
            raise CliError("没有可用 cookies；请先用 cookies add 添加，或指定名称", code="cookie_not_found")
        nav = BiliClient(path).nav()
        data = {"cookie": str(path), "nav": nav}
        if json_mode:
            _emit_json(_ok_envelope("cookies test", data))
        else:
            if nav.get("ok"):
                _write(f"已登录：{nav.get('uname')} (mid {nav.get('mid')})\n")
            else:
                _write(f"未登录或 cookies 无效：{path}（{nav.get('error') or nav.get('code')}）\n")
        return 0

    if sub == "add":
        name = (args.name or "").strip()
        if not name or Path(name).name != name or name.startswith("."):
            raise UsageError("cookies 名称不能包含路径分隔符或以点开头")
        if len(name) > 60:
            raise UsageError("cookies 名称过长（最多 60 字符）")
        src = Path(args.file).expanduser()
        if not src.is_file() or src.stat().st_size == 0:
            raise CliError(f"cookies 文件不存在或为空：{src}", code="file_not_found")
        try:
            content = src.read_text(encoding="utf-8", errors="replace")
        except OSError as exc:
            raise CliError(f"无法读取 cookies 文件：{exc}", code="file_read_error") from exc
        has_cookie_line = any(
            (not line.startswith("#")) and ("\t" in line)
            for line in content.splitlines()
        )
        if not has_cookie_line:
            raise CliError("不是 Netscape cookies.txt 格式（需要制表符分隔的 cookie 行）",
                           code="invalid_cookie_format")
        cdir = _cookie_dir()
        cdir.mkdir(parents=True, exist_ok=True)
        target = cdir / f"{name}.txt"
        if target.exists() and not args.force:
            raise CliError(f"cookies 已存在：{name}（使用 --force 覆盖）", code="cookie_exists")
        try:
            shutil.copyfile(src, target)
        except OSError as exc:
            raise CliError(f"保存 cookies 失败：{exc}", code="file_write_error") from exc
        data = {"name": name, "path": str(target), "size": target.stat().st_size}
        if json_mode:
            _emit_json(_ok_envelope("cookies add", data))
        else:
            _write(f"已保存 cookies：{name} -> {target}\n")
        return 0

    if sub == "remove":
        name = (args.name or "").strip()
        target = _cookie_dir() / f"{name}.txt"
        if not name or Path(name).name != name or target.parent != _cookie_dir():
            raise UsageError("无效的 cookies 名称")
        if not target.is_file():
            raise CliError(f"找不到已保存的 cookies：{name}", code="cookie_not_found")
        try:
            target.unlink()
        except OSError as exc:
            raise CliError(f"删除失败：{exc}", code="file_delete_error") from exc
        data = {"removed": str(target)}
        if json_mode:
            _emit_json(_ok_envelope("cookies remove", data))
        else:
            _write(f"已删除 cookies：{name}\n")
        return 0

    raise UsageError(f"未知 cookies 子命令：{sub}")


# ---------------------------------------------------------------- 参数解析
class _ArgumentParser(argparse.ArgumentParser):
    def error(self, message: str):  # pragma: no cover - argparse 标准错误路径
        if _JSON_MODE:
            _emit_json(_err_envelope(_COMMAND_HINT, message, exc_type="UsageError",
                                     code="invalid_arguments"))
            raise SystemExit(2)
        super().error(message)


def _add_json_flag(parser: argparse.ArgumentParser) -> None:
    parser.add_argument("--json", action="store_true",
                        help="输出机器可读 JSON（stdout 仅一份 JSON，推荐 AI 调用）")


def _build_parser() -> argparse.ArgumentParser:
    parser = _ArgumentParser(
        prog="BiliGet CLI",
        description="BiliGet 命令行工具：解析/下载 B 站视频，支持 --json 供 AI 调用。",
    )
    parser.add_argument("--version", action="version", version=f"BiliGet {VERSION}")
    _add_json_flag(parser)
    sub = parser.add_subparsers(dest="command", metavar="{resolve,download,cookies,env}")

    # resolve
    p_resolve = sub.add_parser("resolve", help="解析视频/收藏夹/合集/UP 投稿链接，列出条目")
    _add_json_flag(p_resolve)
    p_resolve.add_argument("links", nargs="+", help="B 站链接（可多个，空格或换行分隔）")
    p_resolve.add_argument("--cookie", default=None,
                           help="cookies 名称、cookies.txt 路径或 none；默认沿用设置/首个可用 cookies")

    # download
    p_dl = sub.add_parser("download", help="解析链接并下载到本地目录")
    _add_json_flag(p_dl)
    p_dl.add_argument("links", nargs="+", help="B 站链接（可多个）")
    p_dl.add_argument("-o", "--out", default=None, help="保存目录（默认使用设置中的下载目录）")
    p_dl.add_argument("--cookie", default=None, help="cookies 名称、路径或 none")
    p_dl.add_argument("--quality", choices=list(dl.QUALITIES.keys()), default=None,
                      help="清晰度（默认沿用设置，通常 1080p）")
    p_dl.add_argument("--codec", choices=list(dl.CODECS.keys()), default=None,
                      help="编码偏好（默认沿用设置）")
    p_dl.add_argument("--audio-only", dest="audio_only", action="store_true", default=None,
                      help="仅下载音频（需要 ffmpeg）")
    p_dl.add_argument("--no-audio-only", dest="audio_only", action="store_false",
                      help="下载视频（覆盖设置中的仅音频）")
    p_dl.add_argument("--audio-format", choices=["m4a", "mp3"], default=None,
                      help="仅音频格式（默认 m4a）")
    p_dl.add_argument("--all-pages", action="store_true",
                      help="多P视频按整条 playlist 下载；默认逐个分P建任务")
    p_dl.add_argument("--bvid", action="append", default=None,
                      help="只下载指定 bvid（可重复或用逗号分隔）")
    p_dl.add_argument("--limit", type=int, default=None, help="最多下载前 N 个条目")
    p_dl.add_argument("--force", action="store_true",
                      help="强制重新下载（忽略已存在/下载存档并覆盖旧文件）")
    p_dl.add_argument("--skip-existing", dest="skip_existing", action="store_true", default=None,
                      help="目标文件已存在则跳过（默认开）")
    p_dl.add_argument("--no-skip-existing", dest="skip_existing", action="store_false",
                      help="不跳过已存在文件")
    p_dl.add_argument("--archive", dest="archive", action="store_true", default=None,
                      help="记录 yt-dlp 下载存档（默认开）")
    p_dl.add_argument("--no-archive", dest="archive", action="store_false", help="不记录下载存档")
    p_dl.add_argument("--subs", dest="subs", action="store_true", default=None, help="嵌入字幕")
    p_dl.add_argument("--no-subs", dest="subs", action="store_false", help="不嵌入字幕")
    p_dl.add_argument("--thumb", dest="thumb", action="store_true", default=None, help="嵌入封面")
    p_dl.add_argument("--no-thumb", dest="thumb", action="store_false", help="不嵌入封面")
    p_dl.add_argument("--metadata", dest="metadata", action="store_true", default=None,
                      help="写入元数据（默认开）")
    p_dl.add_argument("--no-metadata", dest="metadata", action="store_false", help="不写入元数据")
    p_dl.add_argument("--template", default=None, help="文件名模板（yt-dlp 语法）")
    p_dl.add_argument("--concurrency", type=int, default=None, help="并发下载数 1-8")
    p_dl.add_argument("--progress", action="store_true",
                      help="每秒向 stderr 输出进度（--json 时为 JSON Lines 事件）")

    # cookies
    p_ck = sub.add_parser("cookies", help="管理 cookies：list / test / add / remove")
    _add_json_flag(p_ck)
    ck_sub = p_ck.add_subparsers(dest="cookies_command", metavar="{list,test,add,remove}")
    p_ck_list = ck_sub.add_parser("list", help="列出可用 cookies")
    _add_json_flag(p_ck_list)
    p_ck_test = ck_sub.add_parser("test", help="测试 cookies 登录状态")
    _add_json_flag(p_ck_test)
    p_ck_test.add_argument("name", nargs="?", default=None, help="cookies 名称（默认使用设置/首个）")
    p_ck_add = ck_sub.add_parser("add", help="导入 Netscape cookies.txt")
    _add_json_flag(p_ck_add)
    p_ck_add.add_argument("name", help="保存名称（不含扩展名）")
    p_ck_add.add_argument("file", help="cookies.txt 文件路径")
    p_ck_add.add_argument("--force", action="store_true", help="覆盖同名 cookies")
    p_ck_remove = ck_sub.add_parser("remove", help="删除已导入的 cookies")
    _add_json_flag(p_ck_remove)
    p_ck_remove.add_argument("name", help="cookies 名称")

    # env
    p_env = sub.add_parser("env", help="检查 ffmpeg / yt-dlp / 数据目录等环境信息")
    _add_json_flag(p_env)

    return parser


def main(argv: list[str] | None = None) -> int:
    global _JSON_MODE, _COMMAND_HINT
    raw_argv = list(sys.argv[1:] if argv is None else argv)
    _configure_stdio()
    json_mode = False
    cleaned: list[str] = []
    for a in raw_argv:
        if a == "--json":
            json_mode = True
        else:
            cleaned.append(a)
    _JSON_MODE = json_mode
    _COMMAND_HINT = next((a for a in cleaned if a and not a.startswith("-")), None)

    parser = _build_parser()
    try:
        args = parser.parse_args(cleaned)
    except SystemExit as exc:
        return int(exc.code or 0)
    if not args.command:
        if json_mode:
            _emit_json(_err_envelope(None, "缺少子命令（resolve/download/cookies/env）",
                                     exc_type="UsageError", code="missing_command"))
        else:
            parser.print_help(sys.stdout)
        return 2
    _COMMAND_HINT = args.command

    handlers = {
        "env": _cmd_env,
        "resolve": _cmd_resolve,
        "download": _cmd_download,
        "cookies": _cmd_cookies,
    }
    try:
        return handlers[args.command](args, json_mode)
    except UsageError as exc:
        _fail(str(exc), args.command, type(exc).__name__, exc.code)
        return 2
    except CliError as exc:
        _fail(str(exc), args.command, type(exc).__name__, exc.code)
        return 1
    except BiliError as exc:
        _fail(str(exc), args.command, "BiliError", "bilibili_api_error")
        return 1
    except KeyboardInterrupt:
        _fail("操作被中断", args.command, "KeyboardInterrupt", "interrupted")
        return 130
    except Exception as exc:  # noqa: BLE001
        _fail(f"{type(exc).__name__}: {exc}", args.command, type(exc).__name__,
              "internal_error")
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
