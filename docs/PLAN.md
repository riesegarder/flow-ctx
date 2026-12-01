# ctx: plan

## The problem

Work comes in from everywhere: Discord channels and threads (often just general), Trello cards, comments and checklists, files and links posted along the way. Clients and teammates shouldn't have to follow rules about where things go; they say what they want however they like. Plans also change after the fact, e.g. playtest notes from Yang (Solin) and Zentus that change tasks you already finished.

So at the start of a session, and during it, you and the agent need:
- what's new and what changed in the plans,
- anything you point at loosely ("this message", "that card", "Yang said something about this somewhere"), found and shown with its surroundings,
- every file and link already on disk, never downloaded or uploaded by hand.

## What the tool is

`ctx` is a command line tool that keeps an up-to-date local copy of a project's Discord server and Trello board, and lets you or an agent pull any part of it with its context. It reads. It never replies or changes cards: that stays with you. The one exception is `ctx post` (0.3.0): agents' status updates to one channel, only from a device where the user turned it on. It doesn't summarise, plan, or remember sessions either. The agent does the thinking, your memory repo keeps decisions, and ctx keeps the reference.

It is generic: Discord and Trello for now, nothing Roblox-specific. One project at a time, set per repo.

## Principles

- **Everything, by default.** Every channel, thread and forum post the bot can see, every card, comment and checklist. Config can exclude channels; it never has to opt them in.
- **Everything on disk.** Attachments and links are downloaded, nothing skipped for size. Videos can be compressed per project (off by default). Each file keeps where it came from.
- **Context, not lines.** Results come with the conversation around them, the card they belong to, and what links to them.
- **Read only.** No command changes anything on Discord or Trello.
- **Same output for you and agents.** Coloured in a terminal, plain Markdown with local file paths when an agent or a pipe reads it.
- **Polite.** Respects Discord and Trello rate limits; a long first sync is slow but never gets the bot limited.

## Commands

All reading commands accept `--since` and `--until` (`3d`, `12h`, `2026-11-24`, `yesterday`, `monday`, `last monday`) and `--on <day>`. So "Monday to Wednesday last week" is `--since "last monday" --until "last wednesday"`.

| Command | What it gives |
|---|---|
| `ctx new [--since]` | What happened since the last `ctx new` (by you or an agent), or since the given time, grouped by conversation: who, where, how many messages, files. Cards created or changed. |
| `ctx changes [--since]` | Plan changes on the board: description edits (old vs new), checklist items added, ticked or removed, moves between lists, new comments. |
| `ctx show <anything>` | One thing with its surroundings. See below. |
| `ctx find <words> [--from X] [--in X] [--files] [--cards]` | Plain-text search over messages, cards, comments, and the text of saved links and documents. Each hit shows a few lines around it and its number. |
| `ctx from <person>` | Everything one person said or changed in the time window. People can have several names (Yang = Solin), set in the config. |
| `ctx file <f42> [--open] [--folder] [--frames]` | A file's local path and source; open it, show it in Explorer, or pull a few stills from a video. |
| `ctx sync` | Refresh by hand (rarely needed, see "Staying live"). `--full` re-reads all history. |
| `ctx pulse` | One line on what changed since the last pulse, or nothing. For the agent hook. |
| `ctx setup` | Checks this repo and device (config, bot token, bot permissions per channel, Trello key, ffmpeg) and prints the command for each missing step. |

`ctx show` takes whatever reference you have:

| Given | Shows |
|---|---|
| a Discord message link or id | the message, its conversation (reply chain, thread, the messages around it), its files with paths, the cards that link to it |
| a Trello card URL or `#69` | card, checklist, comments, its change history, the Discord messages it links, its files |
| `f42` (a file) | path, original link, the message or card it came from, who and when, and that conversation |
| `c17` (a conversation) | the whole conversation, e.g. one evening's playtest notes in general |

Meaning-based search ("the thing about enemies being too much") is not in the tool. A small skill ships with it: a research subagent that loops over `ctx find`, `ctx show` and `ctx from` until it finds what was meant, and returns numbers and paths.

### Example: the ZGG morning

You: "update the docs from the playtest notes, then let's do the tasks."
The agent runs `ctx new --since 1d` and `ctx changes --since 1d`, sees conversation `c17` in general (Yang and Zentus, 34 messages, 6 clips) and three edited cards, runs `ctx show c17`, opens the clips' stills and images from their paths, updates DESIGN.md, then works the cards. You never paste or download anything. Ticking the cards and replying on Discord stays with you.

## How it works

### Sync

- **Discord**: the Discord API directly with the project's bot token: messages 100 per call, threads (active, archived) and forum posts. Every response's rate-limit headers (calls left, reset time) set the pace, and a "too many requests" answer waits the time Discord gives. First sync reads the full history of every channel and thread (archived ones too), a few channels at a time, and is resumable: each channel remembers its last message. Later syncs read only new messages, plus the last 7 days again to pick up edits and deletions. Channels the bot can't read are listed by `ctx setup` with the permission to give.
- **Trello**: the Trello API directly with your key and token: cards, comments, checklists and attachments, plus the board's action history (what changed, from what, to what, by whom). Stays under Trello's limit of about 100 calls per 10 seconds per token.
- **Files and links**: downloaded a few at a time. Anything that fails is retried on later syncs and listed by `ctx setup`.

### Links

Every link in a message, card or comment goes through a handler:

| Link | Saved as |
|---|---|
| Discord message link | resolved to that message in the copy |
| Trello card or board link | resolved to that card |
| Direct file or image | downloaded |
| Google Docs / Sheets / Slides | exported (docx/pdf + text) when shared by link; private ones are listed as "needs access" (sign-in later) |
| YouTube, Medal, Streamable, other video | downloaded with yt-dlp |
| Any other page | its title and text |

