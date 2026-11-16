# tasks

Trello cards as local Markdown work packets, plus a terminal workflow: triage, feed, blocked review, review flow, recordings and Discord posts. No AI, no dependencies beyond Python 3 and the `trello` CLI (`trello auth login` once).

## Setup (once per project folder)

```
tasks init https://trello.com/b/BSxDCVPI/wanted-opb
tasks pull
```

`init` writes `.tasks.json` and adds it, the `tasks/` folder and `.tasks-state.json` to `.git/info/exclude` (local only, nothing tracked).

Optional environment variables (user level):
- `TRELLO_API_KEY`, `TRELLO_TOKEN`: labels, members, complete checkbox, attachments, 3-second pulls.
- `TASKS_DISCORD_WEBHOOK`: channel webhook URL for `--discord` and blocked-batch messages.

Optional `.tasks.json` keys: `captures` (ShareX folder), `feed` (lists to triage, default In Progress + To Do), `start`, `review`, `done`, `exclude`.

## The session

```
tasks triage     # decide per card: do today / agent / give / later / blocked / already done / archive
                 #   `tasks triage` = your cards + unassigned; `tasks triage Zentus` = his + unassigned; `--all` = everyone
                 #   Every open card from every list except Done, every time, with its current decision shown (Enter keeps it); `--new` = only undecided cards
tasks feed       # agent hand-offs first (prompt copied to clipboard), then your list one card at a time
tasks blocked    # review what's blocked, record it on Trello, draft one batched message per person
tasks end        # wrap up; refuses while blocked items are unreviewed
```

- Triage only sorts into local buckets; Trello changes when it matters (start, close, archive, recording a blocker).
- Starting a session (`pull`, `triage` or `feed` after `tasks end`, or after 12 hours) shows any blocked items and asks: review now, or postpone to the end. Postponed items must be cleared before `tasks end` finishes. It also shows how long since the list was last cleared.
- Inside the feed: `check 1 2|all`, `item`, `note`, `open`, `show`, `submit [-m msg] [--rec] [--file f] [--discord]`, `block`, `later`, `next`, `stop [breadcrumb]`, `q`.
- `tasks` with no arguments shows the status line (current task, bucket counts, blocked age) and the card list. `tasks now` reprints the current task and your breadcrumb. `tasks today` shows the buckets.
- Non-interactive runs (agents, scripts) never hit the session gate.

## Assigning

- Choosing **do today** or **agent** in triage makes the card yours: unassigned cards are assigned to you; if someone else has it you're asked to take it over or add yourself.
- **give** (in triage) or `tasks give 69 Zentus` reassigns: it replaces the assignees, and the card leaves your lists unless you're included. `+Zentus` (or `tasks assign 69 Riese Zentus`) adds people instead. Several people per card are fine.
- Assignment is a real Trello member on the card. People who aren't on the board yet (Idan, Sasha) get their owner label instead, with a note; invite them to the board and the next assignment uses real membership. `tasks people` shows who is on the board.
- Names come from the `roster` in `.tasks.json` (name, aliases, owner label) plus the board's members. `me` is detected from your Trello login.

## Commands

| Command | What it does |
|---|---|
| `tasks pull [lists] [--all]` | Download cards (everything except Done by default). |
| `tasks ls [lists] [--label X] [--member Y]` | List cards with checklist progress. |
| `tasks show N` / `tasks open N [n\|all]` | Print a packet / open its links (Discord links open the Discord app via `discord://`). |
| `tasks pack "In Progress" "To Do"` | One `TODAY.md` bundling those lists (ASAP first). |
| `tasks check N 1 2\|all`, `uncheck`, `item N "text"`, `note N "text"` | Update the card. |
| `tasks start N` | Move to In Progress and remember when you started (used to find recordings). |
| `tasks submit N [-m msg] [--rec] [--file f] [--discord]` | Finished: ticks the complete checkbox, moves to **For Review**, optionally attaches recordings and posts to Discord. Refuses while requirements are unticked. `done` and `test` are aliases. |
| `tasks approve N` / `reject N -m why` / `close N` | Reviewer: to Done / back to In Progress / already done without review. |
| `tasks unblock N` | A blocker is resolved: remove the label, back on your list. |
| `tasks move N "list"`, `add "title"` | Move / create. |

`--rec` lists files in `captures` created since you started the card, newest first. Enter numbers (`1 3`), `p2` opens file 2 in its default player, `t2` shows an inline thumbnail if `chafa` (and `ffmpeg` for video) are installed, `a` for all, Enter for none. Files over 10 MB (Trello free and Discord limit) are not uploaded; Trello asks for a link instead.

## Limits

- Comments: the newest 1000 board comments are read per pull (API cap).
- Discord posts never ping anyone (`allowed_mentions` is empty).

## Spinner and colors

