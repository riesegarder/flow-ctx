"""Keeping the copy live: the sync itself (normal, full, quick), the background watcher, the check before every read,
and `ctx pulse` for agents.

The watcher (`ctx watch`) is started by the first ctx command in a repo and stops after a few idle hours. Every ~30 s it
asks Discord which channels have new messages (two calls) and Trello whether the board has new actions (one call), and
reads only what changed; every 10 minutes it does a normal sync (edits, deletions, archived threads) and downloads files.
Beside the polling it keeps a Discord gateway connection (gateway.py), so new messages land within a second.
"""
import json
import os
import shutil
import sqlite3
import subprocess
import sys
import time
from datetime import datetime, timezone
from pathlib import Path

import out
import store
from out import die, n, paint, plural

QUICK_EVERY = 30
NORMAL_EVERY = 600
IDLE_HOURS = 2
FRESH_SECONDS = 60


def now_iso():
    return datetime.now(timezone.utc).isoformat()


def age(iso):
    if not iso:
        return None
    return (datetime.now(timezone.utc) - datetime.fromisoformat(iso)).total_seconds()


# ---------------------------------------------------------------- locks
class Lock:
    """An OS file lock: released when the process ends, however it ends."""

    def __init__(self, path):
        self.f = open(path, "a+")

    def take(self, wait=0.0, step=0.5):
        end = time.monotonic() + wait
        while True:
            try:
                self.f.seek(0)
                if os.name == "nt":
                    import msvcrt

                    msvcrt.locking(self.f.fileno(), msvcrt.LK_NBLCK, 1)
                else:
                    import fcntl

                    fcntl.flock(self.f, fcntl.LOCK_EX | fcntl.LOCK_NB)
                return True
            except OSError:
                if time.monotonic() >= end:
                    return False
                time.sleep(step)

    def release(self):
        try:
            self.f.seek(0)
            if os.name == "nt":
                import msvcrt

                msvcrt.locking(self.f.fileno(), msvcrt.LK_UNLCK, 1)
            else:
                import fcntl

                fcntl.flock(self.f, fcntl.LOCK_UN)
        except OSError:
            pass


# ---------------------------------------------------------------- the sync
def clients(p, need_discord, need_trello, strict=True):
    import net
    import secret

    d = t = None
    if need_discord:
        token = secret.bot_token(p.discord)
        if token:
            d = net.Discord(token)
        elif strict:
            die(secret.how_to_set(p.discord))
    if need_trello:
        key, tok = secret.trello("trello-key"), secret.trello("trello-token")
        if key and tok:
            t = net.Trello(key, tok)
        elif strict:
            die("no Trello key and token on this device: `ctx token set trello-key` and `ctx token set trello-token` "
                "(get them at trello.com/power-ups/admin), or TRELLO_API_KEY and TRELLO_TOKEN")
    return d, t


