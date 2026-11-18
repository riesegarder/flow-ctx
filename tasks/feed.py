"""Triage, feed, blocked review, session gate, recordings and Discord posting for `tasks`.

Loaded by tasks.py. All local working state lives in .tasks-state.json at the project root
(never in the tasks/ folder, which `tasks pull` rewrites).
"""
import datetime
import json
import mimetypes
import os
import re
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import textwrap
import urllib.error
import urllib.request
import uuid
from argparse import Namespace
from pathlib import Path

ISO = "%Y-%m-%dT%H:%M:%S"
CAPTURE_EXT = {".png", ".jpg", ".jpeg", ".gif", ".mp4", ".mkv", ".webm", ".mov", ".avi"}
TRELLO_FILE_LIMIT = 10 * 1024 * 1024
DISCORD_FILE_LIMIT = 10 * 1024 * 1024
core = None


# ---------------------------------------------------------------- helpers
def now():
    return datetime.datetime.now()


def stamp():
    return now().strftime(ISO)


def parse(s):
    return datetime.datetime.strptime(s, ISO)


def ago(s):
    if not s:
        return "never"
    mins = (now() - parse(s)).total_seconds() / 60
    if mins < 2:
        return "just now"
    if mins < 90:
        return f"{int(mins)} min ago"
    hours = mins / 60
    if hours < 36:
        return f"{int(hours)} h ago"
    return f"{int(hours / 24)} days ago"


def interactive():
    return os.environ.get("TASKS_FORCE_INTERACTIVE") == "1" or sys.stdin.isatty()


# ---------------------------------------------------------------- terminal width / wrapping
ANSI = re.compile(r"\x1b\[[0-9;?]*[A-Za-z]")
LIST_PREFIX = re.compile(r"^(\s*(?:[-*]|\d+\.|\[[ x]\])\s+(?:\[[ x]\]\s+)?(?:\d+\.\s+)?)")


def paint(text, *styles):
    return core.paint(text, *styles)


def vlen(s):
    return len(ANSI.sub("", s))


def fill_ansi(text, w, indent="", hang=None):
    """Greedy word wrap by visible width, so colored text wraps like plain text."""
    hang = indent if hang is None else hang
    lines, line, vis, started = [], indent, len(indent), False
    for word in text.split(" "):
        wl = vlen(word)
        if started and wl and vis + 1 + wl > w:
            lines.append(line)
            line, vis, started = hang, len(hang), False
        line += (" " if started else "") + word
        vis += (1 if started else 0) + wl
        started = True
    lines.append(line)
    return "\n".join(lines)


def width():
    return max(40, min(72, shutil.get_terminal_size((80, 20)).columns - 1))


def wrap_line(line, w=None):
    if not line.strip():
        return ""
    plain = ANSI.sub("", line)
    m = LIST_PREFIX.match(plain)
    hang = " " * (len(m.group(1)) if m else len(plain) - len(plain.lstrip()))
    return fill_ansi(line, w or width(), "", hang)


def wrap_text(text):
    return "\n".join(wrap_line(l) for l in text.splitlines())


def rule():
    return paint("=" * width(), "teal")


def title_line(prefix, name):
    return fill_ansi(paint(prefix, "bold", "magenta") + paint(name, "bold", "white"), width(), "", " " * len(prefix))


def menu(text):
    """Color the [k]ey letters of a menu line."""
    if not core.use_color(sys.stdout):
        return text
    base, key = "\x1b[38;5;110m", "\x1b[1;38;5;221m"
    return base + re.sub(r"\[(\w)\]", lambda m: f"{key}[{m.group(1)}]\x1b[0m{base}", text) + "\x1b[0m"


def ask(prompt, choices, default=None):
    head, sep, tail = prompt.rpartition(" > ")
    if sep and not tail:
        if len(prompt) > width():
            print()
            print(menu(wrap_text(head.strip())))
            prompt = paint("> ", "magenta")
        else:
            prompt = menu(head) + paint(" > ", "magenta")
    while True:
        try:
            s = input(prompt).strip().lower()
        except EOFError:
            return "q"
        if not s and default:
            return default
        if s[:1] in choices:
            return s[:1]
        print(paint(f"  choose one of: {' '.join(choices)}", "orange"))


def token_note(text):
    """Loud, colored heads-up for anything that spends AI tokens."""
    mark = "\x1b[1;38;5;214m\u26a0 TOKENS\x1b[0m" if core.use_color(sys.stdout) else "[TOKENS]"
    print(wrap_line(f"  {mark}: {text}"))


def prompt_line(prompt):
    if prompt.endswith("> "):
        prompt = prompt[:-2] + paint("> ", "magenta")
    try:
        return input(prompt).strip()
    except EOFError:
        return ""


def section(text, title):
    out, on = [], False
    for line in text.splitlines():
        if line.startswith("## "):
            on = line[3:].startswith(title)
            continue
        if on:
            out.append(line)
    return "\n".join(out).strip()


def copy_to_clipboard(text):
    env = {**os.environ, "TASKS_CLIP": text}
    with core.busy("Copying to your clipboard"):
        r = subprocess.run(["powershell", "-NoProfile", "-Command", "Set-Clipboard -Value $env:TASKS_CLIP"], env=env, capture_output=True)
    return r.returncode == 0


def read_clipboard():
    script = "[Console]::OutputEncoding = [System.Text.Encoding]::UTF8; Get-Clipboard -Raw"
    r = subprocess.run(["powershell", "-NoProfile", "-Command", script], capture_output=True, text=True, encoding="utf-8")
    return r.stdout if r.returncode == 0 else ""


def git_branch(root):
    r = subprocess.run(["git", "branch", "--show-current"], cwd=root, capture_output=True, text=True)
    return r.stdout.strip() or "?"


# ---------------------------------------------------------------- state
class State:
    def __init__(self, root):
        self.root = Path(root)
        self.path = self.root / ".tasks-state.json"
        self.d = {
            "today": [], "agent": [], "later": {}, "blocked": {}, "waiting": {}, "handed": {},
            "crumbs": {}, "started": {}, "current": None, "log": [],
            "session": {"start": None, "end": None, "postponed": False}, "blocked_cleared": None,
        }
        if self.path.exists():
            self.d.update(json.loads(self.path.read_text(encoding="utf-8")))

    def save(self):
        self.path.write_text(json.dumps(self.d, indent=1), encoding="utf-8")
        ex = self.root / ".git" / "info" / "exclude"
        if ex.parent.is_dir():
            text = ex.read_text(encoding="utf-8") if ex.exists() else ""
            if ".tasks-state.json" not in text.split():
                ex.write_text(text + ("" if text.endswith("\n") or not text else "\n") + ".tasks-state.json\n", encoding="utf-8")

    def log(self, event, n):
        self.d["log"].append({"t": stamp(), "e": event, "n": str(n)})

    def drop(self, n):
        n = str(n)
        for k in ("today", "agent"):
            self.d[k] = [x for x in self.d[k] if x != n]
        for k in ("later", "blocked", "waiting", "handed"):
            self.d[k].pop(n, None)
        if self.d["current"] == n:
            self.d["current"] = None


def load(p=None):
    p = p or core.Project()
    if p.index is None:
        p.load()
    return p, State(p.root)


# ---------------------------------------------------------------- session gate
def gate(p):
    if not interactive():
        return True
    st = State(p.root)
    s = st.d["session"]
    active = s["start"] and (not s["end"] or s["end"] < s["start"])
    if active and (now() - parse(s["start"])) < datetime.timedelta(hours=12):
        return True
    if active:
        print(f"note: your last session (started {ago(s['start'])}) was never wrapped up with `tasks end`.")
    s.update(start=stamp(), end=None, postponed=False)
    st.save()
    b = st.d["blocked"]
    if not b:
        return True
    if p.index is None:
        p.load()
    oldest = min(v["since"] for v in b.values())
    print(f"\n{len(b)} blocked item(s) are waiting for review (oldest {ago(oldest)}; list last cleared {ago(st.d['blocked_cleared'])}).")
    ch = ask("[r] review them now   [p] postpone to the end of this session   [q] quit > ", "rpq")
    if ch == "q":
        return False
    if ch == "r":
        review_blocked(p, st)
    else:
        s["postponed"] = True
        st.save()
        print("Postponed. `tasks end` will not finish until they are reviewed.")
    return True


# ---------------------------------------------------------------- display
def summary(p, st, n, c, pos=None):
    text = (p.out / c["path"]).read_text(encoding="utf-8")
    ctx = "\n".join(l for l in section(text, "Context").splitlines() if not l.startswith("**Discord**") and not l.startswith("- ["))
    ctx = re.sub(r"\n{3,}", "\n\n", ctx).strip()
    print("\n" + rule())
    print(title_line(f"{pos + '  ' if pos else ''}#{n}  ", c["name"]))
    who = assignees(p, c)
    meta = [paint(c["list"], "bold", "blue")] + [paint(l, "yellow") for l in c.get("labels", [])]
    meta.append(paint("assigned: " + ", ".join(who), "green") if who else paint("UNASSIGNED", "bold", "red"))
    print()
    print(wrap_line(paint(" | ", "gray").join(meta)))
    if ctx:
        print()
        print(wrap_text(ctx))
    if c["items"]:
        print()
        for i, it in enumerate(c["items"], 1):
            box = paint("[x]", "green") if it["done"] else paint("[ ]", "yellow")
            body = paint(it["text"], "gray") if it["done"] else it["text"]
            print(wrap_line(f"{box} {paint(f'{i}.', 'gray')} {body}"))
    notes = []
    dec = decision(st, n)
    notes.append(paint(f"decision: {dec}", "teal") if dec else paint("not triaged yet", "yellow"))
    if c.get("links"):
        notes.append(paint(f"{len(c['links'])} link(s): press o to open", "gray"))
    crumb = st.d["crumbs"].get(str(n))
    if crumb:
        notes.append(paint(f"last time: {crumb}", "magenta"))
    if str(n) in st.d["blocked"] or str(n) in st.d["waiting"]:
        info = st.d["blocked"].get(str(n)) or st.d["waiting"].get(str(n))
        notes.append(paint(f"blocked: {info['note']}" + (f" (waiting on {info['who']})" if info.get("who") else ""), "red"))
    print()
    for x in notes:
        print(wrap_line(x))


