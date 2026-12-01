# ctx (flow-ctx)

`ctx` keeps an always up-to-date local copy of a project's Discord server and Trello board, so you and your agents can pull any message, card, file or link with its context. No copy and paste, and no downloading or uploading by hand.

It only reads. Nothing on Discord or Trello is ever changed: replies and card updates stay with you. The design is in [docs/PLAN.md](docs/PLAN.md).

## What it does

- **Everything, kept fresh.** It copies every channel, thread (archived ones too) and forum post the bot can read, plus every card, checklist, comment and the board's full change history. A background watcher checks for new messages and card changes about every 30 seconds while you use ctx. Every output starts with how fresh the copy is.
- **Everything on disk.** Attachments and links are downloaded:
  - Google Docs, Sheets and Slides are exported.
  - YouTube, Medal, Streamable and Twitch videos are downloaded with the bundled yt-dlp.
  - Any other page is saved as its title and text.

  Each file sits next to a `.ctx.json` saying where it came from. Videos can be compressed per project; that's off by default.
- **Context, not lines.** Messages are grouped into conversations (`c17`). Every reference you have works with `ctx show`: a Discord link, a card link, `#12`, `c17` or `f42`.

## Commands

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
| `ctx watch` | The background watcher; it starts on its own (`--status`, `--stop`) |
| `ctx pulse` | One line on what changed since an agent's last turn, for a Claude Code hook |
| `ctx agents --write` | Writes the `ctx` skill and the `ctx-research` subagent into the repo's `.claude/` |
| `ctx setup` | Checks the repo and device and prints the command for each missing step |
| `ctx token set NAME` | Saves the bot token or Trello keys in Windows Credential Manager |

## Install (rokit)

In the project's `rokit.toml`:

```toml
[tools]
ctx = "riesegarder/flow-ctx@0.2.0"
```

```powershell
rokit install
```

It's one exe on the Python standard library, with yt-dlp bundled inside, and it talks to the Discord and Trello APIs directly. ffmpeg is optional: it's needed only for video compression and stills (`winget install Gyan.FFmpeg`).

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
  "watch": {"every_seconds": 30, "idle_hours": 2, "auto": true}
}
```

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

The tests run the sync against in-memory Discord and Trello fakes that copy the real paging and rate-limit behaviour, then read the result through the real commands. `build.py` makes `dist/flow-ctx.exe` and the release zip; it needs `pip install pyinstaller yt-dlp`. Pushing a `v*` tag that matches `VERSION` in `src/ctx.py` builds Windows, Linux and macOS and publishes the release.

Versions up to 0.1.x were the older `tasks` and `dfiles` tools; they stay available under the `v0.1.0` tag.
