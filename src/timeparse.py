"""Times for --since / --until / --on, in local time: 3d, 12h, 30m, 2w, today, yesterday, monday, last monday,
2026-11-24, 2026-11-24 14:00, 24 nov, nov 24, now. A day given to --until means the end of that day."""
import re
from datetime import datetime, time, timedelta

from out import die

DAYS = ["monday", "tuesday", "wednesday", "thursday", "friday", "saturday", "sunday"]
MONTHS = ["jan", "feb", "mar", "apr", "may", "jun", "jul", "aug", "sep", "oct", "nov", "dec"]
UNITS = {"m": 1, "min": 1, "mins": 1, "h": 60, "hr": 60, "hrs": 60, "d": 1440, "day": 1440, "days": 1440, "w": 10080, "wk": 10080, "week": 10080, "weeks": 10080}


def local_now():
    return datetime.now().astimezone()


def day_start(d, tz):
    return datetime.combine(d, time(0), tz)


def parse(text, end=False, now=None):
    """An aware datetime. end=True turns a whole day into the end of that day."""
    now = now or local_now()
    tz = now.tzinfo
    t = " ".join(str(text).strip().lower().split())
    span = lambda d: day_start(d + timedelta(days=1), tz) if end else day_start(d, tz)  # noqa: E731
    if t == "now":
        return now
    m = re.fullmatch(r"(\d+(?:\.\d+)?)\s*([a-z]+)(?:\s+ago)?", t)
    if m and m.group(2) in UNITS:
        return now - timedelta(minutes=float(m.group(1)) * UNITS[m.group(2)])
    if t == "today":
        return span(now.date())
    if t == "yesterday":
        return span(now.date() - timedelta(days=1))
    m = re.fullmatch(r"(last |this )?([a-z]+)", t)
    if m:
        day = next((i for i, d in enumerate(DAYS) if d.startswith(m.group(2)) and len(m.group(2)) >= 3), None)
        if day is not None:
            today = now.date()
            if m.group(1) == "last ":
                monday = today - timedelta(days=today.weekday() + 7)
                return span(monday + timedelta(days=day))
            return span(today - timedelta(days=(today.weekday() - day) % 7))
    m = re.fullmatch(r"(\d{4})-(\d{1,2})-(\d{1,2})(?:[ t](\d{1,2}):(\d{2}))?", t)
    if m:
        y, mo, d = int(m.group(1)), int(m.group(2)), int(m.group(3))
        if m.group(4):
            return datetime(y, mo, d, int(m.group(4)), int(m.group(5)), tzinfo=tz)
        return span(datetime(y, mo, d).date())
    m = re.fullmatch(r"(\d{1,2}) ([a-z]{3})[a-z]*|([a-z]{3})[a-z]* (\d{1,2})", t)
    if m:
        d = int(m.group(1) or m.group(4))
        mon = (m.group(2) or m.group(3))
        if mon in MONTHS:
            mo = MONTHS.index(mon) + 1
            y = now.year if (mo, d) <= (now.month, now.day) else now.year - 1
            return span(datetime(y, mo, d).date())
    die(f"can't read the time {text!r}: try 3d, 12h, yesterday, monday, last monday, 2026-11-24 or 24 nov")


def window(since=None, until=None, on=None, default_since=None, now=None):
    """(start, end) as aware datetimes; end may be None (until now)."""
    now = now or local_now()
    if on:
        start = parse(on, now=now)
        return start, parse(on, end=True, now=now)
    start = parse(since, now=now) if since else default_since
    end = parse(until, end=True, now=now) if until else None
    if start and end and end <= start:
        die("--until is before --since")
    return start, end


def add_args(p):
    p.add_argument("--since", help="from this time: 3d, 12h, yesterday, monday, last monday, 2026-11-24 ...")
    p.add_argument("--until", help="up to this time (a day means the end of that day)")
    p.add_argument("--on", help="one day: today, yesterday, monday, 2026-11-24 ...")