Every wait (Trello calls, uploads, Discord posts, thumbnails, clipboard) shows a colored spinner with what it's doing ("Assigning #69 to Zentus · Looking up board members…"), a progress counter on long pulls, and an elapsed-seconds counter after 1.5s. It only draws in a real terminal, on stderr, so scripts and agents are unaffected. `NO_COLOR=1` removes colors, `TASKS_NO_SPINNER=1` turns it off.

## Token use

Nothing in `tasks` calls an AI. Every command (pull, triage, feed, blocked, submit, ...) is free. The one place tokens come in is agent hand-off: the prompt is only copied to your clipboard, and the tool prints an orange `TOKENS` warning with the prompt's size, because pasting it into Claude Code or OpenCode spends that agent's tokens. Any future command that calls an AI will show the same banner with an estimate and ask before it runs.

## Hours (`tasks hours`)

Reads Quark's voice-leave embeds from `mod-logs` with the bot (nothing is tracked, it only looks when you run it) and adds up your time in the `work` voice channel: per day (`--days N` for a longer list), per week (Mon to Sun), and past 2, 5, 7, 14 and 30 days with daily averages. Sessions that cross midnight are split by your local day, and if you are in the channel right now the time so far is counted. Start and end come from the embed's exact join time and the leave time. Free, no AI. Only history that exists in `mod-logs` can be counted. To point it elsewhere, set `"hours": {"log_channel": id, "voice_channel": id}` in `.tasks.json`.

## Sending to review (submit, and `r` in triage)

Plain `tasks submit N` (or `submit` inside the feed) asks, in order: a message (goes on the card and in the Discord reply), files/recordings (file window, recent captures, or a path), and whether to tell them on Discord (reply, ping, webhook or no; reply is the default when the card links their message), then a separate Discord message, e.g. "test it in the arena" (Enter = the same as the card message). Giving any flag skips the questions: `--discord-message "text"` (or `--dm`) sets the Discord-only message. Triage's `[r]eview` key runs the same questions for a card that is already done, without the unticked-requirements check.

## Big files (over 10 MB)

Videos and GIFs over 10 MB are compressed with ffmpeg to an mp4 just under 10 MB (the original is untouched, the copy lives in your temp folder) and that copy is attached to Trello and sent to Discord. A 30 second clip usually stays 720p or better; very long clips that cannot fit at a watchable quality are left alone and you are asked for a pasted link. Other big file types still ask for a link. Hosting on Litterbox is optional and off by default (`"upload": {"time": "72h"}` in `.tasks.json` turns it on, but their service was returning errors).

## Handing cards off (in `tasks feed`)

`reassign [names]` (not my card; blank = just take me off), `part [names] [-m note]` (I've done my part: take me off, add who continues, leave a note), `close [reason]` (already done: straight to Done, no review, no Discord notice), `archive [reason]` and `dup N [reason]` (shouldn't exist; a note is left, then archived). Each moves on to the next card. CLI: `tasks part N names -m note`, `tasks archive N [--dup M] [-m reason]`.

## Commenting on a card

Press **m** in triage (or type `comment` in the feed) to comment on the card as yourself (your Trello login), then carry on with the same card's menu. Type the comment (finish with an empty line, Enter alone cancels), then optionally attach files:
- **p**: a normal file window opens (starts in your ShareX folder). Files attach to the card.
- **r**: the recent-captures list (same picker as `submit --rec`, with previews).
- **t**: type, paste or drag a path into the terminal (quotes are fine).

