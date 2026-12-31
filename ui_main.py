# -*- coding: utf-8 -*-
"""主窗口：解析 → 勾选 → 队列 → 实时进度。

线程模型：解析和下载都在 QThreadPool 里跑，结果通过 Qt 信号回主线程，
UI 只在主线程更新 —— 不会再有卡死或跨线程刷新的问题。
"""
from __future__ import annotations

import os
import subprocess
import sys
import time
from datetime import datetime
from pathlib import Path

from PySide6.QtCore import (QByteArray, QObject, QRunnable, Qt, QThreadPool,
                            QTimer, QUrl, Signal)
from PySide6.QtGui import (QAction, QColor, QDesktopServices, QFont, QIcon)
from PySide6.QtWidgets import (
    QAbstractItemView, QApplication, QCheckBox, QComboBox, QFileDialog, QFrame,
    QGridLayout, QGroupBox, QHBoxLayout, QHeaderView, QLabel, QLineEdit,
    QMainWindow, QMessageBox, QPlainTextEdit, QProgressBar, QPushButton,
    QSpinBox, QSplitter, QStyle, QSystemTrayIcon, QTabBar, QTableWidget,
    QTableWidgetItem, QTextEdit, QVBoxLayout, QWidget, QDialog,
    QDialogButtonBox, QListWidget, QListWidgetItem,
)

from core.bili_api import (BiliClient, BiliError, resolve, resolve_many,
                           split_links)
from core.downloader import CODECS, QUALITIES, DownloadManager, build_format
from theme import (BG, BORDER, CARD, DANGER, DANGER_SOFT, PRIMARY, PRIMARY_SOFT,
                   SUCCESS, SUCCESS_SOFT, TEXT, TEXT_DIM, WARN)

# 冻结版（PyInstaller exe）：资源在 exe 目录 / _MEIPASS，数据放用户目录，
# 避免 onefile 每次启动把 data/ 建在临时解压目录里丢失。
FROZEN = getattr(sys, "frozen", False)
if FROZEN:
    HERE = Path(sys.executable).resolve().parent
    DATA = Path(os.environ.get("LOCALAPPDATA") or Path.home()) / "BiliGet"
else:
    HERE = Path(__file__).resolve().parent
    DATA = HERE / "data"
COOKIE_DIR = DATA / "cookies"
DATA.mkdir(parents=True, exist_ok=True)
COOKIE_DIR.mkdir(parents=True, exist_ok=True)

COLS = ["状态", "标题", "进度", "速度", "剩余", "大小", ""]
COL_STATUS, COL_TITLE, COL_PROG, COL_SPEED, COL_ETA, COL_SIZE, COL_ACT = range(7)

# 队列分类：(键, 显示名)
QUEUE_TABS = [
    ("all", "全部"),
    ("running", "下载中"),
    ("paused", "已暂停"),
    ("queued", "排队中"),
    ("done", "已完成"),
    ("failed", "失败/取消"),
]


def task_in_tab(task: dict, key: str) -> bool:
    st = task.get("status")
    if key == "all":
        return True
    if key == "running":
        return st == "running"
    if key == "paused":
        return st == "paused"
    if key == "queued":
        return st == "queued"
    if key == "done":
        return st in ("done", "skipped")
    if key == "failed":
        return st in ("failed", "canceled")
    return True


# ---------------------------------------------------------------- 工具
def fmt_size(n) -> str:
    n = float(n or 0)
    if n <= 0:
        return "-"
    for unit in ("B", "KB", "MB", "GB", "TB"):
        if n < 1024:
            return f"{n:.0f} {unit}" if unit == "B" else f"{n:.1f} {unit}"
        n /= 1024
    return f"{n:.1f} PB"


def fmt_dur(sec) -> str:
    s = max(0, int(sec or 0))
    h, m, x = s // 3600, (s % 3600) // 60, s % 60
    return f"{h}:{m:02d}:{x:02d}" if h else f"{m}:{x:02d}"


def find_ffmpeg() -> str:
    import shutil
    # 冻结版优先用打包进 exe 的 ffmpeg，保证“开箱即用”且版本一致
    meipass = getattr(sys, "_MEIPASS", "")
    if meipass:
        for p in (Path(meipass) / "ffmpeg.exe", Path(meipass) / "bin" / "ffmpeg.exe"):
            if p.exists():
                return str(p)
    found = shutil.which("ffmpeg")
    if found:
        return found
    cands: list[Path] = [
        HERE / "ffmpeg.exe", HERE / "bin" / "ffmpeg.exe",
        Path(r"C:\ProgramData\chocolatey\bin\ffmpeg.exe"),
        Path(r"C:\ffmpeg\bin\ffmpeg.exe"),
    ]
    for p in cands:
        if p.exists():
            return str(p)
    return ""


def default_dir() -> str:
    for cand in (HERE / "downloads", Path.home() / "Downloads" / "bilibili",
                 Path.home() / "bilibili"):
        try:
            cand.mkdir(parents=True, exist_ok=True)
            probe = cand / ".w"
            probe.write_text("1", encoding="utf-8")
            probe.unlink(missing_ok=True)
            return str(cand)
        except OSError:
            continue
    return str(HERE / "downloads")


def load_settings() -> dict:
    import json
    cfg = {
        "download_dir": default_dir(),
        "codec": "h264",
        "quality": "1080p",
        "cookie": "",
        "concurrency": 3,
        # 低速自动暂停
        "auto_pause_low_speed": True,
        "low_speed_kbps": 100,
        "low_speed_secs": 20,
        "rest_secs": 30,
    }
    f = DATA / "settings.json"
    if f.exists():
        try:
            cfg.update(json.loads(f.read_text(encoding="utf-8")))
        except (OSError, ValueError):
            pass
    return cfg


def save_settings(cfg: dict) -> None:
    import json
    p = DATA / "settings.json"
    try:
        tmp = DATA / "settings.json.tmp"
        tmp.write_text(json.dumps(cfg, ensure_ascii=False, indent=2), encoding="utf-8")
        os.replace(tmp, p)
    except OSError:
        pass


def check_writable(path: str | Path) -> tuple[bool, str]:
    """真的写一个探针文件判断是否可写，返回 (是否可写, 错误说明)。

    Windows 上 os.access 只看只读属性，对 ACL / 沙箱拒绝无能为力，必须实写。
    """
    if not path:
        return False, "路径为空"
    p = Path(path)
    try:
        p.mkdir(parents=True, exist_ok=True)
    except OSError as exc:
        return False, f"无法创建目录（{exc.strerror or exc}）"
    probe = p / f".biliget_write_{os.getpid()}"
    try:
        probe.write_bytes(b"1")
        probe.unlink(missing_ok=True)
        return True, ""
    except OSError as exc:
        return False, f"{exc.strerror or exc}"
    finally:
        try:
            probe.unlink(missing_ok=True)
        except OSError:
            pass


def _sanitize_dir(name: str) -> str:
    """把合集/收藏夹标题变成安全的子目录名（不能含 Windows 非法字符）。"""
    import re
    name = re.sub(r'[<>:"/\\|?*\x00-\x1f]', "_", (name or "").strip())
    name = re.sub(r"\s+", " ", name).strip(" .")
    if len(name) > 80:
        name = name[:80].rstrip(" .")
    return name


def find_writable_dir() -> str | None:
    """依次找一个可用的保存目录。"""
    home = Path.home()
    cands = [
        HERE / "downloads",
        HERE / "Download",
        home / "Downloads" / "bilibili",
        Path(os.environ.get("TEMP", "")) / "biliget_downloads",
        Path.home() / "Videos" / "bilibili",
    ]
    for c in cands:
        ok, _ = check_writable(c)
        if ok:
            return str(c)
    return None


def list_cookies() -> list[dict]:
    """列出可用 cookies：项目根目录的 cookies.txt + data/cookies/ 下保存的配置。"""
    out = []
    candidates = [
        HERE / "cookies.txt",
    ]
    seen_names = set()
    for legacy in candidates:
        try:
            if legacy.exists() and legacy.stat().st_size > 0:
                name = "默认 cookies.txt" if not seen_names else f"cookies ({legacy.parent.name})"
                if name in seen_names:
                    continue
                seen_names.add(name)
                out.append({"name": name, "path": str(legacy), "builtin": True})
        except OSError:
            continue
    for p in sorted(COOKIE_DIR.glob("*.txt")):
        out.append({"name": p.stem, "path": str(p), "builtin": False})
    return out


def resolve_cookie(name: str) -> Path | None:
    for c in list_cookies():
        if c["name"] == name:
            return Path(c["path"])
    if not name:
        cs = list_cookies()
        return Path(cs[0]["path"]) if cs else None
    return None


# ---------------------------------------------------------------- 后台任务
class Signals(QObject):
    done = Signal(object)
    failed = Signal(str)
    progress = Signal(int, int)


class EnvWorker(QRunnable):
    """后台检测登录状态（nav 接口），避免在 GUI 线程同步请求网络卡住界面。"""

    def __init__(self, cookie: str, seq: int):
        super().__init__()
        self.cookie = cookie
        self.seq = seq
        self.signals = Signals()

    def run(self):
        try:
            path = None if self.cookie == "__none__" else resolve_cookie(self.cookie)
            nav = BiliClient(path).nav()
        except Exception as exc:  # noqa: BLE001
            nav = {"ok": False, "error": str(exc)}
        self.signals.done.emit({"seq": self.seq, "nav": nav})


class NavWorker(QRunnable):
    """后台测试 cookies 登录态，避免 CookieDialog 阻塞 GUI 线程。"""

    def __init__(self, path: Path, tag: str):
        super().__init__()
        self.path = path
        self.tag = tag
        self.signals = Signals()

    def run(self):
        try:
            nav = BiliClient(self.path).nav()
        except Exception as exc:  # noqa: BLE001
            nav = {"ok": False, "error": str(exc)}
        self.signals.done.emit({"tag": self.tag, "nav": nav})


class ResolveWorker(QRunnable):
    """在工作线程里解析链接，避免界面卡死。

    注意：必须用 resolve_many —— 输入框是多行的，用 resolve 只会解析第一个链接。
    """

    def __init__(self, url: str, cookie: str):
        super().__init__()
        self.url = url
        self.cookie = cookie
        self.signals = Signals()

    def _on_progress(self, done: int, total: int) -> None:
        try:
            self.signals.progress.emit(int(done), int(total))
        except (TypeError, ValueError):
            pass

    def run(self):
        try:
            client = BiliClient(resolve_cookie(self.cookie))
            data = resolve_many(self.url, client, progress=self._on_progress)
            self.signals.done.emit(data)
        except BiliError as exc:
            self.signals.failed.emit(str(exc))
        except Exception as exc:  # noqa: BLE001
            self.signals.failed.emit(f"{type(exc).__name__}: {exc}")


