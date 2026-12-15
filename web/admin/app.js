// Admin app (tailnet only): approve sign-ins from the public address, see and revoke devices, manage users.
// No build step. The token lives in localStorage of this origin; only admins can use the app.

const $ = (s) => document.querySelector(s);
const KEY = 'admin_token';
const store = {
  get() { try { return localStorage.getItem(KEY); } catch { return null; } },
  set(v) { try { v ? localStorage.setItem(KEY, v) : localStorage.removeItem(KEY); } catch { /* storage blocked */ } },
};
let token = store.get();
let me = null;

function h(tag, attrs, ...kids) {
  const e = document.createElement(tag);
  if (attrs) for (const k in attrs) {
    const v = attrs[k];
    if (v == null || v === false) continue;
    if (k === 'class') e.className = v;
    else if (k === 'text') e.textContent = v;
    else if (k.startsWith('on')) e.addEventListener(k.slice(2), v);
    else e.setAttribute(k, v === true ? '' : v);
  }
  for (const c of kids.flat()) if (c != null && c !== false) e.append(c);
  return e;
}
const fill = (el, ...kids) => el.replaceChildren(...kids.flat(Infinity).filter((c) => c != null && c !== false));

let toastTimer;
function toast(text) {
  const t = $('#toast');
  fill(t, h('span', { text }));
  t.hidden = false;
  clearTimeout(toastTimer);
  toastTimer = setTimeout(() => { t.hidden = true; }, 4000);
}

class AuthError extends Error {}
async function api(path, { method = 'GET', body } = {}) {
  let r;
  try {
    r = await fetch(`../${path}`, { method, body: body && JSON.stringify(body),
      headers: { authorization: `Bearer ${token}`, 'content-type': 'application/json' } });
  } catch { throw new Error("Can't reach the server."); }
  if (r.status === 401) { showLogin('Your session ended. Log in again.'); throw new AuthError('not authenticated'); }
  const data = await r.json().catch(() => ({}));
  if (!r.ok) throw new Error(data.detail || `Server error (HTTP ${r.status})`);
  return data;
}

// ---------- times ----------
function ago(ms) {
  if (!ms) return 'never';
  const m = Math.max(0, Math.round((Date.now() - ms) / 60000));
  if (m < 1) return 'just now';
  if (m < 60) return `${m} min ago`;
  if (m < 48 * 60) return `${Math.round(m / 60)} h ago`;
  if (m < 30 * 24 * 60) return `${Math.round(m / 1440)} d ago`;
  return new Date(ms).toLocaleDateString(undefined, { day: 'numeric', month: 'short', year: 'numeric' });
}
const left = (ms) => { const m = Math.max(0, Math.ceil((ms - Date.now()) / 60000)); return m <= 1 ? 'under 1 min' : `${m} min`; };
const plural = (n, w) => `${n} ${w}${n === 1 ? '' : 's'}`;
const errText = (e) => e.message;

// ---------- login ----------
function showLogin(msg) {
  token = null;
  store.set(null);
  stopPolling();
  $('#app').hidden = true;
  $('#login').hidden = false;
  $('#login-error').textContent = msg || '';
  const f = $('#login-form');
  (f.username.value ? f.password : f.username).focus();
}

$('#login-form').addEventListener('submit', async (e) => {
  e.preventDefault();
  const f = e.currentTarget;
  const btn = f.querySelector('button');
  const err = $('#login-error');
  err.textContent = '';
  btn.disabled = true;
  try {
    let r;
    try {
      r = await fetch('../api/login', { method: 'POST', headers: { 'content-type': 'application/json' },
        body: JSON.stringify({ username: f.username.value.trim(), password: f.password.value, device: 'admin app' }) });
    } catch { err.textContent = "Can't reach the server."; return; }
    const data = await r.json().catch(() => ({}));
    if (r.status === 202) { err.textContent = 'Admin works on the tailnet address only.'; return; }
    if (!r.ok) { err.textContent = r.status === 401 ? 'Wrong username or password.' : data.detail || `Error ${r.status}`; return; }
    if (!data.user?.is_admin) {
      fetch('../api/logout', { method: 'POST', headers: { authorization: `Bearer ${data.token}` } }).catch(() => {});
      err.textContent = 'Not an admin';
      return;
    }
    token = data.token;
    store.set(token);
    f.password.value = '';
    start(data.user);
  } finally {
    btn.disabled = false;
  }
});

