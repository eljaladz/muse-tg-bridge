// Who may use the bot. DM: only the owner. Groups and supergroups must
// be on the allowlist AND address this bot: an @username mention (which
// also covers "/command@username"), or a reply to one of its messages.
// The owner gets no bypass in a group — a bare message there is not for
// us, and answering it would make the bot talk over the room.
export function isAllowedMessage(message, settings) {
  if (!message || !message.chat) return false;
  const chat = message.chat;
  if (chat.type === 'private') {
    return !!(message.from && message.from.id === settings.ownerChatId);
  }
  if (chat.type === 'group' || chat.type === 'supergroup') {
    if (!settings.allowedGroupIds.includes(chat.id)) return false;
    return addressesBot(message, settings.botUsername);
  }
  return false;
}

// Whether a message in a group is addressed to this bot. `@name` anywhere
// covers a plain mention and a `/command@name`; a reply to one of the
// bot's own messages counts too.
export function addressesBot(message, botUsername) {
  if (!botUsername) return false;
  const mention = `@${botUsername}`;
  const text = message.text || message.caption || '';
  if (text.includes(mention)) return true;
  const reply = message.reply_to_message;
  return !!(reply && reply.from && reply.from.username === botUsername);
}

// True when a callback press may be queued: the presser is the owner, or
// the message it belongs to is in an allowed chat.
export function isAllowedCallback(query, settings) {
  if (!query || !query.from) return false;
  if (query.from.id === settings.ownerChatId) return true;
  const chat = query.message && query.message.chat;
  if (chat && settings.allowedGroupIds.includes(chat.id)) return true;
  return false;
}