class SeasonWorker(QRunnable):
    """展开多个合集并合并成一个结果（worker 线程里跑，避免卡界面）。"""

    def __init__(self, seasons: list[dict], cookie: str,
                 keep_items: list[dict] | None = None,
                 keep_title: str = ""):
        super().__init__()
        self.seasons = seasons
        self.cookie = cookie
        self.keep_items = keep_items or []
        self.keep_title = keep_title
        self.signals = Signals()

    def run(self):
        try:
            client = BiliClient(resolve_cookie(self.cookie))
            merged: list[dict] = []
            seen: set[tuple[str, int]] = set()
            titles: list[str] = []
            errors: list[str] = []

            def push(it, src, kind="season"):
                # page 归一化：单视频=1，合集条目缺省也按 1 算，否则同一视频会重复
                key = ((it.get("bvid") or ""), int(it.get("page") or 1))
                if key[0] and key in seen:
                    return
                if key[0]:
                    seen.add(key)
                row = dict(it)
                row["source"] = src
                row["source_kind"] = kind
                merged.append(row)

            # 先放已解析的视频（用户可能想保留）
            for it in self.keep_items:
                push(it, it.get("source") or self.keep_title or "", "parsed")

            for idx, s in enumerate(self.seasons, 1):
                try:
                    meta, items = client.season_items(s["mid"], s["season_id"])
                except BiliError as exc:
                    errors.append(f"{s.get('title') or s.get('season_id')}：{exc}")
                    self.signals.progress.emit(idx, len(self.seasons))
                    continue
                name = meta.get("title") or s.get("title") or f"合集{s['season_id']}"
                titles.append(name)
                for it in items:
                    push(it, name)
                self.signals.progress.emit(idx, len(self.seasons))
                if self.signals and idx < len(self.seasons):
                    time.sleep(0.35)  # 多个合集之间稍作停顿

            if not merged:
                self.signals.failed.emit("合集展开失败：" + ("；".join(errors[:3]) or "没有取到条目"))
                return

            title = "合集展开 · " + " + ".join(titles[:3])
            if len(titles) > 3:
                title += f" 等 {len(titles)} 个合集"
            title += f" · {len(merged)} 个视频"

            self.signals.done.emit({
                "kind": "multi",
                "title": title,
                "subtitle": "；".join(titles[:5]),
                "cover": "",
                "count": len(merged),
                "items": merged,
                "errors": errors,
                "extra": {"links": len(self.seasons), "sources": len(titles)},
            })
        except BiliError as exc:
            self.signals.failed.emit(str(exc))
        except Exception as exc:  # noqa: BLE001
            self.signals.failed.emit(f"{type(exc).__name__}: {exc}")


class SeasonPickDialog(QDialog):
    """多选要展开的合集。"""

    def __init__(self, seasons: list[dict], parsed_count: int, single: bool,
                 parent=None):
        super().__init__(parent)
        self.setWindowTitle("发现合集")
        self.resize(560, 400)
        lay = QVBoxLayout(self)

        if single:
            tip = QLabel("这个视频属于下面的合集，可以勾选要一并下载的合集：")
        else:
            tip = QLabel(f"这些视频涉及 {len(seasons)} 个合集，可以勾选要一并下载的合集"
                         f"（可多选，会自动去重）：")
        tip.setWordWrap(True)
        lay.addWidget(tip)

        self.list = QListWidget()
        for s in seasons:
            text = f"{s.get('title') or s.get('season_id')}　共 {s.get('ep_count') or '?'} 集"
            it = QListWidgetItem(text)
            it.setFlags(it.flags() | Qt.ItemIsUserCheckable)
            it.setCheckState(Qt.Checked)
            it.setData(Qt.UserRole, s)
            self.list.addItem(it)
        lay.addWidget(self.list, 1)

        row = QHBoxLayout()
        btn_all = QPushButton("全选")
        btn_none = QPushButton("全不选")
        btn_all.setProperty("role", "cell")
        btn_none.setProperty("role", "cell")
        row.addWidget(btn_all)
        row.addWidget(btn_none)
        row.addStretch()
        lay.addLayout(row)

        self.chk_keep = QCheckBox(f"同时保留刚才解析出的 {parsed_count} 个视频")
        self.chk_keep.setChecked(parsed_count > 0)
        lay.addWidget(self.chk_keep)

        bb = QDialogButtonBox()
        bb.addButton("展开选中的合集", QDialogButtonBox.AcceptRole)
        bb.addButton("不展开", QDialogButtonBox.RejectRole)
        bb.accepted.connect(self.accept)
        bb.rejected.connect(self.reject)
        lay.addWidget(bb)

        btn_all.clicked.connect(lambda: self._set_all(True))
        btn_none.clicked.connect(lambda: self._set_all(False))

    def _set_all(self, on: bool):
        for i in range(self.list.count()):
            self.list.item(i).setCheckState(Qt.Checked if on else Qt.Unchecked)

    def selected(self) -> list[dict]:
        out = []
        for i in range(self.list.count()):
            it = self.list.item(i)
            if it.checkState() == Qt.Checked:
                out.append(it.data(Qt.UserRole))
        return out

    def keep_existing(self) -> bool:
        return self.chk_keep.isChecked()


# ---------------------------------------------------------------- Cookie 对话框
class CookieDialog(QDialog):
    def __init__(self, parent=None):
        super().__init__(parent)
        self.setWindowTitle("Cookies 管理")
        self.resize(620, 460)
        lay = QVBoxLayout(self)

        tip = QLabel(
            "高清（1080P60 / 4K / 大会员）需要登录态。<br>"
            "用浏览器扩展 <b>Get cookies.txt LOCALLY</b> 导出 bilibili.com 的 cookies.txt，"
            "粘贴到下方保存即可。")
        tip.setWordWrap(True)
        lay.addWidget(tip)

        self.list = QListWidget()
        lay.addWidget(QLabel("已保存的配置："))
        lay.addWidget(self.list, 1)

        row = QHBoxLayout()
        self.btn_test = QPushButton("测试选中")
        self.btn_del = QPushButton("删除选中")
        row.addWidget(self.btn_test)
        row.addWidget(self.btn_del)
        row.addStretch()
        lay.addLayout(row)

        lay.addWidget(QLabel("新增配置（名称 + Netscape cookies 内容）："))
        self.name = QLineEdit()
        self.name.setPlaceholderText("例如：我的账号")
        lay.addWidget(self.name)
        self.text = QPlainTextEdit()
        self.text.setPlaceholderText(
            "# Netscape HTTP Cookie File\n"
            ".bilibili.com\tTRUE\t/\tFALSE\t1823755754\tSESSDATA\txxxx")
        lay.addWidget(self.text, 2)

        bb = QDialogButtonBox()
        self.btn_save = bb.addButton("保存并测试", QDialogButtonBox.ActionRole)
        bb.addButton(QDialogButtonBox.Close)
        bb.rejected.connect(self.reject)
        lay.addWidget(bb)

        self.btn_test.clicked.connect(self.on_test)
        self.btn_del.clicked.connect(self.on_del)
        self.btn_save.clicked.connect(self.on_save)

        self.reload()

    def reload(self):
        self.list.clear()
        for c in list_cookies():
            it = QListWidgetItem(f"{c['name']}　（{'内置' if c['builtin'] else '自定义'}）")
            it.setData(Qt.UserRole, c["name"])
            self.list.addItem(it)

    def _set_busy(self, busy: bool):
        self.btn_test.setEnabled(not busy)
        self.btn_save.setEnabled(not busy)

    def _test_cookie_async(self, path: Path, tag: str):
        self._set_busy(True)
        self._pending_save_name = self.name.text().strip() if tag == "save" else ""
        w = NavWorker(path, tag)
        w.signals.done.connect(self._on_nav_done)
        QThreadPool.globalInstance().start(w)

    def _on_nav_done(self, result: dict):
        self._set_busy(False)
        tag = result.get("tag")
        nav = result.get("nav") or {}
        if tag == "test":
            if nav.get("ok"):
                QMessageBox.information(
                    self, "测试结果",
                    f"✅ 登录成功\n用户：{nav.get('uname')}\n大会员：{'是' if nav.get('vip') else '否'}")
            else:
                QMessageBox.warning(self, "测试结果", "❌ 未登录或 cookies 已过期")
            return
        # save：保存已完成，这里只负责提示验证结果
        self.reload()
        if nav.get("ok"):
            self.name.clear()
            self.text.clear()
            QMessageBox.information(
                self, "保存成功",
                f"✅ 已保存并验证登录\n用户：{nav.get('uname')}\n"
                f"大会员：{'是' if nav.get('vip') else '否'}")
        else:
            QMessageBox.warning(self, "已保存", "⚠️ 已保存，但未检测到登录态（可能已过期）")

    def on_test(self):
        it = self.list.currentItem()
        if not it:
            QMessageBox.information(self, "提示", "请先选中一个配置")
            return
        p = resolve_cookie(it.data(Qt.UserRole))
        if not p:
            QMessageBox.warning(self, "错误", "找不到该 cookies 文件")
            return
        self._test_cookie_async(p, "test")

    def on_del(self):
        it = self.list.currentItem()
        if not it:
            return
        name = it.data(Qt.UserRole)
        for c in list_cookies():
            if c["name"] == name:
                if c["builtin"]:
                    QMessageBox.warning(self, "提示", "内置 cookies 文件不能在这里删除")
                    return
                if QMessageBox.question(self, "确认", f"删除配置「{name}」？") == QMessageBox.Yes:
                    Path(c["path"]).unlink(missing_ok=True)
                    self.reload()
                return

    def on_save(self):
        name = self.name.text().strip()
        content = self.text.toPlainText().strip()
        if not name:
            QMessageBox.warning(self, "提示", "请填写配置名称")
            return
        if not content:
            QMessageBox.warning(self, "提示", "请粘贴 cookies 内容")
            return
        if "\t" not in content:
            QMessageBox.warning(
                self, "格式不对",
                "这不是 Netscape cookies 格式：字段之间应该是 Tab 分隔。\n"
                "请用扩展导出原始 cookies.txt 再粘贴。")
            return
        import re
        safe = re.sub(r'[\\/:*?"<>|]', "_", name)
        path = COOKIE_DIR / f"{safe}.txt"
        try:
            path.write_text(content + ("\n" if not content.endswith("\n") else ""),
                            encoding="utf-8")
        except OSError as exc:
            QMessageBox.critical(self, "保存失败", str(exc))
            return
        self._test_cookie_async(path, "save")
        self.text.clear()
        self.reload()


