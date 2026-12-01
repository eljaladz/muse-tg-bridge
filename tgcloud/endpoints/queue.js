// endpoints/queue.js — the poller's read path. NOT a Mini App endpoint:
// it refuses any call that carries verified Mini App init data, and only
// answers when invoked through `tgcloud run` by the poller (see
// scripts/poll.py). Ops, passed as the run args object:
//   { op: 'read' }            -> { rows: [{ update_id, body, placeholder_message_id }] }
//   { op: 'ack', ids: [...] } -> { acked: n }
//   { op: 'count' }           -> { rows: n }
import { EndpointError } from 'sdk';
import db, { sql } from 'sdk/db';
import { QUEUE_READ_LIMIT } from '../lib/config.js';

export default async function (args, ctx) {
  if (ctx && ctx.initData) {
    throw new EndpointError('not available');
  }
  const op = args && args.op;
  if (op === 'read') {
    const rows = await db.all(
      sql`SELECT update_id, body, placeholder_message_id FROM updates WHERE status = 'pending' ORDER BY update_id LIMIT ${QUEUE_READ_LIMIT}`,
    );
    return { ok: true, op: 'read', count: rows.length, rows };
  }
  if (op === 'ack') {
    const ids = Array.isArray(args.ids) ? args.ids : [];
    let acked = 0;
    for (const id of ids) {
      await db.run('DELETE FROM updates WHERE update_id = :id', { ':id': id });
      acked += 1;
    }
    return { ok: true, op: 'ack', acked };
  }
  if (op === 'count') {
    const c = await db.get(sql`SELECT COUNT(*) AS n FROM updates WHERE status = 'pending'`);
    return { ok: true, op: 'count', rows: c ? c.n : null };
  }
  throw new Error('unknown op');
}
