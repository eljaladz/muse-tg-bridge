import db from 'sdk/db';

// Write one Telegram update into the queue. Dedup is by construction:
// `update_id` is the primary key, so a redelivered update stores once.
// `placeholderMessageId` is the status bubble id when one exists: the
// poller sends "Processing..." itself when the reply needs tool calls
// or several steps, edits that bubble in place into a step log as it
// works, and sends the answer as a fresh message. The handler sends no
// bubble on arrival (see handlers/message.js), so this is normally NULL
// and the poller replies fresh; rows queued before the bubble was
// removed may still carry one.
export async function insertUpdate(update, placeholderMessageId = null) {
  const ts = Math.floor(Date.now() / 1000);
  await db.run(
    'INSERT OR IGNORE INTO updates ' +
      '(update_id, body, status, created_at, placeholder_message_id, claimed_at) ' +
      'VALUES (:id, :body, :status, :ts, :ph, :claimed)',
    {
      ':id': update.update_id,
      ':body': JSON.stringify(update),
      ':status': 'pending',
      ':ts': ts,
      ':ph': placeholderMessageId,
      ':claimed': 0,
    },
  );
}
