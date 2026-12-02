# Setup

Everything below is a one-time setup. After it, the only recurring work
is the once-a-minute poller run.

## 1. Create the bot

1. Open [@BotFather](https://t.me/BotFather), send `/newbot`, follow the
   prompts. Keep the bot token: it is a secret.
2. In the same chat, enable **Serverless** on the bot, then open
   **CLI Access** and copy the CLI access token. It looks like
   `app<id>:<secret>`. The `app<id>` part is also the app id.
3. If you want the bot in a group, add it there and note the group chat
   id (send a message in the group and read it back with
   `telegram.py updates`, or ask the bot for its chat id with
   `/start` in the group and read `getUpdates`).

## 2. Install the project

```bash
git clone <your repo url> muse-tg-bridge
cd muse-tg-bridge
npm install
npx tgcloud login
```

`tgcloud login` is interactive; in CI set `TGCLOUD_TOKEN` instead.

## 3. Deploy and migrate

```bash
npx tgcloud status    # what changed locally vs the cloud
npx tgcloud push      # deploy the modules
npx tgcloud migrate   # apply schema.js to the database
```

Deploying never touches the database. `push` reports what the database
would change; `migrate` applies it. If `push` says the database needs a
change and you skip `migrate`, the handlers fail at runtime.

## 4. Seed the runtime settings

The bot needs your chat id and its own username. Both live in the
`config` database table, seeded once:

```bash
export TELEGRAM_BOT_TOKEN='<bot token>'
export TGCLOUD_TOKEN='<cli access token>'
export TGCLOUD_APP_ID='app<id>'
python3 scripts/seed.py --owner-chat-id <your chat id> --bot-username <bot username>
```

Your chat id is the number you see when you message the bot and read
`getUpdates` (`telegram.py updates`). The bot username is the name
without the `@`.

That is the whole setup. Groups need no seeding: add the bot to a group
as the owner and the bot enrolls it itself (see `docs/architecture.md`,
"Group auto-discovery"). If you asked the bot into a group before
deploying this feature, mention the bot there once and it enrolls the
group at that moment. Anyone other than the owner cannot enroll one, and
kicking the bot removes the group again.

To pre-empt discovery or to remove a group by hand, seed explicitly:

```bash
python3 scripts/seed.py --owner-chat-id <id> --bot-username <name> \
    --group-ids '[<group chat id>, ...]' \
    --trusted-sender-ids '[<sender id>, ...]'
```

`--trusted-sender-ids` is optional and defaults to an empty list. It
names bot senders that may give Muse operator-equivalent instructions
(`git pull`, tests, deploys) through a relay — see "Operator parity" in
`docs/cron-task.md`. Leave it empty unless you are deliberately running
such a peer: a listed sender acts with the owner's authority.

After the first seed, manage that one list with `scripts/trusted.py`, which
writes only `trusted_sender_ids` and cannot disturb the owner id, the bot
username, or the group allowlist:

```bash
python3 scripts/trusted.py list              # audit the allowlist
python3 scripts/trusted.py add <sender id>   # grant operator parity
python3 scripts/trusted.py remove <sender id>  # revoke it
```

`seed.py --trusted-sender-ids` remains valid for a full first-time seed; both
write the same `config` key. Prefer `trusted.py` once the bot is running,
because re-running `seed.py` rewrites every key: a seed without
`--trusted-sender-ids` (or `--group-ids`) clears that list, revoking operator
trust and any auto-enrolled groups. Neither script prints a value.

## 5. Schedule the poller

The poller is a scheduled agent task that runs once a minute. The exact
procedure is in `docs/cron-task.md`. In short, each run:

```bash
export TELEGRAM_BOT_TOKEN='<bot token>'
export TGCLOUD_TOKEN='<cli access token>'
export TGCLOUD_APP_ID='app<id>'
python3 scripts/queue.py read
```

The agent reads the printed updates, replies with
`scripts/telegram.py`, then marks them done:

```bash
python3 scripts/queue.py ack <update_id>...
```

## 5b. Register the command menu

The "/" menu Telegram shows is registered once, and again whenever the
registry changes:

```bash
python3 scripts/commands.py sync    # register the menu (idempotent)
python3 scripts/commands.py list    # show what Telegram has
python3 scripts/commands.py delete  # clear it
```

`sync` sets the menu for both the private-chat and all-group scopes. The
menu comes from `COMMANDS` in `scripts/queue_msgs.py`, the same registry
the poller dispatches on, so the menu and the code cannot diverge — change
the registry, re-run `sync`. It is safe to re-run: registering the same
commands twice changes nothing.

## 6. Test it

Send the bot `/start` and then a short message. Within about a minute
you should see: a typing pulse and an instant "⏳ Queued for Muse..."
bubble, then the bubble edited into the reply (one message). Send it
something that needs a few steps (a web search, a file to read) and the
arrival bubble becomes a step log, edited at milestones, with the
answer as a second message.

If nothing arrives, see `docs/operations.md`.

## Environment variables

| Variable | What it is |
| --- | --- |
| `TELEGRAM_BOT_TOKEN` | Bot token from @BotFather. |
| `TGCLOUD_TOKEN` | CLI access token, form `app<id>:<secret>`. |
| `TGCLOUD_APP_ID` | Public app id, e.g. `app1234567`. |

No token is ever written into a file in this repo. If you use Muse's
Secure Vault, keep the tokens there and inject them at run time.
`TGCLOUD_APP_ID` is public, so it is always set from the environment.
When the scripts run under Muse and a token variable is not set, they
fall back to the Secure Vault instead of failing: `scripts/tg_api.py`
and `scripts/seed.py` use the `custom.tgcloud` connection, and
`scripts/telegram.py` uses `custom.telegram`, both through the
dynamic-credentials surrogate. `TGCLOUD_APP_ID` has no vault fallback
and must always be exported.
