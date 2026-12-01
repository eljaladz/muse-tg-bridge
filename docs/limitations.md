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
| Quiet poll gap | Between arrival and the next poller run, nothing runs. The handler sends one ~5 s typing pulse on arrival and then silence. Hermes shows typing for the whole turn. |
| No streaming | Hermes streams tokens live: native `sendMessageDraft` in DMs (Bot API 9.5) or progressive `editMessageText` on a placeholder. The poller answers once, in full. The step-log bubble is the closest fit: edited at milestones, not per token. Draft streaming needs a live process holding the turn open; the poller turn happens in a separate scheduled task, so there are no live deltas to stream. |
| No conversation memory between runs | Each poller run is a fresh agent session. Hermes keeps per-chat sessions in SQLite (`state.db`, FTS5 search), with per-topic isolation, `/new`, `/reset`, and a bounded curated memory (`MEMORY.md` 2,200 chars + `USER.md` 1,375 chars) frozen into the system prompt. This bridge has no transcript: the poller does not know what was said in earlier runs except through the agent's own files. |
| No real-time approvals | Hermes asks before dangerous commands with inline-keyboard buttons (`ea:` exec-approval, `cl:` clarify) and answers the callback within seconds. This bridge queues `callback_query` rows like any other update, so a button press is answered at the next minute tick at the earliest. Telegram expects a callback answer within ~15 s; the poller cannot meet that. |
| No voice | Hermes transcribes voice/audio (local faster-whisper, Groq, OpenAI) and injects it as text. The poller downloads voice/audio but Muse cannot listen to it yet. |
| Bot API media caps | Download 20 MB, upload 50 MB. Photos sent with `sendPhoto` are re-encoded by Telegram to ~1280 px max edge; small text is destroyed. Hermes works around it with `[[as_document]]` (force `sendDocument`), album coalescing, and long-reply-as-`.md`-file. This bridge has none of those yet. |
| No slash commands | Hermes has a shared command registry (`/new`, `/reset`, `/model`, `/retry`, `/undo`, `/topic`, `/sethome`, …) with an auto-registered Telegram menu. This bridge answers free text only. |
| One turn at a time | Hermes processes different chats concurrently (pool 32) and serialises per chat. The poller handles one row per run, in `update_id` order. A burst queues instead of running in parallel. |
| No cron inside the bridge | Hermes runs scheduled automations and delivers them to a home channel. The 1-minute poller task *is* this bridge's cron; there is no in-bridge scheduler. |
| No subagents from Telegram | Hermes spawns isolated subagents for parallel work. A poller run is a single agent turn. |
| Unpublished platform limits | Telegram publishes no rate limit, pricing, quota, SLA, or DB quota for Serverless `run` calls or the platform database. The bridge treats them as unknown (see `architecture.md`). |

## Already at parity with Hermes

These Hermes behaviours are already adopted, and work the same way:

- Typing loop while working: `sendChatAction` every 2 s, killed before delivery, ~5 s settle so no pulse outlives the reply.
- Status bubble edited in place (`accumulate`): one bubble, edited at milestones into a step log, stays as its own message.
- Group gates: `require_mention`, group and sender allowlists, bot-loop guard.
- Dedup by construction: `update_id` primary key.
- Flood cooldown: one answer per run cycle, ack only after replying.
- Explicit owner allowlist (numeric id, seeded, deny by default).
- Media cached to disk before the agent reads it.
- Inline keyboards with short callback prefixes; presses answered from the same queue.
- Per-topic sessions (one session per chat) and a home channel (the owner's DM).

## Adoptable next (fits the constraints)

Ranked by value over effort. None of these needs a long-lived process.

1. **Per-chat transcript** — append each exchange to a bounded file
   under `state/` (or the platform DB) so the poller can answer with
   conversation context. This is the Hermes session-memory idea in its
   cheapest form, and the single biggest reply-quality win available.
2. **Long-reply-as-file** — replies over ~8 messages / 32k chars go
   out as one `.md` document instead of a flood of parts.
3. **`[[as_document]]` convention** — when Muse wants fidelity
   (screenshots, infographics), route through `sendDocument` instead
   of `sendPhoto`.
4. **Album / text+photo coalescing** — hold a photo and an
   immediately-preceding text for a short debounce and answer once.
5. **Reactions** — `setMessageReaction` 👀 on start, 👍 on success,
   👎 on error. One call each; cheap feedback.
6. **Basic slash commands** — `/new` (clear the transcript for the
   chat), `/help`, `/whoami`. Text replies only, no live picker.
7. **Voice transcription** — run a local STT (faster-whisper) on
   downloaded voice/audio and inject the text. Needs an STT install
   on the VM; the bridge side is just a download-then-transcribe step.
8. **Persisted flood cooldown** — record `RetryAfter` windows in
   `state/poll-state.json` so a restart does not fire straight back
   into a ban; resume a split reply from the refused part; never
   re-send an ambiguous send.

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
step-log bubble, owner lock) carry over unchanged.
