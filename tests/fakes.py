"""In-memory Discord and Trello APIs with the real paging and rate-limit behaviour, for tests."""
import json
import urllib.parse
from datetime import datetime, timedelta, timezone

from discord_sync import snowflake_at

NOW = datetime(2026, 12, 1, 12, 0, tzinfo=timezone.utc)
GUILD = "100"
BOT = "900"
EVERYONE_VIEW = (1 << 10) | (1 << 16)


def sid(days_ago, seq=0):
    return str(snowflake_at(NOW - timedelta(days=days_ago)) + seq)


def msg(mid, channel, author="1", content="", reply_to=None, edited=None):
    m = {"id": str(mid), "channel_id": str(channel), "type": 19 if reply_to else 0, "content": content,
         "author": {"id": author, "username": f"user{author}", "global_name": f"User {author}"},
         "timestamp": NOW.isoformat(), "edited_timestamp": edited, "attachments": []}
    if reply_to:
        m["message_reference"] = {"message_id": str(reply_to), "channel_id": str(channel)}
    return m


class Stop(Exception):
    pass


class FakeDiscord:
    def __init__(self):
        self.guild = {"id": GUILD, "name": "Test Server", "owner_id": "1",
                      "roles": [{"id": GUILD, "name": "@everyone", "permissions": str(EVERYONE_VIEW)}]}
        self.member = {"user": {"id": BOT}, "roles": []}
        self.channels = []
        self.active = []
        self.archived = {}  # parent id -> threads
        self.messages = {}  # channel id -> {id: message}
        self.log = []
        self.rate_limit_once = set()  # paths that answer 429 once
        self.stop_after = None  # raise Stop after this many message calls

    def channel(self, cid, name, type=0, parent=None, overwrites=None, **kw):
        c = {"id": str(cid), "name": name, "type": type, "parent_id": parent, "permission_overwrites": overwrites or [], **kw}
        self.channels.append(c)
        self.messages.setdefault(str(cid), {})
        return c

    def thread(self, cid, name, parent, archived=False, archived_at=None):
        t = {"id": str(cid), "name": name, "type": 11, "parent_id": str(parent),
             "thread_metadata": {"archived": archived, "archive_timestamp": archived_at or NOW.isoformat()}}
        (self.archived.setdefault(str(parent), []) if archived else self.active).append(t)
        self.messages.setdefault(str(cid), {})
        return t

    def post(self, channel, m):
        self.messages[str(channel)][int(m["id"])] = m
        for c in self.channels + self.active + [t for ts in self.archived.values() for t in ts]:
            if c["id"] == str(channel):
                c["last_message_id"] = str(max(self.messages[str(channel)]))
        return m

    def send(self, url, headers):
        assert headers["Authorization"] == "Bot TOKEN"
        u = urllib.parse.urlparse(url)
        path = u.path.replace("/api/v10", "")
        q = dict(urllib.parse.parse_qsl(u.query))
        self.log.append((path, q))
        if path in self.rate_limit_once:
            self.rate_limit_once.discard(path)
            return 429, {"x-ratelimit-bucket": "b", "x-ratelimit-remaining": "0", "x-ratelimit-reset-after": "0.5"}, \
                json.dumps({"retry_after": 0.5, "global": False}).encode()
        status, body = self.route(path, q)
        h = {"x-ratelimit-bucket": "b" + path, "x-ratelimit-remaining": "4", "x-ratelimit-reset-after": "1"}
        return status, h, json.dumps(body).encode()

    def route(self, path, q):
        parts = path.strip("/").split("/")
        if path == "/users/@me":
            return 200, {"id": BOT, "username": "ctxbot"}
        if path == f"/guilds/{GUILD}":
            return 200, self.guild
        if path == f"/guilds/{GUILD}/members/{BOT}":
            return 200, self.member
        if path == f"/guilds/{GUILD}/members":
            return 403, {"message": "Missing Access", "code": 50001}
        if path == f"/guilds/{GUILD}/channels":
            return 200, self.channels
        if path == f"/guilds/{GUILD}/threads/active":
            return 200, {"threads": self.active, "members": []}
        if parts[0] == "channels" and parts[2:4] == ["threads", "archived"]:
            ts = sorted(self.archived.get(parts[1], []), key=lambda t: t["thread_metadata"]["archive_timestamp"], reverse=True)
            if q.get("before"):
                ts = [t for t in ts if t["thread_metadata"]["archive_timestamp"] < q["before"]]
            lim = int(q.get("limit", 50))
            return 200, {"threads": ts[:lim], "members": [], "has_more": len(ts) > lim}
        if parts[0] == "channels" and parts[2] == "messages":
            if self.stop_after is not None:
                self.stop_after -= 1
                if self.stop_after < 0:
                    raise Stop()
            store = self.messages.get(parts[1])
            if store is None:
                return 404, {"message": "Unknown Channel", "code": 10003}
            c = next((c for c in self.channels if c["id"] == parts[1]), None)
            if c and any(o["id"] == GUILD and int(o.get("deny", 0)) & (1 << 10) for o in c["permission_overwrites"]):
                return 403, {"message": "Missing Access", "code": 50001}
            ids = sorted(store)
            lim = int(q.get("limit", 50))
            if "after" in q:
                page = [i for i in ids if i > int(q["after"])][:lim]
            elif "before" in q:
                page = [i for i in ids if i < int(q["before"])][-lim:]
            else:
                page = ids[-lim:]
            return 200, [store[i] for i in reversed(page)]  # Discord answers newest first
        return 404, {"message": f"no route {path}", "code": 0}