$('#logout').addEventListener('click', () => {
  if (token) fetch('../api/logout', { method: 'POST', headers: { authorization: `Bearer ${token}` } }).catch(() => {});
  showLogin('');
});

// ---------- pending sign-ins ----------
let pendingJson = '';
function drawPending(rows) {
  $('#pending-n').textContent = rows.length ? String(rows.length) : '';
  fill($('#pending'), rows.length ? rows.map((p) => h('li', { class: 'ad-card', 'data-pending': p.id },
    h('div', { class: 'ad-row pend' },
      h('div', { class: 'what' },
        h('span', { class: 'nm', text: `${p.display_name || p.username} · ${p.ua || p.label}` }),
        p.named && h('span', { class: 'ad-meta', 'data-named': '', text: `named itself \u201c${p.named}\u201d` }),
        h('span', { class: 'ad-meta', text: `${p.username} · from ${p.ip || 'unknown address'} · ${ago(p.created_at)} · expires in ${left(p.expires_at)}` }),
        p.code && h('span', { class: 'pend-code', 'data-code': p.code, text: `Code: ${p.code.slice(0, 3)} ${p.code.slice(3)}` }),
        h('span', { class: 'ad-meta', text: 'Compare this code with the device. Approve only if they match.' })),
      h('div', { class: 'btns' },
        h('button', { type: 'button', class: 'btn sm primary', 'data-act': 'approve', text: 'Approve', onclick: () => decide(p, 'approve') }),
        h('button', { type: 'button', class: 'btn sm', 'data-act': 'reject', text: 'Reject', onclick: () => decide(p, 'reject') }))))) :
    h('li', { class: 'ad-empty', text: 'No sign-ins waiting.' }));
}
async function decide(p, what) {
  try {
    await api(`api/admin/pending/${p.id}/${what}`, { method: 'POST' });
    toast(`${what === 'approve' ? 'Approved' : 'Rejected'}: ${p.username} · ${p.label}`);
  } catch (e) { if (!(e instanceof AuthError)) toast(errText(e)); }
  await loadPending(true);
  loadDevices();
  loadSignins();
}
async function loadPending(force) {
  try {
    const rows = await api('api/admin/pending');
    const j = JSON.stringify(rows.map((r) => r.id));
    if (force || j !== pendingJson) {
      const grew = rows.length && j !== pendingJson;
      pendingJson = j;
      drawPending(rows);
      if (grew) loadDevices();
    }
  } catch (e) { if (!(e instanceof AuthError)) showNote(errText(e)); return; }
  showNote('');
}
function showNote(text) { const n = $('#note'); n.textContent = text; n.hidden = !text; }

