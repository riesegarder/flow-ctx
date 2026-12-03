"""The reading commands: new, changes, show, find, from. They read the local copy only."""
import json
import os
import re
from collections import Counter, OrderedDict
from datetime import datetime, timedelta, timezone

import index
import project as proj
import store
import timeparse
from out import die, plural
from view import View, day, freshness, hm, ms_of, short, snowflake_at, stamp

FAR = (1 << 63) - 1
DISCORD_LINK = re.compile(r"https?://(?:www\.|ptb\.|canary\.)?discord(?:app)?\.com/channels/(\d+|@me)/(\d+)(?:/(\d+))?")
TRELLO_LINK = re.compile(r"https?://trello\.com/c/([A-Za-z0-9]{6,12})")


# ---------------------------------------------------------------- shared
def open_copy(live=True):
    p = proj.load()
    if not p.db_path.exists():
        die("there is no copy yet: run `ctx sync` (`ctx setup` first if this project is new)")
    con = store.connect(p.db_path)
    if live:
        import live as live_

        live_.before_read(p, con)
    index.refresh(con, p.config.get("conversation_gap_minutes"))
    return p, con


def state(p):
    try:
        return json.loads((p.data / "state.json").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}


def save_state(p, **changes):
    s = state(p)
    s.update(changes)
    tmp = p.data / "state.json.tmp"
    tmp.write_text(json.dumps(s, indent=1), encoding="utf-8")
    os.replace(tmp, p.data / "state.json")


def ids_between(start, end):
    return snowflake_at(start) if start else 0, snowflake_at(end) if end else FAR


def tdate(dt):
    return dt.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.000Z") if dt else None


def window_title(word, start, end):
    return word + (f" since {stamp(start)}" if start else "") + (f" until {stamp(end)}" if end else "")


def fts_query(words):
    terms = []
    for t in re.findall(r'"[^"]+"|\S+', " ".join(words)):
        if t.startswith('"') and t.endswith('"') and len(t) > 2:
            terms.append('"' + t.strip('"').replace('"', "") + '"')
        else:
            terms += [f'"{w}"*' for w in re.findall(r"\w+", t)]
    if not terms:
        die("nothing to search for")
    return " ".join(terms)


def card_by(con, **kw):
    (k, v), = kw.items()
    if k == "short":
        return con.execute("SELECT * FROM t_cards WHERE short=? ORDER BY gone, closed LIMIT 1", (v,)).fetchone()
    if k == "link":
        return con.execute("SELECT * FROM t_cards WHERE json_extract(raw, '$.shortLink')=? OR url LIKE ?", (v, f"%/c/{v}%")).fetchone()
    return con.execute("SELECT * FROM t_cards WHERE id=?", (v,)).fetchone()


def channel_ids(v, name):
    want = name.lstrip("#").lower()
    hit = {i for i, c in v.channels.items() if want in (c["name"] or "").lower()}
    hit |= {i for i, c in v.channels.items() if c["parent_id"] in hit}
    if not hit:
        die(f"no channel or thread matches {name!r}")
    return hit


def lost_footer(v):
    """While channels are gone from Discord's list, say that the answer doesn't cover them."""
    note = store.lost_note(v.con)
    if note:
        v.add()
        v.add(note)


def by_name(v, ref):
    """A channel or thread named ref (exactly, else the one whose name contains it); None when nothing is."""
    want = ref.strip().lstrip("#").lower()
    if not want:
        return None
    for test in (lambda name: name == want, lambda name: want in name):
        hits = [i for i, c in v.channels.items() if c["name"] and test(c["name"].lower()) and c["type"] != 4]
        if len(hits) == 1:
            return hits[0]
        if hits:  # the newest one with messages: a thread name used twice
            newest = v.con.execute(f"SELECT channel_id FROM d_messages WHERE channel_id IN ({','.join('?' * len(hits))}) "
                                   "ORDER BY id DESC LIMIT 1", hits).fetchone()
            if newest and len({v.channels[i]["name"].lower() for i in hits}) == 1:
                return newest[0]
            die(f"{ref!r} matches {len(hits)} channels and threads: "
                + ", ".join(sorted({'#' + v.channels[i]['name'] for i in hits})[:10]) + "; give more of the name")
    return None


