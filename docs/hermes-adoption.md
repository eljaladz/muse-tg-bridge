# Hermes adoption

[Hermes Agent](https://github.com/nousresearch/hermes-agent) (Nous
Research, MIT) is a Telegram gateway for an AI agent, built on
python-telegram-bot with long polling. This repo adopts its ideas where
they fit a Serverless + once-a-minute poller, and deliberately skips the
ones that do not.

## Adopted

| Idea | How it lands here |
| --- | --- |
| Typing pulse and arrival bubble | `handlers/message.js` sends `sendChatAction` typing immediately and an instant "⏳ Queued for Muse..." bubble, whose id the poller reuses. See `docs/architecture.md`. |
| Continuous typing loop, VM-side | The poller run is a live agent session, so it keeps typing alive the hermes way: `scripts/telegram.py typing-loop <chat_id>` re-sends `sendChatAction` every 2 s in the background while the agent thinks and uses tools, and is killed before the reply is delivered. One pulse lasts ~5 s; the loop is what makes it continuous. The handler cannot do this (it returns in under a second), so the loop lives in the poller, not in Serverless. The 2-second pace matches Hermes `_keep_typing`, which sends every 2 seconds. The loop is killed and the run waits ~5 s before delivering, so no pulse outlives the reply — a pulse sent just before the kill would otherwise keep showing "typing…" after the message arrived. |
| Status bubble, edited in place (`accumulate`) | Hermes `display.tool_progress_grouping: accumulate` edits one bubble in place as tools run instead of one message per tool. The handler sends the arrival bubble ("⏳ Queued for Muse..."), and the poller edits that same bubble: at milestones into a running step log when the reply needs tool calls or several steps — one action line per real step, plain unformatted text, each line starting directly with its category emoji (`📚 Loading telegram-bot-gateway docs`, `🔍 Searching Telegram Bot API file URL`, `📝 Edit scripts/telegram.py`), with no markup, no lead-in header and no trailing `done` — or straight into the final reply when the answer is plain. A step log stays as its own message and the answer arrives fresh; a plain answer is the edited bubble. Never pinned: Hermes never pins, and a pin would cost an extra unpin call. |
| Tool progress shown in chat | While working on a reply that needs several steps, edit the status bubble into an accumulating step log instead of working silently. Keep it to a few edits, one per real step (research, reading a file, composing). The poller run is the agent, so each line is a real progress note, not a per-token stream. |
| Group gates first | `require_mention` (a message must mention the bot or reply to it), group chat allowlist, sender allowlist, bot-loop guard. See `tgcloud/lib/gates.js`. |
| Dedup by construction | `update_id` is the primary key of the `updates` table; redelivery stores once. |
| Flood cooldown | The poller answers one update per run cycle and acks only after replying; a burst queues instead of flooding. |
| Explicit owner allowlist | The owner chat id is seeded, not guessed. |
| Webhook secret check | Not applicable (the platform owns the webhook), replaced by the platform's own delivery and the `config` gate. |
| Bounded state files | `state/poll-state.json` keeps the replied list to the last 5000 ids. |
| Media cached to disk first | `telegram.py download` saves the file locally before the agent reads it. Bot API limits: 20 MB down, 50 MB up. |
| Inline keyboards with short callback prefixes | `callback_query` is answered first (exactly once), then queued. The poller answers presses from the same queue. |
| Per-topic sessions | The poller treats each chat (DM or group) as its own session; group gates keep topics apart. |
| Home channel | The owner's DM is the home channel: the deterministic owner (`OWNER_CHAT_ID` or seeded `config.owner_chat_id`) means only the owner's chat is answered. |

## Skipped (and why)

| Idea | Why not |
| --- | --- |
| Streaming tokens into the message | `sendMessageDraft` is DM-only and needs a live process; the poller answers once, in full. The status bubble is the closest fit: edited at milestones into a step log, while the answer arrives as a separate fresh message. |
| Pin while working | Hermes never pins. The status bubble is not pinned either. |
| Long-polling gateway process | The whole point of this repo is no long-lived process. |
| In-process memory of the session | The poller is a scheduled task; durable memory lives in the agent's own files, not in this repo. |

## The rule for new ideas

Adopt an idea only if it survives the three constraints: it must work
in a reactive handler, it must survive a one-minute poll floor, and it
must not add a third system. If it fails any of the three, it belongs
in the poller's agent instructions, not in this repo.

## Parity gaps

The full honest account lives in `docs/limitations.md`. In short:
already at parity are the typing loop, the accumulate bubble, gates,
dedup, flood cooldown, owner allowlist, media caching, callback
prefixes, per-topic sessions, the home channel, the instant arrival
bubble, and the shared per-chat transcript. Adoptable next, in order:
the `[[as_document]]` convention, reactions, and voice transcription.
Not adoptable without replacing the bridge with a live gateway
process: sub-second replies, live token streaming, real-time callback
answers, in-bridge cron, concurrent turns, and the local Bot API
server. That is a deliberate trade: no server, no domain, no tunnel,
no bill, and it survives VM resets.
