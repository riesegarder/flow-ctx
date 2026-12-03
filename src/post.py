"""`ctx post`: status updates from agents to one Discord channel, each Claude Code session in its own thread.

The only part of ctx that writes to Discord. It posts only to the channel set under "post" in flow-ctx.json,
pings nobody but the people --ping names, and sends nothing from a device until `ctx post --on` there.

  ctx post "text" [-f FILE ...]    into this session's thread (made on first use, named after the session)
  ctx post --channel "text"        into the channel itself, e.g. the summary at the end of a run
  ctx post --hook                  for Claude Code hooks: plan steps, turn ends, permission waits (JSON on stdin)
  ctx post --on [12h] [--thread NAME] | --off | --status
                                   --thread with --on: every session on this device posts into that one thread
"""
import json
import mimetypes
import os
import re
import shutil
import subprocess
import sys
import uuid
from datetime import datetime, timedelta, timezone
from pathlib import Path

import net
import project as proj
import secret
from out import Fail, die, paint

MB = 1024 * 1024
TEXT_MAX = 2000
STOP_TEXT_MAX = 3800
FILES_MAX = 10
VIDEO = {".mp4", ".mov", ".mkv", ".webm", ".avi", ".m4v"}
NO_PINGS = {"parse": []}
SUPPRESS_EMBEDS = 1 << 2
TEXT_CHANNELS = {0, 5}
FORUMS = {15, 16}
THREAD_ARCHIVED = 50083
UNKNOWN_CHANNEL = 10003
ARCHIVE_MINUTES = 4320
VIEW, SEND, ATTACH, THREADS, IN_THREADS = 1 << 10, 1 << 11, 1 << 15, 1 << 35, 1 << 38
NEEDED = {VIEW: "View Channel", SEND: "Send Messages", ATTACH: "Attach Files", THREADS: "Create Public Threads",
          IN_THREADS: "Send Messages in Threads"}
PLAN_TOOLS = ("update_plan", "TodoWrite")
ICON = {"completed": "✅", "in_progress": "▶️", "pending": "▫️"}
HOOK_CMD = "ctx post --hook"
HOOKS = {"PostToolUse": [{"matcher": "mcp__ccd_turn__update_plan|TodoWrite", "hooks": [{"type": "command", "command": HOOK_CMD}]}],
         "Stop": [{"hooks": [{"type": "command", "command": HOOK_CMD}]}],
         "Notification": [{"hooks": [{"type": "command", "command": HOOK_CMD}]}]}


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


# ---------------------------------------------------------------- plans (the task list a session keeps)
def plan_items(tool, inp, old):
    """The plan after this tool call, or None if it can't be told."""
    if tool.endswith("TodoWrite"):
        return [{"content": str(t.get("content") or t.get("activeForm") or ""), "status": t.get("status") or "pending"}
                for t in inp.get("todos") or []]
    if inp.get("items"):
        return [{"content": str(i.get("content") or ""), "status": i.get("status") or "pending"} for i in inp["items"]]
    if not old:
        return None
    items = [dict(i) for i in old]
    cur = next((k for k, i in enumerate(items) if i["status"] == "in_progress"), None)
    if inp.get("advance"):
        if cur is not None:
            items[cur]["status"] = "completed"
        pending = [k for k, i in enumerate(items) if i["status"] == "pending"]
        later = [k for k in pending if cur is None or k > cur]
        if later or pending:
            items[(later or pending)[0]]["status"] = "in_progress"
    for k in inp.get("done") or []:
        if isinstance(k, int) and 1 <= k <= len(items):
            items[k - 1]["status"] = "completed"
    start = inp.get("start")
    if isinstance(start, int) and 1 <= start <= len(items):
        for i in items:
            if i["status"] == "in_progress":
                i["status"] = "pending"
        items[start - 1]["status"] = "in_progress"
    return items


