"""ctx: an always up-to-date local copy of a project's Discord server and Trello board, for you and your agents.
It only reads: nothing on Discord or Trello is ever changed.

  ctx sync [--full] [--discord | --trello]   read what's new (--full: all history again, for old edits and deletions)
  ctx setup                                  what this repo and device still need, step by step, with the commands
  ctx token status                           where the bot token and the Trello keys come from
  ctx token set NAME                         save a secret in Windows Credential Manager (asks for it, hidden)
  ctx token clear NAME                       remove it

Settings: flow-ctx.json in the repo (committed). The copy: .flow-ctx/ at the main checkout's root (ignores itself).
"""
import argparse
import getpass
import json
import os
import re
import sys
import time
from datetime import datetime, timezone

import out
from out import die, n, paint, plural

VERSION = "0.2.0"


def lock(project):
    """One sync per project at a time; the OS drops the lock if the process dies."""
    f = open(project.data / "sync.lock", "a+")
    try:
        f.seek(0)
        if os.name == "nt":
            import msvcrt

            msvcrt.locking(f.fileno(), msvcrt.LK_NBLCK, 1)
        else:
            import fcntl

            fcntl.flock(f, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        f.close()
        die("another ctx sync is running for this project; it will be done shortly")
    return f


def cmd_sync(a):
    import discord_sync
    import net
    import project as proj
    import secret
    import store
    import trello_sync

    p = proj.load()
    do_discord = not a.trello and (a.discord or bool(p.discord.get("guild")))
    do_trello = not a.discord and (a.trello or bool(p.trello.get("board")))
    if not do_discord and not do_trello:
        die('flow-ctx.json sets neither "discord": {"guild": ...} nor "trello": {"board": ...}; `ctx setup` helps')
    p.ensure_data()
    held = lock(p)
    con = store.connect(p.db_path)
    progress = out.Progress()
    started = time.monotonic()
    clients, lines, failed = [], [], []

    if do_discord:
        token = secret.bot_token(p.discord)
        if not token:
            die(secret.how_to_set(p.discord))
        api = net.Discord(token)
        clients.append(api)
        row = con.execute("INSERT INTO syncs(source, started) VALUES ('discord', ?)", (now(),)).lastrowid
        con.commit()
        try:
            s, name = discord_sync.run(p, con, api, progress, full=a.full)
        except net.ApiError as e:
            progress.done()
            if e.status == 401:
                die(f"Discord rejected the bot token (401). Save the current one with `ctx token set {p.discord.get('token') or '<name>'}`.")
            failed.append(f"discord: {e}")
            s = None
        if s:
            con.execute("UPDATE syncs SET finished=?, ok=?, summary=? WHERE id=?", (now(), 0 if s["errors"] else 1, json.dumps(s), row))
            con.commit()
            progress.done()
            change = [f"{n(s['new'])} new messages"] + ([f"{n(s['edited'])} edited"] if s["edited"] else []) + (
                [f"{n(s['deleted'])} deleted"] if s["deleted"] else [])
            lines.append(f"{paint('discord', 'head')}  {name} · {plural(s['channels'], 'channel')}, {plural(s['threads'], 'thread')} · " + ", ".join(change))
            if s["unreadable"]:
                lines.append(paint(f"         not readable ({len(s['unreadable'])}): " + ", ".join(s["unreadable"][:8])
                                   + (" ..." if len(s["unreadable"]) > 8 else "") + "  (`ctx setup` says what to grant)", "warn"))
            for e in s["errors"][:5]:
                lines.append(paint("         error: " + e, "bad"))
            for x in s["notes"]:
                lines.append(paint("         " + x, "dim"))

    if do_trello:
        key, tok = secret.trello("trello-key"), secret.trello("trello-token")
        if not key or not tok:
            die("no Trello key and token on this device: `ctx token set trello-key` and `ctx token set trello-token` "
                "(get them at trello.com/power-ups/admin), or TRELLO_API_KEY and TRELLO_TOKEN")
        api = net.Trello(key, tok)
        clients.append(api)
        row = con.execute("INSERT INTO syncs(source, started) VALUES ('trello', ?)", (now(),)).lastrowid
        con.commit()
        try:
            s = trello_sync.safe_run(p, con, api, progress, full=a.full)
        except net.ApiError as e:
            progress.done()
            if e.status == 401:
                die("Trello rejected the key or token (401): save current ones with `ctx token set trello-key` / `trello-token`")
            failed.append(f"trello: {e}")
            s = None
        if s:
            con.execute("UPDATE syncs SET finished=?, ok=1, summary=? WHERE id=?", (now(), json.dumps(s), row))
            con.commit()
            progress.done()
            parts = [f"{plural(s['cards'], 'card')} ({n(s['open'])} open)"]
            parts += [f"{n(s['changed'])} changed"] if s["changed"] else []
            parts += [f"{n(s['new_cards'])} new"] if s["new_cards"] else []
            hist = [f"{n(s['actions'])} new actions"] + ([f"{n(s['edited'])} edited"] if s["edited"] else []) + (
                [f"{n(s['deleted'])} comments deleted"] if s["deleted"] else [])
            lines.append(f"{paint('trello', 'head')}   {s['board']} · " + ", ".join(parts) + " · " + ", ".join(hist))

    import index

    progress.update("grouping conversations")
    index.refresh(con, p.config.get("conversation_gap_minutes"))
    progress.done()
    held.close()
    calls = sum(c.calls for c in clients)
    waited = sum(c.waited for c in clients)
    print("\n".join(lines))
    print(paint(f"synced in {time.monotonic() - started:.0f} s · {n(calls)} API calls"
                + (f" · {waited:.0f} s waiting on rate limits" if waited >= 1 else ""), "dim"))
    if failed:
        die("; ".join(failed))


def now():
    return datetime.now(timezone.utc).isoformat()


def cmd_token(a):
    import project as proj
    import secret

    if a.action == "status":
        path = proj.find_config()
        dcfg = proj.Project(path).discord if path else {}
        print(f"project:  {path or '(no flow-ctx.json here)'}")
        kind, detail = secret.source(dcfg)
        print("bot token: " + {"credential": f"Credential Manager, {detail}", "token_cmd": f"token_cmd: {detail}",
                               "env": f"environment variable {detail}"}.get(kind, "missing. " + secret.how_to_set(dcfg)))
        for which in secret.TRELLO:
            src = secret.trello_source(which)
            print(f"{which}: " + (src or f"missing (`ctx token set {which}` or {' / '.join(secret.TRELLO[which])})"))
        saved = secret.names()
        print("saved on this device: " + (", ".join(saved) if saved else "(none)"))
        return
    if not a.name:
        die(f"ctx token {a.action} NAME   (the value is asked for, never passed as an argument)")
    if not re.fullmatch(r"[\w.-]+", a.name):
        die("a token name is letters, digits, '-', '_' or '.', e.g. zgg or trello-key")
    if a.action == "clear":
        print(f"removed {secret.PREFIX}{a.name}" if secret.forget(a.name) else f"nothing saved as {secret.PREFIX}{a.name}")
        return
    value = getpass.getpass(f"value for {secret.PREFIX}{a.name} (hidden, Enter cancels): ").strip()
    if not value:
        die("cancelled, nothing saved")
    secret.store(a.name, value)
    print(f"saved as {secret.PREFIX}{a.name} in Windows Credential Manager (this device only)")


def parser():
    ap = argparse.ArgumentParser(prog="ctx", description=__doc__.split("\n\n")[0], formatter_class=argparse.RawDescriptionHelpFormatter,
                                 epilog="\n\n".join(__doc__.split("\n\n")[1:]))
    ap.add_argument("--version", action="version", version=f"ctx {VERSION}")
    sub = ap.add_subparsers(dest="cmd", metavar="COMMAND")
    s = sub.add_parser("sync", help="read what's new from Discord and Trello")
    s.add_argument("--full", action="store_true", help="read all history again (catches old edits and deletions; slow)")
    g = s.add_mutually_exclusive_group()
    g.add_argument("--discord", action="store_true", help="only Discord")
    g.add_argument("--trello", action="store_true", help="only Trello")
    s.set_defaults(fn=cmd_sync)
    import timeparse

    def reading(name, help_, fn):
        s = sub.add_parser(name, help=help_)
        s.set_defaults(fn=lambda a: getattr(__import__("reading"), fn)(a))
        return s

    s = reading("new", "what happened since the last `ctx new`, by conversation, and the cards that changed", "cmd_new")
    timeparse.add_args(s)
    s.add_argument("--limit", type=int, default=25, help="conversations to list (default 25)")
    s.add_argument("--all", action="store_true", help="list every conversation")
    s = reading("changes", "plan changes on the board: descriptions, checklists, moves, comments", "cmd_changes")
    timeparse.add_args(s)
    s = reading("show", "one thing with its surroundings: a Discord link or id, a card link or #12, c17, f42", "cmd_show")
    s.add_argument("ref", nargs="+")
    s.add_argument("--around", type=int, default=15, help="messages around a message in a long conversation (default 15)")
    s.add_argument("--history", type=int, default=30, help="card changes to list (default 30)")
    s.add_argument("--all", action="store_true", help="the whole conversation / every card change")
    s.add_argument("--ids", action="store_true", help="show message ids")
    s.add_argument("--open", action="store_true", help="for a file: open it")
    s.add_argument("--folder", action="store_true", help="for a file: show it in Explorer")
    s.add_argument("--frames", type=int, nargs="?", const=6, help="for a video: save N stills (default 6) and list them")
    s = reading("find", "search messages, cards, comments, files and saved links", "cmd_find")
    s.add_argument("words", nargs="+", help='words (all must match, prefixes count); "quoted phrase" for exact')
    s.add_argument("--from", dest="who", help="only this person")
    s.add_argument("--in", dest="within", help="only this channel or thread (name, part of it)")
    s.add_argument("--messages", action="store_true", help="only Discord messages")
    s.add_argument("--cards", action="store_true", help="only Trello cards and comments")
    s.add_argument("--files", action="store_true", help="only files and links")
    s.add_argument("--newest", action="store_true", help="newest first instead of best match")
    s.add_argument("--limit", type=int, default=15)
    s.add_argument("--ids", action="store_true", help="show message ids")
    timeparse.add_args(s)
    s = reading("from", "everything one person said or changed (default: the last 7 days)", "cmd_from")
    s.add_argument("person")
    timeparse.add_args(s)
    s.add_argument("--limit", type=int, default=200, help="messages to show (default 200)")
    s.add_argument("--all", action="store_true")
    s.add_argument("--ids", action="store_true", help="show message ids")
    s = sub.add_parser("setup", help="what this repo and device still need")
    s.set_defaults(fn=lambda a: __import__("setup_check").main())
    s = sub.add_parser("token", help="the bot token and Trello keys on this device")
    s.add_argument("action", choices=["status", "set", "clear"], nargs="?", default="status")
    s.add_argument("name", nargs="?")
    s.set_defaults(fn=cmd_token)
    return ap


def main(argv=None):
    ap = parser()
    a = ap.parse_args(argv)
    if not getattr(a, "fn", None):
        ap.print_help()
        return 2
    try:
        a.fn(a)
    except out.Fail as e:
        if out.current:
            out.current.done()
        print(paint(f"ctx: {e}", "bad", sys.stderr), file=sys.stderr)
        return 1
    except KeyboardInterrupt:
        print("\nctx: stopped", file=sys.stderr)
        return 130
    finally:
        import store

        store.close_all()
    return 0


if __name__ == "__main__":
    sys.exit(main())
