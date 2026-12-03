import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "src"))
sys.path.insert(0, str(Path(__file__).resolve().parent))

import files  # noqa: E402
import out  # noqa: E402
import store  # noqa: E402
from test_sync import make_project  # noqa: E402

MB = 1024 * 1024


class Compression(unittest.TestCase):
    def test_plans(self):
        info = {"w": 1920, "h": 1080, "duration": 60}
        self.assertIsNone(files.plan_compression({"max_mb": 50}, 10 * MB, info), "small enough: kept as is")
        self.assertEqual(files.plan_compression({"max_height": 720}, 10 * MB, info), (720, None))
        self.assertIsNone(files.plan_compression({"max_height": 1080}, 10 * MB, info))
        h, kbps = files.plan_compression({"max_mb": 50}, 200 * MB, info)
        self.assertEqual(h, 1080)
        self.assertLess(kbps * 60 / 8 / 1024, 50, "aims under the size")
        h, _ = files.plan_compression({"max_mb": 5}, 200 * MB, {"w": 1920, "h": 1080, "duration": 600})
        self.assertLess(h, 1080, "a tight size steps the resolution down")
        h, _ = files.plan_compression({"max_mb": 5, "min_height": 720}, 200 * MB, {"w": 1920, "h": 1080, "duration": 600})
        self.assertEqual(h, 720, "never below min_height")


class Links(unittest.TestCase):
    def test_links_in_text(self):
        got = list(files.links_in("a [doc](https://docs.google.com/document/d/abcdefghijklmnopqrstuvwxyz/edit). "
                                  "https://discord.com/channels/1/2/3 https://trello.com/c/abc <https://x.dev/a.png>"))
        self.assertEqual(got, ["https://docs.google.com/document/d/abcdefghijklmnopqrstuvwxyz/edit", "https://x.dev/a.png"])


