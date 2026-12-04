"""ctx: an always up-to-date local copy of a project's Discord server and Trello board, for you and your agents.
It reads, and changes nothing on Discord or Trello; `ctx post` sends agents' status updates to one channel you choose.

  ctx sync [--full] [--discord | --trello]   read what's new (--full: all history again, for old edits and deletions)
  ctx post "text" [-f FILE]                  a short status update by hand (`ctx post --on 12h --thread NAME` first)
  ctx setup                                  what this repo and device still need, step by step, with the commands
  ctx token status                           where the bot token and the Trello keys come from
  ctx token set NAME                         save a secret in Windows Credential Manager (asks for it, hidden)
  ctx token clear NAME                       remove it

Settings: flow-ctx.json in the repo (committed). The copy: .flow-ctx/ at the main checkout's root (ignores itself).
"""
import argparse
import re
import sys

import out
from out import die, paint

VERSION = "0.7.1"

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
    import prompt

    value = prompt.masked_input(f"paste the value for {secret.PREFIX}{a.name} (shown as *, Enter saves, empty cancels): ").strip()
    if not value:
        die("cancelled, nothing saved")
    print(f"got {len(value)} characters")
    times = prompt.repeats(value)
    if times > 1:
        die(f"that is the same text {times} times in a row (pasted more than once?); nothing saved. Run it again and paste once.")
    if a.name not in secret.TRELLO:
        check_bot_token(value)
    secret.store(a.name, value)
    print(f"saved as {secret.PREFIX}{a.name} in Windows Credential Manager (this device only)")


def check_bot_token(value):
    """Ask Discord whether this is a working bot token before saving it."""
    import net
    import prompt

    if not prompt.DISCORD_TOKEN.fullmatch(value):
        die("that doesn't look like a Discord bot token (three parts with dots, about 70 characters); nothing saved. "
            "Copy it from discord.com/developers/applications > your app > Bot > Reset Token.")
    try:
        me = net.Discord(value).get("/users/@me")
    except net.ApiError as e:
        if e.status == 401:
            die("Discord rejected this token (401); nothing saved. It may be an old one: Reset Token on the Bot page and paste the new one.")
        print(paint(f"couldn't check it with Discord ({e.status}); saving anyway", "warn"))
        return
    except out.Fail as e:
        print(paint(f"couldn't reach Discord to check it ({e}); saving anyway", "warn"))
        return
    print(paint(f"Discord accepts it: bot {me.get('username')} ({me.get('id')})", "ok"))


class _Ignored:
    """Takes the arguments of a command that isn't running, and drops them."""

    def __getattr__(self, name):
        return lambda *a, **k: self