def decision(st, n):
    n, d = str(n), st.d
    if n in d["blocked"]:
        return "blocked (waiting for your review)"
    if n in d["waiting"]:
        return "waiting on " + (d["waiting"][n].get("who") or "someone")
    if n in d["handed"]:
        return f"with {d['handed'][n]['agent']}"
    if n in d["agent"]:
        return "agent queue"
    if n in d["today"]:
        return "do today"
    if n in d["later"]:
        return f"later (hidden until {d['later'][n]})"
    return None


def skipped_lists(p):
    return {norm(x) for x in p.cfg.get("exclude", [])} | {norm(p.cfg["done"])}


def candidates(p, st, lists=None, who=None, only_new=False):
    skip = skipped_lists(p)
    sel = [p.list_id(x)[0] for x in lists] if lists else [k for k in p.index["lists"] if norm(k) not in skip]
    today = datetime.date.today().isoformat()
    for n, until in list(st.d["later"].items()):
        if until <= today:
            st.d["later"].pop(n)

    def visible(c):
        if who is None:
            return True
        mine = assignees(p, c)
        return not mine or any(w in mine for w in who)

    order = p.cfg.get("triage_order", ["In Progress", "To Do", "Inbox / Needs Decision", "Backlog", "For Review"])
    rank = {norm(k): i for i, k in enumerate(order)}
    cards = [
        (n, c)
        for n, c in p.index["cards"].items()
        if c["list"] in sel and norm(c["list"]) not in skip and visible(c) and (not only_new or decision(st, n) is None)
    ]
    cards.sort(key=lambda t: (not core.has_label(t[1], "asap"), rank.get(norm(t[1]["list"]), 99), int(t[0])))
    return cards


# ---------------------------------------------------------------- people / assignment
def norm(s):
    return (s or "").strip().lower()


def board_members(p):
    return core.tr("members", "list", "--board", p.cfg["board"])


def roster_entry(p, text):
    t = norm(text)
    for r in p.cfg.get("roster", []):
        if t in {norm(r["name"]), norm(r.get("label")), *map(norm, r.get("aliases", []))}:
            return r
    return None


def canon(p, name):
    r = roster_entry(p, name)
    return r["name"] if r else name


def get_me(p):
    me = p.cfg.get("me")
    if not me:
        me = canon(p, core.tr("auth", "status")["member"]["fullName"])
        path = p.root / core.CONFIG
        cfg = json.loads(path.read_text(encoding="utf-8"))
        cfg["me"] = me
        path.write_text(json.dumps(cfg, indent=2), encoding="utf-8")
        p.cfg["me"] = me
    return me


def person(p, text, members):
    t = norm(text)
    if t in ("me", "myself", "i"):
        return person(p, get_me(p), members)
    r = roster_entry(p, text)
    if r:
        keys = {norm(r["name"]), *map(norm, r.get("aliases", []))}
        m = next((m for m in members if norm(m["username"]) in keys or norm(m["fullName"]) in keys), None)
        return {"name": r["name"], "member": m["id"] if m else None, "label": r.get("label")}
    m = next((m for m in members if t in (norm(m["fullName"]), norm(m["username"]))), None)
    if m:
        return {"name": canon(p, m["fullName"]), "member": m["id"], "label": None}
    known = ", ".join(sorted({r["name"] for r in p.cfg.get("roster", [])} | {m["fullName"] for m in members}))
    core.die(f"don't know '{text}'. Known people: {known}")


def assignees(p, c):
    out = [canon(p, m) for m in c.get("members", [])]
    by_label = {norm(r.get("label")): r["name"] for r in p.cfg.get("roster", []) if r.get("label")}
    out += [by_label[norm(l)] for l in c.get("labels", []) if norm(l) in by_label]
    return list(dict.fromkeys(out))


def assign_card(p, n, persons, replace=False):
    with core.busy(f"Assigning #{n} to " + ", ".join(x["name"] for x in persons)):
        return _assign_card(p, n, persons, replace)


def _assign_card(p, n, persons, replace=False):
    c = p.card(n)
    members = board_members(p)
    by_id = {m["id"]: m["fullName"] for m in members}
    labels = {l["name"]: l["id"] for l in core.tr("labels", "list", "--board", p.cfg["board"])}
    want = {x["name"] for x in persons}
    on_card = set(c.get("members", []))
    notes = []
    for x in persons:
        if x["member"]:
            if by_id[x["member"]] not in on_card:
                core.tr("members", "add", "--card", c["id"], "--member", x["member"])
        elif x["label"]:
            if x["label"] not in c.get("labels", []):
                if x["label"] not in labels:
                    labels[x["label"]] = core.tr("labels", "create", "--board", p.cfg["board"], "--name", x["label"], "--color", "blue")["id"]
                core.tr("labels", "add", "--card", c["id"], "--label", labels[x["label"]])
            notes.append(f"{x['name']} isn't on the board yet, so I used the '{x['label']}' label. Invite them to the board and the next assignment uses real membership.")
        else:
            core.die(f"{x['name']} isn't on the board and has no owner label. Invite them to the board first.")
    if replace:
        for mid, full in by_id.items():
            if full in on_card and canon(p, full) not in want:
                core.tr("members", "remove", "--card", c["id"], "--member", mid)
        for r in p.cfg.get("roster", []):
            lab = r.get("label")
            if lab and lab in c.get("labels", []) and r["name"] not in want and lab in labels:
                core.tr("labels", "remove", "--card", c["id"], "--label", labels[lab])
    core.refresh(p, c["id"])
    return notes


def parse_names(text):
    add = text.strip().startswith("+")
    return [x for x in re.split(r"[,\s]+", text.strip().lstrip("+")) if x], add


def claim(p, n):
    """Make the card mine: assign me when unassigned, ask when someone else has it."""
    me = get_me(p)
    cur = assignees(p, p.card(n))
    if me in cur:
        return True
    replace = False
    if cur:
        ch = ask(f"  assigned to {', '.join(cur)}. [t]ake it over  [a]dd me  [n]o > ", "tan")
        if ch not in "ta":
            return False
        replace = ch == "t"
    for note in assign_card(p, n, [person(p, "me", board_members(p))], replace):
        print("  " + note)
    print(f"  assigned to {me}")
    return True


def give(p, st, n, text=None):
    if text is None:
        text = prompt_line("  assign to (Zentus | Riese Zentus | +Zentus adds instead of replaces; blank cancels) > ")
    names, add = parse_names(text)
    if not names:
        return None
    members = board_members(p)
    persons = [person(p, x, members) for x in names]
    for note in assign_card(p, n, persons, replace=not add):
        print("  " + note)
    now_names = assignees(p, p.card(n))
    print("  assigned to: " + (", ".join(now_names) or "nobody"))
    if get_me(p) not in now_names:
        st.drop(n)
    return now_names


def split_args(p, items):
    lists, people = [], []
    for x in items:
        exact = [k for k in p.index["lists"] if norm(k) == norm(x)]
        part = [k for k in p.index["lists"] if norm(x) in norm(k)]
        hit = exact or (part if len(part) == 1 and len(x) >= 4 else [])
        if hit:
            lists.append(hit[0])
        else:
            people.append(x)
    return lists, people


def workable(p):
    skip = skipped_lists(p)
    return {k for k in p.index["lists"] if norm(k) not in skip}


