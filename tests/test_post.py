import json
import shutil
import sys
import tempfile
import unittest
import urllib.parse
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "src"))
sys.path.insert(0, str(Path(__file__).resolve().parent))

import net  # noqa: E402
import out  # noqa: E402
import post  # noqa: E402
from test_sync import make_project  # noqa: E402

GUILD = "100"
CHAN = "50"


class FakeApi:
    """Discord's posting routes: messages, threads from a message, archived threads."""

    def __init__(self, tier=0):
        self.channels = [{"id": CHAN, "name": "dev-log", "type": 0}, {"id": "51", "name": "general", "type": 0}]
        self.threads = []
        self.sent = []
        self.once = {}  # path -> (status, code): answer this once
        self.tier = tier
        self.n = 1000
        self.reactions = {}  # message id -> [{"emoji": {...}, "count": n, "me": bool}], as Discord sends them

    def new_id(self):
        self.n += 1
        return str(self.n)

    def send(self, url, headers, method="GET", data=None):
        assert headers["Authorization"] == "Bot TOKEN"
        path = urllib.parse.urlparse(url).path.replace("/api/v10", "")
        if path in self.once:
            status, code = self.once.pop(path)
            return status, {}, json.dumps({"message": "no", "code": code}).encode()
        body = None
        if data:
            if headers["Content-Type"].startswith("multipart/"):
                body = {"multipart": data}
                start = data.index(b"\r\n\r\n") + 4
                body.update(json.loads(data[start:data.index(b"\r\n--", start)]))
            else:
                body = json.loads(data)
        if method != "GET":
            self.sent.append((method, path, body))
        status, answer = self.route(method, path, body)
        return status, {}, json.dumps(answer).encode()

    def route(self, method, path, body):
        parts = path.strip("/").split("/")
        if path == f"/guilds/{GUILD}/channels":
            return 200, self.channels
        if path == f"/guilds/{GUILD}":
            return 200, {"id": GUILD, "premium_tier": self.tier}
        if path == f"/guilds/{GUILD}/threads/active":
            return 200, {"threads": [t for t in self.threads if not t["archived"]]}
        if parts[0] == "channels" and parts[2:] == ["threads", "archived", "public"]:
            return 200, {"threads": [t for t in self.threads if t["archived"] and t["parent_id"] == parts[1]], "has_more": False}
        if method == "POST" and len(parts) == 5 and parts[2] == "messages" and parts[4] == "threads":
            t = {"id": parts[3], "name": body["name"], "parent_id": parts[1], "archived": False}
            self.threads.append(t)
            return 201, t
        if method == "POST" and parts[2:] == ["messages"]:
            return 200, {"id": self.new_id(), "channel_id": parts[1]}
        if method in ("PUT", "DELETE") and len(parts) == 7 and parts[4] == "reactions" and parts[6] == "@me":
            e = urllib.parse.unquote(parts[5])
            emoji = {"id": e.split(":")[1], "name": e.split(":")[0]} if ":" in e else {"id": None, "name": e}
            rs = self.reactions.setdefault(parts[3], [])
            r = next((r for r in rs if r["emoji"] == emoji), None)
            if method == "PUT" and not (r and r["me"]):
                if not r:
                    r = {"emoji": emoji, "count": 0, "me": False}
                    rs.append(r)
                r["count"] += 1
                r["me"] = True
            if method == "DELETE" and r and r["me"]:
                r["count"] -= 1
                r["me"] = False
                if not r["count"]:
                    rs.remove(r)
            return 204, None
        if method == "GET" and len(parts) == 4 and parts[2] == "messages":
            return 200, {"id": parts[3], "channel_id": parts[1], "reactions": self.reactions.get(parts[3], [])}
        if method == "PATCH" and len(parts) == 2:
            return 200, {"id": parts[1]}
        return 404, {"message": f"no route {method} {path}", "code": 0}

    def posts(self, target=None):
        return [b for m, p, b in self.sent if m == "POST" and p.endswith("/messages") and (target is None or p == f"/channels/{target}/messages")]


