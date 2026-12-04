"""The Discord gateway, so new messages reach the copy within a second instead of at the watcher's next poll.

The watcher runs it in a thread: one WebSocket (the standard library only, no compression) with the GUILDS,
GUILD_MESSAGES and MESSAGE_CONTENT intents. MESSAGE_CREATE and MESSAGE_UPDATE are written to the copy as the sync
writes them, MESSAGE_DELETE marks them deleted, THREAD_CREATE adds public threads in readable channels.

It only adds: the sync's per-channel cursors (newest_id) are left alone, so the watcher's polling still reads
everything after them and fills whatever the gateway missed while it was reconnecting. Messages in channels the
copy can't read (excluded in flow-ctx.json, no permission, not known yet) are skipped; the next sync decides.
"""
import base64
import hashlib
import json
import os
import random
import socket
import ssl
import struct
import threading
import time
import urllib.parse

import store

GUILDS, GUILD_MESSAGES, MESSAGE_CONTENT = 1 << 0, 1 << 9, 1 << 15
INTENTS = GUILDS | GUILD_MESSAGES | MESSAGE_CONTENT
DEFAULT_URL = "wss://gateway.discord.gg"
VERSION = 10
WS_GUID = b"258EAFA5-E914-47DA-95CA-C5AB0DC85B11"
# close codes after which trying again can't help: say why and stop
FATAL = {4004: "Discord rejected the bot token", 4010: "invalid shard", 4011: "sharding required", 4012: "invalid API version",
         4013: "invalid intents", 4014: "the Message Content intent is off: turn it on at discord.com/developers > the app > Bot"}
FRESH_SESSION = {4007, 4009}  # resume impossible: identify again


class Closed(Exception):
    def __init__(self, code=None, reason=""):
        self.code = code
        super().__init__(f"closed ({code}{': ' + reason if reason else ''})")


# ---------------------------------------------------------------- a WebSocket client
class WebSocket:
    """RFC 6455, client side, text frames: enough for the gateway. recv() returns None on a read timeout."""

    def __init__(self, url, timeout=10.0, connect=socket.create_connection):
        u = urllib.parse.urlsplit(url)
        secure = u.scheme == "wss"
        host, port = u.hostname, u.port or (443 if secure else 80)
        raw = connect((host, port), timeout)
        self.sock = ssl.create_default_context().wrap_socket(raw, server_hostname=host) if secure else raw
        self.sock.settimeout(timeout)
        self.buf = b""
        key = base64.b64encode(os.urandom(16))
        path = (u.path or "/") + (f"?{u.query}" if u.query else "")
        self.sock.sendall(f"GET {path} HTTP/1.1\r\nHost: {host}\r\nUpgrade: websocket\r\nConnection: Upgrade\r\n"
                          f"Sec-WebSocket-Key: {key.decode()}\r\nSec-WebSocket-Version: 13\r\nUser-Agent: ctx\r\n\r\n".encode())
        while b"\r\n\r\n" not in self.buf:
            got = self.sock.recv(4096)
            if not got:
                raise Closed(None, "no handshake answer")
            self.buf += got
        head, self.buf = self.buf.split(b"\r\n\r\n", 1)
        lines = head.decode("latin-1").split("\r\n")
        if " 101 " not in lines[0] + " ":
            raise Closed(None, f"handshake refused: {lines[0]}")
        headers = {k.strip().lower(): v.strip() for k, _, v in (x.partition(":") for x in lines[1:])}
        want = base64.b64encode(hashlib.sha1(key + WS_GUID).digest()).decode()
        if headers.get("sec-websocket-accept") != want:
            raise Closed(None, "handshake answer doesn't match")
        self.parts = []
        self.lock = threading.Lock()

    def settimeout(self, t):
        self.sock.settimeout(t)

    def frame(self, opcode, payload=b""):
        head = bytes([0x80 | opcode])
        n = len(payload)
        if n < 126:
            head += bytes([0x80 | n])
        elif n < 1 << 16:
            head += bytes([0x80 | 126]) + struct.pack(">H", n)
        else:
            head += bytes([0x80 | 127]) + struct.pack(">Q", n)
        mask = os.urandom(4)
        body = bytes(b ^ mask[i % 4] for i, b in enumerate(payload))
        with self.lock:
            self.sock.sendall(head + mask + body)

    def send(self, obj):
        self.frame(0x1, json.dumps(obj).encode("utf-8"))

    def close(self, code=1000):
        try:
            self.frame(0x8, struct.pack(">H", code))
        except OSError:
            pass
        try:
            self.sock.close()
        except OSError:
            pass

    def parse(self):
        """(fin, opcode, payload) from the buffer, or None until a whole frame is there."""
        b = self.buf
        if len(b) < 2:
            return None
        fin, op, masked, n = b[0] & 0x80, b[0] & 0x0F, b[1] & 0x80, b[1] & 0x7F
        at = 2
        if n == 126:
            if len(b) < 4:
                return None
            n, at = struct.unpack(">H", b[2:4])[0], 4
        elif n == 127:
            if len(b) < 10:
                return None
            n, at = struct.unpack(">Q", b[2:10])[0], 10
        mask = b[at:at + 4] if masked else None
        at += 4 if masked else 0
        if len(b) < at + n:
            return None
        payload = b[at:at + n]
        if mask:
            payload = bytes(x ^ mask[i % 4] for i, x in enumerate(payload))
        self.buf = b[at + n:]
        return fin, op, payload

    def recv(self):
        """The next whole text message (str), None if nothing came before the timeout. Raises Closed."""
        while True:
            f = self.parse()
            if f is None:
                try:
                    got = self.sock.recv(65536)
                except (socket.timeout, TimeoutError):
                    return None
                except ssl.SSLWantReadError:
                    return None
                if not got:
                    raise Closed(None, "connection dropped")
                self.buf += got
                continue
            fin, op, payload = f
            if op == 0x9:
                self.frame(0xA, payload)
            elif op == 0x8:
                code = struct.unpack(">H", payload[:2])[0] if len(payload) >= 2 else None
                raise Closed(code, payload[2:].decode("utf-8", "replace"))
            elif op in (0x0, 0x1, 0x2):
                self.parts.append(payload)
                if fin:
                    data, self.parts = b"".join(self.parts), []
                    return data.decode("utf-8")


