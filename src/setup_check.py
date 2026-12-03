"""ctx setup: checks what this repo and this device still need and prints the command for each missing step.
It reads (the config, Credential Manager, the Discord and Trello APIs) and changes nothing."""
import shutil
from pathlib import Path

import net
import project as proj
import secret
from discord_sync import CATEGORY, HAS_MESSAGES, NEEDED, base_permissions, channel_permissions, excluded_ids, missing
from out import n, paint

INVITE_PERMS = sum(NEEDED)  # View Channel + Read Message History: all a read-only bot needs
MESSAGE_CONTENT = (1 << 18) | (1 << 19)
MEMBERS = (1 << 14) | (1 << 15)


class Steps:
    def __init__(self):
        self.todo = 0

    def head(self, text):
        print("\n" + paint(text, "head"))

    def step(self, state, text, how=()):
        """state: True done, False to do, None optional."""
        mark = {True: paint("ok  ", "ok"), False: paint("TODO", "bad"), None: paint("opt ", "dim")}[state]
        print(f"  {mark} {text}")
        if state is not True:
            self.todo += state is False
            for line in how:
                print("         " + (paint(line[2:], "cmd") if line.startswith("$ ") else line))
        return state


def main():
    s = Steps()
    print(paint("ctx setup", "head") + f"  (checking {Path.cwd()}; nothing is changed)")
    path = proj.find_config()

    s.head("1. The project")
    if not s.step(bool(path), f"settings: {path}" if path else f"{proj.CONFIG} in the repo root (committed)",
                  [f"create {proj.CONFIG} in the repo root with:", *proj.SAMPLE.splitlines(),
                   "the steps below find the ids for you"]):
        p = None
        dcfg, tcfg = {}, {}
    else:
        p = proj.Project(path)
        dcfg, tcfg = p.discord, p.trello
        print(paint(f"         the copy lives in {p.data} (ignores itself in git)", "dim"))

    s.head("2. Discord")
    kind, detail = secret.source(dcfg)
    name = dcfg.get("token") or "<name>"
    have_token = s.step(bool(kind), f"bot token: {detail}" if kind else "bot token on this device", [
        "make a bot: discord.com/developers/applications > New Application > Bot > Reset Token, copy it",
        "on the same page turn on Message Content Intent (and Server Members Intent for nicknames)",
        *([] if dcfg.get("token") else [f'set "token": "<name>" under "discord" in {proj.CONFIG} (e.g. the project name)']),
        f"$ ctx token set {name}",
        f'(or "token_cmd": "<password manager command>" under "discord", or the env var {secret.env_name(dcfg)})'])
    if have_token:
        discord(s, secret.bot_token(dcfg), dcfg)

    s.head("3. Trello")
    if p and not tcfg.get("board"):
        s.step(None, "Trello is optional: this project reads Discord only",
               [f'to add a board later: "trello": {{"board": "<short link>"}} in {proj.CONFIG} (`ctx setup` then lists your boards)'])
        tcfg = None
    have_keys = tcfg is not None
    for which in secret.TRELLO if have_keys else ():
        src = secret.trello_source(which)
        have_keys &= bool(s.step(bool(src), f"{which}: {src}" if src else f"{which} on this device",
                                 ["get both at trello.com/power-ups/admin (a Power-Up's API key, then Token)", f"$ ctx token set {which}"]))
    if have_keys:
        trello(s, tcfg)

    s.head("4. The copy")
    if p and p.db_path.exists():
        import store

        con = store.connect(p.db_path)
        last = {r[0]: r for r in con.execute("SELECT source, MAX(finished), ok FROM syncs WHERE finished IS NOT NULL GROUP BY source")}
        msgs = con.execute("SELECT COUNT(*) FROM d_messages").fetchone()[0]
        cards = con.execute("SELECT COUNT(*) FROM t_cards").fetchone()[0]
        from view import stamp

        s.step(bool(last), "synced: " + ", ".join(f"{k} {stamp(v[1])}" for k, v in last.items())
               + f" · {n(msgs)} messages, {n(cards)} cards", ["$ ctx sync"])
        part = con.execute("SELECT COUNT(*) FROM d_channels WHERE readable=1 AND gone=0 AND backfill_done=0 AND type IN (0,2,5,10,11,12,13)").fetchone()[0]
        if part:
            s.step(False, f"{n(part)} channels still have older history to read (a sync was stopped)", ["$ ctx sync"])
    else:
        s.step(False, "first sync (the whole history; slow once, quick after)", ["$ ctx sync"])
    if p and p.db_path.exists():
        import live

        con2 = store.connect(p.db_path)
        s.step(True if live.watcher_on(con2) else None, "watcher keeping the copy live" if live.watcher_on(con2) else
               "watcher (starts on its own with the next ctx command; `ctx watch --status`)", [])

    s.head("5. Agents (optional)")
    if p:
        import agents
        import live

        st = agents.status(p.root)
        s.step(True if all(v == "ok" for v in st.values()) else None, "ctx skill and ctx-research subagent in .claude/",
               ["$ ctx agents --write", "(then commit .claude/skills/ctx and .claude/agents/ctx-research.md)"])
        hook = live.hook_installed(p.root)
        s.step(True if hook else None, f"pulse hook: {hook}" if hook else "pulse hook (tells agents what changed between turns)",
               ["add to .claude/settings.json (merge with hooks already there):", "  " + agents.HOOK])
    comp = p and (p.config.get("files") or {}).get("compress")
    if comp:
        s.step(bool(shutil.which("ffmpeg")), "ffmpeg on PATH (video compression is on in this project)", ["$ winget install Gyan.FFmpeg"])
    s.step(True if shutil.which("yt-dlp") else None, "yt-dlp on PATH (saves YouTube, Medal, Twitch... videos linked in chat; "
           "ctx updates it when downloads fail)", ["$ winget install yt-dlp.yt-dlp"])

    s.head("6. Posting agent updates (optional)")
    if p:
        posting(s, p, have_token and secret.bot_token(dcfg))

    print()
    if s.todo:
        print(paint(f"{s.todo} step(s) to do. Run `ctx setup` again after each one.", "bad"))
    else:
        print(paint("All set.", "ok"))