# ---------------------------------------------------------------- triage
def cmd_triage(a):
    p = core.Project()
    if not gate(p):
        return
    p, st = load(p)
    lists, people = split_args(p, a.items)
    if a.all:
        who = None
    else:
        members = board_members(p)
        who = [person(p, x, members)["name"] for x in (people or ["me"])]
    cards = candidates(p, st, lists or None, who, a.new)
    scope = "everyone's cards" if who is None else f"cards assigned to {', '.join(who)} + unassigned cards"
    where = ", ".join(lists) if lists else "every list except Done"
    print(paint(wrap_line(f"Considering {scope} in {where}" + (", undecided only" if a.new else "") + ("" if a.all else "  (--all for everyone)") + f": {len(cards)} card(s)."), "teal"))
    if not cards:
        print("Nothing left to triage.")
        return status_line(p, st)
    done_n = 0
    for i, (n, c) in enumerate(cards, 1):
        if n not in p.index["cards"]:
            continue
        summary(p, st, n, p.index["cards"][n], f"[{i}/{len(cards)}]")
        while True:
            ch = ask("[d]o today  [a]gent  [g]ive/assign  [m]comment  [l]ater  [b]locked  [r]eview=done, needs review  [c]lose=no review  [x]archive  [o]pen  [s]kip/keep (Enter)  [q]uit > ", "dagmlbrcxosq", default="s")
            if ch == "o":
                guard(lambda: core.cmd_open(Namespace(n=n, link=None)))
                continue
            if ch == "m":
                guard(lambda: comment_flow(p, st, n))
                continue
            if ch == "g":
                names = guard(lambda: give(p, st, n))
                st.save()
                if not names or get_me(p) in names:
                    continue
                break
            if ch == "r":
                a2 = Namespace(n=n, message=None, force=True, rec=False, file=[], discord=None, discord_message=None)
                guard(lambda: submit_cmd(a2))
                st.d = State(p.root).d
                p.load()
                if p.index["cards"].get(n, {}).get("list") != p.cfg["review"]:
                    continue
                st.drop(n)
                st.log("triage-review", n)
            elif ch == "c":
                if ask("  move straight to Done, no review? [y/n] > ", "yn") != "y":
                    continue
                guard(lambda: core.move(p, n, p.cfg["done"], "Closed in triage: already done, no review needed.", complete=True))
                st.drop(n)
            elif ch == "x":
                if ask("  archive this card on Trello? [y/n] > ", "yn") != "y":
                    continue
                guard(lambda: (core.tr("cards", "archive", "--card", c["id"]), core.refresh(p, c["id"])))
                st.drop(n)
                print("  archived")
            elif ch == "d":
                if not guard(lambda: claim(p, n)):
                    continue
                st.drop(n)
                st.d["today"].append(n)
                st.log("triage-today", n)
            elif ch == "a":
                if not guard(lambda: claim(p, n)):
                    continue
                st.drop(n)
                st.d["agent"].append(n)
                st.log("triage-agent", n)
            elif ch == "l":
                st.drop(n)
                st.d["later"][n] = (datetime.date.today() + datetime.timedelta(days=1)).isoformat()
                print("  hidden until tomorrow")
            elif ch == "b":
                note = prompt_line("  what's needed? > ")
                blocker = prompt_line("  from whom? (optional) > ")
                st.drop(n)
                st.d["blocked"][n] = {"note": note, "who": blocker, "since": stamp()}
                st.log("triage-blocked", n)
            st.save()
            done_n += 1
            break
        if ch == "q":
            break
    print()
    status_line(p, st)
    if st.d["agent"]:
        print("Next: `tasks feed` (agent hand-offs first, then your list).")
    elif st.d["today"]:
        print("Next: `tasks feed`")


def guard(fn):
    try:
        return fn()
    except SystemExit:
        return None


# ---------------------------------------------------------------- agent hand-off
def build_prompt(p, n, c):
    packet = (p.out / c["path"]).read_text(encoding="utf-8")
    return (
        f"You are picking up Trello card #{n} in this repo (branch: {git_branch(p.root)}).\n\n"
        f"Use the `tasks` command (installed globally) to work it:\n"
        f"- tasks start {n}\n"
        f"- tasks check {n} <requirement numbers>   (tick a requirement only when it is truly finished)\n"
        f"- tasks note {n} \"what you did\"\n"
        f"Do NOT run `tasks submit`, `tasks approve` or `tasks close`. When every requirement is done, stop and tell me what to test. "
        f"I'll confirm it's checked and tell you to submit.\n\n"
        f"Card packet:\n\n{packet}\n"
    )


def hand_off(p, st, n):
    c = p.index["cards"][n]
    summary(p, st, n, c)
    ch = ask("hand off to  [c]laude  [s]kip (stay queued)  [b]ack to my list > ", "csb")
    if ch == "s":
        return
    if ch == "b":
        st.d["agent"].remove(n)
        st.d["today"].append(n)
        return
    agent = "Claude Code"
    if c["list"] != p.cfg["start"]:
        guard(lambda: core.move(p, n, p.cfg["start"], None))
    st.d["started"].setdefault(n, stamp())
    prompt = build_prompt(p, n, c)
    ok = copy_to_clipboard(prompt)
    st.d["agent"].remove(n)
    st.d["handed"][n] = {"agent": agent, "since": stamp()}
    st.log("handoff", n)
    print(f"  prompt for #{n} {'copied to the clipboard' if ok else 'could not be copied (clipboard unavailable)'}.")
    print(f"  Open {agent} in {p.root}, paste, add your instructions, press Enter.")
    token_note(f"nothing was spent so far. Pasting this into {agent} uses its tokens: the prompt alone is about {len(prompt) // 4:,} tokens, plus everything the agent then reads and writes.")


# ---------------------------------------------------------------- feed (work pass)
HELP_SECTIONS = [
    ("On this card", [
        ("check", "1 2 | all", "tick requirements"),
        ("item", "<text>", "add a requirement"),
        ("note", "<text>", "quick comment"),
        ("comment", "[text]", "comment + attach files (file window, recent captures, or a path)"),
        ("open", "[n|all]", "open links (Discord opens in the app)"),
        ("show", "", "reprint the packet"),
    ]),
    ("Finish", [
        ("submit", "[-m msg] [--rec] [--file f] [--discord] [--dm text]", "send to For Review. Plain `submit` asks for a message, files and a Discord reply"),
        ("close", "[reason]", "already done: straight to Done, no review, no Discord notice"),
    ]),
    ("Hand off", [
        ("reassign", "[names]", "not my card: hand it to others (blank = just take me off it)"),
        ("part", "[names] [-m note]", "I've done my part: take me off, add who continues, leave a note"),
        ("archive", "[reason]", "shouldn't exist: archive it"),
        ("dup", "N [reason]", "duplicate of card N: archive it"),
    ]),
    ("Move on", [
        ("next", "", "keep it, go to the next card"),
        ("later", "", "hide until tomorrow"),
        ("block", "", "move to the blocked bucket"),
        ("stop", "[text]", "leave a breadcrumb and quit"),
        ("q", "", "quit (current task is remembered)"),
    ]),
]


def print_help():
    w = min(width(), 80)
    ca, cd = 10, 19  # command column, args column
    ind = " " * (4 + ca + cd)
    print()
    for title, rows in HELP_SECTIONS:
        print("  " + core.paint(title, "bold", "orange"))
        for cmd, args, desc in rows:
            lines = textwrap.wrap(desc, max(20, w - len(ind))) or [""]
            head = "    " + core.paint(f"{cmd:<{ca}}", "bold", "cyan")
            if len(args) > cd - 1:
                print(head + core.paint(args, "yellow"))
                head = "    " + " " * ca + " " * cd
            else:
                head += core.paint(f"{args:<{cd}}", "yellow")
            print(head + core.paint(lines[0], "gray"))
            for line in lines[1:]:
                print(ind + core.paint(line, "gray"))
        print()


def cmd_feed(a):
    p = core.Project()
    if not gate(p):
        return
    p, st = load(p)
    ok = workable(p)
    for n in list(st.d["today"]) + list(st.d["agent"]):
        c = p.index["cards"].get(n)
        if c is None or c["list"] not in ok:
            where = c["list"] if c else "Done/archived"
            print(f"dropped #{n} from your list: it's now in {where} on Trello.")
            st.drop(n)
    st.save()
    for n in list(st.d["agent"]):
        hand_off(p, st, n)
        st.save()
    if st.d["agent"]:
        print(f"{len(st.d['agent'])} agent hand-off(s) still queued.")
    while True:
        st.d["today"] = [n for n in st.d["today"] if n in p.index["cards"]]
        if not st.d["today"]:
            print("\nYour list is empty. `tasks triage` for more, or `tasks end` to wrap up.")
            break
        cur = st.d["current"] if st.d["current"] in st.d["today"] else st.d["today"][0]
        res = work_card(p, st, cur)
        st.save()
        if res == "quit":
            break


