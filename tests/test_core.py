# -*- coding: utf-8 -*-
"""核心回归测试：不访问网络、不启动 GUI。"""
from __future__ import annotations

import hashlib
import json
import shutil
import subprocess
import sys
import tempfile
import time
import unittest
import urllib.parse
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from core import downloader as dl  # noqa: E402
from core.bili_api import (MIXIN_KEY_ENC_TAB, BiliClient, BiliError,  # noqa: E402
                           _strip_bad, parse_target)
from core.downloader import DownloadManager, Task, _cleanup_fragments, _find_existing  # noqa: E402


def make_manager(root: Path, ffmpeg: str = "") -> DownloadManager:
    return DownloadManager(
        settings_provider=lambda: {"download_dir": str(root / "out"), "concurrency": 2},
        data_dir=root / "data", python_exe=sys.executable, ffmpeg=ffmpeg)


class CoreTests(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="biliget_test_"))

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)

    # ---------- WBI ----------
    def test_wbi_resign_after_refresh(self):
        c = BiliClient()
        img, sub = "7cd084941338484aae1ad9425b84077c", "4932caff0ff746eab6f01bf08b70ac45"
        c._wbi = (img, sub)
        c._wbi_at = time.time()
        raw = {"mid": "123", "type": "season", "pn": 1}
        signed = c.sign(dict(raw))
        rawk = img + sub
        mixin = "".join(rawk[i] for i in MIXIN_KEY_ENC_TAB if i < len(rawk))[:32]
        p = {k: _strip_bad(v) for k, v in signed.items() if k != "w_rid" and v is not None}
        q = urllib.parse.urlencode(dict(sorted(p.items())))
        self.assertEqual(signed["w_rid"],
                         hashlib.md5((q + mixin).encode("utf-8")).hexdigest())
        # 拿旧签名再签会破坏签名校验
        bad = c.sign(dict(signed))
        p2 = {k: _strip_bad(v) for k, v in bad.items() if k != "w_rid" and v is not None}
        q2 = urllib.parse.urlencode(dict(sorted(p2.items())))
        self.assertNotEqual(bad["w_rid"],
                            hashlib.md5((q2 + mixin).encode("utf-8")).hexdigest())

    # ---------- 链接解析 ----------
    def test_parse_targets(self):
        self.assertEqual(
            parse_target("https://space.bilibili.com/12345/lists/67890?type=season"),
            {"kind": "season", "season_id": 67890, "mid": 12345})
        self.assertEqual(
            parse_target("https://space.bilibili.com/12345/lists/67890?type=series"),
            {"kind": "series", "series_id": 67890, "mid": 12345})
        with self.assertRaises(BiliError):
            parse_target("https://space.bilibili.com/1/favlist?fid=abc")

    # ---------- 队列 / 持久化 ----------
    def test_options_and_paused_persist(self):
        m = make_manager(self.tmp)
        t = Task(id="a", url="u", title="t", bvid="BVA", page=1)
        t.options = {"cookie_path": "C:/c.txt", "skip_existing": False}
        t.status = "paused"
        t.progress = 0.5
        m.tasks[t.id] = t
        m._save_at = 0
        m._maybe_save()
        rows = json.loads((self.tmp / "data" / "queue.json").read_text(encoding="utf-8"))
        self.assertEqual(rows[0]["status"], "paused")
        self.assertEqual(rows[0]["options"]["cookie_path"], "C:/c.txt")
        m2 = make_manager(self.tmp)
        m2.load_saved()
        self.assertEqual(m2.tasks["a"].status, "paused")
        self.assertEqual(m2.tasks["a"].progress, 0.5)
        self.assertEqual(getattr(m2.tasks["a"], "options")["skip_existing"], False)

    def test_retry_force_bypasses_existing(self):
        m = make_manager(self.tmp)
        out = self.tmp / "out"
        out.mkdir(parents=True, exist_ok=True)
        old = out / "标题 [BVF].mp4"
        old.write_bytes(b"x")
        t = Task(id="f", url="u", title="x", bvid="BVF", page=1, status="done")
        t.options = {"download_dir": str(out), "archive": True, "skip_existing": True}
        m.tasks[t.id] = t
        m.start = lambda: None
        self.assertTrue(m.retry("f"))
        self.assertFalse(m.tasks["f"].force)
        cmd = m._build_cmd(m.tasks["f"], dict(t.options), out)
        self.assertNotIn("--force-overwrites", cmd)
        self.assertIn("--download-archive", cmd)
        t.status = "done"
        self.assertTrue(m.retry("f", force=True))
        self.assertTrue(m.tasks["f"].force)
        cmd = m._build_cmd(m.tasks["f"], dict(t.options), out)
        self.assertIn("--force-overwrites", cmd)
        self.assertNotIn("--download-archive", cmd)

    def test_audio_and_frozen_cmd(self):
        m = make_manager(self.tmp, ffmpeg="")
        t = Task(id="a", url="u", title="a")
        cmd = m._build_cmd(t, {"audio_only": True, "audio_format": "mp3"}, self.tmp)
        self.assertEqual(cmd[cmd.index("--format") + 1], "ba[ext=m4a]/ba/b")
        self.assertIn("-x", cmd)
        self.assertEqual(cmd[cmd.index("--audio-format") + 1], "mp3")
        self.assertNotIn("--merge-output-format", cmd)
        self.assertNotIn("--ffmpeg-location", cmd)
        old = getattr(sys, "frozen", False)
        try:
            sys.frozen = True
            self.assertIn("--run-ytdlp", m._ytdlp_prefix())
        finally:
            if old:
                sys.frozen = old
            else:
                del sys.frozen

    def test_pause_task_kills_child(self):
        m = make_manager(self.tmp)
        p = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(30)"],
                             stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True)
        t = Task(id="p", url="u", title="p", status="running")
        with m.lock:
            m.tasks["p"] = t
            m.procs["p"] = p
        self.assertTrue(m.pause_task("p"))
        time.sleep(0.4)
        self.assertIsNotNone(p.poll())
        if p.stdout:
            p.stdout.close()
        self.assertEqual(m.tasks["p"].status, "paused")
        m.start = lambda: None
        self.assertTrue(m.resume_task("p"))
        self.assertEqual(m.tasks["p"].status, "queued")

    def test_history(self):
        m = make_manager(self.tmp)
        t = Task(id="h", url="u", title="历史", bvid="BVH")
        t.filepath = str(self.tmp / "a.mp4")
        t.total = 123
        t.finished = time.time()
        m._record_history(t)
        self.assertEqual(m.get_history()[0]["title"], "历史")
        m2 = make_manager(self.tmp)
        self.assertEqual(len(m2.get_history()), 1)
        m2.clear_history()
        self.assertEqual(m2.get_history(), [])

    def test_fragment_cleanup_and_existing(self):
        out = self.tmp / "files"
        out.mkdir()
        old = time.time() - 100
        def mk(name, size=10):
            f = out / name
            f.write_bytes(b"x" * size)
            import os
            os.utime(f, (old, old))
            return f
        f1 = mk("标题 [BVX_p1].f30016.mp4.part")
        f2 = mk("标题 [BVX].f30016.mp4")
        self.assertEqual(_cleanup_fragments(out, "BVX", 1), 2)
        self.assertFalse(f1.exists() or f2.exists())
        done = self.tmp / "done"
        done.mkdir()
        (done / "标题 [BVY_p5].mp4").write_bytes(b"x")
        self.assertIsNone(_find_existing(done, "BVY", 0))
        (done / "标题 [BVY_p1].mp4").write_bytes(b"x")
        self.assertIsNotNone(_find_existing(done, "BVY", 0))


if __name__ == "__main__":
    unittest.main()
