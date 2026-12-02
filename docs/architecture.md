# Architecture

## The two halves

The bridge has exactly two parts, and no third system.

1. **Telegram Serverless (the front door).** JavaScript handlers run on
   Telegram's platform. They answer every update reactively: gate the
   sender, send a typing pulse (in the message's forum thread), send an
   instant "⏳ Queued for Muse..." bubble in a DM only, write the update
   into the platform database, return. They never wait for Muse and
   never hold state between calls.
2. **The poller (your machine).** A scheduled agent task runs once a
   minute. It claims the queue through `tgcloud run` (a lease, below),
   answers through the Bot API as a fresh message — preceded, when the
   work needed several steps, by a step-log bubble that stays as its
   own message — then acks the whole task by its update ids. It also
   records both turns of the exchange in the chat's transcript file.
   See `cron-task.md` for the exact procedure.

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

Deploying never touches the database. `push` reports what the database
would change; `migrate` applies it. If you change the schema and you
skip `migrate`, the handlers fail at runtime. Adding the `claimed_at`
column was an ordinary migration — `push`, then `migrate` backfills the
default. Runtime settings (`owner_chat_id`, `bot_username`,
`allowed_group_ids`) are rows in the `config` table, seeded once with
`scripts/seed.py`; group membership after that is maintained by the bot
itself.

## The queue lease

`read` is also the claim. In one statement it takes the pending rows
and any `processing` rows whose lease has expired (`claimed_at < now -
300`), sets them `processing` with `claimed_at = now`, and returns
them. `endpoints/queue.js` performs the whole claim as a single
`UPDATE ... WHERE update_id IN (SELECT ...) ... RETURNING ...`, so two
concurrent readers cannot claim the same row.

The lease length is `QUEUE_LEASE_SECONDS` (300 seconds) in
`tgcloud/lib/config.js`. Its job is to cover a run that dies mid-turn:
the row is not deleted, so after 5 minutes the next `read` takes it
back. The flip side is the cost — a turn that legitimately runs longer
than 5 minutes can be reclaimed and answered twice. Ack is by update
id and idempotent, so a late ack from the first run is harmless.

`ack` deletes rows by id and reports `acked` from the rows affected.
`release` is the polite exit: it resets ids to `pending` with
`claimed_at = 0`, so a transient failure is retried on the next tick
instead of waiting out the lease — bounded by `attempts`, which it
raises. At `QUEUE_MAX_ATTEMPTS` (3, in `tgcloud/lib/config.js`) the row
becomes `status='abandoned'` with `claimed_at = 0` and is never claimed
again, so one row the agent keeps refusing cannot burn a model turn
every lease; `read` excludes abandoned rows and the release reply counts
the ones that just crossed the line. `count` returns `rows`
(pending + processing), `abandoned`, and `oldest_created_at` (for
`/status`'s `oldest_age`). `settings` returns `owner_chat_id`,
`bot_username`, `allowed_group_ids`, and `trusted_sender_ids` from the
`config` table.

## Who may be answered

The owner chat is fixed, never guessed. `OWNER_CHAT_ID` in the
environment wins; when it is unset, the poller reads the seeded
`config.owner_chat_id` through the `settings` op. A row is answerable
when it comes from the owner or from an allowlisted group; every other
chat is skipped and counted in `skipped`, and the rows are deleted so
they cannot fill the read window. The old "first chat ever seen becomes
the owner" behavior is gone: a stray first message can no longer claim
the bot.

In a group the handler is stricter still: the group must be allowlisted
*and* the message must address the bot — an `@bot_username` mention
(which also covers `/command@bot_username`) or a reply to one of the
bot's own messages. The owner gets no bypass there; a bare message is
not for the bot.

## Trusted senders

`config.trusted_sender_ids` lists sender ids the operator grants
owner-equivalent authority. Every task carries `sender_id`,
`sender_is_bot`, and a single `sender_role` resolved in one place
(`queue_msgs.sender_role`): `owner` when `from.id` equals the resolved
owner id, `trusted_bot` for a listed bot, `bot_relay` for an unlisted
bot, and `guest` for any other human. `sender_trusted` is only the
roll-up of the two trusted roles. An unresolved owner id or allowlist
grants nobody that role — never "first sender seen". A task is one
sender, so a mixed burst never mixes authority. What the role permits is
the runbook's rule; see `docs/cron-task.md`, "Operator parity".

## Group auto-discovery

`config.allowed_group_ids` is maintained by the bot itself, so adding a
group needs no seeding step. Two paths cover every case:

- `handlers/my_chat_member.js` runs when the bot's own membership
  changes. If the **owner** added the bot (`new_chat_member.status` is
  `member` or `administrator`, `from.id` is `owner_chat_id`), the group
  id is appended to `config.allowed_group_ids`. A status of `left` or
  `kicked` removes it — a group the bot is no longer in must never stay
  allowlisted. Anyone other than the owner cannot enroll a group.
- `handlers/message.js` covers the group the bot was already in before
  this deploy, where no `my_chat_member` event fires. When the owner
  addresses the bot in an unlisted group, the group is enrolled on the
  spot and the message is answered. A stranger's mention enrolls
  nothing and is still rejected by the gate.

Both writes are idempotent `INSERT ... ON CONFLICT DO UPDATE` on the
`config` row, through `lib/settings.js` (`addAllowedGroupId`,
`removeAllowedGroupId`). The poller re-reads the allowlist from
`settings` on every run, so a group enrolled a moment ago is answered on
the next tick without a restart; if that lookup fails it falls back to
the last known list, and only an unknown scope with no cache leaves
rows untouched rather than deleting them.

## Transcript and coalescing

`scripts/transcript.py` keeps a bounded transcript per conversation at
`state/transcripts/<chat_id>.jsonl`, or
`state/transcripts/<chat_id>_<thread_id>.jsonl` for a forum topic: each
topic is its own conversation and must not inherit the room's history.
One JSON record per turn, the last 100 kept. The cron procedure appends
the user turn when a run starts and the assistant turn before acking,
so the file on disk is the conversation the next run sees. `read`
returns the last 15 records as `history` with each task — enough
context without re-reading Telegram. Its CLI is
`append <chat_id> <role> <text> [--media path ...] [--thread-id N]`,
`get <chat_id> [--max-turns N] [--thread-id N]`, and
`clear <chat_id> [--thread-id N]`.

The task also carries the conversation's addressing: `thread_id` (the
forum topic to answer in), `reply_to_id` (the message to reply under)
and `reply_header`. `reply_header` is `to: @sender` plus a blank line
when another bot sent the message, so a bot-to-bot answer opens with
its recipient, and empty for a human.

## The outbound path

`scripts/telegram.py send` picks the transport: up to 4000 characters
go as one `sendMessage`, unless the text carries Markdown that needs
the rich parser (a GFM table, a check list, a code fence); 4001–32768
characters go as one `sendRichMessage` with the `markdown` variant, so
a long answer is a single message instead of `(1/N)` parts. A rich
send that Telegram rejects falls back to paragraph-aware chunks of at
most 4000, each balanced for simple HTML tags, and above 32768
characters or more than 8 chunks the text is written to
`files/outgoing/<unix_ts>_reply.md` and sent as a document with a
caption capped at 1024 characters. These are bridge policy constants,
not platform limits; the chunk and document fallbacks lose rich
formatting. `parse_mode=HTML` skips the rich rung — its tags are not
Markdown. See `docs/rich-messages.md`.

`--thread-id` and `--reply-to` target a forum topic and the incoming
message: `send`, `send-file`, `send-rich`, `typing` and `typing-loop`
all accept them, and the poller passes the task's `thread_id` and
`reply_to_id` so every part of an answer lands in the same topic. Both
are optional and frequently null (a DM has no thread; a callback press
has no reply target), so each flag is added only when its value is
non-null. On a multi-part answer the reply target is used on the first
part only.

A Telegram 429 (or an `ok:false` envelope with `error_code:429`)
records `flood_until = now + parameters.retry_after` (30 seconds when
Telegram omits it) in `state/poll-state.json`, by atomic
read-merge-write shared by `tg_api.py` and `telegram.py`. While the
cooldown is active every outbound call — message, edit, typing pulse,
document upload — is refused locally with a log line instead of
hammering Telegram. The refusal is transient by design: the run
releases the task and a later run delivers it.

## Arrival: the instant bubble

In a private chat the handler sends the placeholder bubble
("⏳ Queued for Muse...") on arrival, in well under a second, and
stores its message id in the queue row as `placeholder_message_id`.
That bubble closes the quiet poll gap: without it the user would see
one ~5 s typing pulse and then silence until the next poller tick. It
is a plain Bot API `sendMessage` from the handler — no daemon, no
tunnel, no background watcher on the VM.

In a group or supergroup the handler sends no bubble at all: admin bots
in the room answer arrival bubbles, so group arrivals queue silently
and the poller answers in the topic thread. Everything the handler does
send carries `message_thread_id` when the update has one, so the typing
pulse and any error notice land in the same thread as the message.

The bubble is best-effort. If the send fails, the handler still queues
the update with a NULL placeholder and the poller replies as a fresh
message. When the id exists the poller reuses the bubble instead of
sending a second one: it edits it in place into a step log while
multi-step work runs, or straight into the final reply when the answer
is plain. See `cron-task.md` steps 4 and 5.

No bubble is ever left orphaned. A queued command's confirmation edits
its arrival bubble (falling back to a fresh message when the edit
fails); a coalesced burst keeps the first bubble as the task's and
deletes the siblings; a redelivered update whose `update_id` was
already queued deletes the second bubble; and a failed queue write
deletes the bubble before the error notice.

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
  arrives), nothing runs on the VM — but the handler has already sent
  the typing pulse *and* the instant "⏳ Queued for Muse..." bubble, so
  the user sees feedback within a second and the chat is never silent.
  That is the whole point of the arrival bubble above.
