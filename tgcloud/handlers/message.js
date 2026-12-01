// handlers/message.js — the front door. Runs on each `message` update:
// allowlist gate, a typing pulse, then the update goes into the
// database queue. The reply itself comes from the poller about a minute
// later; this handler only makes arrival instant. A failed queue write
// is reported to the user, never silently dropped.
//
// No status bubble here, by design: a bubble is only worth showing
// when the reply needs tool calls or several steps, and this handler
// cannot know that yet — it returns in under a second. The poller
// sends "Processing..." itself when it starts multi-step work and edits it
// at milestones into a step log (the hermes-agent `accumulate` pattern,
// see docs/hermes-adoption.md). The bubble stays as its own message;
// the answer arrives as a second, fresh message. A plain reply
// needs no bubble at all: it arrives as one fresh message. Nothing is
// ever pinned: Hermes never pins, and a pinned bubble would need an
// extra unpin call.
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

  try {
    await insertUpdate(ctx.update);
  } catch (e) {
    console.error('queue insert failed', e);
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