def sync(p, con, progress, mode="normal", discord=True, trello=True, strict=True, files=True):
    """mode: normal | full | quick. Returns {"lines", "failed", "calls", "waited", "changed"}."""
    import discord_sync
    import index
    import net
    import trello_sync

    do_d = discord and bool(p.discord.get("guild"))
    do_t = trello and bool(p.trello.get("board"))
    dc, tc = clients(p, do_d, do_t, strict=strict)
    res = {"lines": [], "failed": [], "calls": 0, "waited": 0.0, "changed": False}
    full = mode == "full"
    quick = mode == "quick"
    if dc:
        row = con.execute("INSERT INTO syncs(source, started) VALUES ('discord', ?)", (now_iso(),)).lastrowid
        con.commit()
        try:
            s, name = discord_sync.run(p, con, dc, progress, full=full, quick=quick)
        except net.ApiError as e:
            progress.done()
            if e.status == 401:
                die(f"Discord rejected the bot token (401). Save the current one with `ctx token set {p.discord.get('token') or '<name>'}`.")
            res["failed"].append(f"discord: {e}")
            s = None
        if s:
            con.execute("UPDATE syncs SET finished=?, ok=?, summary=? WHERE id=?", (now_iso(), 0 if s["errors"] else 1, json.dumps(s), row))
            con.commit()
            progress.done()
            res["changed"] |= bool(s["new"] or s["edited"] or s["deleted"] or s.get("lost"))
            change = [f"{n(s['new'])} new messages"] + ([f"{n(s['edited'])} edited"] if s["edited"] else []) + (
                [f"{n(s['deleted'])} deleted"] if s["deleted"] else [])
            res["lines"].append(f"{paint('discord', 'head')}  {name} · {plural(s['channels'], 'channel')}, {plural(s['threads'], 'thread')} · " + ", ".join(change))
            if s["unreadable"]:
                res["lines"].append(paint(f"         not readable ({len(s['unreadable'])}): " + ", ".join(s["unreadable"][:8])
                                          + (" ..." if len(s["unreadable"]) > 8 else "") + "  (`ctx setup` says what to grant)", "warn"))
            if s.get("lost"):
                res["lines"].append(paint(f"         no longer listed by Discord ({len(s['lost'])}): " + ", ".join(s["lost"][:8])
                                          + (" ..." if len(s["lost"]) > 8 else "")
                                          + "  (deleted, or the bot lost access; `ctx setup` checks)", "bad"))
            for e in s["errors"][:5]:
                res["lines"].append(paint("         error: " + e, "bad"))
            for x in s["notes"]:
                res["lines"].append(paint("         " + x, "dim"))
        res["calls"] += dc.calls
        res["waited"] += dc.waited
    if tc:
        row = con.execute("INSERT INTO syncs(source, started) VALUES ('trello', ?)", (now_iso(),)).lastrowid
        con.commit()
        try:
            if quick:
                s = trello_sync.quick(p, con, tc, progress)
            else:
                s = trello_sync.safe_run(p, con, tc, progress, full=full)
        except net.ApiError as e:
            progress.done()
            if e.status == 401:
                die("Trello rejected the key or token (401): save current ones with `ctx token set trello-key` / `trello-token`")
            res["failed"].append(f"trello: {e}")
            s = False
        if s is not False:
            con.execute("UPDATE syncs SET finished=?, ok=1, summary=? WHERE id=?", (now_iso(), json.dumps(s), row))
            con.commit()
            progress.done()
        if s:
            res["changed"] |= bool(s["actions"] or s["changed"] or s["new_cards"] or s["edited"] or s["deleted"] or s["gone"])
            parts = [f"{plural(s['cards'], 'card')} ({n(s['open'])} open)"]
            parts += [f"{n(s['changed'])} changed"] if s["changed"] else []
            parts += [f"{n(s['new_cards'])} new"] if s["new_cards"] else []
            hist = [f"{n(s['actions'])} new actions"] + ([f"{n(s['edited'])} edited"] if s["edited"] else []) + (
                [f"{n(s['deleted'])} comments deleted"] if s["deleted"] else [])
            res["lines"].append(f"{paint('trello', 'head')}   {s['board']} · " + ", ".join(parts) + " · " + ", ".join(hist))
        res["calls"] += tc.calls
        res["waited"] += tc.waited
    progress.update("grouping conversations")
    index.refresh(con, p.config.get("conversation_gap_minutes"))
    progress.done()
    if files:
        import files as files_

        if full:
            con.execute("UPDATE files SET status='pending', tries=0 WHERE status IN ('failed', 'needs_access')")
            con.commit()
        got = files_.download(p, con, progress, discord=dc, trello=tc, retry=not quick)
        if got:
            res["lines"].append(got)
    return res


def cmd_sync(a):
    import project as proj

    p = proj.load()
    if not p.discord.get("guild") and not p.trello.get("board"):
        die('flow-ctx.json sets neither "discord": {"guild": ...} nor "trello": {"board": ...}; `ctx setup` helps')
    p.ensure_data()
    lock = Lock(p.data / "sync.lock")
    progress = out.Progress()
    if not lock.take():
        progress.update("waiting for the watcher's sync to finish")
        if not lock.take(wait=300):
            die("another ctx sync has been running for 5 minutes; try again later")
        progress.done()
    con = store.connect(p.db_path)
    started = time.monotonic()
    try:
        res = sync(p, con, progress, mode="full" if a.full else "normal", discord=not a.trello, trello=not a.discord,
                   files=not a.no_files)
    finally:
        lock.release()
    print("\n".join(res["lines"]))
    print(paint(f"synced in {time.monotonic() - started:.0f} s · {n(res['calls'])} API calls"
                + (f" · {res['waited']:.0f} s waiting on rate limits" if res["waited"] >= 1 else ""), "dim"))
    if res["failed"]:
        die("; ".join(res["failed"]))
    if auto_watch(p) and not watcher_on(con):
        try:
            start_watcher(p)
        except OSError as e:
            print(paint(f"ctx: couldn't start the watcher ({e})", "warn"))


