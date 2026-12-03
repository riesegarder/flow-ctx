"""Files and links: every attachment and every link in a message, card or comment ends up on disk with where it came from.

Each gets a number (f42) and a row in `files`, plus a sidecar <file>.ctx.json beside it (url, source, author, time,
conversation). Links go through a handler:
  Discord message / Trello card links  -> not downloaded; `ctx show` resolves them inside the copy
  Google Docs, Sheets, Slides          -> exported (docx/xlsx/pdf + text); private ones are marked "needs access"
  YouTube, Medal, Streamable, Twitch.. -> downloaded with yt-dlp (on PATH)
  a direct file                        -> downloaded
  any other page                       -> its title and text
Videos are compressed with ffmpeg only when the project turns it on ("files": {"compress": {...}}).
"""
import hashlib
import html
import html.parser
import json
import os
import re
import shutil
import subprocess
import sys
import threading
import urllib.error
import urllib.parse
import urllib.request
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
from pathlib import Path

from out import die, n, paint

URL = re.compile(r"https?://[^\s<>\"'`|\[\]]+")
INTERNAL = re.compile(r"https?://(?:(?:www\.|ptb\.|canary\.)?discord(?:app)?\.com/channels/|trello\.com/[cb]/)")
DRIVE = re.compile(r"https?://drive\.google\.com/(?:file/d/|open\?id=|uc\?(?:export=download&)?id=)([\w-]{20,})")
TRELLO_FILE = re.compile(r"https?://(?:api\.)?trello\.com/1/cards/")
GOOGLE = re.compile(r"https?://docs\.google\.com/(document|spreadsheets|presentation)/d/([\w-]{20,})")
VIDEO = re.compile(r"https?://(?:[\w-]+\.)?(?:youtube\.com/(?:watch|shorts|live)|youtu\.be/|medal\.tv/|streamable\.com/|clips\.twitch\.tv/|"
                   r"twitch\.tv/\w+/clip/|twitch\.tv/videos/|vimeo\.com/\d|tiktok\.com/.+/video/)")
FILE_EXT = {".png", ".jpg", ".jpeg", ".gif", ".webp", ".bmp", ".svg", ".mp4", ".mov", ".webm", ".mkv", ".avi", ".mp3", ".wav",
            ".ogg", ".m4a", ".flac", ".pdf", ".zip", ".rar", ".7z", ".txt", ".md", ".json", ".csv", ".lua", ".luau", ".rbxm",
            ".rbxmx", ".rbxl", ".rbxlx", ".fbx", ".obj", ".blend", ".psd", ".docx", ".xlsx", ".pptx"}
VIDEO_EXT = {".mp4", ".mov", ".webm", ".mkv", ".avi", ".m4v"}
TEXT_EXT = {".txt", ".md", ".csv", ".json", ".lua", ".luau"}
WORKERS = 4
MAX_TRIES = 5
TEXT_LIMIT = 400_000
UA = {"User-Agent": "Mozilla/5.0 (compatible; ctx; +https://github.com/riesegarder/flow-ctx)"}


def now_iso():
    return datetime.now(timezone.utc).isoformat()


def safe(name, limit=80):
    name = re.sub(r'[<>:"/\\|?*\x00-\x1f]+', "_", name or "file").strip(" .") or "file"
    stem, ext = os.path.splitext(name)
    return stem[: limit - len(ext)] + ext


def slug(text):
    return re.sub(r"[^\w-]+", "-", (text or "misc").lower()).strip("-")[:40] or "misc"


def link_key(url):
    return "link:" + hashlib.sha1(url.encode("utf-8")).hexdigest()[:20]


def clean_url(u):
    u = u.rstrip(".,;:!?*_~>")
    while u.endswith(")") and u.count("(") < u.count(")"):
        u = u[:-1]
    return u


def ext_of(url):
    return os.path.splitext(urllib.parse.urlparse(url).path)[1].lower()


def links_in(text):
    for u in URL.findall(text or ""):
        u = clean_url(u)
        if not INTERNAL.match(u):
            yield u


