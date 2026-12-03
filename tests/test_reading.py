import contextlib
import io
import os
import sys
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "src"))
sys.path.insert(0, str(Path(__file__).resolve().parent))

import ctx  # noqa: E402
import discord_sync  # noqa: E402
import index  # noqa: E402
import net  # noqa: E402
import out  # noqa: E402
import store  # noqa: E402
import timeparse  # noqa: E402
import trello_sync  # noqa: E402
from fakes import GUILD, FakeDiscord, FakeTrello, msg  # noqa: E402
from test_sync import make_project  # noqa: E402

os.environ["CTX_OFFLINE"] = "1"  # no network and no watcher from the reading commands in tests
os.environ["CTX_NO_WATCH"] = "1"
NOW = datetime.now(timezone.utc).replace(microsecond=0)


def sid(minutes_ago, seq=0):
    return str(discord_sync.snowflake_at(NOW - timedelta(minutes=minutes_ago)) + seq)


class Times(unittest.TestCase):
    def setUp(self):
        self.now = datetime(2026, 12, 1, 15, 30).astimezone()  # a Tuesday

    def p(self, text, end=False):
        return timeparse.parse(text, end=end, now=self.now)

    def test_relative(self):
        self.assertEqual(self.p("3d"), self.now - timedelta(days=3))
        self.assertEqual(self.p("12h"), self.now - timedelta(hours=12))
        self.assertEqual(self.p("2w"), self.now - timedelta(weeks=2))

    def test_days(self):
        self.assertEqual(self.p("today").date().isoformat(), "2026-12-01")
        self.assertEqual(self.p("yesterday").date().isoformat(), "2026-11-30")
        self.assertEqual(self.p("monday").date().isoformat(), "2026-11-30")
        self.assertEqual(self.p("tuesday").date().isoformat(), "2026-12-01")
        self.assertEqual(self.p("last monday").date().isoformat(), "2026-11-23")
        self.assertEqual(self.p("last wednesday", end=True).date().isoformat(), "2026-11-26", "end of that day")
        self.assertEqual(self.p("24 nov").date().isoformat(), "2026-11-24")
        self.assertEqual(self.p("dec 24").date().isoformat(), "2025-12-24", "a future date means last year")
        self.assertEqual(self.p("2026-11-24 14:05").hour, 14)

    def test_window(self):
        start, end = timeparse.window(on="yesterday", now=self.now)
        self.assertEqual(end - start, timedelta(days=1))
        with self.assertRaises(out.Fail):
            timeparse.window(since="today", until="last monday", now=self.now)
        with self.assertRaises(out.Fail):
            self.p("someday")


