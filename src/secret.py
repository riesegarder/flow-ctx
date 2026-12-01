"""Secrets for flow-ctx: Discord bot tokens and Trello keys, never stored in git.

A bot token is looked up in this order:
  1. Windows Credential Manager, generic credential "flow-ctx:<name>" (<name> is "token" in the archive's config.json)
  2. "token_cmd" in config.json (e.g. "bw get password zgg-discord-bot"): its output, then cached as 1.
  3. the environment variable named by "token_env" (default TASKS_DISCORD_BOT_TOKEN)
Trello: "flow-ctx:trello-key" / "flow-ctx:trello-token", then TRELLO_API_KEY (or TRELLO_KEY) / TRELLO_TOKEN.
"""
import ctypes
import os
import subprocess
import json
import sys
from ctypes import wintypes
from pathlib import Path

PREFIX = "flow-ctx:"
DEFAULT_ENV = "TASKS_DISCORD_BOT_TOKEN"
TRELLO = {"trello-key": ("TRELLO_API_KEY", "TRELLO_KEY"), "trello-token": ("TRELLO_TOKEN",)}

CRED_TYPE_GENERIC = 1
CRED_PERSIST_LOCAL_MACHINE = 2
ERROR_NOT_FOUND = 1168


class _CRED(ctypes.Structure):
    _fields_ = [("Flags", wintypes.DWORD), ("Type", wintypes.DWORD), ("TargetName", wintypes.LPWSTR), ("Comment", wintypes.LPWSTR),
                ("LastWritten", wintypes.FILETIME), ("CredentialBlobSize", wintypes.DWORD), ("CredentialBlob", ctypes.POINTER(ctypes.c_ubyte)),
                ("Persist", wintypes.DWORD), ("AttributeCount", wintypes.DWORD), ("Attributes", ctypes.c_void_p),
                ("TargetAlias", wintypes.LPWSTR), ("UserName", wintypes.LPWSTR)]


def _api():
    if sys.platform != "win32":
        return None
    a = ctypes.WinDLL("advapi32", use_last_error=True)
    a.CredReadW.argtypes = [wintypes.LPCWSTR, wintypes.DWORD, wintypes.DWORD, ctypes.POINTER(ctypes.POINTER(_CRED))]
    a.CredWriteW.argtypes = [ctypes.POINTER(_CRED), wintypes.DWORD]
    a.CredDeleteW.argtypes = [wintypes.LPCWSTR, wintypes.DWORD, wintypes.DWORD]
    a.CredEnumerateW.argtypes = [wintypes.LPCWSTR, wintypes.DWORD, ctypes.POINTER(wintypes.DWORD), ctypes.POINTER(ctypes.POINTER(ctypes.POINTER(_CRED)))]
    a.CredFree.argtypes = [ctypes.c_void_p]
    return a


_ADV = _api()


def fail(msg):
    sys.exit(f"flow-ctx: {msg}")


def _winerr(what):
    fail(f"{what}: {ctypes.FormatError(ctypes.get_last_error())}")


def stored(name):
    """The secret saved as flow-ctx:<name>, or None."""
    if not _ADV or not name:
        return None
    p = ctypes.POINTER(_CRED)()
    if not _ADV.CredReadW(PREFIX + name, CRED_TYPE_GENERIC, 0, ctypes.byref(p)):
        if ctypes.get_last_error() == ERROR_NOT_FOUND:
            return None
        _winerr(f"could not read {PREFIX}{name} from Credential Manager")
    try:
        c = p.contents
        return bytes(c.CredentialBlob[: c.CredentialBlobSize]).decode("utf-16-le")
    finally:
        _ADV.CredFree(p)


def store(name, value):
    if not _ADV:
        fail("Credential Manager is Windows-only here; use \"token_cmd\" or an environment variable instead")
    blob = value.encode("utf-16-le")
    buf = (ctypes.c_ubyte * len(blob)).from_buffer_copy(blob)
    c = _CRED(Type=CRED_TYPE_GENERIC, TargetName=PREFIX + name, CredentialBlobSize=len(blob),
              CredentialBlob=ctypes.cast(buf, ctypes.POINTER(ctypes.c_ubyte)), Persist=CRED_PERSIST_LOCAL_MACHINE, UserName="flow-ctx")
    if not _ADV.CredWriteW(ctypes.byref(c), 0):
        _winerr(f"could not save {PREFIX}{name} to Credential Manager")


