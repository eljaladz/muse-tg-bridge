# Architecture

## The two halves

The bridge has exactly two parts, and no third system.

1. **Telegram Serverless (the front door).** JavaScript handlers run on
   Telegram's platform. They answer every update reactively: gate the
   sender, send a typing pulse, write the update into the platform
   database, return. They never wait for Muse and never hold state
   between calls.
2. **The poller (your machine).** A scheduled agent task runs once a
   minute. It reads the queue through `tgcloud run`, answers through
   the Bot API as a fresh message — preceded, when the work needed
   several steps, by a step-log bubble that stays as its own message —
   and acks the row. See `cron-task.md` for the exact procedure.

There is no Cloudflare Worker, no tunnel, and no extra hosted component.
That is a deliberate choice, not a missing piece: every added system is
another credential, another failure mode, and another bill.

## Why the queue lives in the platform database

The handlers are strictly reactive: no cron, no timers, no background
work, no filesystem. They cannot push an update to the owner's machine.
So the update has to wait somewhere the poller can reach. The platform
database is that place: the `updates` table is the queue, `update_id` is
its primary key (dedup by construction), and `endpoints/queue.js` is the
poller's read/ack path through `tgcloud run`.

The read path was verified live: insert 0.019 s, read 0.006 s, ack
0.019 s per call, and a 9-message stress test at 3 messages per minute
passed with zero failures. The caveat is in `README.md`: `run` is a
management endpoint used off-label as the read path, and Telegram
publishes no rate limit, pricing, or quota for it. If it ever throttles,
the poller falls back to `getUpdates` (below) instead of failing.

## The typing problem, stated honestly

The desired experience is a typing indicator that stays on from the
moment a message arrives until the reply lands, with the work visible
in the chat. Hermes gets this for free: its gateway is a long-lived
process, so `_keep_typing` re-sends `sendChatAction` every 2 seconds
for the whole turn, and its tool-progress bubbles use `accumulate`
grouping — one bubble, edited in place as tools run. This bridge has
no long-lived process and a one-minute poll floor, so it covers the
same ground in two halves:

- **Before the poller run starts** (up to a minute after the message
  arrives), no process is running, so nothing can pulse typing. The
  handler therefore sends one typing pulse (~5 s, free) on arrival and
  nothing else: a status bubble is only worth showing when the reply
  needs tool calls or several steps, and the handler cannot know that
  yet. A plain reply arrives as one fresh message, with no bubble
  before it. The poll gap is quiet by design.
- **While the poller run works** (the agent is thinking and using
  tools), the run itself is a live session, so it keeps typing alive
  the hermes-agent way: a background loop re-sends `sendChatAction`
  every 2 seconds (`scripts/telegram.py typing-loop <chat_id>`) until
  the reply is delivered. When the work needs tool calls or several
  steps, the run also sends one status bubble ("Processing...") and
  edits it at milestones into a running step log — one line per real
  step (`web_search: <url>`, `run: <command>`, `edit: <file>`, ending
  with `done`) — so the tool calls are visible in the chat. The bubble
  stays as its own message: it is the activity log, not the answer.
  The answer is a second, fresh message. See `docs/cron-task.md`
  step 4. Nothing is ever pinned: Hermes never pins, and pinning
  would cost an extra unpin call for nothing.

One more detail Hermes gets right and this bridge copies: the typing
loop is killed *and then the run waits about 5 seconds* before the
answer is delivered. A typing pulse lives ~5 s from when it is sent, so
killing the loop and sending immediately can leave a pulse that
outlives the reply — the user sees "typing…" after the message has
already arrived. The 5-second settle lets the last pulse expire first.
The bubble edits happen while the loop is still running, so they are
not affected by the settle.

So the signal is alive twice: one pulse on arrival (the handler),
then a continuous typing loop while the agent works (the poller), plus
a "Processing..." bubble only when the work needs several steps. The
only quiet stretch left is inside the poll gap, where nothing runs.

The hard limits behind this: Telegram's `sendChatAction` typing lasts
about 5 seconds, Serverless handlers return in under a second and
cannot run a loop, and no scheduler in the loop ticks faster than one
minute. The typing loop lives in the poller run, not in the handler,
because the poller run is the only long-lived process in this design.
If Telegram ever adds timers or a longer typing TTL, the handler is the
only place that changes.

## The fallback state machine

`scripts/queue.py` owns the mode. State: `state/poll-state.json`.

```
serverless ── run fails ──> failures += 1
   │                            │
   │                     failures < 3: stay, report the error
   │                            │
   │                     failures == 3: deleteWebhook, mode = getupdates
   │
getupdates ── run count succeeds ──> webhook sync, mode = serverless
   │
   └─ run count fails ──> getUpdates with the stored offset
```

Why delete the webhook before `getUpdates`: polling and a webhook are
mutually exclusive; `getUpdates` returns a 409 while a webhook is set.
Recovery is the mirror image: once a `run` call succeeds again, the
poller re-syncs the platform webhook (the platform derives it from the
deployed handlers) and resumes reading the queue. Updates received
during the fallback are answered the same way: a step-log bubble when
they have one, and the answer as a fresh message.

## Data flow, one message

```
1. You send a message.
2. Platform delivers it to handlers/message.js (webhook owned by the
   platform; you never set it by hand).
3. Handler reads settings from the config table, gates the sender.
4. Handler sends sendChatAction typing (best-effort, ~5 s) and
   inserts the update into `updates` (INSERT OR IGNORE). It sends no
   status bubble: `placeholder_message_id` is NULL.
5. Poller (next minute) reads pending rows via run endpoints/queue.
6. Poller starts the typing loop; if the reply needs tool calls or
   several steps, it sends a "Processing..." bubble and edits it at
   milestones into a step log, kills the loop, waits ~5 s for the last
   pulse to expire, then sends the answer as a fresh message. The
   bubble stays as the activity log. A plain reply is sent as a fresh
   message with no bubble at all (or the row's bubble is turned into
   the step log, when the row carries one from before the arrival
   bubble was removed).
7. Poller acks the row (run endpoints/queue ack). The row is deleted.
```

## What the platform gives you for free

- The webhook: derived from deployed `handlers/*`, refreshed on push.
- Dedup: `update_id` primary key.
- No server to run, patch, or pay for separately (Telegram publishes
  no pricing for Serverless; see the limits in `README.md`).

## What it does not give you

- No read path out of the box: the queue endpoint is our own module.
- No timers, cron, or background work.
- No published limits, SLA, or DB quota. Do not quote numbers for any
  of these.
