"""tasks hours: how long you were in the work voice channel, read on demand from Quark's mod-logs embeds (no tracking, no AI)."""
import datetime
import json
import os
import re
import urllib.error
import urllib.request

core = None

DEFAULT_ME = "1172075433878097930"
UA = "DiscordBot (https://github.com/tasks, 1.0)"


def api_base():
    return os.environ.get("TASKS_DISCORD_API", "https://discord.com/api/v10")


def api_get(path, token):
    req = urllib.request.Request(api_base() + path, headers={"Authorization": f"Bot {token}", "User-Agent": UA})
    for _ in range(3):
        try:
            with urllib.request.urlopen(req, timeout=30) as r:
                return json.load(r)
        except urllib.error.HTTPError as e:
            if e.code == 429:
                import time

                time.sleep(min(10, float(json.loads(e.read() or b"{}").get("retry_after", 2))))
                continue
            core.die(f"Discord answered {e.code} for {path}. The bot needs View Channel and Read Message History on the logs channel.")
        except (urllib.error.URLError, OSError) as e:
            core.die(f"could not reach Discord: {e}")
    core.die("Discord kept rate-limiting the request, try again in a minute")


def guild_id():
    home = os.environ.get("DFILES_HOME") or os.path.join(os.environ.get("LOCALAPPDATA") or os.path.expanduser("~"), "opb", "discord-files")
    try:
        return json.load(open(os.path.join(home, "config.json"), encoding="utf-8-sig"))["guild"]
    except (OSError, KeyError, ValueError):
        core.die("could not read the guild id from dfiles' config.json (run `dfiles fetch` once)")


def iso(ts):
    d = datetime.datetime.fromisoformat(ts.replace("Z", "+00:00"))
    return d if d.tzinfo else d.replace(tzinfo=datetime.timezone.utc)


DUR_UNITS = {"second": 1, "minute": 60, "hour": 3600, "day": 86400, "week": 604800}


def parse_duration(text):
    """'1 hour 20 minutes' -> 4800 seconds"""
    total = 0
    for n, unit in re.findall(r"(\d+)\s*(second|minute|hour|day|week)s?", text.lower()):
        total += int(n) * DUR_UNITS[unit]
    return total


def sessions_from_messages(msgs, user_id, vc_id, now=None):
    """Quark voice embeds -> [(start, end, live)] as aware datetimes. A join with no later leave counts up to now (live)."""
    events = []
    for m in msgs:
        for e in m.get("embeds", []):
            if (e.get("footer") or {}).get("text", "") != f"ID: {user_id}":
                continue
            title, desc = e.get("title") or "", e.get("description") or ""
            if f"<#{vc_id}>" not in desc:
                continue
            when = iso(e.get("timestamp") or m["timestamp"])
            if "voiceChannelLeave" in title or "Left Channel" in title:
                end = when
                t = re.search(r"Joined\*{0,2}:?\*{0,2}\s*<t:(\d+)", desc)
                if t:
                    start = datetime.datetime.fromtimestamp(int(t.group(1)), datetime.timezone.utc)
                else:
                    dur = re.search(r"for ([^\n]+)$", desc.strip())
                    secs = parse_duration(dur.group(1)) if dur else 0
                    start = end - datetime.timedelta(seconds=secs) if secs else None
                events.append(("leave", when, start))
            elif "voiceChannelJoin" in title or "Joined Channel" in title:
                events.append(("join", when, None))
    events.sort(key=lambda x: x[1])
    out = [(s, w, False) for kind, w, s in events if kind == "leave" and s and w > s]
    last_leave = max((w for k, w, _ in events if k == "leave"), default=None)
    joins = [w for k, w, _ in events if k == "join" and (last_leave is None or w > last_leave)]
    if joins:
        out.append((joins[-1], now or datetime.datetime.now(datetime.timezone.utc), True))
    return out


def per_day(sessions):
    """seconds per local calendar day; sessions crossing midnight are split"""
    days = {}
    for start, end, _ in sessions:
        s, e = start.astimezone(), end.astimezone()
        cur = s
        while cur < e:
            nxt = min(e, (cur + datetime.timedelta(days=1)).replace(hour=0, minute=0, second=0, microsecond=0))
            days[cur.date()] = days.get(cur.date(), 0) + (nxt - cur).total_seconds()
            cur = nxt
    return days


def fmt(secs):
    secs = int(round(secs))
    if secs <= 0:
        return "0m"
    h, m = secs // 3600, (secs % 3600) // 60
    return f"{h}h {m:02d}m" if h else f"{m}m"