# ---------------------------------------------------------------- the watcher
def watcher_on(con):
    a = age(store.meta(con, "watch_beat"))
    return a is not None and a < 3 * QUICK_EVERY + 30


def auto_watch(p):
    w = p.config.get("watch")
    return w is not False and not os.environ.get("CTX_NO_WATCH") and not (isinstance(w, dict) and w.get("auto") is False)


def self_command():
    if "__compiled__" in globals():  # Nuitka: sys.executable is a python.exe that isn't there; argv[0] is the exe that was run
        exe = sys.argv[0]
        return [exe if os.path.isabs(exe) else (shutil.which(exe) or os.path.abspath(exe))]
    if getattr(sys, "frozen", False):
        return [sys.executable]
    return [sys.executable, str(Path(__file__).with_name("ctx.py"))]


def watcher_env():
    """This environment without Nuitka's onefile variables. NUITKA_ONEFILE_PARENT names the launcher of this short
    command; a watcher that inherits it takes that launcher for its own and exits the moment this command ends."""
    return {k: v for k, v in os.environ.items() if not k.upper().startswith("NUITKA_")}


DETACHED, NEW_GROUP, NO_WINDOW, BREAKAWAY = 0x00000008, 0x00000200, 0x08000000, 0x01000000


def start_watcher(p, slow_ok=True):
    """Start `ctx watch` in the background, detached from this terminal. A second one exits at once.

    On Windows it must also get out of the job this command may run in: rokit runs every tool in a job that ends
    every process in it when the tool exits, and doesn't let children break away, which took every watcher with it.
    So: break away if the job allows it, else have WMI start it (outside any job of ours; ~1-3 s, so only when
    slow_ok: the pulse hook leaves that to the next ctx command)."""
    cmd = [*self_command(), "watch", "--background"]
    with open(p.data / "watch.log", "a", encoding="utf-8") as log:
        kw = {"cwd": p.root, "stdin": subprocess.DEVNULL, "stdout": log, "stderr": subprocess.STDOUT, "close_fds": True,
              "env": watcher_env()}
        if os.name != "nt":
            subprocess.Popen(cmd, start_new_session=True, **kw)
            return
        if not in_job():
            subprocess.Popen(cmd, creationflags=DETACHED | NEW_GROUP | NO_WINDOW, **kw)
            return
        try:
            subprocess.Popen(cmd, creationflags=DETACHED | NEW_GROUP | NO_WINDOW | BREAKAWAY, **kw)
            return
        except PermissionError:  # the job doesn't allow breaking away
            pass
    if slow_ok:
        start_outside_job(cmd, p.root)


def in_job():
    import ctypes

    k = ctypes.WinDLL("kernel32", use_last_error=True)
    k.GetCurrentProcess.restype = ctypes.c_void_p
    res = ctypes.c_int(0)
    return bool(k.IsProcessInJob(ctypes.c_void_p(k.GetCurrentProcess()), None, ctypes.byref(res)) and res.value)


def start_outside_job(cmd, cwd):
    """Win32_Process.Create: the process belongs to WMI's host, not to us, so no job of ours ends it.
    It gets the user's environment, not this one. `ctx watch --background` opens its own log.
    ShowWindow=0 (SW_HIDE) is what keeps it off screen: without it the console gets a visible window, which Windows
    Terminal (as the default terminal) shows for as long as the watcher runs. Its children share that hidden console."""
    def q(x):
        return "'" + str(x).replace("'", "''") + "'"

    line = subprocess.list2cmdline(cmd)
    script = ("$si = New-CimInstance -ClassName Win32_ProcessStartup -ClientOnly -Property @{ShowWindow=[uint16]0}; "
              f"$r = Invoke-CimMethod -ClassName Win32_Process -MethodName Create -Arguments "
              f"@{{CommandLine={q(line)}; CurrentDirectory={q(cwd)}; ProcessStartupInformation=$si}}; exit $r.ReturnValue")
    try:
        r = subprocess.run(["powershell", "-NoProfile", "-NonInteractive", "-Command", script], capture_output=True, text=True,
                           timeout=60, creationflags=NO_WINDOW)
    except subprocess.TimeoutExpired:
        raise OSError("starting the watcher through WMI took over a minute") from None
    if r.returncode != 0:
        raise OSError(f"couldn't start the watcher through WMI (exit {r.returncode}): {(r.stderr or r.stdout).strip()[-200:]}")


