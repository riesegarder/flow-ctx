import json
import subprocess
import sys
import tempfile
import unittest
from datetime import timedelta
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "src"))
sys.path.insert(0, str(Path(__file__).resolve().parent))

import discord_sync  # noqa: E402
import net  # noqa: E402
import out  # noqa: E402
import project as proj  # noqa: E402
import store  # noqa: E402
import trello_sync  # noqa: E402
from fakes import BOT, GUILD, NOW, FakeDiscord, FakeTrello, Stop, msg, sid  # noqa: E402


def make_project(tmp, **cfg):
    base = {"discord": {"guild": GUILD}, "trello": {"board": "abc"}}
    base.update(cfg)
    (Path(tmp) / proj.CONFIG).write_text(json.dumps(base), encoding="utf-8")
    p = proj.Project(Path(tmp) / proj.CONFIG)
    p.data = Path(tmp) / proj.DATA  # tmp is not a git repo; keep it explicit
    p.db_path = p.data / "ctx.db"
    p.ensure_data()
    return p


class Sleeps:
    def __init__(self):
        self.total = 0.0
        self.t = 0.0

    def sleep(self, s):
        self.total += s
        self.t += s

    def clock(self):
        return self.t


def server():
    d = FakeDiscord()
    d.channel(10, "general", last_message_id=None)
    d.channel(11, "art")
    d.channel(12, "mod-logs", overwrites=[{"id": GUILD, "type": 0, "allow": "0", "deny": str(1 << 10)}])
    d.channel(13, "spam")
    d.channel(14, "ideas", type=15)  # forum
    for i in range(250):  # three pages
        d.post(10, msg(sid(30, i), 10, author=str(1 + i % 3), content=f"general {i}"))
    d.post(11, msg(sid(2), 11, content="art"))
    d.post(12, msg(sid(1), 12, content="secret"))
    d.post(13, msg(sid(1), 13, content="spam"))
    d.thread(20, "playtest notes", 10)
    d.post(20, msg(sid(1, 1), 20, author="2", content="enemies are too much"))
    d.post(20, msg(sid(1, 2), 20, author="3", content="agreed", reply_to=sid(1, 1)))
    d.thread(21, "old thread", 10, archived=True, archived_at=(NOW - timedelta(days=40)).isoformat())
    d.post(21, msg(sid(41), 21, content="archived talk"))
    d.thread(22, "vending machines", 14)  # forum post
    d.post(22, msg(22, 22, content="vending machines don't work"))
    return d


