"""What sync builds on top of the raw copy: conversations and the search index.

Conversations, by fixed rules, per channel in message order:
  1. a thread or forum post is one conversation;
  2. a reply joins the conversation of the message it replies to (after a quiet gap it also resumes that one);
  3. otherwise a message joins the channel's current conversation, unless the channel was quiet longer than the gap.
A conversation keeps its number (c17) as it grows. Channels that only got new messages are grouped incrementally.
"""
import json

import store

EPOCH_MS = 1420070400000
THREADS = (10, 11, 12)


def ms(i):
    return (int(i) >> 22) + EPOCH_MS


def search_text(m):
    """The searchable text of a Discord message: content, forwarded content, embeds, file names, stickers."""
    parts = [m.get("content") or ""]
    for snap in m.get("message_snapshots") or []:
        sm = snap.get("message") or {}
        parts.append(sm.get("content") or "")
        parts += [a.get("filename") or "" for a in sm.get("attachments") or []]
    for e in m.get("embeds") or []:
        parts += [e.get("title") or "", e.get("description") or "", (e.get("author") or {}).get("name") or ""]
        parts += [f.get("name", "") + " " + f.get("value", "") for f in e.get("fields") or []]
    parts += [a.get("filename") or "" for a in m.get("attachments") or []]
    parts += [s.get("name") or "" for s in m.get("sticker_items") or []]
    return "\n".join(p for p in parts if p)


def index_message(con, mid, m):
    con.execute("DELETE FROM m_fts WHERE rowid=?", (mid,))
    con.execute("INSERT INTO m_fts(rowid, text) VALUES (?,?)", (mid, search_text(m)))


def refresh(con, gap_minutes=30):
    """Bring conversations and the message index up to date. Cheap when nothing changed."""
    if store.meta(con, "fts_built") != "1":
        for mid, raw in con.execute("SELECT id, raw FROM d_messages").fetchall():
            index_message(con, mid, json.loads(raw))
        store.set_meta(con, "fts_built", "1")
        con.commit()
    gap = int(gap_minutes or 30)
    if store.meta(con, "convo_gap") != str(gap):
        con.execute("UPDATE d_channels SET grouped=NULL")
        store.set_meta(con, "convo_gap", gap)
    stats = con.execute("SELECT channel_id, COUNT(*), MAX(id) FROM d_messages GROUP BY channel_id").fetchall()
    kinds = dict(con.execute("SELECT id, type FROM d_channels").fetchall())
    grouped = dict(con.execute("SELECT id, grouped FROM d_channels").fetchall())
    loose = {r[0] for r in con.execute("SELECT DISTINCT channel_id FROM d_messages WHERE convo IS NULL")}
    for cid, count, top in stats:
        state = None if cid in loose else json.loads(grouped.get(cid) or "null")
        if state and state["count"] == count and state["max"] == top:
            continue
        group_channel(con, cid, kinds.get(cid) in THREADS, gap * 60_000, state, count)
    con.commit()


def group_channel(con, cid, thread, gap_ms, state, count):
    append = False
    if state:
        newer = con.execute("SELECT COUNT(*) FROM d_messages WHERE channel_id=? AND id>?", (cid, state["max"])).fetchone()[0]
        append = state["count"] + newer == count
    if append:
        rows = con.execute("SELECT id, reply_to FROM d_messages WHERE channel_id=? AND id>? ORDER BY id", (cid, state["max"])).fetchall()
        cur, last_t = state["cur"], state["last"]
    else:
        rows = con.execute("SELECT id, reply_to FROM d_messages WHERE channel_id=? ORDER BY id", (cid,)).fetchall()
        cur, last_t = None, None
    keys = {}  # message id -> first message id of its conversation
    for mid, reply in rows:
        t = ms(mid)
        if thread:
            cur = cur or mid
            key = cur
        else:
            target = keys.get(reply) if reply else None
            if reply and target is None:
                target = first_of(con, reply, cid)
            if target is not None:
                key = target
                if last_t is None or t - last_t > gap_ms:
                    cur = key
            elif cur is None or last_t is None or t - last_t > gap_ms:
                cur = key = mid
            else:
                key = cur
        keys[mid] = key
        last_t = t
    numbers = {}
    for key in set(keys.values()):
        con.execute("INSERT OR IGNORE INTO convos(first_id, channel_id) VALUES (?,?)", (key, cid))
        numbers[key] = con.execute("SELECT n FROM convos WHERE first_id=?", (key,)).fetchone()[0]
    con.executemany("UPDATE d_messages SET convo=? WHERE id=?", [(numbers[k], mid) for mid, k in keys.items()])
    if not append:
        con.execute("DELETE FROM convos WHERE channel_id=? AND n NOT IN (SELECT DISTINCT convo FROM d_messages WHERE channel_id=?)", (cid, cid))
    top = max(keys) if keys else (state or {}).get("max")
    con.execute("UPDATE d_channels SET grouped=? WHERE id=?",
                (json.dumps({"count": count, "max": top, "cur": cur, "last": last_t}), cid))


def first_of(con, mid, cid):
    """The conversation key of an already grouped message in this channel, or None."""
    r = con.execute("SELECT c.first_id FROM d_messages m JOIN convos c ON c.n=m.convo WHERE m.id=? AND m.channel_id=?", (mid, cid)).fetchone()
    return r[0] if r else None


def index_trello(con, board_id):
    con.execute("DELETE FROM t_fts WHERE card_id IN (SELECT id FROM t_cards WHERE board_id=?)", (board_id,))
    labels = dict(con.execute("SELECT id, name FROM t_labels").fetchall())
    for cid, name, desc, label_ids in con.execute('SELECT id, name, "desc", label_ids FROM t_cards WHERE board_id=?', (board_id,)).fetchall():
        tags = " ".join(labels.get(x) or "" for x in json.loads(label_ids or "[]"))
        con.execute("INSERT INTO t_fts VALUES ('card', ?, ?, ?)", (cid, cid, f"{name}\n{desc}\n{tags}"))
    for aid, cid, data in con.execute("SELECT id, card_id, data FROM t_actions WHERE board_id=? AND type='commentCard' AND deleted=0", (board_id,)).fetchall():
        con.execute("INSERT INTO t_fts VALUES ('comment', ?, ?, ?)", (aid, cid, json.loads(data).get("text") or ""))
    for iid, cid, name in con.execute("SELECT i.id, i.card_id, i.name FROM t_check_items i JOIN t_cards c ON c.id=i.card_id WHERE c.board_id=?", (board_id,)).fetchall():
        con.execute("INSERT INTO t_fts VALUES ('check', ?, ?, ?)", (iid, cid, name or ""))
    for aid, cid, name in con.execute("SELECT a.id, a.card_id, a.name FROM t_attachments a JOIN t_cards c ON c.id=a.card_id WHERE c.board_id=?", (board_id,)).fetchall():
        con.execute("INSERT INTO t_fts VALUES ('attachment', ?, ?, ?)", (aid, cid, name or ""))