def cmd_watch(a):
    import project as proj

    p = proj.load()
    p.ensure_data()
    con = store.connect(p.db_path)
    if a.stop:
        store.set_meta(con, "watch_stop", now_iso())
        con.commit()
        print("asked the watcher to stop; it stops within a minute" if watcher_on(con) else "no watcher is running")
        return
    if a.status:
        on = watcher_on(con)
        gw = store.meta(con, "gateway") if on else None
        print(f"watcher {'on' if on else 'off'}" + (f" · gateway {gw}" if gw else "") + f" · last beat {store.meta(con, 'watch_beat') or 'none'} · log {p.data / 'watch.log'}")
        return
    if a.print_new or a.thread:
        return print_new(p, con, a)
    single = Lock(p.data / "watch.lock")
    if not single.take():
        if not a.background:
            print("a watcher is already running for this project (`ctx watch --stop` stops it)")
        return
    if a.background:  # started through WMI it has no stdout of its own; append to the log either way
        sys.stdout = sys.stderr = open(p.data / "watch.log", "a", encoding="utf-8", buffering=1)
    store.set_meta(con, "watch_stop", None)
    store.set_meta(con, "watch_pid", os.getpid())
    con.commit()
    cfg = p.config.get("watch") if isinstance(p.config.get("watch"), dict) else {}
    every = max(10, int(cfg.get("every_seconds", QUICK_EVERY)))
    idle = float(cfg.get("idle_hours", IDLE_HOURS))
    say = (lambda m: print(f"{datetime.now():%Y-%m-%d %H:%M:%S} {m}", flush=True))
    say(f"watching {p.root} every {every}s; stops after {idle:g} idle hours (pid {os.getpid()})")
    gateway_stop = start_gateway(p, cfg, say)
    sync_lock = Lock(p.data / "sync.lock")
    last_normal = 0.0
    backoff = 0
    progress = out.Quiet()
    try:
        while True:
            if store.meta(con, "watch_stop"):
                gateway_stop.set()
                say("stopped (ctx watch --stop)")
                break
            used = age(store.meta(con, "last_used"))
            if a.background and used is not None and used > idle * 3600:
                say(f"no ctx command for {idle:g} hours: stopping")
                break
            store.set_meta(con, "watch_beat", now_iso())
            con.commit()
            if sync_lock.take(wait=5):
                try:
                    mode = "normal" if time.monotonic() - last_normal > NORMAL_EVERY else "quick"
                    res = sync(p, con, progress, mode=mode, strict=True)
                    if mode == "normal":
                        last_normal = time.monotonic()
                    if res["changed"] or mode == "normal" or res["failed"]:
                        say(f"{mode}: " + " | ".join(out.plain(x) for x in res["lines"] + res["failed"]))
                    backoff = 0
                except out.Fail as e:
                    say(f"error: {e}")
                    if "rejected" in str(e) or "no Discord bot token" in str(e) or "no Trello key" in str(e):
                        break
                    backoff = min(600, (backoff or 30) * 2)
                except Exception as e:  # keep watching through network trouble; the log says what happened
                    say(f"error: {type(e).__name__}: {e}")
                    backoff = min(600, (backoff or 30) * 2)
                finally:
                    sync_lock.release()
            store.set_meta(con, "watch_beat", now_iso())
            con.commit()
            wake = time.monotonic() + every + backoff
            while time.monotonic() < wake and not store.meta(con, "watch_stop"):
                time.sleep(2)
    except KeyboardInterrupt:
        say("stopped")
    finally:
        gateway_stop.set()
        store.set_meta(con, "watch_beat", None)
        con.commit()
        single.release()
        trim_log(p.data / "watch.log")


