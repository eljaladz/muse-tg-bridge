# The poller task (one minute)

This is the exact procedure for the scheduled agent task that answers
the bot. Run it once a minute. It is written for an agent (a Muse
scheduled task), not for a daemon: the agent does the thinking, the
scripts do the mechanics.

## Each run

1. Export the environment (or inject the tokens from the vault):

```bash
export TELEGRAM_BOT_TOKEN='<bot token>'
export TGCLOUD_TOKEN='<cli access token>'
export TGCLOUD_APP_ID='app<id>'
```

   Under Muse, the two token variables may be omitted: the scripts fall
   back to the Secure Vault (`custom.telegram`, `custom.tgcloud`).
   `TGCLOUD_APP_ID` is public and must always be exported.

2. Read the queue:

```bash
python3 scripts/queue.py read
```

   The output is JSON: `{ok, mode, rows, skipped, max_update_id}`.
   Each row is `{update_id, body, placeholder_message_id}`.
   `placeholder_message_id` is the status bubble id when one exists:
   rows queued before the arrival bubble was removed may still carry
   one — edit it in place as you work (step 4) and turn it into the
   reply (step 5). It is null for callback presses and for ordinary
   message rows; reply fresh then. The owner chat is already locked
   (first chat ever seen); rows from any other chat are skipped and
   counted in `skipped`.

3. If `ok` is false, do nothing and stay silent. The failure counter
   in `state/poll-state.json` handles the switch to `getUpdates` after
   three failures. Report in the main chat only if something fails
   repeatedly (Serverless unreachable, send failing, webhook broken).

4. For each unreplied row from the owner chat, in order:
   - Before starting the typing loop, sweep for stale loops left by
     earlier runs: list them with `pgrep -f 'telegram.py typing-loop'`;
     for each PID, check its age with `ps -o etimes= -p <pid>`; kill
     (SIGTERM) only those older than 180 seconds, then confirm with a
     second `pgrep` that none older than 180 seconds remain. Never use
     `pkill -f` with a bare pattern (it can match the shell running
     the check itself). This sweep exists because a loop whose parent
     run ended abnormally (for example an exec output-drain timeout)
     keeps pulsing every 2 seconds forever — that was the cause of the
     typing pulse appearing after a reply had already arrived.
   - Start the typing loop in the background as soon as you begin
     working on the reply (this is the hermes-agent gateway pattern:
     a long-lived worker re-sends the typing action while the agent
     thinks and uses tools, because one typing pulse lasts only
     ~5 seconds):

```bash
python3 scripts/telegram.py typing-loop <chat_id> &
TYPING_PID=$!
```

     Kill it (`kill $TYPING_PID`) right before delivering the reply
     in step 5 — and then wait about 5 seconds before delivering. A
     typing pulse lives ~5 s from when it was sent, so sending
     immediately after the kill can leave a pulse that outlives the
     reply: the user sees "typing…" after the message has already
     arrived. The settle lets the last pulse expire first. If the run
     ends without a reply (an error, or a row you cannot answer), kill
     the loop and leave the row un-acked so the next run retries it.
     Never leave a typing loop running after the run ends: it sends a
     pulse every 2 seconds forever.
   - A status bubble is only for work that needs tool calls or
     several steps. A plain reply needs none: send it fresh in step
     5 and skip this bullet. When the reply does need several steps,
     send the bubble first, then edit it at milestones into a running
     step log — one line per real step — so the tool calls are visible
     in the chat (this is the hermes-agent `accumulate` pattern: one
     bubble, edited in place). If the row already has a
     `placeholder_message_id`, edit that bubble instead of sending a
     new one:

```bash
python3 scripts/telegram.py send <chat_id> "Processing..."
python3 scripts/telegram.py edit <chat_id> <message_id> "Working on it:

web_search: core.telegram.org/bots/api
run: python3 scripts/telegram.py --help"
python3 scripts/telegram.py edit <chat_id> <message_id> "Working on it:

web_search: core.telegram.org/bots/api
run: python3 scripts/telegram.py --help
edit: docs/cron-task.md
done"
```

     The bubble is the activity log, not the answer: it stays as its
     own message, and the answer arrives as a second, fresh message
     in step 5. Step lines use the form `<verb>: <detail>` —
     `web_search: <url>`, `run: <command>`, `edit: <file>`,
     `read: <file>` — and the log ends with `done` when the work is
     finished. `send` prints the sent message, including its
     `message_id` — keep it, it is the bubble you edit. Keep it to a
     few edits, one per real step (research, reading a file,
     composing). All bubble text is English, plain text with unicode
     symbols only — no emoji. Never edit the bubble to text identical
     to what it already says — Telegram rejects a no-op edit.
   - If the update has `message.text`, answer it in your own voice,
     text only, concise and helpful.
   - If it has `message.photo`, take the largest size (last element)
     and download it:
     `python3 scripts/telegram.py download <file_id> <update_id>`
     It saves to `files/incoming/` and prints the local path. Read the
     image yourself and reply about what is in it, including any
     caption as the user's message. If the download fails (over the
     20 MB bot download limit, or a Telegram error), say so plainly
     instead of guessing what the image shows.
   - If it has `message.document`, download it the same way, read it if
     it is a type you can read (text, PDF, image, spreadsheet) and reply
     about its contents; if you cannot read the type, say what the file
     is (name and size) and that you cannot open that type yet.
   - If it has `message.video`, `message.animation`, `message.voice`,
     or `message.audio`, download it the same way when it is under
     20 MB and describe what you can (for video/animation, read a frame
     if you can; for voice/audio, say you cannot listen to audio yet
     and ask for text instead).
   - If it has no text and no file you can handle, reply once saying
     what you received and what works best.
   - If it is a `callback_query`, answer the press: the press was
     already acknowledged by the handler, so reply in the chat with
     what the button asked for.

5. Deliver the reply. The answer is always a fresh message — the
   step-log bubble from step 4 stays as its own message and is never
   edited into the reply:

```bash
python3 scripts/telegram.py send <chat_id> <text>
```

   Rich replies: use `--parse-mode HTML` (bold, code, links,
   blockquotes) for a formatted answer, or
   `python3 scripts/telegram.py send-rich <chat_id> rich.json` for a
   full rich message (headings, tables, collapsible sections,
   buttons). See `docs/rich-messages.md`. Escape user text before
   wrapping it in HTML tags.

   Nothing is ever pinned, so there is no unpin step. If a stale
   bubble from a failed run is still sitting in the chat, delete it
   with `python3 scripts/telegram.py delete <chat_id>
   <message_id>`.

6. After a reply is sent successfully, ack the update:

```bash
python3 scripts/queue.py ack <update_id>...
```

   Ack even when you could not read a file, once you have replied
   about that. Acknowledge only after replying: an un-acked row is
   re-read on the next run.

7. Sending files back: when you have a file on this machine to send to
   the owner, use:
   `python3 scripts/telegram.py send-file <chat_id> photo <path> [caption]`
   for images, or `document` for anything else. The Bot API upload
   limit is 50 MB; refuse larger files plainly.

## Rules

- Never print or log a secret (bot token, CLI access token).
- Never call `setWebhook` directly while Serverless is deployed; the
  platform owns the webhook. The fallback path in `queue.py` is the
  only place that touches it, and it deletes (never sets) the webhook.
- Stay silent when the queue is empty. Do not send a report for
  routine replies.
