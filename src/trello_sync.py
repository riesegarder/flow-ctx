"""Trello -> ctx.db: the board's lists, labels, members, every card (archived too) with checklists and attachments,
and the board's full action history (comments, description edits with old and new text, moves, checklist ticks).
The last RECHECK_DAYS of actions are read again on every sync to catch edited and deleted comments."""
import json
from datetime import datetime, timedelta, timezone

import index
import net
from out import Fail, die

RECHECK_DAYS = 7
PAGE = 1000


def iso(dt):
    return dt.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.000Z")


def run(project, con, api, progress, full=False, now=None):
    now = now or datetime.now(timezone.utc)
    b = project.trello.get("board")
    if not b:
        die('no Trello board set: add "trello": {"board": "<board id or short link>"} to flow-ctx.json (`ctx setup` lists your boards)')
    progress.update("trello: reading the board")
    try:
        board = api.get(f"/boards/{b}", fields="name,url,shortLink", lists="all", list_fields="name,pos,closed",
                        labels="all", label_fields="name,color", label_limit=1000, members="all", member_fields="username,fullName")
    except net.ApiError as e:
        if e.status in (400, 401, 404):
            die(f"Trello board {b} not found or not visible with this Trello token ({e.status})")
        raise
    bid = board["id"]
    con.execute("INSERT OR REPLACE INTO t_boards VALUES (?,?,?,?)", (bid, board.get("name"), board.get("url"), json.dumps(board)))
    for l in board.get("lists", []):
        con.execute("INSERT OR REPLACE INTO t_lists VALUES (?,?,?,?,?)", (l["id"], bid, l.get("name"), l.get("pos"), 1 if l.get("closed") else 0))
    for l in board.get("labels", []):
        con.execute("INSERT OR REPLACE INTO t_labels VALUES (?,?,?,?)", (l["id"], bid, l.get("name"), l.get("color")))
    for m in board.get("members", []):
        member(con, m)

    progress.update("trello: reading cards")
    cards = api.get(f"/boards/{bid}/cards/all", fields="all", attachments="true", attachment_fields="all", checklists="all")
    known = {r[0]: r[1] for r in con.execute("SELECT id, last_activity FROM t_cards WHERE board_id=?", (bid,))}
    changed = 0
    con.execute("DELETE FROM t_check_items WHERE card_id IN (SELECT id FROM t_cards WHERE board_id=?)", (bid,))
    con.execute("DELETE FROM t_checklists WHERE card_id IN (SELECT id FROM t_cards WHERE board_id=?)", (bid,))
    con.execute("DELETE FROM t_attachments WHERE card_id IN (SELECT id FROM t_cards WHERE board_id=?)", (bid,))
    for c in cards:
        if c["id"] in known and known[c["id"]] != c.get("dateLastActivity"):
            changed += 1
        con.execute(
            """INSERT OR REPLACE INTO t_cards(id, board_id, short, name, "desc", list_id, closed, gone, due, url, last_activity,
                 label_ids, member_ids, raw) VALUES (?,?,?,?,?,?,?,0,?,?,?,?,?,?)""",
            (c["id"], bid, c.get("idShort"), c.get("name"), c.get("desc") or "", c.get("idList"), 1 if c.get("closed") else 0,
             c.get("due"), c.get("shortUrl") or c.get("url"), c.get("dateLastActivity"), json.dumps(c.get("idLabels") or []),
             json.dumps(c.get("idMembers") or []), json.dumps({k: v for k, v in c.items() if k not in ("checklists", "attachments")})))
        for cl in c.get("checklists") or []:
            con.execute("INSERT OR REPLACE INTO t_checklists VALUES (?,?,?,?)", (cl["id"], c["id"], cl.get("name"), cl.get("pos")))
            for it in cl.get("checkItems") or []:
                con.execute("INSERT OR REPLACE INTO t_check_items VALUES (?,?,?,?,?,?,?,?)",
                            (it["id"], cl["id"], c["id"], it.get("name"), it.get("state"), it.get("pos"), it.get("due"), it.get("idMember")))
        for at in c.get("attachments") or []:
            con.execute("INSERT OR REPLACE INTO t_attachments VALUES (?,?,?,?,?,?,?,?,?)",
                        (at["id"], c["id"], at.get("name"), at.get("url"), at.get("bytes"), at.get("mimeType"), at.get("date"),
                         at.get("idMember"), 1 if at.get("isUpload") else 0))
    ids = [c["id"] for c in cards]
    gone = [k for k in known if k not in set(ids)]
    for k in gone:
        con.execute("UPDATE t_cards SET gone=1 WHERE id=?", (k,))
    con.commit()

    newest = con.execute("SELECT MAX(date) FROM t_actions WHERE board_id=?", (bid,)).fetchone()[0]
    since = None
    if newest and not full:
        since = min(newest, iso(now - timedelta(days=RECHECK_DAYS)))
    have = dict(con.execute("SELECT id, data FROM t_actions WHERE board_id=?" + (" AND date>=?" if since else ""),
                            (bid, since) if since else (bid,)).fetchall())
    seen, new, edited = set(), 0, 0
    before = None
    while True:
        progress.update(f"trello: reading the history ({len(seen):,} actions)")
        page = api.get(f"/boards/{bid}/actions", filter="all", limit=PAGE, since=since, before=before,
                       memberCreator_fields="username,fullName")
        for a in page:
            data = json.dumps(a.get("data") or {})
            if a["id"] not in have:
                new += 1 if not _known(con, a["id"]) else 0
            elif have[a["id"]] != data:
                edited += 1
            seen.add(a["id"])
            if a.get("memberCreator"):
                member(con, a["memberCreator"])
            card = ((a.get("data") or {}).get("card") or {}).get("id")
            con.execute("INSERT OR REPLACE INTO t_actions VALUES (?,?,?,?,?,?,0,?)",
                        (a["id"], bid, a.get("type"), a.get("date"), a.get("idMemberCreator"), card, data))
        con.commit()
        if len(page) < PAGE:
            break
        before = page[-1]["id"]
    deleted = 0
    for aid in have:
        if aid not in seen:
            deleted += con.execute("UPDATE t_actions SET deleted=1 WHERE id=? AND deleted=0 AND type='commentCard'", (aid,)).rowcount
    index.index_trello(con, bid)
    con.commit()
    return {"board": board.get("name") or bid, "cards": len(cards), "open": sum(1 for c in cards if not c.get("closed")),
            "changed": changed, "new_cards": sum(1 for i in ids if i not in known) if known else 0, "gone": len(gone),
            "actions": new, "edited": edited, "deleted": deleted}


def quick(project, con, api, progress, now=None):
    """One call: are there board actions newer than the copy? Only then read the board again. None when nothing changed."""
    row = con.execute("SELECT id FROM t_boards").fetchone()
    newest = con.execute("SELECT MAX(date) FROM t_actions").fetchone()[0]
    if not row or not newest:
        return run(project, con, api, progress, now=now)
    page = api.get(f"/boards/{row[0]}/actions", filter="all", limit=50, since=newest, fields="id")
    if not any(not _known(con, a["id"]) for a in page):
        return None
    return run(project, con, api, progress, now=now)


def _known(con, aid):
    return con.execute("SELECT 1 FROM t_actions WHERE id=?", (aid,)).fetchone() is not None


def member(con, m):
    con.execute("INSERT OR REPLACE INTO t_members VALUES (?,?,?)", (m["id"], m.get("username"), m.get("fullName")))


def safe_run(*a, **kw):
    try:
        return run(*a, **kw)
    except KeyboardInterrupt:
        raise Fail("stopped. `ctx sync` reads Trello again from the start next time (it is quick).")