# ---------------------------------------------------------------- finding what to download
def collect(p, con):
    """Queue every attachment and link not queued yet. Cheap: only messages not scanned before, and the board."""
    added = 0
    names = dict(con.execute("SELECT id, name FROM d_channels").fetchall())
    parents = dict(con.execute("SELECT id, parent_id FROM d_channels").fetchall())
    users = {r[0]: r[1] or r[2] for r in con.execute("SELECT id, display, username FROM d_users")}
    rows = con.execute("SELECT id, channel_id, author_id, ts, raw FROM d_messages WHERE files_done IS NULL").fetchall()
    for mid, cid, aid, ts, raw in rows:
        m = json.loads(raw)
        folder = slug(names.get(parents.get(cid)) or names.get(cid))
        base = {"source": "message", "source_id": str(mid), "channel_id": cid, "author": users.get(aid), "ts": ts, "folder": folder}
        atts = list(m.get("attachments") or [])
        for snap in m.get("message_snapshots") or []:
            atts += (snap.get("message") or {}).get("attachments") or []
        for a in atts:
            added += queue(con, f"d-att:{a['id']}", "attachment", a.get("url"), a.get("filename"), a.get("content_type"), a.get("size"), **base)
        text = (m.get("content") or "") + " " + " ".join((s.get("message") or {}).get("content") or "" for s in m.get("message_snapshots") or [])
        for u in links_in(text):
            added += queue(con, link_key(u), "link", u, None, None, None, **base)
        con.execute("UPDATE d_messages SET files_done=1 WHERE id=?", (mid,))
    members = {r[0]: r[1] for r in con.execute("SELECT id, full_name FROM t_members")}
    for c in con.execute('SELECT id, "desc", last_activity FROM t_cards WHERE gone=0').fetchall():
        base = {"source": "card", "source_id": c["id"], "card_id": c["id"], "ts": c["last_activity"], "folder": "trello"}
        for u in links_in(c["desc"]):
            added += queue(con, link_key(u), "link", u, None, None, None, **base)
    for a in con.execute("SELECT * FROM t_attachments").fetchall():
        base = {"source": "card", "source_id": a["card_id"], "card_id": a["card_id"], "ts": a["date"], "folder": "trello",
                "author": members.get(a["member_id"])}
        if a["is_upload"]:
            added += queue(con, f"t-att:{a['id']}", "attachment", a["url"], a["name"], a["mime"], a["bytes"], **base)
        elif a["url"] and not INTERNAL.match(a["url"]):
            added += queue(con, link_key(a["url"]), "link", a["url"], a["name"], None, None, **base)
    for x in con.execute("SELECT id, card_id, date, member_id, data FROM t_actions WHERE type='commentCard' AND deleted=0").fetchall():
        base = {"source": "comment", "source_id": x["id"], "card_id": x["card_id"], "ts": x["date"], "folder": "trello",
                "author": members.get(x["member_id"])}
        for u in links_in(json.loads(x["data"]).get("text")):
            added += queue(con, link_key(u), "link", u, None, None, None, **base)
    con.commit()
    return added