def transcript(folder, title, *lines):
    f = Path(folder) / "session.jsonl"
    rows = [{"type": "custom-title", "customTitle": title, "sessionId": "S1"},
            {"type": "user", "message": {"content": "go"}},
            {"type": "assistant", "message": {"content": [{"type": "text", "text": "looking"}, {"type": "tool_use"}]}},
            {"type": "user", "message": {"content": [{"type": "tool_result"}]}},
            *({"type": "assistant", "message": {"content": [{"type": "text", "text": x}]}} for x in lines)]
    f.write_text("\n".join(json.dumps(r, separators=(",", ":")) for r in rows) + "\n", encoding="utf-8")
    return f


class Base(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.p = make_project(self.tmp.name, discord={"guild": GUILD}, post={"channel": "dev-log"})
        self.api = FakeApi()
        self.poster = post.Poster(self.p, api=net.Discord("TOKEN", send=self.api.send, sleep=lambda s: None))
        self.state = post.State(self.p)
        self.tr = transcript(self.tmp.name, "Build bloater knockback", "Done: knockback lands.", "See [the spec](src/a.luau).")

    def tearDown(self):
        import store

        store.close_all()
        self.tmp.cleanup()

    def who(self, session="S1", thread=None):
        return post.Who(session=session, thread=thread, cwd=self.tmp.name, transcript=str(self.tr))


class Text(unittest.TestCase):
    def test_split_keeps_under_the_limit_at_line_ends(self):
        text = "\n".join("line %03d %s" % (i, "x" * 40) for i in range(100))
        parts = post.split(text)
        self.assertGreater(len(parts), 1)
        self.assertTrue(all(len(x) <= post.TEXT_MAX for x in parts))
        self.assertTrue(all(x.startswith("line") for x in parts), "cut at line ends")
        self.assertEqual("\n".join(parts), text)

    def test_local_links_become_text(self):
        self.assertEqual(post.discordify("see [a.luau](src/a.luau:12) and [pr](https://x.dev/1)"),
                         "see a.luau and [pr](https://x.dev/1)")

    def test_on_for(self):
        self.assertEqual(post.parse_for("12h").total_seconds(), 12 * 3600)
        self.assertIsNone(post.parse_for(""))
        with self.assertRaises(out.Fail):
            post.parse_for("tonight")


class Files(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.dir = Path(self.tmp.name)

    def tearDown(self):
        self.tmp.cleanup()

    def file(self, name, size):
        f = self.dir / name
        f.write_bytes(b"x" * size)
        return f

    def test_batches_respect_count_and_size(self):
        small = [self.file(f"s{i}.png", 10) for i in range(12)]
        self.assertEqual([len(b) for b in post.batches(small, 1000)], [10, 2])
        big = [self.file(f"b{i}.png", 600) for i in range(3)]
        self.assertEqual([len(b) for b in post.batches(big, 1000)], [1, 1, 1])

    def test_too_big_is_noted_not_sent(self):
        f = self.file("dump.bin", 2000)
        ready, notes = post.prepare([f], 1000, self.dir / "tmp")
        self.assertEqual(ready, [])
        self.assertIn("dump.bin", notes[0])
        self.assertIn(str(f.resolve()), notes[0])

    def test_missing_file_stops(self):
        with self.assertRaises(out.Fail):
            post.prepare([self.dir / "nope.png"], 1000, self.dir / "tmp")

    def test_multipart_carries_payload_and_files(self):
        body, ctype = post.multipart({"content": "hi"}, [self.file("a;b.png", 3)])
        self.assertIn("boundary=", ctype)
        self.assertIn(b'name="payload_json"', body)
        self.assertIn(b'name="files[0]"; filename="a_b.png"', body)
        self.assertIn(b'"attachments": [{"id": 0, "filename": "a;b.png"}]', body)

    @unittest.skipUnless(shutil.which("ffmpeg") and shutil.which("ffprobe"), "needs ffmpeg")
    def test_video_too_big_to_shrink_sends_a_grid_of_stills(self):
        import subprocess

        clip = self.dir / "clip.mp4"
        subprocess.run(["ffmpeg", "-y", "-v", "error", "-f", "lavfi", "-i", "testsrc=size=320x240:rate=10", "-t", "3",
                        "-pix_fmt", "yuv420p", str(clip)], check=True, timeout=60)
        ready, notes = post.prepare([clip], 100, self.dir / "tmp")  # 100 bytes: no video fits
        self.assertEqual(len(ready), 1)
        self.assertTrue(ready[0].name.endswith(".stills.jpg"))
        self.assertIn("stills from it are attached", notes[0])


class Sending(Base):
    def test_a_session_gets_one_thread_named_after_it(self):
        self.poster.send(self.who(), "hello")
        self.poster.send(self.who(), "again")
        self.assertEqual(len(self.api.threads), 1)
        t = self.api.threads[0]
        self.assertEqual(t["name"], "Build bloater knockback")
        starter = self.api.posts(CHAN)
        self.assertEqual(len(starter), 1, "one starter message in the channel")
        self.assertEqual([b["content"] for b in self.api.posts(t["id"])], ["hello", "again"])

    def test_never_pings_unless_asked(self):
        self.poster.send(self.who(), "@everyone look")
        self.assertTrue(all(b["allowed_mentions"] == {"parse": []} for b in self.api.posts()))

    def test_ping_mentions_only_that_person_once(self):
        self.poster.send(self.who(), "x\n" + "y" * 2500, ping=["77"])
        first, second = self.api.posts()[1:]
        self.assertTrue(first["content"].startswith("<@77>"))
        self.assertEqual(first["allowed_mentions"], {"parse": [], "users": ["77"]})
        self.assertEqual(second["allowed_mentions"], {"parse": []})

    def test_channel_post_skips_threads(self):
        self.poster.send(self.who(), "summary", channel=True)
        self.assertEqual(self.api.threads, [])
        self.assertEqual([b["content"] for b in self.api.posts(CHAN)], ["summary"])

    def test_named_thread_is_shared_and_labelled_by_session(self):
        self.poster.send(self.who("S1", "patch 0.4"), "lane one")
        self.poster.send(self.who("S2", "patch 0.4"), "lane two")
        self.assertEqual(len(self.api.threads), 1)
        self.assertEqual(self.api.threads[0]["name"], "patch 0.4")
        got = [b["content"] for b in self.api.posts(self.api.threads[0]["id"])]
        self.assertEqual(got, ["**Build bloater knockback** · lane one", "**Build bloater knockback** · lane two"])

    def test_named_thread_already_on_discord_is_reused(self):
        self.api.threads.append({"id": "777", "name": "Patch 0.4", "parent_id": CHAN, "archived": True})
        self.poster.send(self.who(thread="patch 0.4"), "hi")
        self.assertEqual(len(self.api.threads), 1)
        self.assertEqual(len(self.api.posts("777")), 1)

    def test_deleted_thread_is_made_again(self):
        self.poster.send(self.who(), "one")
        old = self.api.threads[0]["id"]
        self.api.once[f"/channels/{old}/messages"] = (404, post.UNKNOWN_CHANNEL)
        self.poster.send(self.who(), "two")
        self.assertEqual(len(self.api.threads), 2)
        self.assertEqual([b["content"] for b in self.api.posts(self.api.threads[1]["id"])], ["two"])

    def test_archived_thread_is_reopened(self):
        self.poster.send(self.who(), "one")
        tid = self.api.threads[0]["id"]
        self.api.once[f"/channels/{tid}/messages"] = (400, post.THREAD_ARCHIVED)
        self.poster.send(self.who(), "two")
        self.assertIn(("PATCH", f"/channels/{tid}", {"archived": False}), self.api.sent)
        self.assertEqual(len(self.api.threads), 1)

    def test_files_go_as_attachments(self):
        shot = Path(self.tmp.name) / "shot.png"
        shot.write_bytes(b"png")
        self.poster.send(self.who(), "look", [shot])
        last = self.api.posts()[-1]
        self.assertEqual(last["content"], "look")
        self.assertEqual(last["attachments"], [{"id": 0, "filename": "shot.png"}])

    def test_upload_limit_follows_server_boosts(self):
        self.assertEqual(post.limit_mb(0), 10)
        self.assertEqual(post.limit_mb(2), 50)
        self.assertEqual(self.poster.limit(), 10 * post.MB)


class ByHand(Base):
    def args(self, *text, **kw):
        import argparse

        base = dict(text=list(text), file=None, channel=False, thread=None, ping=None, session="S1", hook=False, on=None,
                    off=False, status=False, mute=None, unmute=None, dry_run=False, long=False, as_=None, reply=None, react=None,
                    unreact=None)
        return argparse.Namespace(**{**base, **kw})

    def test_hooks_post_nothing(self):
        self.state.update("settings", on=True)
        self.assertIsNone(post.cmd_post(self.args(hook=True)))
        self.assertEqual(self.api.sent, [])

    def test_a_transcript_is_refused_before_anything_is_sent(self):
        long = chr(10).join(f"step {i}: did a thing" for i in range(30))
        with self.assertRaises(out.Fail) as got:
            post.cmd_post(self.args(long))
        self.assertIn("status line", str(got.exception))
        with self.assertRaises(out.Fail):
            post.cmd_post(self.args("x" * (post.POST_CHARS + 1)))
        self.assertEqual(self.api.sent, [])

    def test_a_lane_names_itself_in_a_shared_thread(self):
        self.poster.send(post.Who(session="S1", thread="p043", cwd=self.tmp.name, transcript=str(self.tr), name="maps"),
                         "**Maps** landed")
        got = [b["content"] for b in self.api.posts(self.api.threads[0]["id"])]
        self.assertEqual(got, ["**maps** · **Maps** landed"])

    def test_a_muted_session_is_known_by_id(self):
        self.state.update("settings", muted={"S1": "2026-12-04T02:00:00+00:00"})
        self.assertTrue(post.muted(self.state, "S1"))
        self.assertFalse(post.muted(self.state, "S2"))
        self.assertFalse(post.muted(self.state, None))

    def test_on_until_expires(self):
        self.state.update("settings", on=True, until="2000-01-01T00:00:00+00:00")
        self.assertFalse(self.state.is_on())


YANG = 1446000000000482913  # a message from Yang in the thread "yang chat" under #dev-log
ELSEWHERE = 1446000000000111111  # one in a thread under #general


class InTheCopy(Base):
    """#dev-log with the thread "yang chat" in the copy, and #general with one of its own."""

    def setUp(self):
        super().setUp()
        import store

        con = store.connect(self.p.db_path)
        con.executemany("INSERT INTO d_channels(id, parent_id, type, name) VALUES (?,?,?,?)",
                        [(50, None, 0, "dev-log"), (51, None, 0, "general"), (60, 50, 11, "yang chat"), (61, 50, 11, "other"),
                         (70, 51, 11, "off topic")])
        con.executemany("INSERT INTO d_messages(id, channel_id, author_id, ts, content) VALUES (?,?,?,?,?)",
                        [(YANG, 60, 1, "2026-12-04T10:00:00+00:00", "why is the bloater so slow"),
                         (ELSEWHERE, 70, 1, "2026-12-04T10:00:00+00:00", "lunch?"),
                         (1446000000000777001, 50, 1, "2026-12-04T09:00:00+00:00", "in the channel itself")])
        con.commit()

    def reply(self, ref, thread=None):
        return post.find_reply(self.p, ref, self.poster, thread)


class Replies(InTheCopy):
    """`ctx post --reply`: answer someone in their thread instead of posting loose messages."""

    def test_handle_from_print_new_answers_in_its_thread(self):
        self.assertEqual(post.find_reply.__module__, "post")
        from view import handle

        self.assertEqual(handle(YANG), "m482913")
        self.poster.send(post.Who(session="S1", cwd=self.tmp.name, transcript=str(self.tr), name="Riese-bot"),
                         "it waits for the windup", reply=self.reply("m482913"))
        self.assertEqual(self.api.threads, [], "no thread is made: the reply goes where the message is")
        (body,) = self.api.posts("60")
        self.assertEqual(body["content"], "**Riese-bot** · it waits for the windup")
        self.assertEqual(body["message_reference"],
                         {"message_id": str(YANG), "channel_id": "60", "fail_if_not_exists": False, "guild_id": GUILD})
        self.assertEqual(body["allowed_mentions"], {"parse": [], "replied_user": False})

    def test_id_and_link_work_too(self):
        self.assertEqual(self.reply(str(YANG))["channel"], "60")
        got = self.reply(f"https://discord.com/channels/{GUILD}/60/{YANG}")
        self.assertEqual((got["id"], got["channel"], got["name"], got["parent"]), (str(YANG), "60", "yang chat", CHAN))
        with self.assertRaises(out.Fail):
            self.reply(f"https://discord.com/channels/999/60/{YANG}")
        with self.assertRaises(out.Fail):
            self.reply("yesterday's message")

    def test_only_the_first_message_is_the_reply(self):
        shot = Path(self.tmp.name) / "shot.png"
        shot.write_bytes(b"png")
        self.poster.send(self.who(), "x\n" + "y" * 2500, [shot], reply=self.reply("m482913"))
        first, *rest = self.api.posts("60")
        self.assertIn("message_reference", first)
        self.assertTrue(rest and all("message_reference" not in b for b in rest))
        self.assertEqual(rest[-1]["attachments"], [{"id": 0, "filename": "shot.png"}])

    def test_ping_still_pings_but_the_reply_alone_doesnt(self):
        self.poster.send(self.who(), "done", ping=["77"], reply=self.reply("m482913"))
        self.assertEqual(self.api.posts("60")[0]["allowed_mentions"], {"parse": [], "users": ["77"], "replied_user": False})

    def test_outside_the_updates_channel_is_refused(self):
        with self.assertRaises(out.Fail) as got:
            self.poster.send(self.who(), "hi", reply=self.reply(str(ELSEWHERE)))
        self.assertIn("outside #dev-log", str(got.exception))
        with self.assertRaises(out.Fail):
            self.reply("m111111")  # an m-number only looks in #dev-log and its threads
        self.assertEqual(self.api.sent, [])

    def test_thread_must_hold_the_message(self):
        with self.assertRaises(out.Fail) as got:
            self.poster.send(self.who(), "hi", reply=self.reply(str(YANG)), thread="other")
        self.assertIn('not in thread "other"', str(got.exception))
        with self.assertRaises(out.Fail):
            self.reply("m482913", thread="other")
        self.poster.send(self.who(), "hi", reply=self.reply("m482913", thread="Yang Chat"), thread="Yang Chat")
        self.assertEqual(len(self.api.posts("60")), 1)

    def test_channel_reply_goes_in_the_channel(self):
        with self.assertRaises(out.Fail):
            self.poster.send(self.who(), "hi", channel=True, reply=self.reply(str(YANG)))
        self.poster.send(self.who(), "noted", reply=self.reply("m777001"))
        (body,) = self.api.posts(CHAN)
        self.assertEqual(body["content"], "noted", "no lane label in the channel")
        self.assertEqual(body["message_reference"]["channel_id"], CHAN)

    def test_two_messages_with_the_same_digits_need_the_full_id(self):
        import store

        con = store.connect(self.p.db_path)
        con.execute("INSERT INTO d_messages(id, channel_id, author_id, ts) VALUES (?, 61, 1, '2026-12-04T11:00:00+00:00')",
                    (YANG + 10 ** 6,))
        con.commit()
        with self.assertRaises(out.Fail) as got:
            self.reply("m482913")
        self.assertIn("full id", str(got.exception))
        self.assertEqual(self.reply("m482913", thread="yang chat")["id"], str(YANG))


class ReplyByHand(InTheCopy):
    def test_dry_run_shows_the_reference(self):
        import contextlib
        import io
        from unittest import mock

        buf = io.StringIO()
        with contextlib.redirect_stdout(buf), mock.patch.object(post.proj, "load", return_value=self.p):
            post.cmd_post(ByHand.args(self, "on it", dry_run=True, reply="m482913", thread="yang chat", as_="Riese-bot"))
        shown = buf.getvalue()
        self.assertIn("POST /channels/60/messages", shown)
        self.assertIn(f'"message_reference": {{"message_id": "{YANG}", "channel_id": "60"', shown)
        self.assertIn('"replied_user": false', shown)
        self.assertIn("**Riese-bot** · on it", shown)
        self.assertEqual(self.api.sent, [])


class Reactions(InTheCopy):
    """`ctx post --react`: the same message refs as --reply, and the same channel rule."""

    def run_react(self, ref, *emoji, **kw):
        from unittest import mock

        self.state.update("settings", on=True)
        with mock.patch.object(post.proj, "load", return_value=self.p), mock.patch.object(post, "Poster", lambda p, dry=False: self.poster):
            return post.cmd_post(ByHand.args(self, *emoji, react=ref, **kw))

    def puts(self):
        return [path for m, path, _ in self.api.sent if m == "PUT"]

    def test_reacts_with_each_emoji(self):
        import contextlib
        import io

        with contextlib.redirect_stdout(io.StringIO()):
            self.assertEqual(self.run_react("m482913", "👍", "✅ <:pog:123456789>"), 3)
        base = f"/channels/60/messages/{YANG}/reactions/"
        self.assertEqual(self.puts(), [base + "%F0%9F%91%8D/@me", base + "%E2%9C%85/@me", base + "pog:123456789/@me"])
        self.assertEqual(self.api.posts(), [], "a reaction posts nothing")

    def test_same_rules_as_replies(self):
        with self.assertRaises(out.Fail):
            self.run_react(str(ELSEWHERE), "👍")
        with self.assertRaises(out.Fail):
            self.run_react("m482913", "👍", thread="other")
        with self.assertRaises(out.Fail):
            self.run_react("m482913", ":thumbsup:")
        with self.assertRaises(out.Fail):
            self.run_react("m482913")
        with self.assertRaises(out.Fail):
            self.run_react("m482913", "👍", reply="m482913")
        self.assertEqual(self.api.sent, [])

    def test_keycap_digits_are_emoji(self):
        self.assertEqual(post.emoji_path("1\ufe0f\u20e3"), "1%EF%B8%8F%E2%83%A3")

    def test_dry_run_shows_the_route(self):
        import contextlib
        import io
        from unittest import mock

        buf = io.StringIO()
        with contextlib.redirect_stdout(buf), mock.patch.object(post.proj, "load", return_value=self.p):
            post.cmd_post(ByHand.args(self, "👀", dry_run=True, react="m482913"))
        self.assertIn(f"PUT /channels/60/messages/{YANG}/reactions/👀/@me", buf.getvalue())
        self.assertEqual(self.api.sent, [])


class StatusReactions(InTheCopy):
    """`ctx post --status` / `--unreact`: one status reaction per message, swapped as the request moves."""

    def setUp(self):
        import contextlib
        import io

        super().setUp()
        self.state.update("settings", on=True)
        mine = lambda e, n=1: {"emoji": {"id": None, "name": e}, "count": n, "me": True}  # noqa: E731
        self.api.reactions[str(YANG)] = [mine("👍"), mine("🔨", 2), {"emoji": {"id": None, "name": "👀"}, "count": 1, "me": False}]
        self.out = io.StringIO()
        quiet = contextlib.redirect_stdout(self.out)
        quiet.__enter__()
        self.addCleanup(quiet.__exit__, None, None, None)

    def cmd(self, *emoji, **kw):
        from unittest import mock

        with mock.patch.object(post.proj, "load", return_value=self.p), \
                mock.patch.object(post, "Poster", lambda p, dry=False: self.poster):
            return post.cmd_post(ByHand.args(self, *emoji, **kw))

    def on_message(self, me=None):
        return {r["emoji"]["name"]: r["count"] for r in self.api.reactions.get(str(YANG), []) if me is None or r["me"] == me}

    def test_status_leaves_only_the_new_one_from_the_bot(self):
        self.cmd("✅", status="m482913")
        self.assertEqual(self.on_message(me=True), {"✅": 1}, "👍 and 🔨 came off, ✅ went on")
        self.assertEqual(self.on_message(me=False), {"🔨": 1, "👀": 1}, "other people's reactions stay")
        base = f"/channels/60/messages/{YANG}/reactions/"
        self.assertEqual([(m, urllib.parse.unquote(p)) for m, p, _ in self.api.sent],
                         [("DELETE", base + "👍/@me"), ("DELETE", base + "🔨/@me"), ("PUT", base + "✅/@me")])
        self.assertIn("took off 👍 🔨", self.out.getvalue())
        self.assertEqual(self.api.posts(), [], "a status posts nothing")

    def test_status_moves_through_the_steps(self):
        self.api.reactions.clear()
        for step in ("👍", "🔨", "✅"):
            self.cmd(step, status="m482913")
            self.assertEqual(self.on_message(me=True), {step: 1})

    def test_status_already_there_is_left_alone(self):
        self.api.reactions[str(YANG)] = [{"emoji": {"id": None, "name": "✅"}, "count": 1, "me": True}]
        self.cmd("✅", status="m482913")
        self.assertEqual(self.api.sent, [])
        self.assertEqual(self.on_message(me=True), {"✅": 1})

    def test_server_emoji_and_variation_selector_count_as_the_same(self):
        self.assertTrue(post.same_emoji(post.emoji_path("<:pog:123>"), post.reaction_path({"id": "123", "name": "pogger"})))
        self.assertTrue(post.same_emoji(post.emoji_path("❤️"), post.reaction_path({"id": None, "name": "❤"})))
        self.assertFalse(post.same_emoji(post.emoji_path("👍"), post.emoji_path("✅")))
        self.api.reactions[str(YANG)] = [{"emoji": {"id": "123", "name": "pog"}, "count": 1, "me": True}]
        self.cmd("✅", status="m482913")
        self.assertEqual(urllib.parse.unquote(self.api.sent[0][1]), f"/channels/60/messages/{YANG}/reactions/pog:123/@me")

    def test_unreact_all_takes_only_the_bots_own(self):
        self.assertEqual(self.cmd(unreact="m482913"), 2)
        self.assertEqual(self.on_message(), {"🔨": 1, "👀": 1})

    def test_unreact_some(self):
        self.cmd("👍", unreact="m482913")
        self.assertEqual(self.on_message(me=True), {"🔨": 2})
        self.assertEqual([m for m, _, _ in self.api.sent], ["DELETE"])

    def test_unreact_nothing_there(self):
        self.api.reactions.clear()
        self.assertEqual(self.cmd(unreact="m482913"), 0)
        self.assertIn("no reactions", self.out.getvalue())

    def test_same_rules_as_react(self):
        for kw in (dict(status="m482913"), dict(emoji=("✅", "👍"), status="m482913"), dict(emoji=(":tada:",), status="m482913"),
                   dict(emoji=("✅",), status=str(ELSEWHERE)), dict(emoji=("✅",), status="m482913", thread="other"),
                   dict(emoji=("✅",), status="m482913", react="m482913"), dict(emoji=("✅",), status="m482913", reply="m482913"),
                   dict(unreact=str(ELSEWHERE))):
            with self.subTest(kw), self.assertRaises(out.Fail):
                self.cmd(*kw.pop("emoji", ()), **kw)
        self.assertEqual(self.api.sent, [])

    def test_posting_off_sends_nothing(self):
        self.state.update("settings", on=False)
        with self.assertRaises(SystemExit) as e:
            self.cmd("✅", status="m482913")
        self.assertEqual(e.exception.code, 3)
        self.assertEqual(self.api.sent, [])

    def test_dry_run_shows_the_routes(self):
        self.poster = post.Poster(self.p, api=self.poster.api, dry=True)
        self.cmd("✅", status="m482913", dry_run=True)
        printed = self.out.getvalue()
        base = f"/channels/60/messages/{YANG}/reactions/"
        for line in (f"DELETE {base}👍/@me", f"DELETE {base}🔨/@me", f"PUT {base}✅/@me"):
            self.assertIn(line, printed)
        self.assertEqual(self.api.sent, [])
        self.assertEqual(self.on_message(me=True), {"👍": 1, "🔨": 2})

    def test_parser_keeps_status_alone(self):
        import ctx

        a = ctx.parser(["post"]).parse_args(["post", "--status"])
        self.assertEqual((a.status, a.text), ("", []))
        a = ctx.parser(["post"]).parse_args(["post", "--status", "m482913", "✅"])
        self.assertEqual((a.status, a.text), ("m482913", ["✅"]))
        a = ctx.parser(["post"]).parse_args(["post", "--unreact", "m482913"])
        self.assertEqual((a.unreact, a.text), ("m482913", []))

    def test_status_alone_still_reports(self):
        from unittest import mock

        with mock.patch.object(post.proj, "load", return_value=self.p):
            post.cmd_post(ByHand.args(self, status=""))
        self.assertIn("posting: ", self.out.getvalue())
        self.assertEqual(self.api.sent, [])

    def test_skill_tells_agents_to_use_status(self):
        import agents

        self.assertIn("ctx post --status m482913 🔨", agents.SKILL)


class Transcript(unittest.TestCase):
    def test_tail_read_finds_the_last_answer(self):
        with tempfile.TemporaryDirectory() as d:
            f = transcript(d, "T", "final words")
            with open(f, "a", encoding="utf-8") as h:
                h.write("x" * 5000 + "\n")
                h.write(json.dumps({"type": "assistant", "message": {"content": [{"type": "text", "text": "later"}]}},
                                   separators=(",", ":")) + "\n")
            self.assertEqual(post.read_transcript(f)[1], "final words\n\nlater")
            self.assertEqual(post.read_transcript(f, tail=200)[1], "later")


if __name__ == "__main__":
    unittest.main()
