// Service worker: cache-first app shell + Background Sync of the outbox.
import { syncNow, AuthError } from './sync.js';
import { tx, req, kvGet } from './db.js';
import { nextOccurrence } from './repeat.js';

const VERSION = '0.88.0';
const CACHE = `todo-app-v${VERSION}`;
const SHELL = [
  'index.html', 'errlog.js', 'style.css', 'app.js', 'db.js', 'sync.js', 'parse.js', 'suggest.js', 'dates.js', 'repeat.js', 'signin.js', 'devices.js', 'keys.js', 'live.js', 'menu.js', 'search.js', 'trash.js', 'review.js', 'projects.js', 'clarify.js', 'newver.js',
  'manifest.webmanifest', 'icons/icon.svg', 'icons/icon-192.png', 'icons/badge-96.png', 'icons/icon-512.png',
];

/** Tell every open window how far the install is. */
async function announce(msg) {
  for (const w of await self.clients.matchAll({ type: 'window', includeUncontrolled: true })) w.postMessage(msg);
}

self.addEventListener('install', (e) => {
  // The running page keeps its loaded code; the next open uses the new version.
  e.waitUntil((async () => {
    const c = await caches.open(CACHE);
    const total = SHELL.length;
    await announce({ type: 'update-progress', version: VERSION, done: 0, total });
    for (let i = 0; i < total; i++) {
      await c.add(new Request(SHELL[i], { cache: 'reload' }));
      await announce({ type: 'update-progress', version: VERSION, done: i + 1, total });
    }
    await self.skipWaiting();
  })());
});

self.addEventListener('message', (e) => {
  if (e.data?.type === 'get-version') e.source?.postMessage({ type: 'version', version: VERSION });
});

self.addEventListener('activate', (e) => {
  e.waitUntil(caches.keys()
    .then((ks) => Promise.all(ks.filter((k) => (k.startsWith('todo-app-') && k !== CACHE) || k.startsWith('todo-shell-')).map((k) => caches.delete(k))))
    .then(() => self.clients.claim()));
});

self.addEventListener('fetch', (e) => {
  const r = e.request;
  const url = new URL(r.url);
  // Only the app's own files. The API must bypass this worker: the open /api/events stream would count as
  // a running fetch, and the browser does not activate an update while the old worker has one.
  if (r.method !== 'GET' || !url.href.startsWith(self.registration.scope)) return;
  e.respondWith((async () => {
    const c = await caches.open(CACHE);
    if (r.mode === 'navigate') {
      // Network-first so a broken cached shell cannot trap the page; cache is the offline fallback.
      try {
        const res = await fetch(r, { signal: AbortSignal.timeout(3000) });
        if (res.ok) c.put('index.html', res.clone());
        return res;
      } catch {
        return (await c.match('index.html')) || fetch(r, { cache: 'no-cache' });
      }
    }
    return (await c.match(r, { ignoreSearch: true })) || fetch(r, { cache: 'no-cache' });
  })());
});

self.addEventListener('sync', (e) => {
  if (e.tag !== 'todo-outbox') return;
  // Rethrowing a network error lets the browser retry later; auth errors wait for the page.
  e.waitUntil(syncNow().catch((err) => { if (!(err instanceof AuthError)) throw err; }));
});

// ---------- reminders (Web Push) ----------
/** Minutes the Snooze button postpones a reminder (setting "Snooze button on reminders"); 1 h if it cannot be read. */
async function snoozeMinutes() {
  try {
    const m = await kvGet('snooze_min');
    return [15, 30, 60, 180].includes(m) ? m : 60;
  } catch { return 60; }
}
const snoozeLabel = (m) => (m < 60 ? `${m} min` : `${m / 60} h`);

