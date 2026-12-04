"""`ctx post`: short status updates an agent sends by hand, to one Discord channel.

The only part of ctx that writes to Discord. It posts only to the channel set under "post" in flow-ctx.json,
pings nobody but the people --ping names, and sends nothing from a device until `ctx post --on` there.
Nothing posts on its own: no hook sends anything (`ctx post --hook` is accepted and does nothing).

  ctx post "text" [-f FILE ...]    into the run's thread (`--on --thread NAME`), else this session's own thread
  ctx post --channel "text"        into the channel itself, e.g. the summary at the end of a run
  ctx post --reply m123456 "text"  answer someone: a Discord reply to their message, in the thread it is in.
                                   Takes the m-number a `ctx watch --print-new` line ends with, a message id or link;
                                   the message must be in the updates channel or one of its threads (and in --thread
                                   if given). It doesn't ping them; only the first of several messages is the reply.
  ctx post --react m123456 👍 [✅]  react to a message: the same m-number, id or link, the same channel rule
  ctx post --unreact m123456 [👍]  take the bot's own reactions off it (no emoji: all of them)
  ctx post --status m123456 ✅     a request's status: the bot's other reactions come off, this one goes on, so the
                                   message shows one (👍 seen → 🔨 working → ✅ done)
  ctx post --on [12h] [--thread NAME] | --off | --status
  ctx post --mute | --unmute       this session posts nothing (a run's coordinator)

A post is a status line, not a transcript: at most 700 characters and 10 lines unless --long (a run's final
summary). The format agents use, one post per event (landed, blocked, a clip, done):
  **<what>** <state> · <evidence: hashes, cases> [· next: <step>]
e.g. ctx post "**Bloater knockback** landed `07248ac..074cf3f` · Bloater 5/5 · clip below" -f clips/bloater.mp4
"""
import json
import mimetypes
import os
import re
import shutil
import subprocess
import sys
import urllib.parse
import uuid
from datetime import datetime, timedelta, timezone
from pathlib import Path

import net
import project as proj
import secret
from out import Fail, die, paint

MB = 1024 * 1024
TEXT_MAX = 2000
POST_CHARS = 700  # a status line, not a transcript; --long lifts both
POST_LINES = 10
FILES_MAX = 10
VIDEO = {".mp4", ".mov", ".mkv", ".webm", ".avi", ".m4v"}
NO_PINGS = {"parse": []}
SUPPRESS_EMBEDS = 1 << 2
TEXT_CHANNELS = {0, 5}
FORUMS = {15, 16}
THREAD_ARCHIVED = 50083
UNKNOWN_CHANNEL = 10003
ARCHIVE_MINUTES = 4320
VIEW, SEND, ATTACH, THREADS, IN_THREADS, REACT = 1 << 10, 1 << 11, 1 << 15, 1 << 35, 1 << 38, 1 << 6
NEEDED = {VIEW: "View Channel", SEND: "Send Messages", ATTACH: "Attach Files", THREADS: "Create Public Threads",
          IN_THREADS: "Send Messages in Threads", REACT: "Add Reactions"}
UNKNOWN_EMOJI = 10014
MISSING_PERMISSIONS = 50013
CUSTOM_EMOJI = re.compile(r"<a?:(\w+):(\d+)>|(\w+):(\d+)")
HOOK_CMD = "ctx post --hook"  # what older settings.json files still run: it posts nothing now

def now():
    return datetime.now(timezone.utc)


def limit_mb(premium_tier):
    return {2: 50, 3: 100}.get(int(premium_tier or 0), 10)


def safe_key(text):
    return re.sub(r"[^\w.-]", "_", str(text))[:80] or "default"


def parse_for(text):
    """'12h', '30m', '2d' -> timedelta, '' -> None (no end)."""
    if not text:
        return None
    m = re.fullmatch(r"\s*(\d+(?:\.\d+)?)\s*(m|min|h|d)\s*", str(text).lower())
    if not m:
        die(f"--on takes how long, like 12h, 90m or 2d (got {text!r})")
    return timedelta(**{{"m": "minutes", "min": "minutes", "h": "hours", "d": "days"}[m.group(2)]: float(m.group(1))})


