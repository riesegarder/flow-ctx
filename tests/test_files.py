import json
import os
import sys
import tempfile
import unittest
from pathlib import Path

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


if __name__ == "__main__":
    unittest.main()