- **While the poller run works** (the agent is thinking and using
  tools), the run itself is a live session, so it keeps typing alive
  the hermes-agent way: a background loop re-sends `sendChatAction`
  every 2 seconds (`scripts/telegram.py typing-loop <chat_id>`) until
  the reply is delivered, then stops itself after `--max-duration`
  (120 seconds by default) if it is still running. When the work needs
  tool calls or several steps, the run edits the arrival bubble at
  milestones into a running step log — one emoji-prefixed action line
  per real step, plain unformatted text (`📖 Read
  tgcloud/handlers/message.js`, `🐍 python3 scripts/telegram.py download
  123 456`, `✉️ Delivering response`; no markup, no lead-in line, no
  trailing marker) — so the work is visible in the chat. The bubble then
  stays as its own message: it is the activity log, and the answer
  arrives as a second, fresh message. When the answer is plain and fits
  one message, the run edits the bubble into the reply itself, so a
  simple turn is one message; a longer answer is sent fresh (chunked or
  as a document) and the bubble is deleted. See `docs/cron-task.md`
  step 4. Nothing is ever pinned: Hermes never pins, and pinning would
  cost an extra unpin call.

One more detail Hermes gets right and this bridge copies: the typing
loop is killed *and then the run waits about 5 seconds* before the
answer is delivered. A typing pulse lives ~5 s from when it is sent, so
killing the loop and sending immediately can leave a pulse that
outlives the reply — the user sees "typing…" after the message has
already arrived. The 5-second settle lets the last pulse expire first.
The bubble edits happen while the loop is still running, so they are
not affected by the settle.

