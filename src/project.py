"""The project ctx works on: flow-ctx.json (committed) in the repo, data in .flow-ctx/ at the main checkout's root."""
import copy
import json
import subprocess
from pathlib import Path

from out import die

CONFIG = "flow-ctx.json"
DATA = ".flow-ctx"

DEFAULTS = {
    "discord": {"guild": None, "token": None, "token_cmd": None, "token_env": None, "exclude": []},
    "trello": {"board": None},
    "people": {},
    "files": {"compress": None},
    "conversation_gap_minutes": 30,
}

SAMPLE = """{
  "discord": {"guild": "<server id>", "token": "<name of the saved bot token, e.g. zgg>"},
  "trello": {"board": "<board id or short link>"}
}"""


def merged(defaults, given):
    out = copy.deepcopy(defaults)
    for k, v in (given or {}).items():
        out[k] = merged(out[k], v) if isinstance(out.get(k), dict) and isinstance(v, dict) else v
    return out


def find_config(start=None):
    here = Path(start or Path.cwd()).resolve()
    for d in (here, *here.parents):
        if (d / CONFIG).is_file():
            return d / CONFIG
    return None


def data_root(folder):
    """The main checkout's root, so every worktree of a repo shares one copy. Outside git: the folder itself."""
    found = git_common_root(Path(folder))
    if found is not False:
        return found or folder
    try:
        r = subprocess.run(["git", "rev-parse", "--path-format=absolute", "--git-common-dir"], cwd=folder,
                           capture_output=True, text=True, timeout=10)
    except (OSError, subprocess.SubprocessError):
        return folder
    common = Path(r.stdout.strip()) if r.returncode == 0 and r.stdout.strip() else None
    if common and common.name == ".git" and common.parent.is_dir():
        return common.parent
    return folder


def git_common_root(folder):
    """data_root without running git (that costs ~0.2 s, paid by every hook): the main checkout's root, None outside
    git, or False when the layout is unusual and `git rev-parse` should decide."""
    try:
        for d in (folder, *folder.parents):
            dot = d / ".git"
            if dot.is_dir():
                return d
            if dot.is_file():  # a worktree: "gitdir: <main>/.git/worktrees/<name>", whose commondir points at <main>/.git
                text = dot.read_text(encoding="utf-8").strip()
                if not text.startswith("gitdir:"):
                    return False
                gitdir = (d / text[len("gitdir:"):].strip()).resolve()
                common = (gitdir / (gitdir / "commondir").read_text(encoding="utf-8").strip()).resolve()
                return common.parent if common.name == ".git" and common.parent.is_dir() else False
    except OSError:
        return False
    return None


class Project:
    def __init__(self, config_path):
        self.config_path = Path(config_path)
        self.root = self.config_path.parent
        try:
            raw = json.loads(self.config_path.read_text(encoding="utf-8-sig"))
        except json.JSONDecodeError as e:
            die(f"{self.config_path} is not valid JSON: line {e.lineno}, column {e.colno}: {e.msg}")
        if not isinstance(raw, dict):
            die(f"{self.config_path} should hold a JSON object")
        self.raw = raw
        self.config = merged(DEFAULTS, raw)
        self.data = data_root(self.root) / DATA
        self.db_path = self.data / "ctx.db"
        self.files = self.data / "files"

    @property
    def discord(self):
        return self.config["discord"]

    @property
    def trello(self):
        return self.config["trello"]

    def ensure_data(self):
        self.data.mkdir(parents=True, exist_ok=True)
        ignore = self.data / ".gitignore"
        if not ignore.exists():
            ignore.write_text("*\n", encoding="utf-8")
        return self.data


def load(start=None):
    path = find_config(start)
    if not path:
        die(f"no {CONFIG} in this folder or above. `ctx setup` shows what to put in it.")
    return Project(path)