// ---------- sign-in attempts ----------
const KIND_LABEL = { fail: 'failed', locked: 'locked', pending: 'pending', approved: 'approved', rejected: 'rejected', ok: 'signed in' };
const KIND_ORDER = ['fail', 'locked', 'pending', 'approved', 'rejected', 'ok'];
const sumKinds = (c, kinds) => kinds.filter((k) => c[k]).map((k) => `${c[k]} ${KIND_LABEL[k]}`).join(', ');
const routeName = (r) => (r === 'public' ? 'Public' : 'Tailnet');
function drawSignins(data) {
  const week = data.days.slice(0, 7);
  const total = (route, kind) => week.reduce((n, d) => n + (d[route][kind] || 0), 0);
  const notFound = week.reduce((n, d) => n + d.not_found, 0);
  const line = (route, kinds) => `${routeName(route)}: ${kinds.map((k) => `${total(route, k)} ${KIND_LABEL[k]}`).join(', ')}`;
  $('#signins-summary').textContent = `Last 7 days. ${line('public', ['fail', 'locked', 'approved'])} \u00b7 ${plural(notFound, 'not-found request')} \u00b7 ${line('tailnet', ['fail', 'locked', 'ok'])}`;
  const quiet = (d) => !d.not_found && !KIND_ORDER.some((k) => d.public[k] || d.tailnet[k]);
  const days = data.days.filter((d) => !quiet(d));
  const max = Math.max(1, ...days.map((d) => d.not_found));
  fill($('#signins-days'), days.length ? h('table', { class: 'ad-card si-days' },
    h('thead', null, h('tr', null, ['Day', 'Public', 'Tailnet', 'Not found'].map((t) => h('th', { text: t })))),
    h('tbody', null, days.map((d) => h('tr', { 'data-day': d.day },
      h('td', { text: d.day }),
      h('td', { text: sumKinds(d.public, ['fail', 'locked', 'pending', 'approved', 'rejected']) || '\u2013' }),
      h('td', { text: sumKinds(d.tailnet, ['fail', 'locked', 'ok']) || '\u2013' }),
      h('td', { title: d.top_paths.map((p) => `${p.path} \u00d7${p.n}`).join('\n') },
        d.not_found ? h('span', { class: 'bar', style: `width:${Math.max(4, Math.round(60 * d.not_found / max))}px` }) : null,
        d.not_found ? ` ${d.not_found}` : '\u2013',
        d.top_paths.length ? h('span', { class: 'ad-meta paths', text: d.top_paths.slice(0, 3).map((p) => `${p.path} \u00d7${p.n}`).join(' \u00b7 ') }) : null))))) :
    h('p', { class: 'ad-empty', text: 'Nothing in the last 30 days.' }));
  const ev = data.events;
  fill($('#signins-events'), ev.length ? ev.map((e) => h('div', { class: 'ad-row si-ev', 'data-kind': e.kind },
    h('span', { class: `kind ${e.kind}`, text: KIND_LABEL[e.kind] || e.kind }),
    h('span', { class: `route ${e.route}`, text: routeName(e.route) }),
    h('span', { class: 'nm', text: e.username || '(empty)' }),
    h('span', { class: 'ad-meta ip', text: e.ip || 'unknown address' }),
    h('span', { class: 'ad-meta when', title: new Date(e.at).toLocaleString(), text: ago(e.at) }))) :
    h('p', { class: 'ad-empty', text: 'No attempts recorded yet.' }));
}
async function loadSignins() {
  try { drawSignins(await api('api/admin/signins')); } catch { /* the note of the other loads shows connection problems */ }
}

// ---------- devices ----------
async function loadDevices() {
  let devs;
  try { devs = await api('api/admin/devices'); } catch { return; }
  const by = new Map();
  for (const d of devs) { if (!by.has(d.user_id)) by.set(d.user_id, { name: d.username, rows: [] }); by.get(d.user_id).rows.push(d); }
  fill($('#devices'), by.size ? [...by.values()].map((g) => h('div', { class: 'dev-group', 'data-devices-of': g.name },
    h('h3', { text: `${g.name} · ${plural(g.rows.length, 'device')}` }),
    h('div', { class: 'ad-card' }, g.rows.map((d) => h('div', { class: 'ad-row', 'data-device': d.id },
      h('div', { class: 'what' },
        h('span', { class: 'nm' }, d.label, d.current && h('i', { text: 'This device' })),
        h('span', { class: 'ad-meta', text: `created ${ago(d.created_at)} · last used ${ago(d.last_used_at)}${d.last_ip ? ` · ${d.last_ip}` : ''}` })),
      h('span', { class: `route ${d.route}`, text: d.route === 'public' ? 'Public' : 'Tailnet' }),
      d.current ? null : h('button', { type: 'button', class: 'link-btn danger', 'data-act': 'revoke', text: 'Revoke', onclick: async () => {
        if (!confirm(`Sign out "${d.label}" of ${g.name}?`)) return;
        try { await api(`api/admin/devices/${d.id}`, { method: 'DELETE' }); toast('Device revoked.'); } catch (e) { toast(errText(e)); }
        loadDevices();
      } })))))) : h('p', { class: 'ad-empty', text: 'No devices.' }));
}