def queue(con, key, kind, url, name, mime, size, source, source_id, ts, folder, channel_id=None, card_id=None, author=None):
    if not url:
        return 0
    cur = con.execute("""INSERT OR IGNORE INTO files(key, kind, url, name, mime, size, source, source_id, card_id, channel_id, author, ts, folder)
                         VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                      (key, kind, url, name, mime, size, source, source_id, card_id, channel_id, author, ts, folder))
    if cur.rowcount:
        return 1
    if kind == "attachment":  # Discord signs attachment URLs for a day; keep the newest one
        con.execute("UPDATE files SET url=? WHERE key=? AND status!='ok'", (url, key))
    return 0


# ---------------------------------------------------------------- downloading
class Fetch:
    """What the download threads share."""

    def __init__(self, p, discord=None, trello=None):
        self.p = p
        self.discord = discord
        self.trello = trello
        self.cfg = p.config.get("files") or {}
        self.ffmpeg = shutil.which("ffmpeg")
        self.ffprobe = shutil.which("ffprobe")

    def get(self, url, headers=None, dest=None, timeout=60):
        """(status, headers, body or None, final url). With dest, streams the body into that file."""
        req = urllib.request.Request(url, headers={**UA, **(headers or {})})
        try:
            with urllib.request.urlopen(req, timeout=timeout) as r:
                h = {k.lower(): v for k, v in r.headers.items()}
                if dest is None:
                    return r.status, h, r.read(TEXT_LIMIT * 5), r.geturl()
                tmp = Path(str(dest) + ".part")
                with open(tmp, "wb") as f:
                    shutil.copyfileobj(r, f, 1 << 20)
                os.replace(tmp, dest)
                return r.status, h, None, r.geturl()
        except urllib.error.HTTPError as e:
            return e.code, {k.lower(): v for k, v in (e.headers or {}).items()}, None, url

    def place(self, row, name):
        d = self.p.files / (row["ts"] or now_iso())[:7] / (row["folder"] or "misc")
        d.mkdir(parents=True, exist_ok=True)
        if not os.path.splitext(name)[1] and ext_of(row["url"] or ""):
            name += ext_of(row["url"])
        return d / safe(f"f{row['n']}-{name}")


def download(p, con, progress, discord=None, trello=None, retry=True):
    """Queue new attachments and links, then fetch what's pending. A summary line, or None if nothing happened."""
    if (p.config.get("files") or {}).get("download") is False:
        return None
    collect(p, con)
    limit = int(os.environ.get("CTX_FILES_LIMIT") or 0) or None
    where = "status='pending'" + (f" OR (status='failed' AND tries<{MAX_TRIES})" if retry else "")
    todo = con.execute(f"SELECT * FROM files WHERE {where} ORDER BY n DESC" + (f" LIMIT {limit}" if limit else "")).fetchall()
    if not todo:
        return None
    import store

    p.files.mkdir(parents=True, exist_ok=True)
    f = Fetch(p, discord, trello)
    stats = {"ok": 0, "failed": 0, "needs_access": 0, "bytes": 0, "done": 0}
    lock = threading.Lock()
    local = threading.local()

    def db():
        c = getattr(local, "con", None)
        if c is None:
            c = local.con = store.connect(p.db_path)
        return c

    def one(row):
        c = db()
        try:
            res = handle(f, row)
        except Exception as e:  # one bad link must not stop the rest; the row says what went wrong
            res = {"status": "failed", "error": f"{type(e).__name__}: {e}"[:300]}
        res.setdefault("status", "ok")
        title = res.pop("title_text", None)
        text = " ".join(x for x in (row["name"], row["url"], title, res.pop("text", None)) if x)
        if title:
            res["title"] = title
        res["tries"] = row["tries"] + (0 if res.pop("free_try", False) else 1)
        res["done_at"] = now_iso()
        if res["status"] == "ok":
            res["error"] = None
        if res.get("path"):
            res["path"] = str(Path(res["path"]).relative_to(p.data)).replace("\\", "/")
        cols = ", ".join(f"{k}=?" for k in res)
        c.execute(f"UPDATE files SET {cols} WHERE n=?", [*res.values(), row["n"]])
        c.execute("DELETE FROM f_fts WHERE rowid=?", (row["n"],))
        c.execute("INSERT INTO f_fts(rowid, text) VALUES (?,?)", (row["n"], text[:TEXT_LIMIT]))
        c.commit()
        if res["status"] == "ok" and res.get("path"):
            sidecar(p, c, row["n"])
        with lock:
            stats[res["status"] if res["status"] in stats else "failed"] += 1
            stats["bytes"] += res.get("size") or 0
            stats["done"] += 1
            progress.update(f"files: {stats['done']}/{len(todo)} · {stats['bytes'] / 1e6:.0f} MB")

    with ThreadPoolExecutor(max_workers=WORKERS) as pool:
        list(pool.map(one, todo))
    progress.done()
    bits = [f"{n(stats['ok'])} saved ({stats['bytes'] / 1e6:.0f} MB)"]
    if stats["needs_access"]:
        bits.append(f"{n(stats['needs_access'])} need access")
    if stats["failed"]:
        bits.append(f"{n(stats['failed'])} failed (tried again next sync)")
    left = con.execute("SELECT COUNT(*) FROM files WHERE status='pending'").fetchone()[0]
    if left:
        bits.append(f"{n(left)} still to fetch")
    return f"{paint('files', 'head')}    " + ", ".join(bits)


def handle(f, row):
    url = row["url"]
    if row["key"].startswith("d-att:"):
        return discord_attachment(f, row)
    if row["key"].startswith("t-att:") or TRELLO_FILE.match(url):
        dest = f.place(row, row["name"] or "file")
        status, h, _, _ = f.get(url, headers=f.trello.headers() if f.trello else {}, dest=dest, timeout=300)
        if status >= 400:
            return {"status": "failed", "error": f"HTTP {status}"}
        return finish(f, row, dest, h.get("content-type"))
    g = GOOGLE.match(url)
    if g:
        return google(f, row, g.group(1), g.group(2))
    d = DRIVE.match(url)
    if d:
        return drive(f, row, d.group(1))
    if VIDEO.match(url):
        return video(f, row)
    return page_or_file(f, row)


def discord_attachment(f, row):
    dest = f.place(row, row["name"] or "file")
    status, h, _, _ = f.get(row["url"], dest=dest, timeout=300)
    if status in (403, 404, 410) and f.discord and row["source"] == "message":
        # the signed URL expired: read the message again for a fresh one (a read; nothing changes on Discord)
        m = f.discord.get(f"/channels/{row['channel_id']}/messages/{row['source_id']}")
        atts = list(m.get("attachments") or []) + [a for s in m.get("message_snapshots") or [] for a in (s.get("message") or {}).get("attachments") or []]
        fresh = next((a["url"] for a in atts if f"d-att:{a['id']}" == row["key"]), None)
        if fresh:
            status, h, _, _ = f.get(fresh, dest=dest, timeout=300)
    if status >= 400:
        return {"status": "failed", "error": f"HTTP {status}"}
    return finish(f, row, dest, h.get("content-type"))


def finish(f, row, dest, mime):
    res = {"path": str(dest), "size": dest.stat().st_size, "mime": mime or row["mime"], "name": row["name"] or dest.name}
    if dest.suffix.lower() in VIDEO_EXT or (mime or "").startswith("video/"):
        res.update(compress(f, Path(dest)))
    if Path(res["path"]).suffix.lower() in TEXT_EXT:
        res["text"] = Path(res["path"]).read_text(encoding="utf-8", errors="replace")[:TEXT_LIMIT]
    return res


def google(f, row, kind, doc):
    base = f"https://docs.google.com/{kind}/d/{doc}"
    (fext, fpath), (text_ext, tpath) = {"document": [("docx", "export?format=docx"), ("txt", "export?format=txt")],
                                        "spreadsheets": [("xlsx", "export?format=xlsx"), ("csv", "export?format=csv")],
                                        "presentation": [("pdf", "export/pdf"), ("txt", "export/txt")]}[kind]
    status, h, body, final = f.get(f"{base}/{tpath}")
    if status >= 400 or "accounts.google.com" in (final or "") or (h.get("content-type") or "").startswith("text/html"):
        return {"status": "needs_access", "kind": "doc", "error": f"private {kind}: share it by link, or it stays listed as needs access"}
    text = (body or b"").decode("utf-8-sig", "replace")
    title = None
    _, _, page, _ = f.get(base + "/edit")
    m = re.search(rb"<title>(.*?)</title>", page or b"", re.S)
    if m:
        title = html.unescape(m.group(1).decode("utf-8", "replace")).rsplit(" - Google", 1)[0].strip() or None
    name = safe((title or doc) + "." + fext)
    dest = f.place(row, name)
    status, _, _, _ = f.get(f"{base}/{fpath}", dest=dest, timeout=300)
    tdest = dest.with_name(dest.name + "." + text_ext)
    tdest.write_text(text, encoding="utf-8")
    if status >= 400:
        dest = tdest
    return {"path": str(dest), "size": dest.stat().st_size, "name": name, "kind": "doc", "title_text": title,
            "text_path": str(tdest.relative_to(f.p.data)).replace("\\", "/"), "text": text[:TEXT_LIMIT]}


def drive(f, row, file_id):
    """A Google Drive file shared by link: the file itself (big ones too), or "needs access"."""
    probe_url = f"https://drive.google.com/file/d/{file_id}/view"
    _, _, page, _ = f.get(probe_url)
    m = re.search(rb'<meta property="og:title" content="([^"]*)"', page or b"")
    name = html.unescape(m.group(1).decode("utf-8", "replace")) if m else file_id
    dest = f.place(row, name)
    status, h, _, final = f.get(f"https://drive.usercontent.google.com/download?id={file_id}&export=download&confirm=t", dest=dest, timeout=600)
    if status >= 400 or (h.get("content-type") or "").startswith("text/html"):
        dest.unlink(missing_ok=True)
        return {"status": "needs_access", "kind": "file", "error": "private Google Drive file: share it by link, or it stays listed as needs access"}
    res = finish(f, row, dest, h.get("content-type"))
    res.update({"kind": "file", "title_text": name, "name": name})
    return res


YT_DLP_INSTALL = "winget install yt-dlp.yt-dlp"
VIDEO_INFO = "%(.{title,description,uploader,filepath})j"


YT_DLP_UPDATE_EVERY = 86400
_yt_dlp_update = threading.Lock()


def video(f, row):
    """Downloaded with the yt-dlp on PATH (not bundled: it would make ctx slow to start). Sites change and yt-dlp
    follows, so when a download fails ctx updates yt-dlp (at most once a day per device) and tries once more."""
    exe = shutil.which("yt-dlp")
    if not exe:  # doesn't use up the link's tries: it's fetched once yt-dlp is installed
        return {"status": "failed", "kind": "video", "free_try": True,
                "error": f"yt-dlp isn't installed ({YT_DLP_INSTALL}); tried again next sync"}
    res = run_yt_dlp(f, row, exe)
    if res["status"] == "failed" and not res.get("final"):
        note = update_yt_dlp(exe)
        if note and note.startswith("updated"):
            res = run_yt_dlp(f, row, shutil.which("yt-dlp") or exe)
        if res["status"] != "ok" and note:
            res["error"] = f"{res['error'][:250]} ({note})"
    res.pop("final", None)
    return res


def update_yt_dlp(exe, stamp=None, run=subprocess.run):
    """Update yt-dlp, at most once a day per device: (what happened) or None if it was tried in the last day.
    winget's copy with winget, any other with `yt-dlp -U` (which says how, if it can't do it itself)."""
    stamp = stamp or device_dir() / "yt-dlp-update"
    with _yt_dlp_update:
        try:
            if datetime.now(timezone.utc).timestamp() - stamp.stat().st_mtime < YT_DLP_UPDATE_EVERY:
                return None
        except OSError:
            pass
        stamp.parent.mkdir(parents=True, exist_ok=True)
        stamp.write_text(now_iso(), encoding="utf-8")
        winget = shutil.which("winget")
        if winget and "winget" in str(Path(exe).resolve()).lower():
            cmd = [winget, "upgrade", "--id", "yt-dlp.yt-dlp", "--exact", "--silent", "--disable-interactivity",
                   "--accept-source-agreements", "--accept-package-agreements"]
        else:
            cmd = [exe, "-U"]
        try:
            r = run(cmd, capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=600,
                    creationflags=0x08000000 if os.name == "nt" else 0)
        except (OSError, subprocess.SubprocessError) as e:
            return f"couldn't update yt-dlp: {e}"
        said = " ".join((r.stdout or "").split() + (r.stderr or "").split()).lower()
        if r.returncode == 0 and any(x in said for x in ("successfully installed", "updated yt-dlp to")):
            return "updated yt-dlp, tried again"
        if r.returncode == 0 or any(x in said for x in ("no available upgrade", "no newer package", "up to date")):
            return "yt-dlp is up to date"
        return f"couldn't update yt-dlp ({' '.join(cmd[:2])} exit {r.returncode})"


def device_dir():
    """This device's ctx folder, shared by every project (the same one the exe unpacks into)."""
    base = os.environ.get("LOCALAPPDATA") or os.environ.get("XDG_CACHE_HOME") or str(Path.home() / ".cache")
    return Path(base) / "flow-ctx"


def run_yt_dlp(f, row, exe):
    stem = f.place(row, "video")
    cmd = [exe, "--no-playlist", "--restrict-filenames", "--no-warnings", "--no-progress", "--no-simulate", "--encoding", "utf-8",
           "-o", str(stem.with_name(stem.stem + "-%(title).60B.%(ext)s")),
           "-f", "bv*[height<=1080]+ba/b[height<=1080]/b" if f.ffmpeg else "b[height<=1080]/b",
           "--print", f"after_move:{VIDEO_INFO}"]
    if f.ffmpeg:
        cmd += ["--ffmpeg-location", os.path.dirname(f.ffmpeg), "--merge-output-format", "mp4"]
    try:
        r = subprocess.run([*cmd, "--", row["url"]], capture_output=True, text=True, encoding="utf-8", errors="replace",
                           timeout=3600, creationflags=0x08000000 if os.name == "nt" else 0)  # no console window from the watcher
    except subprocess.TimeoutExpired:
        return {"status": "failed", "kind": "video", "error": "yt-dlp took over an hour", "final": True}
    except OSError as e:
        return {"status": "failed", "kind": "video", "error": f"couldn't run yt-dlp: {e}", "final": True}
    info = next((json.loads(x) for x in reversed(r.stdout.splitlines()) if x.startswith("{")), None)
    if r.returncode != 0 or not info or not info.get("filepath"):
        msg = (r.stderr or r.stdout or f"yt-dlp exit {r.returncode}").strip().splitlines()
        msg = next((x for x in reversed(msg) if x.startswith("ERROR")), msg[-1] if msg else "no output")
        low = msg.lower()
        if any(x in low for x in ("private", "sign in", "login", "members-only", "confirm your age")):
            return {"status": "needs_access", "kind": "video", "error": msg[:300]}
        # gone for good: an update won't bring it back
        final = any(x in low for x in ("video unavailable", "this video is unavailable", "has been removed", "does not exist",
                                       "http error 404", "not found"))
        return {"status": "failed", "kind": "video", "error": msg[:300], "final": final}
    path = Path(info["filepath"])
    res = finish(f, row, path, "video/" + path.suffix.lstrip("."))
    res.update({"kind": "video", "title_text": info.get("title"), "name": info.get("title") or path.name,
                "text": " ".join(x for x in (info.get("title"), info.get("description"), info.get("uploader")) if x)})
    return res


class Text(html.parser.HTMLParser):
    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.out, self.skip, self.title, self.in_title = [], 0, "", False

    def handle_starttag(self, tag, attrs):
        if tag in ("script", "style", "noscript", "svg"):
            self.skip += 1
        if tag == "title":
            self.in_title = True
        if tag in ("p", "br", "div", "li", "h1", "h2", "h3", "tr"):
            self.out.append("\n")

    def handle_endtag(self, tag):
        if tag in ("script", "style", "noscript", "svg") and self.skip:
            self.skip -= 1
        if tag == "title":
            self.in_title = False

    def handle_data(self, data):
        if self.in_title:
            self.title += data
        elif not self.skip:
            self.out.append(data)


def page_or_file(f, row):
    url = row["url"]
    if ext_of(url) in FILE_EXT:
        dest = f.place(row, os.path.basename(urllib.parse.urlparse(url).path) or "file")
        status, h, _, _ = f.get(url, dest=dest, timeout=300)
        if status >= 400:
            return {"status": "needs_access" if status in (401, 403) else "failed", "kind": "file", "error": f"HTTP {status}"}
        res = finish(f, row, dest, h.get("content-type"))
        res["kind"] = "file"
        return res
    status, h, body, final = f.get(url)
    if status in (401, 403):
        return {"status": "needs_access", "kind": "page", "error": f"HTTP {status}"}
    if status >= 400 or body is None:
        return {"status": "failed", "kind": "page", "error": f"HTTP {status}"}
    mime = (h.get("content-type") or "").split(";")[0].strip()
    if mime and not mime.startswith(("text/html", "application/xhtml")):
        dest = f.place(row, os.path.basename(urllib.parse.urlparse(final).path) or "file")
        if len(body) >= TEXT_LIMIT * 5:  # cut short by the read limit: fetch it whole
            f.get(url, dest=dest, timeout=300)
        else:
            dest.write_bytes(body)
        res = finish(f, row, dest, mime)
        res["kind"] = "file"
        return res
    charset = re.search(r"charset=([\w-]+)", h.get("content-type") or "")
    try:
        doc = body.decode(charset.group(1) if charset else "utf-8", "replace")
    except LookupError:
        doc = body.decode("utf-8", "replace")
    parser = Text()
    try:
        parser.feed(doc)
    except Exception:  # broken HTML still gives what was parsed so far
        pass
    text = re.sub(r"\n\s*\n+", "\n\n", "".join(parser.out)).strip()
    title = " ".join(parser.title.split()) or urllib.parse.urlparse(final).netloc
    dest = f.place(row, slug(title)[:50] + ".txt")
    dest.write_text(f"{title}\n{url}\n\n{text}", encoding="utf-8")
    return {"path": str(dest), "size": dest.stat().st_size, "mime": "text/plain", "kind": "page", "name": title,
            "title_text": title, "text": text[:TEXT_LIMIT]}


# ---------------------------------------------------------------- video compression and stills
def probe(ffprobe, path):
    if not ffprobe:
        return None
    r = subprocess.run([ffprobe, "-v", "error", "-select_streams", "v:0", "-show_entries", "stream=width,height:format=duration",
                        "-of", "json", str(path)], capture_output=True, text=True, timeout=60)
    try:
        d = json.loads(r.stdout)
        s = d["streams"][0]
        return {"w": int(s["width"]), "h": int(s["height"]), "duration": float(d["format"]["duration"])}
    except (ValueError, KeyError, IndexError, TypeError):
        return None


def plan_compression(cfg, size, info):
    """(height, video kbps or None) to encode at, or None to keep the file as it is.
    max_mb: aim under this size; max_height: never taller; min_height: when shrinking for size, never below this."""
    max_mb, max_h, min_h = cfg.get("max_mb"), cfg.get("max_height"), cfg.get("min_height") or 0
    h, dur = info["h"], max(info["duration"], 1)
    too_big = bool(max_mb) and size > max_mb * 1024 * 1024
    too_tall = bool(max_h) and h > max_h
    if not too_big and not too_tall:
        return None
    height = min(h, max_h) if max_h else h
    if not too_big:
        return height, None
    kbps = int(max_mb * 8 * 1024 * 0.93 / dur) - 128
    for cand in (1080, 720, 480, 360):
        need = height * height * 16 / 9 * 30 * 0.07 / 1000  # kbps that still looks fine at this height
        if kbps >= need:
            break
        if cand < height and cand >= min_h:
            height = cand
    return height, max(kbps, 150)


def compress(f, path):
    cfg = f.cfg.get("compress") or {}
    if not cfg or not f.ffmpeg:
        return {}
    info = probe(f.ffprobe, path)
    size = path.stat().st_size
    plan = plan_compression(cfg, size, info) if info else None
    if not plan:
        return {}
    height, kbps = plan
    tmp = path.with_name(path.stem + ".compressing.mp4")
    cmd = [f.ffmpeg, "-y", "-v", "error", "-i", str(path), "-vf", f"scale=-2:{height}", "-c:v", "libx264", "-preset", "veryfast"]
    cmd += ["-b:v", f"{kbps}k", "-maxrate", f"{int(kbps * 1.2)}k", "-bufsize", f"{kbps * 2}k"] if kbps else ["-crf", "23"]
    cmd += ["-c:a", "aac", "-b:a", "128k", "-movflags", "+faststart", str(tmp)]
    r = subprocess.run(cmd, capture_output=True, text=True, timeout=3600)
    if r.returncode != 0 or not tmp.exists() or tmp.stat().st_size >= size:
        tmp.unlink(missing_ok=True)
        return {}
    final = path.with_suffix(".mp4")
    path.unlink()
    os.replace(tmp, final)
    return {"path": str(final), "size": final.stat().st_size, "original_size": size, "compressed": 1}


def frames(p, row, count):
    ff = shutil.which("ffmpeg")
    if not ff:
        die("stills need ffmpeg on PATH (winget install Gyan.FFmpeg)")
    path = p.data / row["path"]
    info = probe(shutil.which("ffprobe"), path)
    if not info:
        die(f"can't read {path} as a video")
    out_dir = path.with_name(path.stem + "-frames")
    out_dir.mkdir(exist_ok=True)
    made = []
    for i in range(count):
        t = info["duration"] * (i + 0.5) / count
        dest = out_dir / f"{i + 1:02d}-{t:06.1f}s.jpg"
        if not dest.exists():
            subprocess.run([ff, "-y", "-v", "error", "-ss", f"{t:.2f}", "-i", str(path), "-frames:v", "1", "-q:v", "3", str(dest)],
                           capture_output=True, timeout=120)
        if dest.exists():
            made.append(dest)
    return made


# ---------------------------------------------------------------- the record beside each file
def sidecar(p, con, n_):
    row = con.execute("SELECT * FROM files WHERE n=?", (n_,)).fetchone()
    if not row or not row["path"]:
        return
    rec = {"file": f"f{row['n']}"}
    rec.update({k: row[k] for k in ("kind", "url", "name", "mime", "size", "original_size", "compressed", "author", "ts")})
    rec.update(source_of(p, con, row))
    Path(str(p.data / row["path"]) + ".ctx.json").write_text(json.dumps(rec, indent=1, ensure_ascii=False), encoding="utf-8")


def source_of(p, con, row):
    if row["source"] == "message":
        m = con.execute("SELECT channel_id, convo, content FROM d_messages WHERE id=?", (int(row["source_id"]),)).fetchone()
        if m:
            return {"source": f"https://discord.com/channels/{p.discord.get('guild')}/{m['channel_id']}/{row['source_id']}",
                    "conversation": f"c{m['convo']}", "message": (m["content"] or "")[:1000]}
    if row["card_id"]:
        c = con.execute("SELECT short, name, url FROM t_cards WHERE id=?", (row["card_id"],)).fetchone()
        if c:
            return {"source": c["url"], "card": f"#{c['short']} {c['name']}"}
    return {}


# ---------------------------------------------------------------- ctx show f42 / ctx file f42
def show_file(v, n_, a):
    con, p = v.con, v.p
    row = con.execute("SELECT * FROM files WHERE n=?", (n_,)).fetchone()
    if not row:
        die(f"no file f{n_}")
    v.head(f"f{n_} · {row['name'] or row['url']}")
    path = p.data / row["path"] if row["path"] else None
    status = row["status"] + (f" ({row['error']})" if row["error"] and row["status"] != "ok" else "")
    v.add(f"- {row['kind']} · {status}")
    if path:
        v.add(f"- path: {path}")
        if row["text_path"]:
            v.add(f"- text: {p.data / row['text_path']}")
        from view import size

        v.add(f"- size: {size(row['size'])}" + (f" (compressed from {size(row['original_size'])})" if row["compressed"] else ""))
    v.add(f"- url: {row['url']}")
    if row["author"] or row["ts"]:
        v.add(f"- from {row['author'] or '?'}, {row['ts']}")
    src = source_of(p, con, row)
    if row["source"] == "message":
        m = con.execute("SELECT * FROM d_messages WHERE id=?", (int(row["source_id"]),)).fetchone()
        if m:
            header, _ = v.convo_header(m["convo"])
            v.add()
            v.add(v.bold(f"posted in {header}"))
            v.add(src.get("source", ""))
            for line in v.message(m):
                v.add(line)
    elif src.get("card"):
        v.add()
        v.add(v.bold(f"on card {src['card']}") + f" · {src['source']}")
    if getattr(a, "frames", None) and path:
        shots = frames(p, row, a.frames)
        v.add()
        v.head("Stills", 3)
        for s in shots:
            v.add(f"- {s}")
    v.show()
    if path and getattr(a, "open", False):
        open_path(path)
    if path and getattr(a, "folder", False):
        reveal(path)


def open_path(path):
    if os.name == "nt":
        os.startfile(str(path))
    else:
        subprocess.run(["open" if sys.platform == "darwin" else "xdg-open", str(path)])


def reveal(path):
    if os.name == "nt":
        subprocess.run(["explorer", "/select,", str(path)])
    else:
        subprocess.run(["open", "-R", str(path)] if sys.platform == "darwin" else ["xdg-open", str(Path(path).parent)])