# ---------------------------------------------------------------- 下载历史
class HistoryDialog(QDialog):
    def __init__(self, manager, parent=None):
        super().__init__(parent)
        self.manager = manager
        self.setWindowTitle("下载记录")
        self.resize(860, 500)
        lay = QVBoxLayout(self)
        self.tbl = QTableWidget(0, 4)
        self.tbl.setHorizontalHeaderLabels(["完成时间", "标题", "大小", "文件"])
        self.tbl.verticalHeader().setVisible(False)
        self.tbl.setEditTriggers(QAbstractItemView.NoEditTriggers)
        self.tbl.setSelectionBehavior(QAbstractItemView.SelectRows)
        self.tbl.setSelectionMode(QAbstractItemView.SingleSelection)
        hh = self.tbl.horizontalHeader()
        hh.setSectionResizeMode(0, QHeaderView.ResizeToContents)
        hh.setSectionResizeMode(1, QHeaderView.Stretch)
        hh.setSectionResizeMode(2, QHeaderView.ResizeToContents)
        hh.setSectionResizeMode(3, QHeaderView.Stretch)
        self.tbl.cellDoubleClicked.connect(lambda *_: self._open_selected())
        lay.addWidget(self.tbl, 1)
        row = QHBoxLayout()
        btn_open = QPushButton("打开所在文件夹")
        btn_open.clicked.connect(self._open_selected)
        btn_clear = QPushButton("清空记录")
        btn_clear.clicked.connect(self._clear)
        row.addWidget(btn_open)
        row.addWidget(btn_clear)
        row.addStretch()
        bb = QDialogButtonBox(QDialogButtonBox.Close)
        bb.rejected.connect(self.reject)
        row.addWidget(bb)
        lay.addLayout(row)
        self.refresh()

    def refresh(self):
        rows = self.manager.get_history()
        self.tbl.setRowCount(len(rows))
        for r, rec in enumerate(rows):
            ts = rec.get("finished") or 0
            tstr = datetime.fromtimestamp(float(ts)).strftime("%Y-%m-%d %H:%M:%S") if ts else "-"
            self.tbl.setItem(r, 0, QTableWidgetItem(tstr))
            it_title = QTableWidgetItem(rec.get("title") or "")
            it_title.setData(Qt.UserRole, rec.get("filepath") or "")
            self.tbl.setItem(r, 1, it_title)
            self.tbl.setItem(r, 2, QTableWidgetItem(fmt_size(rec.get("size"))))
            fp = rec.get("filepath") or ""
            it_path = QTableWidgetItem(fp)
            it_path.setToolTip(fp)
            self.tbl.setItem(r, 3, it_path)

    def _selected_path(self) -> str:
        r = self.tbl.currentRow()
        if r < 0:
            return ""
        it = self.tbl.item(r, 1)
        return (it.data(Qt.UserRole) if it else "") or ""

    def _open_selected(self):
        fp = self._selected_path()
        if not fp:
            QMessageBox.information(self, "提示", "请先选中一条记录")
            return
        p = Path(fp)
        target = p.parent if p.exists() else p.parent
        if not target.exists():
            QMessageBox.warning(self, "找不到文件", f"文件或目录不存在：\n{fp}")
            return
        QDesktopServices.openUrl(QUrl.fromLocalFile(str(target)))

    def _clear(self):
        if QMessageBox.question(self, "确认", "清空全部下载记录？（不会删除已下载的文件）") == QMessageBox.Yes:
            self.manager.clear_history()
            self.refresh()


