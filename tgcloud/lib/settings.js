import db, { sql } from 'sdk/db';
import {
  OWNER_CHAT_ID_KEY,
  BOT_USERNAME_KEY,
  ALLOWED_GROUP_IDS_KEY,
  TRUSTED_SENDER_IDS_KEY,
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
    trustedSenderIds: parseIds(settings[TRUSTED_SENDER_IDS_KEY]),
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

async function readIds(key) {
  const row = await db.get(
    'SELECT value FROM config WHERE "key" = :k',
    { ':k': key },
  );
  return parseIds(row ? row.value : '');
}

async function writeIds(key, ids) {
  await db.run(
    'INSERT INTO config ("key", value, updated_at) VALUES (:k, :v, :t) ' +
      'ON CONFLICT("key") DO UPDATE SET value = :v, updated_at = :t',
    {
      ':k': key,
      ':v': JSON.stringify(ids),
      ':t': Math.floor(Date.now() / 1000),
    },
  );
  return ids;
}

async function addId(key, rawId) {
  const ids = await readIds(key);
  const id = Number(rawId);
  if (!Number.isFinite(id) || ids.includes(id)) return ids;
  return writeIds(key, [...ids, id]);
}

async function removeId(key, rawId) {
  const ids = await readIds(key);
  const id = Number(rawId);
  if (!Number.isFinite(id) || !ids.includes(id)) return ids;
  return writeIds(key, ids.filter((existing) => existing !== id));
}

// Group auto-discovery. The bot enrolls itself when the owner adds it to a
// group (`my_chat_member`) or when the owner addresses it in a group it is
// already in, so no manual seeding step is needed. Both writes are
// idempotent, and removal is exact: an id is dropped only when present.
export function addAllowedGroupId(chatId) {
  return addId(ALLOWED_GROUP_IDS_KEY, chatId);
}

export function removeAllowedGroupId(chatId) {
  return removeId(ALLOWED_GROUP_IDS_KEY, chatId);
}

// Senders with owner-equivalent authority (see docs/cron-task.md). Operator
// managed: seeded with scripts/seed.py, never inferred from a message.
export function addTrustedSenderId(senderId) {
  return addId(TRUSTED_SENDER_IDS_KEY, senderId);
}

export function removeTrustedSenderId(senderId) {
  return removeId(TRUSTED_SENDER_IDS_KEY, senderId);
}
