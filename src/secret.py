"""Secrets for ctx: the Discord bot token and Trello keys, never stored in git.

The bot token is looked up in this order (settings under "discord" in flow-ctx.json):
  1. Windows Credential Manager, generic credential "flow-ctx:<token>"
  2. "token_cmd" (e.g. "bw get password zgg-discord-bot"): its output, then cached as 1.
  3. the environment variable named by "token_env" (default CTX_DISCORD_TOKEN)
Trello: "flow-ctx:trello-key" / "flow-ctx:trello-token", then TRELLO_API_KEY (or TRELLO_KEY) / TRELLO_TOKEN.
"""
import ctypes
import os
import re
import subprocess
import sys
from ctypes import wintypes

PREFIX = "flow-ctx:"
DEFAULT_ENV = "CTX_DISCORD_TOKEN"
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
    from out import die

    die(msg)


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
              CredentialBlob=ctypes.cast(buf, ctypes.POINTER(ctypes.c_ubyte)), Persist=CRED_PERSIST_LOCAL_MACHINE, UserName="ctx")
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


# ---------------------------------------------------------------- the Discord bot token
def env_name(dcfg):
    return dcfg.get("token_env") or DEFAULT_ENV


def how_to_set(dcfg):
    name = dcfg.get("token")
    first = f"`ctx token set {name}`" if name else "set \"token\": \"<name>\" under \"discord\" in flow-ctx.json, then `ctx token set <name>`"
    return (f"no Discord bot token on this device. Either {first} (Windows Credential Manager), "
            f"or \"token_cmd\": \"<command that prints it>\" under \"discord\" (e.g. a password manager CLI), "
            f"or the environment variable {env_name(dcfg)}")


def source(dcfg):
    """Where the bot token would come from, without running token_cmd: (kind, detail)."""
    name = dcfg.get("token")
    if stored(name):
        return "credential", PREFIX + name
    if dcfg.get("token_cmd"):
        return "token_cmd", dcfg["token_cmd"] + (f" (cached to {PREFIX}{name} on first use)" if name else "")
    if os.environ.get(env_name(dcfg)):
        return "env", env_name(dcfg)
    return None, None


def token_in(text):
    """The bot token in a command's output: without the CR, quotes, or lines a password manager prints around it."""
    import prompt

    found = prompt.DISCORD_TOKEN.findall(text or "")
    return found[-1] if found else None


def describe_output(text):
    s = (text or "").strip()
    if re.search(r"%\w+%|\$env:\w+|\$\{?\w+\}?", s):
        return f"it looks like an unset variable: {s[:60]!r}; is it set where ctx runs?"
    return f"{len(s)} characters, not three parts with dots"


def bot_token(dcfg):
    """The project's bot token, or None."""
    name = dcfg.get("token")
    t = stored(name)
    if t:
        return t
    cmd = dcfg.get("token_cmd")
    if cmd:
        r = subprocess.run(cmd, shell=True, capture_output=True, text=True, encoding="utf-8", errors="replace")
        if r.returncode != 0 or not (r.stdout or "").strip():
            fail(f"token_cmd `{cmd}` failed (exit {r.returncode}): {(r.stderr or '').strip()[-300:] or 'no output'}")
        t = token_in(r.stdout)
        if not t:
            fail(f"token_cmd `{cmd}` printed something that isn't a bot token ({describe_output(r.stdout)}); nothing cached")
        if name and _ADV:
            store(name, t)
        return t
    return os.environ.get(env_name(dcfg)) or None


# ---------------------------------------------------------------- Trello
def trello(which):
    """which: "trello-key" or "trello-token"."""
    return stored(which) or next((os.environ[e] for e in TRELLO[which] if os.environ.get(e)), None)


def trello_source(which):
    if stored(which):
        return PREFIX + which
    return next((e for e in TRELLO[which] if os.environ.get(e)), None)
