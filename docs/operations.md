# Operations

## Daily state

- The bot's webhook is owned by the platform. Check it with
  `npx tgcloud webhook` (or `python3 scripts/tg_api.py webhook`). If it
  drifts from the deployed handlers, `npx tgcloud webhook sync` repairs
  it. Never call `setWebhook` directly while Serverless is deployed: it
  breaks delivery until the next sync.
- The queue is in the platform database. `python3 scripts/queue.py count`
  shows the pending count.
- The poller state is local: `state/poll-state.json` (mode, failures,
  offset, owner chat id, replied ids). It is gitignored.

## Deploying a change

```bash
npx tgcloud status
npx tgcloud push
npx tgcloud migrate        # only when schema.js changed
```

After a handler change, send the bot a test message and watch the next
poller run. A bad deploy fails fast: the handler throws, Telegram
retries the update, and the error shows in `npx tgcloud logs`
(if available) or in the next `run` test.

## Rollback

- **Handlers:** `npx tgcloud push` again with the previous code, or
  `python3 scripts/tg_api.py deploy --force` from the previous checkout.
- **Webhook:** the platform re-derives it from the deployed handlers on
  every push. `npx tgcloud webhook sync` forces a re-check.
- **Poller mode:** if the poller is stuck in `getupdates` mode,
  `python3 scripts/queue.py mode` shows why; fix the platform access
  (token, app id), and the next read recovers automatically.
- **Queue stuck:** if a row never acks (the poller keeps re-reading it),
  delete it with `run endpoints/queue` op `ack` and the row's
  `update_id`.

## After a machine reset

Everything in this repo lives in your home directory, and the queue
lives on Telegram's platform, so a reset loses no messages. The only
post-reset steps are:

1. Re-export the three environment variables (or re-inject them from
   the vault).
2. Resume the once-a-minute poller schedule.
3. Verify: `python3 scripts/queue.py count` and
   `python3 scripts/tg_api.py webhook`.

No redeploy is needed. No secret is lost (they were never on the
machine in a file).

## Troubleshooting

| Symptom | Likely cause | Fix |
| --- | --- | --- |
| Bot never answers, queue grows | Handler throwing | `npx tgcloud run handlers/message` with a test update; check the error. Usually a missing seed (`scripts/seed.py`). |
| "owner_chat_id is not set" | Settings never seeded | Run `scripts/seed.py`. |
| Poller prints `ok: false` once | Transient platform error | Wait; three failures in a row trigger the getUpdates fallback. |
| Poller stuck in `getupdates` mode | Platform unreachable | Check `TGCLOUD_TOKEN` and `TGCLOUD_APP_ID`; the next read recovers on its own. |
| `409 Conflict` on getUpdates | A webhook is still set | In fallback mode the poller deletes the webhook itself. If you called getUpdates by hand, delete the webhook first (`telegram.py webhook delete`). |
| Reply arrives twice | A row was acked after the reply failed to send | The reply was sent but the ack did not reach the queue; dedup by `update_id` in `state/poll-state.json` (`replied`). |
