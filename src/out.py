"""Printing for ctx: colour in a terminal, plain text for agents and pipes, one progress line on stderr."""
import os
import sys
import threading
import time

for _s in (sys.stdout, sys.stderr):
    if hasattr(_s, "reconfigure"):
        _s.reconfigure(encoding="utf-8", errors="replace")

SGR = {"ok": "38;5;114", "bad": "38;5;203", "dim": "38;5;245", "head": "1;38;5;117", "cmd": "38;5;221", "warn": "38;5;215", "name": "1;38;5;223"}


class Fail(Exception):
    """A stop with a message for the user (no traceback)."""


def die(msg):
    raise Fail(msg)


def tty(stream=None):
    s = stream or sys.stdout
    return not os.environ.get("NO_COLOR") and hasattr(s, "isatty") and s.isatty()


def paint(text, style, stream=None):
    if not tty(stream):
        return text
    os.system("")
    return f"\x1b[{SGR[style]}m{text}\x1b[0m"


def plain(text):
    import re

    return re.sub(r"\x1b\[[0-9;]*m", "", text)


def n(x):
    return f"{x:,}"


def plural(x, word, many=None):
    return f"{n(x)} {word if x == 1 else (many or word + 's')}"


current = None


class Progress:
    """One status line on stderr, rewritten in place in a terminal, printed every few seconds otherwise."""

    def __init__(self):
        self.lock = threading.Lock()
        self.last = ""
        self.shown = 0.0
        self.live = tty(sys.stderr)
        global current
        current = self

    def update(self, text):
        with self.lock:
            now = time.monotonic()
            if self.live:
                width = 119
                sys.stderr.write("\r" + text[:width].ljust(min(width, max(len(self.last), len(text)))))
                sys.stderr.flush()
            elif now - self.shown >= 5:
                sys.stderr.write(text + "\n")
                sys.stderr.flush()
                self.shown = now
            self.last = text

    def note(self, text):
        """A line that stays."""
        with self.lock:
            if self.live and self.last:
                sys.stderr.write("\r" + " " * min(119, len(self.last)) + "\r")
            sys.stderr.write(text + "\n")
            sys.stderr.flush()
            if self.live and self.last:
                sys.stderr.write(self.last[:119])
                sys.stderr.flush()

    def done(self):
        with self.lock:
            if self.live and self.last:
                sys.stderr.write("\r" + " " * min(119, len(self.last)) + "\r")
                sys.stderr.flush()
            self.last = ""


class Quiet(Progress):
    def update(self, text):
        pass

    def note(self, text):
        pass
