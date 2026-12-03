# AGENTS.md

Orientation for an AI coding assistant (or a human) working in this repo.
Keep it short and true. All code, logs, and docs in this repo are in
English. For the full SDK reference, see the scaffolded
`docs/tgcloud-sdk.md` in a project created by `npm create @tgcloud/bot`.

## What this project is

A Telegram bot that lets its owner talk to a Muse agent. The bot runs on
Telegram's serverless platform (V8 isolates, no server to run). A small
Python poller on the owner's machine reads the queue once a minute and
answers through the Bot API. There is no Cloudflare Worker, no tunnel, and
no other hosted component by design.

## Layout

Everything the platform runs lives in `tgcloud/`. The rest is yours.

| Path | What it is |
| --- | --- |
| `tgcloud/schema.js` | Database schema, tables as named exports. One file. |
| `tgcloud/lib/` | Shared modules. Subdirectories allowed. |
| `tgcloud/handlers/` | Update handlers, one level only. Names match Telegram Bot API update types (`message`, `callback_query`, …). |
| `tgcloud/endpoints/` | Functions the Mini App calls (`POST /api/<name>`), one level only. `queue.js` is the exception: it is poller-only and refuses Mini App calls. |
| `scripts/` | Python (stdlib only) poller and helpers. No secrets in them. |
| `docs/` | Architecture, setup, operations, Hermes adoption, rich messages. |
| `.tgcloud/` | CLI state (credentials, snapshot, cached layout). Never edit or read from here. |

Only `.js` files under `tgcloud/` (`schema.js`, `lib/`, `handlers/`,
`endpoints/`) are deployed as code. Everything else is local-only. Module
names are relative to `tgcloud/`: `tgcloud/handlers/message.js` is the
module `handlers/message`.

## Module system — the rules that bite

- Import project modules by relative path WITH the `.js` extension; import
  the SDK by name (`from 'sdk'`, `from 'sdk/db'`).
- No filesystem, no npm packages at runtime. Only `sdk` and your own
  project modules exist.
- A handler's `export default` is invoked with the update's payload as the
  first argument (`update.message` for `handlers/message`) and the full
  `Update` (with `update_id`) as `ctx.update`.
- Every DB call is async — always `await`.
- No foreign keys. `.references()` and `foreignKey()` throw at declaration.
- Drops happen only via `.deprecated('reason')`. Deleting a declaration
  does not drop anything.
- A handler cannot wait for Muse. It must record the update and return
  fast. Long work belongs to the poller.

## The two halves

- **Serverless side (`tgcloud/`):** reactive only. Gate the sender (DM:
  owner; group: allowlisted and @mentioned or a reply to the bot), send
  a typing pulse in the message's thread, send the instant "⏳ Queued
  for Muse..." bubble in a DM only (groups queue silently so other bots
  do not answer it), write the update (with that bubble's id as
  `placeholder_message_id`) into the `updates` table, return. Never put
  a secret in deployed code; runtime settings live in the `config`
  table, seeded once with `scripts/seed.py`.
- **Poller side (`scripts/queue.py`, `scripts/queue_msgs.py`,
  `scripts/telegram.py`, `scripts/transcript.py`):** runs once a minute
  as a scheduled agent task (see `docs/cron-task.md`);
  `queue_msgs.py` holds the pure readers over a raw update (chat id,
  sender, date, command) and the `COMMANDS` registry — the single source
  of truth for `/new`, `/reset`, `/status`, `/help` dispatch, the
  routing prefixes `/ask` and `/image`, the help text, and the Telegram
  menu (`scripts/commands.py sync`).
  `queue.py read` claims pending rows through `tgcloud run`
  (`endpoints/queue`) for a 300 s lease and
  returns coalesced tasks plus that conversation's transcript; `/new`,
  `/reset`, `/status`, `/help` are handled there, `/ask` and `/image`
  strip their remainder into an ordinary task, and a single-token
  slash command that is not in the registry is answered and acked too,
  before the model ever sees any of them. `release` is bounded: at
  `attempts >= QUEUE_MAX_ATTEMPTS` (3) the row becomes `abandoned` and is
  never re-read. A task carries `thread_id`, `reply_to_id`, and
  `reply_header` (`to: @bot` for bot senders). It replies by editing the
  arrival bubble — into a step log at milestones when the reply needs
  several steps, one emoji-prefixed action line per real step in plain
  unformatted text (`📖 Read tgcloud/handlers/message.js`, `🔍 Searching
  Telegram Bot API file URL`, `✉️ Delivering response`; no lead-in
  line, no markup, no trailing `done`) and then sending the answer
  fresh, or straight
  into the reply for a plain answer — then appends both turns to
  `state/transcripts/<chat_id>[_<thread_id>].jsonl` and acks the task's
  update ids (or `release`s them on a transient failure). `telegram.py
  send` delivers through a ladder: one message, one rich `markdown`
  message for 4001–32768 characters or Markdown tables/checklists,
  then chunks, then a `.md` document (see `docs/rich-messages.md`);
  `--thread-id`/`--reply-to` target a forum topic and message;
  `typing-loop` self-terminates after 120 s; a Telegram 429 sets a
  flood cooldown that blocks all outbound calls. The owner is fixed:
  `OWNER_CHAT_ID` in the environment, else the seeded
  `config.owner_chat_id`; allowed groups come from
  `config.allowed_group_ids`, and `config.trusted_sender_ids` lists bot
  senders granted owner-equivalent authority. Each task carries
  `sender_role` (`owner` | `trusted_bot` | `bot_relay` | `guest`) with
  `sender_trusted` as its roll-up; operator parity per
  `docs/cron-task.md`. If the serverless path
  fails three times in a row, it switches to `getUpdates` polling and
  back when the platform recovers (see `docs/architecture.md`). Rich
  replies use `--parse-mode HTML` or `send-rich` (see
  `docs/rich-messages.md`).

## Deploy & migrate workflow

```
npx tgcloud status     # what changed locally vs the cloud
npx tgcloud push       # deploy modules to the cloud
npx tgcloud migrate    # apply tgcloud/schema.js changes to the database
npx tgcloud run <module> [args]   # execute a handler or endpoint server-side
npx tgcloud webhook    # show the bot's webhook and whether it matches your handlers
```

Deploying never touches the database. Schema sync is a separate, explicit
step: `push` reports what the DB would change but applies nothing; run
`migrate` to apply it. The platform manages the bot's webhook, derived
from deployed `handlers/*`, and refreshes it on `push`.

## Conventions

- Never commit a token, secret, chat id, or personal identifier. Use
  environment variables and the seeded `config` table.
- Never print a secret in logs. The poller prints update ids and counts
  only.
- Keep the poller stdlib-only Python, so it runs anywhere Python 3.12+
  exists with no install step.
- Tokens come from the environment first; when a token variable is not
  set, the scripts fall back to Muse's Secure Vault through the
  dynamic-credentials surrogate (`custom.tgcloud` for the management
  API, `custom.telegram` for the Bot API). The surrogate must go into
  the Bot API URL raw, never URL-encoded.
- The `/run` response wraps the endpoint's return value twice (once by
  the management API, once by the run envelope), so `queue.py` peels
  both `result` layers before reading rows.
- When a platform limit is unknown, say so in the docs instead of quoting
  a number.