def show_named(v, cid, a):
    """A thread by name: its newest conversation in full (the same on every device, unlike c-numbers)."""
    if v.channels[cid]["type"] not in index.THREADS:
        return show_channel(v, cid)
    convos = [r[0] for r in v.con.execute("SELECT convo FROM d_messages WHERE channel_id=? AND convo IS NOT NULL "
                                         "GROUP BY convo ORDER BY MAX(id) DESC", (cid,))]
    if not convos:
        die(f"#{v.channels[cid]['name']} has no messages in the copy")
    if len(convos) > 1:
        v.add(v.dim(f"#{v.channels[cid]['name']}: the newest of {len(convos)} conversations; the others: "
                    + ", ".join(f"c{n}" for n in convos[1:8])))
    return show_convo(v, convos[0], a)


# ---------------------------------------------------------------- new
def action_summary(v, acts):
    kinds = Counter()
    commenters = []
    added, removed = [], []  # attachment ids: one added and removed again in the window counts as neither
    for a in acts:
        d = json.loads(a["data"])
        old = d.get("old") or {}
        t = a["type"]
        if t == "commentCard":
            kinds["comment"] += 1
            commenters.append(v.tname(a["member_id"]))
        elif t == "createCard":
            kinds["created"] += 1
        elif t == "updateCard" and "idList" in old:
            kinds[f"moved to {(d.get('listAfter') or {}).get('name', '?')}"] += 1
        elif t == "updateCard" and "desc" in old:
            kinds["description edited"] += 1
        elif t == "updateCard" and "name" in old:
            kinds["renamed"] += 1
        elif t == "updateCard" and "closed" in old:
            kinds["archived" if (d.get("card") or {}).get("closed") else "restored"] += 1
        elif t == "updateCheckItemStateOnCard":
            kinds["tick" if (d.get("checkItem") or {}).get("state") == "complete" else "untick"] += 1
        elif t == "updateCard" and "dueComplete" in old:
            kinds["marked done" if (d.get("card") or {}).get("dueComplete") else "marked not done"] += 1
        elif t == "updateCard" and "idLabels" in old or t in ("addLabelToCard", "removeLabelFromCard"):
            kinds["labels changed"] += 1
        elif t == "updateCard" and "due" in old:
            kinds["due date changed"] += 1
        elif t in ("addMemberToCard", "removeMemberFromCard"):
            kinds["members changed"] += 1
        elif t in ("createCheckItem", "deleteCheckItem", "updateCheckItem", "addChecklistToCard", "removeChecklistFromCard", "updateChecklist"):
            kinds["checklist changed"] += 1
        elif t in ("addAttachmentToCard", "deleteAttachmentFromCard"):
            (added if t == "addAttachmentToCard" else removed).append((d.get("attachment") or {}).get("id") or a["id"])
            kinds["attachment"] += 0  # keeps its place in the summary; counted below
        elif t == "deleteCard":
            kinds["deleted"] += 1
        elif t == "updateCard" and "pos" in old:
            continue
        else:
            kinds["other change"] += 1
    if added or removed:
        kept, gone = [x for x in added if x not in removed], [x for x in removed if x not in added]
        kinds["attachment"] = len(kept)
        if gone:
            kinds["attachment removed"] = len(gone)
    parts = []
    for k, c in kinds.items():
        if not c:
            continue
        if k == "comment":
            who = ", ".join(sorted(set(commenters)))
            parts.append(f"{plural(c, 'comment')} ({who})")
        elif k in ("tick", "untick", "attachment"):
            parts.append(plural(c, k))
        elif k == "attachment removed":
            parts.append(plural(c, "attachment") + " removed")
        else:
            parts.append(k + (f" ×{c}" if c > 1 else ""))
    return ", ".join(parts)


