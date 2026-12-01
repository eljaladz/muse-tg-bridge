import db, { sql } from 'sdk/db';
import {
  OWNER_CHAT_ID_KEY,
  BOT_USERNAME_KEY,
  ALLOWED_GROUP_IDS_KEY,
} from './config.js';

// Runtime settings from the `config` table. Throws a clear error when the
// owner chat id was never seeded, so a misconfigured deploy fails loudly
// instead of silently ignoring everyone.
export async function readSettings() {
  const rows = await db.all(sql`SELECT "key", value FROM config`);
  const settings = {};
  for (const row of rows) settings[row.key] = row.value;
  const ownerChatId = Number(settings[OWNER_CHAT_ID_KEY]);
  if (!ownerChatId) {
    throw new Error(
      'owner_chat_id is not set in the config table; run scripts/seed.py first',
    );
  }
  let allowedGroupIds = [];
  if (settings[ALLOWED_GROUP_IDS_KEY]) {
    try {
      allowedGroupIds = JSON.parse(settings[ALLOWED_GROUP_IDS_KEY]);
    } catch {
      allowedGroupIds = [];
    }
  }
  return {
    ownerChatId,
    botUsername: settings[BOT_USERNAME_KEY] || '',
    allowedGroupIds,
  };
}
