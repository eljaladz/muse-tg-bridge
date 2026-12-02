// Public, non-personal constants for the handlers. No secrets and no
// personal ids here: the owner chat id, the bot username, and the allowed
// group ids live in the `config` database table (see lib/settings.js) and
// are seeded once with `scripts/seed.py`.

// Config keys in the `config` table.
export const OWNER_CHAT_ID_KEY = 'owner_chat_id';
export const BOT_USERNAME_KEY = 'bot_username';
export const ALLOWED_GROUP_IDS_KEY = 'allowed_group_ids';
export const TRUSTED_SENDER_IDS_KEY = 'trusted_sender_ids';

// How many pending updates one queue read returns.
export const QUEUE_READ_LIMIT = 50;

// How long a queue claim stays valid before another read may reclaim the
// row. A poller turn slower than this can be answered twice (ack by id
// still removes the row).
export const QUEUE_LEASE_SECONDS = 300;

// How many times a row may be released before it is abandoned. On the
// third release the row becomes `status='abandoned'` and is never handed
// to the agent again, so one poisoned update cannot burn a model turn
// every lease forever.
export const QUEUE_MAX_ATTEMPTS = 3;
