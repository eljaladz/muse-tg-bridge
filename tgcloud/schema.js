import { table, integer, text } from 'sdk/db';

// The queue: one row per Telegram update, deduplicated on update_id.
// Written by the handlers, read and acked by the poller through `run`
// (see endpoints/queue.js). `placeholder_message_id` is the status
// bubble id when one exists: the poller sends "Processing..." itself
// when the reply needs several steps, edits it in place into a step log
// as it works, and sends the answer as a fresh message. It is NULL for
// rows queued by the callback_query handler (a press needs no bubble)
// and for ordinary message rows — the handler sends no bubble on
// arrival (see handlers/message.js); the poller replies fresh then.
// Rows written before the bubble was removed may still carry an id.
export const updates = table('updates', {
  update_id: integer('update_id').primaryKey(),
  body: text('body').notNull(),
  status: text('status').notNull().default('pending'),
  created_at: integer('created_at').notNull().default(0),
  placeholder_message_id: integer('placeholder_message_id'),
});

// Runtime settings, seeded once with `scripts/seed.py` (never baked into
// deployed code). Keys: `owner_chat_id`, `bot_username`,
// `allowed_group_ids` (a JSON array of chat ids, optional).
export const config = table('config', {
  key: text('key').primaryKey(),
  value: text('value').notNull(),
  updated_at: integer('updated_at').notNull().default(0),
});