def cmd_new(a):
    p, con = open_copy()
    v = View(p, con)
    st = state(p)
    now = datetime.now(timezone.utc)
    default = datetime.fromisoformat(st["new"]) if st.get("new") else now - timedelta(days=1)
    start, end = timeparse.window(a.since, a.until, a.on, default)
    lo, hi = ids_between(start, end)
    v.add(v.dim(freshness(con)))
    v.head(window_title("New", start, end), 1)
    v.add()
    rows = con.execute("""SELECT convo, COUNT(*) n, MAX(id) last FROM d_messages WHERE id>=? AND id<? AND deleted=0 AND convo IS NOT NULL
                          GROUP BY convo ORDER BY last DESC""", (lo, hi)).fetchall()
    me = v.me()
    if rows:
        v.head(f"Discord: {plural(sum(r['n'] for r in rows), 'message')} in {plural(len(rows), 'conversation')}")
    shown = rows if a.all else rows[: a.limit]
    for r in shown:
        header, _ = v.convo_header(r["convo"], new=r["n"])
        flag = ""
        if me:
            msgs = con.execute("SELECT content, reply_to FROM d_messages WHERE convo=? AND id>=? AND id<?", (r["convo"], lo, hi)).fetchall()
            pinged = any(re.search(rf"<@!?({'|'.join(map(str, me))})>", x["content"] or "") for x in msgs)
            replied = any(x["reply_to"] and con.execute("SELECT 1 FROM d_messages WHERE id=? AND author_id IN (%s)" % ",".join(map(str, me)),
                                                        (x["reply_to"],)).fetchone() for x in msgs)
            flag = " · " + v.bold("mentions you") if pinged else " · " + v.bold("replies to you") if replied else ""
        v.add(f"- {header}{flag}")
        first = con.execute("SELECT * FROM d_messages WHERE convo=? AND id>=? AND id<? AND deleted=0 ORDER BY id LIMIT 1", (r["convo"], lo, hi)).fetchone()
        last = con.execute("SELECT * FROM d_messages WHERE convo=? AND id>=? AND id<? AND deleted=0 ORDER BY id DESC LIMIT 1", (r["convo"], lo, hi)).fetchone()
        for label, m in (("first", first), ("last", last)) if r["n"] > 1 else (("", first),):
            if m:
                text = short(v.text(json.loads(m["raw"])) or "(no text)", 100)
                v.add(f"  {label + ' ' if label else ''}{hm(ms_of(m['id']))} {v.name(m['author_id'])}: {text}")
    if len(shown) < len(rows):
        v.add(v.dim(f"  ... {len(rows) - len(shown)} more conversations (--all)"))

    acts = con.execute("SELECT * FROM t_actions WHERE date>=? AND date<? ORDER BY date", (tdate(start) or "", tdate(end) or "9999")).fetchall()
    by_card = OrderedDict()
    for x in acts:
        if x["card_id"]:
            by_card.setdefault(x["card_id"], []).append(x)
    lines = []
    for cid, xs in sorted(by_card.items(), key=lambda kv: kv[1][-1]["date"], reverse=True):
        summary = action_summary(v, xs)
        if not summary:
            continue
        c = card_by(con, id=cid)
        label = v.card_label(c) if c else "#" + str((json.loads(xs[-1]["data"]).get("card") or {}).get("idShort", "?")) + " (gone)"
        lines.append(f"- {label} · {summary}")
    if lines:
        if rows:
            v.add()
        v.head(f"Trello: {plural(len(lines), 'card')} changed")
        for line in lines:
            v.add(line)
    if not rows and not lines:
        v.add("Nothing new.")
    lost_footer(v)
    v.add()
    v.add(v.dim("`ctx show c17` for a conversation, `ctx show #12` for a card, `ctx changes` for the board changes in detail"))
    v.show()
    if not a.until and not a.on:
        save_state(p, new=now.isoformat())