So the signal is alive from arrival: an instant bubble plus one typing
pulse from the handler, a continuous typing loop while the agent works
(the poller), and the bubble edited in place — into a step log for
multi-step work, or into the final reply for a plain one. Nothing is
silent, and no daemon runs between ticks.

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
during the fallback are answered the same way — but with no arrival
bubble (`getUpdates` rows have no `placeholder_message_id`), so the run
sends a fresh status bubble only for multi-step work, and the answer
as a fresh message.

## Data flow, one message

```
1. You send a message.
2. Platform delivers it to handlers/message.js (webhook owned by the
   platform; you never set it by hand).
3. Handler reads settings from the config table, gates the sender.
4. Handler sends sendChatAction typing (best-effort, ~5 s) and an
   instant placeholder bubble, then inserts the update into `updates`
   (INSERT OR IGNORE) as status='pending', claimed_at=0, with the
   bubble's message id as `placeholder_message_id` (NULL if that send
   failed).
5. Poller (next minute) `read`-claims the pending row: one UPDATE sets
   it processing with claimed_at=now and returns it, together with the
   task's update_ids and the last 15 transcript records as `history`.
6. Poller starts the typing loop, records the user turn in the
   transcript, and edits the arrival bubble — at milestones into a step
   log when the reply needs tool calls or several steps, or into the
   final reply itself for a plain answer that fits one message. It
   kills the loop, waits ~5 s for the last pulse to expire, then
   delivers: the step-log bubble stays and the answer is a fresh
   message; a plain answer is the edited bubble. A plain answer over
   4000 characters is sent fresh (chunked or as a document) and the
   bubble deleted.
7. Poller records the assistant turn, then acks the task's update_ids:
   the rows are deleted. A run that died instead is reclaimed after
   the 300-second lease.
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