class Copy(unittest.TestCase):
    """A small synced project, read through the real commands."""

    @classmethod
    def setUpClass(cls):
        cls.tmp = tempfile.TemporaryDirectory()
        cls.p = make_project(cls.tmp.name, people={"Yang": ["Solin"]}, me="Riese")
        d = FakeDiscord()
        d.channel(10, "general")
        d.thread(20, "playtest notes", 10)
        users = {"1": "solin", "2": "zentus", "3": "riese"}
        orig = msg

        def m(mid, ch, author, content, **kw):
            x = orig(mid, ch, author=author, content=content, **kw)
            x["author"]["username"] = users[author]
            x["author"]["global_name"] = None
            return x

        # burst 1 (two hours ago), burst 2 (now), a late reply to burst 1, and a thread
        d.post(10, m(sid(120, 1), 10, "1", "enemies are too much at night 3"))
        d.post(10, m(sid(118, 2), 10, "2", "agreed, the vending machines are broken too"))
        d.post(10, m(sid(5, 3), 10, "2", "morning <@3>, looking at it"))
        d.post(10, m(sid(4, 4), 10, "2", "the drainer is fine", reply_to=sid(118, 2)))
        d.post(20, m(sid(60, 5), 20, "1", "playtest: wave 5 too hard https://trello.com/c/abcdef12"))
        d.post(20, m(sid(59, 6), 20, "3", "noted"))
        t = FakeTrello()
        t.card("C1", 12, "Vending machines", desc=f"see https://discord.com/channels/{GUILD}/10/{sid(118, 2)}", shortLink="abcdef12")
        t.act("A1", "commentCard", (NOW - timedelta(minutes=30)).strftime("%Y-%m-%dT%H:%M:%S.000Z"), card="C1", text="repro'd it")
        t.act("A2", "updateCard", (NOW - timedelta(minutes=20)).strftime("%Y-%m-%dT%H:%M:%S.000Z"), card="C1",
              old={"desc": "old text"})
        t.actions[0]["data"]["card"] = {"id": "C1", "idShort": 12, "name": "Vending machines", "desc": "new text"}
        con = store.connect(cls.p.db_path)
        discord_sync.run(cls.p, con, net.Discord("TOKEN", send=d.send, sleep=lambda s: None), out.Quiet(), now=NOW)
        trello_sync.run(cls.p, con, net.Trello("KEY", "TOKEN", send=t.send, sleep=lambda s: None), out.Quiet(), now=NOW)
        con.execute("INSERT INTO syncs(source, started, finished, ok) VALUES ('discord', ?, ?, 1)", (NOW.isoformat(), NOW.isoformat()))
        index.refresh(con, 30)
        con.commit()
        cls.cwd = os.getcwd()
        os.chdir(cls.tmp.name)

    @classmethod
    def tearDownClass(cls):
        os.chdir(cls.cwd)
        store.close_all()
        cls.tmp.cleanup()

    def run_ctx(self, *args):
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf), contextlib.redirect_stderr(io.StringIO()):
            code = ctx.main(list(args))
        self.assertEqual(code, 0, buf.getvalue())
        return buf.getvalue()

    @property
    def con(self):
        return store.connect(self.p.db_path)  # commands close every connection when they end

    def convo_of(self, mid):
        return self.con.execute("SELECT convo FROM d_messages WHERE id=?", (int(mid),)).fetchone()[0]

    def test_conversation_rules(self):
        burst1, burst2 = self.convo_of(sid(120, 1)), self.convo_of(sid(5, 3))
        self.assertEqual(self.convo_of(sid(118, 2)), burst1)
        self.assertNotEqual(burst1, burst2, "two hours quiet: a new conversation")
        self.assertEqual(self.convo_of(sid(4, 4)), burst1, "a reply joins the conversation it replies to")
        self.assertEqual(self.convo_of(sid(60, 5)), self.convo_of(sid(59, 6)), "a thread is one conversation")

    def test_numbers_stay_when_conversations_grow(self):
        before = self.convo_of(sid(120, 1))
        con = self.con
        con.execute("UPDATE d_channels SET grouped=NULL")
        index.refresh(con, 30)
        self.assertEqual(self.convo_of(sid(120, 1)), before)

    def test_new(self):
        text = self.run_ctx("new", "--since", "3h")
        self.assertIn("#general", text)
        self.assertIn("Yang", text, "people aliases name authors")
        self.assertIn("mentions you", text)
        self.assertIn("#12 Vending machines", text)
        self.assertIn("description edited", text)
        again = self.run_ctx("new")
        self.assertIn("Nothing new", again, "ctx new moves its since forward")

    def test_show_message_card_and_convo(self):
        text = self.run_ctx("show", f"https://discord.com/channels/{GUILD}/10/{sid(118, 2)}")
        self.assertIn(">> ", text)
        self.assertIn("linked from card #12", text)
        card = self.run_ctx("show", "#12")
        self.assertIn("repro'd it", card)
        self.assertIn("links to a message", card)
        self.assertIn("mentioned in c", card, "the thread links to the card")
        self.assertIn("-old text", card)
        self.assertIn("+new text", card)
        n = self.convo_of(sid(60, 5))
        convo = self.run_ctx("show", f"c{n}")
        self.assertIn("playtest notes", convo)
        self.assertIn("links to card #12", convo)

    def test_find_and_from(self):
        text = self.run_ctx("find", "vend")
        self.assertIn("vending machines are broken", text)
        self.assertIn("#12 Vending machines", text)
        self.assertIn("Nothing found", self.run_ctx("find", "vending", "--from", "solin"))
        self.assertIn("enemies", self.run_ctx("find", "enemies", "--from", "Yang", "--in", "general"))
        mine = self.run_ctx("from", "Yang", "--since", "1d")
        self.assertIn("wave 5", mine)
        self.assertNotIn("noted", mine)


    def test_pulse(self):
        import live

        self.assertEqual(self.run_ctx("pulse", "--session", "s1"), "", "the first pulse only sets the baseline")
        con = self.con
        con.execute("INSERT INTO d_messages(id, channel_id, author_id, ts, content, raw) VALUES (?,?,?,?,?,?)",
                    (int(sid(0, 9)), 10, 1, NOW.isoformat(), "one more thing", '{"content": "one more thing"}'))
        con.commit()
        line = self.run_ctx("pulse", "--session", "s1")
        self.assertIn("1 new message in #general (Yang)", line)
        self.assertEqual(self.run_ctx("pulse", "--session", "s1"), "")
        self.assertEqual(self.run_ctx("pulse", "--session", "s2"), "", "each agent session has its own baseline")
        con = self.con
        con.execute("INSERT INTO d_users(id, username, display, bot, raw) VALUES (99, 'ctx', 'ctx', 1, '{}')")
        con.execute("INSERT INTO d_messages(id, channel_id, author_id, ts, content, raw) VALUES (?,?,?,?,?,?)",
                    (int(sid(0, 10)), 10, 99, NOW.isoformat(), "**maps** landed", '{"content": "x"}'))
        con.commit()
        self.assertEqual(self.run_ctx("pulse", "--session", "s1"), "", "the bot's posts (other lanes') are no news")
        self.assertIsNone(live.hook_installed(self.tmp.name))


class CardSummary(unittest.TestCase):
    def summary(self, *acts):
        import json

        import reading

        rows = [{"id": f"a{i}", "type": t, "data": json.dumps({"attachment": {"id": att}}), "member_id": None}
                for i, (t, att) in enumerate(acts)]
        return reading.action_summary(None, rows)

    def test_attachments_added_then_removed_count_as_neither(self):
        add, rm = "addAttachmentToCard", "deleteAttachmentFromCard"
        self.assertEqual(self.summary((add, "x1"), (add, "x2"), (add, "x3"), (add, "x4"), (add, "x5"), (rm, "x5")), "4 attachments")
        self.assertEqual(self.summary((add, "x1"), (rm, "old")), "1 attachment, 1 attachment removed")
        self.assertEqual(self.summary((add, "x1"), (rm, "x1")), "")


if __name__ == "__main__":
    unittest.main()