def start_gateway(p, cfg, say):
    """The Discord gateway beside the polling, so new messages land within a second ("watch": {"gateway": false} turns
    it off). Returns the event that stops it."""
    import threading

    stop = threading.Event()
    if cfg.get("gateway", True) is False or not p.discord.get("guild") or os.environ.get("CTX_OFFLINE"):
        return stop
    dc, _ = clients(p, True, False, strict=False)
    if not dc:
        return stop
    import gateway

    gateway.start(p, dc.token, say, stop)
    return stop


def print_new(p, con, a):
    """One line per new message from a person (bots, ctx's own posts too, are skipped), as the watcher copies it:
    for an agent's Monitor, instead of diffing `ctx show` in a loop. --thread keeps to one thread or channel."""
    import index
    from reading import by_name
    from view import View, handle, hm, ms_of, short

    v = View(p, con)
    where = None
    if a.thread:
        cid = by_name(v, a.thread) or die(f"no channel or thread called {a.thread!r} in the copy")
        where = {cid} | {i for i, c in v.channels.items() if c["parent_id"] == cid}
    last = con.execute("SELECT MAX(id) FROM d_messages").fetchone()[0] or 0
    end = time.monotonic() + a.minutes * 60 if a.minutes else None
    print(f"ctx: printing new messages{' in #' + v.channels[cid]['name'] if a.thread else ''} as they arrive"
          + (f" for {a.minutes:g} min" if a.minutes else " (Ctrl+C stops)")
          + "; each line ends with its message's m-number, for `ctx post --reply m…`", flush=True)
    note = store.lost_note(con)
    if note:
        print(f"ctx: {note}", flush=True)
    while end is None or time.monotonic() < end:
        store.set_meta(con, "last_used", now_iso())  # keeps the watcher going
        con.commit()
        if not watcher_on(con) and auto_watch(p) and not os.environ.get("CTX_OFFLINE"):
            try:
                start_watcher(p)
            except OSError:
                pass
        rows = con.execute("""SELECT m.* FROM d_messages m LEFT JOIN d_users u ON u.id=m.author_id
                              WHERE m.id>? AND m.deleted=0 AND COALESCE(u.bot, 0)=0 ORDER BY m.id""", (last,)).fetchall()
        if rows:
            index.refresh(con, p.config.get("conversation_gap_minutes"))
            v = View(p, con)
            for r in rows:
                last = max(last, r["id"])
                if where and r["channel_id"] not in where:
                    continue
                m = con.execute("SELECT convo, raw FROM d_messages WHERE id=?", (r["id"],)).fetchone()
                text = short(v.text(json.loads(m["raw"])) or "(no text)", 300).replace("\n", " ")
                print(f"{hm(ms_of(r['id']))} {out.plain(v.chan(r['channel_id']))} {out.plain(v.name(r['author_id']))}: {text}"
                      + (f" (c{m['convo']} · {handle(r['id'])})" if m["convo"] else f" ({handle(r['id'])})"), flush=True)
        time.sleep(a.every)


def trim_log(path, keep=200_000):
    try:
        if path.stat().st_size > keep * 5:
            data = path.read_bytes()[-keep:]
            path.write_bytes(data[data.find(b"\n") + 1:])
    except OSError:
        pass


# ---------------------------------------------------------------- before every read
def before_read(p, con):
    """Note the use (keeps the watcher alive), start the watcher if it's off, and make sure the copy is fresh."""
    if os.environ.get("CTX_OFFLINE"):
        return
    store.set_meta(con, "last_used", now_iso())
    con.commit()
    on = watcher_on(con)
    if not on and auto_watch(p):
        try:
            start_watcher(p)
        except OSError:
            pass
    last = age(con.execute("SELECT MAX(finished) FROM syncs WHERE ok=1").fetchone()[0])
    if last is not None and (last < FRESH_SECONDS or (on and last < 3 * QUICK_EVERY)):
        return
    lock = Lock(p.data / "sync.lock")
    progress = out.Progress()
    if not lock.take(wait=0):
        progress.update("ctx: waiting for the watcher's sync")
        lock.take(wait=60)  # the watcher is syncing right now; its result is what we want
        progress.done()
        lock.release()
        return
    try:
        progress.update("ctx: checking Discord and Trello for anything new")
        sync(p, con, progress, mode="quick", strict=False, files=False)
    except (out.Fail, OSError) as e:
        progress.note(paint(f"ctx: couldn't refresh ({e}); showing the copy as it is", "warn"))
    finally:
        progress.done()
        lock.release()


