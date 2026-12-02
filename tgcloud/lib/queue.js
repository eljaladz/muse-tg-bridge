import db from 'sdk/db';

// Write one Telegram update into the queue. Dedup is by construction:
// `update_id` is the primary key, so a redelivered update stores once.
// `placeholderMessageId` is the arrival bubble id. The message handler
// sends "⏳ Queued for Muse..." in under a second (see
// handlers/message.js) and passes its id here so the poller can edit
// that bubble in place instead of sending a second message. NULL when
// the bubble send failed: the poller then replies as a fresh message.
export async function insertUpdate(update, placeholderMessageId = null) {
  const ts = Math.floor(Date.now() / 1000);
  const res = await db.run(
    'INSERT OR IGNORE INTO updates ' +
      '(update_id, body, status, created_at, placeholder_message_id, ' +
      'claimed_at, attempts) ' +
      'VALUES (:id, :body, :status, :ts, :ph, :claimed, :attempts)',
    {
      ':id': update.update_id,
      ':body': JSON.stringify(update),
      ':status': 'pending',
      ':ts': ts,
      ':ph': placeholderMessageId,
      ':claimed': 0,
      ':attempts': 0,
    },
  );
  // 0 means the update_id was already queued: the caller's new bubble is
  // referenced by no row and must be deleted.
  return res.rowsAffected || 0;
}
