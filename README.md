# flow-ctx

Context for task planning, pulled from Discord and Trello, so you don't have to copy and paste it into an AI by hand.

One exe, two tools:

- **`tasks`**: Trello cards as local Markdown work packets (`tasks show 69` prints a card with its context, comments, links and checklist), plus the triage / feed / review flow and replies under Discord messages through the project's bot. Details: [docs/tasks.md](docs/tasks.md).
- **`dfiles`**: a local, searchable archive of one Discord server: every file and link, the messages around them, and the mentions you still owe a reply. Details: [docs/dfiles.md](docs/dfiles.md).

Nothing calls an AI except `tasks intake` and the optional AI step of `tasks reviews`, which run `claude -p` behind an orange `TOKENS` warning and ask first.

## Install (rokit)

In the project's `rokit.toml` (or `~/.rokit/rokit.toml` to have it everywhere):

```toml
[tools]
flow-ctx = "riesegarder/flow-ctx@0.1.0"
```

```powershell
rokit install
```

Rokit installs one command, `flow-ctx`. The tools run as `flow-ctx tasks ...` and `flow-ctx dfiles ...`. To keep typing `tasks` and `dfiles` (scripts and agent skills call them by those names), write two small shims once per machine:

```powershell
flow-ctx shims
```

That puts `tasks.cmd`, `dfiles.cmd` (PowerShell, cmd) and `tasks`, `dfiles` (Git Bash) into `~\.rokit\bin`, which rokit already put on PATH. Each shim calls `flow-ctx`, so rokit still runs the version pinned by the project you're in. `flow-ctx shims <folder>` writes them somewhere else. A copy of the exe renamed to `tasks.exe` or `dfiles.exe` also runs that tool directly.

Outside a project that pins `flow-ctx`, rokit can't resolve it; pin it in `~/.rokit/rokit.toml` too.

### Other tools it calls

| Tool | Needed for |
|---|---|
| `trello` CLI, signed in (`trello auth login`) | all of `tasks` |
| DiscordChatExporter CLI as `dce` on PATH (or `DCE_PATH`) | `dfiles fetch` |
| `claude` | `tasks intake`, the AI step of `tasks reviews` (`TASKS_AI_COMMAND` swaps it) |
| `ffmpeg`, `chafa` (optional) | shrinking big videos, terminal thumbnails |

## Per-project setup

A project has two pieces of local config, neither tracked in git.