// ---------- users ----------
let users = [];
async function loadUsers() {
  try { users = await api('api/admin/users'); } catch { return; }
  const ownerOf = (u) => users.find((o) => o.id === u.owner_id);
  fill($('#users'), users.map((u) => {
    const form = h('div', null);
    const act = async (fn, done) => {
      try { await fn(); toast(done); await loadUsers(); loadDevices(); } catch (e) { if (!(e instanceof AuthError)) toast(errText(e)); }
    };
    const pwForm = () => {
      const pw = h('input', { type: 'password', name: 'password', autocomplete: 'new-password', 'aria-label': `New password for ${u.username}`, required: true });
      const f = h('form', { 'data-form': 'password' }, pw, h('button', { type: 'submit', class: 'btn sm primary', text: 'Save' }));
      f.addEventListener('submit', (e) => { e.preventDefault(); act(() => api(`api/admin/users/${u.id}/password`, { method: 'POST', body: { password: pw.value } }), `Password changed for ${u.username}.`); });
      fill(form, f); pw.focus();
    };
    const ownerForm = () => {
      const sel = h('select', { name: 'owner', 'aria-label': `Owner of ${u.username}` }, h('option', { value: '', text: '(no owner)' }),
        users.filter((o) => o.id !== u.id).map((o) => h('option', { value: String(o.id), selected: o.id === u.owner_id, text: `${o.display_name} (${o.username})` })));
      const f = h('form', { 'data-form': 'owner' }, sel, h('button', { type: 'submit', class: 'btn sm primary', text: 'Save' }));
      f.addEventListener('submit', (e) => { e.preventDefault(); act(() => api(`api/admin/users/${u.id}/owner`, { method: 'POST', body: { owner_id: sel.value ? Number(sel.value) : null } }), 'Owner saved.'); });
      fill(form, f);
    };
    return h('li', { class: 'ad-card user-card', 'data-user': u.username },
      h('div', { class: 'what' },
        h('span', { class: 'nm' }, u.display_name || u.username, u.is_admin && h('i', { text: 'admin' })),
        h('span', { class: 'ad-meta', text: `${u.username} · ${plural(u.lists, 'list')} · ${plural(u.tokens, 'login')}${ownerOf(u) ? ` · owned by ${ownerOf(u).display_name}` : ''}` })),
      h('div', { class: 'btns acts' },
        h('button', { type: 'button', class: 'link-btn', 'data-act': 'reset-pw', text: 'Reset password', onclick: pwForm }),
        h('button', { type: 'button', class: 'link-btn', 'data-act': 'toggle-admin', text: u.is_admin ? 'Remove admin' : 'Make admin', onclick: () => {
          if (!confirm(`${u.is_admin ? 'Remove admin rights from' : 'Make admin:'} ${u.username}?`)) return;
          act(() => api(`api/admin/users/${u.id}/admin`, { method: 'POST', body: { is_admin: !u.is_admin } }), `${u.username} is ${u.is_admin ? 'no longer' : 'now'} an admin.`);
        } }),
        h('button', { type: 'button', class: 'link-btn', 'data-act': 'set-owner', text: 'Set owner', onclick: ownerForm }),
        h('button', { type: 'button', class: 'link-btn danger', 'data-act': 'revoke-all', text: 'Log out everywhere', onclick: () => {
          if (!confirm(`Log ${u.username} out on all devices?`)) return;
          act(() => api(`api/admin/users/${u.id}/revoke-tokens`, { method: 'POST' }), `Logged ${u.username} out everywhere.`);
        } })),
      form);
  }));
}

$('#add-form').addEventListener('submit', async (e) => {
  e.preventDefault();
  const f = e.currentTarget;
  const err = $('#add-error');
  err.hidden = true;
  try {
    await api('api/admin/users', { method: 'POST', body: { username: f.username.value, display_name: f.display_name.value, password: f.password.value } });
    toast(`Added ${f.username.value.trim()}.`);
    f.reset();
    loadUsers();
  } catch (x) { if (!(x instanceof AuthError)) { err.hidden = false; err.textContent = errText(x); } }
});

// ---------- run ----------
let timers = [];
function stopPolling() { for (const t of timers) clearInterval(t); timers = []; }
function startPolling() {
  stopPolling();
  const tick = (fn) => () => { if (document.visibilityState === 'visible' && token) fn(); };
  timers = [setInterval(tick(() => loadPending(false)), 3000), setInterval(tick(loadDevices), 15000),
    setInterval(tick(loadSignins), 15000)];
}
document.addEventListener('visibilitychange', () => {
  if (document.visibilityState === 'visible' && token) { loadPending(false); loadDevices(); loadSignins(); }
});

function start(user) {
  me = user;
  $('#login').hidden = true;
  $('#app').hidden = false;
  $('#who').textContent = user.display_name || user.username;
  loadPending(true);
  loadSignins();
  loadDevices();
  loadUsers();
  startPolling();
}

async function boot() {
  if (!token) { showLogin(''); window.__booted = true; return; }
  try {
    const user = await api('api/me');
    if (!user.is_admin) { showLogin('Not an admin'); } else start(user);
  } catch (e) {
    if (!(e instanceof AuthError)) showLogin(errText(e));
  }
  window.__booted = true;
}
boot();