def work_card(p, st, n):
    c = p.index["cards"][n]
    if c["list"] not in (p.cfg["start"], p.cfg["review"]):
        guard(lambda: core.move(p, n, p.cfg["start"], None))
    st.d["started"].setdefault(n, stamp())
    st.d["current"] = n
    st.save()
    show_packet(p, st, n)
    print("(type `help` for commands)")
    while True:
        p.load()
        line = prompt_line(f"#{n} > ")
        if not line:
            continue
        cmd, _, rest = line.partition(" ")
        rest = rest.strip()
        c = p.index["cards"].get(n)
        if cmd in ("q", "quit"):
            return "quit"
        if cmd == "help":
            print_help()
        elif cmd == "show":
            show_packet(p, st, n)
        elif cmd in ("check", "uncheck"):
            guard(lambda: (core.cmd_check if cmd == "check" else core.cmd_uncheck)(Namespace(n=n, items=rest.split() or ["all"])))
        elif cmd == "item" and rest:
            guard(lambda: core.cmd_item(Namespace(n=n, text=rest)))
        elif cmd == "note" and rest:
            guard(lambda: core.cmd_note(Namespace(n=n, text=rest)))
        elif cmd == "comment":
            guard(lambda: comment_flow(p, st, n, text=rest or None))
        elif cmd == "open":
            guard(lambda: core.cmd_open(Namespace(n=n, link=rest or None)))
        elif cmd == "stop":
            if rest:
                st.d["crumbs"][n] = rest
            print("saved. See you next time." if rest else "stopped (no breadcrumb).")
            return "quit"
        elif cmd == "block":
            note = rest or prompt_line("  what's needed? > ")
            who = prompt_line("  from whom? (optional) > ")
            st.d["blocked"][n] = {"note": note, "who": who, "since": stamp()}
            st.d["today"].remove(n)
            st.d["current"] = None
            st.log("blocked", n)
            print("  moved to the blocked bucket (reviewed later with `tasks blocked`).")
            return "next"
        elif cmd == "later":
            st.d["later"][n] = (datetime.date.today() + datetime.timedelta(days=1)).isoformat()
            st.d["today"].remove(n)
            st.d["current"] = None
            return "next"
        elif cmd in ("next", "n"):
            st.d["today"].remove(n)
            st.d["today"].append(n)
            st.d["current"] = None
            return "next"
        elif cmd == "reassign":
            names = rest.split() or prompt_line("  hand it to (names, blank = just take me off it) > ").split()
            guard(lambda: hand_over(p, st, n, names))
            if n not in st.d["today"]:
                return "next"
        elif cmd in ("part", "handoff"):
            names, comment = split_names_and_comment(rest)
            if not names and not comment:
                names = prompt_line("  who continues it? (names, blank = nobody) > ").split()
                comment = prompt_line("  comment (Enter to skip) > ")
            guard(lambda: part_card(p, st, n, names, comment))
            if n not in st.d["today"]:
                return "next"
        elif cmd == "close":
            if ask("  already done? move it straight to Done, no review [y/n] > ", "yn") == "y":
                guard(lambda: close_card(p, st, n, rest))
                if n not in st.d["today"]:
                    return "next"
        elif cmd in ("archive", "dup"):
            dup, reason = None, rest
            if cmd == "dup":
                first, _, reason = rest.partition(" ")
                dup = first.lstrip("#") if first.lstrip("#").isdigit() else None
                if dup is None:
                    print("  usage: dup <card number> [reason]")
                    continue
            if ask("  archive this card on Trello? [y/n] > ", "yn") == "y":
                guard(lambda: archive_card(p, st, n, reason, dup))
                if n not in st.d["today"]:
                    return "next"
        elif cmd == "submit":
            a = parse_submit_args(rest)
            a.n = n
            guard(lambda: submit_cmd(a))
            p.load()
            if p.index["cards"].get(n, {}).get("list") == p.cfg["review"]:
                st.d = State(p.root).d
                return "next"
        else:
            print("  unknown command. `help` lists them.")
        st.save()


def parse_submit_args(rest):
    import shlex
    a = Namespace(message=None, force=False, rec=False, file=[], discord=None, discord_message=None)
    toks = shlex.split(rest) if rest else []
    i = 0
    while i < len(toks):
        t = toks[i]
        if t in ("-m", "--message") and i + 1 < len(toks):
            a.message = toks[i + 1]
            i += 1
        elif t == "--force":
            a.force = True
        elif t == "--rec":
            a.rec = True
        elif t == "--discord":
            nxt = toks[i + 1] if i + 1 < len(toks) else ""
            if nxt in ("reply", "ping", "webhook"):
                a.discord = nxt
                i += 1
            else:
                a.discord = "reply"
        elif t == "--file" and i + 1 < len(toks):
            a.file.append(toks[i + 1])
            i += 1
        elif t in ("--discord-message", "--dm") and i + 1 < len(toks):
            a.discord_message = toks[i + 1]
            i += 1
        else:
            a.message = (a.message + " " if a.message else "") + t
        i += 1
    return a


def style_packet(text):
    """Color a wrapped packet: headings, labels, checklist boxes, links; the card context stays plain."""
    out, sec, cont = [], "", None
    for line in text.split("\n"):
        if line.startswith("# "):
            out.append(paint(line, "bold", "cyan"))
            cont = None
            continue
        if line.startswith("## "):
            sec = line[3:]
            out.append(paint(line, "bold", "blue"))
            cont = None
            continue
        m = re.match(r"^(- )(List|Card|Labels|Members):(.*)$", line)
        if m:
            out.append(paint(m.group(1) + m.group(2) + ":", "gray") + m.group(3))
            continue
        m = re.match(r"^(- )\[( |x)\] (\d+\.) (.*)$", line)
        if m:
            done = m.group(2) == "x"
            cont = "gray" if done else None
            out.append(m.group(1) + paint(f"[{m.group(2)}]", "green" if done else "yellow") + " " + paint(m.group(3), "gray") + " " + (paint(m.group(4), "gray") if done else m.group(4)))
            continue
        if sec.startswith("Requirements") and line.startswith(" ") and line.strip():
            out.append(paint(line, cont) if cont else line)
            continue
        if sec.startswith("Links"):
            m = re.match(r"^(\d+\.) (.*)$", line)
            if m:
                out.append(paint(m.group(1), "magenta") + " " + m.group(2))
                continue
            if re.match(r"^\s*(discord://|https?://)", line):
                out.append(paint(line, "cyan"))
                continue
        if sec.startswith("Notes"):
            m = re.match(r"^(- )(\d{4}-\d{2}-\d{2}) ([^:]+):(.*)$", line)
            if m:
                out.append(m.group(1) + paint(m.group(2), "gray") + " " + paint(m.group(3), "bold", "cyan") + ":" + m.group(4))
                continue
        if sec.startswith("Done when") and line.strip():
            out.append(paint(line, "gray"))
            continue
        if line.startswith("_") and line.endswith("_"):
            out.append(paint(line, "gray"))
            continue
        out.append(line)
    return "\n".join(out)


def show_packet(p, st, n):
    c = p.index["cards"][n]
    body = (p.out / c["path"]).read_text(encoding="utf-8")
    body = re.sub(r"\*\*Discord\*\*\n(?:- \[[^\n]*\n?)+", "", body)
    body = re.sub(r"\n{3,}", "\n\n", body)
    print("\n" + style_packet(wrap_text(body)))
    crumb = st.d["crumbs"].get(n)
    started = st.d["started"].get(n)
    if started:
        print(paint(f"(started {ago(started)})", "gray"))
    if crumb:
        print(wrap_line(paint(f"Last time you left yourself: {crumb}", "magenta")))


# ---------------------------------------------------------------- comments with attachments
def read_multiline(prompt):
    first = prompt_line(prompt)
    if not first:
        return ""
    lines = [first]
    while True:
        more = prompt_line("  ... ")
        if not more:
            break
        lines.append(more)
    return "\n".join(lines)


def parse_paths(line):
    return [Path(quoted or bare) for quoted, bare in re.findall(r'"([^"]+)"|(\S+)', line)]


def file_dialog(p):
    initial = p.cfg.get("captures") or ""
    script = (
        "Add-Type -AssemblyName System.Windows.Forms; "
        "$f = New-Object System.Windows.Forms.Form; $f.TopMost = $true; "
        "$d = New-Object System.Windows.Forms.OpenFileDialog; $d.Multiselect = $true; $d.Title = 'Attach to the card'; "
        + (f"$d.InitialDirectory = '{initial.replace(chr(39), chr(39) * 2)}'; " if initial and Path(initial).exists() else "")
        + "if ($d.ShowDialog($f) -eq 'OK') { $d.FileNames -join [Environment]::NewLine }"
    )
    r = subprocess.run(["powershell", "-NoProfile", "-STA", "-Command", script], capture_output=True, text=True, encoding="utf-8")
    return [Path(x.strip()) for x in r.stdout.splitlines() if x.strip()]


def choose_attachments(p, st, n):
    ch = ask("  attach files?  [p]ick with a file window  [r]ecent captures  [t]ype or paste a path  [n]o (Enter) > ", "prtn", default="n")
    if ch == "p":
        print("  opening a file window (it may appear behind other windows)...")
        files = file_dialog(p)
    elif ch == "r":
        files = pick_files(p, st, n)
    elif ch == "t":
        files = parse_paths(prompt_line("  path(s): drag files here or paste, quotes are fine > "))
    else:
        return []
    good = [f for f in files if f.is_file()]
    for f in files:
        if f not in good:
            print(f"  skipped {f} (not a file)")
    return good


def comment_flow(p, st, n, text=None, files=None):
    """Comment on a card as you (your Trello token), optionally attaching files to the card."""
    c = p.card(n)
    if text is None:
        text = read_multiline("  comment (finish with an empty line; Enter alone cancels) > ")
        if not text:
            print("  cancelled")
            return False
    if files is None:
        files = choose_attachments(p, st, n)
    files = shrink_files(files)
    hosted = [info for info in (attach_to_trello(c["id"], f) for f in files) if info]
    body = text + (f"\n\n(attached: {', '.join(f.name for f in files)})" if files else "")
    for l in hosted:
        body += f"\n{l['name']}: {l['url']} (temporary link, valid until {l['expires']}; if it is broken, it expired. Ask Riese to re-send)"
    core.tr("comments", "add", "--card", c["id"], "--text", body)
    core.refresh(p, c["id"])
    core.ok(f"#{n}: comment posted" + (f" with {len(files)} attachment(s)" if files else ""))
    return True


def cmd_comment(a):
    p, st = load()
    n = str(a.n)
    files = [Path(f) for f in a.file]
    if a.rec:
        files += pick_files(p, st, n)
    if a.pick:
        files += file_dialog(p)
    text = " ".join(a.text).strip() or None
    comment_flow(p, st, n, text, files if (text or files) else None)