# ---------------------------------------------------------------- changes
def cmd_changes(a):
    p, con = open_copy()
    v = View(p, con)
    st = state(p)
    now = datetime.now(timezone.utc)
    default = datetime.fromisoformat(st["changes"]) if st.get("changes") else now - timedelta(days=1)
    start, end = timeparse.window(a.since, a.until, a.on, default)
    v.add(v.dim(freshness(con)))
    v.head(window_title("Board changes", start, end), 1)
    acts = con.execute("SELECT * FROM t_actions WHERE date>=? AND date<? AND card_id IS NOT NULL ORDER BY date",
                       (tdate(start) or "", tdate(end) or "9999")).fetchall()
    by_card = OrderedDict()
    for x in acts:
        by_card.setdefault(x["card_id"], []).append(x)
    any_ = False
    for cid, xs in sorted(by_card.items(), key=lambda kv: kv[1][-1]["date"], reverse=True):
        lines = [line for x in xs for line in (v.action(x) or [])]
        if not lines:
            continue
        any_ = True
        c = card_by(con, id=cid)
        v.add()
        v.head((v.card_label(c) if c else "(card gone)") + (f" · {c['url']}" if c else ""), 3)
        for line in lines:
            v.add(("- " + line) if not line.startswith("  ") else line)
    if not any_:
        v.add("No board changes.")
    v.show()
    if not a.until and not a.on:
        save_state(p, changes=now.isoformat())


# ---------------------------------------------------------------- show
def cmd_show(a):
    p, con = open_copy()
    v = View(p, con)
    ref = " ".join(a.ref).strip()
    v.add(v.dim(freshness(con)))
    m = DISCORD_LINK.search(ref)
    if m:
        if m.group(3):
            return show_message(v, int(m.group(3)), a)
        return show_channel(v, int(m.group(2)))
    m = TRELLO_LINK.search(ref)
    if m:
        c = card_by(con, link=m.group(1))
        return show_card(v, c, a) if c else die(f"card {m.group(1)} is not in the copy (another board, or not synced yet)")
    if re.fullmatch(r"[cC]\d+", ref):
        return show_convo(v, int(ref[1:]), a)
    if re.fullmatch(r"[fF]\d+", ref):
        import files

        return files.show_file(v, int(ref[1:]), a)
    if re.fullmatch(r"#?\d{1,7}", ref):
        c = card_by(con, short=int(ref.lstrip("#")))
        return show_card(v, c, a) if c else die(f"no card #{ref.lstrip('#')} on the board")
    if re.fullmatch(r"\d{15,21}", ref):
        if con.execute("SELECT 1 FROM d_messages WHERE id=?", (int(ref),)).fetchone():
            return show_message(v, int(ref), a)
        if int(ref) in v.channels:
            return show_channel(v, int(ref))
        die(f"{ref} is not a message or channel in the copy")
    if re.fullmatch(r"[0-9a-f]{24}", ref):
        c = card_by(con, id=ref)
        return show_card(v, c, a) if c else die(f"no card {ref}")
    hit = by_name(v, ref)
    if hit:
        return show_named(v, hit, a)
    note = store.lost_note(con)
    die(f"can't tell what {ref!r} is. `ctx show` takes a Discord link or id, a Trello card link or #12, c17, f42, or "
        "a thread's name; to look for words, use `ctx find`" + (f". {note}" if note else ""))


def show_message(v, mid, a):
    row = v.con.execute("SELECT * FROM d_messages WHERE id=?", (mid,)).fetchone()
    if not row:
        note = store.lost_note(v.con)
        die(f"message {mid} is not in the copy (not synced yet, in a channel the bot can't read, or another server)"
            + (f". {note}" if note else ""))
    n = row["convo"]
    header, st = v.convo_header(n)
    v.head(header)
    v.add(v.link(row["channel_id"], mid))
    rows = v.con.execute("SELECT * FROM d_messages WHERE convo=? ORDER BY id", (n,)).fetchall()
    if len(rows) > a.around * 2 + 1 and not a.all:
        i = next(k for k, r in enumerate(rows) if r["id"] == mid)
        lo, hi = max(0, i - a.around), i + a.around + 1
        if lo:
            v.add(v.dim(f"... {lo} earlier messages (`ctx show c{n}` or --all)"))
        part = rows[lo:hi]
        v.messages(part, mark=mid, ids=a.ids)
        if hi < len(rows):
            v.add(v.dim(f"... {len(rows) - hi} later messages"))
    else:
        v.messages(rows, mark=mid, ids=a.ids)
    related(v, [mid], rows)
    v.show()


