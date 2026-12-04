"""The gateway: a real WebSocket against a local fake of Discord's gateway, and its place beside the polling sync."""
import base64
import hashlib
import json
import os
import socket
import struct
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "src"))
sys.path.insert(0, str(Path(__file__).resolve().parent))

import discord_sync  # noqa: E402
import gateway  # noqa: E402
import index  # noqa: E402
import net  # noqa: E402
import out  # noqa: E402
import store  # noqa: E402
from fakes import NOW, FakeDiscord, msg  # noqa: E402
from test_reading import sid  # noqa: E402
from test_sync import make_project  # noqa: E402

os.environ["CTX_OFFLINE"] = "1"
os.environ["CTX_NO_WATCH"] = "1"


def frame(op, payload):
    n = len(payload)
    head = bytes([0x80 | op]) + (bytes([n]) if n < 126 else bytes([126]) + struct.pack(">H", n) if n < 1 << 16
                                 else bytes([127]) + struct.pack(">Q", n))
    return head + payload


def read_frame(conn):
    def exact(k):
        b = b""
        while len(b) < k:
            got = conn.recv(k - len(b))
            if not got:
                raise EOFError
            b += got
        return b
    b0, b1 = exact(2)
    n = b1 & 0x7F
    if n == 126:
        n = struct.unpack(">H", exact(2))[0]
    elif n == 127:
        n = struct.unpack(">Q", exact(8))[0]
    mask = exact(4) if b1 & 0x80 else None
    data = exact(n)
    if mask:
        data = bytes(x ^ mask[i % 4] for i, x in enumerate(data))
    return b0 & 0x0F, data


class FakeGateway:
    """Accepts one connection, says HELLO, waits for IDENTIFY, sends `events`, then closes with `close_code`."""

    def __init__(self, events, close_code=4014):
        self.events = events
        self.close_code = close_code
        self.got = []
        self.srv = socket.socket()
        self.srv.bind(("127.0.0.1", 0))
        self.srv.listen(1)
        self.url = f"ws://127.0.0.1:{self.srv.getsockname()[1]}"
        self.t = threading.Thread(target=self.serve, daemon=True)
        self.t.start()

    def serve(self):
        conn, _ = self.srv.accept()
        conn.settimeout(10)
        head = b""
        while b"\r\n\r\n" not in head:
            head += conn.recv(4096)
        self.request = head.decode()
        key = next(x.split(":", 1)[1].strip() for x in self.request.split("\r\n") if x.lower().startswith("sec-websocket-key"))
        accept = base64.b64encode(hashlib.sha1(key.encode() + gateway.WS_GUID).digest()).decode()
        conn.sendall(f"HTTP/1.1 101 Switching Protocols\r\nUpgrade: websocket\r\nConnection: Upgrade\r\n"
                     f"Sec-WebSocket-Accept: {accept}\r\n\r\n".encode())
        conn.sendall(frame(0x1, json.dumps({"op": 10, "d": {"heartbeat_interval": 45000}}).encode()))
        op, data = read_frame(conn)
        self.got.append(json.loads(data))
        for i, (t, d) in enumerate(self.events, 1):
            conn.sendall(frame(0x1, json.dumps({"op": 0, "s": i, "t": t, "d": d}).encode()))
        time.sleep(0.3)
        conn.sendall(frame(0x8, struct.pack(">H", self.close_code)))
        try:
            while True:
                read_frame(conn)  # until the client closes
        except (EOFError, OSError):
            pass
        conn.close()
        self.srv.close()


