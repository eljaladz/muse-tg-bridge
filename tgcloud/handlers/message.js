// handlers/message.js — the front door. Runs on each `message` update:
// allowlist gate, a typing pulse, an instant placeholder bubble, then
// the update goes into the database queue. The reply itself comes from
// the poller about a minute later; this handler only makes arrival
// instant. A failed queue write is reported to the user, never silently
// dropped.
//
// The placeholder bubble ("⏳ Queued for Muse...") is sent here, on
// arrival, in under a second. It closes the quiet poll gap: without it
// the user sees one ~5 s typing pulse and then silence until the next
// poller tick. The poller reuses this bubble — it edits it in place
// into a step log when the reply needs tool calls or several steps, or
// into the final reply for a plain answer (see docs/cron-task.md). The
// bubble is best-effort: a failed send queues the message anyway with a
// null placeholder, and the poller then replies as a fresh message. Its
// message id travels to the poller as `placeholder_message_id`.
//
// A bubble is deleted whenever no row ends up referencing it: a failed
// queue write, or a redelivered update whose `update_id` was already
// queued (insertUpdate reports that as zero rows affected).
import { api } from 'sdk';
import { readSettings } from '../lib/settings.js';
import { isAllowedMessage } from '../lib/gates.js';
import { insertUpdate } from '../lib/queue.js';

export default async function (message, ctx) {
  const settings = await readSettings();
  if (!isAllowedMessage(message, settings)) return;

  // Typing lasts about 5 seconds and is best-effort: a failure here must
  // not drop the message. The poller's typing loop takes over from here.
  try {
    await api.sendChatAction({ chat_id: message.chat.id, action: 'typing' });
  } catch (e) {
    console.error('sendChatAction failed', e && e.code, e && e.description);
  }

  // Instant placeholder. Never let a send failure block the queue write:
  // with a null id the poller just replies fresh.
  let placeholderMessageId = null;
  try {
    const sent = await api.sendMessage({
      chat_id: message.chat.id,
      text: '⏳ Queued for Muse...',
    });
    placeholderMessageId = (sent && sent.message_id) || null;
  } catch (e) {
    console.error('placeholder bubble failed', e && e.code, e && e.description);
  }

  const dropBubble = async (id) => {
    if (!id) return;
    try {
      await api.deleteMessage({ chat_id: message.chat.id, message_id: id });
    } catch (delErr) {
      console.error('placeholder cleanup failed', delErr);
    }
  };

  try {
    const inserted = await insertUpdate(ctx.update, placeholderMessageId);
    if (!inserted) await dropBubble(placeholderMessageId);
  } catch (e) {
    console.error('queue insert failed', e);
    await dropBubble(placeholderMessageId);
    try {
      await api.sendMessage({
        chat_id: message.chat.id,
        text: "I couldn't queue that — the bridge hiccuped. Try again in a bit.",
      });
    } catch (sendErr) {
      console.error('error notice failed', sendErr);
    }
    throw e;
  }
}
