"""What the 2026-12-03 morning showed: lost channels were silent, `ctx post` with posting off looked like success,
c-numbers differ per device (so threads go by name), and watching a thread needed a hand-made loop."""
import contextlib
import io
import json
import os
import sys
import tempfile
import threading
import unittest
from argparse import Namespace
from datetime import timedelta
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "src"))
sys.path.insert(0, str(Path(__file__).resolve().parent))

import ctx  # noqa: E402
import discord_sync  # noqa: E402
import index  # noqa: E402
import live  # noqa: E402
import net  # noqa: E402
import out  # noqa: E402
import store  # noqa: E402
import view  # noqa: E402
from fakes import NOW, FakeDiscord, msg  # noqa: E402
from test_reading import sid  # noqa: E402
from test_sync import make_project  # noqa: E402

os.environ["CTX_OFFLINE"] = "1"
os.environ["CTX_NO_WATCH"] = "1"


class Gaps(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.p = make_project(self.tmp.name, trello=None)
        self.d = FakeDiscord()
        self.d.channel(10, "general")
        self.d.channel(11, "planning")
        self.d.thread(20, "patch 0.4.1", 10)
        self.d.post(10, msg(sid(30, 1), 10, content="hello"))
        self.d.post(11, msg(sid(20, 2), 11, content="the loadout screen first"))
        self.d.post(20, msg(sid(10, 3), 20, content="riot shield feels heavy"))
        self.d.post(20, msg(sid(9, 4), 20, content="mines can be shot now"))
        self.sync()
        self.cwd = os.getcwd()
        os.chdir(self.tmp.name)

    def tearDown(self):
        os.chdir(self.cwd)
        store.close_all()
        self.tmp.cleanup()

    def sync(self):
        con = store.connect(self.p.db_path)
        stats, _ = discord_sync.run(self.p, con, net.Discord("TOKEN", send=self.d.send, sleep=lambda s: None), out.Quiet(), now=NOW)
        con.execute("INSERT INTO syncs(source, started, finished, ok) VALUES ('discord', ?, ?, 1)", (NOW.isoformat(), NOW.isoformat()))
        index.refresh(con, 30)
        con.commit()
        return stats

    def ctx(self, *args, code=0):
        buf, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(buf), contextlib.redirect_stderr(err):
            try:
                got = ctx.main(list(args))
            except SystemExit as e:
                got = e.code
        self.assertEqual(got, code, buf.getvalue() + err.getvalue())
        return buf.getvalue() + err.getvalue()

    def lose_planning(self):
        self.d.channels = [c for c in self.d.channels if c["name"] != "planning"]  # the bot's role lost View Channel
        return self.sync()

    def test_a_channel_that_goes_is_named_once_by_sync(self):
        self.assertEqual(self.lose_planning()["lost"], ["#planning"])
        self.assertEqual(self.sync()["lost"], [], "said once, when it went")
        lost = store.lost_channels(store.connect(self.p.db_path))
        self.assertEqual([x["name"] for x in lost], ["planning"])
        self.assertTrue(lost[0]["since"])

    def test_searches_say_what_they_couldnt_cover(self):
        self.assertNotIn("not searched", self.ctx("find", "loadout"))
        self.lose_planning()
        self.d.post(11, msg(sid(1, 9), 11, content="the mother goes in hold"))  # said where the bot can't read
        self.sync()
        found = self.ctx("find", "mother")
        self.assertIn("Nothing found", found)
        self.assertIn("not searched: #planning (since ", found)
        self.assertIn("not searched: #planning", self.ctx("new", "--since", "1d"))

    def test_setup_compares_discords_list_with_the_copy(self):
        con = store.connect(self.p.db_path)
        listed = {int(c["id"]) for c in self.d.channels}
        self.assertEqual(store.lost_channels(con, listed), [])
        listed.discard(11)
        self.assertEqual([x["name"] for x in store.lost_channels(con, listed)], ["planning"],
                         "before any sync marks it: setup sees it from Discord's list")

    def test_a_channel_quiet_for_long_isnt_named_forever(self):
        con = store.connect(self.p.db_path)
        con.execute("UPDATE d_channels SET gone=1 WHERE name='planning'")
        con.execute("UPDATE d_messages SET id=id-? WHERE channel_id=11", (discord_sync.snowflake_at(NOW) - discord_sync.snowflake_at(NOW - timedelta(days=60)),))
        con.commit()
        self.assertEqual(store.lost_channels(con), [])

    def test_a_thread_goes_by_its_name(self):
        shown = self.ctx("show", "patch 0.4.1")
        self.assertIn("riot shield feels heavy", shown)
        self.assertIn("mines can be shot now", shown)
        self.assertIn("riot shield", self.ctx("show", "#patch 0.4"))
        self.ctx("show", "no such thread", code=1)

    def test_post_with_posting_off_fails(self):
        self.assertIn("posting is off", self.ctx("post", "status update", code=3))

    def test_print_new_streams_people_not_bots(self):
        con = store.connect(self.p.db_path)
        con.execute("INSERT INTO d_users(id, username, bot) VALUES (900, 'ctx', 1)")
        con.commit()
        base = con.execute("SELECT MAX(id) FROM d_messages").fetchone()[0] + 1000

        def later():
            c = store.connect(self.p.db_path)
            for mid, ch, author, text in ((base, 20, 1, "the mother is too strong"), (base + 1, 20, 900, "bot status"),
                                          (base + 2, 10, 1, "elsewhere")):
                raw = msg(mid, ch, author=str(author), content=text)
                c.execute("INSERT INTO d_messages(id, channel_id, author_id, ts, content, raw) VALUES (?,?,?,?,?,?)",
                          (mid, ch, author, NOW.isoformat(), text, json.dumps(raw)))
            c.commit()

        threading.Timer(0.5, later).start()
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            live.print_new(self.p, con, Namespace(thread="patch 0.4.1", minutes=0.04, every=0.2))
        lines = buf.getvalue().splitlines()
        self.assertIn("patch 0.4.1", lines[0])
        new = [x for x in lines[1:] if not x.startswith("ctx:")]
        self.assertEqual(len(new), 1, lines)
        self.assertIn("the mother is too strong", new[0])
        self.assertTrue(new[0].endswith(f" {view.handle(base)})"), "ends with the m-number `ctx post --reply` takes")
        self.assertLess(len(view.handle(base)), 9)


if __name__ == "__main__":
    unittest.main()