self.addEventListener('push', (e) => {
  let d = {};
  try { d = e.data ? e.data.json() : {}; } catch { /* plain text or empty */ }
  const icon = new URL('icons/icon-192.png', self.registration.scope).href;
  e.waitUntil((async () => {
    const m = await snoozeMinutes();
    await self.registration.showNotification(`⏰ ${d.title || 'Reminder'}`, {
      body: d.body || '',
      tag: d.item_id,
      icon,
      badge: new URL('icons/badge-96.png', self.registration.scope).href,
      vibrate: [200, 100, 200],
      requireInteraction: true,
      renotify: !!d.item_id,
      data: { item_id: d.item_id, list_id: d.list_id, url: d.url },
      actions: [{ action: 'done', title: 'Done' }, { action: 'snooze', title: `Snooze ${snoozeLabel(m)}` }],
    });
  })());
});

/** Same write path as the page's commit(): item record + outbox entry in one transaction, then sync. */
async function changeItem(id, fields) {
  const ts = Date.now();
  await tx(['items', 'outbox'], 'readwrite', async (s) => {
    const cur = await req(s.items.get(id));
    if (cur) {
      const rec = { ...cur, ...fields, field_ts: { ...(cur.field_ts || {}) } };
      for (const f in fields) rec.field_ts[f] = ts;
      s.items.put(rec);
    }
    s.outbox.add({ entity: 'item', id, ts, fields });
  }, true);
  if ('BroadcastChannel' in self) {
    const bc = new BroadcastChannel('todo');
    bc.postMessage('changed');
    bc.close();
  }
  // Not logged in or offline: the change stays in the outbox and goes out when the app next syncs.
  await syncNow().catch(() => {});
}

self.addEventListener('notificationclick', (e) => {
  const n = e.notification;
  const { item_id: id, list_id: listId } = n.data || {};
  n.close();
  if (id && e.action === 'done') {
    e.waitUntil((async () => {
      // A repeating task moves to its next occurrence instead of being done.
      const cur = await tx(['items'], 'readonly', (s) => req(s.items.get(id)));
      const t = new Date();
      const today = `${t.getFullYear()}-${String(t.getMonth() + 1).padStart(2, '0')}-${String(t.getDate()).padStart(2, '0')}`;
      const nx = cur?.repeat && !cur.done ? nextOccurrence(cur.repeat, cur.due || null, cur.remind_at || null, today) : null;
      if (nx) await changeItem(id, cur.remind_at ? { due: nx.due, remind_at: nx.remind_at } : { due: nx.due });
      else await changeItem(id, { done: true, done_at: Date.now() });
    })());
    return;
  }
  if (id && e.action === 'snooze') {
    e.waitUntil((async () => {
      const m = await snoozeMinutes();
      const at = new Date(Math.floor((Date.now() + m * 6e4) / 1000) * 1000).toISOString().replace('.000Z', 'Z');
      await changeItem(id, { remind_at: at });
    })());
    return;
  }
  const target = n.data?.url ? new URL(n.data.url, self.registration.scope) : null;
  if (target && target.origin === location.origin) {
    // A push with its own url (for example /chat/#t=<id>) opens that page, not the todo app.
    e.waitUntil((async () => {
      const wins = await self.clients.matchAll({ type: 'window', includeUncontrolled: true });
      const w = wins.find((c) => new URL(c.url).pathname === target.pathname);
      if (w) { await w.focus(); await w.navigate(target.href).catch(() => {}); } else await self.clients.openWindow(target.href);
    })());
    return;
  }
  e.waitUntil((async () => {
    const wins = await self.clients.matchAll({ type: 'window', includeUncontrolled: true });
    if (wins.length) {
      const w = wins.find((c) => c.visibilityState === 'visible') || wins[0];
      await w.focus();
      w.postMessage({ type: 'open-list', list_id: listId, item_id: id });
    } else {
      await self.clients.openWindow(new URL(`./?list=${encodeURIComponent(listId || '')}&item=${encodeURIComponent(id || '')}`, self.registration.scope).href);
    }
  })());
});
