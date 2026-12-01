"""flow-ctx: Discord and Trello context for task planning. One exe, two tools:

  flow-ctx tasks ...    Trello cards as local work packets (was `tasks`)
  flow-ctx dfiles ...   the Discord archive: files, links, mentions (was `dfiles`)
  flow-ctx shims [DIR]  writes `tasks` and `dfiles` commands that call flow-ctx

Renamed or copied to tasks.exe / dfiles.exe, the exe runs that tool directly.
"""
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


def main():
    args = sys.argv[1:]
    stem = Path(sys.argv[0]).stem.lower()
    if args and args[0] in TOOLS:
        return run(args[0], args[1:])
    if stem in TOOLS:
        return run(stem, args)
    if args and args[0] == "shims":
        return shims(args[1:])
    if args and args[0] in ("--version", "-V", "version"):
        return print(f"flow-ctx {VERSION}")
    print(__doc__.strip())
    sys.exit(0 if args and args[0] in ("-h", "--help", "help") else 2)


if __name__ == "__main__":
    main()
