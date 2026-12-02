# Limitations of Muse on this bridge

An honest account of what Muse cannot do (or cannot do well) over
`muse-tg-bridge`, compared against the
[hermes-agent](https://github.com/nousresearch/hermes-agent) Telegram
gateway, which is the reference design. The short version: the two
systems share the same Bot API, but Hermes is a long-lived gateway
process and this bridge is a reactive Serverless handler plus a
once-a-minute poller. Everything below follows from that one
difference.

## Hard limits (architecture, not bugs)

| Limit | What it means in practice |
| --- | --- |
| 1-minute poll floor | A reply takes ~1-2.5 minutes. The scheduler never ticks faster than once a minute, and no process runs between ticks. Hermes long-polls and answers in under a second. Nothing in Hermes reduces this floor; its speed comes from being always on. |
| Quiet poll gap | Between arrival and the next poller run, the handler has already sent the instant "⏳ Queued for Muse..." bubble and one ~5 s typing pulse, so the chat is never silent. Hermes shows typing for the whole turn before any answer. |
| No streaming | Hermes streams tokens live: native `sendMessageDraft` in DMs (Bot API 9.5) or progressive `editMessageText` on a placeholder. The poller answers once, in full. The step-log bubble is the closest fit: edited at milestones, not per token. Draft streaming needs a live process holding the turn open; the poller turn happens in a separate scheduled task, so there are no live deltas to stream. |
| Thin conversation memory | Each poller run is a fresh agent session, but `scripts/transcript.py` now keeps the last 100 turns per chat at `state/transcripts/<chat_id>.jsonl`, and the poller reads the last 15 as context. That is a short rolling window, not Hermes's per-topic SQLite sessions with FTS5 search and a curated memory (`MEMORY.md` 2,200 chars + `USER.md` 1,375 chars frozen into the system prompt). The bridge keeps the raw transcript only, capped at 100 turns, so older context falls off. |
| No real-time approvals | Hermes asks before dangerous commands with inline-keyboard buttons (`ea:` exec-approval, `cl:` clarify) and answers the callback within seconds. This bridge queues `callback_query` rows like any other update, so a button press is answered at the next minute tick at the earliest. Telegram expects a callback answer within ~15 s; the poller cannot meet that. |
| No voice | Hermes transcribes voice/audio (local faster-whisper, Groq, OpenAI) and injects it as text. The poller downloads voice/audio but Muse cannot listen to it yet. |
| Bot API media caps | Download 20 MB, upload 50 MB. Photos sent with `sendPhoto` are re-encoded by Telegram to ~1280 px max edge; small text is destroyed. Hermes works around it with `[[as_document]]` (force `sendDocument`). This bridge sends 4001–32768 characters as one rich `markdown` message, chunks below 4000 characters as a fallback, and falls back to a `.md` document above 32768 characters or 8 chunks, but has no `[[as_document]]` sender. Media-group updates are coalesced into one task, not sent as an album. |
| Few slash commands | Hermes has a shared command registry (`/new`, `/reset`, `/model`, `/retry`, `/undo`, `/topic`, `/sethome`, ...) with an auto-registered Telegram menu. This bridge handles four, inside `queue.py read` before the model sees anything: `/new`, `/reset`, `/status`, `/help`. There is no registry and no Telegram command menu, and nothing else is a command. |
| One turn at a time | Hermes processes different chats concurrently (pool 32) and serialises per chat. The poller works through the tasks returned by one `read` (up to 50 rows) sequentially in one agent turn, in `update_id` order; a task may hold several bodies. It never runs model turns in parallel, so a burst queues. |
| No cron inside the bridge | Hermes runs scheduled automations and delivers them to a home channel. The 1-minute poller task *is* this bridge's cron; there is no in-bridge scheduler. |
| No subagents from Telegram | Hermes spawns isolated subagents for parallel work. A poller run is a single agent turn. |
| Unpublished platform limits | Telegram publishes no rate limit, pricing, quota, SLA, or DB quota for Serverless `run` calls or the platform database. The bridge treats them as unknown (see `architecture.md`). |
| 300 s queue lease | `read` claims rows for 300 seconds (`QUEUE_LEASE_SECONDS`). A turn that takes longer than 5 minutes can be reclaimed and answered a second time; the late ack from the first run is safe, so the risk is a duplicate answer, not a lost one. `queue.py release` un-claims after a transient failure so the next run retries at once. |
| Bounded transcript | The per-chat transcript keeps the last 100 turns; the poller reads the last 15. Older context is gone. `/new` and `/reset` clear the file. |
| Document fallback loses formatting | Replies above 32768 chars or 8 chunks go out as a `.md` document with a caption capped at 1024 chars. The text stays Markdown, but it arrives as a file, not as a formatted Telegram message. |
| Cooldown blocks all outbound calls | While a Telegram 429 cooldown is active, every outbound call (message, edit, typing pulse, document upload) is refused locally. The run must release the task and let a later run deliver it; nothing queues itself for retry. |
| Placeholder bubble is best-effort | The arrival bubble is one extra Telegram call from the handler; if that call fails the update is still queued with a null placeholder, and if the poller never runs the bubble sits at "⏳ Queued for Muse..." until a later run edits it. It is a status message, not a delivery guarantee. Coalesced bursts keep one bubble and delete the siblings; a redelivered update deletes its duplicate bubble. |

## Already at parity with Hermes

These Hermes behaviours are already adopted, and work the same way:

- Typing loop while working: `sendChatAction` every 2 s, killed before delivery, ~5 s settle so no pulse outlives the reply.
- Status bubble edited in place (`accumulate`): one bubble, edited at milestones into a step log, stays as its own message.
- Group gates: `require_mention`, group and sender allowlists, bot-loop guard.
- Dedup by construction: `update_id` primary key.
- Persisted flood cooldown: a Telegram 429 sets `flood_until` in `state/poll-state.json` (atomic read-merge-write), and every outbound call is refused locally until it expires.
- Explicit owner allowlist (numeric id, seeded, deny by default).
- Media cached to disk before the agent reads it.
- Inline keyboards with short callback prefixes; presses answered from the same queue.
- Per-topic sessions (one session per chat) and a home channel (the owner's DM).
- Per-chat transcript: the last 100 turns at `state/transcripts/<chat_id>.jsonl`, read back as context (last 15).
- Queued command interception: `/new`, `/reset`, `/status`, `/help` are answered by `queue.py read` before the model sees anything.
- Instant arrival bubble: the handler sends "⏳ Queued for Muse..." in under a second and stores its id; the poller edits that bubble in place (step log, or the final reply).

## Adoptable next (fits the constraints)

Ranked by value over effort. None of these needs a long-lived process.

1. **`[[as_document]]` convention** — when Muse wants fidelity
   (screenshots, infographics), route through `sendDocument` instead
   of `sendPhoto`.
2. **Reactions** — `setMessageReaction` 👀 on start, 👍 on success,
   👎 on error. One call each; cheap feedback.
3. **Voice transcription** — run a local STT (faster-whisper) on
   downloaded voice/audio and inject the text. Needs an STT install
   on the VM; the bridge side is just a download-then-transcribe step.
4. **Searchable transcript** — Hermes indexes sessions with FTS5. The
   bridge's JSONL transcript is a rolling window with no index, so old
   context is neither searchable nor summarised.

## Cannot be made identical without changing the architecture

These need a live process, and adopting them means replacing the
bridge with a gateway — a different system, not a revision of this
one:

- Sub-second replies and live token streaming.
- Real-time callback answers (approvals, clarifications, pickers).
- Cron automations and proactive delivery beyond the 1-minute task.
- Cross-chat concurrent turns and parallel subagents.
- A local Bot API server for the >20 MB escape hatch (needs a daemon
  plus `api_id`/`api_hash`; blocked on this VM the same way the
  tunnel was).

That is a deliberate trade, not a gap to close quietly: the bridge
runs with no server, no domain, no tunnel, and no bill, and it
survives VM resets because everything durable lives in `/home` or
the platform database. Hermes needs an always-on host. If the owner
ever gets a stable VPS, running the Hermes gateway there is the
honest path to parity — and this repo's patterns (gates, typing loop,
step-log bubble, deterministic owner) carry over unchanged.
