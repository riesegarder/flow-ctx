"""tasks: pull Trello cards into local Markdown work packets and update them from the terminal.

No AI, no dependencies beyond Python 3 and the `trello` CLI (signed in via `trello auth login`).
Optional: set TRELLO_API_KEY and TRELLO_TOKEN to also get labels and members, and a much faster pull.
Run `tasks -h` for the commands. Config lives in .tasks.json at the project root.
"""
import argparse
import contextlib
import datetime
import json
import os
import re
import shutil
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

TRELLO = os.environ.get("TRELLO_CLI") or shutil.which("trello") or "trello"
CONFIG = ".tasks.json"
DEFAULTS = {
    "board": None,
    "out": "tasks",
    "exclude": ["Done"],
    "start": "In Progress",
    "review": "For Review",
    "done": "Done",
}

HOOKS = {}

if hasattr(sys.stdout, "reconfigure"):
    sys.stdout.reconfigure(encoding="utf-8")
    sys.stderr.reconfigure(encoding="utf-8")


def die(msg, code=1):
    prefix = "\x1b[1;38;5;203mtasks:\x1b[0m" if use_color(sys.stderr) else "tasks:"
    print(f"{prefix} {msg}", file=sys.stderr)
    sys.exit(code)


def dfiles_home():
    """Same lookup as dfiles: nearest .dfiles file (holds the data folder), else DFILES_HOME, else the default."""
    for d in (Path.cwd(), *Path.cwd().parents):
        if (d / ".dfiles").is_file():
            return Path((d / ".dfiles").read_text(encoding="utf-8-sig").strip())
    return Path(os.environ.get("DFILES_HOME") or Path(os.environ.get("LOCALAPPDATA") or Path.home()) / "flow-ctx" / "discord-files")


def archive_config():
    cfg = dfiles_home() / "config.json"
    return json.loads(cfg.read_text(encoding="utf-8-sig")) if cfg.exists() else {}


def discord_guild(p):
    """The Discord server id: "discord_guild" in .tasks.json, else "guild" in the dfiles archive's config.json."""
    g = p.cfg.get("discord_guild") or archive_config().get("guild")
    return g or die(f'no Discord server id: set "guild" in {dfiles_home() / "config.json"} (or "discord_guild" in {CONFIG})')


def discord_me(p):
    """Your Discord user id: "discord_me" in .tasks.json, else "me": {"id"} in the dfiles archive's config.json."""
    m = p.cfg.get("discord_me") or (archive_config().get("me") or {}).get("id")
    return m or die(f'no Discord user id for you: set "me": {{"id": ...}} in {dfiles_home() / "config.json"} (or "discord_me" in {CONFIG})')


def self_command(tool, *args):
    """argv that runs one of this package's tools (dfiles or tasks), frozen exe or from source."""
    if getattr(sys, "frozen", False):
        return [sys.executable, tool, *args]
    return [sys.executable, str(Path(__file__).resolve().parent / "flow_ctx.py"), tool, *args]


def bot_token(why=""):
    """The bot token for this project's archive: config.json's "token_env" names the variable."""
    var = archive_config().get("token_env") or "TASKS_DISCORD_BOT_TOKEN"
    return os.environ.get(var) or die(f"set {var} (the bot token){why}")


# ---------------------------------------------------------------- spinner / status line
_VT = False


def _vt_once():
    global _VT
    if not _VT:
        _VT = True
        try:
            os.system("")  # turns on ANSI escapes in Windows consoles
        except Exception:
            pass


def use_color(stream):
    if os.environ.get("NO_COLOR"):
        return False
    return stream.isatty() or os.environ.get("TASKS_FORCE_COLOR") == "1"


SGR = {"bold": "1", "dim": "2", "red": "38;5;203", "green": "38;5;114", "yellow": "38;5;221", "blue": "38;5;75", "magenta": "38;5;177",
       "cyan": "38;5;117", "orange": "38;5;214", "gray": "38;5;245", "teal": "38;5;73", "white": "97"}


def paint(text, *styles):
    """Color text for the terminal. Plain when output is piped or NO_COLOR is set."""
    if not styles or not text or not use_color(sys.stdout):
        return text
    _vt_once()
    return "\x1b[" + ";".join(SGR[s] for s in styles) + "m" + text + "\x1b[0m"


def ok(msg):
    if use_color(sys.stdout):
        _vt_once()
        print(f"\x1b[38;5;78m\u2713\x1b[0m {msg}")
    else:
        print(msg)