class Base(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.p = make_project(self.tmp.name, trello=None, discord={"guild": "100", "exclude": ["secret"]})
        self.d = FakeDiscord()
        self.d.channel(10, "general")
        self.d.channel(12, "secret")
        self.d.thread(20, "patch 0.4.2 fixes", 10)
        self.old = sid(2, 1)
        self.d.post(20, msg(self.old, 20, content="old news"))
        con = store.connect(self.p.db_path)
        discord_sync.run(self.p, con, net.Discord("TOKEN", send=self.d.send, sleep=lambda s: None), out.Quiet(), now=NOW)
        index.refresh(con, 30)
        con.commit()
        self.con = con

    def tearDown(self):
        store.close_all()
        self.tmp.cleanup()


class Handshake(unittest.TestCase):
    def test_accept_key_is_the_rfc_one(self):
        # RFC 6455 section 1.3: this key must be answered with this accept value
        want = base64.b64encode(hashlib.sha1(b"dGhlIHNhbXBsZSBub25jZQ==" + gateway.WS_GUID).digest())
        self.assertEqual(want, b"s3pPLMBiTxaQ9kYGzzhZRbK+xOo=")


class Listening(Base):
    def test_messages_land_in_the_copy_as_they_are_sent(self):
        new = int(sid(0, 5)) + 10 ** 9
        events = [("READY", {"session_id": "S", "resume_gateway_url": "ws://unused"}),
                  ("MESSAGE_CREATE", {**msg(new, 20, author="7", content="bloater too slow"), "guild_id": "100",
                                      "member": {"nick": "Y"}}),
                  ("MESSAGE_CREATE", {**msg(new + 1, 12, content="excluded"), "guild_id": "100"}),
                  ("MESSAGE_CREATE", {**msg(new + 2, 20, content="other server"), "guild_id": "999"}),
                  ("MESSAGE_UPDATE", {"id": str(new), "channel_id": "20", "guild_id": "100", "embeds": []}),
                  ("MESSAGE_DELETE", {"id": str(self.old), "channel_id": "20", "guild_id": "100"}),
                  ("THREAD_CREATE", {"id": "30", "name": "new idea", "type": 11, "parent_id": "10", "guild_id": "100"}),
                  ("MESSAGE_CREATE", {**msg(new + 3, 30, content="in the new thread"), "guild_id": "100"})]
        fake = FakeGateway(events)
        said = []
        g = gateway.Gateway(self.p, "TOKEN", say=said.append, url=fake.url)
        done = threading.Thread(target=g.run, daemon=True)
        done.start()
        done.join(15)
        self.assertFalse(done.is_alive(), said)
        identify = fake.got[0]
        self.assertEqual(identify["op"], 2)
        self.assertEqual(identify["d"]["token"], "TOKEN")
        self.assertEqual(identify["d"]["intents"], (1 << 0) | (1 << 9) | (1 << 15))
        self.assertIn("GET /?v=10&encoding=json", fake.request)
        con = store.connect(self.p.db_path)
        rows = {r["id"]: r for r in con.execute("SELECT id, channel_id, content, deleted, raw FROM d_messages")}
        self.assertEqual(rows[new]["content"], "bloater too slow", "the partial update left it whole")
        self.assertNotIn("member", json.loads(rows[new]["raw"]))
        self.assertNotIn(new + 1, rows, "excluded channels stay out")
        self.assertNotIn(new + 2, rows, "other servers stay out")
        self.assertEqual(rows[int(self.old)]["deleted"], 1)
        self.assertEqual(rows[new + 3]["channel_id"], 30, "a new thread is kept from its first message")
        self.assertEqual(g.seq, len(events))
        self.assertIn("Message Content", g.fatal)
        self.assertTrue(store.meta(con, "gateway").startswith("off: the Message Content intent is off"), "ctx watch --status says why")
        self.assertTrue(any("connected" in x for x in said))

    def test_a_lost_connection_is_retried_and_stop_ends_it(self):
        fake = FakeGateway([("READY", {"session_id": "S", "resume_gateway_url": "ws://127.0.0.1:1"})], close_code=1001)
        said = []
        g = gateway.Gateway(self.p, "TOKEN", say=said.append, url=fake.url)
        th = threading.Thread(target=g.run, daemon=True)
        th.start()
        fake.t.join(10)
        deadline = time.monotonic() + 10
        while not any("reconnecting" in x for x in said) and time.monotonic() < deadline:
            time.sleep(0.05)
        g.stop.set()
        th.join(10)
        self.assertFalse(th.is_alive())
        self.assertEqual(g.session, "S", "kept to resume with")
        self.assertIsNone(g.fatal)


class BesideTheSync(Base):
    def test_a_message_the_gateway_wrote_during_a_sync_isnt_marked_deleted(self):
        s = discord_sync.Sync(self.p, self.con, net.Discord("TOKEN", send=self.d.send, sleep=lambda s: None), out.Quiet(), now=NOW)
        newest = self.con.execute("SELECT newest_id FROM d_channels WHERE id=20").fetchone()[0]
        late = newest + 10 ** 9
        discord_sync.write_messages(self.con, 20, [msg(late, 20, content="just now")], time.time_ns())  # after s began
        stale = newest + 10 ** 8
        discord_sync.write_messages(self.con, 20, [msg(stale, 20, content="gone from discord")], s.run_id - 1)
        s.forward(self.con, 20, newest - 1)
        deleted = dict(self.con.execute("SELECT id, deleted FROM d_messages WHERE id IN (?, ?)", (late, stale)).fetchall())
        self.assertEqual(deleted, {late: 0, stale: 1})


if __name__ == "__main__":
    unittest.main()