**1. The Discord archive.** A folder holding `index.db`, `files\` and `config.json`. The project points at it with a `.dfiles` file in its root: one line, the folder path.

```
D:\zgg\discord-files
```

Lookup order, used by both tools: the nearest `.dfiles` up from the current folder (so worktrees inside the project find it), else `DFILES_HOME`, else `%LOCALAPPDATA%\flow-ctx\discord-files`.

The archive's `config.json` (the first `dfiles` run writes one with empty values):

```json
{
  "guild": "123456789012345678",
  "me": {"id": "234567890123456789", "name": "Riese", "roles": ["Lead Programmer"]},
  "token": "zgg",
  "kinds": {"category:345678901234567890": "tasks"},
  "trello": {"board": "<board id>"},
  "tagging": {"aliases": {"zoro": ["zorro", "roronoa"]}}
}
```

| Key | Meaning |
|---|---|
| `guild` | The Discord server id. Required by `dfiles fetch`, `dfiles channels`, `tasks reviews` and `tasks hours`; they stop with what to set if it's missing. There is no default server. |
| `me` | Your user id (required by `fetch` and `import`), your name, and the role names whose pings count as mentioning you. |
| `token` | Name of this server's bot token in Windows Credential Manager (`flow-ctx:<name>`). A name, never the token itself. See [Secrets per device](#secrets-per-device). |
| `token_cmd` | Optional command that prints the token, e.g. a password manager CLI. |
| `token_env` | Environment variable to fall back to. Default `TASKS_DISCORD_BOT_TOKEN`. |
| `kinds` | Which categories/channels are `tasks` (scanned by `tasks intake`), `files` or `ignore`. Easiest set with `dfiles channels --edit`. |
| `trello` | `{"board": id}` to also index files attached to Trello cards. |
| `tagging` | Extra search vocabulary, e.g. character aliases. See docs/dfiles.md. |

Ids: Discord settings, Advanced, Developer Mode on, then right-click the server or your name, Copy ID.

**2. The Trello link.** `.tasks.json` in the project root, written by `tasks init <board url>`:

```json
{
  "board": "<board id>",
  "name": "ZGG",
  "out": "tasks",
  "exclude": ["Done"],
  "captures": "C:\\Users\\you\\Documents\\ShareX\\Screenshots",
  "roster": [{"name": "Sam", "aliases": ["sammy"], "label": "Sam"}],
  "me": "Riese"
}
```

Optional keys: `discord_guild` and `discord_me` override the archive's `guild` and `me.id`; `start`, `review`, `done` name the lists; `feed`, `hours`, `upload`. See docs/tasks.md.

## Secrets per device

Tokens never go in git or in `config.json`. Each device stores them once; every checkout and worktree of the project on that device then finds them.

The bot token is looked up in this order:

1. **Windows Credential Manager**, generic credential `flow-ctx:<name>`, where `<name>` is `"token"` in the archive's `config.json`. Save it with
   ```powershell
   flow-ctx token set zgg
   ```
   which asks for the value with hidden input, so it never lands in shell history.
2. **`token_cmd`** in `config.json`, e.g. `"token_cmd": "bw get password zgg-discord-bot"` or `"op read op://Dev/zgg-bot/token"`. Its output is used and cached into Credential Manager under the same name, so the password manager is only asked once per device. After rotating the token, `flow-ctx token clear zgg` drops the cached copy.
3. **The environment variable** named by `"token_env"` (default `TASKS_DISCORD_BOT_TOKEN`).

The Trello key and token work the same way: `flow-ctx token set trello-key` and `flow-ctx token set trello-token`, else `TRELLO_API_KEY` (or `TRELLO_KEY`) and `TRELLO_TOKEN`.

```powershell
flow-ctx token status        # where this project's bot token and the Trello keys come from (never prints a value)
flow-ctx token clear zgg     # remove a saved secret
```

Run it from inside the project: the archive is found the same way the tools find it. On a new device: `rokit install`, `flow-ctx shims`, `flow-ctx token set <name>` per project, `flow-ctx token set trello-key` and `trello-token` once, done. Credential Manager is Windows-only; elsewhere use `token_cmd` or the environment variables.

## Environment variables

| Variable | Used for |
|---|---|
| `TRELLO_API_KEY`, `TRELLO_TOKEN` | Fallback for the Trello key and token (labels, members, attachments and fast pulls in `tasks`; Trello files in `dfiles`). |
| `TASKS_DISCORD_BOT_TOKEN` | Fallback bot token. A project whose archive sets `token_env` uses that variable instead. |
| `DFILES_HOME` | Archive folder when no `.dfiles` is found. |
| `DCE_PATH`, `TRELLO_CLI` | Paths to `dce` and `trello` when they aren't on PATH. |
| `TASKS_DISCORD_WEBHOOK` | Webhook for `--discord webhook` posts. |
| `TASKS_AI_COMMAND`, `TASKS_AI_MODEL` | The agent command and model for the AI steps (default `claude`, `sonnet`). |
| `NO_COLOR`, `TASKS_NO_SPINNER` | Plain output, no spinner. |

## Adding a project with its own bot

One bot per Discord server.

1. Discord developer portal: new application, add a bot, turn on **Message Content Intent**. Invite it with View Channels, Read Message History, Send Messages (plus Send Messages in Threads and Attach Files if `tasks submit --discord` should reply). Give its role access to private categories.
2. Make the archive folder and point the project at it (`.dfiles` in the project root, and add `.dfiles` to `.git/info/exclude`):
   ```powershell
   New-Item -ItemType Directory D:\zgg\discord-files
   Set-Content .dfiles D:\zgg\discord-files
   ```
3. Run `dfiles` once to create `config.json`, then fill in `guild`, `me` and `"token": "zgg"`.
4. Save the bot token on this device: `flow-ctx token set zgg` (or set `token_cmd`, see [Secrets per device](#secrets-per-device)). `flow-ctx token status` confirms where it resolves from.
5. `dfiles channels --edit` to mark the task channels, then `dfiles fetch` (30 days the first time; `--since all` for everything).
6. `tasks init <board url>` and `tasks pull` for the Trello side.

## Build

```powershell
python -m pip install pyinstaller
python build.py
```

Writes `dist/flow-ctx.exe` and `dist/flow-ctx-<version>-windows-x86_64.zip`. From source without building: `python src/flow_ctx.py tasks ...`.

## Release

Bump `VERSION` in `src/flow_ctx.py`, commit, tag `v<version>` and push the tag. The release workflow builds Windows, Linux and macOS zips and attaches them to a GitHub release, which is what rokit installs.

`extras/sharex/` holds ShareX custom uploader files (catbox, litterbox) for sharing recordings.