# ---------------------------------------------------------------- the gateway session
class Gateway:
    """Listens until stop is set; writes what it hears into the copy. say(text) logs (the watcher's log)."""

    def __init__(self, p, token, say=print, stop=None, url=None, open_socket=WebSocket, now=time.monotonic):
        self.p = p
        self.token = token
        self.say = say
        self.stop = stop or threading.Event()
        self.url = url
        self.open_socket = open_socket
        self.now = now
        self.guild = str(p.discord.get("guild") or "")
        self.session = self.resume_url = None
        self.seq = None
        self.con = None
        self.heard = 0  # messages written
        self.fatal = None

    def gateway_url(self):
        if self.url:
            return self.url
        try:
            import net

            self.url = (net.Discord(self.token).get("/gateway/bot") or {}).get("url") or DEFAULT_URL
        except Exception:  # the default works too
            self.url = DEFAULT_URL
        return self.url

    def run(self):
        """Connect, listen, reconnect (resuming where possible) until stopped or refused for good."""
        self.con = store.connect(self.p.db_path)
        wait = 1.0
        self.state("connecting")
        while not self.stop.is_set():
            started = self.now()
            try:
                self.listen()
            except Closed as e:
                if e.code in FATAL:
                    self.fatal = FATAL[e.code]
                    self.say(f"gateway: stopped, {self.fatal} ({e.code}); polling still keeps the copy current")
                    self.state(f"off: {self.fatal}")
                    return
                if e.code in FRESH_SESSION:
                    self.session = None
                self.say(f"gateway: {e}; reconnecting")
                self.state("reconnecting")
            except (OSError, ValueError) as e:
                self.say(f"gateway: {type(e).__name__}: {e}; reconnecting")
                self.state("reconnecting")
            if self.stop.is_set():
                break
            wait = 1.0 if self.now() - started > 60 else min(60.0, wait * 2)  # a session that lasted resets the backoff
            self.stop.wait(wait + random.random())
        self.state("off")

    def state(self, text):
        """What `ctx watch --status` shows: connected, reconnecting, or off and why."""
        try:
            store.set_meta(self.con, "gateway", text)
            self.con.commit()
        except Exception:
            pass

    def listen(self):
        resume = bool(self.session and self.resume_url)
        base = self.resume_url if resume else self.gateway_url()
        ws = self.open_socket(f"{base.rstrip('/')}/?v={VERSION}&encoding=json")
        try:
            hello = None
            while hello is None and not self.stop.is_set():
                hello = ws.recv()
            if hello is None:
                return
            hello = json.loads(hello)
            if hello.get("op") != 10:
                raise Closed(None, f"expected HELLO, got op {hello.get('op')}")
            every = hello["d"]["heartbeat_interval"] / 1000
            if resume:
                ws.send({"op": 6, "d": {"token": self.token, "session_id": self.session, "seq": self.seq}})
            else:
                ws.send({"op": 2, "d": {"token": self.token, "intents": INTENTS,
                                        "properties": {"os": os.name, "browser": "ctx", "device": "ctx"}}})
            ws.settimeout(1.0)
            beat_at = self.now() + every * random.random()
            acked = True
            while not self.stop.is_set():
                if self.now() >= beat_at:
                    if not acked:
                        raise Closed(None, "no heartbeat ack")
                    ws.send({"op": 1, "d": self.seq})
                    acked, beat_at = False, self.now() + every
                raw = ws.recv()
                if raw is None:
                    continue
                msg = json.loads(raw)
                op = msg.get("op")
                if op == 11:
                    acked = True
                elif op == 1:
                    ws.send({"op": 1, "d": self.seq})
                elif op == 7:
                    raise Closed(None, "Discord asked to reconnect")
                elif op == 9:
                    if not msg.get("d"):
                        self.session = None
                    self.stop.wait(1 + 4 * random.random())
                    raise Closed(None, "invalid session")
                elif op == 0:
                    if msg.get("s") is not None:
                        self.seq = msg["s"]
                    self.dispatch(msg.get("t"), msg.get("d") or {})
        finally:
            ws.close(4000 if self.session and not self.stop.is_set() else 1000)  # 4000 keeps the session resumable

    # ------------------------------------------------------------ events
    def dispatch(self, t, d):
        if t == "READY":
            self.session, self.resume_url = d.get("session_id"), d.get("resume_gateway_url")
            self.say("gateway: connected, new messages arrive as they are sent")
            self.state("connected")
            return
        if t == "RESUMED":
            self.say("gateway: resumed")
            self.state("connected")
            return
        if self.guild and str(d.get("guild_id") or "") != self.guild:
            return
        if t in ("MESSAGE_CREATE", "MESSAGE_UPDATE"):
            self.message(d)
        elif t == "MESSAGE_DELETE":
            self.deleted([d.get("id")])
        elif t == "MESSAGE_DELETE_BULK":
            self.deleted(d.get("ids") or [])
        elif t in ("THREAD_CREATE", "THREAD_UPDATE"):
            self.thread(d)

    def readable(self, cid):
        row = self.con.execute("SELECT readable, gone FROM d_channels WHERE id=?", (int(cid),)).fetchone()
        return bool(row and row["readable"] and not row["gone"])

    def message(self, m):
        import discord_sync

        if not m.get("id") or not m.get("channel_id") or "author" not in m or "timestamp" not in m:
            return  # a partial update (an embed resolved): the next sync has it whole
        if not self.readable(m["channel_id"]):
            return
        m = {k: v for k, v in m.items() if k not in ("member", "guild_id", "mentions_members")}
        discord_sync.write_messages(self.con, int(m["channel_id"]), [m], time.time_ns())
        self.con.commit()
        self.heard += 1

    def deleted(self, ids):
        ids = [int(i) for i in ids if i]
        if ids:
            self.con.execute(f"UPDATE d_messages SET deleted=1 WHERE id IN ({','.join('?' * len(ids))})", ids)
            self.con.commit()

    def thread(self, t):
        """A new public thread in a channel the copy reads, so its messages are kept before the next sync lists it."""
        import discord_sync

        if t.get("type") not in (10, 11) or not t.get("parent_id") or not self.readable(t["parent_id"]):
            return
        sync = discord_sync.Sync.__new__(discord_sync.Sync)  # upsert_channel needs no state
        sync.upsert_channel(self.con, t, readable=1, why=None)
        self.con.commit()


def start(p, token, say, stop):
    """The gateway in a daemon thread, for the watcher. Returns (thread, gateway)."""
    g = Gateway(p, token, say=say, stop=stop)
    th = threading.Thread(target=g.run, name="gateway", daemon=True)
    th.start()
    return th, g
