"""Discord -> ctx.db. Every channel, thread and forum post the bot can read, resumable, within the rate limits.

Per channel the copy keeps newest_id (sync forward from it) and oldest_id (backfill resumes below it), committed with
every page of 100 messages, so a stopped sync continues where it was. Channels with messages in the last RECHECK_DAYS
are read again from that point to pick up edits and deletions.
"""
import json
import threading
import time
from concurrent.futures import FIRST_COMPLETED, ThreadPoolExecutor, wait
from datetime import datetime, timedelta, timezone

import index
import net
import store
from out import Fail, die, n
from view import snowflake_at

EPOCH_MS = 1420070400000
CATEGORY = 4
HAS_MESSAGES = {0, 2, 5, 10, 11, 12, 13}  # text, voice chat, announcement, threads, stage chat
THREAD_PARENTS = {0, 5, 15, 16}  # text, announcement, forum, media
THREADS = {10, 11, 12}
PRIVATE_THREAD = 12
ADMIN, VIEW, HISTORY, MANAGE_THREADS = 1 << 3, 1 << 10, 1 << 16, 1 << 34
ALL = (1 << 60) - 1
NEEDED = {VIEW: "View Channel", HISTORY: "Read Message History"}
RECHECK_DAYS = 7
WORKERS = 4
PAGE = 100
REPLY = 19


def snowflake_time(i):
    return datetime.fromtimestamp(((int(i) >> 22) + EPOCH_MS) / 1000, timezone.utc)


def num(x):
    return int(x) if x not in (None, "") else None


# ---------------------------------------------------------------- permissions
def base_permissions(guild, member):
    if str(member["user"]["id"]) == str(guild.get("owner_id")):
        return ALL
    roles = {str(r["id"]): int(r["permissions"]) for r in guild.get("roles", [])}
    p = roles.get(str(guild["id"]), 0)
    for r in member.get("roles", []):
        p |= roles.get(str(r), 0)
    return ALL if p & ADMIN else p


def channel_permissions(base, channel, member, guild_id):
    if base & ADMIN or base == ALL:
        return base
    ow = {str(o["id"]): (int(o.get("allow", 0)), int(o.get("deny", 0))) for o in channel.get("permission_overwrites") or []}
    p = base
    if str(guild_id) in ow:
        a, d = ow[str(guild_id)]
        p = (p & ~d) | a
    allow = deny = 0
    for r in member.get("roles", []):
        if str(r) in ow:
            allow |= ow[str(r)][0]
            deny |= ow[str(r)][1]
    p = (p & ~deny) | allow
    uid = str(member["user"]["id"])
    if uid in ow:
        a, d = ow[uid]
        p = (p & ~d) | a
    return p


def missing(p):
    return [name for bit, name in NEEDED.items() if not p & bit]


def excluded_ids(channels, exclude):
    """Ids excluded by config (ids or names, '#' optional); a category takes its channels with it."""
    want = {str(x).lstrip("#").lower() for x in exclude or []}
    out = {str(c["id"]) for c in channels if str(c["id"]) in want or (c.get("name") or "").lower() in want}
    out |= {str(c["id"]) for c in channels if str(c.get("parent_id")) in out}
    return out