def discord(s, token, dcfg):
    api = net.Discord(token)
    try:
        me = api.get("/users/@me")
    except net.ApiError as e:
        s.step(False, f"Discord accepts the token ({e.status})", [f"the token is wrong or was reset: $ ctx token set {dcfg.get('token') or '<name>'}"])
        return
    s.step(True, f"token works: bot {me.get('username')} ({me['id']})")
    try:
        app = api.get("/applications/@me")
        flags = int(app.get("flags") or 0)
    except net.ApiError:
        flags = None
    if flags is not None:
        s.step(bool(flags & MESSAGE_CONTENT), "Message Content Intent on (without it, message text comes back empty)",
               [f"discord.com/developers/applications/{me['id']}/bot > Message Content Intent"])
        s.step(True if flags & MEMBERS else None, "Server Members Intent (only for nicknames)",
               [f"discord.com/developers/applications/{me['id']}/bot > Server Members Intent"])
    invite = f"https://discord.com/oauth2/authorize?client_id={me['id']}&scope=bot&permissions={INVITE_PERMS}"
    guilds = api.get("/users/@me/guilds")
    g = str(dcfg.get("guild") or "")
    if not g:
        s.step(False, 'Discord server set ("guild" under "discord")',
               [f'the bot is in: {", ".join(x["name"] + " = " + x["id"] for x in guilds)}' if guilds else "the bot is in no server yet; invite it:",
                *([] if guilds else [invite]), f'set "guild": "<id>" under "discord" in {proj.CONFIG}'])
        return
    if not any(str(x["id"]) == g for x in guilds):
        s.step(False, f"the bot is in server {g}", ["invite it (read-only permissions):", invite,
                                                     *(["or the id is wrong; the bot is in: " + ", ".join(x["name"] + " = " + x["id"] for x in guilds)] if guilds else [])])
        return
    guild = api.get(f"/guilds/{g}")
    member = api.get(f"/guilds/{g}/members/{me['id']}")
    channels = api.get(f"/guilds/{g}/channels")
    base = base_permissions(guild, member)
    skip = excluded_ids(channels, dcfg.get("exclude"))
    rows = [c for c in channels if c["type"] in HAS_MESSAGES and str(c["id"]) not in skip]
    blocked = [(c, missing(channel_permissions(base, c, member, g))) for c in rows]
    blocked = [(c, m) for c, m in blocked if m]
    s.step(True, f"in server {guild.get('name')} · {len(rows)} channels" + (f", {len(skip)} excluded" if skip else ""))
    cats = {str(c["id"]): c.get("name") for c in channels if c["type"] == CATEGORY}
    p = proj.load()
    if p.db_path.exists():
        import store

        lost = store.lost_channels(store.connect(p.db_path), {int(c["id"]) for c in channels})
        s.step(not lost, "every channel in the copy is still listed" if not lost else
               f"{len(lost)} channel{'s' if len(lost) != 1 else ''} in the copy that Discord no longer shows the bot",
               [f"#{x['name']}" for x in lost[:20]] + (["deleted, or the bot's role lost View Channel on them "
                                                        "(Server Settings > Roles, or the channel's permissions)"] if lost else []))
    s.step(not blocked, "the bot can read every channel it sees" if not blocked else f"{len(blocked)} channels the bot can't read",
           [f"#{c.get('name')}" + (f" (in {cats[str(c.get('parent_id'))]})" if str(c.get("parent_id")) in cats else "")
            + f": needs {', '.join(m)}" for c, m in blocked[:20]]
           + ([f"... and {len(blocked) - 20} more"] if len(blocked) > 20 else [])
           + ["give the bot's role View Channel + Read Message History there (or server-wide),",
              'or list channels it should skip under "discord": {"exclude": [...]}'])