# ---------------------------------------------------------------- ctx pulse
def cmd_pulse(a):
    """One line when the copy changed since this agent's last turn. Silent otherwise, and never fails loudly."""
    try:
        pulse(a)
    except Exception:  # a hook must never break the agent's turn
        pass


def pulse(a):
    import project as proj
    import reading
    from view import View

    hook = {}
    if not a.session and sys.stdin and not sys.stdin.isatty():
        hook = read_hook_input()
    path = proj.find_config(hook.get("cwd") or os.getcwd())
    if not path:
        return
    p = proj.Project(path)
    if not p.db_path.exists():
        return
    # a hook runs before every prompt: never wait on a sync holding the write lock (reads still work under WAL)
    con = store.connect(p.db_path, timeout=0.2)
    if not os.environ.get("CTX_OFFLINE"):
        try:
            store.set_meta(con, "last_used", now_iso())
            con.commit()
        except sqlite3.OperationalError:
            con.rollback()
        if not watcher_on(con) and auto_watch(p):
            start_watcher(p, slow_ok=False)  # only if that's instant: a hook must not wait
    session = str(hook.get("session_id") or a.session or "default")
    st = reading.state(p)
    pulses = st.get("pulse") or {}
    top_msg = con.execute("SELECT COALESCE(MAX(id), 0) FROM d_messages").fetchone()[0]
    top_act = con.execute("SELECT COALESCE(MAX(date), '') FROM t_actions").fetchone()[0]
    mine = pulses.get(session)
    keep = {k: x for k, x in pulses.items() if age(x.get("at")) is not None and age(x["at"]) < 7 * 86400}
    keep[session] = {"msg": top_msg, "act": top_act, "at": now_iso()}
    reading.save_state(p, pulse=keep)
    if not mine:
        return
    v = View(p, con)
    parts = []
    # people only: the bot's own posts are other agents' status updates (a run's lanes), not news for this one
    rows = con.execute("""SELECT m.channel_id, COUNT(*) c, GROUP_CONCAT(DISTINCT m.author_id) who FROM d_messages m
                          LEFT JOIN d_users u ON u.id=m.author_id
                          WHERE m.id>? AND m.deleted=0 AND COALESCE(u.bot, 0)=0
                          GROUP BY m.channel_id ORDER BY MAX(m.id) DESC""", (mine["msg"],)).fetchall()
    for r in rows[:4]:
        who = ", ".join(sorted({v.name(x) for x in str(r["who"] or "").split(",") if x}))
        parts.append(f"{plural(r['c'], 'new message')} in {v.chan(r['channel_id'])} ({who})")
    if len(rows) > 4:
        parts.append(f"and {len(rows) - 4} more channels")
    acts = con.execute("SELECT * FROM t_actions WHERE date>? AND card_id IS NOT NULL ORDER BY date", (mine["act"],)).fetchall()
    cards = {}
    for x in acts:
        cards.setdefault(x["card_id"], []).append(x)
    for cid, xs in list(cards.items())[:4]:
        c = con.execute("SELECT short, name FROM t_cards WHERE id=?", (cid,)).fetchone()
        summary = reading.action_summary(v, xs)
        if c and summary:
            parts.append(f"card #{c['short']} {c['name']}: {summary}")
    if parts:
        print("ctx: since your last turn: " + "; ".join(parts) + ". `ctx new --since 1h` or `ctx show` for the details.")


def read_hook_input(timeout=1.0):
    """The JSON a Claude Code hook gets on stdin. Gives up after a second, so a stdin nobody closes can't hang the turn."""
    import threading

    got = {}

    def read():
        try:
            got["text"] = sys.stdin.read()
        except (OSError, ValueError):
            pass

    t = threading.Thread(target=read, daemon=True)
    t.start()
    t.join(timeout)
    try:
        return json.loads(got.get("text") or "{}")
    except ValueError:
        return {}


def hook_installed(root):
    for name in ("settings.json", "settings.local.json"):
        f = Path(root) / ".claude" / name
        try:
            if "ctx pulse" in f.read_text(encoding="utf-8"):
                return f
        except OSError:
            continue
    return None


HOOK = '{"hooks": {"UserPromptSubmit": [{"hooks": [{"type": "command", "command": "ctx pulse"}]}]}}'