### Files

- No compression by default. Per project, `"files": {"compress": ...}` turns it on for videos, aiming for a file size (`{"max_mb": 50}`), a maximum quality (`{"max_height": 1080}`) or a minimum quality (`{"min_height": 720, "max_mb": 50}`: shrink to the size, never below 720p). Other files are always kept as they are.
- Each file has a sidecar record: original URL, source (message or card), author, time, conversation, original size, whether it was compressed.
- Stills from videos are made when asked (`ctx file f42 --frames`) and kept.

### Conversations

Clients post anywhere, so the tool groups messages itself, by fixed rules (no AI), in this order:

1. **Threads and forum posts** are one conversation each.
2. **Replies** join the conversation of the message they reply to, even across a long gap.
3. **Bursts**: in an ordinary channel, a message joins the channel's current conversation unless the channel was quiet longer than the gap (default 30 minutes, `"conversation_gap_minutes"` in the config); then it starts a new one.
4. **Links** between messages, or to cards, don't merge conversations; `ctx show` lists them as "links to / linked from".

A conversation's number comes from its first message, so it stays the same as the conversation grows. Each gets a header: channel, people, time span, message and file counts. Two topics discussed at once in one channel end up in one conversation; the agent reads it whole, and splitting by meaning is the research subagent's job.

### Staying live

- **Watcher**: `ctx watch` runs in the background per project, started by the first `ctx` command in the repo and stopping after a couple of idle hours. Every ~30 s it asks Discord for the channel list and active threads (two calls that report each channel's newest message) and fetches only channels with something new; Trello is one call for actions newer than the last one seen. Files download as they arrive. Every 10 minutes it re-reads the last few days for edits and deletions. Far under both rate limits. (A live Discord gateway connection would make it instant; polling first, gateway only if 30 s turns out too slow.)
- **Freshness line**: every output starts with `synced 12:04:31 (8s ago) · watcher on`. Without a watcher, a command does the quick check itself first (a second or two), so output is never silently stale.
- **Between agent turns**: `ctx pulse` prints one line only when something changed since the agent's last turn ("3 new messages in general (Yang), card #12 checklist changed"). It's meant for a Claude Code hook that runs before every turn, so an agent holding an older view of a conversation knows to look again. It reads only the local copy, so it's instant. `ctx setup` prints the hook snippet for the project's `.claude/settings.json`.

### Storage

```
<repo>/
  flow-ctx.json        committed settings
  .flow-ctx/           ignores itself (its own .gitignore), found from any worktree through git
    ctx.db             messages, cards, history, files, links, conversations, full-text index, sync checkpoints
    files/             downloads, by month and source
    state.json         last `ctx new`, last pulse
```

Sync checkpoints live in ctx.db and are committed with each page of messages, so a stopped sync never loses or repeats work.

`flow-ctx.json`:

```json
{
  "discord": {"guild": "<server id>", "token": "zgg", "exclude": []},
  "trello": {"board": "<board id>"},
  "people": {"Yang": ["Solin", "solin_dev"], "Zentus": ["zen", "zenny"]},
  "files": {"compress": null},
  "conversation_gap_minutes": 30
}
```

Secrets are never in it: the bot token and Trello key come from Windows Credential Manager (`ctx token set zgg`), a password manager command, or environment variables, as built today.

## Install

Pinned per repo with rokit as `ctx = "riesegarder/flow-ctx@x.y.z"`. One exe, standard library only, talking to the Discord and Trello APIs directly: no DiscordChatExporter, no `trello` CLI. yt-dlp is bundled inside the exe for video links. ffmpeg is the one optional outside tool, needed only when a project turns on compression or asks for video stills; `ctx setup` mentions it then.

## What carries over, what goes

- **Kept and reworked**: the SQLite index, Trello reads, file downloads, ffmpeg compression, token storage, setup checklist, rate-limit handling.
- **Dropped**: every command that changes Trello or Discord (submit, check, move, replies), triage/feed/blocked/end, intake and reviews (`claude -p`), mentions, hours, the `tasks` and `dfiles` names and shims.
- **wanted-opb**: keeps using today's `tasks` and `dfiles` until ctx is ready; then its archive is moved into `.flow-ctx/` (backup kept until you confirm) and the pin switches to `ctx`. Since actions are dropped, card updates and Discord replies there are by hand (or the `trello` CLI) after the switch.

## Build order

1. **Core**: repo root and config, storage, Discord sync of all channels (resumable, rate-limited), Trello sync with history, `ctx sync` and `ctx setup`.
2. **Reading**: `find`, `show`, `from`, `new`, `changes` with time ranges; Markdown output for agents; conversation grouping.
3. **Live**: the watcher, the freshness line, `ctx pulse` and its hook.
4. **Files and links**: downloads with sidecars, link handlers, ffmpeg compression, `ctx file` with frames.
5. **Agents**: the ctx skill and the research subagent.
6. **Projects**: ZGG first (fresh, new bot), then wanted-opb moved over.

Steps 1 to 5 are built (0.2.0). A few things work differently from what's written above:

- Google Drive file links are downloaded as files.
- `ctx agents --write` puts the skill and subagent into a repo.
- `"me"` in the config flags conversations that mention you.
- `"files": {"download": false}` turns downloads off for a project.
- wanted-opb's old archive isn't moved: ctx downloads everything again into `.flow-ctx/`, so the old folder stays as the backup until you delete it.

## Decided

- `ctx new` moves its "since" forward on every run; `--since` reaches further back.
- Compression off by default; per project by size, maximum or minimum quality.
- Private Google Docs: "needs access" for now.
- Read only; no Discord or Trello changes from the tool.
- No outside tools except optional ffmpeg: Discord and Trello APIs are called directly, yt-dlp is bundled.