def describe_plan(old, new):
    """What to post about this change: the whole list when it is new, else what finished and what is next."""
    if not new:
        return None
    if not old or [i["content"] for i in old] != [i["content"] for i in new]:
        lines = [f"{ICON.get(i['status'], '▫️')} " + (f"**{i['content']}**" if i["status"] == "in_progress" else i["content"]) for i in new]
        return "📋 **Plan**\n" + "\n".join(lines)
    if [i["status"] for i in old] == [i["status"] for i in new]:
        return None
    lines = [f"✅ {n['content']}" for o, n in zip(old, new) if n["status"] == "completed" and o["status"] != "completed"]
    cur = next((k for k, i in enumerate(new) if i["status"] == "in_progress"), None)
    if cur is not None:
        lines.append(f"▶️ **{new[cur]['content']}** ({cur + 1}/{len(new)})")
        nxt = next((i for i in new[cur + 1:] if i["status"] == "pending"), None)
        if nxt:
            lines.append(f"next: {nxt['content']}")
    elif all(i["status"] == "completed" for i in new):
        lines.append(f"all {len(new)} steps done")
    return "\n".join(lines) or None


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

    def __init__(self, session=None, thread=None, cwd=None, transcript=None):
        self.session = session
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
            print(f"{method} {path}" + (f"\n  {json.dumps(body, ensure_ascii=False)}" if body else "")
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
            return {"for": want, "id": want, "name": want, "type": 0, "limit_mb": 10}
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

    def message(self, target, content, paths=(), ping=()):
        body = {"content": content, "allowed_mentions": {"parse": [], "users": list(ping)} if ping else NO_PINGS, "flags": SUPPRESS_EMBEDS}
        try:
            return self.call("POST", f"/channels/{target}/messages", body, paths)
        except net.ApiError as e:
            if e.code != THREAD_ARCHIVED:
                raise
        self.call("PATCH", f"/channels/{target}", {"archived": False})
        return self.call("POST", f"/channels/{target}/messages", body, paths)

    def send(self, who, text="", paths=(), channel=False, ping=()):
        """Post text and files to the session's thread (or the channel). ping: user ids to mention, the only pings
        ctx ever sends. Returns how many messages were sent."""
        limit = self.limit()
        ready, notes = prepare(paths, limit, self.state.dir / "tmp")
        text = "\n".join(x for x in [discordify(text).strip(), *(f"⚠️ {n}" for n in notes)] if x)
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
            target = self.channel()["id"] if channel else self.thread(who)
            try:
                for i, (content, files_) in enumerate(msgs):
                    self.message(target, content, files_, ping if i == 0 else ())
                break
            except net.ApiError as e:
                if channel or attempt == 2 or e.code != UNKNOWN_CHANNEL:
                    raise
                self.state.write(who.key, {})  # the thread was deleted: make a new one
        shutil.rmtree(self.state.dir / "tmp", ignore_errors=True)
        return len(msgs)


# ---------------------------------------------------------------- hooks
def on_hook(p, h, poster=None):
    """Handle one Claude Code hook event. Returns the text posted, or None."""
    ev = h.get("hook_event_name")
    session = str(h.get("session_id") or "") or None
    state = State(p)
    who = Who(session=session, thread=state.read("settings").get("thread"), cwd=h.get("cwd"), transcript=h.get("transcript_path"))
    text = None
    if ev == "PostToolUse":
        tool = str(h.get("tool_name") or "")
        if not tool.endswith(PLAN_TOOLS):
            return None
        key = "plan-" + safe_key(session or who.cwd)
        old = state.read(key).get("items")
        new = plan_items(tool, h.get("tool_input") or {}, old)
        if new is None:
            return None
        state.write(key, {"items": new})
        text = describe_plan(old, new)
    elif ev == "Stop":
        if h.get("stop_hook_active"):
            return None
        last = h.get("last_assistant_message")
        if not last:
            _, last = read_transcript(transcript_path(session, h.get("transcript_path")), tail=4 * MB)
        last = discordify(last or "").strip()
        if len(last) > STOP_TEXT_MAX:
            last = last[:STOP_TEXT_MAX].rstrip() + "\n… (cut; the rest is in the session)"
        text = "⏹️ **Stopped.** Its last message:\n" + last if last else "⏹️ **Stopped.**"
    elif ev == "Notification":
        msg = str(h.get("message") or "")
        if h.get("notification_type") == "idle_prompt" or "waiting for your input" in msg.lower():
            return None
        text = "⚠️ **Needs you:** " + (msg or "waiting")
    if not text or not (state.is_on() or (poster and poster.dry)):
        return None
    (poster or Poster(p)).send(who, text)
    return text


def run_hook(dry=False):
    import live

    h = live.read_hook_input()
    path = proj.find_config(h.get("cwd") or os.getcwd())
    if not path:
        return
    p = proj.Project(path)
    if not (p.config.get("post") or {}).get("channel"):
        return
    try:
        on_hook(p, h, Poster(p, dry=True) if dry else None)
    except (Fail, net.ApiError, OSError, ValueError) as e:
        State(p).update("settings", last_error={"at": now().isoformat(), "event": h.get("hook_event_name"), "error": str(e)[:500]})


# ---------------------------------------------------------------- the command
def cmd_post(a):
    if a.hook:
        try:
            run_hook(a.dry_run)
        except Exception:  # a hook must never break the agent's turn
            pass
        return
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
    if a.status:
        return status(p, state)
    text = " ".join(a.text or [])
    if not a.dry_run and not state.is_on():
        print(paint("ctx: posting is off on this device; nothing sent (`ctx post --on` turns it on)", "warn", sys.stderr), file=sys.stderr)
        sys.exit(3)  # the caller must notice; the hook (--hook) stays quiet
    session = a.session or os.environ.get("CLAUDE_CODE_SESSION_ID")
    who = Who(session=session, thread=a.thread or state.read("settings").get("thread"))
    ping = ping_ids(p, a.ping) if a.ping else ()
    n = Poster(p, dry=a.dry_run).send(who, text, [Path(f) for f in a.file or []], channel=a.channel, ping=ping)
    if not a.dry_run:
        print(f"posted {n} message(s) to " + ("the channel" if a.channel else f"thread {state.read(who.key).get('name')}"))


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
    hooked = hooks_installed(p.root)
    print("hooks: " + (", ".join(hooked) if hooked else "none (`ctx setup` shows what to add)"))
    err = s.get("last_error")
    if err:
        print(paint(f"last hook error ({err.get('at')}, {err.get('event')}): {err.get('error')}", "bad"))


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