class Downloads(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.p = make_project(self.tmp.name, discord={"guild": "100"})
        self.con = store.connect(self.p.db_path)
        c = self.con
        c.execute("INSERT INTO d_channels(id, type, name) VALUES (10, 0, 'general')")
        c.execute("INSERT INTO d_users(id, username) VALUES (1, 'yang')")
        m1 = {"id": "500", "content": "see https://example.com/notes and https://example.com/private",
              "attachments": [{"id": "77", "filename": "clip.png", "url": "https://cdn.example/clip.png", "size": 3}]}
        m2 = {"id": "501", "content": "same page again https://example.com/notes"}
        for m in (m1, m2):
            c.execute("INSERT INTO d_messages(id, channel_id, author_id, ts, content, raw) VALUES (?,?,?,?,?,?)",
                      (int(m["id"]), 10, 1, "2026-11-30T10:00:00+00:00", m["content"], json.dumps(m)))
        c.commit()
        self.orig = files.Fetch.get

        def fake_get(fetch, url, headers=None, dest=None, timeout=60):
            if url.endswith("/private"):
                return 403, {}, None, url
            if url.endswith("clip.png"):
                Path(dest).write_bytes(b"png")
                return 200, {"content-type": "image/png"}, None, url
            return 200, {"content-type": "text/html; charset=utf-8"}, b"<html><title>Playtest notes</title><script>x()</script>" \
                b"<p>Night 3 is too hard</p></html>", url

        files.Fetch.get = fake_get

    def tearDown(self):
        files.Fetch.get = self.orig
        store.close_all()
        self.tmp.cleanup()

    def test_attachments_and_links_end_up_on_disk_with_their_source(self):
        line = files.download(self.p, self.con, out.Quiet())
        self.assertIn("2 saved", line)
        self.assertIn("1 need access", line)
        rows = {r["key"].split(":")[0]: r for r in self.con.execute("SELECT * FROM files")}
        self.assertEqual(self.con.execute("SELECT COUNT(*) FROM files").fetchone()[0], 3, "one page linked twice is one file")
        att = rows["d-att"]
        path = self.p.data / att["path"]
        self.assertEqual(path.read_bytes(), b"png")
        self.assertIn(os.sep + "general" + os.sep, str(path))
        side = json.loads(Path(str(path) + ".ctx.json").read_text(encoding="utf-8"))
        self.assertEqual(side["source"], "https://discord.com/channels/100/10/500")
        self.assertEqual(side["author"], "yang")
        page = self.con.execute("SELECT * FROM files WHERE kind='page' AND status='ok'").fetchone()
        self.assertEqual(page["title"], "Playtest notes")
        text = (self.p.data / page["path"]).read_text(encoding="utf-8")
        self.assertIn("Night 3 is too hard", text)
        self.assertNotIn("x()", text)
        hit = self.con.execute("SELECT rowid FROM f_fts WHERE f_fts MATCH 'night'").fetchone()
        self.assertEqual(hit[0], page["n"], "saved page text is searchable")
        self.assertIsNone(files.download(self.p, self.con, out.Quiet(), retry=False), "nothing left to do")


class YtDlpUpdate(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.stamp = Path(self.tmp.name) / "yt-dlp-update"
        self.calls = []

    def tearDown(self):
        self.tmp.cleanup()

    def run_fake(self, out="", code=0):
        def run(cmd, **kw):
            self.calls.append(cmd)
            return subprocess.CompletedProcess(cmd, code, out, "")
        return run

    def test_once_a_day(self):
        run = self.run_fake("Updated yt-dlp to stable@2026.12.01")
        self.assertEqual(files.update_yt_dlp("C:/tools/yt-dlp.exe", self.stamp, run), "updated yt-dlp, tried again")
        self.assertEqual(self.calls[-1][-1], "-U", "not winget's copy: yt-dlp updates itself")
        self.assertIsNone(files.update_yt_dlp("C:/tools/yt-dlp.exe", self.stamp, run), "already tried today")
        self.assertEqual(len(self.calls), 1)
        os.utime(self.stamp, (0, 0))
        self.assertEqual(files.update_yt_dlp("C:/tools/yt-dlp.exe", self.stamp, self.run_fake("yt-dlp is up to date")),
                         "yt-dlp is up to date")

    def test_failure_updates_then_retries(self):
        tries = []
        results = [{"status": "failed", "kind": "video", "error": "ERROR: Unable to extract", "final": False},
                   {"status": "ok", "kind": "video", "path": "x.mp4"}]
        with mock.patch.object(files.shutil, "which", lambda name: "C:/tools/yt-dlp.exe"),              mock.patch.object(files, "run_yt_dlp", lambda f, row, exe: tries.append(1) or dict(results[len(tries) - 1])),              mock.patch.object(files, "update_yt_dlp", lambda exe: "updated yt-dlp, tried again"):
            res = files.video(None, {"url": "https://youtu.be/x"})
        self.assertEqual((res["status"], len(tries)), ("ok", 2))
        self.assertNotIn("final", res)

    def test_gone_videos_dont_update(self):
        updated = []
        with mock.patch.object(files.shutil, "which", lambda name: "C:/tools/yt-dlp.exe"),              mock.patch.object(files, "run_yt_dlp", lambda f, row, exe: {"status": "failed", "kind": "video",
                                                                          "error": "ERROR: Video unavailable", "final": True}),              mock.patch.object(files, "update_yt_dlp", lambda exe: updated.append(1)):
            res = files.video(None, {"url": "https://youtu.be/x"})
        self.assertEqual((res["status"], updated), ("failed", []))

    def test_missing_yt_dlp_keeps_the_tries(self):
        with mock.patch.object(files.shutil, "which", lambda name: None):
            res = files.video(None, {"url": "https://youtu.be/x"})
        self.assertTrue(res["free_try"])
        self.assertIn("winget install yt-dlp.yt-dlp", res["error"])


if __name__ == "__main__":
    unittest.main()