# ---------------------------------------------------------------- submit with recordings / Discord
def multipart(fields, files):
    boundary = uuid.uuid4().hex
    parts = []
    for k, v in fields.items():
        parts.append(f'--{boundary}\r\nContent-Disposition: form-data; name="{k}"\r\n\r\n{v}\r\n'.encode("utf-8"))
    for k, path in files:
        ctype = mimetypes.guess_type(path.name)[0] or "application/octet-stream"
        head = f'--{boundary}\r\nContent-Disposition: form-data; name="{k}"; filename="{path.name}"\r\nContent-Type: {ctype}\r\n\r\n'
        parts.append(head.encode("utf-8") + path.read_bytes() + b"\r\n")
    parts.append(f"--{boundary}--\r\n".encode())
    return b"".join(parts), f"multipart/form-data; boundary={boundary}"


def find_captures(p, st, n):
    base = p.cfg.get("captures")
    if not base:
        core.die('set "captures" (your ShareX folder) in .tasks.json first')
    base = Path(base)
    started = st.d["started"].get(str(n))
    since = parse(started) if started else now() - datetime.timedelta(hours=24)
    with core.busy("Looking for your captures"):
        files = [f for f in base.rglob("*") if f.is_file() and f.suffix.lower() in CAPTURE_EXT and f.stat().st_mtime >= since.timestamp()]
        files.sort(key=lambda f: f.stat().st_mtime, reverse=True)
    return files[:30], since


def thumbnail(path):
    chafa = shutil.which("chafa")
    if not chafa:
        return
    src, tmp = path, None
    if path.suffix.lower() in {".mp4", ".mkv", ".webm", ".mov", ".avi"}:
        ff = shutil.which("ffmpeg")
        if not ff:
            return
        tmp = Path(tempfile.gettempdir()) / f"tasks-thumb-{uuid.uuid4().hex}.png"
        with core.busy("Making a thumbnail"):
            subprocess.run([ff, "-y", "-loglevel", "error", "-ss", "1", "-i", str(path), "-frames:v", "1", str(tmp)], capture_output=True)
        src = tmp
    if src.exists():
        subprocess.run([chafa, "--size", "60x16", str(src)])
    if tmp:
        tmp.unlink(missing_ok=True)


def pick_files(p, st, n):
    files, since = find_captures(p, st, n)
    if not files:
        print(f"  no captures since {since:%Y-%m-%d %H:%M} in {p.cfg['captures']}")
        return []
    print(f"  captures since you started #{n} ({since:%H:%M}), newest first:")
    for i, f in enumerate(files, 1):
        mb = f.stat().st_size / 1048576
        age = ago(datetime.datetime.fromtimestamp(f.stat().st_mtime).strftime(ISO))
        print(f"  {i:>2}. {f.name}  {mb:.1f} MB  {age}")
    while True:
        s = prompt_line("  attach which? numbers like '1 3', p<N> to preview, t<N> thumbnail, a=all, Enter=none > ").lower()
        if not s:
            return []
        if s == "a":
            return files
        if s[0] in "pt" and s[1:].isdigit() and 1 <= int(s[1:]) <= len(files):
            f = files[int(s[1:]) - 1]
            if s[0] == "p":
                try:
                    os.startfile(str(f))
                except (AttributeError, OSError):
                    print("  could not open it")
            else:
                thumbnail(f)
            continue
        try:
            picks = [int(x) for x in s.split()]
            if all(1 <= x <= len(files) for x in picks):
                return [files[x - 1] for x in picks]
        except ValueError:
            pass
        print("  not understood")


def big_limit():
    return int(os.environ.get("TASKS_BIG_FILE_BYTES", TRELLO_FILE_LIMIT))


VIDEO_EXT = {".mp4", ".mov", ".mkv", ".webm", ".avi", ".gif", ".m4v", ".flv", ".wmv"}


def find_tool(name):
    hit = shutil.which(name)
    if hit:
        return hit
    base = Path(os.environ.get("LOCALAPPDATA", "")) / "Microsoft" / "WinGet" / "Packages"
    for f in base.glob(f"Gyan.FFmpeg*/**/{name}.exe") if base.exists() else []:
        return str(f)
    return None


def probe(ffprobe, path, *args):
    r = subprocess.run([ffprobe, "-v", "error", *args, "-of", "csv=p=0", str(path)], capture_output=True, text=True, timeout=60)
    return r.stdout.strip()


def shrink(path):
    """Re-encode a too-big video/GIF to an mp4 under the 10 MB limit. Returns the new path, or the original path if it cannot or need not be shrunk."""
    path = Path(path)
    limit = big_limit()
    if path.stat().st_size <= limit or path.suffix.lower() not in VIDEO_EXT:
        return path
    ffmpeg, ffprobe = find_tool("ffmpeg"), find_tool("ffprobe")
    if not ffmpeg or not ffprobe:
        print(f"  {path.name} is over {limit // 1048576} MB and ffmpeg was not found, so it cannot be compressed")
        return path
    out_dir = Path(tempfile.gettempdir()) / "tasks-compressed"
    out_dir.mkdir(exist_ok=True)
    out = out_dir / f"{path.stem}-{path.suffix.lstrip('.').lower()}-compressed.mp4"
    if out.exists() and out.stat().st_mtime >= path.stat().st_mtime and out.stat().st_size <= limit:
        print(f"  using the compressed copy of {path.name} ({out.stat().st_size / 1048576:.1f} MB)")
        return out
    try:
        dur = float(probe(ffprobe, path, "-show_entries", "format=duration") or 0)
    except ValueError:
        dur = 0
    if dur <= 0:
        print(f"  could not read the length of {path.name}, so it is not compressed")
        return path
    audio = bool(probe(ffprobe, path, "-select_streams", "a", "-show_entries", "stream=index")) and path.suffix.lower() != ".gif"
    height = int(probe(ffprobe, path, "-select_streams", "v:0", "-show_entries", "stream=height").split(",")[0] or 1080)
    abits = 96_000 if audio else 0
    vbits = (limit * 0.90 * 8) / dur - abits
    for attempt in range(4):
        if vbits < 120_000:
            print(f"  {path.name} is {dur:.0f}s long: too long to fit under {limit // 1048576} MB at a watchable quality")
            return path
        cap = 1080 if vbits >= 2_500_000 else 720 if vbits >= 1_200_000 else 540 if vbits >= 600_000 else 360
        h = min(cap, height)
        cmd = [ffmpeg, "-y", "-v", "error", "-i", str(path), "-vf", f"scale=-2:{h},format=yuv420p", "-c:v", "libx264", "-preset", "medium",
               "-b:v", str(int(vbits)), "-maxrate", str(int(vbits * 1.25)), "-bufsize", str(int(vbits * 2)), "-movflags", "+faststart"]
        cmd += ["-c:a", "aac", "-b:a", "96k"] if audio else ["-an"]
        cmd.append(str(out))
        try:
            with core.busy(f"Compressing {path.name} ({path.stat().st_size / 1048576:.0f} MB, {dur:.0f}s) to {h}p"):
                r = subprocess.run(cmd, capture_output=True, text=True, timeout=1800)
        except subprocess.TimeoutExpired:
            print("  compression took too long, giving up")
            return path
        if r.returncode != 0 or not out.exists():
            print(f"  ffmpeg failed: {(r.stderr or '').strip()[-200:]}")
            return path
        if out.stat().st_size <= limit:
            print(f"  compressed {path.name}: {path.stat().st_size / 1048576:.0f} MB -> {out.stat().st_size / 1048576:.1f} MB ({h}p). The original is untouched.")
            return out
        vbits *= 0.8
    print(f"  could not get {path.name} under {limit // 1048576} MB")
    return path


def shrink_files(files):
    return [shrink(f) for f in files]


def upload_settings():
    cfg = core.Project().cfg.get("upload")
    if not isinstance(cfg, dict) and not os.environ.get("TASKS_UPLOAD_URL"):
        return None
    cfg = cfg if isinstance(cfg, dict) else {}
    return {"time": cfg.get("time", "72h"), "url": os.environ.get("TASKS_UPLOAD_URL") or "https://litterbox.catbox.moe/resources/internals/api.php"}


def hosted_link(path):
    """Upload a big file to Litterbox (anyone with the link can open it; it expires) and return {name, url, expires}, or None."""
    cfg = upload_settings()
    if not cfg:
        return None
    size = path.stat().st_size
    if size > 900 * 1024 * 1024:
        print(f"  {path.name} is over Litterbox's 1 GB limit, so it is not uploaded")
        return None
    st = State(core.find_root())
    key = f"{path.resolve()}|{size}|{int(path.stat().st_mtime)}"
    hit = st.d.setdefault("uploads", {}).get(key)
    if hit and hit["expires"] > (datetime.datetime.now(datetime.timezone.utc).replace(tzinfo=None) + datetime.timedelta(hours=1)).strftime(ISO):
        return {"name": path.name, "url": hit["url"], "expires": hit["label"]}
    print(f"  {path.name} is {size / 1048576:.0f} MB, over the 10 MB limit: uploading it to Litterbox (public link, expires in {cfg['time']}).")
    body, ctype = multipart({"reqtype": "fileupload", "time": cfg["time"]}, [("fileToUpload", path)])
    req = urllib.request.Request(cfg["url"], data=body, method="POST", headers={"Content-Type": ctype, "User-Agent": "tasks/1.0"})
    try:
        with core.busy(f"Uploading {path.name} to Litterbox ({size / 1048576:.0f} MB)"):
            resp = urllib.request.urlopen(req, timeout=900).read().decode("utf-8", "replace").strip()
    except (urllib.error.URLError, OSError) as e:
        print(f"  upload failed: {e}")
        return None
    if not resp.startswith("http"):
        print(f"  Litterbox answered: {resp[:150]}")
        return None
    hours = {"1h": 1, "12h": 12, "24h": 24, "72h": 72}.get(cfg["time"], 72)
    exp = datetime.datetime.now(datetime.timezone.utc).replace(tzinfo=None) + datetime.timedelta(hours=hours)
    label = exp.replace(tzinfo=datetime.timezone.utc).astimezone().strftime("%a %d %b %H:%M")
    st.d["uploads"][key] = {"url": resp, "expires": exp.strftime(ISO), "label": label}
    st.save()
    return {"name": path.name, "url": resp, "expires": label}


