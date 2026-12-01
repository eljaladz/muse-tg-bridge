// handlers/my_chat_member.js — group auto-discovery. Telegram sends a
// `my_chat_member` update when the bot's own membership changes, so this
// handler enrolls a group the moment the owner adds the bot to it and
// drops it when the bot leaves.
//
// Nothing here trusts a stranger: only the owner's own action enrolls a
// group, and removal is unconditional because a group the bot is no longer
// in must never stay allowlisted. The allowlist lives in `config`, so the
// poller picks the change up on its next run without a restart.
import { readSettings, addAllowedGroupId, removeAllowedGroupId } from '../lib/settings.js';

const GROUP_TYPES = ['group', 'supergroup'];
const ACTIVE_STATUSES = ['member', 'administrator'];

export default async function (member, ctx) {
  const chat = member && member.chat;
  if (!chat || !GROUP_TYPES.includes(chat.type)) return;

  const settings = await readSettings();
  const actor = member.from || {};
  const status = member.new_chat_member && member.new_chat_member.status;

  if (ACTIVE_STATUSES.includes(status)) {
    if (actor.id !== settings.ownerChatId) return;
    if (settings.allowedGroupIds.includes(chat.id)) return;
    await addAllowedGroupId(chat.id);
    return;
  }

  if (status === 'left' || status === 'kicked') {
    if (!settings.allowedGroupIds.includes(chat.id)) return;
    await removeAllowedGroupId(chat.id);
  }
}