class DiscordSync(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.p = make_project(self.tmp.name, discord={"guild": GUILD, "exclude": ["spam"]})
        self.con = store.connect(self.p.db_path)
        self.d = server()
        self.sl = Sleeps()

    def tearDown(self):
        self.con.close()
        self.tmp.cleanup()

    def sync(self, full=False, now=NOW, workers=4):
        api = net.Discord("TOKEN", send=self.d.send, sleep=self.sl.sleep, clock=self.sl.clock)
        stats, name = discord_sync.run(self.p, self.con, api, out.Quiet(), full=full, now=now, workers=workers)
        return stats, api

    def count(self, where="1"):
        return self.con.execute(f"SELECT COUNT(*) FROM d_messages WHERE {where}").fetchone()[0]

    def test_first_sync_reads_everything_readable(self):
        s, _ = self.sync()
        self.assertEqual(self.count("channel_id=10"), 250)
        self.assertEqual(self.count("channel_id=20"), 2)
        self.assertEqual(self.count("channel_id=21"), 1, "archived threads are read")
        self.assertEqual(self.count("channel_id=22"), 1, "forum posts are read")
        self.assertEqual(self.count("channel_id=12"), 0, "no access, not read")
        self.assertEqual(self.count("channel_id=13"), 0, "excluded")
        self.assertEqual(s["new"], 250 + 1 + 2 + 1 + 1)
        self.assertTrue(any("mod-logs" in u and "View Channel" in u for u in s["unreadable"]))
        self.assertFalse(any("spam" in u for u in s["unreadable"]), "excluded is not reported as a problem")
        reply = self.con.execute("SELECT reply_to FROM d_messages WHERE content='agreed'").fetchone()[0]
        self.assertEqual(reply, int(sid(1, 1)))
        self.assertEqual(self.con.execute("SELECT COUNT(*) FROM d_channels WHERE backfill_done=0 AND readable=1 AND type IN (0,11)").fetchone()[0], 0)

    def test_stopped_sync_continues_where_it_was(self):
        self.d.stop_after = 3  # one worker: thread, art, general's first page, then it dies
        with self.assertRaises(Stop):
            self.sync(workers=1)
        partial = self.count()
        self.assertEqual(self.count("channel_id=10"), 100)
        self.d.stop_after = None
        self.d.log.clear()
        s, _ = self.sync()
        self.assertEqual(self.count(), 255)
        self.assertEqual(s["new"], 255 - partial)
        firsts = [q for path, q in self.d.log if path == "/channels/10/messages" and not q.get("before") and not q.get("after")]
        self.assertEqual(firsts, [], "general is not read from the top again")

    def test_later_sync_reads_new_edits_and_deletions(self):
        self.sync()
        self.d.post(10, msg(sid(0, 5), 10, content="new one"))
        self.d.post(20, msg(sid(1, 2), 20, author="3", content="agreed, edited", reply_to=sid(1, 1), edited=NOW.isoformat()))
        del self.d.messages["20"][int(sid(1, 1))]
        del self.d.messages["10"][int(sid(30, 0))]  # older than the recheck window: not noticed by a normal sync
        self.d.log.clear()
        s, _ = self.sync()
        self.assertEqual((s["new"], s["edited"], s["deleted"]), (1, 1, 1))
        self.assertEqual(self.con.execute("SELECT content FROM d_messages WHERE id=?", (int(sid(1, 2)),)).fetchone()[0], "agreed, edited")
        self.assertEqual(self.count("deleted=1"), 1)
        old = [q for path, q in self.d.log if path == "/channels/10/messages"]
        self.assertEqual(len(old), 1, "general: one call for the new message, no history")
        self.assertNotIn("/channels/21/messages", [p for p, _ in self.d.log], "quiet archived thread is not read")
        import index

        index.refresh(self.con, 30)
        before = self.con.execute("SELECT convo FROM d_messages WHERE id=?", (int(sid(1, 2)),)).fetchone()[0]
        self.assertIsNotNone(before)
        self.sync()  # reads the recent window again
        self.assertEqual(self.con.execute("SELECT convo FROM d_messages WHERE id=?", (int(sid(1, 2)),)).fetchone()[0], before,
                         "reading a message again keeps its conversation")
        s, _ = self.sync(full=True)
        self.assertEqual(s["deleted"], 1, "--full finds the old deletion")

    def test_nothing_new_costs_no_message_calls(self):
        self.sync(now=NOW + timedelta(days=30))
        self.d.log.clear()
        self.sync(now=NOW + timedelta(days=30))
        self.assertEqual([p for p, _ in self.d.log if p.endswith("/messages")], [])

    def test_quick_check_reads_only_changed_channels(self):
        self.sync()
        self.d.post(11, msg(sid(0, 7), 11, content="new art"))
        self.d.log.clear()
        api = net.Discord("TOKEN", send=self.d.send, sleep=self.sl.sleep, clock=self.sl.clock)
        s, _ = discord_sync.run(self.p, self.con, api, out.Quiet(), now=NOW, quick=True)
        self.assertEqual(s["new"], 1)
        paths = [p for p, _ in self.d.log]
        self.assertEqual(sorted(paths), sorted([f"/guilds/{GUILD}/channels", f"/guilds/{GUILD}/threads/active", "/channels/11/messages"]))

    def test_waits_out_rate_limits(self):
        self.d.rate_limit_once.add("/channels/10/messages")
        _, api = self.sync()
        self.assertEqual(self.count("channel_id=10"), 250)
        self.assertGreaterEqual(api.waited, 0.5)

    def test_bot_not_in_server(self):
        self.d.guild = None
        orig = self.d.route
        self.d.route = lambda path, q: (404, {"message": "Unknown Guild", "code": 10004}) if path == f"/guilds/{GUILD}" else orig(path, q)
        with self.assertRaises(out.Fail) as e:
            self.sync()
        self.assertIn("not in Discord server", str(e.exception))


class Permissions(unittest.TestCase):
    def test_overwrites(self):
        guild = {"id": "1", "owner_id": "5", "roles": [{"id": "1", "permissions": "0"}, {"id": "7", "permissions": str(1 << 10)}]}
        member = {"user": {"id": BOT}, "roles": ["7"]}
        base = discord_sync.base_permissions(guild, member)
        self.assertEqual(discord_sync.missing(base), ["Read Message History"])
        ch = {"permission_overwrites": [{"id": "7", "allow": str(1 << 16), "deny": "0"}]}
        self.assertEqual(discord_sync.missing(discord_sync.channel_permissions(base, ch, member, "1")), [])
        ch = {"permission_overwrites": [{"id": BOT, "allow": "0", "deny": str(1 << 10)}]}
        self.assertIn("View Channel", discord_sync.missing(discord_sync.channel_permissions(base, ch, member, "1")))
        guild["roles"][1]["permissions"] = str(1 << 3)
        self.assertEqual(discord_sync.base_permissions(guild, member), discord_sync.ALL, "administrator reads all")


class TrelloSync(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.p = make_project(self.tmp.name)
        self.con = store.connect(self.p.db_path)
        self.t = FakeTrello()
        self.t.card("C1", 1, "Vending machines", desc="fix them",
                    checklists=[{"id": "K1", "name": "todo", "pos": 1, "checkItems": [{"id": "I1", "name": "repro", "state": "complete", "pos": 1}]}],
                    attachments=[{"id": "A1", "name": "clip.mp4", "url": "https://x/clip.mp4", "bytes": 5, "isUpload": True}])
        self.t.card("C2", 2, "Old card", closed=True)
        for i in range(1500):  # two pages of history
            day = NOW - timedelta(days=60, minutes=-i)
            self.t.act(f"X{i:05d}", "updateCard", day.strftime("%Y-%m-%dT%H:%M:%S.000Z"), card="C1", old={"desc": "a"})
        self.t.act("COM1", "commentCard", (NOW - timedelta(days=1)).strftime("%Y-%m-%dT%H:%M:%S.000Z"), card="C1", text="looks off")

    def tearDown(self):
        self.con.close()
        self.tmp.cleanup()

    def sync(self, full=False):
        api = net.Trello("KEY", "TOKEN", send=self.t.send, sleep=lambda s: None)
        return trello_sync.run(self.p, self.con, api, out.Quiet(), full=full, now=NOW)

    def test_board_cards_and_history(self):
        s = self.sync()
        self.assertEqual((s["cards"], s["open"], s["actions"]), (2, 1, 1501))
        self.assertEqual(self.con.execute("SELECT state FROM t_check_items WHERE id='I1'").fetchone()[0], "complete")
        self.assertEqual(self.con.execute("SELECT name FROM t_attachments WHERE card_id='C1'").fetchone()[0], "clip.mp4")
        self.assertEqual(self.con.execute("SELECT short FROM t_cards WHERE id='C1'").fetchone()[0], 1)

    def test_later_sync_reads_only_recent_history(self):
        self.sync()
        self.t.log.clear()
        self.t.act("COM2", "commentCard", (NOW - timedelta(hours=1)).strftime("%Y-%m-%dT%H:%M:%S.000Z"), card="C1", text="new")
        self.t.actions = [a for a in self.t.actions if a["id"] != "COM1"]  # deleted comment
        self.t.cards = [c for c in self.t.cards if c["id"] != "C2"]  # deleted card
        s = self.sync()
        self.assertEqual((s["actions"], s["deleted"], s["gone"]), (1, 1, 1))
        calls = [q for path, q in self.t.log if path.endswith("/actions")]
        self.assertEqual(len(calls), 1, "one page: only the last week")
        self.assertEqual(self.con.execute("SELECT deleted FROM t_actions WHERE id='COM1'").fetchone()[0], 1)

    def test_secrets_stay_out_of_urls(self):
        self.sync()  # FakeTrello asserts the key and token are in the header, not the URL


class Worktrees(unittest.TestCase):
    def test_worktrees_share_the_main_checkouts_copy(self):
        with tempfile.TemporaryDirectory() as tmp:
            main = Path(tmp) / "main"
            main.mkdir()
            git = ["git", "-c", "user.name=t", "-c", "user.email=t@t"]
            subprocess.run([*git, "init", "-q"], cwd=main, check=True)
            (main / proj.CONFIG).write_text("{}", encoding="utf-8")
            subprocess.run([*git, "add", "."], cwd=main, check=True)
            subprocess.run([*git, "commit", "-qm", "x"], cwd=main, check=True)
            subprocess.run([*git, "worktree", "add", "-q", str(Path(tmp) / "wt")], cwd=main, check=True)
            p = proj.load(Path(tmp) / "wt")
            self.assertEqual(p.data.resolve(), (main / proj.DATA).resolve())
            self.assertEqual(proj.load(main).data.resolve(), (main / proj.DATA).resolve())


if __name__ == "__main__":
    unittest.main()