def attach_to_trello(card_id, path):
    """Attach a file to a card. Files over 10 MB are hosted on Litterbox and attached as a link. Returns the link info for hosted files, else None."""
    if not core.creds():
        print(f"  skipped {path.name}: TRELLO_API_KEY / TRELLO_TOKEN are needed to attach files")
        return None
    if path.stat().st_size > big_limit():
        info = hosted_link(path)
        if info:
            core.rest(f"/cards/{card_id}/attachments", "POST", url=info["url"], name=f"{path.name} (temporary link, expires {info['expires']}, broken after that)")
            print(f"  attached a link to {path.name} (expires {info['expires']})")
            return info
        url = prompt_line(f"  {path.name} is over Trello's 10 MB free limit. Paste a link to attach instead (Enter to skip) > ")
        if url:
            core.rest(f"/cards/{card_id}/attachments", "POST", url=url, name=path.name)
            print("  link attached")
        return None
    body, ctype = multipart({"name": path.name}, [("file", path)])
    key, token = core.creds()
    req = urllib.request.Request(f"https://api.trello.com/1/cards/{card_id}/attachments?key={key}&token={token}", data=body, method="POST", headers={"Content-Type": ctype})
    try:
        with core.busy(f"Uploading {path.name} to Trello"):
            urllib.request.urlopen(req, timeout=120).read()
        print(f"  attached {path.name}")
    except urllib.error.HTTPError as e:
        print(f"  attach failed ({e.code})")
    return None


def discord_post(content, files=()):
    url = os.environ.get("TASKS_DISCORD_WEBHOOK")
    if not url:
        core.die("set TASKS_DISCORD_WEBHOOK (user environment variable) to post to Discord")
    send, skipped = [], []
    total = 0
    for f in files:
        if total + f.stat().st_size <= DISCORD_FILE_LIMIT:
            send.append(f)
            total += f.stat().st_size
        else:
            skipped.append(f.name)
    if skipped:
        content += "\n(not uploaded, too large: " + ", ".join(skipped) + ")"
    payload = {"content": content[:1900], "username": "tasks", "allowed_mentions": {"parse": []}}
    body, ctype = multipart({"payload_json": json.dumps(payload)}, [(f"files[{i}]", f) for i, f in enumerate(send)])
    req = urllib.request.Request(url + ("&" if "?" in url else "?") + "wait=true", data=body, method="POST", headers={"Content-Type": ctype, "User-Agent": "tasks/1.0"})
    try:
        with core.busy("Posting to Discord"):
            urllib.request.urlopen(req, timeout=120).read()
    except urllib.error.HTTPError as e:
        core.die(f"Discord rejected the post ({e.code})")
    print("  posted to Discord")


def review_prompts(p, st, n, c, force=False):
    """Ask what goes with a review: message, files/recordings, Discord notice. Returns fields to merge into the submit arguments."""
    if not force:
        with core.busy(f"Checking #{n}'s requirements"):
            open_items = [i for i in core.flatten(core.tr("checklists", "list", "--card", c["id"])) if not i["done"]]
        if open_items:
            print(f"#{n} has {len(open_items)} unticked requirement(s):")
            for i in open_items:
                print(f"  - {i['text']}")
            core.die("tick them with `tasks check`, or use `submit --force`", 2)
    print(core.paint(f"Sending #{n} to {p.cfg['review']}", "bold", "cyan"))
    message = prompt_line("  message (goes on the card, and in the Discord reply if you send one; Enter to skip) > ")
    files = choose_attachments(p, st, n)
    has_origin = bool(origins(p, c))
    mode = ask("  tell them on Discord?  [r]eply  [p]ing (reply + @mention)  [w]ebhook  [n]o > ", "rpwn", default="r" if has_origin else "n")
    discord, dmsg = None, None
    if mode != "n":
        discord = {"r": "reply", "p": "ping", "w": "webhook"}[mode]
        dmsg = prompt_line("  message for Discord, e.g. where to test it (Enter = " + ("same as above" if message else "none") + ") > ") or None
    return {"message": message or None, "file": [str(f) for f in files], "discord": discord, "discord_message": dmsg}


def submit_cmd(a):
    p, st = load()
    n = str(a.n)
    c = p.card(n)
    if interactive() and not (a.message or a.file or a.rec or a.discord or getattr(a, "discord_message", None)):
        for k, v in review_prompts(p, st, n, c, getattr(a, "force", False)).items():
            setattr(a, k, v)
    core.move(p, n, p.cfg["review"], a.message, getattr(a, "force", False), True, True)
    files = []
    if a.rec:
        files += pick_files(p, st, n)
    files += [Path(f) for f in (a.file or [])]
    files = shrink_files(files)
    links = [info for info in (attach_to_trello(c["id"], f) for f in files) if info]
    mode = None if not a.discord else ("reply" if a.discord is True else a.discord)
    st = State(p.root)
    if mode:
        try:
            notify(p, st, n, c, mode, getattr(a, "discord_message", None) or a.message, files, links)
        except SystemExit:
            print("  the card is in review, but the Discord notice failed. Retry with `tasks notify %s` (add --webhook for the webhook)." % n)
    st.drop(n)
    st.log("submit", n)
    st.save()


def started_hook(n):
    st = State(core.find_root())
    st.d["started"].setdefault(str(n), stamp())
    st.save()


# ---------------------------------------------------------------- closing the loop on Discord
def dfiles_db():
    home = Path(os.environ.get("DFILES_HOME") or Path(os.environ.get("LOCALAPPDATA") or Path.home()) / "opb" / "discord-files")
    db = home / "index.db"
    return sqlite3.connect(f"file:{db}?mode=ro", uri=True) if db.exists() else None


def origins(p, c):
    """Discord messages linked on the card that someone else wrote, newest first."""
    db = dfiles_db()
    me_id = p.cfg.get("discord_me", "1172075433878097930")
    out, seen = [], set()
    for l in c.get("links", []):
        m = re.match(r"discord://-/channels/(\d+)/(\d+)/(\d+)", l["url"])
        if not m or m.group(3) in seen:
            continue
        g, ch, mid = m.groups()
        seen.add(mid)
        row = db.execute("SELECT author_id, author, ts, content FROM messages WHERE id=?", (mid,)).fetchone() if db else None
        if row and row[0] == me_id:
            continue
        out.append({"guild": g, "channel": ch, "message": mid, "author_id": row[0] if row else None,
                    "author": row[1] if row else "?", "ts": row[2] if row else "", "text": row[3] if row else ""})
    out.sort(key=lambda o: o["ts"], reverse=True)
    return out


def discord_api():
    return os.environ.get("TASKS_DISCORD_API", "https://discord.com/api/v10")


def notify_reply(p, st, n, c, mode, message, files, links=()):
    """Reply (mode 'reply', the author is notified by the reply) or reply plus an explicit @mention (mode 'ping') as the bot."""
    cands = origins(p, c)
    if not cands:
        core.die("no Discord origin found: the card links no message written by someone else. Use --discord webhook instead")
    pick = cands[0]
    if len(cands) > 1 and interactive():
        print("  this card came from several messages:")
        for i, o in enumerate(cands, 1):
            when = ago(o["ts"]) if o["ts"] else ""
            print(wrap_line(f"  {i}. {o['author']} {when}: {textwrap.shorten(o['text'].replace(chr(10), ' '), 90, placeholder='...')}", ))
        s = prompt_line("  reply to which? number, Enter = 1 > ")
        if s.isdigit() and 1 <= int(s) <= len(cands):
            pick = cands[int(s) - 1]
    token = os.environ.get("TASKS_DISCORD_BOT_TOKEN") or core.die("set TASKS_DISCORD_BOT_TOKEN (the bot token) to reply on Discord")
    text = f"\u2705 **#{n} {c['name']}** is ready for review.\n" + (message + "\n" if message else "") + c["url"]
    for l in links:
        text += f"\n{l['name']}: {l['url']} (temporary link, valid until {l['expires']}; if it is broken, it expired. Ask Riese to re-send)"
    payload = {
        "content": text[:1900],
        "message_reference": {"message_id": pick["message"], "channel_id": pick["channel"], "guild_id": pick["guild"], "fail_if_not_exists": False},
        "allowed_mentions": {"parse": [], "replied_user": True},
    }
    if mode == "ping" and pick["author_id"]:
        payload["content"] = f"<@{pick['author_id']}> " + payload["content"]
        payload["allowed_mentions"] = {"parse": [], "users": [pick["author_id"]], "replied_user": False}
    send, skipped, total = [], [], 0
    for f in files:
        if total + f.stat().st_size <= DISCORD_FILE_LIMIT:
            send.append(f)
            total += f.stat().st_size
        else:
            skipped.append(f.name)
    if skipped:
        payload["content"] += "\n(not uploaded, too large: " + ", ".join(skipped) + ")"
    if send:
        body, ctype = multipart({"payload_json": json.dumps(payload)}, [(f"files[{i}]", f) for i, f in enumerate(send)])
    else:
        body, ctype = json.dumps(payload).encode("utf-8"), "application/json"
    req = urllib.request.Request(f"{discord_api()}/channels/{pick['channel']}/messages", data=body, method="POST",
                                 headers={"Authorization": f"Bot {token}", "Content-Type": ctype, "User-Agent": "DiscordBot (https://github.com/tasks, 1.0)"})
    try:
        with core.busy(f"Replying to {pick['author']} on Discord"):
            resp = json.load(urllib.request.urlopen(req, timeout=120))
    except urllib.error.HTTPError as e:
        if e.code == 403:
            core.die("the bot can't send there. Give its role Send Messages (and Send Messages in Threads), or use --discord webhook")
        core.die(f"Discord rejected the reply ({e.code})")
    link = f"discord://-/channels/{pick['guild']}/{resp.get('channel_id', pick['channel'])}/{resp['id']}"
    guard(lambda: core.tr("comments", "add", "--card", c["id"], "--text", f"Told {pick['author']} on Discord ({'reply + ping' if mode == 'ping' else 'reply'}): {link.replace('discord://-/', 'https://discord.com/')}"))
    st.d.setdefault("loops", {})[n] = {"message": resp["id"], "channel": pick["channel"], "guild": pick["guild"], "origin": pick["message"],
                                       "requester": pick["author_id"], "requester_name": pick["author"], "at": stamp()}
    core.ok(f"replied to {pick['author']} on Discord" + (" with a ping" if mode == "ping" else ""))


