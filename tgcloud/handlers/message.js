// handlers/message.js — the front door. Runs on each `message` update:
// allowlist gate, a typing pulse, an instant placeholder bubble in a DM,
// then the update goes into the database queue. The reply itself comes
// from the poller about a minute later; this handler only makes arrival
// instant. A failed queue write is reported to the user, never silently
// dropped.
//
// In a private chat the placeholder bubble ("⏳ Queued for Muse...") is
// sent here, on arrival, in under a second. It closes the quiet poll
// gap, and the poller reuses it — editing it into a step log or the
// final reply (see docs/cron-task.md). In a group or supergroup no
// bubble is sent: admin bots in the room would answer it, so group
// arrivals queue silently and the poller answers in the topic thread.
//
// Forum topics: every send carries `message_thread_id` when the update
// has one, so the typing pulse, the bubble, and the error notice land in
// the same thread as the message.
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

  const chat = message.chat;
  const isGroup = chat.type === 'group' || chat.type === 'supergroup';
  const threadId = message.message_thread_id || null;
  const inThread = threadId ? { message_thread_id: threadId } : {};

  // Typing lasts about 5 seconds and is best-effort: a failure here must
  // not drop the message. The poller's typing loop takes over from here.
  try {
    await api.sendChatAction({ chat_id: chat.id, action: 'typing', ...inThread });
  } catch (e) {
    console.error('sendChatAction failed', e && e.code, e && e.description);
  }

  // Instant placeholder, private chats only. Never let a send failure
  // block the queue write: with a null id the poller just replies fresh.
  let placeholderMessageId = null;
  if (!isGroup) {
    try {
      const sent = await api.sendMessage({
        chat_id: chat.id,
        text: '⏳ Queued for Muse...',
        ...inThread,
      });
      placeholderMessageId = (sent && sent.message_id) || null;
    } catch (e) {
      console.error('placeholder bubble failed', e && e.code, e && e.description);
    }
  }

  const dropBubble = async (id) => {
    if (!id) return;
    try {
      await api.deleteMessage({ chat_id: chat.id, message_id: id });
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
        chat_id: chat.id,
        text: "I couldn't queue that — the bridge hiccuped. Try again in a bit.",
        ...inThread,
      });
    } catch (sendErr) {
      console.error('error notice failed', sendErr);
    }
    throw e;
  }
}