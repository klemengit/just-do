// "Update app" button, same behaviour as the todo app's: check for a new service worker, show download
// progress, reload once the new one has taken over; fall back to a hard reset (service worker + caches
// dropped, IndexedDB kept) if nothing happens for 20 s.
import { newVersion } from '../todo/newver.js';

const $ = (s) => document.querySelector(s);

/**
 * @param {string} prefix  cache name prefix, e.g. 'cal' for caches named `cal-shell-v<version>`
 * @param {Function} h     element builder of the app
 * @param {Function} icon  icon builder of the app
 * @returns {Function} `updateSection(hintClass)` returning the elements for the settings sheet
 */
export function setupUpdate(prefix, h, icon) {
  let updating = false, armTimer = null;
  newVersion.busy = () => updating;
  const say = (t) => { const el = $('#app-version'); if (el) el.textContent = t; };

  async function showVersion() {
    const set = (v) => { const el = $('#app-version'); if (el && v) el.textContent = v; };
    try {
      const k = (await caches.keys()).find((n) => n.startsWith(`${prefix}-shell-v`));
      if (k) set(k.slice(`${prefix}-shell-v`.length));
    } catch { /* no caches API */ }
    navigator.serviceWorker?.controller?.postMessage({ type: 'get-version' });
  }

  async function reloadApp() {
    const work = (async () => {
      for (const r of await navigator.serviceWorker?.getRegistrations() ?? []) await r.unregister();
      for (const k of await caches.keys()) await caches.delete(k);
    })().catch(() => {});
    await Promise.race([work, new Promise((r) => setTimeout(r, 3000))]);
    location.reload();
  }

  async function updateApp() {
    if (updating) return;
    const sw = navigator.serviceWorker;
    const reg = await sw?.getRegistration().catch(() => null);
    if (!reg) return reloadApp();
    updating = true;
    let reloaded = false;
    const arm = () => { clearTimeout(armTimer); armTimer = setTimeout(reloadApp, 20000); };
    const finish = (text) => {
      clearTimeout(armTimer);
      updating = false;
      say(text);
      setTimeout(showVersion, 1500);
    };
    sw.addEventListener('controllerchange', () => {
      if (reloaded) return;
      reloaded = true;
      clearTimeout(armTimer);
      say('Restarting…');
      location.reload();
    }, { once: true });
    say('Checking…');
    arm();
    try { await reg.update(); } catch { return finish('Update failed'); }
    if (reloaded) return;
    if (reg.installing || reg.waiting) say('Downloading…');
    else finish('Up to date');
  }

  navigator.serviceWorker?.addEventListener('message', (e) => {
    const d = e.data;
    if (d?.type === 'update-progress') {
      say(d.done < d.total ? `Downloading ${d.done}/${d.total}` : 'Installing…');
      if (updating) { clearTimeout(armTimer); armTimer = setTimeout(reloadApp, 20000); }
      else if (d.done === d.total) setTimeout(showVersion, 1500);
    } else if (d?.type === 'version' && !updating) say(d.version);
  });

  return (hintClass) => {
    setTimeout(showVersion, 0);
    return [
      h('h3', { class: 'sec', text: 'App' }),
      h('ul', { class: 'menu' }, h('li', null, h('button', { type: 'button', class: 'menu-btn', 'data-act': 'reload-app', onclick: updateApp },
        icon('sync'), h('span', { class: 'name', text: 'Update app' }), h('span', { class: 'n', id: 'app-version' })))),
      h('p', { class: hintClass, text: 'Fetches the newest version. Your data stays.' }),
    ];
  };
}