class FakeTrello:
    def __init__(self):
        self.board = {"id": "B1", "name": "Test Board", "url": "https://trello.com/b/abc/test", "shortLink": "abc",
                      "lists": [{"id": "L1", "name": "To do", "pos": 1}, {"id": "L2", "name": "Done", "pos": 2}],
                      "labels": [{"id": "G1", "name": "bug", "color": "red"}],
                      "members": [{"id": "M1", "username": "yang", "fullName": "Yang"}]}
        self.cards = []
        self.actions = []  # newest first, like Trello
        self.log = []

    def card(self, cid, short, name, list_id="L1", **kw):
        c = {"id": cid, "idShort": short, "name": name, "desc": "", "idList": list_id, "closed": False,
             "shortUrl": f"https://trello.com/c/{cid}", "dateLastActivity": NOW.isoformat(), "idLabels": [], "idMembers": [],
             "checklists": [], "attachments": [], **kw}
        self.cards.append(c)
        return c

    def act(self, aid, kind, date, card=None, **data):
        a = {"id": aid, "type": kind, "date": date, "idMemberCreator": "M1",
             "memberCreator": {"id": "M1", "username": "yang", "fullName": "Yang"},
             "data": {**({"card": {"id": card}} if card else {}), **data}}
        self.actions.append(a)
        self.actions.sort(key=lambda x: x["date"], reverse=True)
        return a

    def send(self, url, headers):
        assert 'oauth_consumer_key="KEY"' in headers["Authorization"] and "KEY" not in url and "TOKEN" not in url
        u = urllib.parse.urlparse(url)
        path = u.path.replace("/1", "", 1)
        q = dict(urllib.parse.parse_qsl(u.query))
        self.log.append((path, q))
        if path == "/boards/abc" or path == "/boards/B1":
            return 200, {}, json.dumps(self.board).encode()
        if path == "/boards/B1/cards/all":
            return 200, {}, json.dumps(self.cards).encode()
        if path == "/boards/B1/actions":
            acts = self.actions
            if q.get("since"):
                acts = [a for a in acts if a["date"] > q["since"]]
            if q.get("before"):
                i = next(i for i, a in enumerate(acts) if a["id"] == q["before"])
                acts = acts[i + 1:]
            return 200, {}, json.dumps(acts[: int(q.get("limit", 50))]).encode()
        return 404, {}, b"not found"
