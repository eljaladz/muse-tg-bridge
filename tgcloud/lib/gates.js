// Who may use the bot. DM: only the owner. Groups: the owner, or a
// message that mentions this bot or replies to one of its messages.
// Messages from other bots are ignored unless they address this bot
// directly (bot-loop guard). Groups not on the allowlist are ignored.
export function isAllowedMessage(message, settings) {
  if (!message || !message.chat) return false;
  const chat = message.chat;
  if (chat.type === 'private') {
    return message.from && message.from.id === settings.ownerChatId;
  }
  if (chat.type === 'group' || chat.type === 'supergroup') {
    if (!settings.allowedGroupIds.includes(chat.id)) return false;
    if (message.from && message.from.id === settings.ownerChatId) return true;
    const text = message.text || message.caption || '';
    const addressed =
      text.includes(`@${settings.botUsername}`) ||
      (message.reply_to_message &&
        message.reply_to_message.from &&
        message.reply_to_message.from.username === settings.botUsername);
    if (message.from && message.from.is_bot) {
      // Another bot: only when it talks to this bot by name or by reply.
      return !!addressed;
    }
    return !!addressed;
  }
  return false;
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