# ---------------------------------------------------------------- the sync
class Sync:
    def __init__(self, project, con, api, progress, full=False, now=None, workers=WORKERS, quick=False):
        self.project = project
        self.con = con
        self.api = api
        self.progress = progress
        self.full = full
        self.now = now or datetime.now(timezone.utc)
        self.workers = workers
        self.quick = quick and not full
        self.guild_id = str(project.discord.get("guild") or "")
        self.stop = threading.Event()
        self.local = threading.local()
        self.lock = threading.Lock()
        self.run_id = time.time_ns()
        self.opened = []
        self.stats = {"channels": 0, "threads": 0, "unreadable": [], "new": 0, "edited": 0, "deleted": 0,
                      "done": 0, "todo": 0, "errors": [], "notes": [], "lost": []}

    # one sqlite connection per worker thread
    def db(self):
        c = getattr(self.local, "con", None)
        if c is None:
            c = self.local.con = store.connect(self.project.db_path)
            with self.lock:
                self.opened.append(c)
        return c

    def count(self, key, x=1):
        with self.lock:
            self.stats[key] += x

    def show(self):
        s = self.stats
        self.progress.update(f"discord: {s['done']}/{s['todo']} channels · {n(s['new'])} new messages"
                             + (f" · {n(s['edited'])} edited" if s["edited"] else "")
                             + (f" · {n(s['deleted'])} deleted" if s["deleted"] else ""))

    def run(self):
        if not self.guild_id:
            die('no Discord server set: add "discord": {"guild": "<server id>"} to flow-ctx.json (`ctx setup` helps)')
        api, g = self.api, self.guild_id
        self.progress.update("discord: reading the channel list")
        con = self.con
        known = [store.meta(con, "bot_user"), store.meta(con, "bot_member"), con.execute("SELECT raw FROM d_guild WHERE id=?", (int(g),)).fetchone()]
        if self.quick and all(known):
            # the quick check (watcher, before a read): roles and permissions as of the last normal sync
            me, member, guild = json.loads(known[0]), json.loads(known[1]), json.loads(known[2][0])
        else:
            me = api.get("/users/@me")
            try:
                guild = api.get(f"/guilds/{g}")
            except net.ApiError as e:
                if e.status in (403, 404):
                    die(f"the bot ({me.get('username')}) is not in Discord server {g}, or the id is wrong. `ctx setup` lists the servers it is in.")
                raise
            member = api.get(f"/guilds/{g}/members/{me['id']}")
            store.set_meta(con, "bot_user", json.dumps(me))
            store.set_meta(con, "bot_member", json.dumps(member))
        channels = api.get(f"/guilds/{g}/channels")
        active = api.get(f"/guilds/{g}/threads/active")
        con.execute("INSERT OR REPLACE INTO d_guild VALUES (?,?,?)", (int(g), guild.get("name"), json.dumps(guild)))
        self.guild_name = guild.get("name") or g

        base = base_permissions(guild, member)
        skip = excluded_ids(channels, self.project.discord.get("exclude"))
        perms = {}
        listed = []
        for c in channels:
            cid = str(c["id"])
            p = channel_permissions(base, c, member, g)
            perms[cid] = p
            if c["type"] == CATEGORY:
                self.upsert_channel(con, c, readable=1, why=None)
                continue
            listed.append(int(cid))
            why = "excluded in flow-ctx.json" if cid in skip else (", ".join(missing(p)) and "the bot lacks " + ", ".join(missing(p)))
            self.upsert_channel(con, c, readable=0 if why else 1, why=why or None)
            if c["type"] in HAS_MESSAGES:
                self.stats["channels"] += 1
                if why and cid not in skip:
                    self.stats["unreadable"].append(f"#{c.get('name')} ({why})")
        if listed:
            marks = ','.join('?' * len(listed))
            at = datetime.now(timezone.utc).isoformat()
            for r in con.execute(f"SELECT id, name FROM d_channels WHERE gone=0 AND type IN ({','.join(map(str, store.LOST_TYPES))}) "
                                 f"AND id NOT IN ({marks})", listed).fetchall():
                store.set_meta(con, f"gone_at:{r['id']}", at)  # readable yesterday, not listed today: say so
                self.stats["lost"].append(f"#{r['name']}")
            con.execute(f"UPDATE d_channels SET gone=1 WHERE type NOT IN (10,11,12) AND id NOT IN ({marks})", listed)

        joined = {str(m.get("id")) for m in active.get("members", [])}
        threads = list(active.get("threads", []))
        parents = [c for c in channels if c["type"] in THREAD_PARENTS and str(c["id"]) not in skip and not missing(perms[str(c["id"])])]
        since = {str(c["id"]): None if self.full else store.meta(con, f"archived_listed:{c['id']}") for c in parents}
        self.progress.update(f"discord: listing archived threads in {len(parents)} channels")
        if self.quick:
            parents = []
        with ThreadPoolExecutor(max_workers=self.workers) as pool:
            for got in pool.map(lambda c: self.archived(c, perms[str(c["id"])], since[str(c["id"])]), parents):
                threads += got
        for c in parents:
            # a minute of overlap, as archive times and our clock can differ slightly
            store.set_meta(con, f"archived_listed:{c['id']}", (self.now - timedelta(minutes=1)).isoformat())
        for t in threads:
            parent = str(t.get("parent_id"))
            p = perms.get(parent, 0)
            why = None
            if parent in skip:
                why = "excluded in flow-ctx.json"
            elif missing(p):
                why = "the bot lacks " + ", ".join(missing(p)) + " in the parent channel"
            elif t["type"] == PRIVATE_THREAD and not (p & MANAGE_THREADS) and str(t["id"]) not in joined:
                why = "private thread (the bot needs Manage Threads or to be added)"
            self.upsert_channel(con, t, readable=0 if why else 1, why=why)
            self.stats["threads"] += 1
        con.commit()

        if not self.quick:
            self.members()
        work = self.plan()
        self.stats["todo"] = len(work)
        self.show()
        self.fan_out(work)
        con.commit()
        return self.stats

    def upsert_channel(self, con, c, readable, why):
        meta = c.get("thread_metadata") or {}
        con.execute(
            """INSERT INTO d_channels(id, parent_id, type, name, topic, position, owner_id, archived, archived_at, gone,
                 readable, why_not, last_message_id, raw) VALUES (?,?,?,?,?,?,?,?,?,0,?,?,?,?)
               ON CONFLICT(id) DO UPDATE SET parent_id=excluded.parent_id, type=excluded.type, name=excluded.name,
                 topic=excluded.topic, position=excluded.position, owner_id=excluded.owner_id, archived=excluded.archived,
                 archived_at=excluded.archived_at, gone=0, readable=excluded.readable, why_not=excluded.why_not,
                 last_message_id=excluded.last_message_id, raw=excluded.raw""",
            (int(c["id"]), num(c.get("parent_id")), c["type"], c.get("name"), c.get("topic"), c.get("position"),
             num(c.get("owner_id")), 1 if meta.get("archived") else 0, meta.get("archive_timestamp"), readable, why,
             num(c.get("last_message_id")), json.dumps(c)))

    def archived(self, parent, p, since):
        """Archived threads under a channel: all of them the first time (or with --full), then only those archived since."""
        cid = str(parent["id"])
        kinds = ["public"] + (["private"] if p & MANAGE_THREADS and parent["type"] in (0, 5) else [])
        out = []
        for kind in kinds:
            before = None
            while True:
                try:
                    r = self.api.get(f"/channels/{cid}/threads/archived/{kind}", limit=PAGE, before=before)
                except net.ApiError as e:
                    if e.status in (403, 404):
                        break
                    raise
                page = r.get("threads", [])
                fresh = [t for t in page if not since or (t.get("thread_metadata") or {}).get("archive_timestamp", "") >= since]
                out += fresh
                if not r.get("has_more") or not page or len(fresh) < len(page):
                    break
                before = page[-1]["thread_metadata"]["archive_timestamp"]
        return out

    def members(self):
        """Nicknames; needs the Server Members intent. Without it, asks again once a day (refusals count against the bot)."""
        refused = store.meta(self.con, "members_refused")
        if refused and not self.full and refused > (self.now - timedelta(days=1)).isoformat():
            self.stats["notes"].append("no nicknames: the Server Members intent is off (optional)")
            return
        after = 0
        while True:
            try:
                page = self.api.get(f"/guilds/{self.guild_id}/members", limit=1000, after=after)
            except net.ApiError as e:
                if e.status == 403:
                    self.stats["notes"].append("no nicknames: the Server Members intent is off (optional)")
                    store.set_meta(self.con, "members_refused", self.now.isoformat())
                    self.con.commit()
                    return
                raise
            for m in page:
                u = m["user"]
                self.con.execute(
                    """INSERT INTO d_users(id, username, display, nick, bot, raw) VALUES (?,?,?,?,?,?)
                       ON CONFLICT(id) DO UPDATE SET username=excluded.username, display=excluded.display,
                         nick=excluded.nick, bot=excluded.bot""",
                    (int(u["id"]), u.get("username"), u.get("global_name"), m.get("nick"), 1 if u.get("bot") else 0, json.dumps(u)))
            if len(page) < 1000:
                break
            after = max(int(m["user"]["id"]) for m in page)
        store.set_meta(self.con, "members_refused", None)
        self.con.commit()

    def plan(self):
        """(channel id, name, steps) per channel with something to read, most recently active first.
        A step is ("backfill", below id), ("forward", after id) or ("full", 0)."""
        window = snowflake_at(self.now - timedelta(days=RECHECK_DAYS))
        rows = self.con.execute(
            f"""SELECT id, name, newest_id, oldest_id, backfill_done, last_message_id FROM d_channels
                WHERE readable=1 AND gone=0 AND type IN ({','.join(map(str, HAS_MESSAGES))})""").fetchall()
        work = []
        for r in rows:
            last = r["last_message_id"] or 0
            steps = []
            if self.full:
                steps.append(("full", 0))
            elif r["newest_id"] is None:
                if last:
                    steps.append(("backfill", None))
                else:
                    self.con.execute("UPDATE d_channels SET backfill_done=1 WHERE id=?", (r["id"],))
            else:
                if not r["backfill_done"]:
                    steps.append(("backfill", r["oldest_id"]))
                if r["newest_id"] >= window and not self.quick:
                    steps.append(("forward", window))  # also catches edits and deletions in the window
                elif last > r["newest_id"]:
                    steps.append(("forward", r["newest_id"]))
            if steps:
                work.append((r["id"], r["name"], steps, last))
        self.con.commit()
        work.sort(key=lambda w: -w[3])
        return [w[:3] for w in work]

    def fan_out(self, work):
        pool = ThreadPoolExecutor(max_workers=self.workers)
        futures = {pool.submit(self.channel, *w): w for w in work}
        try:
            pending = set(futures)
            while pending:
                done, pending = wait(pending, timeout=0.5, return_when=FIRST_COMPLETED)
                for f in done:
                    f.result()
        except BaseException:
            self.stop.set()
            pool.shutdown(wait=True, cancel_futures=True)
            raise
        pool.shutdown(wait=True)

    def channel(self, cid, name, steps):
        if self.stop.is_set():
            return
        con = self.db()
        try:
            for mode, at in steps:
                if mode == "backfill":
                    self.backward(con, cid, at)
                else:
                    self.forward(con, cid, at)
                    if mode == "full":
                        con.execute("UPDATE d_channels SET backfill_done=1 WHERE id=?", (cid,))
                        con.commit()
        except net.ApiError as e:
            con.rollback()
            if e.status == 403:
                con.execute("UPDATE d_channels SET readable=0, why_not=? WHERE id=?", ("Discord refused access (403)", cid))
                with self.lock:
                    self.stats["unreadable"].append(f"#{name} (Discord refused access)")
            elif e.status == 404:
                if not con.execute("SELECT gone FROM d_channels WHERE id=?", (cid,)).fetchone()[0]:
                    store.set_meta(con, f"gone_at:{cid}", datetime.now(timezone.utc).isoformat())
                    with self.lock:
                        self.stats["lost"].append(f"#{name}")
                con.execute("UPDATE d_channels SET gone=1 WHERE id=?", (cid,))
            else:
                with self.lock:
                    self.stats["errors"].append(f"#{name}: {e}")
            con.commit()
        finally:
            self.count("done")
            self.show()

    def backward(self, con, cid, before):
        while not self.stop.is_set():
            page = self.api.get(f"/channels/{cid}/messages", limit=PAGE, before=before)
            if page:
                ids = [int(m["id"]) for m in page]
                self.write(con, cid, page)
                before = min(ids)
                con.execute("""UPDATE d_channels SET oldest_id=?, newest_id=MAX(COALESCE(newest_id, 0), ?) WHERE id=?""",
                            (before, max(ids), cid))
            if len(page) < PAGE:
                con.execute("UPDATE d_channels SET backfill_done=1 WHERE id=?", (cid,))
                con.commit()
                return
            con.commit()

    def forward(self, con, cid, after):
        """Everything after `after`; stored messages after it that Discord no longer has are marked deleted."""
        start = after
        while not self.stop.is_set():
            page = self.api.get(f"/channels/{cid}/messages", limit=PAGE, after=after)
            if page:
                ids = [int(m["id"]) for m in page]
                self.write(con, cid, page)
                after = max(ids)
                con.execute("""UPDATE d_channels SET newest_id=MAX(COALESCE(newest_id, 0), ?),
                               oldest_id=COALESCE(oldest_id, ?) WHERE id=?""", (after, min(ids), cid))
            if len(page) < PAGE:
                # not seen by this run: deleted. One the gateway wrote while it ran (seen after it began) is spared.
                gone = con.execute("UPDATE d_messages SET deleted=1 WHERE channel_id=? AND id>? AND deleted=0 AND COALESCE(seen, 0) < ?",
                                   (cid, start, self.run_id)).rowcount
                self.count("deleted", gone)
                con.commit()
                return
            con.commit()

    def write(self, con, cid, page):
        new, edited = write_messages(con, cid, page, self.run_id)
        self.count("new", new)
        self.count("edited", edited)


