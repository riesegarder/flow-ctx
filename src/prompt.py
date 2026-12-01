"""Asking for a secret: one * per character, so a paste that went in twice (or not at all) shows."""
import os
import re
import sys

DISCORD_TOKEN = re.compile(r"[\w-]{20,}\.[\w-]{4,}\.[\w-]{20,}")


def masked_input(prompt, read=None, write=None):
    """A line typed or pasted at the terminal, echoed as asterisks. read/write are for tests."""
    write = write or (lambda s: (sys.stderr.write(s), sys.stderr.flush()))
    if read is None:
        if not sys.stdin.isatty():
            write(prompt)
            return sys.stdin.readline().rstrip("\r\n")
        read = _reader()
    write(prompt)
    got = []
    while True:
        ch = read()
        if ch in ("\r", "\n", ""):
            write("\n")
            return "".join(got)
        if ch == "\x03":
            write("\n")
            raise KeyboardInterrupt
        if ch in ("\x08", "\x7f"):
            if got:
                got.pop()
                write("\b \b")
            continue
        if ch in ("\x00", "\xe0"):  # arrow and function keys come as two codes on Windows
            read()
            continue
        if ord(ch) < 32:
            continue
        got.append(ch)
        write("*")


def _reader():
    if os.name == "nt":
        import msvcrt

        return msvcrt.getwch
    import termios
    import tty

    fd = sys.stdin.fileno()
    old = termios.tcgetattr(fd)

    def read():
        try:
            tty.setraw(fd)
            return sys.stdin.read(1)
        finally:
            termios.tcsetattr(fd, termios.TCSADRAIN, old)

    return read


def repeats(value):
    """How many times the same text is in value back to back (a paste that went in twice gives 2), else 1."""
    n = len(value)
    for size in range(1, n // 2 + 1):
        if n % size == 0 and value[:size] * (n // size) == value:
            return n // size
    return 1