def show_convo(v, n, a):
    if not v.con.execute("SELECT 1 FROM convos WHERE n=?", (n,)).fetchone():
        die(f"no conversation c{n}")
    header, st = v.convo_header(n)
    v.head(header)
    v.add(v.link(st["channel_id"], st["first"]))
    rows = v.con.execute("SELECT * FROM d_messages WHERE convo=? ORDER BY id", (n,)).fetchall()
    v.messages(rows, ids=a.ids)
    related(v, [r["id"] for r in rows], rows)
    v.show()


def show_channel(v, cid):
    c = v.channels.get(cid)
    if not c:
        die(f"channel {cid} is not in the copy")
    v.head(f"{v.chan(cid)} · latest conversations")
    for (n,) in v.con.execute("SELECT convo FROM d_messages WHERE channel_id=? AND convo IS NOT NULL GROUP BY convo ORDER BY MAX(id) DESC LIMIT 12", (cid,)):
        header, _ = v.convo_header(n)
        v.add("- " + header)
    v.show()


def related(v, mids, rows):
    """Cards and messages that link here, and what these messages link to."""
    con = v.con
    out_lines = []
    cards = OrderedDict()
    for mid in mids[:200]:
        for r in con.execute("SELECT DISTINCT card_id FROM t_fts WHERE t_fts MATCH ?", (f'"{mid}"',)):
            c = card_by(con, id=r["card_id"])
            if c:
                cards[c["id"]] = c
    for c in cards.values():
        out_lines.append(f"- linked from card {v.card_label(c)}")
    links_to = OrderedDict()
    for r in rows:
        text = r["content"] or ""
        for m in DISCORD_LINK.finditer(text):
            if m.group(3):
                links_to[("m", int(m.group(3)))] = None
        for m in TRELLO_LINK.finditer(text):
            links_to[("c", m.group(1))] = None
    for kind, key in links_to:
        if kind == "m":
            t = con.execute("SELECT * FROM d_messages WHERE id=?", (key,)).fetchone()
            if t and t["id"] not in mids:
                out_lines.append(f"- links to c{t['convo']} {v.chan(t['channel_id'])} · {v.name(t['author_id'])}: {short(v.text(json.loads(t['raw'])), 80)}")
            elif not t:
                out_lines.append(f"- links to message {key} (not in the copy)")
        else:
            c = card_by(con, link=key)
            out_lines.append(f"- links to card {v.card_label(c)}" if c else f"- links to Trello card {key} (not on this board)")
    back = OrderedDict()
    for mid in mids[:200]:
        for r in con.execute("SELECT m.id, m.convo, m.channel_id, m.author_id FROM m_fts JOIN d_messages m ON m.id=m_fts.rowid WHERE m_fts MATCH ?",
                             (f'"{mid}"',)):
            if r["id"] not in mids:
                back[r["id"]] = r
    for r in back.values():
        out_lines.append(f"- linked from c{r['convo']} {v.chan(r['channel_id'])} · {v.name(r['author_id'])} {stamp(ms_of(r['id']))}")
    if out_lines:
        v.add()
        v.head("Links", 3)
        for line in out_lines:
            v.add(line)


