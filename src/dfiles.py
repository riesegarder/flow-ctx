"""dfiles: every file and link sent in your Discord server, searchable from the terminal,
plus a list of where you were mentioned and still owe a reply.

Data lives in DFILES_HOME, set per device (default %LOCALAPPDATA%\\flow-ctx\\discord-files):
  index.db      SQLite index (messages, files, links, mentions, full-text search)
  files\\        downloaded attachments, by month and channel
  config.json   which channels count (kinds), who "you" are, limits
Run `dfiles -h` for the commands. `dfiles fetch` pulls new messages with the bot token
(TASKS_DISCORD_BOT_TOKEN, or the variable named by "token_env" in config.json) through DiscordChatExporter.
"""
import argparse
import contextlib
import datetime
import difflib
import hashlib
import json
import os
import re
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import textwrap
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
import uuid
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path


def find_home():
    """Nearest .dfiles file up from the current folder (one line: the data folder) picks a per-project archive."""
    for d in (Path.cwd(), *Path.cwd().parents):
        if (d / ".dfiles").is_file():
            return Path((d / ".dfiles").read_text(encoding="utf-8-sig").strip())
    return Path(os.environ.get("DFILES_HOME") or Path(os.environ.get("LOCALAPPDATA") or Path.home()) / "flow-ctx" / "discord-files")


HOME = find_home()
DB_PATH = HOME / "index.db"
CONFIG_PATH = HOME / "config.json"
FILES = HOME / "files"
RAW = HOME / "raw"
DCE = os.environ.get("DCE_PATH") or shutil.which("dce") or "dce"
API = "https://discord.com/api/v10"
UA = "DiscordBot (https://github.com/dfiles, 1.0)"

DEFAULT_CONFIG = {
    "guild": None,
    "me": {"id": None, "name": "", "roles": []},
    "kinds": {},
    "default_kind": "files",
    "known": [],
    "max_download_mb": 200,
    "noise_domains": ["tenor.com", "giphy.com", "discord.gg", "discord.com", "discordapp.com", "discordapp.net"],
    "last_fetch": None,
}

IMAGE = {".png", ".jpg", ".jpeg", ".gif", ".webp", ".bmp"}
VIDEO = {".mp4", ".mov", ".mkv", ".webm", ".avi"}
AUDIO = {".mp3", ".wav", ".ogg", ".flac", ".m4a"}
URL_RE = re.compile(r"https?://[^\s<>()\[\]\"']+")

if hasattr(sys.stdout, "reconfigure"):
    sys.stdout.reconfigure(encoding="utf-8")
    sys.stderr.reconfigure(encoding="utf-8")


# ---------------------------------------------------------------- small helpers
def die(msg, code=1):
    prefix = "\x1b[1;38;5;203mdfiles:\x1b[0m" if (sys.stderr.isatty() and not os.environ.get("NO_COLOR")) else "dfiles:"
    print(f"{prefix} {msg}", file=sys.stderr)
    sys.exit(code)


def width():
    return max(40, min(72, shutil.get_terminal_size((80, 20)).columns - 1))


ANSI = re.compile(r"\x1b\[[0-9;?]*[A-Za-z]")
SGR = {"bold": "1", "dim": "2", "red": "38;5;203", "green": "38;5;114", "yellow": "38;5;221", "blue": "38;5;75", "magenta": "38;5;177",
       "cyan": "38;5;117", "orange": "38;5;214", "gray": "38;5;245", "teal": "38;5;73", "white": "97"}
_VT = False


def use_color(stream=None):
    if os.environ.get("NO_COLOR"):
        return False
    return (stream or sys.stdout).isatty() or os.environ.get("DFILES_FORCE_COLOR") == "1"


def paint(text, *styles):
    """Color text for the terminal. Plain when output is piped or NO_COLOR is set."""
    global _VT
    if not styles or not text or not use_color():
        return text
    if not _VT:
        _VT = True
        os.system("")
    return "\x1b[" + ";".join(SGR[s] for s in styles) + "m" + text + "\x1b[0m"


def vlen(s):
    return len(ANSI.sub("", s))


def fill_ansi(text, w, indent="", hang=None):
    """Greedy word wrap by visible width, so colored text wraps like plain text."""
    hang = indent if hang is None else hang
    lines, line, vis, started = [], indent, len(indent), False
    for word in text.split(" "):
        wl = vlen(word)
        if started and wl and vis + 1 + wl > w:
            lines.append(line)
            line, vis, started = hang, len(hang), False
        line += (" " if started else "") + word
        vis += (1 if started else 0) + wl
        started = True
    lines.append(line)
    return "\n".join(lines)


def wrap_line(line, indent="", hang=None):
    if not line.strip():
        return ""
    return fill_ansi(line, width(), indent, indent if hang is None else hang)


def wrap_text(text, indent=""):
    return "\n".join(wrap_line(l, indent) for l in text.splitlines())


def rule():
    return paint("=" * width(), "teal")


def menu(text):
    """Color the [k]ey letters of a menu line."""
    if not use_color():
        return text
    base, key = "\x1b[38;5;110m", "\x1b[1;38;5;221m"
    return base + re.sub(r"\[(\w)\]", lambda m: f"{key}[{m.group(1)}]\x1b[0m{base}", text) + "\x1b[0m"


KIND_COLOR = {"image": "green", "video": "magenta", "audio": "yellow", "file": "yellow", "link": "cyan"}
CHANNEL_KIND_COLOR = {"tasks": "green", "files": "cyan", "ignore": "red"}