def forget(name):
    """True if something was removed."""
    if not _ADV:
        return False
    if _ADV.CredDeleteW(PREFIX + name, CRED_TYPE_GENERIC, 0):
        return True
    if ctypes.get_last_error() == ERROR_NOT_FOUND:
        return False
    _winerr(f"could not remove {PREFIX}{name} from Credential Manager")


def names():
    """Every flow-ctx:* secret on this device (names only)."""
    if not _ADV:
        return []
    n, arr = wintypes.DWORD(), ctypes.POINTER(ctypes.POINTER(_CRED))()
    if not _ADV.CredEnumerateW(PREFIX + "*", 0, ctypes.byref(n), ctypes.byref(arr)):
        return []
    try:
        return sorted(arr[i].contents.TargetName[len(PREFIX):] for i in range(n.value))
    finally:
        _ADV.CredFree(arr)


# ---------------------------------------------------------------- the project's archive
def archive_home():
    """Nearest .dfiles file up from the current folder (one line: the archive folder), else DFILES_HOME, else the default."""
    for d in (Path.cwd(), *Path.cwd().parents):
        if (d / ".dfiles").is_file():
            return Path((d / ".dfiles").read_text(encoding="utf-8-sig").strip())
    return Path(os.environ.get("DFILES_HOME") or Path(os.environ.get("LOCALAPPDATA") or Path.home()) / "flow-ctx" / "discord-files")


def archive_config():
    cfg = archive_home() / "config.json"
    return json.loads(cfg.read_text(encoding="utf-8-sig")) if cfg.exists() else {}


# ---------------------------------------------------------------- bot tokens
def env_name(cfg):
    return cfg.get("token_env") or DEFAULT_ENV


def how_to_set(cfg, where):
    name = cfg.get("token")
    first = f"`flow-ctx token set {name}`" if name else f"add \"token\": \"<name>\" to {where} and run `flow-ctx token set <name>`"
    return (f"no Discord bot token for this archive. Set it one of three ways: {first} (Windows Credential Manager, per device); "
            f"\"token_cmd\": \"<command that prints it>\" in {where} (e.g. a password manager CLI); "
            f"or the user environment variable {env_name(cfg)} (then restart the terminal)")


def source(cfg):
    """Where the bot token would come from, without running token_cmd: (kind, detail)."""
    name = cfg.get("token")
    if stored(name):
        return "credential", PREFIX + name
    if cfg.get("token_cmd"):
        return "token_cmd", cfg["token_cmd"] + (f" (cached to {PREFIX}{name} on first use)" if name else " (runs every time: set \"token\" to cache it)")
    if os.environ.get(env_name(cfg)):
        return "env", env_name(cfg)
    return None, None


def bot_token(cfg):
    """The archive's bot token, or None."""
    name = cfg.get("token")
    t = stored(name)
    if t:
        return t
    cmd = cfg.get("token_cmd")
    if cmd:
        r = subprocess.run(cmd, shell=True, capture_output=True, text=True, encoding="utf-8", errors="replace")
        t = (r.stdout or "").strip()
        if r.returncode != 0 or not t:
            fail(f"token_cmd `{cmd}` failed (exit {r.returncode}): {(r.stderr or '').strip()[-300:] or 'no output'}")
        if name and _ADV:
            store(name, t)
        return t
    return os.environ.get(env_name(cfg)) or None


# ---------------------------------------------------------------- Trello
def trello(which):
    """which: "trello-key" or "trello-token"."""
    return stored(which) or next((os.environ[e] for e in TRELLO[which] if os.environ.get(e)), None)


def trello_source(which):
    if stored(which):
        return PREFIX + which
    return next((e for e in TRELLO[which] if os.environ.get(e)), None)