def show_card(v, c, a):
    con = v.con
    raw = json.loads(c["raw"])
    v.head(v.card_label(c), 1)
    facts = [c["url"]]
    labels = [v.labels.get(x) for x in json.loads(c["label_ids"] or "[]")]
    if any(labels):
        facts.append("labels: " + ", ".join(x for x in labels if x))
    members = [v.tname(x) for x in json.loads(c["member_ids"] or "[]")]
    if members:
        facts.append("members: " + ", ".join(members))
    if c["due"]:
        facts.append("due " + stamp(c["due"]) + (" (done)" if raw.get("dueComplete") else ""))
    facts.append("last activity " + stamp(c["last_activity"]))
    v.add(" · ".join(facts))
    if c["desc"].strip():
        v.add()
        v.head("Description", 3)
        v.add(c["desc"].strip())
    lists = con.execute("SELECT * FROM t_checklists WHERE card_id=? ORDER BY pos", (c["id"],)).fetchall()
    for cl in lists:
        items = con.execute("SELECT * FROM t_check_items WHERE checklist_id=? ORDER BY pos", (cl["id"],)).fetchall()
        done = sum(1 for i in items if i["state"] == "complete")
        v.add()
        v.head(f"Checklist: {cl['name']} ({done}/{len(items)})" if items else f"Checklist: {cl['name']} (empty)", 3)
        for i in items:
            v.add(f"- [{'x' if i['state'] == 'complete' else ' '}] {i['name']}")
    atts = con.execute("SELECT * FROM t_attachments WHERE card_id=? ORDER BY date", (c["id"],)).fetchall()
    if atts:
        v.add()
        v.head("Attachments", 3)
        files = v.files_for("t-att", [x["id"] for x in atts])
        for x in atts:
            if DISCORD_LINK.search(x["url"] or "") or TRELLO_LINK.search(x["url"] or ""):
                v.add(f"- link {x['name'] or x['url']} · {x['url']}")
            else:
                v.add("- " + v.file_line(files.get(x["id"]), x["name"], x["url"], x["bytes"]))
    comments = con.execute("SELECT * FROM t_actions WHERE card_id=? AND type='commentCard' ORDER BY date", (c["id"],)).fetchall()
    if comments:
        v.add()
        v.head(f"Comments ({len(comments)})", 3)
        for x in comments:
            d = json.loads(x["data"])
            body = (d.get("text") or "").strip().split("\n")
            v.add(f"- {stamp(x['date'])} {v.bold(v.tname(x['member_id']))}{' (deleted)' if x['deleted'] else ''}: {body[0]}")
            for b in body[1:]:
                if b.strip():
                    v.add("  " + b)
    # Discord messages this card links to, and ones that link to the card
    texts = [c["desc"]] + [json.loads(x["data"]).get("text") or "" for x in comments] + [x["url"] or "" for x in atts]
    linked = OrderedDict()
    for t in texts:
        for m in DISCORD_LINK.finditer(t or ""):
            linked[(m.group(2), m.group(3))] = None
    short_link = raw.get("shortLink")
    back = con.execute("""SELECT m.* FROM m_fts JOIN d_messages m ON m.id=m_fts.rowid WHERE m_fts MATCH ? ORDER BY m.id""",
                       (f'"{short_link}"',)).fetchall() if short_link else []
    if linked or back:
        v.add()
        v.head("Discord", 3)
    for ch, mid in linked:
        if not mid:
            v.add(f"- links to channel {v.chan(int(ch))}")
            continue
        r = con.execute("SELECT * FROM d_messages WHERE id=?", (int(mid),)).fetchone()
        if not r:
            v.add(f"- links to message {mid} (not in the copy)")
            continue
        header, _ = v.convo_header(r["convo"])
        v.add(f"- links to a message in {header}")
        for line in v.message(r, indent="  "):
            v.add(line)
    for r in back:
        v.add(f"- mentioned in c{r['convo']} {v.chan(r['channel_id'])} · {v.name(r['author_id'])} {stamp(ms_of(r['id']))}: "
              f"{short(v.text(json.loads(r['raw'])), 90)}")
    hist = con.execute("SELECT * FROM t_actions WHERE card_id=? AND type!='commentCard' ORDER BY date", (c["id"],)).fetchall()
    lines = [line for x in hist for line in (v.action(x) or [])]
    if lines:
        v.add()
        v.head("History", 3)
        top = [i for i, line in enumerate(lines) if not line.startswith("  ")]
        cut = top[-a.history] if not a.all and len(top) > a.history else 0
        if cut:
            v.add(v.dim(f"... {len(top) - a.history} earlier changes (--all)"))
        for line in lines[cut:]:
            v.add(("- " + line) if not line.startswith("  ") else line)
    v.show()


