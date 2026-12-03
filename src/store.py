"""ctx.db: the local copy. Discord ids are stored as integers so they sort by time."""
import sqlite3


SCHEMA = """
CREATE TABLE IF NOT EXISTS meta(key TEXT PRIMARY KEY, value TEXT);

CREATE TABLE IF NOT EXISTS d_guild(id INTEGER PRIMARY KEY, name TEXT, raw TEXT);
CREATE TABLE IF NOT EXISTS d_channels(
  id INTEGER PRIMARY KEY, parent_id INTEGER, type INTEGER, name TEXT, topic TEXT, position INTEGER,
  owner_id INTEGER, archived INTEGER DEFAULT 0, archived_at TEXT, gone INTEGER DEFAULT 0,
  readable INTEGER DEFAULT 1, why_not TEXT,
  last_message_id INTEGER,          -- newest message as Discord reports it
  newest_id INTEGER,                -- newest message stored
  oldest_id INTEGER,                -- oldest message stored (backfill resumes below it)
  backfill_done INTEGER DEFAULT 0,
  raw TEXT);
CREATE TABLE IF NOT EXISTS d_users(id INTEGER PRIMARY KEY, username TEXT, display TEXT, nick TEXT, bot INTEGER, raw TEXT);
CREATE TABLE IF NOT EXISTS d_messages(
  id INTEGER PRIMARY KEY, channel_id INTEGER NOT NULL, author_id INTEGER, ts TEXT NOT NULL, edited_ts TEXT,
  type INTEGER, content TEXT, reply_to INTEGER, reply_channel INTEGER, deleted INTEGER DEFAULT 0,
  seen INTEGER, raw TEXT);
CREATE INDEX IF NOT EXISTS d_messages_channel ON d_messages(channel_id, id);
CREATE INDEX IF NOT EXISTS d_messages_author ON d_messages(author_id, id);
CREATE INDEX IF NOT EXISTS d_messages_reply ON d_messages(reply_to);
CREATE TABLE IF NOT EXISTS d_attachments(
  id INTEGER PRIMARY KEY, message_id INTEGER, filename TEXT, url TEXT, size INTEGER, content_type TEXT, width INTEGER, height INTEGER);
CREATE INDEX IF NOT EXISTS d_attachments_message ON d_attachments(message_id);

CREATE TABLE IF NOT EXISTS t_boards(id TEXT PRIMARY KEY, name TEXT, url TEXT, raw TEXT);
CREATE TABLE IF NOT EXISTS t_lists(id TEXT PRIMARY KEY, board_id TEXT, name TEXT, pos REAL, closed INTEGER);
CREATE TABLE IF NOT EXISTS t_labels(id TEXT PRIMARY KEY, board_id TEXT, name TEXT, color TEXT);
CREATE TABLE IF NOT EXISTS t_members(id TEXT PRIMARY KEY, username TEXT, full_name TEXT);
CREATE TABLE IF NOT EXISTS t_cards(
  id TEXT PRIMARY KEY, board_id TEXT, short INTEGER, name TEXT, "desc" TEXT, list_id TEXT, closed INTEGER, gone INTEGER DEFAULT 0,
  due TEXT, url TEXT, last_activity TEXT, label_ids TEXT, member_ids TEXT, raw TEXT);
CREATE INDEX IF NOT EXISTS t_cards_short ON t_cards(board_id, short);
CREATE TABLE IF NOT EXISTS t_checklists(id TEXT PRIMARY KEY, card_id TEXT, name TEXT, pos REAL);
CREATE TABLE IF NOT EXISTS t_check_items(
  id TEXT PRIMARY KEY, checklist_id TEXT, card_id TEXT, name TEXT, state TEXT, pos REAL, due TEXT, member_id TEXT);
CREATE TABLE IF NOT EXISTS t_attachments(
  id TEXT PRIMARY KEY, card_id TEXT, name TEXT, url TEXT, bytes INTEGER, mime TEXT, date TEXT, member_id TEXT, is_upload INTEGER);
CREATE TABLE IF NOT EXISTS t_actions(
  id TEXT PRIMARY KEY, board_id TEXT, type TEXT, date TEXT, member_id TEXT, card_id TEXT, deleted INTEGER DEFAULT 0, data TEXT);
CREATE INDEX IF NOT EXISTS t_actions_card ON t_actions(card_id, date);
CREATE INDEX IF NOT EXISTS t_actions_date ON t_actions(date);

CREATE TABLE IF NOT EXISTS syncs(
  id INTEGER PRIMARY KEY, source TEXT, started TEXT, finished TEXT, ok INTEGER, summary TEXT);
"""


