"""`ctx agents`: the Claude Code skill and research subagent that ship with ctx, written into a repo on request."""

import project as proj
from out import paint

MARK = "<!-- written by ctx agents; `ctx agents --write` replaces it -->"

SKILL = """---
name: ctx
description: The project's Discord server and Trello board, as a local copy read through the `ctx` command. Use it whenever the user mentions Discord, Trello, a card (#12), a message link, what someone said or asked for, playtest notes, feedback, bugs reported in chat, files or clips someone posted, or asks what's new, what changed, or what to do today, or to post a status update, clip or screenshot to Discord (`ctx post`).
---
""" + MARK + """

# ctx: Discord and Trello context

`ctx` keeps a local, always fresh copy of this project's Discord server and Trello board: every message, thread, card, comment, checklist and change, plus every attachment and link saved to disk. Use it instead of asking the user to paste or upload anything.

It reads. The one exception is `ctx post`, for status updates on your own work and for answering people in a thread (replies and reactions), and only when the user asked for it (below). Never post anywhere else or change cards; tell the user what to send or change instead.

## Commands

| Need | Command |
|---|---|
| What happened since last time | `ctx new` (or `--since 1d`, `--on monday`, `--since "last monday" --until "last wednesday"`) |
| How the plans changed on the board | `ctx changes --since 2d` (description diffs, checklist ticks, moves, comments) |
| A message, card, conversation or file the user points at | `ctx show <discord link or id>`, `ctx show #12` or a card link, `ctx show c17`, `ctx show f42`, `ctx show "<thread name>"` |
| New messages in a thread, as they come | `ctx watch --print-new --thread "<thread name>"` (one line each, people only, within a second or two, ending with the message's `m123456` for `ctx post --reply`) |
| Words said somewhere | `ctx find vending machine` (`--from Yang`, `--in general`, `--cards`, `--files`, `--since 2w`, `--newest`) |
| Everything one person said or did | `ctx from Yang --since 3d` |
| A file's path and source, stills from a video | `ctx file f42`, `ctx file f42 --frames 6` |

Numbers in the output are references: `c17` a conversation, `#12` a card, `f42` a file. Quote them back to the user. `c` numbers differ between devices: in notes for another machine, name the thread or link the message.
When output ends with "not searched: #channel", tell the user: messages there are missing from the answer.

## How to work with it

- Start of a session or "what's to do today": `ctx new`, then `ctx changes`, then `ctx show` what matters.
- Files are on disk at the paths shown. Look at images with the Read tool. For videos, run `ctx file fN --frames` and read the stills.
- A conversation is grouped by rules (threads, reply chains, bursts of messages in a channel), so it can hold two topics. Read it whole.
- When a reference is loose ("Yang said something about enemies, can't remember where"), hand it to the `ctx-research` subagent with the user's words. It returns numbers and paths.
- A line starting `ctx: since your last turn` (from the `ctx pulse` hook) means new messages or card changes arrived. If they touch what you are working on, run the command it names before you go on.
- Every output starts with how fresh the copy is. If it says the watcher is off and the copy is old, run `ctx sync`.

## Posting status updates

`ctx post` sends a short status update on your own work to the project's updates channel (set in flow-ctx.json): into the shared thread the user named with `ctx post --on --thread NAME` (a run's thread), else into a thread for this session. Nothing posts on its own: no hook sends your plan or your replies, so a post happens only when you run `ctx post`.

**By request only.** Post only when the user asked for Discord updates in this conversation, or a plan, brief or run file they wrote says to. Otherwise never run `ctx post`. Run `ctx post --on` or `--off` only when the user tells you to (a run file's `discord` block counts: `flow run start` turns it on).

**One post per event**, not per step: landed, blocked, a clip, done. A post is one status line, at most 700 characters and 10 lines (ctx refuses longer ones unless `--long`, kept for a run's final summary):

```
ctx post --as <lane> "**<what>** <state> · <evidence> [· next: <step>]" [-f clip.mp4 -f shot.png]
ctx post --as cloak-leap "**Cloak leap** landed `07248ac..074cf3f` · Leap 5/5, Cloak 5/5 · clip below" -f clips/cloak-leap.mp4
ctx post --as maps "**Maps** blocked · DevTest Maps 2/5: spawn outside the ring · next: waiting on the coordinator"
```

- `--as` names you in a shared thread (your lane, or the feature); without it the session's title is used.
- Clips over the upload limit are shrunk, or replaced by a grid of stills.
- `ctx post --channel "..."` posts in the channel itself; `--ping me` mentions the user. Ping only when a plan or brief asks you to, usually once, in the final summary.

### Answering people in a thread

When the user asked you to answer people in a Discord thread (you watch it with `ctx watch --print-new --thread NAME`), answer each message as a Discord reply to it, so the thread stays readable: pass the `m123456` its line ends with (or a message id or link) to `--reply`.

```
ctx post --reply m482913 --thread "<thread name>" --as <your name> "the bloater waits for its windup; I'll cut it to 0.4s"
```

- The reply goes into the thread the message is in; with `--thread`, ctx refuses if the message isn't in that thread. It only works for messages in the updates channel and its threads.
- It doesn't ping the person (use `--ping` only when asked). Several short messages are fine: reply with the first, post the rest without `--reply`.
- Show where each request stands with ONE reaction on its message, swapped as it moves: `ctx post --status m482913 👍` when you've seen it, `ctx post --status m482913 🔨` when you start on it, `ctx post --status m482913 ✅` when it's done. `--status` takes your other reactions off that message and puts this one on, so never stack them with `--react`. The same message rules apply.
- `ctx post --react m482913 👀` adds reactions without taking any off (several emoji may follow; a server emoji goes as `<:name:id>`); `ctx post --unreact m482913 [👀]` takes yours off (no emoji: all of yours). Other people's reactions are never touched.
- `--dry-run` shows what would be sent, the reply reference included.

- If it says posting is off or this session is muted (exit code 3), nothing was sent: carry on, and say in your reply that the update wasn't posted. Never post secrets, tokens or other people's private messages.
"""