# ---------------------------------------------------------------- find
def cmd_find(a):
    p, con = open_copy()
    v = View(p, con)
    q = fts_query(a.words)
    start, end = timeparse.window(a.since, a.until, a.on, None)
    lo, hi = ids_between(start, end)
    users, members = None, None
    if a.who:
        users, members, label = v.resolve(a.who)
        if not users and not members:
            die(f"nobody called {a.who!r} in the copy (add aliases under \"people\" in flow-ctx.json)")
    kinds = {k for k in ("messages", "cards", "files") if getattr(a, k)} or {"messages", "cards", "files"}
    v.add(v.dim(freshness(con)))
    v.head(f"Find: {' '.join(a.words)}", 1)
    found = 0
    if "messages" in kinds:
        sql = """SELECT m.* FROM m_fts JOIN d_messages m ON m.id=m_fts.rowid WHERE m_fts MATCH ? AND m.id>=? AND m.id<?"""
        args = [q, lo, hi]
        if users is not None:
            sql += f" AND m.author_id IN ({','.join('?' * len(users))})"
            args += list(users)
        if a.within:
            chans = channel_ids(v, a.within)
            sql += f" AND m.channel_id IN ({','.join('?' * len(chans))})"
            args += list(chans)
        sql += " ORDER BY " + ("m.id DESC" if a.newest else "bm25(m_fts)") + " LIMIT ?"
        hits = con.execute(sql, args + [a.limit]).fetchall()
        if hits:
            v.add()
            v.head(f"Messages ({len(hits)}{'+' if len(hits) == a.limit else ''})")
        groups = OrderedDict()
        for h in hits:
            groups.setdefault(h["convo"], []).append(h)
        for n, hs in groups.items():
            header, _ = v.convo_header(n)
            v.add()
            v.add(v.bold(header))
            last_day = None
            for h in sorted(hs, key=lambda r: r["id"]):
                found += 1
                prev = con.execute("SELECT * FROM d_messages WHERE channel_id=? AND id<? AND deleted=0 ORDER BY id DESC LIMIT 1", (h["channel_id"], h["id"])).fetchone()
                nxt = con.execute("SELECT * FROM d_messages WHERE channel_id=? AND id>? AND deleted=0 ORDER BY id LIMIT 1", (h["channel_id"], h["id"])).fetchone()
                if len(hs) > 1 and day(ms_of(h["id"])) != last_day:
                    last_day = day(ms_of(h["id"]))
                    v.add(v.dim(last_day))
                for r, is_hit in ((prev, False), (h, True), (nxt, False)):
                    if not r:
                        continue
                    if is_hit:
                        for line in v.message(r, mark=True, ids=a.ids):
                            v.add(line)
                    else:
                        v.add(v.dim(f"   {hm(ms_of(r['id']))} {v.name(r['author_id'])}: {short(v.text(json.loads(r['raw'])), 100)}"))
    if "cards" in kinds and not a.within:
        sql = "SELECT kind, ref, card_id, snippet(t_fts, 3, '«', '»', '…', 14) snip FROM t_fts WHERE t_fts MATCH ? ORDER BY bm25(t_fts) LIMIT ?"
        hits = con.execute(sql, (q, a.limit * 3)).fetchall()
        rows = []
        for h in hits:
            if h["kind"] == "comment":
                act = con.execute("SELECT * FROM t_actions WHERE id=?", (h["ref"],)).fetchone()
                if not act or (members is not None and act["member_id"] not in members):
                    continue
                if (start and act["date"] < tdate(start)) or (end and act["date"] >= tdate(end)):
                    continue
                what = f"comment by {v.tname(act['member_id'])} {stamp(act['date'])}"
            elif members is not None:
                continue
            else:
                what = {"card": "card", "check": "checklist item", "attachment": "attachment"}.get(h["kind"], h["kind"])
            c = card_by(con, id=h["card_id"])
            if c:
                rows.append(f"- {v.card_label(c)} · {what}: {short(h['snip'], 160)}")
        rows = rows[: a.limit]
        if rows:
            v.add()
            v.head(f"Cards ({len(rows)})")
            for line in rows:
                v.add(line)
            found += len(rows)
    if "files" in kinds and not a.who:
        hits = con.execute("""SELECT f.*, snippet(f_fts, 0, '«', '»', '…', 14) snip FROM f_fts JOIN files f ON f.n=f_fts.rowid
                              WHERE f_fts MATCH ? ORDER BY bm25(f_fts) LIMIT ?""", (q, a.limit)).fetchall()
        if hits:
            v.add()
            v.head(f"Files and links ({len(hits)})")
            for f in hits:
                v.add(f"- f{f['n']} {f['title'] or f['name'] or f['url']} · {f['kind']} · {short(f['snip'], 140)}")
            found += len(hits)
    if not found:
        v.add("Nothing found. Try fewer or other words, a wider --since, or drop --from / --in.")
    lost_footer(v)
    v.show()


