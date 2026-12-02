import { table, integer, text } from 'sdk/db';

// The queue: one row per Telegram update, deduplicated on update_id.
// Written by the handlers; claimed, acked, and released by the poller
// through `run` (see endpoints/queue.js). A read atomically claims rows
// (`status='processing'`, `claimed_at` = unix seconds); a claim older
// than QUEUE_LEASE_SECONDS is stale and may be reclaimed. `ack` deletes
// the row and `release` returns it to 'pending'. `release` also raises
// `attempts`; once it reaches QUEUE_MAX_ATTEMPTS the row becomes
// `status='abandoned'` (cleared `claimed_at`) and is never handed out
// again — that is how a row the agent keeps refusing stops burning a
// model turn every lease. `placeholder_message_id` is the arrival bubble
// id: the message handler sends "⏳ Queued for Muse..." in under a second
// and stores its id here, and the poller edits that bubble in place (into
// a step log, or into a plain reply). It is NULL when the bubble send
// failed and for rows queued by the callback_query handler (a press needs
// no bubble); the poller replies fresh then.
export const updates = table('updates', {
  update_id: integer('update_id').primaryKey(),
  body: text('body').notNull(),
  status: text('status').notNull().default('pending'),
  created_at: integer('created_at').notNull().default(0),
  placeholder_message_id: integer('placeholder_message_id'),
  claimed_at: integer('claimed_at').notNull().default(0),
  attempts: integer('attempts').notNull().default(0),
});

// Runtime settings, seeded once with `scripts/seed.py` (never baked into
// deployed code). Keys: `owner_chat_id`, `bot_username`,
// `allowed_group_ids` (a JSON array of chat ids, optional).
export const config = table('config', {
  key: text('key').primaryKey(),
  value: text('value').notNull(),
  updated_at: integer('updated_at').notNull().default(0),
});
