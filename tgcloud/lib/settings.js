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
  return {
    ownerChatId,
    botUsername: settings[BOT_USERNAME_KEY] || '',
    allowedGroupIds: parseIds(settings[ALLOWED_GROUP_IDS_KEY]),
  };
}

function parseIds(raw) {
  if (!raw) return [];
  try {
    const ids = JSON.parse(raw);
    return Array.isArray(ids) ? ids.map(Number).filter(Number.isFinite) : [];
  } catch {
    return [];
  }
}

async function readRawIds() {
  const row = await db.get(
    'SELECT value FROM config WHERE "key" = :k',
    { ':k': ALLOWED_GROUP_IDS_KEY },
  );
  return row ? row.value : '';
}

async function writeAllowedGroupIds(ids) {
  await db.run(
    'INSERT INTO config ("key", value, updated_at) VALUES (:k, :v, :t) ' +
      'ON CONFLICT("key") DO UPDATE SET value = :v, updated_at = :t',
    {
      ':k': ALLOWED_GROUP_IDS_KEY,
      ':v': JSON.stringify(ids),
      ':t': Math.floor(Date.now() / 1000),
    },
  );
  return ids;
}

// Group auto-discovery. The bot enrolls itself when the owner adds it to a
// group (`my_chat_member`) or when the owner addresses it in a group it is
// already in, so no manual seeding step is needed. Both writes are
// idempotent, and removal is exact: an id is dropped only when present.
export async function addAllowedGroupId(chatId) {
  const ids = parseIds(await readRawIds());
  const id = Number(chatId);
  if (!Number.isFinite(id) || ids.includes(id)) return ids;
  return writeAllowedGroupIds([...ids, id]);
}

export async function removeAllowedGroupId(chatId) {
  const ids = parseIds(await readRawIds());
  const id = Number(chatId);
  if (!Number.isFinite(id) || !ids.includes(id)) return ids;
  return writeAllowedGroupIds(ids.filter((existing) => existing !== id));
}