def notify(p, st, n, c, mode, message, files, links=()):
    links = list(links)
    hosted = {l["name"] for l in links}
    files = [f for f in files if f.name not in hosted]
    if mode == "webhook":
        lines = [f"**#{n} {c['name']}** is ready for review", message or "", c["url"]] + [f"{l['name']}: {l['url']} (temporary link, valid until {l['expires']}; if it is broken, it expired. Ask Riese to re-send)" for l in links]
        discord_post("\n".join(x for x in lines if x), files)
    else:
        notify_reply(p, st, n, c, mode, message, files, links)


def cmd_notify(a):
    p, st = load()
    n = str(a.n)
    mode = "webhook" if a.webhook else ("ping" if a.ping else "reply")
    small, links = [], []
    for f in shrink_files(Path(x) for x in a.file):
        if f.stat().st_size > big_limit():
            info = hosted_link(f)
            if info:
                links.append(info)
                continue
        small.append(f)
    st = State(p.root)
    notify(p, st, n, p.card(n), mode, a.message, small, links)
    st.save()


# ---------------------------------------------------------------- handing cards off / closing duplicates
def split_names_and_comment(rest):
    import shlex

    toks = shlex.split(rest) if rest else []
    if "-m" in toks:
        i = toks.index("-m")
        return toks[:i], " ".join(toks[i + 1:])
    return toks, ""


def hand_over(p, st, n, names):
    """This isn't my card: give it to others, or just take me off it."""
    members = board_members(p)
    persons = [person(p, x, members) for x in names]
    for note in assign_card(p, n, persons, replace=True):
        print("  " + note)
    if get_me(p) not in [x["name"] for x in persons]:
        st.drop(n)
    core.ok(f"#{n}: " + (f"handed to {', '.join(x['name'] for x in persons)}" if persons else "you're off this card"))


def part_card(p, st, n, names, comment):
    """I've done my part: take me off the card, add whoever continues it, leave a note."""
    c = p.card(n)
    me = get_me(p)
    members = board_members(p)
    wanted = list(dict.fromkeys([a for a in assignees(p, c) if a != me] + [canon(p, x) for x in names]))
    for note in assign_card(p, n, [person(p, x, members) for x in wanted], replace=True):
        print("  " + note)
    text = f"{me} finished their part" + (f": {comment}" if comment else ".") + (f" Continuing: {', '.join(wanted)}." if wanted else "")
    core.tr("comments", "add", "--card", c["id"], "--text", text)
    st.drop(n)
    core.ok(f"#{n}: your part is done" + (f"; the card is with {', '.join(wanted)}" if wanted else "; nobody is assigned now"))


def close_card(p, st, n, reason):
    """Already done: straight to Done, no review and no Discord notice."""
    core.move(p, n, p.cfg["done"], reason or "Closed: already done, no review needed.", complete=True)
    st.drop(n)
    st.d.get("loops", {}).pop(n, None)


def archive_card(p, st, n, reason, dup_of=None):
    """Shouldn't exist (duplicate or not relevant): leave a note and archive it."""
    c = p.card(n)
    text = (f"Archived: duplicate of #{dup_of}." if dup_of else "Archived: this card shouldn't exist.") + (f" {reason}" if reason else "")
    core.tr("comments", "add", "--card", c["id"], "--text", text)
    core.tr("cards", "archive", "--card", c["id"])
    core.refresh(p, c["id"])
    st.drop(n)
    st.d.get("loops", {}).pop(n, None)
    core.ok(f"#{n}: archived" + (f" (duplicate of #{dup_of})" if dup_of else ""))


def cmd_part(a):
    p, st = load()
    part_card(p, st, str(a.n), list(a.names), a.message or "")
    st.save()


def cmd_archive(a):
    p, st = load()
    archive_card(p, st, str(a.n), a.message or "", str(a.dup).lstrip("#") if a.dup else None)
    st.save()


# ---------------------------------------------------------------- blocked review
def ensure_blocked_label(p):
    labels = core.tr("labels", "list", "--board", p.cfg["board"])
    for l in labels:
        if l["name"] == "Blocked":
            return l["id"]
    return core.tr("labels", "create", "--board", p.cfg["board"], "--name", "Blocked", "--color", "red")["id"]


def cmd_blocked(a):
    p, st = load()
    review_blocked(p, st)


def review_blocked(p, st):
    items = st.d["blocked"]
    if not items:
        print("Nothing in the blocked bucket.")
        st.d["blocked_cleared"] = stamp()
        st.save()
        offer_messages(p, st)
        return
    for n in list(items):
        info = items[n]
        if n not in p.index["cards"]:
            st.drop(n)
            continue
        c = p.index["cards"][n]
        print("\n" + rule())
        print(title_line(f"#{n}  ", c["name"]))
        print()
        print(wrap_line(paint(f"blocked {ago(info['since'])}: {info['note'] or '(no note yet)'}", "red")))
        if info.get("who"):
            print(wrap_line(paint(f"waiting on: {info['who']}", "yellow")))
        while True:
            ch = ask("[e]dit note  [w]ho  [r]ecord on Trello  [u]nblock  [o]pen links  [s]kip  [q]uit > ", "ewruosq")
            if ch == "e":
                info["note"] = prompt_line("  note > ") or info["note"]
            elif ch == "w":
                info["who"] = prompt_line("  waiting on > ")
            elif ch == "o":
                guard(lambda: core.cmd_open(Namespace(n=n, link=None)))
            elif ch == "r":
                label = ensure_blocked_label(p)
                core.tr("labels", "add", "--card", c["id"], "--label", label)
                text = f"Blocked: {info['note']}" + (f" Waiting on: {info['who']}." if info.get("who") else "")
                core.tr("comments", "add", "--card", c["id"], "--text", text)
                st.d["waiting"][n] = {**info, "recorded": stamp()}
                del items[n]
                st.log("blocked-recorded", n)
                core.refresh(p, c["id"])
                print("  recorded on the card (Blocked label + comment)")
                break
            elif ch == "u":
                st.d["today"].append(n)
                st.d["waiting"].pop(n, None)
                del items[n]
                st.log("unblocked", n)
                break
            else:
                break
            st.save()
        st.save()
        if ch == "q":
            break
    if not items:
        st.d["blocked_cleared"] = stamp()
        print("\nBlocked bucket cleared.")
    st.save()
    offer_messages(p, st)


def offer_messages(p, st):
    by_who = {}
    for n, w in st.d["waiting"].items():
        if w.get("who") and not w.get("messaged"):
            by_who.setdefault(w["who"], []).append(n)
    for who, ns in by_who.items():
        lines = [f"Hey {who}, quick batch of things I'm blocked on:"]
        for n in ns:
            c = p.index["cards"].get(n, {"name": "?"})
            lines.append(f"- #{n} {c['name'][:70]}: {st.d['waiting'][n]['note'] or 'need info'}")
        msg = "\n".join(lines)
        print(f"\nDraft for {who} ({len(ns)} item(s)):\n{msg}")
        ch = ask("[c]opy to clipboard  [w]ebhook post to the tasks channel  [n]othing (default) > ", "cwn")
        if ch == "c":
            print("  copied" if copy_to_clipboard(msg) else "  clipboard unavailable")
        elif ch == "w":
            guard(lambda: discord_post(msg))
        if ch in "cw":
            for n in ns:
                st.d["waiting"][n]["messaged"] = stamp()
    st.save()


def cmd_assign(a):
    p, st = load()
    names = give_names(p, a.names)
    for note in assign_card(p, a.n, names, replace=False):
        print(note)
    print(f"#{a.n} assigned to: " + ", ".join(assignees(p, p.card(a.n))))


def give_names(p, names):
    members = board_members(p)
    return [person(p, x, members) for x in names]


