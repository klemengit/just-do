// Calendar service worker: app shell cache (network-first pages) + Background Sync of the outbox.
import { syncNow, AuthError, apiUrl } from './sync.js';
import { kvGet } from './db.js';

const VERSION = '0.92.0';
const SNOOZE_MIN = 10; // minutes the Snooze button postpones a reminder
const CACHE = `cal-shell-v${VERSION}`;
const SHELL = [
  'index.html', 'errlog.js', 'cal.css', 'app.js', 'db.js', 'sync.js', 'expand.js', 'layout.js', 'drag.js', 'zoom.js', 'repeat.js', 'keys.js', 'search.js', 'pulldown.js', 'update.js', 'signin.js', 'devices.js', 'quickadd.js', 'outlook.js', 'move.js', '../todo/dates.js', '../todo/newver.js',
  'manifest.webmanifest', 'icons/icon.svg', 'icons/icon-192.png', 'icons/badge-96.png', 'icons/icon-512.png', 'icons/maskable-192.png', 'icons/maskable-512.png',
];

async function announce(msg) {
  for (const w of await self.clients.matchAll({ type: 'window', includeUncontrolled: true })) w.postMessage(msg);
}

self.addEventListener('install', (e) => {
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
    .then((ks) => Promise.all(ks.filter((k) => k.startsWith('cal-shell-') && k !== CACHE).map((k) => caches.delete(k))))
    .then(() => self.clients.claim()));
});

self.addEventListener('fetch', (e) => {
  const r = e.request;
  const url = new URL(r.url);
  if (r.method !== 'GET' || url.origin !== location.origin) return;
  const scope = new URL(self.registration.scope).pathname;
  // API calls and anything outside the calendar (todo app, dev files under tests/): network.
  const shared = ['dates.js', 'newver.js'].some((f) => url.pathname === new URL(`../todo/${f}`, self.registration.scope).pathname); // files shared with the todo app
  if (url.pathname.includes('/api/') || (!url.pathname.startsWith(scope) && !shared) || url.pathname.startsWith(scope + 'tests/')) return;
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
  if (e.tag !== 'calendar-outbox') return;
  e.waitUntil(syncNow().catch((err) => { if (!(err instanceof AuthError)) throw err; }));
});

// ---------- reminders (Web Push) ----------
self.addEventListener('push', (e) => {
  let d = {};
  try { d = e.data ? e.data.json() : {}; } catch { /* plain text or empty */ }
  const icon = new URL('icons/icon-192.png', self.registration.scope).href;
  const timed = !!d.cal_event; // event reminders; the test message has no event
  const title = timed ? `⏰ ${d.title || 'Reminder'}` : d.title || 'Reminder';
  const full = {
    body: d.body || '',
    tag: d.tag,
    icon,
    badge: new URL('icons/badge-96.png', self.registration.scope).href,
    vibrate: [200, 100, 200],
    requireInteraction: true,
    renotify: !!d.tag,
    data: { url: d.url, event_id: d.cal_event, occ: d.cal_occ },
    actions: timed ? [{ action: 'snooze', title: `Snooze ${SNOOZE_MIN} min` }, { action: 'open', title: 'Open' }] : [],
  };
  // A rejected showNotification makes Chrome show its generic "updated in the background" one instead.
  // So if a platform refuses an option, retry with the plain set rather than show nothing.
  e.waitUntil(self.registration.showNotification(title, full).catch((err) => {
    console.error('showNotification failed, retrying plain', err);
    return self.registration.showNotification(title, { body: full.body, tag: d.tag, icon, data: full.data });
  }));
});

/** Ask the server to send this reminder again in SNOOZE_MIN minutes. */
async function snoozeReminder(eventId, occ) {
  const token = await kvGet('token');
  if (!token || !eventId || !occ) return;
  await fetch(apiUrl('api/cal/reminders/snooze'), {
    method: 'POST',
    headers: { 'content-type': 'application/json', authorization: `Bearer ${token}` },
    body: JSON.stringify({ event_id: eventId, occ, minutes: SNOOZE_MIN }),
    signal: AbortSignal.timeout(20000),
  });
}

self.addEventListener('notificationclick', (e) => {
  e.notification.close();
  if (e.action === 'snooze') {
    const { event_id: id, occ } = e.notification.data || {};
    e.waitUntil(snoozeReminder(id, occ).catch(() => {}));
    return;
  }
  const target = new URL(e.notification.data?.url || './', self.registration.scope);
  if (target.origin !== location.origin) return;
  e.waitUntil((async () => {
    const wins = await self.clients.matchAll({ type: 'window', includeUncontrolled: true });
    const w = wins.find((c) => new URL(c.url).pathname === target.pathname);
    // Same page, new hash: the page listens for hashchange and opens the event.
    if (w) { await w.focus(); await w.navigate(target.href).catch(() => {}); } else await self.clients.openWindow(target.href);
  })());
});