def fetch_logs(token, channel_id, since):
    msgs, before = [], None
    while True:
        batch = api_get(f"/channels/{channel_id}/messages?limit=100" + (f"&before={before}" if before else ""), token)
        if not batch:
            break
        msgs += batch
        before = batch[-1]["id"]
        if iso(batch[-1]["timestamp"]) < since or len(batch) < 100:
            break
    return msgs


def find_channels(token, cfg):
    h = cfg.get("hours", {})
    chans = api_get(f"/guilds/{guild_id()}/channels", token)
    log = h.get("log_channel") or next((c["id"] for c in chans if c["type"] in (0, 5) and c["name"].strip("-= ").lower().endswith("mod-logs")), None)
    vc = h.get("voice_channel") or next((c["id"] for c in chans if c["type"] == 2 and c["name"].strip("-= ").lower() == "work"), None)
    if not log:
        core.die("no mod-logs channel found (set \"hours\": {\"log_channel\": id} in .tasks.json)")
    if not vc:
        core.die("no voice channel named work found (set \"hours\": {\"voice_channel\": id} in .tasks.json)")
    return log, vc


def bar(secs, per_char=1800):
    return "\u2588" * min(24, int(secs // per_char))


def render(sessions, days_back, now=None):
    paint = core.paint
    today = (now or datetime.datetime.now()).date()
    d = per_day(sessions)
    total = lambda n: sum(d.get(today - datetime.timedelta(days=i), 0) for i in range(n))
    week_start = today - datetime.timedelta(days=today.weekday())
    lines = [paint("Time in the work voice channel", "bold", "cyan") + paint("  (from Quark's mod-logs, as of now)", "gray"), ""]
    live = [s for s in sessions if s[2]]
    if live:
        lines.append(paint(f"  in the channel right now since {live[0][0].astimezone().strftime('%H:%M')} (counted up to now)", "green"))
        lines.append("")
    lines.append(paint("Per day", "bold", "orange"))
    for i in range(days_back):
        day = today - datetime.timedelta(days=i)
        secs = d.get(day, 0)
        label = "today" if i == 0 else "yesterday" if i == 1 else day.strftime("%a %d %b")
        lines.append(f"  {label:<11} {paint(fmt(secs), 'bold', 'white' if secs else 'gray'):<18} {paint(bar(secs), 'teal')}")
    lines += ["", paint("Per week (Mon to Sun)", "bold", "orange")]
    for w in range(4):
        start = week_start - datetime.timedelta(weeks=w)
        secs = sum(d.get(start + datetime.timedelta(days=i), 0) for i in range(7))
        name = "this week" if w == 0 else "last week" if w == 1 else f"{start.strftime('%d %b')} week"
        lines.append(f"  {name:<11} {paint(fmt(secs), 'bold', 'white' if secs else 'gray')}")
    lines += ["", paint("Past N days (today included)", "bold", "orange")]
    for n in (2, 5, 7, 14, 30):
        secs = total(n)
        worked = sum(1 for i in range(n) if d.get(today - datetime.timedelta(days=i), 0) > 0)
        lines.append(f"  {n:>2} days     {paint(fmt(secs), 'bold', 'white' if secs else 'gray'):<18} " + paint(f"avg {fmt(secs / n)}/day" + (f", {fmt(secs / worked)} on the {worked} days you worked" if worked else ""), "gray"))
    return "\n".join(lines)


def cmd_hours(a):
    p = core.Project()
    token = os.environ.get("TASKS_DISCORD_BOT_TOKEN") or core.die("set TASKS_DISCORD_BOT_TOKEN (the bot token)")
    me = p.cfg.get("discord_me", DEFAULT_ME)
    span = max(35, a.days + 2)
    since = datetime.datetime.now(datetime.timezone.utc) - datetime.timedelta(days=span)
    with core.busy("Reading mod-logs"):
        log, vc = find_channels(token, p.cfg)
        msgs = fetch_logs(token, log, since)
    sessions = sessions_from_messages(msgs, me, vc)
    print(render(sessions, a.days))
    if not sessions:
        print()
        print("No voice sessions found in the logs. If you were in the channel, the logs may not reach back that far.")


def setup(core_mod, add):
    global core
    core = core_mod
    sp = add("hours", cmd_hours, "how long you were in the work voice channel: per day, per week, past N days (reads Quark's mod-logs; free)")
    sp.add_argument("--days", type=int, default=7, help="how many days the per-day list shows (default 7)")