def write_messages(con, cid, page, seen):
    """Store messages from one channel (from a page of the API, or the gateway). seen: when (time_ns), so a sync can
    tell what it read itself. Returns (new, edited)."""
    ids = [int(m["id"]) for m in page]
    have = dict(con.execute(f"SELECT id, COALESCE(edited_ts, '') FROM d_messages WHERE id IN ({','.join('?' * len(ids))})", ids).fetchall())
    new = edited = 0
    for m in page:
        mid = int(m["id"])
        if mid not in have:
            new += 1
        elif (m.get("edited_timestamp") or "") != have[mid]:
            edited += 1
        a = m.get("author") or {}
        if a.get("id"):
            con.execute(
                """INSERT INTO d_users(id, username, display, bot, raw) VALUES (?,?,?,?,?)
                   ON CONFLICT(id) DO UPDATE SET username=excluded.username, display=excluded.display""",
                (int(a["id"]), a.get("username"), a.get("global_name"), 1 if a.get("bot") else 0, json.dumps(a)))
        ref = m.get("message_reference") or {}
        reply = num(ref.get("message_id")) if m.get("type") == REPLY else None
        con.execute(
            """INSERT INTO d_messages(id, channel_id, author_id, ts, edited_ts, type, content, reply_to,
                 reply_channel, deleted, seen, raw) VALUES (?,?,?,?,?,?,?,?,?,0,?,?)
               ON CONFLICT(id) DO UPDATE SET channel_id=excluded.channel_id, author_id=excluded.author_id, ts=excluded.ts,
                 edited_ts=excluded.edited_ts, type=excluded.type, content=excluded.content, reply_to=excluded.reply_to,
                 reply_channel=excluded.reply_channel, deleted=0, seen=excluded.seen, raw=excluded.raw,
                 files_done=CASE WHEN d_messages.raw IS excluded.raw THEN d_messages.files_done END""",
            (mid, cid, num(a.get("id")), m.get("timestamp") or snowflake_time(mid).isoformat(), m.get("edited_timestamp"),
             m.get("type"), m.get("content") or "", reply, num(ref.get("channel_id")) if reply else None, seen, json.dumps(m)))
        index.index_message(con, mid, m)
        for at in m.get("attachments") or []:
            con.execute("INSERT OR REPLACE INTO d_attachments VALUES (?,?,?,?,?,?,?,?)",
                        (int(at["id"]), mid, at.get("filename"), at.get("url"), at.get("size"), at.get("content_type"),
                         at.get("width"), at.get("height")))
    return new, edited

def run(project, con, api, progress, full=False, now=None, workers=WORKERS, quick=False):
    s = Sync(project, con, api, progress, full=full, now=now, workers=workers, quick=quick)
    try:
        return s.run(), s.guild_name
    except KeyboardInterrupt:
        raise Fail("stopped. Everything read so far is saved; `ctx sync` continues from there.")
    finally:
        for c in s.opened:
            c.close()
