// "Devices" page of the settings: the user's own signed-in devices, with Revoke.
// Same file in todo/ and calendar/ (each app caches its own copy); keep both identical.

const ago = (ms) => {
  if (!ms) return 'never';
  const m = Math.max(0, Math.round((Date.now() - ms) / 60000));
  if (m < 1) return 'just now';
  if (m < 60) return `${m} min ago`;
  if (m < 48 * 60) return `${Math.round(m / 60)} h ago`;
  if (m < 30 * 24 * 60) return `${Math.round(m / 1440)} d ago`;
  return new Date(ms).toLocaleDateString(undefined, { day: 'numeric', month: 'short', year: 'numeric' });
};

/** @param {{h: Function, fill: Function, api: Function, toast: Function}} ctx */
export function devicesPage({ h, fill, api, toast }) {
  const list = h('ul', { class: 'menu devices', 'data-devices': '' }, h('li', { class: 'stat' }, h('span', { text: 'Loading…' })));
  const load = () => api('api/me/devices').then((devs) => {
    fill(list, devs.length ? devs.map((d) => h('li', { class: 'dev-row', 'data-device': d.id },
      h('div', { class: 'dev-what' },
        h('span', { class: 'dev-name' }, d.label, d.current && h('i', { class: 'dev-tag', text: 'This device' })),
        h('span', { class: 'dev-meta', text: `${d.route === 'public' ? 'Public' : 'Tailnet'} · last used ${ago(d.last_used_at || d.created_at)}${d.last_ip ? ` · ${d.last_ip}` : ''}` })),
      d.current ? null : h('button', { type: 'button', class: 'link-btn danger', 'data-act': 'revoke-device', text: 'Revoke',
        onclick: async () => {
          if (!confirm(`Sign out "${d.label}"? It has to log in again.`)) return;
          try { await api(`api/me/devices/${d.id}`, { method: 'DELETE' }); await load(); }
          catch (e) { toast(e.message === 'offline' ? "You're offline." : e.message); }
        } }))) : h('li', { class: 'stat' }, h('span', { text: 'No devices.' })));
  }, (e) => fill(list, h('li', { class: 'stat' }, h('span', { text: e.message === 'offline' ? "You're offline. Devices need a connection." : e.message }))));
  load();
  return h('div', null, list,
    h('p', { class: 'hint-txt', text: 'Every browser or app you are logged in on. Revoke signs that device out. The current device is signed out with Log out.' }));
}
