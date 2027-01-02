# -*- coding: utf-8 -*-
"""CLI 回归测试：不访问网络、不启动 GUI。"""
from __future__ import annotations

import contextlib
import io
import json
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

import cli  # noqa: E402
from core import downloader as dl  # noqa: E402


def run_cli(argv: list[str]) -> tuple[int, str]:
    buf = io.StringIO()
    with contextlib.redirect_stdout(buf):
        rc = cli.main([*argv, "--json"])
    return rc, buf.getvalue()


class CliTests(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="biliget_cli_test_"))

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)

    def test_env_json_subprocess(self):
        r = subprocess.run(
            [sys.executable, str(ROOT / "cli.py"), "env", "--json"],
            stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
            encoding="utf-8", timeout=30,
        )
        self.assertEqual(r.returncode, 0, r.stderr)
        payload = json.loads(r.stdout)
        self.assertTrue(payload["ok"])
        self.assertEqual(payload["command"], "env")
        self.assertEqual(payload["version"], cli.VERSION)
        data = payload["data"]
        for key in ("ffmpeg", "ffprobe", "yt_dlp", "download_dir", "cookies"):
            self.assertIn(key, data)
        self.assertTrue({"found", "path", "version"} <= set(data["ffmpeg"]))

    def test_run_ytdlp_entry_argv(self):
        """冻结版隐藏入口不能把程序名 'yt-dlp' 当成 URL 传给 yt_dlp.main。"""
        r = subprocess.run(
            [sys.executable, str(ROOT / "bili_gui.py"), "--run-ytdlp",
             "--ignore-config", "--no-warnings", "--simulate", "not-a-url"],
            stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True,
            encoding="utf-8", errors="replace", timeout=60,
        )
        out = r.stdout or ""
        self.assertNotIn("asked yt-dlp to download the URL", out)
        self.assertIn("not-a-url", out)

    def test_missing_arg_json_error_and_exit_code(self):
        r = subprocess.run(
            [sys.executable, str(ROOT / "cli.py"), "resolve", "--json"],
            stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
            encoding="utf-8", timeout=30,
        )
        self.assertEqual(r.returncode, 2)
        payload = json.loads(r.stdout)
        self.assertFalse(payload["ok"])
        self.assertEqual(payload["error"]["code"], "invalid_arguments")
        self.assertIn("links", payload["error"]["message"])

    def test_build_task_items_all_pages_and_page_mode(self):
        meta = {
            "kind": "video", "title": "多P测试",
            "extra": {"pages": 2},
        }
        items = [
            {"bvid": "BV1TEST", "page": p, "title": f"第{p}P", "duration": 10 + p,
             "url": f"https://www.bilibili.com/video/BV1TEST?p={p}", "valid": True}
            for p in (1, 2)
        ]
        per_page = cli._build_task_items(meta, items, all_pages=False, force=True)
        self.assertEqual(len(per_page), 2)
        self.assertEqual(per_page[0]["url"], "https://www.bilibili.com/video/BV1TEST?p=1")
        self.assertEqual(per_page[0]["sub"], "多P测试")
        self.assertFalse(per_page[0]["playlist"])
        self.assertTrue(all(t["force"] for t in per_page))

        playlist = cli._build_task_items(meta, items, all_pages=True, force=False)
        self.assertEqual(len(playlist), 1)
        self.assertEqual(playlist[0]["url"], "https://www.bilibili.com/video/BV1TEST")
        self.assertEqual(playlist[0]["page"], 0)
        self.assertEqual(playlist[0]["title"], "多P测试")
        self.assertTrue(playlist[0]["playlist"])

    def test_subdirectory_rules(self):
        fav_meta = {"kind": "favlist", "title": '收藏:夹/名*?'}
        fav_items = [{"bvid": "BVA", "title": "a"}]
        self.assertEqual(cli._sub_for(fav_items[0], fav_items, fav_meta), "收藏_夹_名__")

        multi_single = {
            "kind": "multi",
            "items": [{"bvid": "BVA", "source": "来源一"}, {"bvid": "BVB", "source": "来源一"}],
        }
        self.assertEqual(cli._sub_for(multi_single["items"][0], multi_single["items"], multi_single),
                         "来源一")

        multi_mixed = {
            "kind": "multi",
            "items": [{"bvid": "BVA", "source": "来源一"}, {"bvid": "BVB", "source": "来源二"}],
        }
        self.assertEqual(cli._sub_for(multi_mixed["items"][0], multi_mixed["items"], multi_mixed),
                         "批量下载")

        single_meta = {"kind": "video", "title": "单P", "extra": {"pages": 1}}
        single_items = [{"bvid": "BVC", "page": 1, "title": "单P"}]
        self.assertEqual(cli._sub_for(single_items[0], single_items, single_meta), "")

    def test_select_items_filters(self):
        meta = {
            "kind": "favlist", "title": "收藏夹",
            "items": [
                {"bvid": "BV1", "valid": True},
                {"bvid": "BV2", "valid": True},
                {"bvid": "BV3", "valid": False},
                {"bvid": "BV4", "valid": True},
            ],
        }
        picked, invalid = cli._select_items(meta, ["BV2"], limit=1)
        self.assertEqual([x["bvid"] for x in picked], ["BV2"])
        self.assertEqual(invalid, 1)
        picked2, _ = cli._select_items(meta)
        self.assertEqual([x["bvid"] for x in picked2], ["BV1", "BV2", "BV4"])
        with self.assertRaises(cli.UsageError):
            cli._select_items(meta, limit=0)
        with self.assertRaises(cli.CliError):
            cli._select_items({"kind": "favlist-list", "items": []})

    def test_cookies_add_list_remove_isolated(self):
        data_dir = self.tmp / "data"
        with mock.patch.object(cli, "_data_dir", lambda: data_dir):
            src = self.tmp / "cookies.txt"
            src.write_text("# Netscape HTTP Cookie File\n.bilibili.com\tTRUE\t/\tFALSE\t0\tSESSDATA\tabc\n",
                           encoding="utf-8")
            rc, out = run_cli(["cookies", "add", "testck", str(src)])
            self.assertEqual(rc, 0)
            self.assertTrue(json.loads(out)["ok"])
            target = data_dir / "cookies" / "testck.txt"
            self.assertTrue(target.is_file())

            rc, out = run_cli(["cookies", "list"])
            payload = json.loads(out)
            self.assertEqual(rc, 0)
            names = [c["name"] for c in payload["data"]["cookies"]]
            self.assertIn("testck", names)

            rc, out = run_cli(["cookies", "add", "testck", str(src)])
            self.assertEqual(rc, 1)
            self.assertEqual(json.loads(out)["error"]["code"], "cookie_exists")

            rc, out = run_cli(["cookies", "remove", "testck"])
            self.assertEqual(rc, 0)
            self.assertFalse(target.exists())

    def test_cookies_add_rejects_bad_format(self):
        data_dir = self.tmp / "data"
        with mock.patch.object(cli, "_data_dir", lambda: data_dir):
            src = self.tmp / "bad.txt"
            src.write_text("hello world", encoding="utf-8")
            rc, out = run_cli(["cookies", "add", "bad", str(src)])
            self.assertEqual(rc, 1)
            self.assertEqual(json.loads(out)["error"]["code"], "invalid_cookie_format")

    def test_download_force_json_with_fake_manager(self):
        outdir = self.tmp / "out"
        captured = {}

        class FakeManager:
            def __init__(self, settings_provider, data_dir, python_exe, ffmpeg, on_log=None):
                self.tasks: dict[str, dl.Task] = {}
                captured["data_dir"] = str(data_dir)
                captured["ffmpeg"] = ffmpeg
                self._counter = 0

            def add(self, items, options):
                captured["items"] = [dict(x) for x in items]
                captured["options"] = dict(options)
                added = []
                for it in items:
                    self._counter += 1
                    t = dl.Task(
                        id=f"t{self._counter}", url=it["url"], title=it["title"],
                        sub=it.get("sub") or "", bvid=it.get("bvid") or "",
                        page=int(it.get("page") or 0),
                        playlist=bool(it.get("playlist", False)),
                        force=bool(it.get("force", False)),
                        status="done", progress=1.0, total=123, got=123,
                        filepath=str(outdir / f"file{self._counter}.mp4"),
                        files=[str(outdir / f"file{self._counter}.mp4")],
                        finished=1.0,
                    )
                    t.options = dict(options)
                    self.tasks[t.id] = t
                    added.append(t.public())
                return added

            def snapshot(self):
                return {"tasks": [t.public() for t in self.tasks.values()]}

            def pause_and_stop_children(self):
                pass

        meta = {
            "kind": "video", "title": "测试视频",
            "extra": {"pages": 1},
            "items": [{"bvid": "BVX", "page": 1, "title": "测试视频", "valid": True,
                       "url": "https://www.bilibili.com/video/BVX?p=1"}],
            "count": 1,
        }
        settings = cli._default_settings()
        settings.update({"download_dir": str(outdir), "audio_only": False})
        buf = io.StringIO()
        with mock.patch.object(cli, "_load_settings", lambda: settings), \
             mock.patch.object(cli, "resolve_many", lambda raw, client: meta), \
             mock.patch.object(cli.dl, "DownloadManager", FakeManager), \
             mock.patch.object(cli, "_find_ffmpeg", lambda: "ffmpeg"), \
             contextlib.redirect_stdout(buf):
            rc = cli.main(["download", "https://www.bilibili.com/video/BVX",
                           "--cookie", "none", "--out", str(outdir),
                           "--force", "--json"])
        self.assertEqual(rc, 0, buf.getvalue())
        payload = json.loads(buf.getvalue())
        self.assertTrue(payload["ok"])
        self.assertEqual(payload["command"], "download")
        data = payload["data"]
        self.assertEqual(data["summary"]["done"], 1)
        self.assertTrue(data["options"]["force"])
        self.assertTrue(captured["items"][0]["force"])
        self.assertTrue(data["tasks"][0]["force"])
        self.assertEqual(captured["options"]["download_dir"], str(outdir.resolve()))
        # CLI 使用临时数据目录，不污染 GUI 队列
        self.assertNotEqual(Path(captured["data_dir"]), cli._data_dir())

    def test_downloader_add_honors_force(self):
        m = dl.DownloadManager(
            settings_provider=lambda: {"download_dir": str(self.tmp), "concurrency": 1},
            data_dir=self.tmp / "data", python_exe=sys.executable, ffmpeg="")
        m.start = lambda: None
        added = m.add([{"url": "u", "title": "t", "bvid": "BVF", "page": 1, "force": True}], {})
        self.assertEqual(len(added), 1)
        self.assertTrue(next(iter(m.tasks.values())).force)


if __name__ == "__main__":
    unittest.main()
