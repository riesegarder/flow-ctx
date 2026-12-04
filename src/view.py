"""Turning the copy into readable text: names, channels, message text, times, and the output itself.

Output is Markdown, so agents and pipes read it as is; in a terminal the Markdown marks become colours."""
import json
import re
from datetime import datetime, timezone

import out
import store
from out import paint

EPOCH_MS = 1420070400000
THREADS = (10, 11, 12)
FORUMS = (15, 16)
SYSTEM = {1: "added someone to the thread", 2: "removed someone from the thread", 6: "pinned a message",
          7: "joined the server", 8: "boosted the server", 18: "started a thread", 21: "(thread start)",
          24: "AutoMod action", 46: "poll result"}


def ms_of(i):
    return (int(i) >> 22) + EPOCH_MS


HANDLE_DIGITS = 6


def handle(mid):
    """A message's short name, m and the last 6 digits of its id: `ctx watch --print-new` shows it, `ctx post --reply` takes it."""
    return f"m{int(mid) % 10 ** HANDLE_DIGITS:0{HANDLE_DIGITS}d}"


def snowflake_at(dt):
    """The smallest Discord id made at dt (for id ranges by time)."""
    return max(0, int(dt.timestamp() * 1000) - EPOCH_MS) << 22


def local(dt_or_ms):
    if isinstance(dt_or_ms, (int, float)):
        return datetime.fromtimestamp(dt_or_ms / 1000, timezone.utc).astimezone()
    if isinstance(dt_or_ms, str):
        return datetime.fromisoformat(dt_or_ms.replace("Z", "+00:00")).astimezone()
    return dt_or_ms.astimezone()


def day(dt):
    d = local(dt)
    return f"{d:%a} {d.day} {d:%b}"


def hm(dt):
    return local(dt).strftime("%H:%M")


def stamp(dt):
    d = local(dt)
    now = datetime.now().astimezone()
    if d.date() == now.date():
        return "today " + d.strftime("%H:%M")
    return f"{d:%a} {d.day} {d:%b} {d:%H:%M}" if d.year == now.year else f"{d.day} {d:%b %Y %H:%M}"


def size(b):
    if b is None:
        return "?"
    for unit in ("B", "KB", "MB", "GB"):
        if b < 1024 or unit == "GB":
            return f"{b:.0f} {unit}" if unit == "B" else f"{b:.1f} {unit}"
        b /= 1024


def short(text, width=110):
    t = " ".join((text or "").split())
    return t if len(t) <= width else t[: width - 1] + "…"


