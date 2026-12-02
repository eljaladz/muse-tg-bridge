# muse-tg-bridge

Talk to Muse from Telegram. A Telegram bot that forwards your messages to a
Muse agent running on your own machine, and sends Muse's replies back.

No Cloudflare, no tunnel, no extra server. The bot runs on Telegram's own
serverless platform, its queue lives in the platform's database, and a small
poller on your machine reads the queue once a minute and answers.

## How it works

```
You ──Telegram──> Serverless handler ──writes──> platform DB (queue)
   │                    └─ sends "⏳ Queued for Muse..." in under 1 s
   │                       and stores that bubble's id on the row
Muse poller (your machine, every 1 min) │
   ├─ reads the queue through `tgcloud run`
   ├─ answers as Muse through the Bot API
   ├─ edits the arrival bubble: a step log for multi-step work (the
   │  answer is then a fresh message), or the reply itself when plain
   └─ acks (deletes) the answered rows

Fallback: if the serverless path is unreachable, the poller switches to
plain `getUpdates` polling, and switches back when the platform recovers.
```

What you see in Telegram: a typing pulse and an instant "⏳ Queued for
Muse..." bubble the moment your message arrives, so the chat is never
silent during the poll gap. Once the poller run starts, up to a minute
later, the typing indicator stays on continuously (a background loop
re-sends it every 2 seconds, the way the hermes-agent gateway does).
The run edits the arrival bubble: if the reply needs tool calls or
several steps it becomes a step log — one line per real step, plain
unformatted text, each line starting directly with its category emoji
(`📖 Read tgcloud/handlers/message.js`, `🔍 Searching Telegram Bot API
file URL`, `✉️ Delivering response`; no lead-in line, no trailing
marker) — and the answer arrives as a fresh message; a plain reply
edits the bubble into the answer itself when it fits one message, so
the turn is one
message. A longer plain reply is sent fresh (chunked or as a document)
and the bubble is deleted. Nothing is pinned: Hermes never pins,
and the bubble costs one send plus edits, not the four calls (send, pin,
edit, unpin) a pinned placeholder used to cost. The typing loop is
killed about 5 seconds before the reply lands, so no "typing…" lingers
after the message arrives. Replies take up to about a minute, because
the poller runs once a minute. Replies can use Telegram formatting
(bold, code, links) and rich messages (headings, tables, checklists,
code blocks); a long answer goes out as one rich message up to 32768
characters instead of being split. See `docs/rich-messages.md`.

## Quickstart

1. Create a bot with [@BotFather](https://t.me/BotFather) (`/newbot`) and
   keep the bot token. Enable **Serverless** on the bot, then open
   **CLI Access** and copy the CLI access token (`app<id>:<secret>`).
2. Install the project and link it:

```bash
npm install
npx tgcloud login
```

3. Deploy the handlers and apply the database migration:

```bash
npx tgcloud push
npx tgcloud migrate
```

4. Seed the runtime settings (your chat id and the bot username):

```bash
export TELEGRAM_BOT_TOKEN='<bot token>'
export TGCLOUD_TOKEN='<cli access token>'
export TGCLOUD_APP_ID='app<id>'
python3 scripts/seed.py --owner-chat-id <your chat id> --bot-username <bot username>
```

5. Run the queue check once a minute (cron, systemd timer, or any
   scheduler). The agent task for each run is in `docs/cron-task.md`:

```bash
python3 scripts/queue.py read
```

   The agent reads the printed updates, replies with
   `scripts/telegram.py`, then marks them done with
   `python3 scripts/queue.py ack <update_id>...`.

Send your bot a message. It answers within about a minute.

## Layout

| Path | What it is |
| --- | --- |
| `tgcloud/schema.js` | Database schema: the `updates` queue and the `config` table. |
| `tgcloud/handlers/` | Update handlers: `message`, `callback_query`. |
| `tgcloud/lib/` | Shared handler code: gates, queue writes. |
| `tgcloud/endpoints/queue.js` | Poller-only queue read/ack. Refuses Mini App calls. |
| `scripts/tg_api.py` | Management API client (deploy, run, migrate, webhook). |
| `scripts/telegram.py` | Bot API helpers (send, edit, typing loop, files, getUpdates). |
| `scripts/queue.py` | The queue tool: read, reply helpers, ack, fallback. |
| `scripts/seed.py` | One-off seeding of runtime settings into the database. |
| `docs/` | Architecture, setup, operations, Hermes adoption notes, and limitations. |

## Limits, stated honestly

- **Replies take up to about a minute.** The poller runs once a minute;
  nothing in this design makes answers instant.
- **Typing stays on while Muse works.** Telegram's typing indicator lasts
  about 5 seconds and the Serverless platform has no timers, so the
  handler can only send one pulse on arrival. The continuous typing comes
  from the poller run instead: `scripts/telegram.py typing-loop` re-sends
  the typing action every 2 seconds in the background while the agent
  thinks, and stops about 5 seconds before the reply is delivered, so no
  pulse outlives the answer — the hermes-agent gateway pattern. The poll
  gap of up to a minute stays visible: the handler sends the instant
  "⏳ Queued for Muse..." bubble on arrival and stores its id, and the
  poller edits that bubble into a step log or into the reply. See
  `docs/architecture.md`.
- **The poller reads the queue through `tgcloud run`.** That is a
  management endpoint used off-label as the read path. It works (verified
  at 6–20 ms per call), but Telegram publishes no rate limit, pricing, or
  quota for it. If it ever throttles, the poller falls back to `getUpdates`
  polling automatically.
- **Telegram publishes no pricing or execution limits for Serverless.**
  Nothing here quotes numbers for it, because there are none to quote.
- **Files:** photos and documents up to 20 MB down, 50 MB up (Bot API
  limits). Voice and audio are downloaded but cannot be listened to yet.

## Security

- No token or secret lives in this repo. Bot and CLI tokens come from
  environment variables. `.gitignore` keeps `.env`, `.tgcloud/`, state
  files, and the local queue out of git.
- The bot only serves the chats you allow. See `docs/setup.md`.

## License

MIT. See `LICENSE`.
