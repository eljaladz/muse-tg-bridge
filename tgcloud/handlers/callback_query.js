// handlers/callback_query.js — answers a button press immediately (the
// spinner must be dismissed within seconds), then queues the full update
// so the poller can act on it. Callback presses get no placeholder: the
// pressed message already shows the interaction, and the poller replies
// in the chat.
import { api } from 'sdk';
import { readSettings } from '../lib/settings.js';
import { isAllowedCallback } from '../lib/gates.js';
import { insertUpdate } from '../lib/queue.js';

export default async function (query, ctx) {
  // Answer first: this call must come before anything else, and exactly
  // once per callback id.
  try {
    await api.answerCallbackQuery({ callback_query_id: query.id });
  } catch (e) {
    console.error('answerCallbackQuery failed', e && e.code, e && e.description);
  }

  const settings = await readSettings();
  if (!isAllowedCallback(query, settings)) return;

  try {
    await insertUpdate(ctx.update);
  } catch (e) {
    console.error('queue insert failed', e);
    throw e;
  }
}
