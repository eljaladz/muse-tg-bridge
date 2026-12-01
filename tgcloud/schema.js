import { table, integer, text } from 'sdk/db';

// The queue: one row per Telegram update, deduplicated on update_id.
// Written by the handlers; claimed, acked, and released by the poller
// through `run` (see endpoints/queue.js). A read atomically claims rows
// (`status='processing'`, `claimed_at` = unix seconds); a claim older
// than QUEUE_LEASE_SECONDS is stale and may be reclaimed. `ack` deletes
// the row and `release` returns it to 'pending'. `placeholder_message_id`
// is the status bubble id when one exists: the poller sends
// "Processing..." itself when the reply needs several steps, edits it in
// place into a step log as it works, and sends the answer as a fresh
// message. It is NULL for rows queued by the callback_query handler (a
// press needs no bubble) and for ordinary message rows; rows written
// before the bubble was removed may still carry an id.
export const updates = table('updates', {
  update_id: integer('update_id').primaryKey(),
  body: text('body').notNull(),
  status: text('status').notNull().default('pending'),
  created_at: integer('created_at').notNull().default(0),
  placeholder_message_id: integer('placeholder_message_id'),
  claimed_at: integer('claimed_at').notNull().default(0),
});

// Runtime settings, seeded once with `scripts/seed.py` (never baked into
// deployed code). Keys: `owner_chat_id`, `bot_username`,
// `allowed_group_ids` (a JSON array of chat ids, optional).
export const config = table('config', {
  key: text('key').primaryKey(),
  value: text('value').notNull(),
  updated_at: integer('updated_at').notNull().default(0),
});
