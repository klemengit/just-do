// Outbox push + pull against POST /api/cal/sync. Used by the page and the service worker.
import { tx, req, kvGet } from './db.js';

export class AuthError extends Error {}

const BATCH = 200;
const PURGE_MS = 180 * 864e5;
const channel = 'BroadcastChannel' in globalThis ? new BroadcastChannel('calendar') : null;

/** Absolute URL for a server path ("api/cal/sync"); the calendar lives at <root>/calendar/. */
export function apiUrl(path) {
  const base = globalThis.registration?.scope || globalThis.document?.baseURI || location.href;
  return new URL('../' + path, base).href;
}

let running = null;
let again = false;

/** Single-flight sync; a call during a running sync triggers one more round. Resolves to "local data changed". */
export function syncNow() {
  if (running) { again = true; return running; }
  running = (async () => {
    let changed = false;
    try {
      do {
        again = false;
        const run = () => syncRounds();
        changed = (await (navigator.locks ? navigator.locks.request('calendar-sync', run) : run())) || changed;
      } while (again);
    } finally {
      running = null;
    }
    if (changed) channel?.postMessage('changed');
    return changed;
  })();
  return running;
}

async function syncRounds() {
  const token = await kvGet('token');
  if (!token) throw new AuthError('not logged in');
  let changed = false;
  for (;;) {
    const { keys, changes, since } = await tx(['outbox', 'kv'], 'readonly', async (s) => {
      const [keys, changes, since] = await Promise.all([
        req(s.outbox.getAllKeys(null, BATCH)),
        req(s.outbox.getAll(null, BATCH)),
        req(s.kv.get('cursor')),
      ]);
      return { keys, changes, since: since || 0 };
    });
    const r = await fetch(apiUrl('api/cal/sync'), {
      method: 'POST',
      headers: { 'content-type': 'application/json', authorization: `Bearer ${token}` },
      body: JSON.stringify({ since, pull: true, changes }),
      signal: AbortSignal.timeout(30000), // a hung request must not block later syncs
    });
    if (r.status === 401) {
      await tx(['kv'], 'readwrite', async (s) => {
        if ((await req(s.kv.get('token'))) === token) s.kv.delete('token');
      });
      throw new AuthError('session expired');
    }
    if (!r.ok) throw new Error(`sync failed (HTTP ${r.status})`);
    const res = await r.json();
    changed = (await apply(keys, res)) || changed;
    if (keys.length < BATCH) break;
  }
  await tx(['kv'], 'readwrite', (s) => { s.kv.put(Date.now(), 'last_sync'); });
  return changed;
}

/**
 * Drop confirmed outbox entries and merge the pull, in one transaction.
 * A field that still has an unconfirmed local change keeps its local value.
 * `cal_view` changes (hidden, my_color) are keyed by the calendar id, so they protect
 * those fields of the calendar record the same way.
 */
async function apply(sentKeys, res) {
  let changed = false;
  await tx(['calendars', 'events', 'outbox', 'kv'], 'readwrite', async (s) => {
    for (const k of sentKeys) s.outbox.delete(k);
    const pend = new Map();
    for (const c of await req(s.outbox.getAll())) {
      let f = pend.get(c.id);
      if (!f) pend.set(c.id, (f = new Set()));
      for (const k in c.fields) f.add(k);
    }
    const merge = async (store, rec) => {
      const local = await req(store.get(rec.id));
      const out = { ...rec, field_ts: local?.field_ts || {} };
      const p = pend.get(rec.id);
      if (local && p) for (const f of p) out[f] = local[f];
      if (local && p?.has('deleted')) out.deleted_at = local.deleted_at;
      store.put(out);
      changed = true;
    };
    for (const c of res.calendars || []) await merge(s.calendars, c);
    for (const e of res.events || []) await merge(s.events, e);
    // A rejected create never reaches the server: drop the local copy.
    for (const { id } of res.rejected || []) {
      if (pend.has(id)) continue;
      for (const st of [s.events, s.calendars]) {
        const loc = await req(st.get(id));
        if (loc && loc.rev == null) { st.delete(id); changed = true; }
      }
    }
    // Calendars this user is no longer a member of, with their events.
    if (Array.isArray(res.calendar_ids)) {
      const keep = new Set(res.calendar_ids);
      for (const c of await req(s.calendars.getAll())) {
        if (keep.has(c.id) || (pend.has(c.id) && c.rev == null)) continue;
        s.calendars.delete(c.id);
        for (const k of await req(s.events.index('calendar_id').getAllKeys(c.id))) s.events.delete(k);
        changed = true;
      }
    }
    // Records deleted more than 180 days ago are purged on the server; drop them here too.
    const cutoff = Date.now() - PURGE_MS;
    for (const [st, other] of [[s.events, null], [s.calendars, s.events]]) {
      for (const r of await req(st.getAll())) {
        if (!r.deleted || r.deleted_at == null || r.deleted_at >= cutoff || pend.has(r.id)) continue;
        st.delete(r.id);
        if (other) for (const k of await req(other.index('calendar_id').getAllKeys(r.id))) other.delete(k);
        changed = true;
      }
    }
    if (Array.isArray(res.users)) s.kv.put(res.users, 'users');
    if (res.cursor != null) s.kv.put(res.cursor, 'cursor');
  });
  return changed;
}