# ---------------------------------------------------------------- from
def cmd_from(a):
    p, con = open_copy()
    v = View(p, con)
    users, members, label = v.resolve(a.person)
    if not users and not members:
        die(f"nobody called {a.person!r} in the copy (add aliases under \"people\" in flow-ctx.json)")
    now = datetime.now(timezone.utc)
    start, end = timeparse.window(a.since, a.until, a.on, now - timedelta(days=7))
    lo, hi = ids_between(start, end)
    v.add(v.dim(freshness(con)))
    who = ", ".join(sorted({v.name(u) for u in users} | {v.tname(m) for m in members}))
    v.head(window_title(f"From {label}", start, end) + f" ({who})", 1)
    if users:
        rows = con.execute(f"""SELECT * FROM d_messages WHERE author_id IN ({','.join('?' * len(users))}) AND id>=? AND id<?
                               ORDER BY id""", [*users, lo, hi]).fetchall()
        if rows:
            v.add()
            v.head(f"Discord: {plural(len(rows), 'message')}")
        groups = OrderedDict()
        for r in rows:
            groups.setdefault(r["convo"], []).append(r)
        shown = 0
        for n, rs in groups.items():
            if shown >= a.limit and not a.all:
                v.add(v.dim(f"... {len(rows) - shown} more messages (--all)"))
                break
            header, _ = v.convo_header(n)
            v.add()
            v.add(v.bold(header))
            v.messages(rs[: max(1, a.limit - shown)] if not a.all else rs, ids=a.ids)
            shown += len(rs)
    if members:
        acts = con.execute(f"""SELECT * FROM t_actions WHERE member_id IN ({','.join('?' * len(members))}) AND date>=? AND date<?
                               ORDER BY date""", [*members, tdate(start) or "", tdate(end) or "9999"]).fetchall()
        lines = [line for x in acts for line in (v.action(x, with_card=True) or [])]
        if lines:
            v.add()
            v.head("Trello")
            for line in lines:
                v.add(("- " + line) if not line.startswith("  ") else line)
    if len(v.lines) <= 2:
        v.add("Nothing in this time window.")
    lost_footer(v)
    v.show()


# ---------------------------------------------------------------- file
def cmd_file(a):
    import files

    p, con = open_copy()
    v = View(p, con)
    ref = a.ref.lower().lstrip("f")
    if not ref.isdigit():
        die("ctx file takes a file number like f42 (`ctx find --files` lists them)")
    files.show_file(v, int(ref), a)