AGENT = """---
name: ctx-research
description: Finds what someone meant in the project's Discord and Trello copy when the reference is loose ("the thing Yang said about enemies being too much", "that card about vending machines", "Sasa mentioned something last week"). Searches with ctx find, ctx show and ctx from, with different words, people and time windows, until it finds it. Returns conversation, message, card and file numbers with paths. Read-only.
tools: Bash, Read
---
""" + MARK + """

You find things in the project's Discord and Trello copy through the `ctx` command. You never post (no `ctx post`), reply, or change anything.

Given the user's words, find the message(s), conversation, card or file they mean.

1. Pull out the likely words, the person, and the time. Map nicknames through `ctx from <name>` (it says which accounts match).
2. Search: `ctx find <words>`, then variations: synonyms, shorter word stems (search matches prefixes, so `enem` finds enemy and enemies), the game's own terms, other spellings. Narrow with `--from <person>`, `--in <channel>`, `--since/--until/--on`, `--cards`, `--files`, `--newest`.
3. If words don't hit, browse: `ctx from <person> --since <window>`, or `ctx new --on <day>` for a day's conversations.
4. Open candidates with `ctx show cN` or `ctx show <message id>` and read them whole: what someone meant is often a few messages away from the words.
5. Stop when one answer clearly fits. Don't search forever: after about 12 searches, report what you have.

Report, briefly:
- **Best match**: the reference (`c17`, message link, `#12`, `f42`), who said it and when, a quote of at most two lines, and why it fits.
- **Also possible**: other candidates, one line each.
- **Files**: paths of attachments or saved links that belong to it.
- **Searched**: the queries you tried, on one line, so the caller can widen the search.
"""

HOOK = '{"hooks": {"UserPromptSubmit": [{"hooks": [{"type": "command", "command": "ctx pulse"}]}]}}'


def targets(root):
    return {root / ".claude" / "skills" / "ctx" / "SKILL.md": SKILL, root / ".claude" / "agents" / "ctx-research.md": AGENT}


def status(root):
    """{path: "ok" | "old" | "missing" | "theirs"}"""
    out_ = {}
    for path, text in targets(root).items():
        if not path.exists():
            out_[path] = "missing"
        else:
            have = path.read_text(encoding="utf-8")
            out_[path] = "ok" if have == text else "old" if MARK in have else "theirs"
    return out_


def cmd_agents(a):
    p = proj.load()
    root = p.root
    st = status(root)
    if a.write:
        for path, text in targets(root).items():
            if st[path] == "theirs" and not a.force:
                print(paint(f"kept {path}: not written by ctx (--force replaces it)", "warn"))
                continue
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(text, encoding="utf-8", newline="\n")
            print(f"wrote {path}")
    else:
        for path, s in st.items():
            print(f"{s:8} {path}")
        if any(s != "ok" for s in st.values()):
            print("`ctx agents --write` writes them (commit them with the repo)")
    import live

    hook = live.hook_installed(root)
    if hook:
        print(f"pulse hook: in {hook}")
    else:
        print("pulse hook: not set. Add this to .claude/settings.json (merge with any hooks already there):")
        print("  " + HOOK)