def utc(iso):
    d = datetime.datetime.fromisoformat(iso.replace("Z", "+00:00"))
    if d.tzinfo is None:
        d = d.replace(tzinfo=datetime.timezone.utc)
    return d.astimezone(datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%S")


def ago(ts):
    secs = (datetime.datetime.now(datetime.timezone.utc).replace(tzinfo=None) - datetime.datetime.strptime(ts, "%Y-%m-%dT%H:%M:%S")).total_seconds()
    mins = secs / 60
    if mins < 2:
        return "just now"
    if mins < 90:
        return f"{int(mins)} min ago"
    if mins < 36 * 60:
        return f"{int(mins / 60)} h ago"
    return f"{int(mins / 1440)} days ago"


def local_time(ts):
    d = datetime.datetime.strptime(ts, "%Y-%m-%dT%H:%M:%S").replace(tzinfo=datetime.timezone.utc).astimezone()
    return d.strftime("%a %d %b %H:%M")


def parse_since(text):
    m = re.fullmatch(r"(\d+)([hdw])", text.strip().lower())
    now = datetime.datetime.now(datetime.timezone.utc).replace(tzinfo=None)
    if m:
        n, unit = int(m.group(1)), m.group(2)
        delta = {"h": datetime.timedelta(hours=n), "d": datetime.timedelta(days=n), "w": datetime.timedelta(weeks=n)}[unit]
        return (now - delta).strftime("%Y-%m-%dT%H:%M:%S")
    return utc(text if "T" in text else text + "T00:00:00")


def slug(s):
    return re.sub(r"[^a-z0-9]+", "-", s.lower()).strip("-")[:40] or "channel"


def safe_name(s):
    return re.sub(r"[^\w.\- ]+", "_", s)[:120]


def msg_link(guild, channel, message):
    if guild == "trello":  # Trello rows keep the card URL in the channel_id column
        return channel
    return f"discord://-/channels/{guild}/{channel}/{message}"


def chan_label(r):
    cat = re.sub(r"[=\s]+", " ", r["category"] or "").strip().lower()
    return f"{cat}/{r['channel']}" if cat else r["channel"]


def classify(name):
    ext = Path(name).suffix.lower()
    if ext in IMAGE:
        return "image"
    if ext in VIDEO:
        return "video"
    if ext in AUDIO:
        return "audio"
    return "file"


# ---------------------------------------------------------------- spinner
class _Spin:
    FRAMES = "\u280b\u2819\u2839\u2838\u283c\u2834\u2826\u2827\u2807\u280f"
    HUES = [51, 45, 39, 75, 111, 147, 183, 219, 213, 207, 171, 135, 99, 63, 33, 38]

    def __init__(self):
        self.on = sys.stderr.isatty() and not os.environ.get("TASKS_NO_SPINNER")
        self.color = self.on and not os.environ.get("NO_COLOR")
        self.msg, self.total, self.done, self.ev, self.th = "", 0, 0, None, None
        if self.on:
            os.system("")

    def start(self, msg, total=0):
        self.msg, self.total, self.done = msg, total, 0
        if self.on:
            self.ev = threading.Event()
            self.th = threading.Thread(target=self.loop, args=(self.ev,), daemon=True)
            self.th.start()

    def stop(self):
        if self.th:
            self.ev.set()
            self.th.join()
            sys.stderr.write("\r\x1b[2K\x1b[?25h")
            sys.stderr.flush()
            self.th = None

    def loop(self, ev):
        t0, i = time.time(), 0
        while not ev.wait(0.08):
            if time.time() - t0 < 0.25:
                continue
            el = time.time() - t0
            text = self.msg + (f"  {self.done}/{self.total}" if self.total else "")
            secs = f" {el:.0f}s" if el >= 1.5 else ""
            frame = self.FRAMES[i % 10]
            if self.color:
                line = f"\x1b[38;5;{self.HUES[(i // 2) % 16]}m{frame}\x1b[0m \x1b[1m{text}\x1b[0m\x1b[38;5;240m{secs}\x1b[0m"
            else:
                line = f"{frame} {text}{secs}"
            sys.stderr.write("\x1b[?25l\r\x1b[2K" + line)
            sys.stderr.flush()
            i += 1


SPIN = _Spin()


@contextlib.contextmanager
def busy(msg, total=0):
    SPIN.start(msg, total)
    try:
        yield SPIN
    finally:
        SPIN.stop()


# ---------------------------------------------------------------- config + database
def load_config():
    HOME.mkdir(parents=True, exist_ok=True)
    if not CONFIG_PATH.exists():
        CONFIG_PATH.write_text(json.dumps(DEFAULT_CONFIG, indent=2), encoding="utf-8")
    return {**DEFAULT_CONFIG, **json.loads(CONFIG_PATH.read_text(encoding="utf-8-sig"))}


def need(cfg, *keys):
    """Settings a command can't work without; there is no default server or user."""
    missing = [k for k in keys if not (cfg["me"].get("id") if k == "me" else cfg.get(k))]
    if missing:
        what = {"guild": '"guild": "<server id>"', "me": '"me": {"id": "<your user id>", "name": "...", "roles": [...]}'}
        die(f"set {' and '.join(what[k] for k in missing)} in {CONFIG_PATH} (Discord: Developer Mode on, right-click the server / your name, Copy ID)")
    return cfg


def save_config(cfg):
    CONFIG_PATH.write_text(json.dumps(cfg, indent=2), encoding="utf-8")


SCHEMA = """
CREATE TABLE IF NOT EXISTS messages(
  id TEXT PRIMARY KEY, guild TEXT, channel_id TEXT, channel TEXT, category TEXT, category_id TEXT,
  author_id TEXT, author TEXT, ts TEXT, content TEXT, reply_to TEXT, mentions TEXT);
CREATE TABLE IF NOT EXISTS items(
  id INTEGER PRIMARY KEY AUTOINCREMENT, uid TEXT UNIQUE, kind TEXT, message_id TEXT, label TEXT,
  url TEXT, domain TEXT, size INTEGER, local TEXT);
CREATE TABLE IF NOT EXISTS mentions(
  id INTEGER PRIMARY KEY AUTOINCREMENT, message_id TEXT UNIQUE, why TEXT, status TEXT DEFAULT 'open', note TEXT, at TEXT);
CREATE TABLE IF NOT EXISTS my_reactions(message_id TEXT PRIMARY KEY);
CREATE TABLE IF NOT EXISTS trello_cards(card_id TEXT PRIMARY KEY, activity TEXT);
CREATE TABLE IF NOT EXISTS forwards(message_id TEXT PRIMARY KEY, origin_channel TEXT, content TEXT, checked_at TEXT);
CREATE INDEX IF NOT EXISTS idx_msg_channel ON messages(channel_id, ts);
CREATE INDEX IF NOT EXISTS idx_items_msg ON items(message_id);
"""


class DB(sqlite3.Connection):
    fts = True


def connect():
    HOME.mkdir(parents=True, exist_ok=True)
    con = sqlite3.connect(DB_PATH, factory=DB)
    con.row_factory = sqlite3.Row
    con.executescript(SCHEMA)
    try:
        con.execute("ALTER TABLE items ADD COLUMN tags TEXT")
    except sqlite3.OperationalError:
        pass
    try:
        con.execute("CREATE VIRTUAL TABLE IF NOT EXISTS items_fts USING fts5(label, ctx, author, channel)")
        con.fts = True
    except sqlite3.OperationalError:
        con.execute("CREATE TABLE IF NOT EXISTS items_fts(rowid INTEGER PRIMARY KEY, label TEXT, ctx TEXT, author TEXT, channel TEXT)")
        con.fts = False
    return con


# ---------------------------------------------------------------- ingest
def noise(cfg, url):
    host = re.sub(r"^https?://", "", url).split("/")[0].lower()
    return any(host == d or host.endswith("." + d) for d in cfg["noise_domains"]), host


def ingest_file(cfg, con, path, pending, stats):
    d = json.loads(Path(path).read_text(encoding="utf-8"))
    guild, ch = d["guild"]["id"], d["channel"]
    me = cfg["me"]
    role_res = [re.compile(r"@" + re.escape(r) + r"(?!\w)") for r in me.get("roles", [])]
    for m in d["messages"]:
        if m["type"] not in ("Default", "Reply"):
            continue
        mid = m["id"]
        a = m["author"]
        aname = a.get("nickname") or a["name"]
        mentions = [{"id": x["id"], "name": x.get("nickname") or x["name"]} for x in m.get("mentions", [])]
        existed = con.execute("SELECT 1 FROM messages WHERE id=?", (mid,)).fetchone() is not None
        con.execute(
            "INSERT OR REPLACE INTO messages VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",
            (mid, guild, ch["id"], ch["name"], ch.get("category") or "", ch.get("categoryId") or "", a["id"], aname,
             utc(m["timestamp"]), m["content"], (m.get("reference") or {}).get("messageId"), json.dumps(mentions)),
        )
        stats["messages"] += 0 if existed else 1
        if any(any(u["id"] == me["id"] for u in r.get("users", [])) for r in m.get("reactions", [])):
            con.execute("INSERT OR IGNORE INTO my_reactions VALUES (?)", (mid,))
        ctx = m["content"]
        for att in m.get("attachments", []):
            add_item(con, cfg, f"att:{att['id']}", classify(att["fileName"]), mid, att["fileName"], att["url"], None, att.get("sizeBytes"), ctx, aname, ch["name"], pending, stats, m["timestamp"])
        urls = {u.rstrip(".,;:!?") for u in URL_RE.findall(m["content"])}
        titles = {}
        for e in m.get("embeds", []):
            if e.get("url"):
                urls.add(e["url"])
                titles[e["url"]] = e.get("title")
        for u in sorted(urls):
            skip, host = noise(cfg, u)
            if not skip:
                add_item(con, cfg, f"lnk:{mid}:{hashlib.md5(u.encode()).hexdigest()[:10]}", "link", mid, titles.get(u) or u, u, host, None, ctx, aname, ch["name"], pending, stats, m["timestamp"])
        if a["id"] != me["id"]:
            why = []
            if any(x["id"] == me["id"] for x in mentions):
                why.append("mentioned you")
            for r in role_res:
                if r.search(m["content"]):
                    why.append("pinged " + r.pattern.split("(?!")[0].replace("\\", ""))
            if why:
                con.execute("INSERT OR IGNORE INTO mentions(message_id, why, at) VALUES (?,?,?)", (mid, ", ".join(why), utc(m["timestamp"])))
    con.commit()


def add_item(con, cfg, uid, kind, mid, label, url, domain, size, ctx, author, channel, pending, stats, ts):
    row = con.execute("SELECT id, local FROM items WHERE uid=?", (uid,)).fetchone()
    if row:
        return
    cur = con.execute("INSERT INTO items(uid, kind, message_id, label, url, domain, size, local) VALUES (?,?,?,?,?,?,?,NULL)", (uid, kind, mid, label, url, domain, size))
    con.execute("INSERT INTO items_fts(rowid, label, ctx, author, channel) VALUES (?,?,?,?,?)", (cur.lastrowid, label, ctx, author, channel))
    stats["links" if kind == "link" else "files"] += 1
    if kind != "link":
        month = utc(ts)[:7]
        dest = FILES / month / slug(channel) / f"{mid}-{safe_name(label)}"
        limit = cfg["max_download_mb"] * 1048576
        if size is None or size <= limit:
            pending.append((cur.lastrowid, url, dest))
        else:
            stats["too_big"] += 1


def post_process(cfg, con):
    me = cfg["me"]["id"]
    con.execute(
        "INSERT OR IGNORE INTO mentions(message_id, why, at) "
        "SELECT m.id, 'replied to you', m.ts FROM messages m JOIN messages r ON r.id = m.reply_to WHERE r.author_id = ? AND m.author_id != ?",
        (me, me),
    )
    con.execute(
        "UPDATE mentions SET status='answered', note='you replied in that channel afterwards' WHERE status='open' AND EXISTS ("
        "SELECT 1 FROM messages m1 JOIN messages m2 ON m2.channel_id = m1.channel_id AND m2.author_id = ? AND m2.ts > m1.ts WHERE m1.id = mentions.message_id)",
        (me,),
    )
    con.execute("UPDATE mentions SET status='answered', note='you reacted to it' WHERE status='open' AND message_id IN (SELECT message_id FROM my_reactions)")
    con.commit()


def download_all(con, pending):
    if not pending:
        return 0, 0

    def one(t):
        item_id, url, dest = t
        try:
            dest.parent.mkdir(parents=True, exist_ok=True)
            headers = {"User-Agent": UA}
            if re.match(r"^https://(api\.)?trello\.com/", url) and os.environ.get("TRELLO_API_KEY"):
                headers["Authorization"] = f'OAuth oauth_consumer_key="{os.environ["TRELLO_API_KEY"]}", oauth_token="{os.environ.get("TRELLO_TOKEN", "")}"'
            req = urllib.request.Request(url, headers=headers)
            with urllib.request.urlopen(req, timeout=120) as r, open(dest, "wb") as f:
                shutil.copyfileobj(r, f)
            return item_id, str(dest)
        except (urllib.error.URLError, OSError, ValueError):
            dest.unlink(missing_ok=True)
            return item_id, None
        finally:
            SPIN.done += 1

    with busy("Downloading attachments", len(pending)):
        with ThreadPoolExecutor(6) as pool:
            results = list(pool.map(one, pending))
    ok = 0
    for item_id, local in results:
        if local:
            con.execute("UPDATE items SET local=?, size=COALESCE(size, ?) WHERE id=?", (local, Path(local).stat().st_size, item_id))
            ok += 1
    con.commit()
    return ok, len(pending) - ok


def run_ingest(cfg, con, paths, download=True):
    stats = {"messages": 0, "files": 0, "links": 0, "too_big": 0}
    pending = []
    with busy("Reading exports", len(paths)):
        for p in paths:
            ingest_file(cfg, con, p, pending, stats)
            SPIN.done += 1
    post_process(cfg, con)
    scan_forwards(cfg, con, pending, stats)
    retag(cfg, con)
    got = failed = 0
    if download:
        got, failed = download_all(con, pending)
    stats.update(downloaded=got, failed=failed)
    return stats


# ---------------------------------------------------------------- forwarded messages (their files live in a hidden snapshot the exporter drops)
def forward_candidates(con, again=False):
    return con.execute(
        "SELECT m.id, m.channel_id, m.channel, m.author, m.ts FROM messages m WHERE TRIM(m.content) = '' AND m.reply_to IS NOT NULL "
        "AND NOT EXISTS (SELECT 1 FROM items i WHERE i.message_id = m.id)"
        + ("" if again else " AND NOT EXISTS (SELECT 1 FROM forwards f WHERE f.message_id = m.id)")
    ).fetchall()


def scan_forwards(cfg, con, pending, stats, again=False):
    """Ask Discord about empty replies: a forward keeps its files and text in message_snapshots. Returns how many forwards had files."""
    cands = forward_candidates(con, again)
    token = os.environ.get(token_var())
    if not cands or not token:
        return 0
    found = 0
    with busy("Checking forwarded messages", len(cands)):
        for c in cands:
            req = urllib.request.Request(f"{API}/channels/{c['channel_id']}/messages/{c['id']}", headers={"Authorization": f"Bot {token}", "User-Agent": UA})
            d = None
            for attempt in range(2):
                try:
                    with urllib.request.urlopen(req, timeout=30) as r:
                        d = json.load(r)
                    break
                except urllib.error.HTTPError as e:
                    if e.code == 429:
                        time.sleep(min(10, float((json.loads(e.read() or b"{}")).get("retry_after", 2))))
                        continue
                    break
                except (urllib.error.URLError, OSError, ValueError):
                    break
            SPIN.done += 1
            if d is None:
                continue
            snaps = [x.get("message") or {} for x in d.get("message_snapshots", [])]
            ref = d.get("message_reference") or {}
            origin = con.execute("SELECT channel FROM messages WHERE channel_id=? LIMIT 1", (ref.get("channel_id"),)).fetchone()
            text = chr(10).join(sn.get("content", "") for sn in snaps).strip()
            con.execute("INSERT OR REPLACE INTO forwards VALUES (?,?,?,?)", (c["id"], origin["channel"] if origin else "", text, utc(datetime.datetime.now(datetime.timezone.utc).isoformat())))
            had = False
            for sn in snaps:
                for att in sn.get("attachments", []):
                    add_item(con, cfg, f"att:{att['id']}", classify(att["filename"]), c["id"], att["filename"], att["url"], None, att.get("size"), text, c["author"], c["channel"], pending, stats, c["ts"])
                    had = True
                for u in sorted({x.rstrip(".,;:!?") for x in URL_RE.findall(text)}):
                    skip, host = noise(cfg, u)
                    if not skip:
                        add_item(con, cfg, f"lnk:{c['id']}:{hashlib.md5(u.encode()).hexdigest()[:10]}", "link", c["id"], u, u, host, None, text, c["author"], c["channel"], pending, stats, c["ts"])
                        had = True
            found += had
    con.commit()
    return found


def cmd_forwards(a):
    cfg, con = load_config(), connect()
    if not os.environ.get(token_var()):
        token_or_die()
    stats = {"messages": 0, "files": 0, "links": 0, "too_big": 0}
    pending = []
    n = len(forward_candidates(con, a.again))
    found = scan_forwards(cfg, con, pending, stats, a.again)
    retag(cfg, con)
    got, failed = download_all(con, pending) if pending else (0, 0)
    print(f"Checked {n} empty replies: {found} were forwards with files or links ({stats['files']} files, {stats['links']} links added, {got} downloaded).")


# ---------------------------------------------------------------- Trello attachments (files cards carry, with the card as context)
def trello_get(path, **params):
    q = urllib.parse.urlencode({"key": os.environ["TRELLO_API_KEY"], "token": os.environ["TRELLO_TOKEN"], **params})
    req = urllib.request.Request(f"https://api.trello.com/1{path}?{q}", headers={"User-Agent": UA})
    with urllib.request.urlopen(req, timeout=60) as r:
        return json.load(r)


def card_context(c, list_name, comments):
    nl = chr(10)
    lines = [f"Trello card #{c['idShort']}: {c['name']}", f"list: {list_name}" + (" (archived)" if c.get("closed") else "")]
    labels = [l.get("name") or l.get("color") or "" for l in c.get("labels", [])]
    if any(labels):
        lines.append("labels: " + ", ".join(x for x in labels if x))
    if c.get("desc"):
        lines.append(c["desc"].strip())
    for cl in c.get("checklists", []):
        lines.append(f"checklist {cl.get('name', '')}: " + "; ".join(i["name"] for i in cl.get("checkItems", [])))
    lines += comments
    return nl.join(lines)[:4000]


def fetch_trello(cfg, con, download=True, again=False, loud=False):
    board = (cfg.get("trello") or {}).get("board")
    if not board or not os.environ.get("TRELLO_API_KEY") or not os.environ.get("TRELLO_TOKEN"):
        if loud:
            die("needs TRELLO_API_KEY and TRELLO_TOKEN, and a board id under \"trello\": {\"board\": ...} in config.json")
        return None
    try:
        with busy("Reading Trello cards"):
            cards = trello_get(f"/boards/{board}/cards/all", attachments="true", attachment_fields="all", checklists="all",
                               fields="name,desc,idList,labels,idShort,shortUrl,closed,dateLastActivity")
            lists = {l["id"]: l["name"] for l in trello_get(f"/boards/{board}/lists", filter="all", fields="name")}
            members = {m["id"]: m["fullName"] for m in trello_get(f"/boards/{board}/members", fields="fullName")}
    except (urllib.error.URLError, OSError, ValueError) as e:
        print(paint(f"Trello: could not read the board ({e})", "red"))
        return None
    todo = [c for c in cards if c.get("attachments")]
    seen = dict(con.execute("SELECT card_id, activity FROM trello_cards").fetchall())
    todo = [c for c in todo if again or seen.get(c["id"]) != c["dateLastActivity"]]
    stats = {"messages": 0, "files": 0, "links": 0, "too_big": 0}
    pending, touched = [], []
    with busy("Indexing Trello attachments", len(todo)):
        for c in todo:
            try:
                acts = trello_get(f"/cards/{c['id']}/actions", filter="commentCard", limit=1000)
            except (urllib.error.URLError, OSError, ValueError):
                acts = []
            comments = [f"comment by {a['memberCreator']['fullName']}: {a['data']['text']}" for a in reversed(acts)]
            lname = lists.get(c["idList"], "")
            ctx = card_context(c, lname, comments)
            for att in c["attachments"]:
                mid = f"trello-{att['id']}"
                author = members.get(att.get("idMember")) or "Trello"
                ts = utc(att["date"])
                con.execute(
                    "INSERT OR REPLACE INTO messages VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",
                    (mid, "trello", c["shortUrl"], lname, "Trello", "", att.get("idMember") or "", author, ts, ctx, None, "[]"),
                )
                name = att.get("name") or att["url"]
                if att.get("isUpload"):
                    uid, kind, url, domain = f"trello:{att['id']}", classify(name), att["url"], None
                else:
                    skip, host = noise(cfg, att["url"])
                    if skip:
                        continue
                    uid, kind, url, domain = f"trello:{att['id']}", "link", att["url"], host
                add_item(con, cfg, uid, kind, mid, name, url, domain, att.get("bytes") or None, ctx, author, lname, pending, stats, att["date"])
                con.execute("UPDATE items SET tags=NULL WHERE uid=?", (uid,))
                touched.append(uid)
            con.execute("INSERT OR REPLACE INTO trello_cards VALUES (?,?)", (c["id"], c["dateLastActivity"]))
            SPIN.done += 1
    con.commit()
    retag(cfg, con)
    got, failed = download_all(con, pending) if download else (0, 0)
    print(f"Trello: {len(todo)} cards with attachments read ({len(cards)} on the board), {stats['files']} new files, {stats['links']} new links, {got} downloaded" + (f", {failed} failed" if failed else "") + ".")
    return stats


def cmd_trello(a):
    fetch_trello(load_config(), connect(), download=not a.no_download, again=a.again, loud=True)


# ---------------------------------------------------------------- tags (what a file probably is, and who it is about)
STOPWORDS = {"and", "the", "of", "for", "with", "all", "any", "files", "file", "effects", "effect", "show", "me", "i", "want", "to", "see", "from", "in",
             "related", "a", "an", "that", "could", "possibly", "contain", "about", "stuff", "things", "ones", "or", "on", "at", "is", "are", "my"}

DEFAULT_TAGGING = {
    # kind of content -> words that, in the file name or the messages around it, suggest it
    "types": {
        "model": ["model", "models", "mesh", "meshes", "fbx", "obj", "blend", "blender", "rbxm", "rbxmx", "accessory", "meshpart", "3d", "rig", "weapon"],
        "animation": ["anim", "anims", "animation", "animations", "keyframe", "keyframes", "emote", "m1", "m2", "m3", "m4", "moveset", "idle", "swing"],
        "vfx": ["vfx", "fx", "particle", "particles", "shockwave", "aura", "trail", "beam", "hitspark", "explosion", "visual"],
        "sfx": ["sfx", "sound", "sounds", "audio", "voiceline", "voice", "foley", "swoosh"],
        "music": ["music", "ost", "song", "theme", "soundtrack", "bgm"],
        "texture": ["texture", "textures", "decal", "sprite", "material", "skin"],
        "ui": ["ui", "gui", "hud", "menu", "button", "icon", "icons", "layout"],
        "script": ["script", "scripts", "code", "module", "luau", "lua"],
        "map": ["map", "maps", "terrain", "arena", "build", "island", "environment"],
        "video": ["clip", "recording", "showcase", "preview", "gameplay"],
        "concept": ["concept", "sketch", "reference", "ref", "design", "art", "drawing"],
        "doc": ["doc", "docs", "document", "notes", "plan", "spec", "guide"],
    },
    # file extension -> tags
    "ext": {
        "model": [".fbx", ".obj", ".blend", ".rbxm", ".rbxmx", ".glb", ".gltf", ".3ds", ".dae"],
        "script": [".lua", ".luau", ".py", ".cs", ".json"],
        "sfx": [".mp3", ".wav", ".ogg", ".flac", ".m4a"],
        "video": [".mp4", ".mov", ".webm", ".mkv", ".avi", ".gif"],
        "image": [".png", ".jpg", ".jpeg", ".webp", ".bmp"],
        "texture": [".psd", ".kra", ".ase", ".dds", ".tga"],
        "doc": [".pdf", ".docx", ".txt", ".md", ".xlsx", ".csv"],
        "archive": [".zip", ".rar", ".7z"],
        "place": [".rbxl", ".rbxlx"],
    },
    # extra names for a character/tag, set per archive in config.json: {"zoro": ["zorro", "roronoa"]}
    "aliases": {},
    # categories whose channels are characters (each channel name becomes a character tag)
    "character_categories": ["character"],
}


GENERIC_CHANNEL_WORDS = {"character", "characters", "movesets", "moveset", "info", "general", "chat", "channel", "main", "new", "test", "bugs", "ideas"}


def tagging(cfg):
    out = {k: dict(v) if isinstance(v, dict) else list(v) for k, v in DEFAULT_TAGGING.items()}
    for k, v in (cfg.get("tagging") or {}).items():
        if isinstance(out.get(k), dict) and isinstance(v, dict):
            out[k].update(v)
        else:
            out[k] = v
    return out


def words_of(text):
    return re.findall(r"[a-z0-9]+", (text or "").lower())


def character_names(cfg, con):
    rules = tagging(cfg)
    names = set()
    cats = [c.lower() for c in rules["character_categories"]]
    for r in con.execute("SELECT DISTINCT channel, category FROM messages"):
        if any(c in (r["category"] or "").lower() for c in cats):
            names.update(w for w in words_of(r["channel"]) if len(w) > 2 and w not in GENERIC_CHANNEL_WORDS)
    names.update(rules["aliases"].keys())
    return names


def alias_map(cfg):
    out = {}
    for tag, al in tagging(cfg)["aliases"].items():
        out[tag] = tag
        for a in al:
            out[a.lower()] = tag
    return out


def derive_tags(cfg, rules, chars, aliases, label, channel, category, texts):
    """Words (lowercase) describing one file: where it was posted, what type it looks like, which character it is about."""
    tags = set()
    ext = Path(label).suffix.lower()
    for tag, exts in rules["ext"].items():
        if ext in exts:
            tags.add(tag)
    own = set(words_of(Path(label).stem)) | set(words_of(label))
    around = set(words_of(" ".join(texts)))
    stem = Path(label).stem.lower()
    for tag, kws in rules["types"].items():
        if own & set(kws) or around & set(kws) or any(len(k) >= 4 and k in stem for k in kws):
            tags.add(tag)
    tags |= {c for c in chars if len(c) >= 4 and c in stem}
    tags |= {t for a, t in aliases.items() if len(a) >= 4 and a in stem}
    if "sfx" in tags and ext in rules["ext"]["sfx"] and ("music" in tags) and not (own | around) & set(rules["types"]["sfx"]):
        tags.discard("sfx")
    is_trello = (category or "") == "Trello"
    chan_words = set() if is_trello else set(words_of(channel))
    cat_words = set(words_of(category))
    if is_trello:
        tags.add("list-" + slug(channel))
    tags |= {w for w in chan_words if len(w) > 2} | {w for w in cat_words if len(w) > 2}
    for w in own | around | chan_words:
        t = aliases.get(w) or (w if w in chars else None)
        if t:
            tags.add(t)
    return tags


def retag(cfg, con, everything=False):
    rules = tagging(cfg)
    chars, aliases = character_names(cfg, con), alias_map(cfg)
    rows = con.execute(
        "SELECT i.id, i.label, i.kind, m.id AS mid, m.channel_id, m.channel, m.category, m.ts, m.content, m.reply_to "
        "FROM items i JOIN messages m ON m.id = i.message_id" + ("" if everything else " WHERE i.tags IS NULL")
    ).fetchall()
    with busy("Tagging files", len(rows)):
        for r in rows:
            texts = [r["content"]]
            fw = con.execute("SELECT origin_channel, content FROM forwards WHERE message_id=?", (r["mid"],)).fetchone()
            if fw:
                texts += ["forwarded", fw["origin_channel"] or "", fw["content"] or ""]
            if r["reply_to"] and not fw:
                orig = con.execute("SELECT content FROM messages WHERE id=?", (r["reply_to"],)).fetchone()
                if orig:
                    texts.append(orig["content"])
            try:
                t0 = datetime.datetime.fromisoformat(r["ts"])
            except ValueError:
                t0 = None
            for n in con.execute("SELECT content, ts FROM messages WHERE channel_id=? AND ts<=? AND id!=? ORDER BY ts DESC LIMIT 2", (r["channel_id"], r["ts"], r["mid"])):
                try:
                    if t0 and (t0 - datetime.datetime.fromisoformat(n["ts"])).total_seconds() <= 900:
                        texts.append(n["content"])
                except ValueError:
                    pass
            kind_tag = {"image": "image", "video": "video", "audio": "sfx"}.get(r["kind"])
            tags = derive_tags(cfg, rules, chars, aliases, r["label"], r["channel"], r["category"], texts)
            if kind_tag and r["kind"] != "link":
                tags.add(kind_tag)
            if r["kind"] == "link":
                tags.add("link")
            con.execute("UPDATE items SET tags=? WHERE id=?", (" " + " ".join(sorted(tags)) + " ", r["id"]))
            ctx = "\n".join(t for t in texts if t)
            if con.fts:
                row = con.execute("SELECT label, author, channel FROM items_fts WHERE rowid=?", (r["id"],)).fetchone()
                if row:
                    con.execute("DELETE FROM items_fts WHERE rowid=?", (r["id"],))
                    con.execute("INSERT INTO items_fts(rowid, label, ctx, author, channel) VALUES (?,?,?,?,?)", (r["id"], row["label"], ctx, row["author"], row["channel"] + " " + (r["category"] or "")))
            SPIN.done += 1
    con.commit()
    return len(rows)


def vocabulary(cfg, con):
    """alias word -> tag, for turning words typed in a search into tag filters."""
    rules = tagging(cfg)
    vocab = {}
    for tag, kws in rules["types"].items():
        vocab[tag] = tag
        for k in kws:
            vocab.setdefault(k, tag)
    for tag in rules["ext"]:
        vocab.setdefault(tag, tag)
    vocab["sound"] = "sfx"
    vocab["sounds"] = "sfx"
    vocab["animations"] = "animation"
    vocab["models"] = "model"
    for c in character_names(cfg, con):
        vocab[c] = c
    vocab.update(alias_map(cfg))
    return vocab


def parse_search(cfg, con, search):
    """Split a search into (tag requirements, plain words). 'zorro sound effects' -> ['zoro', 'sfx'], []"""
    vocab = vocabulary(cfg, con)
    chars = character_names(cfg, con)
    tag_req, plain = [], []
    for w in words_of(search):
        if w in STOPWORDS:
            continue
        t = vocab.get(w) or (vocab.get(w[:-1]) if w.endswith("s") else None)
        if not t and len(w) > 3:
            close = difflib.get_close_matches(w, list(chars) + list(vocab), n=1, cutoff=0.8)
            t = vocab.get(close[0]) if close else None
        if t:
            if t not in tag_req:
                tag_req.append(t)
        else:
            plain.append(w)
    return tag_req, plain, chars


# ---------------------------------------------------------------- queries
def kind_filter(t):
    return {"media": ("image", "video"), "doc": ("file",), "docs": ("file",)}.get(t, (t,))


def query_items(con, search=None, type_=None, author=None, channel=None, since=None, limit=25, offset=0):
    where, params = [], []
    if search:
        cfg = load_config()
        tag_req, words, chars = parse_search(cfg, con, search)
        for t in tag_req:
            if t in chars:  # a character: its tag OR the word anywhere in the text around the file
                where.append("(i.tags LIKE ? OR i.id IN (SELECT rowid FROM items_fts WHERE items_fts MATCH ?))")
                params += [f"% {t} %", f'"{t}"*']
            else:
                where.append("i.tags LIKE ?")
                params.append(f"% {t} %")
        if con.fts and words:
            q = " ".join(f'"{w}"*' for w in words)
            where.append("i.id IN (SELECT rowid FROM items_fts WHERE items_fts MATCH ?)")
            params.append(q)
        elif words:
            for w in words:
                where.append("i.id IN (SELECT rowid FROM items_fts WHERE label LIKE ? OR ctx LIKE ? OR author LIKE ? OR channel LIKE ?)")
                params += [f"%{w}%"] * 4
    if type_:
        ks = kind_filter(type_)
        where.append("i.kind IN (%s)" % ",".join("?" * len(ks)))
        params += list(ks)
    if author:
        where.append("m.author LIKE ?")
        params.append(f"%{author}%")
    if channel:
        where.append("(m.channel LIKE ? OR m.category LIKE ?)")
        params += [f"%{channel}%"] * 2
    if since:
        where.append("m.ts >= ?")
        params.append(parse_since(since))
    sql = (
        "SELECT i.*, m.author, m.channel, m.category, m.ts, m.content, m.channel_id, m.guild FROM items i JOIN messages m ON m.id = i.message_id"
        + (" WHERE " + " AND ".join(where) if where else "")
        + " ORDER BY m.ts DESC, i.id DESC LIMIT ? OFFSET ?"
    )
    return con.execute(sql, params + [limit, offset]).fetchall()


def print_items(rows):
    if not rows:
        print(paint("Nothing matches.", "gray"))
        return
    for r in rows:
        size = "  " + paint(f"{r['size'] / 1048576:.1f} MB", "gray") if r["size"] else ""
        miss = "  " + paint("(not downloaded)", "red") if r["kind"] != "link" and not r["local"] else ""
        label = r["label"] if r["kind"] != "link" or r["label"] == r["url"] else f"{r['label']} ({r['domain']})"
        num = paint(f"#{r['id']:<5}", "bold", "magenta")
        kind = paint(f"{r['kind']:<6}", KIND_COLOR.get(r["kind"], "white"))
        print(wrap_line(f"{num} {kind} {paint(label, 'bold', 'white')}{size}{miss}", hang=" " * 14))
        print(wrap_line(paint(r["author"], "bold", "cyan") + paint(f" · {chan_label(r)} · {ago(r['ts'])}", "gray"), indent=" " * 14))
        if r["tags"]:
            print(wrap_line(paint(r["tags"].strip().replace(" ", " · "), "teal"), indent=" " * 14))
        snippet = textwrap.shorten(r["content"].replace("\n", " "), 110, placeholder="…")
        if snippet:
            print(wrap_line(f'"{snippet}"', indent=" " * 14))
        print()


def get_item(con, n):
    r = con.execute(
        "SELECT i.*, m.author, m.channel, m.category, m.ts, m.content, m.channel_id, m.guild, m.reply_to, m.id AS mid "
        "FROM items i JOIN messages m ON m.id = i.message_id WHERE i.id=?", (n,)
    ).fetchone()
    if not r:
        die(f"no item #{n}")
    return r


# ---------------------------------------------------------------- commands: viewer
def cmd_list(a):
    con = connect()
    print_items(query_items(con, None, a.type, a.sender, a.channel, a.since, a.limit))


def cmd_search(a):
    con = connect()
    print_items(query_items(con, " ".join(a.words), a.type, a.sender, a.channel, a.since, a.limit))


def show_item(con, r):
    print(rule())
    print(wrap_line(f"{paint('#' + str(r['id']), 'bold', 'magenta')}  {paint(r['kind'], KIND_COLOR.get(r['kind'], 'white'))}  {paint(r['label'], 'bold', 'white')}", hang="    "))
    print()
    print(wrap_line(paint("from ", "gray") + paint(r["author"], "bold", "cyan") + paint(f" in {chan_label(r)}, {local_time(r['ts'])} ({ago(r['ts'])})", "gray")))
    if r["reply_to"]:
        orig = con.execute("SELECT author, content FROM messages WHERE id=?", (r["reply_to"],)).fetchone()
        if orig:
            print()
            print(wrap_line(paint("replying to ", "gray") + paint(orig["author"], "bold", "cyan") + f": \"{textwrap.shorten(orig['content'], 160, placeholder='…')}\""))
    if r["content"].strip():
        print()
        print(wrap_text(r["content"].strip()))
    print()
    if r["local"]:
        print(f"{paint('file:', 'gray')} {r['local']}   {paint('(dfiles folder ' + str(r['id']) + ' shows it in Explorer)', 'gray')}")
    elif r["kind"] != "link":
        print(f"{paint('file:', 'gray')} {paint('not downloaded (the Discord link may have expired)', 'red')}")
    if r["kind"] == "link":
        print(f"{paint('link:', 'gray')} {paint(r['url'], 'cyan')}")
    print(f"{paint('trello card:' if r['guild'] == 'trello' else 'discord:', 'gray')} {paint(msg_link(r['guild'], r['channel_id'], r['mid']), 'cyan')}")
    others = con.execute("SELECT id, kind, label FROM items WHERE message_id=? AND id != ?", (r["mid"], r["id"])).fetchall()
    if others:
        print()
        print(paint("same message also has: ", "gray") + ", ".join(f"#{o['id']} {o['label']}" for o in others))


def cmd_retag(a):
    con = connect()
    n = retag(load_config(), con, everything=True)
    print(f"Tagged {n} items.")


def cmd_tags(a):
    con = connect()
    cfg = load_config()
    if a.words:
        tag_req, plain, _ = parse_search(cfg, con, " ".join(a.words))
        print(paint("tags: ", "gray") + (", ".join(tag_req) or "(none)") + paint("   plain words: ", "gray") + (", ".join(plain) or "(none)"))
        return
    counts = {}
    for r in con.execute("SELECT tags FROM items WHERE tags IS NOT NULL"):
        for t in r["tags"].split():
            counts[t] = counts.get(t, 0) + 1
    chars = character_names(cfg, con)
    print(paint("characters: ", "gray") + (", ".join(sorted(chars)) or "(none yet)"))
    print()
    for t, n in sorted(counts.items(), key=lambda x: -x[1])[:60]:
        print(f"  {paint(t, 'cyan'):<24} {n}")


def cmd_show(a):
    con = connect()
    show_item(con, get_item(con, a.n))


def start_file(target):
    """Open a URL or file with its default app, detached from this terminal (Discord prints startup logs otherwise)."""
    if re.match(r"^[a-zA-Z][\w+.-]*://", target):
        subprocess.Popen(["rundll32.exe", "url.dll,FileProtocolHandler", target], stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                         stderr=subprocess.DEVNULL, creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
        return
    try:
        os.startfile(target)
    except (AttributeError, OSError):
        import webbrowser

        webbrowser.open(target)


def reveal(path):
    """Show a file in Explorer with it selected (detached, no console)."""
    subprocess.Popen(["explorer.exe", "/select," + str(Path(path))], stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)


def reveal_items(con, numbers):
    seen = set()
    for n in numbers:
        r = get_item(con, n)
        if not r["local"] or not Path(r["local"]).exists():
            print(paint(f"#{n}: not downloaded ({'a link' if r['kind'] == 'link' else 'the Discord link may have expired'}), nothing to show", "red"))
            continue
        if r["local"] in seen:
            continue
        seen.add(r["local"])
        print(f"#{n}: {paint(r['local'], 'cyan')}")
        reveal(r["local"])


def cmd_folder(a):
    reveal_items(connect(), a.numbers)


def cmd_path(a):
    con = connect()
    paths = []
    for n in a.numbers:
        r = get_item(con, n)
        if r["local"]:
            paths.append(r["local"])
    if not paths:
        die("none of those are downloaded")
    text = chr(10).join(paths)
    subprocess.run(["powershell", "-NoProfile", "-Command", "Set-Clipboard -Value $input"], input=text, text=True, encoding="utf-8")
    print(text)
    print(paint("copied to the clipboard", "gray"))


def cmd_open(a):
    con = connect()
    r = get_item(con, a.n)
    if a.folder:
        return reveal_items(con, [a.n])
    if a.msg:
        target = msg_link(r["guild"], r["channel_id"], r["mid"])
    elif r["local"]:
        target = r["local"]
    elif r["kind"] == "link":
        target = r["url"]
    else:
        target = msg_link(r["guild"], r["channel_id"], r["mid"])
        print("not downloaded, opening the Discord message instead")
    print(f"opening {target}")
    start_file(target)


def thumbnail(path):
    chafa = shutil.which("chafa")
    if not chafa:
        die("install chafa (winget install hpjansson.Chafa) for inline previews, or use `dfiles open`")
    src, tmp = Path(path), None
    if src.suffix.lower() in VIDEO:
        ff = shutil.which("ffmpeg")
        if not ff:
            die("install ffmpeg (winget install Gyan.FFmpeg) for video previews")
        tmp = Path(tempfile.gettempdir()) / f"dfiles-{uuid.uuid4().hex}.png"
        with busy("Making a thumbnail"):
            subprocess.run([ff, "-y", "-loglevel", "error", "-ss", "1", "-i", str(src), "-frames:v", "1", str(tmp)], capture_output=True)
        src = tmp
    if src.exists():
        subprocess.run([chafa, "--size", f"{width()}x18", str(src)])
    if tmp:
        tmp.unlink(missing_ok=True)


def cmd_preview(a):
    con = connect()
    r = get_item(con, a.n)
    if not r["local"] or r["kind"] not in ("image", "video"):
        die("preview works for downloaded images and videos")
    thumbnail(r["local"])


def cmd_browse(a):
    con = connect()
    state = {"search": " ".join(a.words) or None, "type": a.type, "offset": 0}
    per = 6
    while True:
        rows = query_items(con, state["search"], state["type"], a.sender, a.channel, a.since, per, state["offset"])
        print("\n" + rule())
        print(wrap_line(paint(f"files and links  ·  page {state['offset'] // per + 1}" + (f"  ·  search: {state['search']}" if state["search"] else "") + (f"  ·  type: {state['type']}" if state["type"] else ""), "bold", "cyan")))
        print()
        print_items(rows)
        print(menu(wrap_text("[number] show it   f <number> show in Explorer   o <number> open   [n]ext  [p]rev   /words search   t <type> filter (image video file link media)   c clear   [q]uit")))
        try:
            s = input(paint("> ", "magenta")).strip()
        except EOFError:
            return
        if s in ("q", "quit"):
            return
        if s == "n" and len(rows) == per:
            state["offset"] += per
        elif s == "p":
            state["offset"] = max(0, state["offset"] - per)
        elif s == "c":
            state.update(search=None, type=None, offset=0)
        elif s.startswith("/"):
            state.update(search=s[1:].strip() or None, offset=0)
        elif s.startswith("t "):
            state.update(type=s[2:].strip() or None, offset=0)
        elif re.match(r"^[fo]\s+\d+(\s+\d+)*$", s):
            nums = [int(x) for x in s.split()[1:]]
            if con.execute("SELECT COUNT(*) FROM items WHERE id IN (%s)" % ",".join("?" * len(nums)), nums).fetchone()[0] != len(nums):
                print("no such item")
            elif s[0] == "f":
                reveal_items(con, nums)
            else:
                for n in nums:
                    r = get_item(con, n)
                    start_file(r["local"] or r["url"] or msg_link(r["guild"], r["channel_id"], r["mid"]))
        elif s.isdigit():
            r = con.execute("SELECT 1 FROM items WHERE id=?", (int(s),)).fetchone()
            if r:
                show_item(con, get_item(con, int(s)))
                input("(Enter to go back) ")
            else:
                print("no such item")


# ---------------------------------------------------------------- commands: mentions
def mention_rows(con, include_all):
    sql = ("SELECT x.id AS xid, x.why, x.status, x.note, m.* FROM mentions x JOIN messages m ON m.id = x.message_id"
           + ("" if include_all else " WHERE x.status = 'open'") + " ORDER BY m.ts DESC")
    return con.execute(sql).fetchall()


def mention_head(r, long=False):
    tag = ""
    if r["status"] == "answered":
        tag = "  " + paint("[answered]", "green")
    elif r["status"] == "done":
        tag = "  " + paint("[done]", "gray")
    who = paint(r["author"], "bold", "cyan")
    where = f" in {chan_label(r)}, {local_time(r['ts'])}" if long else f" · {chan_label(r)} · {ago(r['ts'])}"
    return f"{paint('@' + str(r['xid']), 'bold', 'magenta')} {who} {paint(r['why'], 'yellow')}{paint(where, 'gray')}{tag}"


def print_mentions(rows):
    if not rows:
        print(paint("No mentions are waiting for you.", "gray"))
        return
    con = connect()
    for r in rows:
        print(wrap_line(mention_head(r), hang=" " * 6))
        text = textwrap.shorten(r["content"].replace("\n", " "), 260, placeholder="…")
        print(wrap_line(f'"{text}"', indent=" " * 6))
        n_files = con.execute("SELECT COUNT(*) FROM items WHERE message_id=?", (r["id"],)).fetchone()[0]
        if n_files:
            print(wrap_line(paint(f"{n_files} attachment(s)/link(s) on this message", "gray"), indent=" " * 6))
        print()


def cmd_mentions(a):
    con = connect()
    if a.action == "done":
        ids = [x for x in a.args]
        if ids == ["all"]:
            con.execute("UPDATE mentions SET status='done', note='marked done' WHERE status='open'")
        else:
            for i in ids:
                con.execute("UPDATE mentions SET status='done', note='marked done' WHERE id=?", (int(i.lstrip("@")),))
        con.commit()
        print("marked done")
        return
    if a.action in ("show", "open"):
        if not a.args:
            die(f"dfiles mentions {a.action} <number>")
        row = con.execute("SELECT x.id AS xid, x.why, m.* FROM mentions x JOIN messages m ON m.id=x.message_id WHERE x.id=?", (int(a.args[0].lstrip("@")),)).fetchone()
        if not row:
            die("no such mention")
        if a.action == "open":
            start_file(msg_link(row["guild"], row["channel_id"], row["id"]))
            return
        print(rule())
        print(wrap_line(mention_head({**dict(row), "status": "open"}, long=True), hang="    "))
        before = con.execute("SELECT author, content FROM messages WHERE channel_id=? AND ts < ? ORDER BY ts DESC LIMIT 3", (row["channel_id"], row["ts"])).fetchall()[::-1]
        if before:
            print("\n" + paint("before it:", "gray"))
            for b in before:
                print(wrap_line(f"{paint(b['author'], 'cyan')}: {textwrap.shorten(b['content'].replace(chr(10), ' '), 200, placeholder='…')}", indent="  ", hang="    "))
        print("\n" + wrap_text(row["content"]))
        for it in con.execute("SELECT id, kind, label FROM items WHERE message_id=?", (row["id"],)):
            print(f"\n{paint('#' + str(it['id']), 'bold', 'magenta')} {paint(it['kind'], KIND_COLOR.get(it['kind'], 'white'))} {it['label']}")
        print("\n" + f"{paint('discord:', 'gray')} {paint(msg_link(row['guild'], row['channel_id'], row['id']), 'cyan')}")
        return
    print_mentions(mention_rows(con, a.all))
    if not a.all:
        print("(`dfiles mentions show 12`, `... open 12`, `... done 12`, `... done all`; `--all` includes answered ones)")


# ---------------------------------------------------------------- Discord API + channels
def token_var():
    """Each archive can name its own bot's token variable in config.json ("token_env")."""
    cfg = json.loads(CONFIG_PATH.read_text(encoding="utf-8-sig")) if CONFIG_PATH.exists() else {}
    return cfg.get("token_env") or "TASKS_DISCORD_BOT_TOKEN"


def token_or_die():
    t = os.environ.get(token_var())
    if not t:
        die(f"set {token_var()} (user environment variable) with your bot token, then restart the terminal")
    return t


def api_get(path, token):
    req = urllib.request.Request(API + path, headers={"Authorization": f"Bot {token}", "User-Agent": UA})
    try:
        with busy("Asking Discord for the channel list"):
            with urllib.request.urlopen(req, timeout=30) as r:
                return json.load(r)
    except urllib.error.HTTPError as e:
        die(f"Discord API {e.code} on {path} (is the bot still in the server?)")
    except urllib.error.URLError as e:
        die(f"cannot reach Discord: {e.reason}")


def channel_kind(cfg, ch, cats):
    k = cfg["kinds"]
    if f"channel:{ch['id']}" in k:
        return k[f"channel:{ch['id']}"]
    if ch.get("parent_id") and f"category:{ch['parent_id']}" in k:
        return k[f"category:{ch['parent_id']}"]
    return cfg["default_kind"]


TEXTY = (0, 2, 5, 13, 15)


def cmd_channels(a):
    cfg = need(load_config(), "guild")
    token = token_or_die()
    chans = api_get(f"/guilds/{cfg['guild']}/channels", token)
    cats = sorted([c for c in chans if c["type"] == 4], key=lambda c: c["position"])
    groups = [(c, sorted([x for x in chans if x.get("parent_id") == c["id"] and x["type"] in TEXTY], key=lambda x: x["position"])) for c in cats]
    loose = [x for x in chans if not x.get("parent_id") and x["type"] in TEXTY]
    if a.set:
        name, kind = a.set
        if kind not in ("tasks", "files", "ignore"):
            die("kind must be tasks, files or ignore")
        match = [c for c in chans if c["id"] == name or c["name"].strip("= ").lower() == name.strip("= ").lower()]
        if not match:
            die(f"no channel or category named '{name}'")
        c = match[0]
        cfg["kinds"][("category:" if c["type"] == 4 else "channel:") + c["id"]] = kind
        save_config(cfg)
        print(f"{c['name']} -> {kind}")
        return
    print(paint("kinds: ", "gray") + paint("tasks", "green") + paint(" = scanned for cards + files/links archived;  ", "gray") + paint("files", "cyan")
          + paint(" = files/links archived only;  ", "gray") + paint("ignore", "red") + paint(" = skipped\n", "gray"))
    for c, kids in groups:
        ckind = cfg["kinds"].get(f"category:{c['id']}", cfg["default_kind"])
        print(f"{paint(c['name'], 'bold', 'blue')}   [{paint(ckind, CHANNEL_KIND_COLOR.get(ckind, 'white'))}]")
        for x in kids:
            ek = channel_kind(cfg, x, cats)
            flag = "  " + paint("← NEW", "bold", "orange") if x["id"] not in cfg["known"] and cfg["known"] else ""
            ov = "" if f"channel:{x['id']}" not in cfg["kinds"] else "  " + paint("(override)", "gray")
            print(f"    {x['name']:<26} {paint(ek, CHANNEL_KIND_COLOR.get(ek, 'white'))}{ov}{flag}")
    if loose:
        print(paint("(no category)", "bold", "blue"))
        for x in loose:
            ov = "  " + paint("(override)", "gray") if "channel:" + x["id"] in cfg["kinds"] else ""
            ek = channel_kind(cfg, x, cats)
            print(f"    {x['name']:<26} {paint(ek, CHANNEL_KIND_COLOR.get(ek, 'white'))}{ov}")
    if a.edit:
        print()
        for c, kids in groups:
            cur = cfg["kinds"].get(f"category:{c['id']}", cfg["default_kind"])
            s = input(f"{c['name']} is '{cur}'. [t]asks [f]iles [i]gnore, Enter keeps > ").strip().lower()
            pick = {"t": "tasks", "f": "files", "i": "ignore"}.get(s[:1])
            if pick:
                cfg["kinds"][f"category:{c['id']}"] = pick
        save_config(cfg)
        print("saved")
    else:
        print("\nChange a category or channel: dfiles channels set \"ANIMATING\" tasks      (or: dfiles channels --edit)")


# ---------------------------------------------------------------- commands: ingest / fetch
def cmd_import(a):
    cfg = need(load_config(), "me")
    con = connect()
    paths = []
    for p in a.paths:
        pp = Path(p)
        paths += sorted(pp.glob("*.json")) if pp.is_dir() else [pp]
    stats = run_ingest(cfg, con, paths, download=not a.no_download)
    print_stats(stats)
    show_waiting_mentions(con)


def print_stats(stats):
    line = paint(f"+ {stats['messages']} new messages, {stats['files']} files, {stats['links']} links", "bold", "green")
    if stats.get("downloaded"):
        line += paint(f", downloaded {stats['downloaded']}", "green")
    if stats.get("failed"):
        line += paint(f", {stats['failed']} could not be downloaded (expired link?)", "orange")
    if stats.get("too_big"):
        line += paint(f", {stats['too_big']} over the size limit (kept as links)", "yellow")
    print(wrap_line(line))


def show_waiting_mentions(con):
    rows = mention_rows(con, False)
    if rows:
        print("\n" + paint(f"{len(rows)} mention(s) waiting for your reply:", "bold", "orange") + "\n")
        print_mentions(rows[:8])
        if len(rows) > 8:
            print(paint(f"... and {len(rows) - 8} more: dfiles mentions", "gray"))


def cmd_fetch(a):
    cfg = need(load_config(), "guild", "me")
    token = token_or_die()
    chans = api_get(f"/guilds/{cfg['guild']}/channels", token)
    cats = {c["id"]: c for c in chans if c["type"] == 4}
    include = [c for c in chans if c["type"] in TEXTY and channel_kind(cfg, c, cats) != "ignore"]
    if a.channel:
        wanted = {w.strip("= ").lower() for w in a.channel}
        include = [c for c in include if c["id"] in a.channel or c["name"].strip("= ").lower() in wanted]
        if not include:
            die("no channel matches " + ", ".join(a.channel))
    denied = []

    def probe(c):
        for attempt in range(3):
            req = urllib.request.Request(f"{API}/channels/{c['id']}/messages?limit=1", headers={"Authorization": f"Bot {token}", "User-Agent": UA})
            try:
                urllib.request.urlopen(req, timeout=20).read()
                return True
            except urllib.error.HTTPError as e:
                if e.code == 429:
                    time.sleep(2)
                    continue
                return e.code not in (401, 403)
            except urllib.error.URLError:
                return True
        return True

    with busy("Checking which channels the bot can read"):
        with ThreadPoolExecutor(8) as pool:
            ok_flags = list(pool.map(probe, include))
    denied = [c for c, ok in zip(include, ok_flags) if not ok]
    include = [c for c, ok in zip(include, ok_flags) if ok]
    if denied:
        print(paint(f"The bot cannot read {len(denied)} channel(s). Give its role View Channel + Read Message History there:", "bold", "orange"))
        for c in denied:
            parent = cats.get(c.get("parent_id"), {}).get("name", "")
            print(f"  - {parent.strip('= ').lower()}/{c['name']}  [{channel_kind(cfg, c, cats)}]")
        print()
    if not include:
        die("the bot can't read any channel")
    new = [c for c in include if c["id"] not in cfg["known"]]
    if cfg["known"] and new and not a.channel:
        print(paint("New channels found (archived as 'files' until you decide, `dfiles channels --edit`):", "bold", "yellow"))
        for c in new:
            print(f"  {paint('+', 'bold', 'yellow')} {c['name']}")
    since = a.since or ("30d" if not cfg["last_fetch"] else None)
    if a.since == "all":
        after = None
    elif since:
        after = parse_since(since)
    else:
        after = cfg["last_fetch"]
    started = datetime.datetime.now(datetime.timezone.utc).replace(tzinfo=None) - datetime.timedelta(minutes=5)
    export_ids, narrowed = [c["id"] for c in include], False
    if after and not a.channel:
        # Skip channels and active threads whose last message is older than the cutoff: the exporter would still
        # visit each one (and every archived thread) just to find nothing new, which takes minutes.
        cutoff = datetime.datetime.strptime(after, "%Y-%m-%dT%H:%M:%S")

        def fresh(mid):
            if not mid:
                return False
            ms = (int(mid) >> 22) + 1420070400000
            return datetime.datetime.fromtimestamp(ms / 1000, datetime.timezone.utc).replace(tzinfo=None) >= cutoff

        by_id = {c["id"]: c for c in include}
        export_ids = [c["id"] for c in include if fresh(c.get("last_message_id"))]
        data = api_get(f"/guilds/{cfg['guild']}/threads/active", token) or {}
        export_ids += [t["id"] for t in data.get("threads", []) if t.get("parent_id") in by_id and fresh(t.get("last_message_id"))]
        narrowed = True
    if narrowed and not export_ids:
        con = connect()
        cfg["known"] = sorted(set(cfg["known"]) | {c["id"] for c in include})
        cfg["last_fetch"] = started.strftime("%Y-%m-%dT%H:%M:%S")
        save_config(cfg)
        print(paint(f"Nothing new since {after[:16].replace('T', ' ')} UTC.", "gray"))
        show_waiting_mentions(con)
        return
    if RAW.exists():
        shutil.rmtree(RAW)
    RAW.mkdir(parents=True)
    cmd = [DCE, "export", "-f", "Json", "--parallel", "4", "--fuck-russia", "-o", str(RAW) + "\\"]
    if not narrowed:
        cmd += ["--include-threads", "All"]
    for cid in export_ids:
        cmd += ["-c", cid]
    if after:
        cmd += ["--after", after + "Z"]
    env = {**os.environ, "DISCORD_TOKEN": token}
    what = f"{len(export_ids)} channel(s)/thread(s) with new messages" if narrowed else f"{len(export_ids)} channels"
    with busy(f"Exporting messages from {what}" + (f" since {after[:10]}" if after else "")):
        r = subprocess.run(cmd, env=env, capture_output=True, text=True, encoding="utf-8", errors="replace")
    if r.returncode != 0:
        tail = "\n".join((r.stderr or r.stdout).strip().splitlines()[-6:]).replace(token, "***")
        die(f"DiscordChatExporter failed:\n{tail}")
    files = sorted(RAW.glob("*.json"))
    con = connect()
    stats = run_ingest(cfg, con, files, download=not a.no_download)
    cfg["known"] = sorted(set(cfg["known"]) | {c["id"] for c in include})
    if not a.channel:
        cfg["last_fetch"] = started.strftime("%Y-%m-%dT%H:%M:%S")
    save_config(cfg)
    print(f"Read {len(files)} channel/thread exports.")
    print_stats(stats)
    fetch_trello(cfg, con, not a.no_download)
    show_waiting_mentions(con)


def main():
    ap = argparse.ArgumentParser(prog="dfiles", description="Browse every file and link from your Discord server, and track where you were mentioned.")
    sub = ap.add_subparsers(dest="cmd")

    def filters(sp, many=True):
        sp.add_argument("--type", help="image, video, audio, file, link, media (image+video)")
        sp.add_argument("--from", dest="sender", help="sender name contains")
        sp.add_argument("--channel", help="channel or category name contains")
        sp.add_argument("--since", help="7d, 12h, 2w or a date")
        if many:
            sp.add_argument("--limit", type=int, default=25)

    sp = sub.add_parser("list", help="newest files and links (default)")
    filters(sp)
    sp.set_defaults(fn=cmd_list)
    sp = sub.add_parser("search", help="search file names and the messages around them")
    sp.add_argument("words", nargs="+")
    filters(sp)
    sp.set_defaults(fn=cmd_search)
    sp = sub.add_parser("tags", help="how a search is understood, or every tag with its count: dfiles tags zorro sound")
    sp.add_argument("words", nargs="*")
    sp.set_defaults(fn=cmd_tags)
    sp = sub.add_parser("trello", help="index files attached to Trello cards (also part of fetch)")
    sp.add_argument("--again", action="store_true", help="re-read every card, not only changed ones")
    sp.add_argument("--no-download", action="store_true")
    sp.set_defaults(fn=cmd_trello)
    sp = sub.add_parser("forwards", help="find files inside forwarded messages (the exporter misses them)")
    sp.add_argument("--again", action="store_true", help="re-check forwards already checked")
    sp.set_defaults(fn=cmd_forwards)
    sp = sub.add_parser("retag", help="recompute the tags of every file (after changing tag rules in config.json)")
    sp.set_defaults(fn=cmd_retag)
    sp = sub.add_parser("browse", help="page through files and links interactively")
    sp.add_argument("words", nargs="*")
    filters(sp, many=False)
    sp.set_defaults(fn=cmd_browse)
    sp = sub.add_parser("show", help="full context for one item")
    sp.add_argument("n", type=int)
    sp.set_defaults(fn=cmd_show)
    sp = sub.add_parser("open", help="open the file (or link) in its default app")
    sp.add_argument("n", type=int)
    sp.add_argument("--msg", action="store_true", help="open the Discord message instead")
    sp.add_argument("--folder", "-f", action="store_true", help="show it in Explorer instead of opening it")
    sp.set_defaults(fn=cmd_open)
    sp = sub.add_parser("folder", help="show file(s) in Explorer, selected, so you can drag them into Studio: dfiles folder 138 139")
    sp.add_argument("numbers", nargs="+", type=int)
    sp.set_defaults(fn=cmd_folder)
    sp = sub.add_parser("path", help="copy the file path(s) to the clipboard")
    sp.add_argument("numbers", nargs="+", type=int)
    sp.set_defaults(fn=cmd_path)
    sp = sub.add_parser("preview", help="thumbnail in the terminal (needs chafa; ffmpeg for video)")
    sp.add_argument("n", type=int)
    sp.set_defaults(fn=cmd_preview)
    sp = sub.add_parser("mentions", help="where you were mentioned and haven't replied")
    sp.add_argument("action", nargs="?", choices=["show", "open", "done"], help="show N | open N | done N.. | done all")
    sp.add_argument("args", nargs="*")
    sp.add_argument("--all", action="store_true", help="include answered and done mentions")
    sp.set_defaults(fn=cmd_mentions)
    sp = sub.add_parser("channels", help="which channels are scanned for tasks / files / ignored")
    sp.add_argument("--edit", action="store_true", help="set each category's kind interactively")
    sp.add_argument("--set", nargs=2, metavar=("NAME", "KIND"))
    sp.set_defaults(fn=cmd_channels)
    sp = sub.add_parser("fetch", help="pull new messages from Discord with the bot, index files, links, mentions")
    sp.add_argument("--since", help="first run default 30d; 'all' for everything; 7d, 2026-11-01")
    sp.add_argument("--no-download", action="store_true")
    sp.add_argument("--channel", action="append", help="only this channel (name or id, repeatable), e.g. to backfill one channel's history")
    sp.set_defaults(fn=cmd_fetch)
    sp = sub.add_parser("import", help="index existing DiscordChatExporter JSON files or folders")
    sp.add_argument("paths", nargs="+")
    sp.add_argument("--no-download", action="store_true")
    sp.set_defaults(fn=cmd_import)

    a = ap.parse_args()
    if not a.cmd:
        a = ap.parse_args(["list"])
    try:
        a.fn(a)
    except KeyboardInterrupt:
        print("\n(interrupted)", file=sys.stderr)
        sys.exit(130)


if __name__ == "__main__":
    main()