# each entry upgrades the copy by one version; never edit one that has shipped
MIGRATIONS = [
    SCHEMA,
    """
    ALTER TABLE d_messages ADD COLUMN convo INTEGER;
    CREATE INDEX d_messages_convo ON d_messages(convo, id);
    ALTER TABLE d_channels ADD COLUMN grouped TEXT;
    CREATE TABLE convos(n INTEGER PRIMARY KEY AUTOINCREMENT, first_id INTEGER UNIQUE, channel_id INTEGER);
    CREATE INDEX convos_channel ON convos(channel_id);
    CREATE VIRTUAL TABLE m_fts USING fts5(text, tokenize='unicode61 remove_diacritics 2');
    CREATE VIRTUAL TABLE t_fts USING fts5(kind UNINDEXED, ref UNINDEXED, card_id UNINDEXED, text, tokenize='unicode61 remove_diacritics 2');
    CREATE TABLE files(
      n INTEGER PRIMARY KEY AUTOINCREMENT, key TEXT UNIQUE, kind TEXT, url TEXT, name TEXT, mime TEXT,
      source TEXT, source_id TEXT, card_id TEXT, channel_id INTEGER, author TEXT, ts TEXT,
      status TEXT DEFAULT 'pending', error TEXT, tries INTEGER DEFAULT 0, path TEXT, size INTEGER, original_size INTEGER,
      compressed INTEGER DEFAULT 0, title TEXT, text_path TEXT, done_at TEXT);
    CREATE INDEX files_source ON files(source, source_id);
    CREATE INDEX files_status ON files(status);
    CREATE VIRTUAL TABLE f_fts USING fts5(text, tokenize='unicode61 remove_diacritics 2');
    """,
    """
    ALTER TABLE d_messages ADD COLUMN files_done INTEGER;
    ALTER TABLE files ADD COLUMN folder TEXT;
    CREATE INDEX d_messages_files ON d_messages(files_done) WHERE files_done IS NULL;
    """,
]
SCHEMA_VERSION = len(MIGRATIONS)


OPEN = []


def close_all():
    while OPEN:
        try:
            OPEN.pop().close()
        except sqlite3.Error:
            pass


def connect(path, timeout=60):
    con = sqlite3.connect(path, timeout=timeout, check_same_thread=False)
    OPEN.append(con)
    con.row_factory = sqlite3.Row
    con.execute("PRAGMA journal_mode=WAL")
    con.execute("PRAGMA synchronous=NORMAL")
    con.execute("PRAGMA foreign_keys=OFF")
    have = con.execute("PRAGMA user_version").fetchone()[0]
    if have > SCHEMA_VERSION:
        con.close()
        from out import die

        die(f"{path} was written by a newer ctx (schema {have}); update ctx (rokit) or sync into a fresh folder")
    for v in range(have, SCHEMA_VERSION):
        con.executescript("BEGIN;" + MIGRATIONS[v] + f";PRAGMA user_version={v + 1};COMMIT;")
    if have == 0:
        set_meta(con, "fts_built", "1")  # a new copy is indexed as it is written
        con.commit()
    return con


def meta(con, key, default=None):
    r = con.execute("SELECT value FROM meta WHERE key=?", (key,)).fetchone()
    return r[0] if r else default


def set_meta(con, key, value):
    con.execute("INSERT OR REPLACE INTO meta VALUES (?,?)", (key, None if value is None else str(value)))


LOST_TYPES = (0, 2, 5, 13, 15, 16)  # channels with messages, or with threads that have them
LOST_DAYS = 30  # a lost channel is named this long after it went (or after its last message, when that's unknown)


def lost_channels(con, listed=None):
    """Channels the copy has that Discord no longer lists: deleted, or the bot lost access (a role reset). With
    listed (the ids Discord lists now), the ones missing from it; else the ones a sync marked gone. Only recent
    ones, so a channel deleted long ago isn't named forever. [{"id", "name", "since"}], since an ISO time or None."""
    from datetime import datetime, timezone

    rows = con.execute(f"SELECT id, name, gone FROM d_channels WHERE type IN ({','.join(map(str, LOST_TYPES))})").fetchall()
    now = datetime.now(timezone.utc)
    out = []
    for r in rows:
        missing = r["id"] not in listed if listed is not None else bool(r["gone"])
        if not missing:
            continue
        since = meta(con, f"gone_at:{r['id']}") if r["gone"] else None
        if since:
            recent = (now - datetime.fromisoformat(since)).days < LOST_DAYS
        else:
            last = con.execute("SELECT MAX(id) FROM d_messages WHERE channel_id=? OR channel_id IN "
                               "(SELECT id FROM d_channels WHERE parent_id=?)", (r["id"], r["id"])).fetchone()[0]
            recent = bool(last) and (now.timestamp() * 1000 - ((last >> 22) + 1420070400000)) < LOST_DAYS * 86400_000
        if recent:
            out.append({"id": r["id"], "name": r["name"], "since": since})
    return out


def lost_note(con):
    """One line naming the channels a search couldn't cover, or ''."""
    lost = lost_channels(con)
    if not lost:
        return ""
    names = ", ".join(f"#{x['name']}" + (f" (since {x['since'][:10]})" if x["since"] else "") for x in lost[:8])
    return (f"not searched: {names}{' ...' if len(lost) > 8 else ''}: Discord no longer lists "
            f"{'it' if len(lost) == 1 else 'them'} (deleted, or the bot lost access; `ctx setup` checks)")
