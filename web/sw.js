// Kill switch for the old Todo service worker, which was registered at scope "/".
// Todo now lives at /todo/ with its own worker; this one removes itself.
self.addEventListener('install', () => self.skipWaiting());

self.addEventListener('activate', (e) => {
  e.waitUntil((async () => {
    // Only the old Todo shell caches; chat and calendar keep theirs.
    const keys = await caches.keys();
    await Promise.all(keys.filter((k) => k.startsWith('todo-shell-')).map((k) => caches.delete(k)));
    const wins = await self.clients.matchAll({ type: 'window', includeUncontrolled: true });
    for (const w of wins) {
      const p = new URL(w.url).pathname;
      if (p.startsWith('/chat/') || p.startsWith('/calendar/') || p.startsWith('/todo/')) continue;
      await w.navigate('/todo/' + new URL(w.url).search).catch(() => {});
    }
    await self.registration.unregister();
  })());
});
