# ctx (flow-ctx)

`ctx` keeps an always up-to-date local copy of a project's Discord server and Trello board, so you and your agents can pull any message, card, file or link with its context. No copy and paste, and no downloading or uploading by hand.

It reads, and never changes anything on Discord or Trello: card updates stay with you. The one thing it sends is agents' posts, with `ctx post`, to one channel you pick and its threads, and only from a device where you turned it on: status updates, and answers to people in those threads when you ask an agent to. The design is in [docs/PLAN.md](docs/PLAN.md).

## What it does

- **Everything, kept fresh.** It copies every channel, thread (archived ones too) and forum post the bot can read, plus every card, checklist, comment and the board's full change history. A background watcher keeps it current while you use ctx (under rokit, run `ctx watch` in a terminal of its own; rokit doesn't let it start in the background): new Discord messages arrive over the gateway within a second or two, and every 30 seconds it also checks for anything the gateway missed and for card changes. Every output starts with how fresh the copy is.
- **Everything on disk.** Attachments and links are downloaded:
  - Google Docs, Sheets and Slides are exported.
  - YouTube, Medal, Streamable and Twitch videos are downloaded with yt-dlp, if it's installed (`winget install yt-dlp.yt-dlp`). When a video download fails, ctx updates yt-dlp (winget's copy with `winget upgrade`, any other with `yt-dlp -U`), at most once a day, and tries again.
  - Any other page is saved as its title and text.

  Each file sits next to a `.ctx.json` saying where it came from. Videos can be compressed per project; that's off by default.
- **Context, not lines.** Messages are grouped into conversations (`c17`). Every reference you have works with `ctx show`: a Discord link, a card link, `#12`, `c17`, `f42`, or a thread's name. Conversation numbers are per device (the same thread can be `c51` on one machine and `c319` on another), so notes meant for another machine name the thread or link the message.

## Commands

While channels the copy had are no longer listed by Discord (deleted, or the bot lost access), `ctx sync` says so when it happens and `ctx new`, `find`, `from` and `show` end with what they couldn't search.

All reading commands take `--since`, `--until` and `--on`, with values such as `3d`, `12h`, `yesterday`, `monday`, `last monday`, `2026-11-24` or `24 nov`. So Monday to Wednesday last week is `--since "last monday" --until "last wednesday"`.

| Command | What it gives |
|---|---|
| `ctx new` | What happened since the last `ctx new`, by conversation (who, where, how many messages and files, whether it mentions you), plus the cards that changed |
| `ctx changes` | Plan changes on the board: description edits with the old and new text, checklist ticks, moves, comments |
| `ctx show <ref>` | One thing with its surroundings: a message in its conversation, a card with checklist, comments, history and linked messages, a whole conversation, or a file |
| `ctx find <words>` | Search messages, cards, comments and saved links and documents (`--from`, `--in`, `--cards`, `--files`, `--newest`) |
| `ctx from <person>` | Everything one person said or changed (the last 7 days by default) |
| `ctx file f42` | A file's path and source; `--open`, `--folder`, `--frames 6` for stills from a video |
| `ctx sync` | Sync by hand (rarely needed); `--full` reads all history again |
| `ctx watch` | The background watcher (`--status`, `--stop`). It starts on its own, except under rokit, whose job ends it with the command: there, leave `ctx watch` running in a terminal. Every command still syncs first, so reads stay fresh without it. `--print-new` prints a line per new message from a person as it arrives (`--thread <name>` for one thread, `--minutes N` to stop), ending with its `m123456` for `ctx post --reply`: for an agent's Monitor |
| `ctx pulse` | One line on what changed since an agent's last turn, for a Claude Code hook |
| `ctx agents --write` | Writes the `ctx` skill and the `ctx-research` subagent into the repo's `.claude/` |
| `ctx post` | Agents' status updates, clips and screenshots to the updates channel (see below) |
| `ctx setup` | Checks the repo and device and prints the command for each missing step, including channels in the copy that Discord no longer shows the bot |
| `ctx token set NAME` | Saves the bot token or Trello keys in Windows Credential Manager |

## Posting agent updates

Leave sessions running overnight and follow them on Discord. Off on every device until you turn it on there.

```json
"post": {"channel": "dev-log"}
```

in `flow-ctx.json`, then give the bot View Channel, Send Messages, Attach Files, Create Public Threads, Send Messages in Threads and Add Reactions in that channel (`ctx setup` checks it).

```powershell
ctx post --on 12h                      # each Claude Code session gets its own thread, named after it
ctx post --on 12h --thread "patch 0.4" # or every session shares one thread, each message tagged with its session
ctx post --off
ctx post --status                      # on or off, the channel, muted sessions
```

Agents post with `ctx post "text" -f clip.mp4 -f shot.png` (`--channel` for the channel itself, `--ping me` to mention you). Videos over the server's upload limit (10 MB, more with boosts) are shrunk with ffmpeg; if that can't get them under, a 3x3 grid of stills goes instead, with the path of the full file. Pings go only to people `--ping` names; `@everyone` and roles never ping.

To answer someone, an agent replies to their message: `ctx post --reply m482913 "text"` takes the `m123456` a `ctx watch --print-new` line ends with (or a message id or link) and sends a Discord reply in the thread that message is in. The message must be in the updates channel or one of its threads (and in `--thread`, if given). The reply doesn't ping its author; with several messages only the first is the reply. `--dry-run` shows the reply reference.