# ---------------------------------------------------------------- device-local state
class State:
    """.flow-ctx/post/: settings.json (on/off, the channel) and small files per session (its thread, its plan)."""

    def __init__(self, p):
        self.dir = p.ensure_data() / "post"
        self.dir.mkdir(exist_ok=True)

    def read(self, name):
        try:
            return json.loads((self.dir / f"{name}.json").read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return {}

    def write(self, name, data):
        tmp = self.dir / f"{name}.{os.getpid()}.tmp"
        tmp.write_text(json.dumps(data, ensure_ascii=False, indent=1), encoding="utf-8")
        os.replace(tmp, self.dir / f"{name}.json")

    def update(self, name, **kw):
        d = self.read(name)
        d.update(kw)
        self.write(name, d)
        return d

    def is_on(self):
        s = self.read("settings")
        until = s.get("until")
        if not s.get("on"):
            return False
        return not until or now() < datetime.fromisoformat(until)


class Lock:
    """A lock file between processes; a stale one (over a minute old) is taken over."""

    def __init__(self, path, wait=60):
        self.path = Path(path)
        self.wait = wait

    def __enter__(self):
        import time

        end = time.monotonic() + self.wait
        while True:
            try:
                os.close(os.open(self.path, os.O_CREAT | os.O_EXCL | os.O_WRONLY))
                return self
            except FileExistsError:
                try:
                    if time.time() - self.path.stat().st_mtime > 60:
                        self.path.unlink(missing_ok=True)
                        continue
                except OSError:
                    continue
                if time.monotonic() > end:
                    die(f"waited {self.wait}s for {self.path.name}; another ctx post seems stuck (delete it to go on)")
                time.sleep(0.2)

    def __exit__(self, *exc):
        self.path.unlink(missing_ok=True)


# ---------------------------------------------------------------- text
def split(text, n=TEXT_MAX):
    """Discord's 2000 characters per message, cut at line ends where possible."""
    text = (text or "").strip()
    out = []
    while len(text) > n:
        cut = text.rfind("\n", 0, n)
        if cut < n // 2:
            cut = n
        out.append(text[:cut].rstrip())
        text = text[cut:].lstrip("\n")
    if text:
        out.append(text)
    return out


def discordify(md):
    """Markdown from an agent, as Discord shows it: links to local files become their text."""
    return re.sub(r"\[([^\]\n]+)\]\((?!https?://)[^)\s]+\)", r"\1", md or "")


def clip(text, n):
    text = " ".join(str(text or "").split())
    return text if len(text) <= n else text[: n - 1].rstrip() + "…"


# ---------------------------------------------------------------- the session behind a post
def transcript_path(session, given=None):
    if given and Path(given).is_file():
        return Path(given)
    if not session:
        return None
    base = Path(os.environ.get("CLAUDE_CONFIG_DIR") or Path.home() / ".claude") / "projects"
    return next(iter(base.glob(f"*/{session}.jsonl")), None)


def read_transcript(path, tail=None):
    """(session title, the text of its last answer) from a Claude Code transcript. tail: read only the last bytes."""
    title = agent = None
    texts = []
    if not path:
        return None, ""
    with open(path, "rb") as f:
        if tail:
            f.seek(0, 2)
            f.seek(max(0, f.tell() - tail))
            f.readline()
        for raw in f:
            line = raw.decode("utf-8", "replace")
            kind = next((k for k in ("custom-title", "agent-name", "user", "assistant") if f'"type":"{k}"' in line), None)
            if not kind:
                continue
            try:
                e = json.loads(line)
            except ValueError:
                continue
            t = e.get("type")
            if t == "custom-title":
                title = e.get("customTitle") or title
            elif t == "agent-name":
                agent = e.get("agentName") or agent
            elif e.get("isSidechain"):
                continue
            elif t == "user" and not e.get("isMeta"):
                texts = []
            elif t == "assistant":
                for c in (e.get("message") or {}).get("content") or []:
                    if isinstance(c, dict) and c.get("type") == "text" and (c.get("text") or "").strip():
                        texts.append(c["text"].strip())
    return title or agent, "\n\n".join(texts)


def branch(cwd):
    try:
        r = subprocess.run(["git", "rev-parse", "--abbrev-ref", "HEAD"], cwd=cwd, capture_output=True, text=True, timeout=10)
    except (OSError, subprocess.SubprocessError):
        return None
    return r.stdout.strip() if r.returncode == 0 else None


class Who:
    """Which thread a post goes to: one per Claude Code session, or one named thread that several sessions share.
    In a shared thread each message starts with the session's name, so lanes can be told apart."""

    def __init__(self, session=None, thread=None, cwd=None, transcript=None, name=None):
        self.session = session
        self.name = name
        self.named = thread
        self.cwd = cwd or os.getcwd()
        self.transcript = transcript
        self.key = "thread-" + safe_key(thread) if thread else "session-" + safe_key(session) if session else "manual"

    def session_title(self):
        t, _ = read_transcript(transcript_path(self.session, self.transcript)) if self.session else (None, "")
        return t or branch(self.cwd) or (f"session {str(self.session)[:8]}" if self.session else "manual")

    def title(self):
        return self.named or self.session_title()

    def label(self, state):
        """The session's name for messages in a shared thread (read once, then kept)."""
        if not self.named:
            return None
        if self.name:
            return clip(self.name, 60)
        key = "label-" + safe_key(self.session or self.cwd)
        got = state.read(key).get("label")
        if not got:
            got = clip(self.session_title(), 60)
            state.write(key, {"label": got})
        return got

    def intro(self, title):
        where = branch(self.cwd)
        return f"🟢 **{title}**" + (f" · `{where}`" if where and where != title else "") + f" · {datetime.now().strftime('%a %H:%M')}"


# ---------------------------------------------------------------- files
def prepare(paths, limit, tmpdir):
    """(files that fit, notes on the ones left out). Videos over the limit are shrunk with ffmpeg first."""
    ready, notes = [], []
    for path in paths:
        f = Path(path)
        if not f.is_file():
            die(f"no file {path}")
        size = f.stat().st_size
        if size > limit and f.suffix.lower() in VIDEO:
            small = shrink(f, limit, tmpdir)
            if small:
                f, size = small, small.stat().st_size
        if size > limit:
            grid = sheet(f, tmpdir) if f.suffix.lower() in VIDEO else None
            notes.append(f"{f.name} ({size / MB:.0f} MB) is over the {limit // MB} MB upload limit"
                         + ("; stills from it are attached" if grid else "") + f". The full file is on the PC at {Path(path).resolve()}")
            if grid:
                ready.append(grid)
            continue
        ready.append(f)
    return ready, notes


def sheet(path, tmpdir, grid=3):
    """A grid of stills spread over the video (3x3), for a clip that can't be uploaded."""
    import files

    ff, fp = shutil.which("ffmpeg"), shutil.which("ffprobe")
    info = files.probe(fp, path) if ff else None
    if not info:
        return None
    tmpdir.mkdir(parents=True, exist_ok=True)
    out = tmpdir / (path.stem + ".stills.jpg")
    rate = grid * grid / max(info["duration"], 0.1)
    r = subprocess.run([ff, "-y", "-v", "error", "-i", str(path), "-vf", f"fps={rate:.5f},scale=640:-2,tile={grid}x{grid}",
                        "-frames:v", "1", "-q:v", "4", str(out)], capture_output=True, timeout=600)
    return out if r.returncode == 0 and out.exists() else None


def shrink(path, limit, tmpdir):
    import files

    ff, fp = shutil.which("ffmpeg"), shutil.which("ffprobe")
    info = files.probe(fp, path) if ff else None
    if not info:
        return None
    tmpdir.mkdir(parents=True, exist_ok=True)
    out = tmpdir / (path.stem + ".small.mp4")
    for share in (0.85, 0.6, 0.4):
        plan = files.plan_compression({"max_mb": limit / MB * share, "max_height": 1080}, path.stat().st_size, info)
        if not plan:
            return None
        height, kbps = plan
        cmd = [ff, "-y", "-v", "error", "-i", str(path), "-vf", f"scale=-2:{height}", "-c:v", "libx264", "-preset", "veryfast"]
        cmd += ["-b:v", f"{kbps}k", "-maxrate", f"{int(kbps * 1.2)}k", "-bufsize", f"{kbps * 2}k"] if kbps else ["-crf", "26"]
        cmd += ["-c:a", "aac", "-b:a", "96k", "-movflags", "+faststart", str(out)]
        r = subprocess.run(cmd, capture_output=True, timeout=1800)
        if r.returncode == 0 and out.exists() and out.stat().st_size <= limit:
            return out
    return None


def batches(paths, limit):
    """Groups of at most 10 files and `limit` bytes, one message each."""
    out, cur, size = [], [], 0
    for f in paths:
        s = f.stat().st_size
        if cur and (len(cur) >= FILES_MAX or size + s > limit):
            out.append(cur)
            cur, size = [], 0
        cur.append(f)
        size += s
    if cur:
        out.append(cur)
    return out


def multipart(payload, paths):
    b = uuid.uuid4().hex
    payload = {**payload, "attachments": [{"id": i, "filename": f.name} for i, f in enumerate(paths)]}
    parts = []

    def part(disposition, ctype, data):
        parts.append(f"--{b}\r\nContent-Disposition: {disposition}\r\nContent-Type: {ctype}\r\n\r\n".encode() + data + b"\r\n")

    part('form-data; name="payload_json"', "application/json", json.dumps(payload).encode("utf-8"))
    for i, f in enumerate(paths):
        name = re.sub(r"[^\w.\- ]", "_", f.name)
        part(f'form-data; name="files[{i}]"; filename="{name}"', mimetypes.guess_type(f.name)[0] or "application/octet-stream", f.read_bytes())
    return b"".join(parts) + f"--{b}--\r\n".encode(), f"multipart/form-data; boundary={b}"


# ---------------------------------------------------------------- sending
class Poster:
    def __init__(self, p, api=None, dry=False):
        self.p = p
        self.cfg = p.config.get("post") or {}
        if not self.cfg.get("channel"):
            die(f'no channel to post to: set "post": {{"channel": "<name or id>"}} in {proj.CONFIG}')
        self.state = State(p)
        self.dry = dry
        self.api = api
        if not api and not dry:
            token = secret.bot_token(p.discord)
            if not token:
                die(secret.how_to_set(p.discord))
            self.api = net.Discord(token)

    def call(self, method, path, body=None, paths=()):
        if self.dry:
            print(f"{method} {urllib.parse.unquote(path)}" + (f"\n  {json.dumps(body, ensure_ascii=False)}" if body else "")
                  + "".join(f"\n  file: {f} ({f.stat().st_size / MB:.1f} MB)" for f in paths))
            return {"id": "dry-" + uuid.uuid4().hex[:6]}
        if paths:
            data, ctype = multipart(body, paths)
            return self.api.request(method, path, data, ctype)
        return self.api.request(method, path, body)

    def channel(self):
        want = str(self.cfg["channel"]).lstrip("#")
        c = self.state.read("settings").get("channel") or {}
        if c.get("for") == want and c.get("id"):
            return c
        if self.dry:
            hit = copy_channel(self.p, want)
            return {"for": want, "id": hit["id"] if hit else want, "name": hit["name"] if hit else want, "type": 0, "limit_mb": 10}
        g = self.p.discord.get("guild")
        chans = self.api.get(f"/guilds/{g}/channels")
        hit = next((x for x in chans if str(x["id"]) == want), None) or next(
            (x for x in chans if (x.get("name") or "").lower() == want.lower() and x["type"] in TEXT_CHANNELS | FORUMS), None)
        if not hit or hit["type"] not in TEXT_CHANNELS | FORUMS:
            die(f"no text or forum channel #{want} in the server; make it, or fix \"post\": {{\"channel\": ...}} in {proj.CONFIG}")
        guild = self.api.get(f"/guilds/{g}")
        c = {"for": want, "id": str(hit["id"]), "name": hit.get("name"), "type": hit["type"], "limit_mb": limit_mb(guild.get("premium_tier"))}
        self.state.update("settings", channel=c)
        return c

    def limit(self):
        return self.channel()["limit_mb"] * MB

    def thread(self, who):
        c = self.channel()
        s = self.state.read(who.key)
        if s.get("thread") and s.get("channel") == c["id"]:
            return s["thread"]
        with Lock(self.state.dir / (who.key + ".lock")):  # sessions starting together make one thread, not four
            s = self.state.read(who.key)
            if s.get("thread") and s.get("channel") == c["id"]:
                return s["thread"]
            title = clip(who.title(), 100)
            tid = self.find_thread(c, title) if who.named else None
            if not tid:
                intro = {"content": who.intro(title), "allowed_mentions": NO_PINGS}
                if c["type"] in FORUMS:
                    t = self.call("POST", f"/channels/{c['id']}/threads",
                                  {"name": title, "auto_archive_duration": ARCHIVE_MINUTES, "message": intro})
                else:
                    m = self.call("POST", f"/channels/{c['id']}/messages", intro)
                    t = self.call("POST", f"/channels/{c['id']}/messages/{m['id']}/threads",
                                  {"name": title, "auto_archive_duration": ARCHIVE_MINUTES})
                tid = t["id"]
            if not self.dry:
                self.state.write(who.key, {"thread": tid, "channel": c["id"], "name": title, "made": now().isoformat()})
            return tid

    def find_thread(self, c, title):
        """A thread with this name already in the channel (open or archived), so a named thread is made once."""
        if self.dry:
            return None
        g = self.p.discord.get("guild")
        active = self.api.get(f"/guilds/{g}/threads/active").get("threads") or []
        archived = self.api.get(f"/channels/{c['id']}/threads/archived/public", limit=50).get("threads") or []
        return next((str(t["id"]) for t in active + archived
                     if str(t.get("parent_id")) == c["id"] and (t.get("name") or "").lower() == title.lower()), None)

    def react(self, reply, emojis, thread=None):
        """Add the bot's reactions to the message find_reply found (in the updates channel or its threads, and in
        --thread if given). Returns how many were added."""
        self.check_reply(reply, thread=thread)
        for e in emojis:
            self.reaction("PUT", reply, emoji_path(e))
        return len(emojis)

    def unreact(self, reply, emojis=(), thread=None):
        """Take the bot's own reactions off the message: these emoji, or with none every one it put there. Nobody
        else's reactions are touched. Returns the ones taken off (as emoji_path gives them)."""
        self.check_reply(reply, thread=thread)
        gone = [emoji_path(e) for e in emojis] if emojis else self.own_reactions(reply)
        for e in gone:
            self.reaction("DELETE", reply, e)
        return gone

    def set_status(self, reply, emoji, thread=None):
        """Make emoji the bot's only reaction on the message: every other one it put there comes off, then this one
        goes on (left alone if it is there already). Returns the ones taken off."""
        self.check_reply(reply, thread=thread)
        want = emoji_path(emoji)
        have = self.own_reactions(reply)
        gone = [e for e in have if not same_emoji(e, want)]
        for e in gone:
            self.reaction("DELETE", reply, e)
        if len(gone) == len(have):
            self.reaction("PUT", reply, want)
        return gone

    def reaction(self, method, reply, e):
        """PUT or DELETE the bot's own reaction e (URL-encoded, as emoji_path gives it), reopening an archived thread."""
        path = f"/channels/{reply['channel']}/messages/{reply['id']}/reactions/{e}/@me"
        body = b"" if method == "PUT" else None  # PUT goes with an empty body, so Content-Length: 0
        try:
            try:
                self.call(method, path, body)
            except net.ApiError as err:
                if err.code != THREAD_ARCHIVED:
                    raise
                self.call("PATCH", f"/channels/{reply['channel']}", {"archived": False})
                self.call(method, path, body)
        except net.ApiError as err:
            if err.code == UNKNOWN_EMOJI:
                die(f"Discord doesn't know the emoji {urllib.parse.unquote(e)!r}: give the emoji itself (👍) or a server "
                    "emoji as <:name:id>")
            if err.code == MISSING_PERMISSIONS:
                die("the bot may not react there: give it Add Reactions in the updates channel (`ctx setup` checks it)")
            raise

    def own_reactions(self, reply):
        """The reactions the bot itself put on the message, as emoji_path gives them, read from Discord (the copy
        doesn't keep reactions). A dry run reads too when the bot token is on this device; without it, it can't tell."""
        api = self.api
        if api is None:
            token = secret.bot_token(self.p.discord)
            if not token:
                print(f"GET /channels/{reply['channel']}/messages/{reply['id']}  (no bot token here: a dry run can't see "
                      "the bot's reactions; each would be taken off with DELETE …/reactions/<emoji>/@me)")
                return []
            api = net.Discord(token)
        try:
            m = api.get(f"/channels/{reply['channel']}/messages/{reply['id']}")
        except net.ApiError as err:
            if err.status == 404:
                die(f"message {reply['id']} isn't on Discord any more (deleted?). Nothing changed.")
            if err.status == 403:
                die("the bot can't read that message: give it Read Message History in the updates channel")
            raise
        return [reaction_path(r.get("emoji") or {}) for r in m.get("reactions") or [] if r.get("me")]

    def check_reply(self, reply, channel=False, thread=None):
        """Stop unless the message replied to is in the updates channel or one of its threads (and in --thread, or the
        channel itself with --channel): a reply goes where its message is, and ctx writes nowhere else."""
        c = self.channel()
        home = c["id"] if str(c["id"]).isdigit() else None  # a dry run without the copy doesn't know the channel's id
        where = f"thread \"{reply['name']}\"" if reply["parent"] else f"#{reply['name']}"
        if home and reply["channel"] != home and reply["parent"] != home:
            die(f"message {reply['id']} is in {where}, outside #{c['name']}: ctx posts only there and in its threads. Nothing sent.")
        if channel and reply["parent"]:
            die(f"--channel, but message {reply['id']} is in {where}; leave out --channel to reply there. Nothing sent.")
        if thread and not channel:
            known = self.state.read("thread-" + safe_key(thread)).get("thread")
            if reply["channel"] != known and (reply["name"] or "").lower() != thread.strip().lower():
                die(f"message {reply['id']} is in {where}, not in thread \"{thread}\"; leave out --thread to reply where it is. Nothing sent.")

    def message(self, target, content, paths=(), ping=(), reply=None):
        body = {"content": content, "allowed_mentions": {"parse": [], "users": list(ping)} if ping else dict(NO_PINGS), "flags": SUPPRESS_EMBEDS}
        if reply:
            body["message_reference"] = {"message_id": reply["id"], "channel_id": target, "fail_if_not_exists": False}
            if self.p.discord.get("guild"):
                body["message_reference"]["guild_id"] = str(self.p.discord["guild"])
            body["allowed_mentions"]["replied_user"] = False  # a reply doesn't ping its author; --ping still does
        try:
            return self.call("POST", f"/channels/{target}/messages", body, paths)
        except net.ApiError as e:
            if e.code != THREAD_ARCHIVED:
                raise
        self.call("PATCH", f"/channels/{target}", {"archived": False})
        return self.call("POST", f"/channels/{target}/messages", body, paths)

    def send(self, who, text="", paths=(), channel=False, ping=(), reply=None, thread=None):
        """Post text and files to the session's thread (or the channel). ping: user ids to mention, the only pings
        ctx ever sends. reply: the message to answer (find_reply), whose thread or channel the post goes to (thread: the
        --thread it must be in); only the first message carries the reply. Returns how many messages were sent."""
        if reply:
            self.check_reply(reply, channel, thread)
            channel = not reply["parent"]
        limit = self.limit()
        ready, notes = prepare(paths, limit, self.state.dir / "tmp")
        text = "\n".join(x for x in [discordify(text).strip(), *(f"⚠️ {n}" for n in notes)] if x)
        if reply and not channel:  # in the thread it's in, labelled as in any shared thread
            who = Who(session=who.session, thread=reply["name"], cwd=who.cwd, transcript=who.transcript, name=who.name)
        label = None if channel else who.label(self.state)
        head = " ".join([*(f"<@{u}>" for u in ping), *([f"**{label}** ·"] if label else [])])
        groups = batches(ready, limit)
        chunks = split(text, TEXT_MAX - len(head) - 1)
        if head:
            chunks = [head + ("\n" if "\n" in (chunks or [""])[0] else " ") + (chunks or [""])[0], *chunks[1:]]
        msgs = [(x, []) for x in chunks[:-1]] + [(chunks[-1] if chunks else "", groups[0] if groups else [])] + [("", g) for g in groups[1:]]
        msgs = [m for m in msgs if m[0].strip() or m[1]]
        if not msgs or not (text or ready):
            die("nothing to post: give text or --file")
        for attempt in (1, 2):
            target = reply["channel"] if reply else self.channel()["id"] if channel else self.thread(who)
            try:
                for i, (content, files_) in enumerate(msgs):
                    self.message(target, content, files_, ping if i == 0 else (), reply if i == 0 else None)
                break
            except net.ApiError as e:
                if channel or reply or attempt == 2 or e.code != UNKNOWN_CHANNEL:
                    raise
                self.state.write(who.key, {})  # the thread was deleted: make a new one
        shutil.rmtree(self.state.dir / "tmp", ignore_errors=True)
        return len(msgs)


# ---------------------------------------------------------------- the message a reply answers
THREAD_TYPES = {10, 11, 12}
FULL_ID = re.compile(r"\d{15,22}")
HANDLE = re.compile(r"m?(\d{6})")  # view.handle: what `ctx watch --print-new` shows


def emoji_path(e):
    """An emoji as the reactions route takes it, URL-encoded: the emoji itself, or name:id for a server emoji."""
    e = e.strip()
    m = CUSTOM_EMOJI.fullmatch(e)
    if m:
        e = f"{m.group(1) or m.group(3)}:{m.group(2) or m.group(4)}"
    elif not e or (re.search(r"[A-Za-z0-9]", e) and not re.fullmatch("[0-9#*]️?⃣", e)):  # 1️⃣ is an emoji
        die(f"reactions are emoji themselves (👍 ✅) or server emoji as <:name:id>, not {e!r} (no :shortcodes:)")
    return urllib.parse.quote(e, safe=":")


def reaction_path(emoji):
    """emoji_path for an emoji object Discord sends in a message's reactions: {"id": null, "name": "👍"} or a server
    emoji's {"id": "123", "name": "pog"}."""
    e = f"{emoji.get('name')}:{emoji['id']}" if emoji.get("id") else emoji.get("name") or ""
    return urllib.parse.quote(e, safe=":")


def same_emoji(a, b):
    """Two emoji_path values for the same emoji: ✅ with or without its variation selector, a server emoji by id."""
    a, b = (urllib.parse.unquote(x).replace("\ufe0f", "") for x in (a, b))
    return a == b or (":" in a and ":" in b and a.rsplit(":", 1)[1] == b.rsplit(":", 1)[1])


def shown(paths):
    return " ".join(urllib.parse.unquote(e) for e in paths)


def copy_db(p):
    """The local copy, opened once per command; None before the first `ctx sync`."""
    import store

    if getattr(p, "_post_db", None) is None and p.db_path.exists():
        p._post_db = store.connect(p.db_path)
    return getattr(p, "_post_db", None)


def copy_channel(p, ref):
    """{"id", "name", "parent"} of a channel or thread in the copy, by id or (for the updates channel) name; None if absent.
    parent is a thread's channel, None for anything else."""
    con = copy_db(p)
    if not con:
        return None
    ref = str(ref).lstrip("#")
    row = con.execute("SELECT id, name, type, parent_id FROM d_channels WHERE id=?", (int(ref),)).fetchone() if ref.isdigit() else \
        con.execute("SELECT id, name, type, parent_id FROM d_channels WHERE lower(name)=lower(?) AND type NOT IN (10, 11, 12) "
                    "AND gone=0 ORDER BY id LIMIT 1", (ref,)).fetchone()
    if not row:
        return None
    return {"id": str(row["id"]), "name": row["name"], "parent": str(row["parent_id"]) if row["type"] in THREAD_TYPES else None}


def find_reply(p, ref, poster=None, thread=None):
    """The message `--reply` names: a message link, a message id, or the m123456 that `ctx watch --print-new` shows.
    Returns {"id", "channel", "name", "parent"}: the message, the channel or thread it is in, that one's name, and
    for a thread its channel."""
    from reading import DISCORD_LINK

    ref = str(ref).strip()
    guild = str(p.discord.get("guild") or "")
    link = DISCORD_LINK.fullmatch(ref.split("?")[0].rstrip("/"))
    if link:
        if not link.group(3):
            die(f"--reply {ref}: that links a channel, not a message (right-click the message > Copy Message Link)")
        if guild and link.group(1) != guild:
            die(f"--reply {ref}: that message is in another server")
        mid, cid = link.group(3), link.group(2)
    elif FULL_ID.fullmatch(ref):
        mid, cid = ref, None
    elif HANDLE.fullmatch(ref):
        mid, cid = by_handle(p, ref, poster, thread)
    else:
        die(f"--reply takes a message link, a message id, or the m123456 at the end of a `ctx watch --print-new` line (got {ref!r})")
    if not cid:
        con = copy_db(p)
        row = con.execute("SELECT channel_id FROM d_messages WHERE id=?", (int(mid),)).fetchone() if con else None
        if not row:
            die(f"--reply {ref}: message {mid} isn't in the copy yet; give its link instead (right-click > Copy Message Link)")
        cid = str(row["channel_id"])
    c = copy_channel(p, cid)
    if not c and poster and not poster.dry:
        got = poster.api.get(f"/channels/{cid}")
        c = {"id": str(got["id"]), "name": got.get("name"),
             "parent": str(got.get("parent_id")) if got.get("type") in THREAD_TYPES else None}
    if not c:
        die(f"--reply {ref}: channel {cid} isn't in the copy yet, so a dry run can't tell where the reply goes (`ctx sync`)")
    return {"id": str(mid), "channel": c["id"], "name": c["name"], "parent": c["parent"]}


def by_handle(p, ref, poster, thread):
    """(message id, channel id) for an m-number: the newest message in the updates channel or its threads whose id ends
    in those digits (in --thread, if given). Two matches stop it: the full id or link is needed then."""
    from view import HANDLE_DIGITS

    con = copy_db(p)
    if not con:
        die("--reply m… needs the copy (`ctx sync`); or give the message's link")
    tail = int(HANDLE.fullmatch(ref).group(1))
    rows = con.execute(f"SELECT m.id, m.channel_id FROM d_messages m WHERE m.deleted=0 AND m.id % {10 ** HANDLE_DIGITS}=? "
                       "ORDER BY m.id DESC LIMIT 50", (tail,)).fetchall()
    home = poster.channel()["id"] if poster else None
    hits = []
    for r in rows:
        c = copy_channel(p, r["channel_id"]) or {}
        if home and home.isdigit() and home not in (c.get("id"), c.get("parent")):
            continue
        if thread and (c.get("name") or "").lower() != thread.strip().lower():
            continue
        hits.append((str(r["id"]), str(r["channel_id"])))
    if not hits:
        die(f"--reply {ref}: no message ending in {tail:0{HANDLE_DIGITS}d} in the copy"
            + (f" in thread \"{thread}\"" if thread else "") + "; give its link instead")
    if len(hits) > 1:
        die(f"--reply {ref}: {len(hits)} messages end in those digits ({', '.join(h[0] for h in hits[:5])}); give the full id or link")
    return hits[0]


# ---------------------------------------------------------------- who may post
def muted(state, session):
    """A session that must not post: `ctx post --mute` in it (a run's coordinator), whatever its folder."""
    return bool(session) and str(session) in (state.read("settings").get("muted") or {})


# ---------------------------------------------------------------- the command
def cmd_post(a):
    if a.hook:  # hooks are retired: settings.json files that still run this post nothing
        return
    if a.text and not a.long:
        check_length(" ".join(a.text))
    p = proj.load()
    state = State(p)
    if a.on is not None or a.off:
        if a.off:
            state.update("settings", on=False, until=None)
            print("posting is off on this device")
            return
        span = parse_for(a.on)
        until = (now() + span).isoformat() if span else None
        thread = a.thread.strip() if a.thread else None
        state.update("settings", on=True, until=until, thread=thread, last_error=None)
        print("posting is on on this device" + (f" until {datetime.fromisoformat(until).astimezone().strftime('%a %H:%M')}" if until else "")
              + (f", every session into the thread \"{thread}\"" if thread else ", each session in its own thread"))
        if not (p.config.get("post") or {}).get("channel"):
            print(paint(f'but no channel is set: "post": {{"channel": "<name or id>"}} in {proj.CONFIG}', "warn"))
        return
    if a.status == "" or a.status is True:  # --status alone; --status MESSAGE sets a reaction (below)
        return status(p, state)
    if a.mute is not None or a.unmute is not None:
        who_ = (a.mute if a.mute is not None else a.unmute) or a.session or os.environ.get("CLAUDE_CODE_SESSION_ID")
        if not who_:
            die("which session? Run it inside a Claude Code session, or name one: --mute <session id>")
        m = dict(state.read("settings").get("muted") or {})
        if a.mute is not None:
            m[who_] = now().isoformat()
        else:
            m.pop(who_, None)
        state.update("settings", muted=m)
        print(f"session {who_[:8]} " + ("posts nothing now (`ctx post --unmute` undoes it)" if a.mute is not None
                                        else "posts again"))
        return
    text = " ".join(a.text or [])
    if not a.dry_run and not state.is_on():
        print(paint("ctx: posting is off on this device; nothing sent (`ctx post --on` turns it on)", "warn", sys.stderr), file=sys.stderr)
        sys.exit(3)  # the caller must notice
    session = a.session or os.environ.get("CLAUDE_CODE_SESSION_ID")
    if not a.dry_run and muted(state, session):
        print(paint("ctx: this session is muted (`ctx post --unmute`); nothing sent", "warn", sys.stderr), file=sys.stderr)
        sys.exit(3)
    if getattr(a, "react", None) or getattr(a, "unreact", None) or a.status:
        return react(p, a)
    who = Who(session=session, thread=a.thread or state.read("settings").get("thread"), name=a.as_)
    ping = ping_ids(p, a.ping) if a.ping else ()
    poster = Poster(p, dry=a.dry_run)
    reply = find_reply(p, a.reply, poster, a.thread) if getattr(a, "reply", None) else None
    n = poster.send(who, text, [Path(f) for f in a.file or []], channel=a.channel, ping=ping, reply=reply, thread=a.thread)
    if not a.dry_run:
        until = state.read("settings").get("until")
        where = (f"a reply to {reply['id']} in " + (f"thread {reply['name']}" if reply["parent"] else f"#{reply['name']}") if reply
                 else "the channel" if a.channel else f"thread {state.read(who.key).get('name')}")
        print(f"posted {n} message(s) to " + where
              + (f" (posting is on until {datetime.fromisoformat(until).astimezone().strftime('%a %H:%M')})" if until
                 else " (posting is on)"))


def react(p, a):
    """`ctx post --react MESSAGE 👍 ✅`, `--unreact MESSAGE [👍]`, `--status MESSAGE ✅`: the text is the emoji;
    nothing is posted."""
    modes = [(f, ref) for f, ref in (("--react", getattr(a, "react", None)), ("--unreact", getattr(a, "unreact", None)),
                                     ("--status", a.status or None)) if ref]
    flag, ref = modes[0]
    if len(modes) > 1:
        die(f"{' and '.join(f for f, _ in modes)}: one at a time. Nothing sent.")
    clash = [f for f, on in (("-f", a.file), ("--reply", getattr(a, "reply", None)), ("--channel", a.channel),
                             ("--ping", a.ping), ("--long", a.long), ("--as", a.as_)) if on]
    if clash:
        die(f"{flag} only changes reactions; {', '.join(clash)} belong to a post. Nothing sent.")
    emojis = [x for w in a.text or [] for x in w.split()]
    if flag == "--react" and not emojis:
        die("--react MESSAGE needs the emoji too: ctx post --react m123456 👍")
    if flag == "--status" and len(emojis) != 1:
        die(f"--status MESSAGE takes one emoji, the status (ctx post --status m123456 ✅), not {len(emojis)}. Nothing sent.")
    for e in emojis:
        emoji_path(e)  # every one checked before any is sent
    poster = Poster(p, dry=a.dry_run)
    reply = find_reply(p, ref, poster, a.thread)
    where = f"message {reply['id']} in " + (f"thread {reply['name']}" if reply["parent"] else f"#{reply['name']}")
    if flag == "--react":
        n = poster.react(reply, emojis, a.thread)
        if not a.dry_run:
            print(f"reacted {' '.join(emojis)} to {where}")
        return n
    if flag == "--unreact":
        gone = poster.unreact(reply, emojis, a.thread)
        if not a.dry_run:
            print(f"took {shown(gone)} off {where}" if gone else f"the bot had no reactions on {where}")
        return len(gone)
    gone = poster.set_status(reply, emojis[0], a.thread)
    if not a.dry_run:
        print(f"status {emojis[0]} on {where}" + (f" (took off {shown(gone)})" if gone else ""))
    return 1


def check_length(text):
    lines = len([x for x in text.strip().splitlines() if x.strip()])
    if len(text) > POST_CHARS or lines > POST_LINES:
        die(f"that is {len(text)} characters in {lines} lines; a post is a status line, at most {POST_CHARS} characters "
            f"and {POST_LINES} lines: **<what>** <state> · <evidence> [· next: <step>]. Put details in the report or a "
            "file (-f), or --long for a run's final summary. Nothing sent.")


def ping_ids(p, names):
    """Discord user ids for the people named (config names, aliases, usernames; "me" is the config's "me")."""
    import store
    from view import View

    if not p.db_path.exists():
        die("--ping needs the copy to know who people are: run `ctx sync` once")
    con = store.connect(p.db_path)
    v = View(p, con)
    ids = []
    for name in names:
        who = p.config.get("me") if name.lower() == "me" else name
        if not who:
            die('--ping me needs "me": "<your name>" in ' + proj.CONFIG)
        users = [u for u in v.resolve(who)[0] if not v.users[u]["bot"]]
        if len(users) != 1:
            die(f"--ping {name}: " + ("nobody by that name in the server" if not users else f"{len(users)} people match; use a fuller name"))
        ids.append(str(users[0]))
    return ids


def status(p, state):
    s = state.read("settings")
    cfg = p.config.get("post") or {}
    on = state.is_on()
    until = s.get("until")
    print("posting: " + (paint("on", "ok") + (f" until {datetime.fromisoformat(until).astimezone().strftime('%a %H:%M')}" if until else "")
                         if on else paint("off", "warn") + " (`ctx post --on 12h`)"))
    print(f"channel: #{cfg['channel']}" if cfg.get("channel") else f'channel: not set ("post": {{"channel": "..."}} in {proj.CONFIG})')
    print(f"thread: every session posts into \"{s['thread']}\"" if s.get("thread") else "thread: each session its own")
    threads = [state.read(f.stem) for f in state.dir.glob("*.json") if f.stem.startswith(("session-", "thread-"))]
    print(f"threads used from this device: {len([t for t in threads if t.get('thread')])}")
    muted_ = s.get("muted") or {}
    if muted_:
        print("muted sessions: " + ", ".join(f"{k[:8]} (since {datetime.fromisoformat(v).astimezone().strftime('%a %H:%M')})"
                                             for k, v in muted_.items()))
    hooked = hooks_installed(p.root)
    if hooked:
        print(f"hooks: {', '.join(hooked)} still run `{HOOK_CMD}`, which posts nothing now: remove them from "
              ".claude/settings.json when convenient")


def hooks_installed(root):
    """The hook events that run `ctx post --hook` in this repo's Claude Code settings."""
    found = set()
    for name in ("settings.json", "settings.local.json"):
        try:
            d = json.loads((Path(root) / ".claude" / name).read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        for ev, groups in (d.get("hooks") or {}).items():
            if any(HOOK_CMD in str(h.get("command")) for g in groups or [] for h in g.get("hooks") or []):
                found.add(ev)
    return sorted(found)


def channel_problems(base, channel, member, guild_id):
    from discord_sync import channel_permissions

    p = channel_permissions(base, channel, member, guild_id)
    return [name for bit, name in NEEDED.items() if not p & bit]
