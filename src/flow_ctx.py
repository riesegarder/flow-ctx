"""flow-ctx: Discord and Trello context for task planning. One exe, two tools:

  flow-ctx tasks ...          Trello cards as local work packets (was `tasks`)
  flow-ctx dfiles ...         the Discord archive: files, links, mentions (was `dfiles`)
  flow-ctx token status       where this project's bot token and the Trello keys come from
  flow-ctx token set NAME     save a secret in Windows Credential Manager (asks for it, hidden)
  flow-ctx token clear NAME   remove it
  flow-ctx shims [DIR]        writes `tasks` and `dfiles` commands that call flow-ctx

Renamed or copied to tasks.exe / dfiles.exe, the exe runs that tool directly.
"""
import getpass
import re
import sys
from pathlib import Path

VERSION = "0.1.0"
TOOLS = ("tasks", "dfiles")


def run(tool, args):
    sys.argv = [tool, *args]
    if tool == "tasks":
        import tasks

        tasks.main()
    else:
        import dfiles

        dfiles.main()


def shims(args):
    """`tasks` and `dfiles` on PATH, for scripts and agents that call them by name. Each goes through rokit, so the
    project's pinned flow-ctx version runs."""
    target = Path(args[0]) if args else Path.home() / ".rokit" / "bin"
    if not target.is_dir():
        sys.exit(f"flow-ctx: {target} is not a folder (pass one that is on PATH)")
    for tool in TOOLS:
        (target / f"{tool}.cmd").write_text(f"@flow-ctx {tool} %*\r\n", encoding="utf-8")
        (target / tool).write_text(f'#!/bin/sh\nexec flow-ctx {tool} "$@"\n', encoding="utf-8", newline="\n")
        print(f"wrote {target / tool}.cmd and {target / tool}")


def token(args):
    import secret

    action = args[0] if args else "status"
    if action == "status":
        home = secret.archive_home()
        cfg = secret.archive_config()
        print(f"archive:  {home}" + ("" if (home / "config.json").exists() else "  (no config.json yet)"))
        print("name:     " + (cfg.get("token") or '(none: set "token" in config.json to use Credential Manager)'))
        kind, detail = secret.source(cfg)
        print("bot token: " + {"credential": f"Credential Manager, {detail}", "token_cmd": f"token_cmd: {detail}",
                               "env": f"environment variable {detail}"}.get(kind, "MISSING. " + secret.how_to_set(cfg, home / "config.json")))
        for which in secret.TRELLO:
            src = secret.trello_source(which)
            print(f"{which}: " + (src if src else f"missing (`flow-ctx token set {which}` or {' / '.join(secret.TRELLO[which])})"))
        saved = secret.names()
        print("saved on this device: " + (", ".join(saved) if saved else "(none)"))
        return
    if action not in ("set", "clear") or len(args) != 2:
        sys.exit("flow-ctx: token status | token set NAME | token clear NAME   (the value is asked for, never passed as an argument)")
    name = args[1]
    if not re.fullmatch(r"[\w.-]+", name):
        sys.exit("flow-ctx: a token name is letters, digits, '-', '_' or '.', e.g. zgg or trello-key")
    if action == "clear":
        print(f"removed {secret.PREFIX}{name}" if secret.forget(name) else f"nothing saved as {secret.PREFIX}{name}")
        return
    value = getpass.getpass(f"value for {secret.PREFIX}{name} (hidden, Enter cancels): ").strip()
    if not value:
        sys.exit("cancelled, nothing saved")
    secret.store(name, value)
    print(f"saved as {secret.PREFIX}{name} in Windows Credential Manager (this device only)")
    if name not in secret.TRELLO and secret.archive_config().get("token") != name:
        print(f"this project's archive doesn't use it yet: add \"token\": \"{name}\" to {secret.archive_home() / 'config.json'}")


def main():
    args = sys.argv[1:]
    stem = Path(sys.argv[0]).stem.lower()
    if args and args[0] in TOOLS:
        return run(args[0], args[1:])
    if stem in TOOLS:
        return run(stem, args)
    if args and args[0] == "shims":
        return shims(args[1:])
    if args and args[0] == "token":
        return token(args[1:])
    if args and args[0] in ("--version", "-V", "version"):
        return print(f"flow-ctx {VERSION}")
    print(__doc__.strip())
    sys.exit(0 if args and args[0] in ("-h", "--help", "help") else 2)


if __name__ == "__main__":
    main()
