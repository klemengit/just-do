// Outbox push + pull against POST /api/sync. Used by the page and the service worker.
import { tx, req, kvGet } from './db.js';

export class AuthError extends Error {}

const BATCH = 200;
const channel = 'BroadcastChannel' in globalThis ? new BroadcastChannel('todo') : null;

/** Absolute URL for an API path; the app lives in /todo/, the API at the server root (works in page and worker). */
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
        changed = (await (navigator.locks ? navigator.locks.request('todo-sync', run) : run())) || changed;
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
    const r = await fetch(apiUrl('api/sync'), {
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
 * The contract does not return per-field timestamps, so a field that still has an
 * unconfirmed local change keeps its local value (the push will settle it on the server).
 */
async function apply(sentKeys, res) {
  let changed = false;
  await tx(['lists', 'items', 'outbox', 'kv', 'focus'], 'readwrite', async (s) => {
    for (const k of sentKeys) s.outbox.delete(k);
    const pend = new Map();
    const pendFocus = new Set();  // Focus changes share the item's id; keep them apart
    for (const c of await req(s.outbox.getAll())) {
      if (c.entity === 'focus') { pendFocus.add(c.id); continue; }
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
    // Focus is personal: the server sends only this user's rows. A local unconfirmed change wins.
    for (const f of res.focus || []) {
      if (pendFocus.has(f.id)) continue;
      s.focus.put({ id: f.id, on: f.on });
      changed = true;
    }
    if (res.focus_limit != null) s.kv.put(res.focus_limit, 'focus_limit');
    // Review settings: the server's copy, unless a change made here has not been sent yet.
    if (res.review && !(await req(s.kv.get('review_dirty')))) s.kv.put(res.review, 'review');
    for (const l of res.lists || []) await merge(s.lists, l);
    for (const i of res.items || []) await merge(s.items, i);
    // A rejected create never reaches the server: drop the local copy.
    for (const { id } of res.rejected || []) {
      if (pend.has(id)) continue;
      for (const st of [s.items, s.lists]) {
        const loc = await req(st.get(id));
        if (loc && loc.rev == null) { st.delete(id); changed = true; }
      }
    }
    // Items moved into a list this user is not in.
    for (const id of res.removed_items || []) {
      if (pend.has(id)) continue;
      s.items.delete(id);
      changed = true;
    }
    if (Array.isArray(res.list_ids)) {
      const keep = new Set(res.list_ids);
      for (const l of await req(s.lists.getAll())) {
        if (keep.has(l.id) || pend.has(l.id)) continue;
        s.lists.delete(l.id);
        for (const k of await req(s.items.index('list_id').getAllKeys(l.id))) s.items.delete(k);
        changed = true;
      }
    }
    // Records deleted more than 180 days ago are purged on the server; drop them here too.
    const cutoff = Date.now() - 180 * 24 * 3600 * 1000;
    for (const [st, other] of [[s.items, null], [s.lists, s.items]]) {
      for (const r of await req(st.getAll())) {
        if (!r.deleted || r.deleted_at == null || r.deleted_at >= cutoff || pend.has(r.id)) continue;
        st.delete(r.id);
        if (other) for (const k of await req(other.index('list_id').getAllKeys(r.id))) other.delete(k);
        changed = true;
      }
    }
    if (res.inbox_id) s.kv.put(res.inbox_id, 'inbox_id');
    if (res.tasks_id) s.kv.put(res.tasks_id, 'tasks_id');
    // GTD lists wizard done (ms) or null; a "done" this device has not sent yet wins.
    // GTD areas (a user setting); a change made on another device redraws the switch and the views.
    if (Array.isArray(res.areas)) {
      const had = await req(s.kv.get('areas'));
      if (JSON.stringify(had) !== JSON.stringify(res.areas)) { s.kv.put(res.areas, 'areas'); changed = true; }
    }
    if (Array.isArray(res.contexts)) {
      const had = (await req(s.kv.get('contexts'))) || [];
      if (JSON.stringify(had) !== JSON.stringify(res.contexts)) { s.kv.put(res.contexts, 'contexts'); changed = true; }
    }
    // The optional Focus and Today screens (user settings, both off until set); a change redraws the app.
    if (res.screens && typeof res.screens === 'object') {
      const had = await req(s.kv.get('screens'));
      if (JSON.stringify(had) !== JSON.stringify(res.screens)) { s.kv.put(res.screens, 'screens'); changed = true; }
    }
    if ('lists_wizard_at' in res && !(await req(s.kv.get('wizard_dirty')))) s.kv.put(res.lists_wizard_at ?? null, 'lists_wizard_at');
    if (res.cursor != null) s.kv.put(res.cursor, 'cursor');
  });
  return changed;
}
