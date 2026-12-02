// endpoints/queue.js — the poller's read path. NOT a Mini App endpoint:
// it refuses any call that carries verified Mini App init data, and only
// answers when invoked through `tgcloud run` by the poller (see
// scripts/queue.py). Ops, passed as the run args object:
//   { op: 'read' }             -> { rows: [{ update_id, body, placeholder_message_id }] }
//                                 claims pending rows and stale processing rows
//                                 (status='processing', claimed_at=now) in one
//                                 statement; never claims an 'abandoned' row
//   { op: 'ack', ids: [...] }  -> { acked: n }
//   { op: 'release', ids: [...] } -> { released: n, abandoned: n }
//                                 raises attempts; on reaching
//                                 QUEUE_MAX_ATTEMPTS the row becomes
//                                 'abandoned' (claimed_at cleared) and is
//                                 never read again — `abandoned` counts the
//                                 rows that just crossed that line
//   { op: 'count' }            -> { rows: n, abandoned: n, oldest_created_at: n }
//                                 rows = pending + processing
//   { op: 'settings' }         -> { owner_chat_id, bot_username,
//                                   allowed_group_ids, trusted_sender_ids }
import { EndpointError } from 'sdk';
import db from 'sdk/db';
import {
  QUEUE_READ_LIMIT,
  QUEUE_LEASE_SECONDS,
  QUEUE_MAX_ATTEMPTS,
} from '../lib/config.js';

// One statement: select pending or stale rows, mark them processing, and
// return exactly the rows this call claimed. Two callers can run
// concurrently without handing out the same update twice. The
// `status != 'abandoned'` guard is belt-and-braces: such a row matches
// neither branch above, and this keeps that explicit.
const CLAIM_SQL =
  "UPDATE updates SET status = 'processing', claimed_at = :now " +
  'WHERE update_id IN (' +
  'SELECT update_id FROM updates ' +
  "WHERE (status = 'pending' " +
  "OR (status = 'processing' AND claimed_at < :stale)) " +
  "AND status != 'abandoned' " +
  'ORDER BY update_id LIMIT :limit) ' +
  'RETURNING update_id, body, placeholder_message_id';

export default async function (args, ctx) {
  if (ctx && ctx.initData) {
    throw new EndpointError('not available');
  }
  const op = args && args.op;
  if (op === 'read') {
    const now = Math.floor(Date.now() / 1000);
    const stale = now - QUEUE_LEASE_SECONDS;
    const res = await db.run(CLAIM_SQL, {
      ':now': now,
      ':stale': stale,
      ':limit': QUEUE_READ_LIMIT,
    });
    // RETURNING gives no ordering guarantee; the poller expects update_id order.
    const rows = (res.rows || []).slice().sort((a, b) => a.update_id - b.update_id);
    return { ok: true, op: 'read', count: rows.length, rows };
  }
  if (op === 'ack') {
    const ids = Array.isArray(args.ids) ? args.ids : [];
    let acked = 0;
    for (const id of ids) {
      const r = await db.run('DELETE FROM updates WHERE update_id = :id', { ':id': id });
      acked += r.rowsAffected || 0;
    }
    return { ok: true, op: 'ack', acked };
  }
  if (op === 'release') {
    const ids = Array.isArray(args.ids) ? args.ids : [];
    let released = 0;
    let abandoned = 0;
    for (const id of ids) {
      const r = await db.run(
        'UPDATE updates SET attempts = attempts + 1, ' +
          'status = CASE WHEN attempts + 1 >= :max ' +
          "THEN 'abandoned' ELSE 'pending' END, " +
          "claimed_at = 0 WHERE update_id = :id AND status = 'processing' " +
          'RETURNING status',
        { ':id': id, ':max': QUEUE_MAX_ATTEMPTS },
      );
      const changed = r.rows || [];
      released += changed.length;
      abandoned += changed.filter((row) => row.status === 'abandoned').length;
    }
    return { ok: true, op: 'release', released, abandoned };
  }
  if (op === 'count') {
    const c = await db.get(
      "SELECT COUNT(*) AS n FROM updates WHERE status IN ('pending','processing')",
    );
    const a = await db.get(
      "SELECT COUNT(*) AS n FROM updates WHERE status = 'abandoned'",
    );
    const o = await db.get(
      "SELECT MIN(created_at) AS t FROM updates " +
        "WHERE status IN ('pending','processing')",
    );
    return {
      ok: true,
      op: 'count',
      rows: c ? c.n : null,
      abandoned: a ? a.n : null,
      oldest_created_at: o ? o.t : null,
    };
  }
  if (op === 'settings') {
    const rows = await db.all('SELECT "key", value FROM config');
    const values = {};
    for (const r of rows) {
      values[r.key] = r.value;
    }
    const numArray = (raw) => {
      if (!raw) return [];
      try {
        const parsed = JSON.parse(raw);
        return Array.isArray(parsed)
          ? parsed.map(Number).filter(Number.isFinite) : [];
      } catch (e) {
        console.warn('config value is not valid JSON', e);
        return [];
      }
    };
    const owner = values.owner_chat_id ? Number(values.owner_chat_id) : null;
    return {
      ok: true,
      op: 'settings',
      owner_chat_id: Number.isFinite(owner) ? owner : null,
      bot_username: values.bot_username || null,
      allowed_group_ids: numArray(values.allowed_group_ids),
      trusted_sender_ids: numArray(values.trusted_sender_ids),
    };
  }
  throw new Error('unknown op');
}