Outside the menus: `tasks comment 104 "text" [--file f] [--pick] [--rec]`. Files attach to the card (Trello can't put files inside a comment), and the comment lists their names. Files over 10 MB ask for a link instead. Free, no tokens.

## Closing the loop on Discord

When you finish a card, tell the requester where they asked:
- `tasks submit 69 -m "note" --discord`: the bot ("Riese (tasks)") **replies under the original message**. A reply already notifies the author, so there's no extra @mention. The origin is the newest Discord message linked on the card that someone else wrote (needs `dfiles fetch` to have indexed it); if several, you're asked which.
- `--discord ping`: the reply plus an explicit @mention. `--discord webhook`: the old channel post through the webhook.
- `tasks notify 69 [-m note] [--ping|--webhook] [--file f]`: same without submitting.
- The card is submitted even if the Discord notice fails (it tells you how to retry). Each reply is recorded as a Trello comment with its Discord link, and in `.tasks-state.json` (`loops`) for the upcoming review-reply step.
- Needs the bot role to have Send Messages (plus Attach Files for files). The reply comes from the bot, not your own account. Free, no tokens.

## Reviewing replies (`tasks reviews`)

After you send a card to review with `--discord`, the requester answers on Discord. `tasks reviews` reads those answers straight from Discord (no export needed) for every card in For Review, and proposes what to do. Nothing moves until you approve each proposal.

- **Free rules decide the clear cases.** Only the requester's reaction on the bot's message counts (✅ 👍 and similar approve, ❌ 👎 ask for changes), plus replies to the bot's message, replies to the original request, and the requester's own messages that @mention you. A short approval like "looks good" proposes **Done**. A reply with change wording ("looks good but make the sheath lower") proposes **Back to In Progress** with the reply added as a new checklist requirement. Other people's reactions, bots and unrelated chatter are ignored.
- **Unclear replies** (long, mixed, or "make this a completely different move") can be judged by Claude with the **[a]** key. That shows an orange `TOKENS` warning with an estimate and asks before anything is sent; afterwards it shows the actual tokens used. Claude's answer is only a proposal: done, back to In Progress with specific requirements, new follow-up cards, or no action. It runs `claude -p` with no tools and no session saved. `TASKS_AI_COMMAND` swaps in another agent.
- **Per proposal you can:** do it (y), mark done (d), send back (b), create a new card (n, optionally closing the original), edit the requirements (e), skip until next time (s), dismiss these replies for good (x), open the Discord message (o). Plus **a** (AI judges it via `claude -p`, behind the TOKENS banner), **c** (copy the prompt to the clipboard, free) and **v** (paste Claude's answer back).
- Handled messages are remembered, so nothing is proposed twice. `tasks reviews --list` just shows what's new.
- Needs the card to have been submitted with `--discord` (that records the bot's message). Free except for the optional AI step.

## Colors

Everything is colored when output goes to a real terminal: card title and number, the list/labels/assignee line, the checklist (green ticked, yellow open, ticked text dimmed), notes and links, and menus (the key letters stand out). The card's own context text stays plain so it reads easily. Colors never change the text or the wrapping, and are off when output is piped or `NO_COLOR=1` is set.

## What the AI step costs

`tasks reviews` runs `claude -p` once per card you send to the AI. Signed in with your Claude plan, that counts against your plan's usage limits like normal Claude Code use (Anthropic's support pages say `claude -p` still draws from plan limits, not API credits; check your usage dashboard to confirm). The call is trimmed hard: no tools, no MCP servers (`--strict-mcp-config` cut the overhead from about 41,000 tokens to about 900), no session saved, the `sonnet` model (`TASKS_AI_MODEL` to change it). A typical judgement is about 1,300 input and 500 output tokens. If `ANTHROPIC_API_KEY` is set on the machine, the tool warns that the call would be billed to that key instead.

### The free route: your own Claude session

On any proposal in `tasks reviews`, **c** copies the same prompt to the clipboard, and this tool spends nothing (it says so in an orange `TOKENS` note). Paste it into a Claude session you already have open (it counts as that session's normal usage). When Claude answers, copy its whole answer and press **v**: the tool reads the clipboard, finds the JSON object (any text around it is ignored), shows what Claude decided, and then asks for your approval exactly like the `claude -p` route. If the clipboard holds something else, it tells you what to copy.

## Turning Discord messages into cards (`tasks intake`)

One AI call that reads everything new on Discord and proposes what to change on the board. It is **not free**: it always shows the orange `TOKENS` warning with an estimate first, and you choose how to run it.

1. **Refresh:** it runs `dfiles fetch` (seconds when little is new) and refreshes the board, so Claude sees current card statuses. `--no-fetch` skips both.
2. **Gather:** every new message in your task channels (the `tasks` kind in `dfiles channels`, PROGRAMMING and its threads for now), including your own messages for context and replies to your Discord review notices. Bots and messages already linked from a Trello card are left out. Handled messages never come back. The default window starts at your last completed intake (3 days the first time); `--since 12h|3d|2w|date` overrides it. At most about 80,000 characters are sent (newest first), and the warning says if older messages were left for the next run.
3. **Warn, then choose:** `y` runs Claude now (one `claude -p` call: no tools, no MCP servers, the sonnet model, nothing saved), `c` copies the prompt for your own Claude session (free from this tool's side), `v` pastes an answer you already have, `n` cancels. `--list` shows how much is new and what a run would cost without sending anything.
4. **Proposals:** Claude answers with a short summary and a numbered list of actions: **NEW CARD** (title, checklist, the source messages), **UPDATE** an existing card (extra requirements and/or a comment) and **MOVE** a card (For Review, Done, back to In Progress, with the evidence). Anything that references an unknown card or list is dropped. Nothing is applied until you say so:
   - `a` apply all pending (asks y/n), or numbers like `1 3` to apply just those,
   - `s 2` show the details with the source messages and their Discord links, `d 2` drop it, `e 2` edit a card's title and checklist, `q` quit.
5. **Applying:** new cards get the Discord message links (so `submit --discord` can later reply under them), a note on the files with their `dfiles` numbers, and small images/videos (10 MB or less) attached. Moves tick or untick the complete box as appropriate and leave a comment linking the messages. Everything handled (applied or dropped) is remembered; anything still pending when you quit comes back next run.

A typical run with a few messages and the whole board costs about 3,000 input and 500 output tokens (measured), growing with the number of messages. `tasks reviews` still handles reactions and the bot-notice replies on its own.