def open_target(target):
    """Open a URL or file with its default app, detached from this terminal.

    A plain os.startfile on discord:// makes the Discord app print its startup logs into the terminal.
    """
    if re.match(r"^[a-zA-Z][\w+.-]*://", target):
        subprocess.Popen(["rundll32.exe", "url.dll,FileProtocolHandler", target], stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                         stderr=subprocess.DEVNULL, creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
        return
    try:
        os.startfile(target)
    except (AttributeError, OSError):
        import webbrowser

        webbrowser.open(target)


class _Busy:
    FRAMES = "\u280b\u2819\u2839\u2838\u283c\u2834\u2826\u2827\u2807\u280f"
    HUES = [51, 45, 39, 75, 111, 147, 183, 219, 213, 207, 171, 135, 99, 63, 33, 38]

    def __init__(self):
        self.lock = threading.Lock()
        self.entries = []
        self.thread = None
        self.ev = None
        self.drawn = False
        force = os.environ.get("TASKS_FORCE_SPINNER") == "1"
        self.on = (sys.stderr.isatty() or force) and not os.environ.get("TASKS_NO_SPINNER")
        self.color = self.on and not os.environ.get("NO_COLOR")

    def push(self, e):
        with self.lock:
            self.entries.append(e)
            if self.on and self.thread is None:
                _vt_once()
                self.ev = threading.Event()
                self.thread = threading.Thread(target=self.loop, args=(self.ev,), daemon=True)
                self.thread.start()

    def pop(self, e):
        with self.lock:
            self.entries.remove(e)
            th, ev = (self.thread, self.ev) if not self.entries else (None, None)
            if th:
                self.thread = None
        if th:
            ev.set()
            th.join()
            if self.drawn:
                sys.stderr.write("\r\x1b[2K\x1b[?25h" if self.color else "\r\x1b[2K")
                sys.stderr.flush()
                self.drawn = False

    def loop(self, ev):
        start, i = time.time(), 0
        while not ev.wait(0.08):
            if time.time() - start < 0.25:
                continue
            with self.lock:
                es = list(self.entries)
            sys.stderr.write(("\x1b[?25l" if self.color else "") + "\r\x1b[2K" + self.compose(es, time.time() - start, i))
            sys.stderr.flush()
            self.drawn = True
            i += 1

    def compose(self, es, elapsed, i):
        tasks = [e for e in es if e["kind"] == "task"]
        steps = [e for e in es if e["kind"] == "step"]
        main = tasks[-1] if tasks else (steps[-1] if steps else None)
        width = max(40, shutil.get_terminal_size((80, 20)).columns - 1)
        text = (main["msg"] if main else "Working")[: width - 24]
        if main and main.get("total"):
            text += f"  {main['done']}/{main['total']}"
        sub = ""
        if tasks and steps and not any(t.get("total") for t in tasks):
            sub = steps[-1]["msg"][:36]
        frame = self.FRAMES[i % len(self.FRAMES)]
        secs = f"{elapsed:.0f}s" if elapsed >= 1.5 else ""
        if not self.color:
            return f"{frame} {text}" + (f" - {sub}" if sub else "") + (f" {secs}" if secs else "")
        hue = self.HUES[(i // 2) % len(self.HUES)]
        line = f"\x1b[38;5;{hue}m{frame}\x1b[0m \x1b[1m{text}\x1b[0m"
        if sub:
            line += f" \x1b[38;5;244m\u00b7 {sub}\x1b[0m"
        if secs:
            line += f" \x1b[38;5;240m{secs}\x1b[0m"
        return line


_busy = _Busy()


@contextlib.contextmanager
def busy(msg, kind="task", total=None):
    e = {"msg": msg, "kind": kind, "total": total, "done": 0}
    _busy.push(e)
    try:
        yield e
    finally:
        _busy.pop(e)


STEPS = {
    ("cards", "list"): "Fetching cards",
    ("cards", "get"): "Reading the card",
    ("cards", "move"): "Moving the card",
    ("cards", "create"): "Creating the card",
    ("cards", "archive"): "Archiving the card",
    ("cards", "delete"): "Deleting the card",
    ("cards", "update"): "Updating the card",
    ("lists", "list"): "Fetching lists",
    ("lists", "update"): "Updating the list",
    ("labels", "list"): "Looking up labels",
    ("labels", "add"): "Adding a label",
    ("labels", "remove"): "Removing a label",
    ("labels", "create"): "Creating a label",
    ("members", "list"): "Looking up board members",
    ("members", "add"): "Adding an assignee",
    ("members", "remove"): "Removing an assignee",
    ("checklists", "list"): "Reading the checklist",
    ("checklists", "create"): "Creating a checklist",
    ("checklists", "items"): "Updating the checklist",
    ("comments", "add"): "Posting a comment",
    ("comments", "list"): "Reading comments",
    ("boards", "get"): "Finding the board",
    ("auth", "status"): "Checking your Trello login",
}


def step_for(args):
    return STEPS.get(tuple(args[:2]), "Talking to Trello") + "\u2026"


def rest_step(path, method):
    if method != "GET":
        return ("Uploading to Trello" if "attachments" in path else "Updating the card") + "\u2026"
    if path.endswith("/actions"):
        return "Fetching comments\u2026"
    if path.endswith("/lists"):
        return "Fetching lists\u2026"
    if path.endswith("/cards/open"):
        return "Fetching cards & labels\u2026"
    return "Reading from Trello\u2026"


def tr(*args):
    with busy(step_for(args), "step"):
        r = subprocess.run([TRELLO, *args], capture_output=True, text=True, encoding="utf-8")
    try:
        out = json.loads(r.stdout)
    except ValueError:
        die(f"trello CLI failed: {(r.stderr or r.stdout).strip()[:300]}")
    if not out.get("ok"):
        err = out.get("error", {})
        hint = " (run `trello auth login`)" if err.get("code") == "AUTH_REQUIRED" else ""
        die(f"{err.get('code')}: {err.get('message')}{hint}")
    return out["data"]


# ---------------------------------------------------------------- Trello REST (optional)
CARD_FIELDS = "name,desc,idList,url,closed,labels"
MEMBER_FIELDS = "fullName,username"


def creds():
    key = os.environ.get("TRELLO_API_KEY") or os.environ.get("TRELLO_KEY")
    token = os.environ.get("TRELLO_TOKEN")
    return (key, token) if key and token else None


def rest(path, _method="GET", **params):
    key, token = creds()
    q = urllib.parse.urlencode({**params, "key": key, "token": token})
    req = urllib.request.Request(f"https://api.trello.com/1{path}?{q}", method=_method, data=None if _method == "GET" else b"")
    try:
        with busy(rest_step(path, _method), "step"):
            with urllib.request.urlopen(req, timeout=30) as r:
                return json.load(r)
    except urllib.error.HTTPError as e:
        hint = " (check TRELLO_API_KEY and TRELLO_TOKEN)" if e.code in (400, 401) else ""
        die(f"Trello API {e.code} on {path}{hint}")
    except urllib.error.URLError as e:
        die(f"cannot reach Trello: {e.reason}")


def norm_card(c):
    return {
        "id": c["id"],
        "name": c["name"],
        "desc": c.get("desc", ""),
        "idList": c["idList"],
        "url": c["url"],
        "closed": c.get("closed", False),
        "labels": [l.get("name") or l.get("color") or "?" for l in c.get("labels", [])],
        "members": [m.get("fullName") or m.get("username") or "?" for m in c.get("members", [])],
    }


def norm_checklists(c):
    cls = sorted(c.get("checklists", []), key=lambda x: x.get("pos", 0))
    for cl in cls:
        cl["checkItems"] = sorted(cl.get("checkItems", []), key=lambda x: x.get("pos", 0))
    return cls


def norm_comment(a):
    return {"date": a["date"], "memberCreator": a.get("memberCreator"), "data": {"text": a["data"]["text"]}}


def bulk(board):
    lists = rest(f"/boards/{board}/lists", filter="open", fields="name")
    raw = rest(f"/boards/{board}/cards/open", fields=CARD_FIELDS, checklists="all", members="true", member_fields=MEMBER_FIELDS)
    acts = rest(f"/boards/{board}/actions", filter="commentCard", limit=1000)
    comments = {}
    for a in acts:
        cid = ((a.get("data") or {}).get("card") or {}).get("id")
        if cid:
            comments.setdefault(cid, []).append(norm_comment(a))
    cards, pre = [], {}
    for c in raw:
        cards.append(norm_card(c))
        pre[c["id"]] = (norm_checklists(c), comments.get(c["id"], []))
    return {l["name"]: l["id"] for l in lists}, cards, pre


def has_label(c, name):
    return any(name.lower() == l.lower() for l in c.get("labels", []))


def matches(c, label, member):
    if label and not any(label.lower() in l.lower() for l in c.get("labels", [])):
        return False
    if member and not any(member.lower() in m.lower() for m in c.get("members", []) + c.get("labels", [])):
        return False
    return True


# ---------------------------------------------------------------- project state
def find_root():
    p = Path.cwd().resolve()
    for d in [p, *p.parents]:
        if (d / CONFIG).exists():
            return d
    die(f"no {CONFIG} found here or above. Run `tasks init <board url>` in your project folder first.")


class Project:
    def __init__(self):
        self.root = find_root()
        self.cfg = {**DEFAULTS, **json.loads((self.root / CONFIG).read_text(encoding="utf-8"))}
        self.out = self.root / self.cfg["out"]
        self.index_file = self.out / ".index.json"
        self.index = None

    def load(self):
        if not self.index_file.exists():
            die("nothing pulled yet. Run `tasks pull` first.")
        self.index = json.loads(self.index_file.read_text(encoding="utf-8"))
        return self

    def save(self):
        self.out.mkdir(parents=True, exist_ok=True)
        self.index_file.write_text(json.dumps(self.index, indent=1), encoding="utf-8")
        write_index_md(self)

    def card(self, n):
        c = self.index["cards"].get(str(n).lstrip("#"))
        if not c:
            die(f"no card #{n} in the local pull. `tasks pull` (add --all for excluded lists).")
        return c

    def list_id(self, name):
        return resolve(self.index["lists"], name)


def resolve(names, name):
    low = name.lower()
    exact = [k for k in names if k.lower() == low]
    part = [k for k in names if low in k.lower()]
    hit = exact or (part if len(part) == 1 else [])
    if not hit:
        die(f"list '{name}' not found. Lists: {', '.join(names)}")
    return hit[0], names[hit[0]]


# ---------------------------------------------------------------- rendering
def slug(s):
    return re.sub(r"[^a-z0-9]+", "-", s.lower()).strip("-")[:50] or "card"


def card_number(url):
    m = re.search(r"/c/\w+/(\d+)", url or "")
    return m.group(1) if m else None


def flatten(checklists):
    items = []
    for cl in checklists:
        for it in cl["checkItems"]:
            items.append({"id": it["id"], "text": it["name"], "done": it["state"] == "complete", "checklist": cl["name"]})
    return items


DISCORD_WEB = "https://discord.com/channels/"
DISCORD_APP = "discord://-/channels/"
MD_LINK = re.compile(r"\[([^\]]+)\]\((https?://[^)\s]+)\)")
BARE_LINK = re.compile(r"(?<![(\[])https?://[^\s)>\]]+")


def deeplink(text):
    return text.replace(DISCORD_WEB, DISCORD_APP)


def extract_links(desc, comments):
    texts = [desc or ""] + [c["data"]["text"] for c in sorted(comments, key=lambda c: c["date"])]
    links, seen = [], set()
    for t in texts:
        found = [(m.start(), m.group(1), m.group(2)) for m in MD_LINK.finditer(t)]
        found += [(m.start(), m.group(0).rstrip(".,;:!?"), m.group(0).rstrip(".,;:!?")) for m in BARE_LINK.finditer(t)]
        for _, label, url in sorted(found):
            url = deeplink(url)
            if url not in seen:
                seen.add(url)
                links.append({"text": label, "url": url})
    return links


def extras(card_id):
    return tr("checklists", "list", "--card", card_id), tr("comments", "list", "--card", card_id)


def fmt_comments(comments):
    out = []
    for c in sorted(comments, key=lambda c: c["date"], reverse=True)[:8]:
        who = (c.get("memberCreator") or {}).get("fullName") or "?"
        text = c["data"]["text"].strip().replace(chr(10), chr(10) + "  ")
        out.append(f"- {c['date'][:10]} {who}: {deeplink(text)}")
    return out


def render(n, card, list_name, items, comments=()):
    lines = [f"# #{n} {card['name']}", "", f"- List: {list_name}", f"- Card: {card['url']}"]
    if card.get("labels"):
        lines.append("- Labels: " + ", ".join(card["labels"]))
    if card.get("members"):
        lines.append("- Members: " + ", ".join(card["members"]))
    lines += ["", "## Context", ""]
    lines += [deeplink(card["desc"].strip()) or "_No description._", ""]
    if comments:
        lines += ["## Notes (card comments, newest first)", "", *fmt_comments(comments), ""]
    links = extract_links(card["desc"], comments)
    if links:
        lines += ["## Links (open one with `tasks open %s <number>`)" % n, ""]
        lines += [f"{i}. {l['text']}: {l['url']}" for i, l in enumerate(links, 1)]
        lines.append("")
    lines += ["## Requirements", ""]
    if items:
        for i, it in enumerate(items, 1):
            lines.append(f"- [{'x' if it['done'] else ' '}] {i}. {it['text']}")
    else:
        lines.append(f"_No checklist yet. Add one with `tasks item {n} \"requirement\"`._")
    lines += [
        "",
        "## Done when",
        "",
        f"Every requirement above is ticked (`tasks check {n} 1 2 3` or `tasks check {n} all`), "
        f"then `tasks submit {n}` to send it to review.",
        "",
    ]
    return "\n".join(lines)


def write_index_md(p):
    idx = p.index
    by_list = {}
    for n, c in idx["cards"].items():
        by_list.setdefault(c["list"], []).append((int(n), c))
    lines = [f"# Tasks", "", f"Pulled {idx['pulled']}. Refresh with `tasks pull`.", ""]
    for lname in idx["lists"]:
        if lname not in by_list:
            continue
        lines += [f"## {lname}", ""]
        for n, c in sorted(by_list[lname]):
            done = sum(i["done"] for i in c["items"])
            prog = f" [{done}/{len(c['items'])}]" if c["items"] else ""
            lines.append(f"- [#{n} {c['name']}]({c['path']}){prog}")
        lines.append("")
    (p.out / "INDEX.md").write_text("\n".join(lines), encoding="utf-8")


def write_card(p, n, card, list_name, items, comments=()):
    rel = f"{slug(list_name)}/{n}-{slug(card['name'])}.md"
    old = p.index["cards"].get(str(n))
    if old and old["path"] != rel:
        (p.out / old["path"]).unlink(missing_ok=True)
    path = p.out / rel
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(render(n, card, list_name, items, comments), encoding="utf-8")
    p.index["cards"][str(n)] = {
        "id": card["id"], "name": card["name"], "list": list_name, "path": rel, "url": card["url"], "items": items,
        "labels": card.get("labels", []), "members": card.get("members", []),
        "links": extract_links(card["desc"], comments),
    }


def refresh(p, card_id):
    if creds():
        raw = rest(f"/cards/{card_id}", fields=CARD_FIELDS, checklists="all", members="true", member_fields=MEMBER_FIELDS)
        card = norm_card(raw)
        checklists = norm_checklists(raw)
        comments = [norm_comment(a) for a in rest(f"/cards/{card_id}/actions", filter="commentCard")]
    else:
        card = tr("cards", "get", "--card", card_id)
        checklists, comments = extras(card_id)
    items = flatten(checklists)
    list_name = next((k for k, v in p.index["lists"].items() if v == card["idList"]), None)
    n = card_number(card["url"])
    if card.get("closed") or list_name is None or list_name in p.cfg["exclude"]:
        old = p.index["cards"].pop(str(n), None)
        if old:
            (p.out / old["path"]).unlink(missing_ok=True)
        p.save()
        return None, list_name
    write_card(p, n, card, list_name, items, comments)
    p.save()
    return n, list_name


# ---------------------------------------------------------------- commands
def cmd_init(a):
    m = re.search(r"/b/(\w+)", a.board)
    board = tr("boards", "get", "--board", m.group(1) if m else a.board)
    cfg_path = Path.cwd() / CONFIG
    cfg = {"board": board["id"], "name": board["name"], "out": a.out, "exclude": ["Done"]}
    cfg_path.write_text(json.dumps(cfg, indent=2), encoding="utf-8")
    git = Path.cwd() / ".git"
    if git.is_dir():
        ex = git / "info" / "exclude"
        ex.parent.mkdir(exist_ok=True)
        text = ex.read_text(encoding="utf-8") if ex.exists() else ""
        for entry in (a.out + "/", CONFIG):
            if entry not in text.split():
                text += ("" if text.endswith("\n") or not text else "\n") + entry + "\n"
        ex.write_text(text, encoding="utf-8")
    print(f"Linked to board '{board['name']}'. Next: tasks pull")
    if not creds():
        print("Tip: set TRELLO_API_KEY and TRELLO_TOKEN (user environment variables) to include labels and members and pull in ~2s.")


def cmd_pull(a):
    p = Project()
    if "gate" in HOOKS and not HOOKS["gate"](p):
        return
    pre = None
    no_creds = not creds()
    with busy("Pulling the board"):
        if not no_creds:
            names, cards, pre = bulk(p.cfg["board"])
        else:
            lists = tr("lists", "list", "--board", p.cfg["board"])
            cards = [c for c in tr("cards", "list", "--board", p.cfg["board"]) if not c.get("closed")]
            names = {l["name"]: l["id"] for l in lists}
    if no_creds:
        print("note: TRELLO_API_KEY / TRELLO_TOKEN not set, so labels and members are left out (and the pull is slower).")
    if a.lists:
        want = [resolve(names, x)[0] for x in a.lists]
    elif a.all:
        want = list(names)
    else:
        ex = [e.lower() for e in p.cfg["exclude"]]
        want = [n for n in names if n.lower() not in ex]
    wanted_ids = {names[n]: n for n in want}
    chosen = [c for c in cards if c["idList"] in wanted_ids]

    if p.out.exists() and not p.index_file.exists() and any(p.out.iterdir()):
        die(f"'{p.out}' exists and wasn't created by tasks. Pick another folder with `tasks init --out`.")
    if p.out.exists():
        shutil.rmtree(p.out)
    p.index = {"board": p.cfg["board"], "pulled": datetime.datetime.now().strftime("%Y-%m-%d %H:%M"),
               "lists": names, "cards": {}}
    if pre is not None:
        fetched = [pre[c["id"]] for c in chosen]
    else:
        with busy("Fetching card details", total=len(chosen)) as prog:
            def one(c):
                r = extras(c["id"])
                prog["done"] += 1
                return r

            with ThreadPoolExecutor(12) as pool:
                fetched = list(pool.map(one, chosen))
    for c, (cl, cm) in zip(chosen, fetched):
        n = card_number(c["url"])
        write_card(p, n, c, wanted_ids[c["idList"]], flatten(cl), cm)
    p.save()
    ok(f"Pulled {len(chosen)} cards into {p.out}")
    show_list(p, None)


def show_list(p, only, label=None, member=None):
    by_list = {}
    for n, c in p.index["cards"].items():
        if matches(c, label, member):
            by_list.setdefault(c["list"], []).append((int(n), c))
    for lname in p.index["lists"]:
        if lname not in by_list or (only and lname.lower() not in [o.lower() for o in only]):
            continue
        print("\n" + paint(f"{lname} ({len(by_list[lname])})", "bold", "cyan"))
        for n, c in sorted(by_list[lname]):
            done = sum(i["done"] for i in c["items"])
            total = len(c["items"])
            prog = "  " + paint(f"[{done}/{total}]", "green" if done == total else "yellow") if total else ""
            tags = "  " + paint(" ".join(c["labels"]), "gray") if c.get("labels") else ""
            who = "  " + paint("@" + ",".join(c["members"]), "green") if c.get("members") else ""
            print(f"  {paint(f'#{n:<3}', 'magenta')} {c['name']}{prog}{tags}{who}")


def cmd_ls(a):
    p = Project().load()
    show_list(p, [p.list_id(x)[0] for x in a.lists] if a.lists else None, getattr(a, "label", None), getattr(a, "member", None))
    print(f"\n(pulled {p.index['pulled']}; `tasks pull` to refresh)")


def cmd_show(a):
    p = Project().load()
    print((p.out / p.card(a.n)["path"]).read_text(encoding="utf-8"))


def cmd_check(a, state="complete"):
    p = Project().load()
    c = p.card(a.n)
    items = c["items"]
    if a.items == ["all"]:
        picks = list(range(1, len(items) + 1))
    else:
        try:
            picks = [int(x) for x in a.items]
        except ValueError:
            die("items must be numbers (as shown in the card) or 'all'")
    for i in picks:
        if not 1 <= i <= len(items):
            die(f"item {i} out of range 1-{len(items)}")
    with busy(f"Updating #{a.n}'s checklist"):
        for i in picks:
            tr("checklists", "items", "update", "--card", c["id"], "--item", items[i - 1]["id"], "--state", state)
        refresh(p, c["id"])
    c = p.card(a.n)
    ok(f"#{a.n}: {sum(i['done'] for i in c['items'])}/{len(c['items'])} done")


def cmd_uncheck(a):
    cmd_check(a, "incomplete")


def cmd_item(a):
    p = Project().load()
    c = p.card(a.n)
    with busy(f"Adding a requirement to #{a.n}"):
        cls = tr("checklists", "list", "--card", c["id"])
        cl_id = cls[0]["id"] if cls else tr("checklists", "create", "--card", c["id"], "--name", "Checklist")["id"]
        tr("checklists", "items", "add", "--checklist", cl_id, "--name", a.text)
        refresh(p, c["id"])
    ok(f"#{a.n}: added '{a.text}'")


def cmd_note(a):
    p = Project().load()
    cid = p.card(a.n)["id"]
    with busy(f"Commenting on #{a.n}"):
        tr("comments", "add", "--card", cid, "--text", a.text)
        refresh(p, cid)
    ok(f"#{a.n}: comment added")


def move(p, n, list_name, message=None, force=False, require_ticked=False, complete=None):
    c = p.card(n)
    lname, lid = p.list_id(list_name)
    if require_ticked and not force:
        with busy(f"Checking #{n}'s requirements"):
            open_items = [i for i in flatten(tr("checklists", "list", "--card", c["id"])) if not i["done"]]
        if open_items:
            print(f"#{n} has {len(open_items)} unticked requirement(s):", file=sys.stderr)
            for i in open_items:
                print(f"  - {i['text']}", file=sys.stderr)
            die("tick them with `tasks check`, or add --force", 2)
    marked, no_key_note = "", False
    with busy(f"Moving #{n} to {lname}"):
        tr("cards", "move", "--card", c["id"], "--list", lid)
        if complete is not None:
            if creds():
                rest(f"/cards/{c['id']}", "PUT", dueComplete="true" if complete else "false")
                marked = " (marked complete)" if complete else " (marked incomplete)"
            elif complete:
                no_key_note = True
        if message:
            tr("comments", "add", "--card", c["id"], "--text", message)
        refresh(p, c["id"])
    if no_key_note:
        print("note: set TRELLO_API_KEY / TRELLO_TOKEN so this can also tick the card's complete checkbox.", file=sys.stderr)
    ok(f"#{n} -> {lname}{marked}" + (" (comment added)" if message else ""))


def cmd_move(a):
    p = Project().load()
    move(p, a.n, a.list, a.message)


MOVERS = {
    "start": {"to": "start", "complete": None},
    "submit": {"to": "review", "complete": True, "tick": True},
    "approve": {"to": "done", "complete": True},
    "reject": {"to": "start", "complete": False},
    "close": {"to": "done", "complete": True, "msg": "Closed in triage: already done, no review needed."},
}


def make_mover(key):
    spec = MOVERS[key]

    def run(a):
        if key == "submit" and "submit" in HOOKS:
            return HOOKS["submit"](a)
        p = Project().load()
        move(p, a.n, p.cfg[spec["to"]], a.message or spec.get("msg"), getattr(a, "force", False), spec.get("tick", False), spec["complete"])
        if key == "start" and "started" in HOOKS:
            HOOKS["started"](a.n)

    return run


def cmd_open(a):
    p = Project().load()
    c = p.card(a.n)
    links = c.get("links", [])
    if not links:
        die(f"#{a.n} has no links.")
    if a.link is None and len(links) > 1:
        for i, l in enumerate(links, 1):
            print(f"  {i}. {l['text']}")
        print(f"Open one with: tasks open {a.n} <number>   (or `all`)")
        return
    picks = links if a.link == "all" else [links[int(a.link) - 1]] if a.link else links
    for l in picks:
        print(f"opening {l['text']}")
        open_target(l["url"])


def cmd_add(a):
    p = Project().load()
    lname, lid = p.list_id(a.list)
    args = ["cards", "create", "--list", lid, "--name", a.title]
    if a.desc:
        args += ["--desc", a.desc]
    with busy("Creating the card"):
        card = tr(*args)
        n, _ = refresh(p, card["id"])
    ok(f"Created #{n} in {lname}")


def cmd_pack(a):
    p = Project().load()
    order = [p.list_id(x)[0] for x in a.lists] if a.lists else list(p.index["lists"])
    ordered = []
    for lname in order:
        group = [(int(n), c) for n, c in p.index["cards"].items() if c["list"] == lname and matches(c, a.label, a.member)]
        group.sort(key=lambda t: (not has_label(t[1], "asap"), t[0]))
        ordered += group
    out = Path(a.output) if a.output else p.out / "TODAY.md"
    parts = [f"# Work packet {datetime.date.today()}", "", "Cards, in order. Each section is self-contained.", ""]
    for n, c in ordered:
        parts.append(f"- #{n} {c['name']} ({c['list']})")
    for n, c in ordered:
        parts += ["", "---", "", (p.out / c["path"]).read_text(encoding="utf-8")]
    out.write_text("\n".join(parts), encoding="utf-8")
    print(f"Wrote {out} ({len(ordered)} cards)")


def main():
    ap = argparse.ArgumentParser(prog="tasks", description="Trello cards as local work packets. Run `tasks pull` first.")
    sub = ap.add_subparsers(dest="cmd")

    def add(name, fn, help, **kw):
        sp = sub.add_parser(name, help=help, **kw)
        sp.set_defaults(fn=fn)
        return sp

    sp = add("init", cmd_init, "link this folder to a board: tasks init <url or id>")
    sp.add_argument("board")
    sp.add_argument("--out", default="tasks", help="folder for task files (default: tasks)")
    sp = add("pull", cmd_pull, "download cards into the task folder (all lists except Done)")
    sp.add_argument("lists", nargs="*", help="only these lists")
    sp.add_argument("--all", action="store_true", help="include excluded lists such as Done")
    sp = add("ls", cmd_ls, "list cards (from the last pull)")
    sp.add_argument("lists", nargs="*")
    sp.add_argument("--label", help="only cards with this label, e.g. ASAP")
    sp.add_argument("--member", help="only cards for this person (matches members and owner labels)")
    sp = add("show", cmd_show, "print one card's work packet")
    sp.add_argument("n")
    for nm, fn, h in (("check", cmd_check, "tick requirements: tasks check 31 1 2 | all"), ("uncheck", cmd_uncheck, "untick requirements")):
        sp = add(nm, fn, h)
        sp.add_argument("n")
        sp.add_argument("items", nargs="+")
    sp = add("item", cmd_item, "add a requirement: tasks item 31 \"text\"")
    sp.add_argument("n")
    sp.add_argument("text")
    sp = add("note", cmd_note, "comment on a card")
    sp.add_argument("n")
    sp.add_argument("text")
    for nm, key, h in (
        ("start", "start", "move to In Progress"),
        ("submit", "submit", "finished: tick complete and move to For Review (refuses if requirements are unticked)"),
        ("done", "submit", "same as submit"),
        ("test", "submit", "same as submit"),
        ("approve", "approve", "reviewer: move a reviewed card to Done"),
        ("reject", "reject", "reviewer: send back to In Progress and untick complete"),
        ("close", "close", "already done / outdated: straight to Done, no review"),
    ):
        sp = add(nm, make_mover(key), h)
        sp.add_argument("n")
        sp.add_argument("-m", "--message", help="optional comment")
        if key == "submit":
            sp.add_argument("--force", action="store_true", help="skip the unticked-requirements check")
            sp.add_argument("--rec", action="store_true", help="pick recent captures (ShareX folder) to attach")
            sp.add_argument("--file", action="append", default=[], help="attach this file (repeatable)")
            sp.add_argument("--discord-message", "--dm", dest="discord_message", help="a different message for the Discord reply (default: the same as -m)")
            sp.add_argument("--discord", nargs="?", const="reply", choices=["reply", "ping", "webhook"], help="also tell the requester on Discord: reply (default), ping (reply + @mention) or webhook")
    sp = add("open", cmd_open, "open a card's links (Discord links open the Discord app directly)")
    sp.add_argument("n")
    sp.add_argument("link", nargs="?", help="link number, or 'all'")
    sp = add("move", cmd_move, "move to any list: tasks move 31 \"Backlog\"")
    sp.add_argument("n")
    sp.add_argument("list")
    sp.add_argument("-m", "--message")
    sp = add("add", cmd_add, "create a card")
    sp.add_argument("title")
    sp.add_argument("-l", "--list", default="To Do")
    sp.add_argument("-d", "--desc")
    sp = add("pack", cmd_pack, "bundle cards into one file for an agent: tasks pack \"In Progress\" \"To Do\"")
    sp.add_argument("lists", nargs="*")
    sp.add_argument("-o", "--output")
    sp.add_argument("--label", help="only cards with this label")
    sp.add_argument("--member", help="only cards for this person")

    sys.path.insert(0, str(Path(__file__).resolve().parent))
    import feed

    feed.setup(sys.modules[__name__], add)
    import reviews

    reviews.setup(sys.modules[__name__], feed, add)
    import intake

    intake.setup(sys.modules[__name__], feed, reviews, add)
    import hours

    hours.setup(sys.modules[__name__], add)
    a = ap.parse_args()
    if not a.cmd:
        a.fn, a.lists = HOOKS.get("status", cmd_ls), []
    try:
        a.fn(a)
    except KeyboardInterrupt:
        print("\n(interrupted)", file=sys.stderr)
        sys.exit(130)


if __name__ == "__main__":
    main()
