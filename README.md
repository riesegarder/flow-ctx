# ctx (flow-ctx)

`ctx` keeps an up-to-date local copy of a project's Discord server and Trello board, so you and your agents can pull any message, card, file or link with its context. No copy and paste, and no downloading or uploading by hand.

It only reads. Nothing on Discord or Trello is ever changed: replies and card updates stay with you. The full design and what comes next are in [docs/PLAN.md](docs/PLAN.md).

## Status

Step 1 of the plan, the core sync, is done:

- `ctx sync`: copies every channel, thread (archived ones too) and forum post the bot can read, plus every card, checklist, attachment and the board's full change history. Each sync after the first reads only what's new, then reads the last 7 days again to pick up edits and deletions. The sync stays inside Discord's and Trello's rate limits, and a stopped sync picks up where it left off.
- `ctx setup`: checks the config, the bot token, the bot's intents and permissions per channel, and the Trello key and board. For each missing step it prints the command, and it lists your servers and boards for the ids.
- `ctx token`: saves the bot token and Trello keys in Windows Credential Manager.

Next are the reading commands (`new`, `changes`, `show`, `find`, `from`), then the live watcher and `ctx pulse`, then file and link downloads.

## Install (rokit)

In the project's `rokit.toml`:

```toml
[tools]
ctx = "riesegarder/flow-ctx@0.2.0"
```

```powershell
rokit install
```

There is one exe, built on the Python standard library alone. It talks to the Discord and Trello APIs directly.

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
     "people": {"Yang": ["Solin"]}
   }
   ```

   `ctx setup` lists the servers the bot is in and your boards, with their ids. `exclude` takes channel names or ids; excluding a category also excludes its channels.

2. Create a bot at discord.com/developers. Turn on **Message Content Intent**; Server Members Intent is optional and only adds nicknames. Invite the bot with **View Channel** and **Read Message History**, which is all it needs. `ctx setup` prints the invite link.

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

   The bot token is looked up in this order: Credential Manager `flow-ctx:<token>`, then `"token_cmd"` (a password manager command, cached after its first use), then the environment variable named by `"token_env"` (default `CTX_DISCORD_TOKEN`). Trello falls back to `TRELLO_API_KEY` and `TRELLO_TOKEN`.

4. Sync. The first sync reads all history, which can take a while; later syncs take seconds.

   ```powershell
   ctx sync
   ```

## Where things live

```
<repo>/
  flow-ctx.json     settings, committed (no secrets)
  .flow-ctx/        the copy; ignores itself in git, shared by every worktree of the repo
    ctx.db          SQLite: messages, threads, users, cards, checklists, attachments, board history, sync checkpoints
```

## Development

```powershell
python -m unittest discover -s tests
```

```powershell
python build.py
```

The tests run the sync against in-memory Discord and Trello fakes that copy the real paging and rate-limit behaviour. `build.py` makes `dist/flow-ctx.exe` and the release zip. Pushing a `v*` tag that matches `VERSION` in `src/ctx.py` builds Windows, Linux and macOS and publishes the release.

Versions up to 0.1.x were the older `tasks` and `dfiles` tools; they stay available under the `v0.1.0` tag.