`ctx post --react m482913 👍 ✅` adds reactions to a message instead (the same m-number, id or link, and the same channel rule; a server emoji goes as `<:name:id>`).

To show where a request stands, an agent keeps one reaction on its message and swaps it: `ctx post --status m482913 🔨` takes the bot's other reactions off that message and puts 🔨 on (👍 seen → 🔨 working → ✅ done). `ctx post --unreact m482913 [👍]` only takes the bot's own reactions off (no emoji: all of them). Other people's reactions are never touched.

Hooks post without the agent doing anything: each plan step started and finished (the Claude desktop app's task list, or TodoWrite), the end of each turn with its last message, and permission waits. Add to `.claude/settings.json`:

```json
{"hooks": {
  "PostToolUse": [{"matcher": "mcp__ccd_turn__update_plan|TodoWrite", "hooks": [{"type": "command", "command": "ctx post --hook"}]}],
  "Stop": [{"hooks": [{"type": "command", "command": "ctx post --hook"}]}],
  "Notification": [{"hooks": [{"type": "command", "command": "ctx post --hook"}]}]
}}
```

## Install (rokit)

In the project's `rokit.toml`:

```toml
[tools]
ctx = "riesegarder/flow-ctx@0.7.1"
```

```powershell
rokit install
```

It's one exe on the Python standard library, and it talks to the Discord and Trello APIs directly. Two tools are optional: yt-dlp for video links (`winget install yt-dlp.yt-dlp`), and ffmpeg for video compression and stills (`winget install Gyan.FFmpeg`).

## Set up a project

```powershell
ctx setup
```

Follow its TODO lines. In short:

1. Add `flow-ctx.json` to the repo root and commit it:

   ```json
   {
     "discord": {"guild": "<server id>", "token": "zgg", "exclude": []},
     "trello": {"board": "<board short link>"},
     "people": {"Yang": ["Solin", "solin_dev"]},
     "me": "Riese"
   }
   ```

   - `ctx setup` lists the servers the bot is in and your boards, with their ids.
   - `exclude` takes channel names or ids; excluding a category also excludes its channels.
   - `people` gives one person several names.
   - `me` makes `ctx new` flag the conversations that mention you.

2. Create a bot at discord.com/developers and turn on **Message Content Intent**. Server Members Intent is optional and only adds nicknames. Invite the bot with **View Channel** and **Read Message History**, which is all it needs; `ctx setup` prints the invite link.

3. Save the secrets on each device:

   ```powershell
   ctx token set zgg
   ```

   ```powershell
   ctx token set trello-key
   ```

   ```powershell
   ctx token set trello-token
   ```

   The bot token is looked up in this order:
   - Credential Manager `flow-ctx:<token>`
   - `"token_cmd"`, a password manager command, cached after its first use
   - the environment variable named by `"token_env"` (default `CTX_DISCORD_TOKEN`)

   Trello falls back to `TRELLO_API_KEY` and `TRELLO_TOKEN`.

4. Run the first sync. It reads the whole history and downloads every file, so it can take a while. After that the watcher keeps the copy current.

   ```powershell
   ctx sync
   ```

5. For agents:

   ```powershell
   ctx agents --write
   ```

   Then add the pulse hook to `.claude/settings.json`; `ctx agents` prints the snippet.

## Settings

Everything except `discord` and `trello` is optional.

```json
{
  "discord": {"guild": "...", "token": "zgg", "token_cmd": null, "token_env": null, "exclude": []},
  "trello": {"board": "..."},
  "people": {},
  "me": null,
  "conversation_gap_minutes": 30,
  "files": {"download": true, "compress": null},
  "watch": {"every_seconds": 30, "idle_hours": 2, "auto": true, "gateway": true}
}
```

`watch.gateway: false` turns off the live connection to Discord; the watcher then only polls every 30 seconds.

`files.compress` applies to videos only:
- `{"max_mb": 50}` aims for a file size.
- `{"max_height": 1080}` caps the resolution.
- `{"min_height": 720, "max_mb": 50}` shrinks to the size, but never below 720p.

## Where things live

```
<repo>/
  flow-ctx.json     settings, committed (no secrets)
  .flow-ctx/        the copy; ignores itself in git, shared by every worktree of the repo
    ctx.db          SQLite: messages, threads, users, cards, history, conversations, files, search index
    files/          downloads by month and channel, each with a .ctx.json beside it
    state.json      last `ctx new` / `ctx changes`, agents' pulse
    watch.log       what the watcher did
```

## Development

```powershell
python -m unittest discover -s tests
```

```powershell
python build.py
```

The tests run the sync against in-memory Discord and Trello fakes that copy the real paging and rate-limit behaviour, then read the result through the real commands. `build.py` makes `dist/flow-ctx.exe` and the release zip with Nuitka; it needs `pip install nuitka ordered-set zstandard` and a C compiler (Visual Studio Build Tools; Nuitka offers to download one otherwise). The exe unpacks once per version into `%LOCALAPPDATA%\flow-ctx\<version>` and starts from there after, so a command takes well under a second. Pushing a `v*` tag that matches `VERSION` in `src/ctx.py` builds Windows, Linux and macOS and publishes the release.

Versions up to 0.1.x were the older `tasks` and `dfiles` tools; they stay available under the `v0.1.0` tag.