# ---------------------------------------------------------------- 主窗口
class MainWindow(QMainWindow):
    def __init__(self):
        super().__init__()
        self.setWindowTitle("BiliGet · B站下载器")
        self.resize(1400, 900)
        self.setMinimumSize(980, 860)

        self.cfg = load_settings()
        self.pool = QThreadPool.globalInstance()
        self.items: list[dict] = []
        self.result_meta: dict | None = None
        self.tasks_by_id: dict[str, dict] = {}
        self.row_of: dict[str, int] = {}

        self.manager = DownloadManager(
            settings_provider=lambda: self.cfg,
            data_dir=DATA,
            python_exe=sys.executable,
            ffmpeg=find_ffmpeg(),
        )
        # 上次没下完的任务会在下面「④ 下载队列」里恢复，默认不自动开始，
        # 由用户点「开始全部」继续，避免一开程序就悄悄跑起来。
        self.manager.load_saved()
        self._row_task_id: dict[int, str] = {}
        self._row_ids: list[str] = []
        self._env_seq = 0
        self._prev_status: dict[str, str] = {}
        self._first_tick = True
        self._tray: QSystemTrayIcon | None = None
        self._last_clip = QApplication.clipboard().text() if QApplication.clipboard() else ""

        self._build_ui()
        self._restore_window_state()
        self._refresh_env()
        self.setAcceptDrops(True)

        self.timer = QTimer(self)
        self.timer.timeout.connect(self._tick)
        self.timer.start(500)
        self._log_seq = 0

        # 剪贴板监听：发现 B 站链接只在状态栏提示，不自动覆盖输入框
        self._clip_timer = QTimer(self)
        self._clip_timer.timeout.connect(self._check_clipboard)
        self._clip_timer.start(1200)

    def _restore_window_state(self):
        geo = self.cfg.get("window_geometry")
        if geo:
            try:
                self.restoreGeometry(QByteArray.fromBase64(str(geo).encode("ascii")))
            except Exception:  # noqa: BLE001
                pass

    def _save_window_state(self):
        try:
            self.cfg["window_geometry"] = bytes(self.saveGeometry().toBase64()).decode("ascii")
        except Exception:  # noqa: BLE001
            pass

    # ---------------- UI 构建 ----------------
    def _build_ui(self):
        central = QWidget()
        self.setCentralWidget(central)
        root = QVBoxLayout(central)
        root.setContentsMargins(12, 8, 12, 8)
        root.setSpacing(8)

        # 顶栏
        top = QHBoxLayout()
        top.setSpacing(10)
        title = QLabel("BiliGet")
        title.setProperty("role", "brand")
        top.addWidget(title)
        subtitle = QLabel("B 站收藏夹 · 合集 · 单视频 下载器")
        subtitle.setProperty("role", "subtitle")
        top.addWidget(subtitle)
        top.addStretch()
        self.lbl_env = QLabel("")
        self.lbl_env.setProperty("role", "hint")
        top.addWidget(self.lbl_env)
        btn_cookie = QPushButton("Cookies")
        btn_cookie.clicked.connect(self._open_cookies)
        top.addWidget(btn_cookie)
        btn_open = QPushButton("打开下载目录")
        btn_open.clicked.connect(self._open_dir)
        top.addWidget(btn_open)
        root.addLayout(top)

        # 分隔线
        line = QFrame()
        line.setProperty("role", "hline")
        line.setFrameShape(QFrame.HLine)
        root.addWidget(line)

        # 解析区
        box_url = QGroupBox("① 解析地址（支持一次粘贴多个，每行一个）")
        lb = QVBoxLayout(box_url)
        lb.setContentsMargins(8, 6, 8, 6)
        lb.setSpacing(4)
        self.url = QPlainTextEdit()
        self.url.setPlaceholderText(
            "粘贴视频 / 收藏夹 / 合集 / UP主空间链接，或直接输入 BV 号\n"
            "例：https://www.bilibili.com/video/BV1xx　　https://space.bilibili.com/UID/favlist?fid=123")
        self.url.setFixedHeight(60)
        self.url.setAcceptDrops(True)
        lb.addWidget(self.url)

        r1 = QHBoxLayout()
        self.btn_resolve = QPushButton("解析")
        self.btn_resolve.setDefault(True)
        self.btn_resolve.setProperty("role", "primary")
        self.btn_resolve.setMinimumWidth(92)
        self.btn_resolve.clicked.connect(self.on_resolve)
        r1.addWidget(self.btn_resolve)
        self.btn_paste = QPushButton("粘贴剪贴板")
        self.btn_paste.setProperty("role", "cell")
        self.btn_paste.clicked.connect(self.on_paste_clipboard)
        r1.addWidget(self.btn_paste)
        self.lbl_hint = QLabel("")
        self.lbl_hint.setProperty("role", "hint")
        r1.addWidget(self.lbl_hint, 1)
        lb.addLayout(r1)

        # 解析进度条（平时隐藏）
        self.prog_resolve = QProgressBar()
        self.prog_resolve.setRange(0, 1000)
        self.prog_resolve.setValue(0)
        self.prog_resolve.setTextVisible(True)
        self.prog_resolve.setFixedHeight(16)
        self.prog_resolve.setVisible(False)
        lb.addWidget(self.prog_resolve)
        root.addWidget(box_url)

        # 结果区
        box_res = QGroupBox("② 选择要下载的视频")
        vb = QVBoxLayout(box_res)
        vb.setContentsMargins(8, 6, 8, 6)
        vb.setSpacing(4)
        bar = QHBoxLayout()
        self.chk_all = QCheckBox("全选")
        self.chk_all.setTristate(True)
        self.chk_all.clicked.connect(self.on_check_all)
        bar.addWidget(self.chk_all)
        for text, slot in (("反选", self.on_invert), ("仅有效", self.on_valid), ("清空", self.on_none)):
            b = QPushButton(text)
            b.setProperty("role", "cell")
            b.clicked.connect(slot)
            bar.addWidget(b)
        self.filter = QLineEdit()
        self.filter.setPlaceholderText("按标题筛选…")
        self.filter.setClearButtonEnabled(True)
        # 用 lambda 忽略 textChanged 的字符串参数，否则它会被传进 refresh_items(select_all)
        self.filter.textChanged.connect(lambda _text: self.refresh_items())
        bar.addWidget(self.filter, 1)
        self.lbl_sel = QLabel("已选 0 / 0")
        self.lbl_sel.setProperty("role", "count")
        bar.addWidget(self.lbl_sel)
        vb.addLayout(bar)

        self.tbl_items = QTableWidget(0, 4)
        self.tbl_items.setHorizontalHeaderLabels(["", "标题", "UP主", "时长"])
        self.tbl_items.verticalHeader().setVisible(False)
        self.tbl_items.setSelectionMode(QAbstractItemView.NoSelection)
        self.tbl_items.setEditTriggers(QAbstractItemView.NoEditTriggers)
        hh = self.tbl_items.horizontalHeader()
        hh.setSectionResizeMode(0, QHeaderView.Fixed)
        self.tbl_items.setColumnWidth(0, 34)
        hh.setSectionResizeMode(1, QHeaderView.Stretch)
        hh.setSectionResizeMode(2, QHeaderView.ResizeToContents)
        hh.setSectionResizeMode(3, QHeaderView.ResizeToContents)
        self.tbl_items.itemChanged.connect(self.on_item_changed)
        self.tbl_items.setMinimumHeight(72)
        self.tbl_items.setAlternatingRowColors(True)
        self.tbl_items.setShowGrid(False)
        vb.addWidget(self.tbl_items, 1)
        root.addWidget(box_res, 3)

        # 选项区
        box_opt = QGroupBox("③ 下载选项")
        g = QGridLayout(box_opt)
        g.setContentsMargins(8, 6, 8, 6)
        g.setHorizontalSpacing(8)
        g.setVerticalSpacing(5)
        g.addWidget(QLabel("视频编码"), 0, 0)
        self.cmb_codec = QComboBox()
        for k, v in CODECS.items():
            self.cmb_codec.addItem(v["label"], k)
        g.addWidget(self.cmb_codec, 0, 1)

        g.addWidget(QLabel("清晰度"), 0, 2)
        self.cmb_quality = QComboBox()
        for k, v in QUALITIES.items():
            self.cmb_quality.addItem(v["label"], k)
        g.addWidget(self.cmb_quality, 0, 3)

        g.addWidget(QLabel("Cookies"), 0, 4)
        self.cmb_cookie = QComboBox()
        g.addWidget(self.cmb_cookie, 0, 5)

        g.addWidget(QLabel("并发数"), 0, 6)
        self.cmb_conc = QComboBox()
        for i in range(1, 9):
            self.cmb_conc.addItem(str(i), i)
        g.addWidget(self.cmb_conc, 0, 7)

        g.addWidget(QLabel("保存目录"), 1, 0)
        self.ed_dir = QLineEdit()
        self.ed_dir.setPlaceholderText("选择保存位置")
        self.ed_dir.textChanged.connect(self._on_dir_changed)
        g.addWidget(self.ed_dir, 1, 1, 1, 5)

        self.lbl_dir_state = QLabel("")
        self.lbl_dir_state.setMinimumWidth(64)
        g.addWidget(self.lbl_dir_state, 1, 6)

        btn_browse = QPushButton("浏览…")
        btn_browse.clicked.connect(self.on_pick_dir)
        g.addWidget(btn_browse, 1, 7)

        g.addWidget(QLabel("文件名"), 2, 0)
        self.ed_tpl = QLineEdit("%(title).80B [%(id)s]")
        g.addWidget(self.ed_tpl, 2, 1, 1, 4)
        self.chk_playlist = QCheckBox("多P 视频下载全部P")
        g.addWidget(self.chk_playlist, 2, 5, 1, 3)

        optrow = QHBoxLayout()
        optrow.setSpacing(10)
        self.chk_skip_existing = QCheckBox("跳过已存在")
        self.chk_skip_existing.setToolTip("目标目录里已有同名成品时直接跳过，不再重复下载")
        optrow.addWidget(self.chk_skip_existing)
        self.chk_archive = QCheckBox("记录下载存档")
        self.chk_archive.setToolTip("按保存目录维护 .biliget-archive.txt，防止换队列后重复下载")
        optrow.addWidget(self.chk_archive)
        self.chk_subs = QCheckBox("嵌入字幕")
        optrow.addWidget(self.chk_subs)
        self.chk_thumb = QCheckBox("嵌入封面")
        optrow.addWidget(self.chk_thumb)
        self.chk_meta = QCheckBox("写入元数据")
        optrow.addWidget(self.chk_meta)
        self.chk_audio_only = QCheckBox("仅音频")
        self.chk_audio_only.setToolTip("只保留音频，不下载视频画面（需要 ffmpeg）")
        optrow.addWidget(self.chk_audio_only)
        self.cmb_audio_fmt = QComboBox()
        self.cmb_audio_fmt.addItem("M4A", "m4a")
        self.cmb_audio_fmt.addItem("MP3", "mp3")
        self.cmb_audio_fmt.setToolTip("仅音频时的输出格式")
        self.cmb_audio_fmt.setEnabled(False)
        optrow.addWidget(self.cmb_audio_fmt)
        optrow.addStretch()
        g.addLayout(optrow, 3, 0, 1, 8)

        self.btn_add = QPushButton("加入队列并开始下载")
        self.btn_add.setMinimumHeight(36)
        self.btn_add.setProperty("role", "primary")
        self.btn_add.clicked.connect(self.on_add)
        g.addWidget(self.btn_add, 4, 0, 1, 8)
        root.addWidget(box_opt)

        # 队列区
        box_q = QGroupBox("④ 下载队列")
        vq = QVBoxLayout(box_q)
        vq.setContentsMargins(8, 6, 8, 6)
        vq.setSpacing(4)
        qb = QHBoxLayout()
        qb.setSpacing(6)

        self.btn_start = QPushButton("开始全部")
        self.btn_start.clicked.connect(self.on_start_all)
        self.btn_pause = QPushButton("暂停全部")
        self.btn_pause.clicked.connect(self.on_pause_all)
        self.btn_retry = QPushButton("重试失败")
        self.btn_retry.clicked.connect(self.on_retry_failed)
        self.btn_clear = QPushButton("清空已完成")
        self.btn_clear.clicked.connect(self.on_clear)
        self.btn_del_sel = QPushButton("删除选中")
        self.btn_del_sel.clicked.connect(self.on_delete_selected)
        self.btn_del_all = QPushButton("删除全部")
        self.btn_del_all.clicked.connect(self.on_delete_all)
        self.btn_history = QPushButton("下载记录")
        self.btn_history.clicked.connect(self._open_history)
        for b in (self.btn_start, self.btn_pause, self.btn_retry,
                  self.btn_clear, self.btn_del_sel, self.btn_del_all, self.btn_history):
            b.setProperty("role", "cell")
            qb.addWidget(b)
        qb.addStretch()
        self.lbl_stats = QLabel("")
        self.lbl_stats.setProperty("role", "hint")
        qb.addWidget(self.lbl_stats)
        vq.addLayout(qb)

        # 低速自动暂停设置
        qb2 = QHBoxLayout()
        qb2.setSpacing(6)
        self.chk_autopause = QCheckBox("低速自动暂停")
        self.chk_autopause.setToolTip(
            "总速度持续低于阈值时，暂停所有任务休息一会儿，然后自动恢复")
        qb2.addWidget(self.chk_autopause)
        qb2.addWidget(QLabel("低于"))
        self.spin_speed = QSpinBox()
        self.spin_speed.setRange(10, 10000)
        self.spin_speed.setSingleStep(10)
        self.spin_speed.setSuffix(" KB/s")
        self.spin_speed.setFixedWidth(104)
        qb2.addWidget(self.spin_speed)
        qb2.addWidget(QLabel("持续"))
        self.spin_dur = QSpinBox()
        self.spin_dur.setRange(5, 600)
        self.spin_dur.setSuffix(" 秒")
        self.spin_dur.setFixedWidth(84)
        qb2.addWidget(self.spin_dur)
        qb2.addWidget(QLabel("休息"))
        self.spin_rest = QSpinBox()
        self.spin_rest.setRange(5, 600)
        self.spin_rest.setSuffix(" 秒")
        self.spin_rest.setFixedWidth(84)
        qb2.addWidget(self.spin_rest)
        qb2.addStretch()
        self.lbl_cooling = QLabel("")
        self.lbl_cooling.setStyleSheet(f"color:{WARN};font-weight:600;")
        qb2.addWidget(self.lbl_cooling)
        vq.addLayout(qb2)

        # 队列分类标签
        self.tab_queue = QTabBar()
        self.tab_queue.setExpanding(False)
        for key, label in QUEUE_TABS:
            self.tab_queue.addTab(label)
        self.tab_queue.currentChanged.connect(self._on_queue_tab_changed)
        vq.addWidget(self.tab_queue)

        self.tbl_q = QTableWidget(0, len(COLS))
        self.tbl_q.setHorizontalHeaderLabels(COLS)
        self.tbl_q.verticalHeader().setVisible(False)
        self.tbl_q.setSelectionBehavior(QAbstractItemView.SelectRows)
        self.tbl_q.setSelectionMode(QAbstractItemView.ExtendedSelection)
        self.tbl_q.setEditTriggers(QAbstractItemView.NoEditTriggers)
        self.tbl_q.setContextMenuPolicy(Qt.CustomContextMenu)
        self.tbl_q.customContextMenuRequested.connect(self.on_queue_menu)
        qh = self.tbl_q.horizontalHeader()
        qh.setSectionResizeMode(COL_STATUS, QHeaderView.Fixed)
        self.tbl_q.setColumnWidth(COL_STATUS, 82)
        qh.setSectionResizeMode(COL_TITLE, QHeaderView.Stretch)
        qh.setSectionResizeMode(COL_PROG, QHeaderView.Fixed)
        self.tbl_q.setColumnWidth(COL_PROG, 190)
        for c, w in ((COL_SPEED, 92), (COL_ETA, 76), (COL_SIZE, 150), (COL_ACT, 112)):
            qh.setSectionResizeMode(c, QHeaderView.Fixed)
            self.tbl_q.setColumnWidth(c, w)
        self.tbl_q.setAlternatingRowColors(True)
        self.tbl_q.setShowGrid(False)
        self.tbl_q.verticalHeader().setDefaultSectionSize(30)
        vq.addWidget(self.tbl_q, 1)
        self.tbl_q.setMinimumHeight(76)
        root.addWidget(box_q, 3)

        # 日志
        self.log = QPlainTextEdit()
        self.log.setReadOnly(True)
        self.log.setMinimumHeight(40)
        self.log.setProperty("role", "log")
        self.log.setPlaceholderText("运行日志…")
        root.addWidget(self.log, 0)

        self.statusBar().showMessage("就绪")

        # 载入设置
        self._apply_settings()

    def _apply_settings(self):
        c = self.cfg
        idx = self.cmb_codec.findData(c.get("codec", "h264"))
        self.cmb_codec.setCurrentIndex(max(0, idx))
        idx = self.cmb_quality.findData(c.get("quality", "1080p"))
        self.cmb_quality.setCurrentIndex(max(0, idx))
        idx = self.cmb_conc.findData(int(c.get("concurrency", 3)))
        self.cmb_conc.setCurrentIndex(max(0, idx))

        saved = c.get("download_dir") or default_dir()
        ok, _err = check_writable(saved)
        if not ok:
            # 上次的目录现在写不进去了（换了机器/权限变了/是受保护目录）
            alt = find_writable_dir()
            if alt:
                saved = alt
                c["download_dir"] = alt
                save_settings(c)
                QTimer.singleShot(600, lambda: self.statusBar().showMessage(
                    f"上次的保存目录不可写，已自动改用：{alt}", 8000))
        self.ed_dir.setText(saved)
        self.reload_cookies()
        QTimer.singleShot(0, self._check_dir_state)

        # 低速自动暂停设置
        self.chk_autopause.setChecked(bool(c.get("auto_pause_low_speed", True)))
        self.spin_speed.setValue(int(c.get("low_speed_kbps", 100) or 100))
        self.spin_dur.setValue(int(c.get("low_speed_secs", 20) or 20))
        self.spin_rest.setValue(int(c.get("rest_secs", 30) or 30))
        for wdg in (self.chk_autopause, self.spin_speed, self.spin_dur, self.spin_rest):
            if isinstance(wdg, QCheckBox):
                wdg.toggled.connect(self._save_autopause)
            else:
                wdg.valueChanged.connect(self._save_autopause)

        # 下载选项持久化
        self.chk_skip_existing.setChecked(bool(c.get("skip_existing", True)))
        self.chk_archive.setChecked(bool(c.get("archive", True)))
        self.chk_subs.setChecked(bool(c.get("embed_subs", False)))
        self.chk_thumb.setChecked(bool(c.get("embed_thumb", False)))
        self.chk_meta.setChecked(bool(c.get("add_metadata", True)))
        self.chk_audio_only.setChecked(bool(c.get("audio_only", False)))
        ai = self.cmb_audio_fmt.findData(str(c.get("audio_format", "m4a")).lower())
        self.cmb_audio_fmt.setCurrentIndex(max(0, ai))
        self.cmb_audio_fmt.setEnabled(self.chk_audio_only.isChecked())
        self.chk_audio_only.toggled.connect(self.cmb_audio_fmt.setEnabled)
        self.ed_tpl.setText(str(c.get("filename_template") or "%(title).80B [%(id)s]"))
        self.chk_playlist.setChecked(bool(c.get("playlist_all", False)))

    def _save_autopause(self, *_):
        self.cfg["auto_pause_low_speed"] = self.chk_autopause.isChecked()
        self.cfg["low_speed_kbps"] = self.spin_speed.value()
        self.cfg["low_speed_secs"] = self.spin_dur.value()
        self.cfg["rest_secs"] = self.spin_rest.value()
        save_settings(self.cfg)

    def reload_cookies(self):
        cur = self.cfg.get("cookie", "")
        self.cmb_cookie.blockSignals(True)
        self.cmb_cookie.clear()
        for c in list_cookies():
            self.cmb_cookie.addItem(c["name"], c["name"])
        self.cmb_cookie.addItem("（不使用 cookies）", "__none__")
        i = self.cmb_cookie.findData(cur)
        self.cmb_cookie.setCurrentIndex(i if i >= 0 else 0)
        self.cmb_cookie.blockSignals(False)

    # ---------------- 环境 ----------------
    def _refresh_env(self):
        """异步刷新顶栏登录状态 / ffmpeg / Python 信息（不阻塞 GUI）。"""
        self._env_seq = getattr(self, "_env_seq", 0) + 1
        seq = self._env_seq
        cookie = self.cmb_cookie.currentData() or ""
        ff = "ffmpeg 就绪" if find_ffmpeg() else "⚠ ffmpeg 未找到"
        self.lbl_env.setStyleSheet(f"color:{TEXT_DIM};")
        self.lbl_env.setText(f"检测登录状态…　·　{ff}　·　Python {sys.version.split()[0]}")
        w = EnvWorker(cookie, seq)
        w.signals.done.connect(self._apply_env)
        self.pool.start(w)

    def _apply_env(self, result: dict):
        if not isinstance(result, dict) or result.get("seq") != getattr(self, "_env_seq", None):
            return  # 已发起更新的检测，丢弃过期结果
        nav = result.get("nav") or {}
        login = (f"已登录 · {nav.get('uname')}" + ("（大会员）" if nav.get("vip") else "")
                 if nav.get("ok") else "未登录（最高 720P）")
        ff = "ffmpeg 就绪" if find_ffmpeg() else "⚠ ffmpeg 未找到"
        self.lbl_env.setText(f"{login}　·　{ff}　·　Python {sys.version.split()[0]}")
        self.lbl_env.setStyleSheet(
            f"color:{SUCCESS};" if nav.get("ok") else f"color:{WARN};")

    # ---------------- 解析 ----------------
    def on_resolve(self):
        raw = self.url.toPlainText().strip()
        if not raw:
            QMessageBox.information(self, "提示", "请先粘贴链接")
            return
        links = split_links(raw)
        self.btn_resolve.setEnabled(False)
        self.btn_resolve.setText("解析中…")
        self.lbl_hint.setText(f"正在解析 {len(links)} 个链接，请稍候…")
        # 进度条：单链接时不确定进度，多链接时按条数走
        self.prog_resolve.setVisible(True)
        self.prog_resolve.setStyleSheet("")
        if len(links) > 1:
            self.prog_resolve.setRange(0, len(links))
            self.prog_resolve.setValue(0)
            self.prog_resolve.setFormat(f"解析中 0/{len(links)}")
        else:
            self.prog_resolve.setRange(0, 0)  # 不确定进度（滚动条动画）
            self.prog_resolve.setFormat("解析中…")
        w = ResolveWorker(raw, self.cmb_cookie.currentData() or "")
        w.signals.done.connect(self.on_resolved)
        w.signals.failed.connect(self.on_resolve_failed)
        w.signals.progress.connect(self._on_parse_progress)
        self._resolve_total = len(links)
        self.pool.start(w)

    def _on_parse_progress(self, done: int, total: int):
        """解析/展开进度回调。"""
        if not self.prog_resolve.isVisible():
            self.prog_resolve.setVisible(True)
        if total <= 0:
            self.prog_resolve.setRange(0, 0)
            self.prog_resolve.setFormat("解析中…")
            return
        if self.prog_resolve.maximum() != total:
            self.prog_resolve.setRange(0, total)
        val = min(done, total)
        self.prog_resolve.setValue(val)
        self.prog_resolve.setFormat(f"解析中 {val}/{total}")

    def _parse_done_ui(self):
        self.prog_resolve.setVisible(False)
        self.prog_resolve.setRange(0, 1000)
        self.prog_resolve.setValue(0)

    def on_resolve_failed(self, msg: str):
        self.btn_resolve.setEnabled(True)
        self.btn_resolve.setText("解析")
        self.lbl_hint.setText("")
        self._parse_done_ui()
        QMessageBox.critical(self, "解析失败", msg)

    def on_resolved(self, data: dict):
        self.btn_resolve.setEnabled(True)
        self.btn_resolve.setText("解析")
        self._parse_done_ui()
        if data.get("kind") == "favlist-list":
            folders = data.get("items") or []
            if not folders:
                QMessageBox.information(self, "提示", "该账号没有收藏夹")
                return
            names = "\n".join(f"· {f['title']}（{f['count']} 个）" for f in folders)
            QMessageBox.information(
                self, "请指定收藏夹",
                f"这个链接对应多个收藏夹，请在链接里带上 fid：\n\n{names}")
            return
        self.result_meta = data
        self.items = data.get("items") or []
        self.refresh_items(select_all=True)
        errs = data.get("errors") or []
        dropped = data.get("dropped") or 0
        txt = f"解析成功：{data.get('title')} · {len(self.items)} 个条目"
        if dropped:
            txt += f"（已自动去重 {dropped} 个重复项）"
        if errs:
            txt += f"（{len(errs)} 个链接失败）"
        self.lbl_hint.setText(txt)
        if errs:
            QMessageBox.warning(self, "部分链接失败", "\n".join(errs[:5]))

        # 合集提示：单视频 / 批量解析都可能命中，可能涉及多个合集
        extra = data.get("extra") or {}
        seasons = extra.get("seasons") or []
        if extra.get("season") and not seasons:
            seasons = [extra["season"]]
        if seasons:
            self._ask_expand_seasons(seasons, single=(data.get("kind") == "video"))

    def _ask_expand_seasons(self, seasons: list[dict], single: bool):
        """询问是否展开合集。只有一个合并且是单视频时用简单确认，
        否则弹多选框，可以一次勾选多个合集一起展开。"""
        seasons = [s for s in seasons if s.get("season_id")]
        if not seasons:
            return

        # 单视频 + 单个合集：一句话确认就够
        if len(seasons) == 1 and single:
            s = seasons[0]
            text = (f"该视频属于合集《{s.get('title')}》，共 {s.get('ep_count')} 集。\n"
                    f"要展开整个合集吗？")
            if QMessageBox.question(self, "发现合集", text) == QMessageBox.Yes:
                self._expand_seasons([s])
            return

        # 其余情况：多选对话框
        dlg = SeasonPickDialog(seasons, len(self.items), single, self)
        if dlg.exec() != QDialog.Accepted:
            return
        picked = dlg.selected()
        if not picked:
            return
        keep = self.items if dlg.keep_existing() else []
        self._expand_seasons(picked, keep)

    def _expand_seasons(self, seasons: list[dict], keep_items: list[dict] | None = None):
        """在后台展开选中的合集，合并到当前结果列表。"""
        if not seasons:
            return
        self.btn_resolve.setEnabled(False)
        self.btn_resolve.setText("展开中…")
        names = "、".join((s.get("title") or str(s.get("season_id")))[:20] for s in seasons)
        self.lbl_hint.setText(f"正在展开 {len(seasons)} 个合集（{names}），合集较大时需要几十秒…")

        w = SeasonWorker(seasons, self.cmb_cookie.currentData() or "",
                         keep_items=keep_items or [],
                         keep_title=(self.result_meta or {}).get("title") or "")
        w.signals.done.connect(self.on_resolved)
        w.signals.failed.connect(self.on_resolve_failed)
        w.signals.progress.connect(self._on_parse_progress)
        self.pool.start(w)

    # ---------------- 条目列表 ----------------
    def refresh_items(self, select_all: bool = False):
        if select_all:
            for it in self.items:
                it["checked"] = bool(it.get("valid", True))
        kw = self.filter.text().strip().lower()
        self.tbl_items.blockSignals(True)
        self.tbl_items.setRowCount(0)
        rows = [(i, it) for i, it in enumerate(self.items)
                if not kw or kw in (it.get("title") or "").lower()]
        self.tbl_items.setRowCount(len(rows))
        for r, (idx, it) in enumerate(rows):
            chk = QTableWidgetItem()
            chk.setFlags(Qt.ItemIsUserCheckable | Qt.ItemIsEnabled)
            valid = it.get("valid", True)
            # 勾选状态保存在 self.items 里，筛选 / 重建表格都不会丢
            checked = bool(valid and it.get("checked"))
            chk.setCheckState(Qt.Checked if checked else Qt.Unchecked)
            chk.setData(Qt.UserRole, idx)
            self.tbl_items.setItem(r, 0, chk)

            title = it.get("title") or ""
            t = QTableWidgetItem(title)
            t.setData(Qt.UserRole + 1, idx)
            if not valid:
                t.setForeground(QColor("#999"))
                t.setText(f"{title}　[已失效]")
            self.tbl_items.setItem(r, 1, t)

            up = it.get("upper") or ""
            src = it.get("source") or ""
            if src and self.result_meta and self.result_meta.get("kind") == "multi":
                up = f"{src} · {up}" if up else src
            self.tbl_items.setItem(r, 2, QTableWidgetItem(up))
            self.tbl_items.setItem(r, 3, QTableWidgetItem(fmt_dur(it.get("duration"))))
        self.tbl_items.blockSignals(False)
        self.update_sel_label()

    def _checked_indices(self) -> set[int]:
        # 以 self.items 中的勾选标记为准：筛选隐藏的行也保持勾选
        return {i for i, it in enumerate(self.items)
                if it.get("checked") and it.get("valid", True)}

    def update_sel_label(self):
        total = len(self.items)
        n = len(self._checked_indices())
        self.lbl_sel.setText(f"已选 {n} / {total}")
        # 全选框只反映当前筛选后可见的有效行
        visible_valid: list[int] = []
        for r in range(self.tbl_items.rowCount()):
            cell = self.tbl_items.item(r, 0)
            if not cell:
                continue
            idx = cell.data(Qt.UserRole)
            if isinstance(idx, int) and 0 <= idx < len(self.items) \
                    and self.items[idx].get("valid", True):
                visible_valid.append(idx)
        checked_visible = sum(1 for idx in visible_valid if self.items[idx].get("checked"))
        self.chk_all.blockSignals(True)
        if not visible_valid or checked_visible == 0:
            self.chk_all.setCheckState(Qt.Unchecked)
        elif checked_visible == len(visible_valid):
            self.chk_all.setCheckState(Qt.Checked)
        else:
            self.chk_all.setCheckState(Qt.PartiallyChecked)
        self.chk_all.blockSignals(False)

    def on_item_changed(self, item):
        if item.column() == 0:
            idx = item.data(Qt.UserRole)
            if isinstance(idx, int) and 0 <= idx < len(self.items):
                self.items[idx]["checked"] = item.checkState() == Qt.Checked
            self.update_sel_label()

    def on_check_all(self):
        # 对当前筛选可见的有效行：未全选 → 全选；已全选 → 全部取消
        cells: list[tuple[QTableWidgetItem, int]] = []
        for r in range(self.tbl_items.rowCount()):
            cell = self.tbl_items.item(r, 0)
            if not cell:
                continue
            idx = cell.data(Qt.UserRole)
            if isinstance(idx, int) and 0 <= idx < len(self.items) \
                    and self.items[idx].get("valid", True):
                cells.append((cell, idx))
        if not cells:
            return
        target = not all(self.items[idx].get("checked") for _, idx in cells)
        self.tbl_items.blockSignals(True)
        for cell, idx in cells:
            self.items[idx]["checked"] = target
            cell.setCheckState(Qt.Checked if target else Qt.Unchecked)
        self.tbl_items.blockSignals(False)
        self.update_sel_label()

    def _set_all(self, pred):
        self.tbl_items.blockSignals(True)
        for r in range(self.tbl_items.rowCount()):
            it = self.tbl_items.item(r, 0)
            if not it:
                continue
            idx = it.data(Qt.UserRole)
            if not isinstance(idx, int) or not (0 <= idx < len(self.items)):
                continue
            valid = self.items[idx].get("valid", True)
            if not valid:
                it.setCheckState(Qt.Unchecked)
                continue
            cur = Qt.Checked if self.items[idx].get("checked") else Qt.Unchecked
            new = pred(cur)
            on = bool(new == Qt.Checked or new is True)
            self.items[idx]["checked"] = on
            it.setCheckState(Qt.Checked if on else Qt.Unchecked)
        self.tbl_items.blockSignals(False)
        self.update_sel_label()

    def on_invert(self):
        self._set_all(lambda s: Qt.Unchecked if s == Qt.Checked else Qt.Checked)

    def on_valid(self):
        self._set_all(lambda s: Qt.Checked)

    def on_none(self):
        self._set_all(lambda s: Qt.Unchecked)

    # ---------------- 目录 ----------------
    def _on_dir_changed(self):
        """输入框变化后延迟检查可写性，避免每敲一个字符就落盘。"""
        if not hasattr(self, "_dir_timer"):
            self._dir_timer = QTimer(self)
            self._dir_timer.setSingleShot(True)
            self._dir_timer.timeout.connect(self._check_dir_state)
        self._dir_timer.start(450)

    def _check_dir_state(self):
        path = self.ed_dir.text().strip()
        if not path:
            self.lbl_dir_state.setText("")
            self.lbl_dir_state.setToolTip("")
            return
        ok, err = check_writable(path)
        if ok:
            self.lbl_dir_state.setText("✅ 可写")
            self.lbl_dir_state.setStyleSheet(f"color:{SUCCESS};font-size:12px;")
            self.lbl_dir_state.setToolTip(path)
        else:
            self.lbl_dir_state.setText("⚠️ 不可写")
            self.lbl_dir_state.setStyleSheet(f"color:{DANGER};font-size:12px;")
            self.lbl_dir_state.setToolTip(f"{path}\n{err}")

    def on_pick_dir(self):
        start = self.ed_dir.text().strip() or str(Path.home())
        chosen = QFileDialog.getExistingDirectory(
            self, "选择保存目录", start,
            QFileDialog.ShowDirsOnly | QFileDialog.DontResolveSymlinks)
        if not chosen:
            return
        ok, err = check_writable(chosen)
        if not ok:
            # 选到不可写目录：给出可操作的选项，而不是直接拒绝
            msg = QMessageBox(self)
            msg.setIcon(QMessageBox.Warning)
            msg.setWindowTitle("该目录不可写")
            msg.setText(f"这个目录写不进去：\n{chosen}\n\n原因：{err}")
            msg.setInformativeText(
                "可以：\n"
                "· 换一个自己有权限的位置（例如「下载」文件夹里的子目录）\n"
                "· 或点「自动选择」让程序挑一个可用目录")
            btn_auto = msg.addButton("自动选择", QMessageBox.AcceptRole)
            btn_retry = msg.addButton("重新选择…", QMessageBox.ActionRole)
            msg.addButton("取消", QMessageBox.RejectRole)
            msg.exec()
            if msg.clickedButton() is btn_auto:
                alt = find_writable_dir()
                if alt:
                    self.ed_dir.setText(alt)
                    self.statusBar().showMessage(f"已改用可用目录：{alt}", 6000)
                else:
                    QMessageBox.warning(self, "没有可用目录",
                                        "找不到可写的目录，请手动指定一个。")
            elif msg.clickedButton() is btn_retry:
                QTimer.singleShot(0, self.on_pick_dir)
            return
        self.ed_dir.setText(chosen)

    def _open_dir(self):
        raw = self.ed_dir.text().strip() or default_dir()
        p = Path(raw)
        ok, err = check_writable(p)
        if not ok:
            QMessageBox.warning(self, "目录不可用",
                                f"这个目录无法打开或写入：\n{p}\n\n原因：{err}")
            return
        QDesktopServices.openUrl(QUrl.fromLocalFile(str(p)))

    # ---------------- 加入队列 ----------------
    def _sub_for(self, it, picked_items=None) -> str:
        """决定该视频放在哪个子目录。

        规则必须**整批一致**：同一批任务绝不能一部分进子目录、一部分留主目录，
        否则"已存在"检测会找不到之前的文件，导致重复下载。
        """
        meta = self.result_meta or {}
        kind = meta.get("kind")

        if kind in ("favlist", "season", "series", "space"):
            return _sanitize_dir(meta.get("title") or "")

        if kind == "multi":
            # 批量解析：整批统一用一个目录。
            # 只根据实际勾选的那部分条目判断来源；全都来自同一个来源才用来源名，
            # 否则用通用名（否则只勾一个来源也会落到"批量下载"）。
            subset = picked_items if picked_items is not None else (self.items or [])
            sources = {(x.get("source") or "").strip() for x in subset}
            sources.discard("")
            if len(sources) == 1:
                name = next(iter(sources))
                if name:
                    return _sanitize_dir(name)
            return _sanitize_dir("批量下载")

        if kind == "video":
            # 单个视频：多P 归到自己标题的子目录，单P 直接放主目录
            pages = (meta.get("extra") or {}).get("pages") or 0
            if pages > 1:
                return _sanitize_dir(meta.get("title") or "")
            return ""
        return ""

    def _resolve_bad_dir(self, outdir: str, err: str) -> str | None:
        """目录不可写时弹窗让用户处理，返回最终可用目录（None 表示放弃）。"""
        alt = find_writable_dir()
        msg = QMessageBox(self)
        msg.setIcon(QMessageBox.Warning)
        msg.setWindowTitle("目录不可写")
        msg.setText(f"这个目录写不进去：\n{outdir}\n\n原因：{err}")
        info = "换一个有权限的位置，或者"
        if alt:
            info += f"改用程序建议的目录：\n{alt}"
        else:
            info += "手动选择一个目录。"
        msg.setInformativeText(info)
        btn_auto = msg.addButton("用建议目录" if alt else "自动选择",
                                 QMessageBox.AcceptRole) if alt else None
        btn_pick = msg.addButton("重新选择…", QMessageBox.ActionRole)
        msg.addButton("取消", QMessageBox.RejectRole)
        msg.exec()
        if btn_auto is not None and msg.clickedButton() is btn_auto:
            self.ed_dir.setText(alt)
            return alt
        if msg.clickedButton() is btn_pick:
            start = str(Path.home())
            chosen = QFileDialog.getExistingDirectory(
                self, "选择保存目录", start,
                QFileDialog.ShowDirsOnly | QFileDialog.DontResolveSymlinks)
            if chosen:
                ok, _ = check_writable(chosen)
                if ok:
                    self.ed_dir.setText(chosen)
                    return chosen
                QMessageBox.warning(self, "仍然不可写",
                                    f"{chosen}\n\n这个目录也写不进去，请换一个。")
        return None

    def _ensure_ffmpeg(self) -> bool:
        """加入队列前检查 ffmpeg；缺失时明确告知影响并让用户决定。"""
        if find_ffmpeg():
            return True
        r = QMessageBox.warning(
            self, "未找到 ffmpeg",
            "未检测到 ffmpeg。\n\n"
            "B 站高清视频是音视频分离流，需要 ffmpeg 合并；"
            "字幕/封面/元数据嵌入和「仅音频」也需要它。\n\n"
            "请把 ffmpeg.exe 放到程序目录或加入 PATH。\n"
            "仍要继续加入队列吗？（可能只有低清晰度可用或合并失败）",
            QMessageBox.Yes | QMessageBox.No, QMessageBox.No)
        return r == QMessageBox.Yes

    def on_add(self):
        if not self.items:
            QMessageBox.information(self, "提示", "请先解析链接")
            return
        picked = self._checked_indices()
        if not picked:
            QMessageBox.information(self, "提示", "没有勾选任何视频")
            return

        outdir = self.ed_dir.text().strip()
        if not outdir:
            QMessageBox.warning(self, "提示", "请选择保存目录")
            return

        ok, err = check_writable(outdir)
        if not ok:
            fixed = self._resolve_bad_dir(outdir, err)
            if not fixed:
                return
            outdir = fixed
        self._check_dir_state()
        if not self._ensure_ffmpeg():
            return

        cookie_name = self.cmb_cookie.currentData()
        cookie_path = None if cookie_name == "__none__" else resolve_cookie(cookie_name or "")

        allp = self.chk_playlist.isChecked()
        picked_items = [self.items[i] for i in sorted(picked)]
        meta = self.result_meta or {}
        items = []
        seen_bvid: set[str] = set()
        for it in picked_items:
            bvid = it.get("bvid") or ""
            if allp:
                # 下载全部P：按视频去重，每个视频只建一条 playlist 任务，
                # 交给 yt-dlp 展开整个分P列表
                if not bvid or bvid in seen_bvid:
                    continue
                seen_bvid.add(bvid)
                title = it.get("title") or ""
                if meta.get("kind") == "video" and (meta.get("extra") or {}).get("pages", 0) > 1:
                    title = meta.get("title") or title
                items.append({
                    "url": f"https://www.bilibili.com/video/{bvid}",
                    "title": title,
                    "sub": self._sub_for(it, picked_items),
                    "bvid": bvid,
                    "page": 0,
                    "duration": it.get("duration") or 0,
                    "playlist": True,
                })
            else:
                url = it.get("url") or f"https://www.bilibili.com/video/{bvid}"
                if it.get("page"):
                    url = f"https://www.bilibili.com/video/{bvid}?p={it['page']}"
                items.append({
                    "url": url,
                    "title": it.get("title") or "",
                    "sub": self._sub_for(it, picked_items),
                    "bvid": bvid,
                    "page": it.get("page") or 0,
                    "duration": it.get("duration") or 0,
                    "playlist": False,
                })

        # 防重复：队列里已有同 bvid+page 的任务就不再加入
        items, dup_in_queue = self.manager.filter_existing(items)
        if not items:
            QMessageBox.information(
                self, "无需重复下载",
                f"选中的 {len(dup_in_queue)} 个视频已经在下载队列里了。")
            return

        options = {
            "codec": self.cmb_codec.currentData(),
            "quality": self.cmb_quality.currentData(),
            "concurrency": self.cmb_conc.currentData(),
            "download_dir": outdir,
            "filename_template": self.ed_tpl.text().strip() or "%(title).80B [%(id)s]",
            "cookie_path": str(cookie_path) if cookie_path else None,
            "archive": self.chk_archive.isChecked(),
            "skip_existing": self.chk_skip_existing.isChecked(),
            "embed_subs": self.chk_subs.isChecked(),
            "embed_thumb": self.chk_thumb.isChecked(),
            "add_metadata": self.chk_meta.isChecked(),
            "audio_only": self.chk_audio_only.isChecked(),
            "audio_format": self.cmb_audio_fmt.currentData() or "m4a",
        }
        self.cfg.update({
            "codec": options["codec"], "quality": options["quality"],
            "concurrency": options["concurrency"], "download_dir": outdir,
            "cookie": cookie_name if cookie_name != "__none__" else "",
            "filename_template": options["filename_template"],
            "archive": options["archive"],
            "skip_existing": options["skip_existing"],
            "embed_subs": options["embed_subs"],
            "embed_thumb": options["embed_thumb"],
            "add_metadata": options["add_metadata"],
            "audio_only": options["audio_only"],
            "audio_format": options["audio_format"],
            "playlist_all": allp,
        })
        save_settings(self.cfg)

        added = self.manager.add(items, options)
        msg = f"已加入 {len(added)} 个任务"
        if dup_in_queue:
            msg += f"，跳过 {len(dup_in_queue)} 个队列中已有的"
        self.statusBar().showMessage(msg, 5000)
        self._tick()

    # ---------------- Cookies ----------------
    def _open_cookies(self):
        dlg = CookieDialog(self)
        dlg.exec()
        self.reload_cookies()
        self._refresh_env()

    # ---------------- 队列：全局控制 ----------------
    def on_start_all(self):
        n = self.manager.resume_paused()
        self.manager.start()
        self._tick()
        msg = f"队列已开始（恢复 {n} 个暂停任务）" if n else "队列已开始"
        self.statusBar().showMessage(msg, 2500)

    def on_pause_all(self):
        # 真正的暂停全部：停止派发并把正在下载的任务也暂停（保留 .part 断点）
        self.manager.pause()
        ids = self.manager.snapshot_ids()
        snap = {t["id"]: t.get("status") for t in (self.manager.snapshot().get("tasks") or [])}
        for tid in ids:
            if snap.get(tid) == "running":
                self.manager.pause_task(tid)
        self._tick()
        self.statusBar().showMessage("全部任务已暂停（可点「开始全部」继续）", 3000)

    def on_retry_failed(self):
        n = self.manager.retry_failed()
        self._tick()
        self.statusBar().showMessage(f"已重新排队 {n} 个失败任务", 3000)

    def on_clear(self):
        n = self.manager.clear("finished")
        self._tick()
        self.statusBar().showMessage(f"已清除 {n} 个已完成/已取消任务", 3000)

    def _selected_task_ids(self) -> list[str]:
        """当前选中的任务 id（按行号映射回任务）。"""
        ids = []
        for idx in self.tbl_q.selectionModel().selectedRows() if self.tbl_q.selectionModel() else []:
            tid = self._row_task_id.get(idx.row())
            if tid:
                ids.append(tid)
        return ids

    def on_delete_selected(self):
        ids = self._selected_task_ids()
        if not ids:
            QMessageBox.information(self, "提示", "请先在队列里点选要删除的任务（可按住 Ctrl/Shift 多选）")
            return
        if QMessageBox.question(self, "确认", f"删除选中的 {len(ids)} 个任务？\n"
                                             f"（正在下载的任务会被取消，已下载的文件不会删除）") != QMessageBox.Yes:
            return
        for tid in ids:
            self.manager.remove(tid)
        self._tick()
        self.statusBar().showMessage(f"已删除 {len(ids)} 个任务", 3000)

    def on_delete_all(self):
        total = len(self.manager.snapshot().get("tasks") or [])
        if total == 0:
            return
        if QMessageBox.question(self, "确认", f"删除队列里的全部 {total} 个任务？\n"
                                             f"（正在下载的会被取消，已下载的文件不会删除）") != QMessageBox.Yes:
            return
        for tid in list(self.manager.snapshot_ids()):
            self.manager.remove(tid)
        self._tick()
        self.statusBar().showMessage(f"已清空队列（{total} 个任务）", 3000)

    def on_queue_menu(self, pos):
        """队列右键菜单。"""
        from PySide6.QtWidgets import QMenu
        row = self.tbl_q.rowAt(pos.y())
        if row < 0:
            return
        if not self.tbl_q.selectionModel().isRowSelected(row, self.tbl_q.rootIndex()):
            self.tbl_q.selectRow(row)
        ids = self._selected_task_ids()
        if not ids:
            return
        menu = QMenu(self)
        act_toggle = menu.addAction("暂停 / 继续")
        act_cancel = menu.addAction("取消下载")
        act_retry = menu.addAction("重新下载（覆盖）")
        act_open = menu.addAction("打开所在文件夹")
        menu.addSeparator()
        act_up = menu.addAction("上移")
        act_down = menu.addAction("下移")
        menu.addSeparator()
        act_del = menu.addAction("从队列删除")
        chosen = menu.exec(self.tbl_q.viewport().mapToGlobal(pos))
        if chosen is None:
            return
        if chosen is act_toggle:
            snap = {t["id"]: t for t in (self.manager.snapshot().get("tasks") or [])}
            for tid in ids:
                t = snap.get(tid) or {}
                st = t.get("status")
                if st in ("running", "queued"):
                    self.manager.pause_task(tid)
                elif st == "paused":
                    self.manager.resume_task(tid)
        elif chosen is act_cancel:
            for tid in ids:
                self.manager.cancel(tid)
        elif chosen is act_retry:
            blocked = 0
            for tid in ids:
                # 重新下载必须 force=True，否则会被跳过已存在/下载存档直接挡掉
                if not self.manager.retry(tid, force=True):
                    blocked += 1
            if blocked:
                self.statusBar().showMessage(
                    f"{blocked} 个任务正在下载中，请先取消再重试", 4000)
        elif chosen is act_open:
            for tid in ids[:1]:
                self._open_task_folder(tid)
        elif chosen is act_del:
            for tid in ids:
                self.manager.remove(tid)
        elif chosen is act_up:
            for tid in ids:
                self.manager.move(tid, -1)
        elif chosen is act_down:
            for tid in ids:
                self.manager.move(tid, 1)
        self._tick()

    # ---------------- 队列渲染 ----------------
    def _notify_transitions(self, tasks: list[dict]):
        done_now = 0
        new_prev: dict[str, str] = {}
        for t in tasks:
            tid = t["id"]
            st = t.get("status") or ""
            old = self._prev_status.get(tid)
            if not self._first_tick and old is not None and old != "done" and st == "done":
                done_now += 1
            new_prev[tid] = st
        self._prev_status = new_prev
        if self._first_tick:
            self._first_tick = False
            return
        if done_now:
            QApplication.beep()
            self.statusBar().showMessage(f"下载完成：{done_now} 个任务", 5000)
            if not self.isActiveWindow():
                QApplication.alert(self, 3000)
                self._show_tray_message("BiliGet 下载完成", f"{done_now} 个任务已下载完成")

    def _show_tray_message(self, title: str, msg: str):
        if not QSystemTrayIcon.isSystemTrayAvailable():
            return
        if self._tray is None:
            icon = self.windowIcon()
            if icon.isNull():
                icon = self.style().standardIcon(QStyle.SP_ComputerIcon)
            self._tray = QSystemTrayIcon(icon, self)
            self._tray.setToolTip("BiliGet")
            self._tray.activated.connect(self._on_tray_activated)
            self._tray.show()
        self._tray.showMessage(title, msg, QSystemTrayIcon.Information, 4000)

    def _on_tray_activated(self, reason):
        if reason in (QSystemTrayIcon.Trigger, QSystemTrayIcon.DoubleClick):
            self.showNormal()
            self.raise_()
            self.activateWindow()

    def _tick(self):
        snap = self.manager.snapshot()
        tasks = snap.get("tasks") or []
        self._notify_transitions(tasks)
        self.render_queue(tasks, snap)

    def render_queue(self, tasks: list[dict], snap: dict):
        """增量渲染：行数不变时只更新内容，避免每次重建导致按钮丢失/闪动。"""
        key = QUEUE_TABS[self.tab_queue.currentIndex()][0] if hasattr(self, "tab_queue") else "all"
        shown = [t for t in tasks if task_in_tab(t, key)]

        self.tbl_q.blockSignals(True)
        try:
            ids = [t["id"] for t in shown]
            if ids != getattr(self, "_row_ids", None):
                self._rebuild_rows(shown)
                self._row_ids = ids
            for i, t in enumerate(shown):
                self._update_row(i, t)
        finally:
            self.tbl_q.blockSignals(False)

        # 日志刷新独立于可见任务行：当前标签页为空时也要持续显示日志
        self._flush_logs()

        # 标签页上的数量
        for i, (k, label) in enumerate(QUEUE_TABS):
            n = len([t for t in tasks if task_in_tab(t, k)])
            self.tab_queue.setTabText(i, f"{label} {n}" if n else label)

        st = snap.get("stats") or {}
        state = "运行中" if snap.get("running") else "已暂停"
        speed = st.get("speed_total") or 0
        self.lbl_stats.setText(
            f"共 {st.get('total', 0)}　完成 {st.get('done', 0)}　"
            f"下载中 {st.get('running', 0)}　排队 {st.get('queued', 0)}　"
            f"暂停 {st.get('paused', 0)}　失败 {st.get('failed', 0)}　·　"
            f"总速度 {fmt_size(speed)}/s　·　{state}")
        self.btn_start.setEnabled(not snap.get("running"))
        self.btn_pause.setEnabled(bool(snap.get("running")))

        # 休息倒计时
        if snap.get("cooling"):
            left = snap.get("cooldown_left") or 0
            self.lbl_cooling.setText(f"⏸ 网速过低，休息中… {left}s 后自动恢复")
        else:
            self.lbl_cooling.setText("")

    def _on_queue_tab_changed(self, _idx: int):
        self._row_ids = None  # 强制重建
        self._tick()

    def _rebuild_rows(self, tasks: list[dict]):
        # 保留当前选中行，重建后尽量还原
        old_sel = set(self.tbl_q.selectionModel().selectedRows() and
                      [i.row() for i in self.tbl_q.selectionModel().selectedRows()] or [])
        self._row_task_id = {}
        self.tbl_q.clearContents()
        self.tbl_q.setRowCount(len(tasks))
        for i, t in enumerate(tasks):
            self._row_task_id[i] = t["id"]
            self._init_row(i, t)
        if old_sel:
            sel = self.tbl_q.selectionModel()
            for r in old_sel:
                if r < len(tasks):
                    self.tbl_q.selectRow(r)
                    break

    def _init_row(self, r: int, t: dict):
        self.tbl_q.setItem(r, COL_STATUS, QTableWidgetItem(""))
        self.tbl_q.setItem(r, COL_TITLE, QTableWidgetItem(t.get("title") or ""))
        pb = QProgressBar()
        pb.setRange(0, 1000)
        pb.setTextVisible(True)
        pb.setFixedHeight(18)
        self.tbl_q.setCellWidget(r, COL_PROG, pb)
        for c in (COL_SPEED, COL_ETA, COL_SIZE):
            self.tbl_q.setItem(r, c, QTableWidgetItem(""))
        # 操作按钮（闭包捕获任务 id，任务移除后按钮也会随之销毁）
        tid = t["id"]
        w = QWidget()
        h = QHBoxLayout(w)
        h.setContentsMargins(2, 1, 2, 1)
        h.setSpacing(3)
        h.setAlignment(Qt.AlignCenter)
        b_primary = QPushButton("暂停")
        b_primary.setFixedWidth(46)
        b_primary.setProperty("role", "cell")
        b_primary.clicked.connect(lambda _=False, x=tid: self._row_primary_action(x))
        b_cancel = QPushButton("取消")
        b_cancel.setFixedWidth(46)
        b_cancel.setProperty("role", "cell")
        b_cancel.clicked.connect(lambda _=False, x=tid: self._row_cancel_action(x))
        h.addWidget(b_primary)
        h.addWidget(b_cancel)
        w._b1 = b_primary  # type: ignore[attr-defined]
        w._b2 = b_cancel   # type: ignore[attr-defined]
        self.tbl_q.setCellWidget(r, COL_ACT, w)

    def _row_status(self, tid: str) -> str:
        with self.manager.lock:
            t = self.manager.tasks.get(tid)
            return t.status if t else ""

    def _row_primary_action(self, tid: str):
        st = self._row_status(tid)
        if st in ("running", "queued"):
            self.manager.pause_task(tid)
        elif st == "paused":
            self.manager.resume_task(tid)
        elif st in ("done", "skipped"):
            self.manager.retry(tid, force=True)
        elif st in ("failed", "canceled"):
            self.manager.retry(tid)
        self._tick()

    def _row_cancel_action(self, tid: str):
        self.manager.cancel(tid)
        self._tick()

    def _open_task_folder(self, tid: str):
        snap = self.manager.snapshot()
        t = next((x for x in (snap.get("tasks") or []) if x.get("id") == tid), None)
        if not t:
            return
        target: Path | None = None
        fp = t.get("filepath") or ""
        if fp and Path(fp).exists():
            target = Path(fp).parent
        else:
            opts = t.get("options") or {}
            d = opts.get("download_dir") or ""
            if d:
                target = Path(d)
                sub = t.get("sub") or ""
                if sub and (target / sub).exists():
                    target = target / sub
        if not target or not target.exists():
            self.statusBar().showMessage("找不到该任务的文件或保存目录", 3000)
            return
        QDesktopServices.openUrl(QUrl.fromLocalFile(str(target)))

    def _update_row(self, r: int, t: dict):
        status = t.get("status")
        label = t.get("status_label") or status
        color = {"running": PRIMARY, "done": SUCCESS, "failed": DANGER,
                 "paused": WARN, "canceled": TEXT_DIM, "skipped": TEXT_DIM,
                 "queued": "#5A6B85"}.get(status, TEXT)
        it = self.tbl_q.item(r, COL_STATUS)
        if it:
            it.setText(label)
            it.setForeground(QColor(color))
        pb = self.tbl_q.cellWidget(r, COL_PROG)
        if isinstance(pb, QProgressBar):
            pct = 0 if status in ("queued", "canceled") else int((t.get("progress") or 0) * 1000)
            if status in ("done", "skipped"):
                pct = 1000
            pb.setValue(pct)
            pb.setFormat(f"{pct / 10:.1f}%")
            # 只在状态变化时重设样式，避免每帧刷新造成开销
            if getattr(pb, "_tone", None) != status:
                pb._tone = status
                if status == "failed":
                    pb.setStyleSheet(f"QProgressBar::chunk{{background:{DANGER};border-radius:5px;}}")
                elif status in ("done", "skipped"):
                    pb.setStyleSheet(f"QProgressBar::chunk{{background:{SUCCESS};border-radius:5px;}}")
                elif status == "running":
                    pb.setStyleSheet(f"QProgressBar::chunk{{background:{PRIMARY};border-radius:5px;}}")
                else:
                    pb.setStyleSheet(f"QProgressBar::chunk{{background:#9FBDE8;border-radius:5px;}}")
        sp = self.tbl_q.item(r, COL_SPEED)
        if sp:
            sp.setText(f"{fmt_size(t.get('speed'))}/s" if (t.get("speed") or 0) > 0 else "-")
        eta = self.tbl_q.item(r, COL_ETA)
        if eta:
            eta.setText(fmt_dur(t.get("eta")) if (t.get("eta") or 0) > 0 else "-")
        sz = self.tbl_q.item(r, COL_SIZE)
        if sz:
            if status == "failed":
                sz.setText((t.get("error") or "失败")[:40])
                sz.setToolTip(t.get("error") or "")
            elif status == "done":
                sz.setText(fmt_size(t.get("got")))
                sz.setToolTip(t.get("filepath") or "")
            else:
                sz.setText(f"{fmt_size(t.get('got'))} / {fmt_size(t.get('total'))}"
                           if (t.get("total") or 0) > 0 else "--")
                sz.setToolTip("")

        w = self.tbl_q.cellWidget(r, COL_ACT)
        if w is not None and hasattr(w, "_b1"):
            b1 = w._b1
            b2 = w._b2
            if status in ("running", "queued"):
                b1.setText("暂停")
            elif status == "paused":
                b1.setText("继续")
            elif status in ("done", "skipped"):
                b1.setText("重下")
            else:
                b1.setText("重试")
            b2.setEnabled(status in ("running", "queued", "paused"))

    def _flush_logs(self):
        r2 = self.manager.logs_since(self._log_seq)
        if r2["items"]:
            self._log_seq = r2["seq"]
            for x in r2["items"]:
                self.log.appendPlainText(x["msg"])
            sb = self.log.verticalScrollBar()
            sb.setValue(sb.maximum())

    # ---------------- 剪贴板 / 拖拽 / 历史记录 ----------------
    def _append_url_text(self, text: str):
        text = (text or "").strip()
        if not text:
            return
        cur = self.url.toPlainText().strip()
        if text in cur:
            return
        self.url.setPlainText(f"{cur}\n{text}" if cur else text)

    def on_paste_clipboard(self):
        cb = QApplication.clipboard()
        text = cb.text().strip() if cb else ""
        if not text:
            self.statusBar().showMessage("剪贴板为空", 2500)
            return
        self._append_url_text(text)
        self._last_clip = text
        self.statusBar().showMessage("已从剪贴板粘贴", 2500)

    def _check_clipboard(self):
        cb = QApplication.clipboard()
        if not cb:
            return
        txt = cb.text().strip()
        if not txt or txt == self._last_clip:
            return
        self._last_clip = txt
        if len(txt) > 2000:
            return
        import re
        if ("bilibili.com" in txt or "b23.tv" in txt
                or re.search(r"BV[0-9A-Za-z]{10}", txt)):
            self.statusBar().showMessage("剪贴板检测到 B 站链接，可点「粘贴剪贴板」", 4000)

    def dragEnterEvent(self, event):
        md = event.mimeData()
        if md.hasUrls() or md.hasText():
            event.acceptProposedAction()
        else:
            super().dragEnterEvent(event)

    def dropEvent(self, event):
        md = event.mimeData()
        text = ""
        if md.hasUrls():
            text = "\n".join(u.toString() for u in md.urls())
        if not text and md.hasText():
            text = md.text()
        if text.strip():
            self._append_url_text(text)
            event.acceptProposedAction()
        else:
            super().dropEvent(event)

    def _open_history(self):
        dlg = HistoryDialog(self.manager, self)
        dlg.exec()

    def closeEvent(self, ev):
        running = sum(1 for t in self.manager.snapshot().get("tasks", [])
                      if t.get("status") == "running")
        if running:
            r = QMessageBox.question(
                self, "还在下载",
                f"有 {running} 个任务正在下载，确定退出吗？\n（退出后未完成的任务会保留，下次启动可继续）")
            if r != QMessageBox.Yes:
                ev.ignore()
                return
            # 必须真正结束 yt-dlp / ffmpeg 子进程，否则退出后它们会变成孤儿继续写文件
            self.manager.pause_and_stop_children()
        self._save_window_state()
        save_settings(self.cfg)
        self.manager._save_at = 0
        self.manager._maybe_save()
        ev.accept()
