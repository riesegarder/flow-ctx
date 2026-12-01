# dfiles

Every file and link sent in your Discord server, searchable from the terminal, plus a list of where you were mentioned and still owe a reply. No AI. Needs DiscordChatExporter's CLI on PATH as `dce` (or `DCE_PATH`) for `fetch`.

Data lives in the archive folder (the nearest `.dfiles`, else `DFILES_HOME`, else `%LOCALAPPDATA%\flow-ctx\discord-files`): `index.db` (SQLite with full-text search), `files\<year-month>\<channel>\` (downloaded attachments), `config.json`.

One archive is one Discord server. Another project gets its own archive from a `.dfiles` file in its root (untracked, one line: that archive's folder). `dfiles` and `tasks` use the nearest `.dfiles` up from the current folder before `DFILES_HOME`, so worktrees inside the project use it too. Each server has its own bot: put `"token": "zgg"` (any name) in that archive's `config.json` and save the token per device with `flow-ctx token set zgg`; `token_cmd` and `token_env` are the other options (README, "Secrets per device").

## Trello attachments

`dfiles fetch` also reads the Trello board set under `"trello": {"board": ...}` in `config.json` (needs `TRELLO_API_KEY` and `TRELLO_TOKEN`, the same ones `tasks` uses). Every card that has attachments, including Done and archived ones, is indexed: uploaded files are downloaded into the archive, pasted links become link items. Each file carries the card as context: title, list, labels, description, checklists and comments, so generic file names are found by what the card was about. Results show `trello/<list>` and the sender is whoever attached the file; `dfiles open N --msg` opens the card. Only cards changed since the last run are re-read; `dfiles trello` runs just this step (`--again` re-reads every card). Cards without attachments are not indexed.

## Forwarded messages

A forwarded message keeps its files in a hidden part of the message that the exporter drops. `dfiles fetch` now asks Discord about empty replies (needs the bot token, which fetch already uses) and indexes those files and links, using the original channel as extra context and tagging them with it. `dfiles forwards` does the same check on demand for everything already in the archive (`--again` re-checks).

## Tags: search by who and what

Every file gets tags worked out from where it was posted and the words around it, so generic names still show up:
- **Who:** the channel name (character channels become character tags, plus aliases such as `zorro` = `zoro`, and typos within reason) and any character named in the file name or nearby messages.
- **What:** `model`, `animation`, `vfx`, `sfx`, `music`, `texture`, `ui`, `script`, `map`, `video`, `concept`, `doc`, `archive` from the extension, the file name, the message, the message it replies to and the two messages before it (within 15 minutes).

`dfiles search zorro sound effects` finds everything tagged `zoro` and `sfx`. Filler words (and, files, effects, ...) are ignored. `dfiles tags zorro sound` shows how a search is understood, and `dfiles tags` lists every tag with its count. Tags show in teal under each result. Change the rules in `config.json` under `"tagging"` (`types`, `ext`, `aliases`, `character_categories`), then run `dfiles retag`. New files are tagged on every fetch.

## Setup

1. Create a Discord bot with Message Content Intent, invite it with View Channels + Read Message History.
2. Give its role access to private categories/channels (View Channel + Read Message History on the category and any channel with its own overrides).
3. `flow-ctx token set <name>` with `"token": "<name>"` in `config.json` (or `TASKS_DISCORD_BOT_TOKEN` as a user environment variable, then restart the terminal).

## Commands

| Command | What it does |
|---|---|
| `dfiles fetch [--since 7d\|all\|date] [--channel NAME] [--no-download]` | Pull new messages with the bot, download attachments, index files, links and mentions. First run defaults to 30 days; `--since all` reads everything. `--channel` backfills one channel without moving the checkpoint. Channels the bot can't read are listed with how to fix them. |
| `dfiles` / `dfiles list [--type T] [--from NAME] [--channel C] [--since 7d]` | Newest files and links. Types: image, video, audio, file, link, media. |
| `dfiles search words... [filters]` | Search file names and the messages around them. |
| `dfiles folder N [N...]` | Show the file(s) in Explorer with the file selected, to drag into Studio. Also `dfiles open N --folder`, or `f N` inside `browse` (`o N` opens it). |
| `dfiles path N [N...]` | Copy the file path(s) to the clipboard. |
| `dfiles browse [words]` | Page through results interactively (`/words` search, `t video` filter, number to open one). |
| `dfiles show N` / `open N [--msg]` / `preview N` | Full context (sender, reply, message text, Discord link) / open the file, link or the Discord message / terminal thumbnail (needs `chafa`, plus `ffmpeg` for video). |
| `dfiles mentions [--all]` | Where you were mentioned (directly, by reply, or via your roles) and haven't replied. Mentions you answered later in that channel, or reacted to, are marked answered automatically. |
| `dfiles mentions show N` / `open N` / `done N\|all` | Context with the 3 messages before it / open in Discord / mark handled. |
| `dfiles channels [--edit] [set NAME KIND]` | Which categories and channels count: `tasks` (cards + files), `files` (files and links only), `ignore`. New channels are flagged on the next fetch and archived as `files` until you decide. |
| `dfiles import PATH...` | Index existing DiscordChatExporter JSON files or folders. |

Discord links are `discord://` links, so they open in the Discord app.

## Token use

`dfiles` is free: fetch, import, search, browse, mentions and channels never call an AI. Any future AI step (sorting messages into cards, judging replies) will show an orange `TOKENS` banner with an estimate and ask first.

## Colors

Output is colored in a real terminal (kinds, senders, channels, mention status, menu keys) and plain when piped or when `NO_COLOR=1` is set.

## Speed

A normal `dfiles fetch` only visits channels (and active threads) whose last message is newer than your previous fetch, so a fetch with nothing new takes a few seconds. `--since all`, a long `--since`, or `--channel` still read the full history of what they cover.