class View:
    def __init__(self, project, con):
        self.p = project
        self.con = con
        self.tty = out.tty()
        self.lines = []
        g = con.execute("SELECT id, raw FROM d_guild").fetchone()
        self.guild_id = str(project.discord.get("guild") or (g["id"] if g else ""))
        self.roles = {str(r["id"]): r.get("name") or "role" for r in (json.loads(g["raw"]).get("roles", []) if g else [])}
        self.channels = {r["id"]: r for r in con.execute("SELECT id, parent_id, type, name, archived, gone FROM d_channels")}
        self.users = {r["id"]: r for r in con.execute("SELECT id, username, display, nick, bot FROM d_users")}
        self.members = {r["id"]: r for r in con.execute("SELECT id, username, full_name FROM t_members")}
        self.lists = {r["id"]: r["name"] for r in con.execute("SELECT id, name FROM t_lists")}
        self.labels = {r["id"]: r["name"] or r["color"] for r in con.execute("SELECT id, name, color FROM t_labels")}
        self.alias = {}
        for person, names in (project.config.get("people") or {}).items():
            for x in [person, *(names if isinstance(names, list) else [names])]:
                self.alias[str(x).lower()] = person
        self._files = None

    # ---------------------------------------------------------------- output
    def add(self, line=""):
        self.lines.append(line)

    def head(self, text, level=2):
        self.add(paint(text, "head") if self.tty else "#" * level + " " + text)

    def bold(self, text):
        return paint(text, "name") if self.tty else f"**{text}**"

    def dim(self, text):
        return paint(text, "dim") if self.tty else text

    def show(self):
        if self.lines and self.lines[-1] == "":
            self.lines.pop()
        print("\n".join(self.lines))
        self.lines = []

    # ---------------------------------------------------------------- names
    def person(self, *names):
        for x in names:
            if x and str(x).lower() in self.alias:
                return self.alias[str(x).lower()]
        return None

    def name(self, uid):
        u = self.users.get(int(uid)) if uid else None
        if not u:
            return f"user {uid}"
        return self.person(u["nick"], u["display"], u["username"]) or u["nick"] or u["display"] or u["username"]

    def tname(self, mid):
        m = self.members.get(mid)
        if not m:
            return "someone"
        return self.person(m["full_name"], m["username"]) or m["full_name"] or m["username"]

    def resolve(self, who):
        """Discord user ids and Trello member ids for a person, by config name, alias, username or display name."""
        w = who.lstrip("@").lower()
        canon = self.alias.get(w)
        names = {w} | ({k for k, v in self.alias.items() if v == canon} if canon else set())
        users = {i for i, u in self.users.items() if names & {str(u[k]).lower() for k in ("username", "display", "nick") if u[k]}}
        members = {i for i, m in self.members.items() if names & {str(m[k]).lower() for k in ("username", "full_name") if m[k]}}
        if not users and not members:
            users = {i for i, u in self.users.items() if any(w in str(u[k]).lower() for k in ("username", "display", "nick") if u[k])}
            members = {i for i, m in self.members.items() if any(w in str(m[k]).lower() for k in ("username", "full_name") if m[k])}
        return users, members, canon or who

    def me(self):
        who = self.p.config.get("me")
        return self.resolve(who)[0] if who else set()

    # ---------------------------------------------------------------- channels and links
    def chan(self, cid):
        c = self.channels.get(int(cid)) if cid else None
        if not c:
            return f"#{cid}"
        if c["type"] in THREADS and c["parent_id"] in self.channels:
            return f"#{self.channels[c['parent_id']]['name']} › {c['name']}"
        return f"#{c['name']}"

    def link(self, cid, mid=None):
        return f"https://discord.com/channels/{self.guild_id}/{cid}" + (f"/{mid}" if mid else "")

    # ---------------------------------------------------------------- message text
    def text(self, m):
        """Readable text of a raw message: mentions, channels, emoji and times resolved; forwards, stickers, embeds."""
        t = m.get("content") or ""
        for snap in m.get("message_snapshots") or []:
            sm = snap.get("message") or {}
            t += ("\n" if t else "") + "(forwarded) " + (sm.get("content") or "")
        if m.get("type") in SYSTEM and not t:
            t = SYSTEM[m["type"]]
        for s in m.get("sticker_items") or []:
            t += f" [sticker {s.get('name')}]"
        if not t.strip():
            for e in m.get("embeds") or []:
                bits = [e.get("title"), e.get("description"), *[f"{f.get('name')}: {f.get('value')}" for f in e.get("fields") or []]]
                t += ("\n" if t else "") + "\n".join(b for b in bits if b)
        if m.get("poll"):
            t += f" [poll: {m['poll'].get('question', {}).get('text', '')}]"
        t = re.sub(r"<@!?(\d+)>", lambda x: "@" + self.name(x.group(1)), t)
        t = re.sub(r"<@&(\d+)>", lambda x: "@" + self.roles.get(x.group(1), "role"), t)
        t = re.sub(r"<#(\d+)>", lambda x: self.chan(x.group(1)), t)
        t = re.sub(r"<a?(:\w+:)\d+>", r"\1", t)
        t = re.sub(r"<t:(\d+)(?::\w)?>", lambda x: stamp(int(x.group(1)) * 1000), t)
        return t.strip()

    def files_for(self, key_prefix, ids):
        """Downloaded files by key, e.g. ('d-att', [attachment ids])."""
        if not ids:
            return {}
        keys = [f"{key_prefix}:{i}" for i in ids]
        rows = self.con.execute(f"SELECT * FROM files WHERE key IN ({','.join('?' * len(keys))})", keys).fetchall()
        return {r["key"].split(":", 1)[1]: r for r in rows}

    def file_line(self, f, fallback_name, fallback_url, fallback_size=None):
        if f is not None and f["status"] == "ok" and f["path"]:
            extra = " (compressed from " + size(f["original_size"]) + ")" if f["compressed"] else ""
            return f"f{f['n']}: {fallback_name or f['name']} · {size(f['size'])}{extra} · {self.p.data / f['path']}"
        if f is not None:
            state = {"pending": "not downloaded yet", "failed": "download failed", "needs_access": "needs access"}.get(f["status"], f["status"])
            return f"f{f['n']}: {fallback_name or f['name']} · {state} · {fallback_url or f['url']}"
        return f"{fallback_name} · {size(fallback_size)} · not downloaded yet · {fallback_url}"

    def message(self, row, mark=False, ids=False, indent=""):
        """Lines for one stored message row (needs raw, id, author_id, deleted, edited_ts, reply_to)."""
        m = json.loads(row["raw"])
        who = self.bold(self.name(row["author_id"]))
        reply = ""
        if row["reply_to"]:
            r = self.con.execute("SELECT author_id, id FROM d_messages WHERE id=?", (row["reply_to"],)).fetchone()
            reply = f" (replying to {self.name(r['author_id'])} {hm(ms_of(r['id']))})" if r else " (replying to an older message)"
        flags = (" (deleted)" if row["deleted"] else "") + (" (edited)" if row["edited_ts"] else "")
        body = self.text(m).split("\n")
        pre = ">> " if mark else ""
        tail = self.dim(f"  [{row['id']}]") if ids else ""
        first = f"{indent}{pre}{hm(ms_of(row['id']))} {who}{reply}{flags}: {body[0]}{tail}"
        lines = [paint(first, "warn") if mark and self.tty else first]
        lines += [f"{indent}  {b}" for b in body[1:] if b.strip()]
        atts = m.get("attachments") or []
        for snap in m.get("message_snapshots") or []:
            atts += (snap.get("message") or {}).get("attachments") or []
        files = self.files_for("d-att", [a["id"] for a in atts])
        for a in atts:
            lines.append(f"{indent}  file " + self.file_line(files.get(str(a["id"])), a.get("filename"), a.get("url"), a.get("size")))
        for f in self.link_files(row["id"]):
            lines.append(f"{indent}  link " + self.file_line(f, f["title"] or f["name"], f["url"]))
        return lines

    def link_files(self, mid):
        return self.con.execute("SELECT * FROM files WHERE source='message' AND source_id=? AND kind!='attachment' ORDER BY n", (str(mid),)).fetchall()

    def messages(self, rows, mark=None, ids=False):
        last_day = None
        for r in rows:
            d = day(ms_of(r["id"]))
            if d != last_day:
                self.add(self.dim(d))
                last_day = d
            for line in self.message(r, mark=(mark == r["id"]), ids=ids):
                self.add(line)

    # ---------------------------------------------------------------- conversations
    def convo_stats(self, n):
        r = self.con.execute("""SELECT COUNT(*) total, MIN(id) first, MAX(id) last, channel_id FROM d_messages WHERE convo=?""", (n,)).fetchone()
        people = [self.name(a[0]) for a in self.con.execute(
            "SELECT author_id, COUNT(*) c FROM d_messages WHERE convo=? GROUP BY author_id ORDER BY c DESC", (n,))]
        files = self.con.execute("""SELECT COUNT(*) FROM d_attachments a JOIN d_messages m ON m.id=a.message_id WHERE m.convo=?""", (n,)).fetchone()[0]
        return r, people, files

    def convo_header(self, n, new=None):
        r, people, files = self.convo_stats(n)
        span = f"{stamp(ms_of(r['first']))}–" + (hm(ms_of(r["last"])) if day(ms_of(r["first"])) == day(ms_of(r["last"])) else stamp(ms_of(r["last"])))
        count = f"{new} new of {r['total']}" if new is not None and new != r["total"] else f"{r['total']}"
        bits = [f"c{n}", self.chan(r["channel_id"]), ", ".join(people[:5]) + (f" +{len(people) - 5}" if len(people) > 5 else ""),
                span, f"{count} message{'s' if r['total'] != 1 else ''}"] + ([f"{files} file{'s' if files != 1 else ''}"] if files else [])
        return " · ".join(bits), r

    # ---------------------------------------------------------------- Trello
    def card_label(self, c):
        lst = self.lists.get(c["list_id"], "?")
        state = " (archived)" if c["closed"] else ""
        state += " (deleted)" if c["gone"] else ""
        return f"#{c['short']} {c['name']} [{lst}]{state}"

    def action(self, a, with_card=False):
        """One line (plus detail lines) for a Trello action row."""
        d = json.loads(a["data"])
        who = self.tname(a["member_id"])
        t = a["type"]
        old = d.get("old") or {}
        card = d.get("card") or {}
        lines = []
        if t == "commentCard":
            body = (d.get("text") or "").strip().split("\n")
            what = f"comment by {who}" + (" (deleted)" if a["deleted"] else "") + (" (edited)" if d.get("dateLastEdited") else "") + ": " + body[0]
            lines = ["  " + b for b in body[1:] if b.strip()]
        elif t == "createCard":
            what = f"created by {who} in {(d.get('list') or {}).get('name', '?')}"
        elif t == "updateCard" and "idList" in old:
            what = f"moved {(d.get('listBefore') or {}).get('name', '?')} → {(d.get('listAfter') or {}).get('name', '?')} by {who}"
        elif t == "updateCard" and "desc" in old:
            what = f"description edited by {who}"
            lines = desc_diff(old.get("desc") or "", card.get("desc") or "")
        elif t == "updateCard" and "name" in old:
            what = f"renamed by {who} (was: {old['name']})"
        elif t == "updateCard" and "closed" in old:
            what = ("archived" if card.get("closed") else "restored") + f" by {who}"
        elif t == "updateCard" and "due" in old:
            what = f"due {'set to ' + stamp(card['due']) if card.get('due') else 'removed'} by {who}"
        elif t == "updateCard" and "dueComplete" in old:
            what = f"due marked {'done' if card.get('dueComplete') else 'not done'} by {who}"
        elif t == "updateCard" and "idLabels" in old:
            names = [self.labels.get(x) or "?" for x in card.get("idLabels") or []]
            what = f"labels set to {', '.join(names) or 'none'} by {who}"
        elif t == "updateChecklist":
            what = f"checklist renamed by {who}: \"{old.get('name', '?')}\" → \"{(d.get('checklist') or {}).get('name')}\""
        elif t == "updateCard" and "pos" in old:
            return None  # reordering within a list
        elif t == "updateCheckItemStateOnCard":
            item = (d.get("checkItem") or {})
            what = f"{'ticked' if item.get('state') == 'complete' else 'unticked'} \"{item.get('name')}\" by {who}"
        elif t == "createCheckItem":
            what = f"checklist item added by {who}: \"{(d.get('checkItem') or {}).get('name')}\""
        elif t == "deleteCheckItem":
            what = f"checklist item removed by {who}: \"{(d.get('checkItem') or {}).get('name')}\""
        elif t == "updateCheckItem":
            what = f"checklist item changed by {who}: \"{(d.get('old') or {}).get('name', '?')}\" → \"{(d.get('checkItem') or {}).get('name')}\""
        elif t == "addChecklistToCard":
            what = f"checklist \"{(d.get('checklist') or {}).get('name')}\" added by {who}"
        elif t == "removeChecklistFromCard":
            what = f"checklist \"{(d.get('checklist') or {}).get('name')}\" removed by {who}"
        elif t == "addAttachmentToCard":
            what = f"attached \"{(d.get('attachment') or {}).get('name')}\" ({who})"
        elif t == "deleteAttachmentFromCard":
            what = f"removed attachment \"{(d.get('attachment') or {}).get('name')}\" ({who})"
        elif t in ("addMemberToCard", "removeMemberFromCard"):
            what = f"{(d.get('member') or {}).get('name', 'someone')} {'added to' if t.startswith('add') else 'removed from'} the card by {who}"
        elif t in ("addLabelToCard", "removeLabelFromCard"):
            what = f"label {d.get('text') or (d.get('label') or {}).get('name') or ''} {'added' if t.startswith('add') else 'removed'} by {who}"
        elif t == "deleteCard":
            what = f"deleted by {who}"
        elif t == "moveCardToBoard" or t == "moveCardFromBoard":
            what = f"{'moved to' if t == 'moveCardToBoard' else 'moved away to'} another board by {who}"
        elif card:
            what = f"{t} by {who}"
        else:
            return None
        prefix = f"#{card.get('idShort', '?')} {card.get('name', '')}: " if with_card else ""
        return [f"{stamp(a['date'])} {prefix}{what}"] + lines


def desc_diff(old, new, limit=24):
    import difflib

    diff = [x for x in difflib.unified_diff(old.splitlines(), new.splitlines(), lineterm="", n=0) if not x.startswith(("---", "+++", "@@"))]
    out_ = ["  " + x for x in diff[:limit]]
    if len(diff) > limit:
        out_.append(f"  ... {len(diff) - limit} more changed lines (`ctx show` the card for the full text)")
    return out_


def freshness(con):
    """The first line of every reading command: how fresh the copy is."""
    last = con.execute("SELECT MAX(finished) FROM syncs WHERE ok=1").fetchone()[0]
    watcher = store.meta(con, "watch_beat")
    if not last:
        return "not synced yet: run `ctx sync`"
    age = (datetime.now(timezone.utc) - datetime.fromisoformat(last)).total_seconds()
    when = local(last).strftime("%H:%M:%S")
    ago = f"{age:.0f}s ago" if age < 120 else f"{age / 60:.0f} min ago" if age < 7200 else f"{age / 3600:.0f} h ago"
    on = False
    if watcher:
        on = (datetime.now(timezone.utc) - datetime.fromisoformat(watcher)).total_seconds() < 120
    return f"synced {when} ({ago}) · watcher {'on' if on else 'off'}"