def parser(argv=None):
    args = sys.argv[1:] if argv is None else list(argv)
    # post's help text is its module docstring; importing post pulls in net/ssl/ctypes, so only for `ctx post --help`
    post_doc = __import__("post").__doc__ if args[:1] == ["post"] and ("-h" in args or "--help" in args) else None
    ap = argparse.ArgumentParser(prog="ctx", description=__doc__.split("\n\n")[0], formatter_class=argparse.RawDescriptionHelpFormatter,
                                 epilog="\n\n".join(__doc__.split("\n\n")[1:]))
    ap.add_argument("--version", action="version", version=f"ctx {VERSION}")
    sub = ap.add_subparsers(dest="cmd", metavar="COMMAND")
    running = args[0] if args else None

    def add(name, **kw):
        """Every command is listed, but only the one running gets its arguments: Python checks each argument's
        help as it is added, and doing that for all of them was a tenth of a second on every run (every hook)."""
        s = sub.add_parser(name, **kw)
        return s if name == running else _Ignored()
    s = add("sync", help="read what's new from Discord and Trello")
    s.add_argument("--full", action="store_true", help="read all history again (catches old edits and deletions; slow)")
    g = s.add_mutually_exclusive_group()
    g.add_argument("--discord", action="store_true", help="only Discord")
    g.add_argument("--trello", action="store_true", help="only Trello")
    s.add_argument("--no-files", action="store_true", help="skip downloading files and links this time")
    s.set_defaults(fn=lambda a: __import__("live").cmd_sync(a))
    import timeparse

    def reading(name, help_, fn):
        s = add(name, help=help_)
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
    s = reading("file", "a file's path and source (f42); --open, --folder, --frames N for stills from a video", "cmd_file")
    s.add_argument("ref")
    s.add_argument("--open", action="store_true", help="open it")
    s.add_argument("--folder", action="store_true", help="show it in Explorer")
    s.add_argument("--frames", type=int, nargs="?", const=6, help="save N stills from a video (default 6) and list them")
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
    s = add("watch", help="keep the copy live (started on its own by other commands; --stop, --status)")
    s.add_argument("--stop", action="store_true", help="stop this project's watcher")
    s.add_argument("--status", action="store_true", help="is it running")
    s.add_argument("--background", action="store_true", help=argparse.SUPPRESS)
    s.add_argument("--print-new", action="store_true", help="print a line per new message from a person as it arrives")
    s.add_argument("--thread", help="with --print-new: only this thread or channel (its name)")
    s.add_argument("--minutes", type=float, help="with --print-new: stop after this long (default: never)")
    s.add_argument("--every", type=float, default=1, help=argparse.SUPPRESS)
    s.set_defaults(fn=lambda a: __import__("live").cmd_watch(a))
    s = add("pulse", help="one line on what changed since this agent's last turn (for a Claude Code hook)")
    s.add_argument("--session", help="who is asking (the hook passes it on stdin)")
    s.set_defaults(fn=lambda a: __import__("live").cmd_pulse(a))
    s = add("post", help="post an agent's status update, clips and screenshots to the project's updates channel",
                       description=post_doc, formatter_class=argparse.RawDescriptionHelpFormatter)
    s.add_argument("text", nargs="*", help="the message (Discord markdown)")
    s.add_argument("-f", "--file", action="append", help="attach a file (repeat for more); videos over the upload limit are shrunk")
    s.add_argument("--channel", action="store_true", help="post in the channel itself, not a thread")
    s.add_argument("--thread", help="post in this named thread (made once, shared); with --on: every session on this device posts there")
    s.add_argument("--reply", metavar="MESSAGE",
                   help="answer this message as a Discord reply, in its thread: a message link, an id, or the m123456 "
                        "`ctx watch --print-new` shows (doesn't ping its author)")
    s.add_argument("--react", metavar="MESSAGE",
                   help="react to this message with the emoji given as the text (👍 ✅, or <:name:id>): a link, an id, "
                        "or the m123456 `ctx watch --print-new` shows")
    s.add_argument("--unreact", metavar="MESSAGE",
                   help="take the bot's own reactions off this message: the emoji given as the text, or all of them")
    s.add_argument("--ping", action="append", help="mention this person (\"me\" = the config's \"me\"); the only pings ctx sends")
    s.add_argument("--session", help="which session's thread (default: this Claude Code session)")
    s.add_argument("--hook", action="store_true", help=argparse.SUPPRESS)  # retired: posts nothing
    s.add_argument("--as", dest="as_", metavar="NAME", help="the name this post goes under in a shared thread (a run's lane)")
    s.add_argument("--long", action="store_true", help="longer than a status line (a run's final summary)")
    s.add_argument("--on", nargs="?", const="", metavar="FOR", help="let this device post (optionally for a while: 12h, 90m)")
    s.add_argument("--off", action="store_true", help="stop this device posting")
    s.add_argument("--status", nargs="?", const="", metavar="MESSAGE",
                   help="alone: on or off, the channel, muted sessions. With a message and one emoji (--status m123456 ✅): "
                        "make that the bot's only reaction on it, a request's status (👍 seen, 🔨 working, ✅ done)")
    s.add_argument("--mute", nargs="?", const="", metavar="SESSION",
                   help="this session (or the one named) posts nothing, e.g. a run's coordinator")
    s.add_argument("--unmute", nargs="?", const="", metavar="SESSION", help="it posts again")
    s.add_argument("--dry-run", action="store_true", help="print what would be sent")
    s.set_defaults(fn=lambda a: __import__("post").cmd_post(a))
    s = add("agents", help="the Claude Code skill and research subagent for this repo (--write)")
    s.add_argument("--write", action="store_true", help="write them into .claude/ in the repo")
    s.add_argument("--force", action="store_true", help="also replace files ctx didn't write")
    s.set_defaults(fn=lambda a: __import__("agents").cmd_agents(a))
    s = add("setup", help="what this repo and device still need")
    s.set_defaults(fn=lambda a: __import__("setup_check").main())
    s = add("token", help="the bot token and Trello keys on this device")
    s.add_argument("action", choices=["status", "set", "clear"], nargs="?", default="status")
    s.add_argument("name", nargs="?")
    s.set_defaults(fn=cmd_token)
    return ap


def main(argv=None):
    ap = parser(argv)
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