def posting(s, p, token):
    import json

    import post

    pc = p.config.get("post") or {}
    if not pc.get("channel"):
        s.step(None, "a channel for agents' status updates, clips and screenshots (`ctx post`)",
               [f'"post": {{"channel": "<channel name>"}} in {proj.CONFIG}'])
        return
    want = str(pc["channel"]).lstrip("#")
    if token:
        api = net.Discord(token)
        g = p.discord.get("guild")
        try:
            me = api.get("/users/@me")
            guild, member = api.get(f"/guilds/{g}"), api.get(f"/guilds/{g}/members/{me['id']}")
            chans = api.get(f"/guilds/{g}/channels")
        except net.ApiError as e:
            s.step(False, f"read the server to check #{want} ({e.status})", [])
            return
        c = next((x for x in chans if str(x["id"]) == want or (x.get("name") or "").lower() == want.lower()), None)
        if not s.step(bool(c) and c["type"] in post.TEXT_CHANNELS | post.FORUMS, f"channel #{want}",
                      [f"make a text or forum channel #{want}, or fix \"post\" in {proj.CONFIG}"]):
            return
        lacks = post.channel_problems(base_permissions(guild, member), c, member, g)
        s.step(not lacks, f"the bot can post in #{c.get('name')}" if not lacks else f"the bot can't post in #{c.get('name')}: needs {', '.join(lacks)}",
               [f"#{c.get('name')} > Edit Channel > Permissions > add the bot's role, allow: {', '.join(lacks)}"])
    on = post.State(p).is_on()
    s.step(True if on else None, "posting on on this device" if on else "posting is off on this device (on for the night: `ctx post --on 12h`)", [])
    hooked = post.hooks_installed(p.root)
    s.step(True if set(post.HOOKS) <= set(hooked) else None,
           "post hooks: plan steps, turn ends, permission waits" + (f" ({', '.join(hooked)})" if hooked else ""),
           ["add to .claude/settings.json (merge with hooks already there):", "  " + json.dumps({"hooks": post.HOOKS})])
    s.step(True if shutil.which("ffmpeg") else None, "ffmpeg (shrinks clips over Discord's upload limit)", ["$ winget install Gyan.FFmpeg"])


def trello(s, tcfg):
    api = net.Trello(secret.trello("trello-key"), secret.trello("trello-token"))
    b = tcfg.get("board")
    if b:
        try:
            board = api.get(f"/boards/{b}", fields="name,url")
            s.step(True, f"board: {board.get('name')} ({board.get('url')})")
            return
        except net.ApiError as e:
            s.step(False, f"board {b} readable ({e.status})", ["the id is wrong, or the Trello account behind the token can't see it"])
    try:
        boards = api.get("/members/me/boards", filter="open", fields="name,shortLink")
    except net.ApiError as e:
        s.step(False, f"Trello accepts the key and token ({e.status})", ["$ ctx token set trello-key", "$ ctx token set trello-token"])
        return
    if not b:
        s.step(False, 'Trello board set ("board" under "trello")',
               ["your boards: " + ", ".join(f"{x['name']} = {x['shortLink']}" for x in boards[:30]),
                f'set "trello": {{"board": "<short link>"}} in {proj.CONFIG}'])