def cmd_give(a):
    p, st = load()
    names = give_names(p, a.names)
    for note in assign_card(p, a.n, names, replace=True):
        print(note)
    now_names = assignees(p, p.card(a.n))
    print(f"#{a.n} assigned to: " + (", ".join(now_names) or "nobody"))
    if get_me(p) not in now_names:
        st.drop(a.n)
        st.save()


def cmd_people(a):
    p, st = load()
    members = board_members(p)
    me = get_me(p)
    print(f"You are {me}.\n")
    seen = set()
    for r in p.cfg.get("roster", []):
        keys = {norm(r["name"]), *map(norm, r.get("aliases", []))}
        m = next((m for m in members if norm(m["username"]) in keys or norm(m["fullName"]) in keys), None)
        seen.add(m["id"] if m else None)
        print(f"  {r['name']:<8} " + (f"on the board (@{m['username']})" if m else f"NOT on the board yet (assigned via the '{r.get('label')}' label)"))
    for m in members:
        if m["id"] not in seen:
            print(f"  {m['fullName']:<8} on the board (@{m['username']}), not in the roster")


def cmd_unblock(a):
    p, st = load()
    n = str(a.n)
    c = p.card(n)
    labels = core.tr("labels", "list", "--board", p.cfg["board"])
    lab = next((l["id"] for l in labels if l["name"] == "Blocked"), None)
    if lab:
        guard(lambda: core.tr("labels", "remove", "--card", c["id"], "--label", lab))
    core.tr("comments", "add", "--card", c["id"], "--text", "Unblocked.")
    st.d["waiting"].pop(n, None)
    st.d["blocked"].pop(n, None)
    if n not in st.d["today"]:
        st.d["today"].append(n)
    st.save()
    core.refresh(p, c["id"])
    print(f"#{n} unblocked and back on your list")


# ---------------------------------------------------------------- status / now / stop / end / today
def status_line(p, st):
    d = st.d
    cur = d["current"]
    if cur and cur in p.index["cards"]:
        line = f"{paint('Current:', 'bold', 'green')} {paint('#' + cur, 'magenta')} {p.index['cards'][cur]['name']} {paint('(started ' + ago(d['started'].get(cur)) + ')', 'gray')}"
        if cur in d["crumbs"]:
            line += paint(f" | last time: {d['crumbs'][cur]}", "magenta")
        print(wrap_line(line))
    bits = [("today", len(d["today"])), ("agent queue", len(d["agent"])), ("later", len(d["later"])), ("waiting on others", len(d["waiting"]))]
    parts = [paint(f"{k} ", "gray") + paint(str(v), "bold", "cyan") for k, v in bits]
    if d["blocked"]:
        oldest = min(v["since"] for v in d["blocked"].values())
        parts.append(paint(f"BLOCKED TO REVIEW {len(d['blocked'])} (oldest {ago(oldest)}, last cleared {ago(d['blocked_cleared'])})", "bold", "red"))
    if d["handed"]:
        parts.append(paint("with agents ", "gray") + paint(str(len(d["handed"])), "bold", "cyan"))
    print(wrap_line(paint(" | ", "gray").join(parts)))


def cmd_status(a):
    p, st = load()
    status_line(p, st)
    core.show_list(p, None)
    print(f"\n(pulled {p.index['pulled']}; `tasks pull` to refresh)")


def cmd_now(a):
    p, st = load()
    cur = st.d["current"]
    if not cur or cur not in p.index["cards"]:
        print("No current task. `tasks triage` then `tasks feed`.")
        return
    show_packet(p, st, cur)


def cmd_stop(a):
    p, st = load()
    cur = st.d["current"]
    if not cur:
        core.die("no current task")
    if a.text:
        st.d["crumbs"][cur] = a.text
    st.save()
    print(f"#{cur}: breadcrumb saved" if a.text else f"#{cur}: nothing to save")


def cmd_today(a):
    p, st = load()
    for key, title in (("agent", "Agent queue"), ("today", "Today")):
        print("\n" + paint(f"{title} ({len(st.d[key])})", "bold", "cyan"))
        for n in st.d[key]:
            if n in p.index["cards"]:
                print(f"  #{n:<3} {p.index['cards'][n]['name']}")
    if st.d["handed"]:
        print("\n" + paint(f"With agents ({len(st.d['handed'])})", "bold", "cyan"))
        for n, h in st.d["handed"].items():
            print(f"  #{n:<3} {p.index['cards'].get(n, {'name': '?'})['name']}  [{h['agent']}, {ago(h['since'])}]")
    if st.d["waiting"]:
        print("\n" + paint(f"Waiting on others ({len(st.d['waiting'])})", "bold", "cyan"))
        for n, w in st.d["waiting"].items():
            print(f"  #{n:<3} {p.index['cards'].get(n, {'name': '?'})['name']}  [{w.get('who') or '?'}, {ago(w['since'])}]")


def cmd_end(a):
    p, st = load()
    if st.d["blocked"] and not a.force:
        print(f"{len(st.d['blocked'])} blocked item(s) still need review before this session can end (last cleared {ago(st.d['blocked_cleared'])}).")
        print("Run `tasks blocked`.")
        sys.exit(2)
    s = st.d["session"]
    since = s["start"] or "0"
    submitted = [e["n"] for e in st.d["log"] if e["e"] == "submit" and e["t"] >= since]
    print("Session summary")
    print(f"  sent to review: {', '.join('#' + n for n in submitted) or 'none'}")
    cur = st.d["current"]
    if cur and cur in p.index["cards"]:
        print(f"  still in progress: #{cur} {p.index['cards'][cur]['name']}")
        if not a.text and cur not in st.d["crumbs"]:
            print("  tip: `tasks stop -m \"where you left off\"` leaves yourself a breadcrumb")
    if st.d["handed"]:
        print("  with agents: " + ", ".join(f"#{n} ({h['agent']})" for n, h in st.d["handed"].items()))
    print(f"  waiting on others: {len(st.d['waiting'])}, hidden until later: {len(st.d['later'])}")
    if a.text and cur:
        st.d["crumbs"][cur] = a.text
    s["end"] = stamp()
    s["postponed"] = False
    st.save()
    print("Session ended.")


# ---------------------------------------------------------------- registration
def setup(core_mod, add):
    global core
    core = core_mod
    core.HOOKS.update({"gate": gate, "submit": submit_cmd, "started": started_hook, "status": cmd_status})
    sp = add("triage", cmd_triage, "decide per card: do today, agent, assign, later, blocked, send to review, already done, archive")
    sp.add_argument("items", nargs="*", help="person names and/or list names (default: you + unassigned cards in In Progress, To Do)")
    sp.add_argument("--all", action="store_true", help="everyone's cards, not just yours and unassigned")
    sp.add_argument("--new", action="store_true", help="only cards you haven't decided on yet")
    sp = add("assign", cmd_assign, "add assignees: tasks assign 69 Riese Zentus")
    sp.add_argument("n")
    sp.add_argument("names", nargs="+")
    sp = add("give", cmd_give, "reassign (replaces assignees; the card leaves your lists unless you're included)")
    sp.add_argument("n")
    sp.add_argument("names", nargs="+")
    add("people", cmd_people, "who can be assigned, and whether they're on the board yet")
    sp = add("part", cmd_part, "I've done my part: take me off the card, add who continues it (names), leave a note: tasks part 69 Zentus -m \"animation done\"")
    sp.add_argument("n")
    sp.add_argument("names", nargs="*")
    sp.add_argument("-m", "--message")
    sp = add("archive", cmd_archive, "archive a card that shouldn't exist (a note is left first): tasks archive 69 [--dup 68] [-m reason]")
    sp.add_argument("n")
    sp.add_argument("--dup", help="it duplicates this card number")
    sp.add_argument("-m", "--message")
    sp = add("notify", cmd_notify, "tell the requester on Discord: reply under their message (default), --ping to also @mention, --webhook for the channel webhook")
    sp.add_argument("n")
    sp.add_argument("-m", "--message")
    sp.add_argument("--ping", action="store_true", help="reply and also @mention them")
    sp.add_argument("--webhook", action="store_true", help="post through the webhook instead of replying")
    sp.add_argument("--file", action="append", default=[], help="attach this file (repeatable, 10 MB total)")
    sp = add("comment", cmd_comment, "comment on a card as you, with optional attachments: tasks comment 104 \"text\" [--file f] [--pick] [--rec]")
    sp.add_argument("n")
    sp.add_argument("text", nargs="*")
    sp.add_argument("--file", action="append", default=[], help="attach this file (repeatable)")
    sp.add_argument("--pick", action="store_true", help="open a file window to choose attachments")
    sp.add_argument("--rec", action="store_true", help="choose from recent captures (ShareX folder)")
    add("feed", cmd_feed, "work pass: agent hand-offs first, then your list one card at a time")
    add("now", cmd_now, "show the task you're on, with your breadcrumb")
    sp = add("stop", cmd_stop, "leave a breadcrumb on the current task")
    sp.add_argument("-m", "--text", help="where you left off")
    add("blocked", cmd_blocked, "review the blocked bucket and record it on Trello")
    sp = add("unblock", cmd_unblock, "a blocker is resolved: remove the label, put it back on your list")
    sp.add_argument("n")
    add("today", cmd_today, "show your buckets: agent queue, today, with agents, waiting on others")
    add("status", cmd_status, "buckets summary plus the card list")
    sp = add("end", cmd_end, "end the session (refuses while blocked items are unreviewed)")
    sp.add_argument("--force", action="store_true", help="end anyway")
    sp.add_argument("-m", "--text", help="breadcrumb for the current task")
