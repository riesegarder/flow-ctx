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
        if data is not None:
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
        self.tmp.cleanup()

    def who(self, session="S1", thread=None):
        return post.Who(session=session, thread=thread, cwd=self.tmp.name, transcript=str(self.tr))


class Plans(unittest.TestCase):
    def items(self, *states):
        return [{"content": f"step {i + 1}", "status": s} for i, s in enumerate(states)]

    def test_new_plan_is_listed_whole(self):
        new = post.plan_items("mcp__ccd_turn__update_plan", {"items": self.items("in_progress", "pending")}, None)
        text = post.describe_plan(None, new)
        self.assertIn("📋", text)
        self.assertIn("▶️ **step 1**", text)
        self.assertIn("▫️ step 2", text)

    def test_advance_says_what_finished_and_what_is_next(self):
        old = self.items("completed", "in_progress", "pending", "pending")
        new = post.plan_items("mcp__ccd_turn__update_plan", {"advance": True}, old)
        self.assertEqual([i["status"] for i in new], ["completed", "completed", "in_progress", "pending"])
        text = post.describe_plan(old, new)
        self.assertIn("✅ step 2", text)
        self.assertIn("▶️ **step 3** (3/4)", text)
        self.assertIn("next: step 4", text)
        self.assertNotIn("step 1", text, "only what changed")

    def test_done_and_start_out_of_order(self):
        old = self.items("in_progress", "pending", "pending", "pending")
        new = post.plan_items("x__update_plan", {"done": [2], "start": 4}, old)
        self.assertEqual([i["status"] for i in new], ["pending", "completed", "pending", "in_progress"])

    def test_nothing_changed_posts_nothing(self):
        old = self.items("in_progress", "pending")
        self.assertIsNone(post.describe_plan(old, post.plan_items("x__update_plan", {}, old)))

    def test_advance_without_a_known_plan_is_skipped(self):
        self.assertIsNone(post.plan_items("x__update_plan", {"advance": True}, None))

    def test_last_step_done(self):
        old = self.items("completed", "in_progress")
        new = post.plan_items("x__update_plan", {"advance": True}, old)
        self.assertIn("all 2 steps done", post.describe_plan(old, new))

    def test_todowrite(self):
        new = post.plan_items("TodoWrite", {"todos": [{"content": "a", "status": "in_progress"}]}, None)
        self.assertEqual(new, [{"content": "a", "status": "in_progress"}])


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


class Hooks(Base):
    def hook(self, **h):
        h.setdefault("session_id", "S1")
        h.setdefault("cwd", self.tmp.name)
        h.setdefault("transcript_path", str(self.tr))
        return post.on_hook(self.p, h, self.poster)

    def plan(self, **inp):
        return self.hook(hook_event_name="PostToolUse", tool_name="mcp__ccd_turn__update_plan", tool_input=inp)

    def test_off_sends_nothing_but_keeps_the_plan(self):
        self.assertIsNone(self.plan(items=[{"content": "a", "status": "in_progress"}, {"content": "b", "status": "pending"}]))
        self.assertEqual(self.api.sent, [])
        self.state.update("settings", on=True)
        text = self.plan(advance=True)
        self.assertIn("✅ a", text)
        self.assertIn("▶️ **b**", text)

    def test_plan_steps_and_stop_are_posted(self):
        self.state.update("settings", on=True)
        self.plan(items=[{"content": "a", "status": "in_progress"}])
        stop = self.hook(hook_event_name="Stop")
        self.assertIn("Done: knockback lands.", stop)
        self.assertIn("See the spec.", stop)
        self.assertNotIn("looking", stop, "only the last answer, not text before tool calls")
        self.assertEqual(len(self.api.posts(self.api.threads[0]["id"])), 2)

    def test_other_tools_and_idle_notices_are_ignored(self):
        self.state.update("settings", on=True)
        self.assertIsNone(self.hook(hook_event_name="PostToolUse", tool_name="Bash", tool_input={}))
        self.assertIsNone(self.hook(hook_event_name="Notification", message="Claude is waiting for your input"))
        self.assertIn("permission", self.hook(hook_event_name="Notification", message="Claude needs your permission to use Bash"))

    def test_device_thread_setting_routes_hooks(self):
        self.state.update("settings", on=True, thread="patch 0.4")
        self.plan(items=[{"content": "a", "status": "in_progress"}])
        self.assertEqual(self.api.threads[0]["name"], "patch 0.4")

    def test_on_until_expires(self):
        self.state.update("settings", on=True, until="2000-01-01T00:00:00+00:00")
        self.assertFalse(self.state.is_on())

    def test_stop_while_a_stop_hook_runs_is_skipped(self):
        self.state.update("settings", on=True)
        self.assertIsNone(self.hook(hook_event_name="Stop", stop_hook_active=True))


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
