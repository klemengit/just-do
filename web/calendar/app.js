// Calendar PWA: views, sheets, gestures, settings. Data lives in IndexedDB (db.js) and syncs
// through the outbox (sync.js); every change is local first.
import { tx, req, kvGet, todoSession, clearAllApps } from './db.js';
import { syncNow, AuthError, apiUrl } from './sync.js';
import { DAY, dayNum, addDays, diffDays, weekday, localZone, wall, zoned, dateOf, midnight, isoUtc, weekStart, isoWeek, expand } from './expand.js';
import { stack, overlapping, packRow, barOrder } from './layout.js';
import { parseRule, formatRule, describe, WEEKDAYS } from './repeat.js';
import { initKeys } from './keys.js';
import { parseDate, searchEvents } from './search.js';
import { initPullDown } from './pulldown.js';
import { setupUpdate } from './update.js';
import { planQuick, describePlan, planToState } from './quickadd.js';
import { outlookUrl, outlookDay } from './outlook.js';
import { isNativeMove, moveTargets, withLinks, movingAway, cycle } from './move.js';
import { createRange, moveRange, resizeEnd, shiftTimed } from './drag.js';
import { clampH, defaultH, fitH, zoomAt, hourStep, wheelScale } from './zoom.js';
import { awaitApproval, declined } from './signin.js';
import { devicesPage } from './devices.js';

const MOCK = new URLSearchParams(location.search).has('mock');
if (MOCK) await (await import('./tests/mock.js')).install();

const $ = (s, r = document) => r.querySelector(s);
window.__authToken = () => S.token; // read by errlog.js
const S = {
  token: null, user: null, fromTodo: false,
  cals: new Map(), events: new Map(), pending: new Set(), users: [],
  tz: localZone(), view: 'week', date: null, gridTop: null, mini: null, zoom: null, // zoom: chosen hour height, null = default
  sync: { running: false, last: 0, error: '' }, version: '',
};
const PALETTE = ['#4f46e5', '#2563eb', '#0891b2', '#059669', '#65a30d', '#ca8a04', '#ea580c', '#dc2626', '#db2777', '#7c3aed', '#64748b'];
const VIEWS = { agenda: 'Agenda', day: 'Day', '3day': '3 Day', week: 'Week', month: 'Month' };
const REDUCED = matchMedia('(prefers-reduced-motion: reduce)');
const LAPTOP = matchMedia('(hover: hover) and (pointer: fine)');

// ---------- helpers ----------
function h(tag, attrs, ...kids) {
  const e = document.createElement(tag);
  if (attrs) for (const k in attrs) {
    const v = attrs[k];
    if (v == null || v === false) continue;
    if (k === 'class') e.className = v;
    else if (k === 'text') e.textContent = v;
    else if (k === 'style' && typeof v === 'object') for (const p in v) e.style.setProperty(p, v[p]);
    else if (k.startsWith('on')) e.addEventListener(k.slice(2), v);
    else e.setAttribute(k, v === true ? '' : v);
  }
  for (const c of kids.flat()) if (c != null && c !== false) e.append(c);
  return e;
}
const fill = (el, ...kids) => el.replaceChildren(...kids.flat(Infinity).filter((c) => c != null && c !== false));
const icon = (name, cls) => {
  const s = document.createElementNS('http://www.w3.org/2000/svg', 'svg');
  if (cls) s.setAttribute('class', cls);
  const u = document.createElementNS('http://www.w3.org/2000/svg', 'use');
  u.setAttribute('href', `#i-${name}`);
  s.append(u);
  return s;
};
let lastTs = 0;
const nextTs = () => (lastTs = Math.max(Date.now(), lastTs + 1));
const uuid = () => crypto.randomUUID?.() ?? '10000000-1000-4000-8000-100000000000'.replace(/[018]/g,
  (c) => (c ^ (crypto.getRandomValues(new Uint8Array(1))[0] & (15 >> (c / 4)))).toString(16));
const initials = (u) => (u?.display_name || u?.username || '?').trim().charAt(0).toUpperCase();
const clip = (s, n = 40) => { s = String(s ?? '').replace(/\s+/g, ' ').trim(); return s.length > n ? s.slice(0, n - 1).trimEnd() + '…' : s; };
const plural = (n, one, many) => `${n} ${n === 1 ? one : many}`;
const userName = (id) => { const u = S.users.find((x) => x.id === id); return u ? u.display_name || u.username : `User ${id}`; };

let toastTimer;
function toast(text, action, ms = 4000) {
  const t = $('#toast');
  fill(t, h('span', { text }), action && h('button', { type: 'button', text: action.label,
    onclick: () => { t.hidden = true; action.run(); } }));
  t.hidden = false;
  t.style.animation = 'none'; void t.offsetWidth; t.style.animation = '';
  clearTimeout(toastTimer);
  toastTimer = setTimeout(() => { t.hidden = true; }, ms);
}

// ---------- prefs (this device only) ----------
const PREFS0 = { firstDay: 0, defaultView: 'auto', weekNums: false, bottomBar: false, fabLeft: false, hideWeekends: false };
let prefs = { ...PREFS0 };
try { prefs = { ...PREFS0, ...JSON.parse(localStorage.getItem('cal-prefs') || '{}') }; } catch { /* private mode */ }
const savePrefs = () => { try { localStorage.setItem('cal-prefs', JSON.stringify(prefs)); } catch { /* ignore */ } };
function setPref(k, v) { prefs[k] = v; savePrefs(); render(); }
/** One-hand layout classes on <html> (phones only; cal.css ignores them on laptops). */
function applyPrefs() {
  const root = document.documentElement;
  root.classList.toggle('bottom-bar', !!prefs.bottomBar);
  root.classList.toggle('fab-left', !!prefs.fabLeft);
}
// --ctl-h = height of the top bar + view switch, so the + button and the toast clear them when they sit at the bottom.
const ctlObs = new ResizeObserver(() => {
  const hgt = (q) => document.querySelector(q)?.offsetHeight || 0;
  document.documentElement.style.setProperty('--ctl-h', `${hgt('.bar') + hgt('#views')}px`);
});
ctlObs.observe($('.bar')); ctlObs.observe($('#views'));

// ---------- dates ----------
const today = () => dateOf(Date.now(), S.tz);
const pad = (n) => String(n).padStart(2, '0');
const fmtD = (s, o) => new Date(dayNum(s) * DAY).toLocaleDateString(undefined, { ...o, timeZone: 'UTC' });
const fmtT = (ms) => { const w = wall(ms, S.tz); return `${pad(w.h)}:${pad(w.mi)}`; }; // 24-hour, whatever the locale
const hm = (ms) => { const w = wall(ms, S.tz); return `${pad(w.h)}:${pad(w.mi)}`; };
const dayMin = (ms) => { const w = wall(ms, S.tz); return w.h * 60 + w.mi; };
function addMonths(s, k) {
  const [y, m, d] = s.split('-').map(Number);
  const t = y * 12 + m - 1 + k, ny = Math.floor(t / 12), nm = t % 12;
  const len = new Date(Date.UTC(ny, nm + 1, 0)).getUTCDate();
  return `${ny}-${pad(nm + 1)}-${pad(Math.min(d, len))}`;
}
const monthFirst = (s) => s.slice(0, 8) + '01';

/** Days shown by a view around `date`: {start, n}. */
function period(view, date) {
  if (view === 'day') return { start: date, n: 1 };
  if (view === '3day') return { start: date, n: 3 };
  if (view === 'week') return { start: weekStart(date, prefs.firstDay), n: 7 };
  if (view === 'agenda') return { start: date, n: 14 };
  const first = monthFirst(date), start = weekStart(first, prefs.firstDay);
  const last = addDays(monthFirst(addMonths(first, 1)), -1);
  return { start, n: diffDays(start, weekStart(last, prefs.firstDay)) + 7 };
}
function shift(view, date, k) {
  if (view === 'month') return addMonths(monthFirst(date), k);
  return addDays(date, k * { day: 1, '3day': 3, week: 7, agenda: 14 }[view]);
}
function title(view, date) {
  if (view === 'day') return fmtD(date, { weekday: 'short', day: 'numeric', month: 'short' });
  const narrow = innerWidth < 600, mo = narrow ? 'short' : 'long';
  // phones: no year in the current year, the header has little room
  const yr = (d) => (narrow && d.slice(0, 4) === today().slice(0, 4) ? undefined : 'numeric');
  if (view === 'month') return fmtD(date, { month: mo, year: yr(date) });
  const { start, n } = period(view, date), end = addDays(start, n - 1);
  if (start.slice(0, 7) === end.slice(0, 7)) return fmtD(start, { month: mo, year: yr(start) });
  const y = start.slice(0, 4) === end.slice(0, 4);
  return `${fmtD(start, { month: 'short', year: y ? undefined : 'numeric' })} – ${fmtD(end, { month: 'short', year: yr(end) })}`;
}

// ---------- calendars and instances ----------
const colorOf = (c) => c?.my_color || c?.color || '#4f46e5';
const liveCals = () => [...S.cals.values()].filter((c) => !c.deleted)
  .sort((a, b) => (a.kind === 'local' ? 0 : 1) - (b.kind === 'local' ? 0 : 1) || String(a.name).localeCompare(String(b.name)));
const writableCals = () => liveCals().filter((c) => c.writable !== false);
/** An ICS calendar whose new events open in Outlook on the web. It stays read-only here (`writable` false). */
const outlookCal = (c) => !!c && !c.deleted && c.kind === 'ics' && c.create_in === 'outlook';
/** Calendars a NEW event can go to: the writable ones and the Outlook ones. Not for editing, moving or dragging. */
const newEventCals = () => liveCals().filter((c) => c.writable !== false || outlookCal(c));
const calLabel = (c) => (outlookCal(c) && !/outlook/i.test(c.name) ? `${c.name} (Outlook)` : c.name);
const isShown = (c) => c && !c.deleted && !c.hidden;
const canEdit = (ev) => { const c = S.cals.get(ev.calendar_id); return !!c && !c.deleted && c.writable !== false; };
/** Google/CalDAV: writes go to the provider; one event of a repeating series there is its own row. */
const isRemote = (c) => !!c && c.kind !== 'local';
const remoteSeries = (ev) => !!ev.series_id && isRemote(S.cals.get(ev.calendar_id));
/** The local series that `ev` is an edited occurrence of, or null. */
const localMaster = (ev) => {
  if (!ev.series_id || isRemote(S.cals.get(ev.calendar_id))) return null;
  const m = S.events.get(ev.series_id);
  return m && !m.deleted && m.repeat ? m : null;
};
/** Is the instance part of a repeating series (so a change asks "this / following / all")? */
const inSeries = (ev) => !!ev.repeat || remoteSeries(ev) || !!localMaster(ev);
const NEW_EVENTS = [[null, 'Off'], ['outlook', 'Outlook']];  // "New events" of an ICS source
const OUTLOOK_TOAST = 'Finish in Outlook. It appears here after the feed updates.';
const KIND = { local: '', google: 'Google', outlook: 'Outlook', caldav: 'CalDAV', ics: 'ICS' };

/** Instances of shown calendars over `n` days from `start`. */
function instances(start, n) {
  const gone = movingAway(S.events.values());  // originals whose copy is on its way to another account
  const evs = [...S.events.values()].filter((e) => isShown(S.cals.get(e.calendar_id)) && !gone.has(e.id));
  return expand(evs, midnight(start, S.tz), midnight(addDays(start, n), S.tz), S.tz);
}
/** Last day an instance covers (inclusive). */
const lastDay = (x) => (x.all_day ? addDays(x.endDate, -1) : x.endDate);
const isLong = (x) => x.all_day || x.end - x.start >= DAY;

// ---------- state ----------
async function loadState() {
  const r = await tx(['kv', 'calendars', 'events', 'outbox'], 'readonly', async (s) => {
    const g = (k) => req(s.kv.get(k));
    const [token, user, users, last, cals, events, outbox] = await Promise.all([
      g('token'), g('user'), g('users'), g('last_sync'),
      req(s.calendars.getAll()), req(s.events.getAll()), req(s.outbox.getAll())]);
    return { token, user, users, last, cals, events, outbox };
  });
  S.token = r.token || null;
  S.user = r.user || null;
  S.users = r.users || [];
  S.sync.last = r.last || 0;
  S.cals = new Map(r.cals.map((c) => [c.id, c]));
  S.events = new Map(r.events.map((e) => [e.id, e]));
  S.pending = new Set(r.outbox.map((c) => c.id));
  // Changes shown before their write finished (see commit): a read that started earlier must not hide them.
  for (const [id, [entity, rec]] of unwritten) {
    (entity === 'event' ? S.events : S.cals).set(id, rec);
    S.pending.add(id);
  }
}

/** Records committed in memory whose IndexedDB write has not finished yet: id -> [entity, record]. */
const unwritten = new Map();

/**
 * Write records and their outbox entries in one durable transaction, then sync.
 * The change is shown at once: the write can wait behind a running sync transaction
 * (a large pull on a phone takes seconds), and the user must see that Save worked.
 */
async function commit(changes, { draw = true } = {}) {
  const ts = nextTs();
  const merged = (cur, c) => {
    const rec = { ...cur, ...c.fields, field_ts: { ...(cur.field_ts || {}) } };
    for (const f in c.fields) rec.field_ts[f] = ts;
    if ('deleted' in c.fields) rec.deleted_at = c.fields.deleted ? ts : null;
    return rec;
  };
  const shown = changes.map((c) => {
    const map = c.entity === 'event' ? S.events : S.cals;
    const rec = merged(map.get(c.id) || c.base || { id: c.id }, c);
    map.set(c.id, rec);
    S.pending.add(c.id);
    unwritten.set(c.id, [c.entity, rec]);
    return rec;
  });
  if (draw) render();
  let out;
  try {
    out = await tx(['calendars', 'events', 'outbox'], 'readwrite', async (s) => {
      const recs = [];
      for (const c of changes) {
        const st = c.entity === 'event' ? s.events : s.calendars;
        const rec = merged((await req(st.get(c.id))) || c.base || { id: c.id }, c);
        st.put(rec);
        s.outbox.add({ entity: c.entity, id: c.id, ts, fields: c.fields });
        recs.push([c.entity, rec]);
      }
      return recs;
    }, true);
  } catch (e) {
    for (const [i, c] of changes.entries()) if (unwritten.get(c.id)?.[1] === shown[i]) unwritten.delete(c.id);
    await refresh();  // drop what was shown but not stored
    throw e;
  }
  let differs = false;
  for (const [i, [entity, rec]] of out.entries()) {
    if (unwritten.get(rec.id)?.[1] === shown[i]) unwritten.delete(rec.id);
    const map = entity === 'event' ? S.events : S.cals;
    if (map.get(rec.id) !== shown[i]) continue;  // a newer commit of this record is shown
    differs ||= JSON.stringify(rec) !== JSON.stringify(shown[i]);
    map.set(rec.id, rec);
  }
  if (draw && differs) render();
  scheduleSync();
  navigator.serviceWorker?.ready.then((r) => r.sync?.register('calendar-outbox')).catch(() => {});
}

// ---------- sync ----------
let syncTimer = 0, retries = 0;
function scheduleSync(ms = 300) {
  clearTimeout(syncTimer);
  syncTimer = setTimeout(runSync, ms);
}
async function runSync() {
  if (!S.token) return;
  S.sync.running = true;
  renderStatus();
  let changed = false;
  try {
    changed = await syncNow();
    S.sync.error = '';
    retries = 0;
  } catch (e) {
    if (e instanceof AuthError) { S.sync.running = false; authLost(); return; }
    S.sync.error = navigator.onLine ? e.message : 'offline';
    if (navigator.onLine) scheduleSync(Math.min(60e3, 2000 * 2 ** retries++));
  } finally {
    S.sync.running = false;
  }
  await refresh(changed);
}
async function refresh(changed = true) {
  await loadState();
  if (!S.token) return;
  if (changed) render(); else renderStatus();
  if ($('#dlg-settings').open) drawSyncStat();
}
const channel = 'BroadcastChannel' in window ? new BroadcastChannel('calendar') : null;
channel?.addEventListener('message', (e) => { if (e.data === 'changed') refresh(); });

function renderStatus() {
  const b = $('#me-btn');
  $('#av-t').textContent = initials(S.user);
  b.dataset.state = S.sync.error ? 'off' : S.pending.size ? 'pending' : 'ok';
  b.classList.toggle('syncing', S.sync.running);
  b.title = S.sync.error ? `Not synced: ${S.sync.error}` : S.pending.size ? `${plural(S.pending.size, 'change', 'changes')} to sync` : 'Synced';
}

// ---------- rendering ----------
function render() {
  if (!S.token || $('#app').hidden) return;
  if (gd?.active) { gd.stale = true; return; } // a drag is running: draw when it ends
  applyPrefs();
  renderStatus();
  $('#title').textContent = title(S.view, S.date);
  const p = period(S.view, S.date);
  $('#wk').textContent = prefs.weekNums && S.view !== 'agenda' ? `W${isoWeek(S.view === 'month' ? S.date : p.start)}` : '';
  for (const b of document.querySelectorAll('#views button')) b.setAttribute('aria-pressed', String(b.dataset.view === S.view));
  $('#view-name').textContent = VIEWS[S.view];
  const track = $('#track');
  const vp = $('#vp');
  S.vpH = vp.clientHeight || innerHeight - 110;
  track.classList.remove('anim');
  track.style.transform = '';
  const panels = [-1, 0, 1].map((k) => {
    const el = drawPanel(S.view, shift(S.view, S.date, k), k === 0);
    el.classList.add(['prev', 'cur', 'next'][k + 1]);
    if (k) { el.inert = true; el.setAttribute('aria-hidden', 'true'); }
    return el;
  });
  fill(track, panels);
  for (const sc of track.querySelectorAll('.tg-scroll')) sc.scrollTop = S.gridTop ?? 7 * S.H - 10;
  const cur = $('.panel.cur .tg-scroll', track);
  cur?.addEventListener('scroll', () => { S.gridTop = cur.scrollTop; }, { passive: true });
  fitZoom();
  drawSide();
}

function drawPanel(view, date, isCur) {
  const panel = h('div', { class: 'panel' });
  const p = period(view, date);
  if (view === 'month') panel.append(drawMonth(date, p));
  else if (view === 'agenda') panel.append(drawAgenda(p));
  else panel.append(drawGrid(p, isCur));
  return panel;
}

/** Timed events of writable calendars that stay inside one day can be moved and resized by dragging. */
const canDrag = (x) => !x.all_day && !isLong(x) && x.startDate === x.endDate && canEdit(x.ev);
const evClass = (x, base) => `${base} ct${x.end < Date.now() ? ' past' : ''}${S.pending.has(x.ev.id) ? ' pending' : ''}${x.ev.sync_error ? ' unsynced' : ''}`;
const tint = (x) => ({ '--t': colorOf(S.cals.get(x.ev.calendar_id)) });
const evTitle = (ev) => ev.title || '(No title)';

/** Time grid for day, 3-day and week. */
function drawGrid({ start, n }, isCur) {
  const t0 = today();
  const range = Array.from({ length: n }, (_, i) => addDays(start, i));
  const all = instances(start, n);
  // "Hide weekends" applies to the 7-day week only; n below counts the visible columns.
  const days = prefs.hideWeekends && n === 7 ? range.filter((d) => weekday(d) < 5) : range;
  n = days.length;
  const phone = innerWidth < 600;
  const H = (S.H = S.zoom ?? defaultH(S.vpH));
  const root = h('div', { class: `tg${H < 32 ? ' tiny' : ''}`, 'data-hs': hourStep(H), style: { '--n': n, '--H': `${H}px` } });

  root.append(h('div', { class: 'tg-head' },
    h('span', { class: 'tg-wk', text: prefs.weekNums && range.length === 7 ? `W${isoWeek(start)}` : '' }),
    days.map((d) => h('button', { type: 'button', class: `tg-day${d === t0 ? ' today' : ''}`, 'aria-label': fmtD(d, { weekday: 'long', day: 'numeric', month: 'long' }),
      onclick: () => setView('day', d) },
    h('span', { text: fmtD(d, { weekday: n > 3 && innerWidth < 500 ? 'narrow' : 'short' }) }), h('b', { text: String(+d.slice(8)) })))));

  // all-day row: all-day events and anything 24 h or longer
  const longs = all.filter(isLong).map((x) => ({ ...x, c0: days.findIndex((d) => d >= x.startDate), c1: days.findLastIndex((d) => d <= lastDay(x)) }))
    .filter((x) => x.c0 >= 0 && x.c1 >= x.c0).sort(barOrder);
  const MAXL = n === 1 ? 6 : 3;
  const row = packRow(longs, n, MAXL);
  const allRow = h('div', { class: 'tg-all', style: { height: `${Math.max(1, row.lanes + (row.more.some(Boolean) ? 1 : 0)) * 22 + 6}px` } },
    h('span', { class: 'tg-all-l', text: phone ? '' : 'all-day' }),
    days.map((d, i) => h('div', { class: 'tg-all-c', style: { 'grid-column': i + 2 }, onclick: (e) => { if (e.target === e.currentTarget) openEdit({ date: d, allDay: true }); } })));
  const col = (c) => `calc(var(--gut) + (100% - var(--gut)) * ${c} / ${n})`;
  for (const b of row.bars) {
    allRow.append(h('button', { type: 'button', class: evClass(b.item, 'ev'), style: { ...tint(b.item), left: col(b.c0), width: `calc((100% - var(--gut)) * ${b.c1 - b.c0 + 1} / ${n} - 4px)`, top: `${3 + b.lane * 22}px` },
      onclick: () => openEvent(b.item) }, h('b', { text: evTitle(b.item.ev) })));
  }
  row.more.forEach((k, i) => {
    if (k) allRow.append(h('button', { type: 'button', class: 'link-btn', style: { position: 'absolute', left: col(i), top: `${3 + (MAXL - 1) * 22}px`, 'min-height': '20px', 'font-size': '11px', padding: '0 6px' },
      text: `+${k}`, onclick: () => setView('day', days[i]) }));
  });
  root.append(allRow);

  // timed events
  const body = h('div', { class: 'tg-body' });
  const hours = h('div', { class: 'tg-hours' });
  for (let i = 1; i < 24; i++) hours.append(h('span', { style: { top: `calc(${i} * var(--H))` }, text: phone ? String(i) : `${pad(i)}:00` }));
  body.append(hours);
  const timed = all.filter((x) => !isLong(x));
  days.forEach((d, i) => {
    const d0 = midnight(d, S.tz), d1 = midnight(addDays(d, 1), S.tz);
    const items = timed.filter((x) => x.start < d1 && (x.end > d0 || (x.end === x.start && x.start >= d0))).map((x) => ({
      x, start: x.start < d0 ? 0 : dayMin(x.start), end: x.end >= d1 ? 1440 : Math.max(dayMin(x.end), x.start < d0 ? 0 : dayMin(x.start)) }));
    const c = h('div', { class: `tg-col${d === t0 ? ' today' : ''}`, 'data-date': d });
    for (const b of stack(items, 20)) {
      const len = b.end - b.start, x = b.item.x;
      const dr = canDrag(x);
      const el = h('button', { type: 'button', class: evClass(x, `ev${len < 45 ? ' short' : ''}${dr ? ' dr' : ''}${b.overlap ? ' ovl' : ''}`),
        style: { ...tint(x), top: `calc(${b.start / 60} * var(--H))`, height: `max(16px, calc(${len / 60} * var(--H) - 2px))`,
          left: `calc(${b.left * 100}% + 1px)`, width: `calc(${b.width * 100}% - 3px)`, zIndex: b.z },
        onclick: () => openEvent(x) },
      h('span', { class: 'ev-in' }, h('b', { text: evTitle(x.ev) }), h('span', { class: 'ev-t', text: `${fmtT(x.start)}${len >= 45 && x.ev.location ? ` · ${x.ev.location}` : ''}` })),
      dr && h('span', { class: 'ev-rs', 'aria-hidden': 'true' }));
      el._x = x;
      c.append(el);
    }
    if (d === t0) c.append(h('div', { class: 'now', style: { top: `calc(${dayMin(Date.now()) / 60} * var(--H))` } }));
    c.addEventListener('pointerdown', (e) => { c._onEv = !!e.target.closest('.ev'); });
    c.addEventListener('click', (e) => {
      if (e.target !== c || c._onEv) return; // pressed on an event and let go on empty space: not a tap
      const m = Math.max(0, Math.min(23.5 * 60, Math.floor((e.clientY - c.getBoundingClientRect().top) / H * 2) * 30));
      openEdit({ date: d, min: m });
    });
    body.append(c);
  });
  const sc = h('div', { class: 'tg-scroll' }, body);
  root.append(sc);
  return root;
}

/** Month grid with bars; tapping a day opens it in the day view. */
function drawMonth(date, { start, n }) {
  const t0 = today(), month = date.slice(0, 7);
  const rows = n / 7;
  const all = instances(start, n);
  const root = h('div', { class: 'mo', style: { '--rows': rows, '--wk': prefs.weekNums ? '26px' : '0px' } });
  root.append(h('div', { class: 'mo-head' }, h('span'),
    Array.from({ length: 7 }, (_, i) => h('span', { text: fmtD(addDays(start, i), { weekday: innerWidth < 500 ? 'narrow' : 'short' }) }))));
  const grid = h('div', { class: 'mo-grid' });
  const rowH = (S.vpH - 24) / rows;
  const max = Math.max(1, Math.floor((rowH - 27) / 17));
  for (let w = 0; w < rows; w++) {
    const ws = addDays(start, 7 * w);
    const we = addDays(ws, 7);
    const items = all.filter((x) => x.startDate < we && lastDay(x) >= ws)
      .map((x) => ({ ...x, c0: diffDays(ws, x.startDate), c1: diffDays(ws, lastDay(x)) })).sort(barOrder);
    const row = packRow(items, 7, max);
    const wk = h('div', { class: 'mo-week' }, h('span', { class: 'mo-wn', text: prefs.weekNums ? String(isoWeek(ws)) : '' }));
    for (let i = 0; i < 7; i++) {
      const d = addDays(ws, i);
      wk.append(h('button', { type: 'button', class: `mo-day${d.slice(0, 7) !== month ? ' out' : ''}${d === t0 ? ' today' : ''}`,
        'aria-label': fmtD(d, { weekday: 'long', day: 'numeric', month: 'long' }), onclick: () => setView('day', d) },
      h('b', { text: String(+d.slice(8)) })));
    }
    const bars = h('div', { class: 'mo-bars', 'aria-hidden': 'true' });
    const col = (c) => `calc(var(--wk) + (100% - var(--wk)) * ${c} / 7)`;
    for (const b of row.bars) {
      const x = b.item, span = x.all_day || x.c1 > x.c0 || x.end - x.start >= DAY;
      bars.append(h('div', { class: `mo-bar ct ${span ? 'span' : 'dot'}`, style: { ...tint(x), left: col(b.c0), width: `calc((100% - var(--wk)) * ${b.c1 - b.c0 + 1} / 7 - 4px)`, top: `${27 + b.lane * 17}px` } },
        !span && innerWidth >= 700 && h('i', { text: hm(x.start) }), evTitle(x.ev)));
    }
    row.more.forEach((k, i) => { if (k) bars.append(h('div', { class: 'mo-more', style: { left: col(i), width: 'calc((100% - var(--wk)) / 7)', top: `${27 + (max - 1) * 17}px` }, text: `+${k}` })); });
    wk.append(bars);
    grid.append(wk);
  }
  root.append(grid);
  return root;
}

/** Agenda: two weeks of days with events; today always shows. */
function drawAgenda({ start, n }) {
  const t0 = today();
  const all = instances(start, n);
  const root = h('div', { class: 'ag' });
  let any = false;
  for (let i = 0; i < n; i++) {
    const d = addDays(start, i);
    const list = all.filter((x) => x.startDate <= d && lastDay(x) >= d)
      .sort((a, b) => (isLong(b) - isLong(a)) || a.start - b.start);
    if (!list.length && d !== t0) continue;
    any ||= list.length > 0;
    const rel = d === t0 ? 'Today' : d === addDays(t0, 1) ? 'Tomorrow' : '';
    root.append(h('h2', { class: `ag-h${d === t0 ? ' today' : ''}` }, rel || fmtD(d, { weekday: 'long' }), h('small', { text: fmtD(d, { day: 'numeric', month: 'long' }) })));
    if (!list.length) { root.append(h('div', { class: 'ag-list' }, h('p', { class: 'ag-none', text: 'Nothing planned' }))); continue; }
    root.append(h('ul', { class: 'ag-list' }, list.map((x) => {
      let tm;
      if (x.all_day || (x.startDate < d && x.endDate > d)) tm = [h('span', { text: 'All day' })];
      else if (x.startDate < d) tm = [h('small', { text: 'until' }), h('span', { text: fmtT(x.end) })];
      else if (x.endDate > d) tm = [h('span', { text: fmtT(x.start) }), h('small', { text: 'onwards' })];
      else tm = [h('span', { text: fmtT(x.start) }), x.end > x.start && h('small', { text: fmtT(x.end) })];
      const c = S.cals.get(x.ev.calendar_id);
      const sub = x.ev.location || (S.cals.size > 1 ? c?.name : '');
      return h('li', null, h('button', { type: 'button', class: evClass(x, 'ag-row'), style: tint(x), onclick: () => openEvent(x) },
        h('span', { class: 'ag-time' }, tm), h('span', { class: 'ag-bar' }),
        h('span', { class: 'ag-body' }, h('b', { text: evTitle(x.ev) }),
          sub && h('span', null, x.ev.location && icon('place'), sub),
          x.ev.repeat && !x.ev.location && h('span', null, icon('repeat'), describe(x.ev.repeat)))));
    })));
  }
  if (!any) root.append(h('div', { class: 'empty' }, h('h2', { text: 'A free fortnight' }), h('p', { text: 'No events in these two weeks. Tap + to add one.' })));
  return root;
}

// ---------- navigation ----------
function setView(view, date) {
  S.view = view;
  if (date) S.date = date;
  render();
}
function go(k) {
  if (REDUCED.matches || !$('#vp').clientWidth) { S.date = shift(S.view, S.date, k); render(); return; }
  slide(k);
}
function goToday() {
  const t = today();
  const p = period(S.view, S.date);
  const inView = t >= p.start && t < addDays(p.start, p.n);
  S.date = S.view === 'month' ? t : t;
  if (inView || ['day', '3day', 'week'].includes(S.view)) S.gridTop = Math.max(0, (dayMin(Date.now()) / 60 - 2) * (S.H || 48));
  render();
}

// Swipe: the track follows the finger; past a quarter of the width or a flick, it moves one period.
const LOCK = 10, COMMIT = 0.25, FLICK = 50, FLICK_MS = 300, SLIDE = 200;
let drag = null, swallowClick = false, sliding = false;
function slide(k) {
  if (sliding) return;
  const track = $('#track'), W = $('#vp').clientWidth;
  sliding = true;
  track.classList.add('anim');
  track.style.transform = `translateX(${-k * W}px)`;
  setTimeout(() => {
    sliding = false;
    S.date = shift(S.view, S.date, k);
    render();
  }, SLIDE);
}
function settle() {
  const track = $('#track');
  track.classList.add('anim');
  track.style.transform = '';
  setTimeout(() => track.classList.remove('anim'), SLIDE);
}
const vp = $('#vp');
vp.addEventListener('pointerdown', (e) => {
  if (e.pointerType === 'mouse' || sliding || !e.isPrimary) return;
  drag = { id: e.pointerId, x: e.clientX, y: e.clientY, t: e.timeStamp, lock: null, dx: 0 };
});
vp.addEventListener('pointermove', (e) => {
  if (!drag || e.pointerId !== drag.id) return;
  const dx = e.clientX - drag.x, dy = e.clientY - drag.y;
  if (!drag.lock) {
    if (Math.abs(dx) > LOCK && Math.abs(dx) > Math.abs(dy)) {
      drag.lock = 'x';
      drag.t = e.timeStamp; drag.x0 = e.clientX;
      try { vp.setPointerCapture(e.pointerId); } catch { /* ignore */ }
    } else if (Math.abs(dy) > LOCK) { drag = null; return; } else return;
  }
  drag.dx = dx;
  if (!REDUCED.matches) $('#track').style.transform = `translateX(${dx}px)`;
});
function endDrag(e, cancel) {
  if (!drag || e.pointerId !== drag.id) return;
  const d = drag;
  drag = null;
  if (d.lock !== 'x') return;
  swallowClick = true;
  setTimeout(() => { swallowClick = false; }, 0);
  const W = vp.clientWidth;
  const fast = Math.abs(e.clientX - d.x0) >= FLICK && e.timeStamp - d.t < FLICK_MS;
  if (!cancel && (Math.abs(d.dx) > COMMIT * W || fast)) {
    const k = d.dx < 0 ? 1 : -1;
    if (REDUCED.matches) { S.date = shift(S.view, S.date, k); render(); } else slide(k);
  } else settle();
}
vp.addEventListener('pointerup', (e) => endDrag(e, false));
vp.addEventListener('pointercancel', (e) => endDrag(e, true));
vp.addEventListener('click', (e) => { if (swallowClick) { e.stopPropagation(); e.preventDefault(); swallowClick = false; } }, true);

// ---------- drag in the time grid ----------
// Day, 3-day and week views, writable calendars only. Mouse: press and move. Touch: hold 400 ms first, so
// scrolling and the period swipe keep working. Positions snap to 15 minutes; Esc cancels.
const HOLD_MS = 400, SLOP = 4, HOLD_SLOP = 10, EDGE = 48, SCROLL_MAX = 16;
let gd = null;
const fromMin = (m) => `${pad(Math.floor(m / 60))}:${pad(m % 60)}`;

vp.addEventListener('pointerdown', (e) => {
  if (!e.isPrimary || gd || sliding || (e.pointerType === 'mouse' && e.button !== 0)) return;
  const colEl = e.target.closest?.('.tg-col');
  const panel = colEl?.closest('.panel.cur');
  if (!panel) return;
  const evEl = e.target.closest('.ev');
  let mode = 'create';
  if (evEl) {
    if (!evEl.classList.contains('dr')) return;
    mode = e.target.closest('.ev-rs') ? 'resize' : 'move';
  } else if (e.target !== colEl) return;
  const x = evEl?._x;
  const startMin = x ? dayMin(x.start) : 0, len = x ? Math.round((x.end - x.start) / 6e4) : 0;
  gd = { mode, id: e.pointerId, touch: e.pointerType !== 'mouse', active: false, panel, colEl, evEl, x, startMin, endMin: startMin + len,
    x0: e.clientX, y0: e.clientY, cx: e.clientX, cy: e.clientY, p0: (e.clientY - colEl.getBoundingClientRect().top) / S.H * 60,
    date0: colEl.dataset.date, cur: null, ghost: null, raf: 0, timer: 0, cancelled: false, stale: false };
  if (gd.touch) gd.timer = setTimeout(dragStart, HOLD_MS);
  addEventListener('pointermove', dragMove);
  addEventListener('pointerup', dragEnd);
  addEventListener('pointercancel', dragEnd);
  addEventListener('keydown', dragKey, true);
});
function dragStart() {
  if (!gd || gd.active) return;
  gd.active = true;
  drag = null; // no period swipe while dragging
  document.body.classList.add('gdragging');
  document.body.dataset.gd = gd.mode;
  gd.evEl?.classList.add('dragging');
  gd.ghost = h('div', { class: 'ghost ct', style: { '--t': colorOf(gd.x ? S.cals.get(gd.x.ev.calendar_id) : S.cals.get(defaultCalId())) } });
  if (gd.touch) navigator.vibrate?.(12);
  dragUpdate();
  const tick = () => {
    if (!gd?.active || gd.cancelled) return;
    const r = gd.panel.querySelector('.tg-scroll').getBoundingClientRect();
    const v = gd.cy < r.top + EDGE ? -(r.top + EDGE - gd.cy) : gd.cy > r.bottom - EDGE ? gd.cy - (r.bottom - EDGE) : 0;
    if (v) { gd.panel.querySelector('.tg-scroll').scrollTop += Math.max(-SCROLL_MAX, Math.min(SCROLL_MAX, v / 3)); dragUpdate(); }
    gd.raf = requestAnimationFrame(tick);
  };
  gd.raf = requestAnimationFrame(tick);
}
function dragMove(e) {
  if (!gd || e.pointerId !== gd.id) return;
  gd.cx = e.clientX; gd.cy = e.clientY;
  if (!gd.active) {
    const far = Math.hypot(gd.cx - gd.x0, gd.cy - gd.y0);
    if (gd.touch) { if (far > HOLD_SLOP) dragStop(); } else if (far >= SLOP) dragStart();
    return;
  }
  dragUpdate();
}
/** Work out the new range from the pointer and show it as a ghost block. */
function dragUpdate() {
  const g = gd;
  if (!g?.active || g.cancelled) return;
  const cols = [...g.panel.querySelectorAll('.tg-col')];
  let col = g.colEl;
  if (g.mode === 'move') col = cols.find((c) => { const r = c.getBoundingClientRect(); return g.cx >= r.left && g.cx < r.right; }) || (g.cx < cols[0].getBoundingClientRect().left ? cols[0] : cols.at(-1));
  const pMin = (g.cy - g.colEl.getBoundingClientRect().top) / S.H * 60, d = pMin - g.p0;
  const r = g.mode === 'create' ? createRange(g.p0, pMin)
    : g.mode === 'move' ? moveRange(g.startMin, g.endMin, d) : resizeEnd(g.startMin, g.endMin, d);
  g.cur = { ...r, date: col.dataset.date };
  Object.assign(g.ghost.style, { top: `${r.start / 60 * S.H}px`, height: `${Math.max(16, (r.end - r.start) / 60 * S.H - 2)}px` });
  g.ghost.replaceChildren(...[h('b', { text: `${fromMin(r.start)} – ${fromMin(r.end === 1440 ? 1439 : r.end)}` }),
    g.x && h('span', { text: evTitle(g.x.ev) })].filter(Boolean));
  if (g.ghost.parentNode !== col) col.append(g.ghost);
}
function dragVisualsOff() {
  const g = gd;
  clearTimeout(g.timer);
  cancelAnimationFrame(g.raf);
  g.ghost?.remove();
  g.evEl?.classList.remove('dragging');
  document.body.classList.remove('gdragging');
  delete document.body.dataset.gd;
}
function dragStop() {
  const g = gd;
  if (g.active) dragVisualsOff(); else clearTimeout(g.timer);
  removeEventListener('pointermove', dragMove);
  removeEventListener('pointerup', dragEnd);
  removeEventListener('pointercancel', dragEnd);
  removeEventListener('keydown', dragKey, true);
  gd = null;
  if (g.active) {
    swallowClick = true; // the click that follows the release must not open anything
    setTimeout(() => { swallowClick = false; }, 0);
    if (g.stale) render();
  }
  return g;
}
function dragKey(e) {
  if (e.key !== 'Escape' || !gd?.active) return;
  e.preventDefault(); e.stopPropagation();
  gd.cancelled = true;
  dragVisualsOff();
}
function dragEnd(e) {
  if (!gd || e.pointerId !== gd.id) return;
  const g = gd;
  if (g.active && !g.cancelled && e.type === 'pointerup') dragMove(e);
  dragStop();
  if (!g.active || g.cancelled || e.type === 'pointercancel' || !g.cur) return;
  if (g.mode === 'create') { openEdit({ date: g.cur.date, min: g.cur.start, endMin: g.cur.end }); return; }
  dragSave(g);
}
/** Save a move or a resize. For a repeating event it asks which events change. */
async function dragSave(g) {
  const ev = S.events.get(g.x.ev.id);
  if (!ev || ev.deleted || !canEdit(ev)) return;
  const days = g.mode === 'move' ? diffDays(g.date0, g.cur.date) : 0;
  const minutes = g.mode === 'move' ? g.cur.start - g.startMin : 0;
  const lenMin = g.mode === 'resize' ? g.cur.end - g.endMin : 0;
  if (!days && !minutes && !lenMin) return;
  const done = g.mode === 'move' ? 'Event moved' : 'Event resized';
  if (inSeries(ev)) {
    // The instance moves; planEdit carries the change to the chosen events.
    const next = shiftTimed({ tz: ev.tz, start: isoUtc(g.x.start), end: isoUtc(g.x.end) }, { days, minutes, lenMin }, S.tz);
    if (next.end <= next.start) return;
    askScope(g.x, 'save', async (scope) => {
      const changes = planEdit(ev, g.x, next, scope);
      if (typeof changes === 'string') { toast(changes); return; }
      await commitWithUndo(changes, done, scope);
    }, { onCancel: render });
    return;
  }
  const next = shiftTimed(ev, { days, minutes, lenMin }, S.tz);
  if (next.end <= next.start) return;
  await commitWithUndo([{ entity: 'event', id: ev.id, fields: next }], done);
}
// A touch drag must not scroll the grid; the browser decides on the first touchmove.
document.addEventListener('touchmove', (e) => { if (gd?.active && gd.touch && e.cancelable) e.preventDefault(); }, { passive: false });
document.addEventListener('contextmenu', (e) => { if (gd) e.preventDefault(); });

// ---------- zoom: hour height of the time grid ----------
// Phone: pinch with two fingers. Laptop: Ctrl + wheel or trackpad pinch (a wheel event with ctrlKey).
// The height is a CSS variable on each .tg, so a gesture only changes that and the scroll offset; no re-render.
// Saved on this device. Reset: two-finger double tap, or Ctrl+0 over the grid.
const ZOOM_KEY = 'cal-hour-h', TAP_MS = 300, TAP2_MS = 450;
try { const z = +localStorage.getItem(ZOOM_KEY); if (z) S.zoom = clampH(z); } catch { /* private mode */ }
const saveZoom = () => { try { if (S.zoom == null) localStorage.removeItem(ZOOM_KEY); else localStorage.setItem(ZOOM_KEY, String(Math.round(S.zoom * 10) / 10)); } catch { /* ignore */ } };
const curScroll = () => $('#track .panel.cur .tg-scroll');
/** Show hour height H with the scroll offset `top` in all three panels. */
function setHourH(H, top) {
  S.H = H;
  for (const tg of document.querySelectorAll('#track .tg')) {
    tg.style.setProperty('--H', `${H}px`);
    tg.dataset.hs = hourStep(H);
    tg.classList.toggle('tiny', H < 32);
  }
  const cur = curScroll();
  // At the fit height the day ends at the bottom of the grid: drop the space kept for the + button below it.
  const fit = cur?.clientHeight ? H < gridMin(cur) + 0.5 : false;
  for (const b of document.querySelectorAll('#track .tg-body')) b.style.marginBottom = fit ? '0px' : '';
  for (const sc of document.querySelectorAll('#track .tg-scroll')) sc.scrollTop = top;
  if (cur) S.gridTop = cur.scrollTop;
}
const gridOff = (sc) => sc.querySelector('.tg-body')?.offsetTop ?? 8;
const gridMin = (sc) => fitH(sc.clientHeight, gridOff(sc));
/** After a draw: a saved or default height below the fit height (small screen change, rotation) is raised to it. */
function fitZoom() {
  const sc = curScroll();
  if (!sc || !sc.clientHeight) return;
  const m = gridMin(sc);
  if (S.H >= m + 0.5) return;
  if (S.zoom != null && S.zoom < m) { S.zoom = m; saveZoom(); }
  setHourH(m, sc.scrollTop);
}
/** Zoom the current grid by `scale` around the screen height `clientY`. */
function zoomBy(scale, clientY) {
  const sc = curScroll();
  if (!sc) return;
  const y = clientY - sc.getBoundingClientRect().top;
  const r = zoomAt({ H: S.H, scale, top: sc.scrollTop, off: gridOff(sc), y, min: gridMin(sc) });
  setHourH(r.H, r.top);
}
function resetZoom() {
  const sc = curScroll();
  if (!sc) return;
  S.zoom = null; saveZoom();
  const y = sc.clientHeight / 2;
  const r = zoomAt({ H: S.H, scale: Math.max(defaultH(S.vpH), gridMin(sc)) / S.H, top: sc.scrollTop, off: gridOff(sc), y, min: gridMin(sc) });
  setHourH(r.H, r.top);
}
let pz = null, lastTap2 = 0, saveT = 0;
const dist2 = (t) => Math.hypot(t[0].clientX - t[1].clientX, t[0].clientY - t[1].clientY);
vp.addEventListener('touchstart', (e) => {
  if (e.touches.length !== 2 || gd?.active) return;
  const sc = curScroll();
  if (!sc || ![...e.touches].every((t) => sc.contains(t.target))) return;
  if (gd) dragStop(); // a pending long-press ends
  if (drag) { const moved = drag.lock; drag = null; if (moved) settle(); }
  const y = (e.touches[0].clientY + e.touches[1].clientY) / 2 - sc.getBoundingClientRect().top;
  pz = { sc, H0: S.H, top0: sc.scrollTop, off: gridOff(sc), min: gridMin(sc), d0: dist2(e.touches), y0: y, top: sc.getBoundingClientRect().top, moved: false, t0: e.timeStamp };
}, { passive: true });
vp.addEventListener('touchmove', (e) => {
  if (!pz || e.touches.length !== 2) return;
  if (e.cancelable) e.preventDefault();
  const y = (e.touches[0].clientY + e.touches[1].clientY) / 2 - pz.top, d = dist2(e.touches);
  if (Math.abs(d - pz.d0) > 10 || Math.abs(y - pz.y0) > 10) pz.moved = true;
  if (!pz.moved) return;
  const r = zoomAt({ H: pz.H0, scale: d / Math.max(1, pz.d0), top: pz.top0, off: pz.off, y: pz.y0, y2: y, min: pz.min });
  setHourH(r.H, r.top);
}, { passive: false });
const pinchEnd = (e) => {
  if (!pz || e.touches.length >= 2) return;
  const p = pz;
  pz = null;
  swallowClick = true; setTimeout(() => { swallowClick = false; }, 60);
  if (p.moved) { S.zoom = S.H; saveZoom(); return; }
  if (e.type === 'touchend' && e.timeStamp - p.t0 < TAP_MS) { // a two-finger tap; two in a row reset
    if (e.timeStamp - lastTap2 < TAP2_MS) { lastTap2 = 0; resetZoom(); } else lastTap2 = e.timeStamp;
  }
};
vp.addEventListener('touchend', pinchEnd);
vp.addEventListener('touchcancel', pinchEnd);
vp.addEventListener('wheel', (e) => {
  if (!e.ctrlKey || !e.target.closest?.('.panel.cur .tg-scroll')) return;
  e.preventDefault(); // no page zoom over the grid
  zoomBy(wheelScale(e.deltaY, e.deltaMode), e.clientY);
  S.zoom = S.H;
  clearTimeout(saveT); saveT = setTimeout(saveZoom, 200);
}, { passive: false });
document.addEventListener('keydown', (e) => {
  if (e.key !== '0' || !e.ctrlKey || e.altKey || e.shiftKey || !$('#track .panel.cur .tg-scroll:hover')) return;
  e.preventDefault();
  resetZoom();
});

// ---------- sheets and the back gesture ----------
const sheetStack = [];
const LAYERS = ['#dlg-views', '#dlg-cals', '#dlg-event', '#dlg-quick', '#dlg-edit', '#dlg-delete', '#dlg-scope', '#dlg-cal', '#dlg-share', '#dlg-settings', '#dlg-src', '#dlg-keys', '#dlg-search'];
let giveBack = 0, ignorePops = 0;
function layerOpened(d) {
  d._layer = true;
  try { history.pushState({ layer: 1 }, '', location.href); } catch { d._layer = false; }
}
function layerClosed(d) {
  d._layer = false;
  const extra = d._extra || 0;   // history entries of subpages still open
  d._extra = 0; d._sub = null;
  if (d._viaPop) { d._viaPop = false; return; }
  const first = !giveBack;
  giveBack += 1 + extra;
  if (first) setTimeout(() => {
    const n = giveBack; giveBack = 0;
    ignorePops++;
    history.go(-n);
  }, 0);
}
window.addEventListener('popstate', () => {
  if (ignorePops) { ignorePops--; return; }
  const top = sheetStack.findLast((d) => d.open && d._layer);
  if (!top) return;
  if (top._sub) { top._extra = 0; top._sub(); return; }
  top._viaPop = true;
  top.close();
});
function openSheet(id, draw) {
  const d = $(id);
  draw(d.querySelector('.sheet-body'));
  if (!d.open) {
    if (!d._stacked) {
      d._stacked = true;
      d.addEventListener('close', () => {
        const i = sheetStack.indexOf(d);
        if (i >= 0) sheetStack.splice(i, 1);
        if (d._layer) layerClosed(d);
      });
      d.addEventListener('click', (e) => { if (e.target === d) d.close(); });
    }
    sheetStack.push(d);
    if (LAYERS.includes(id)) layerOpened(d);
    d.showModal();
    const a = document.activeElement;
    if (a && a !== d && d.contains(a) && !a.matches('input:not([type=checkbox]):not([type=radio]):not([type=color]), textarea')) d.focus({ preventScroll: true });
  }
  return d;
}
const closeSheet = (id) => { const d = $(id); if (d.open) d.close(); };
initPullDown(() => sheetStack.findLast((d) => d.open) || null);

// ---------- view menu (phones) ----------
/** Small menu under the view button; above it when the controls sit at the bottom. */
function openViewMenu() {
  const r = $('#view-btn').getBoundingClientRect(), up = !!prefs.bottomBar;
  const d = $('#dlg-views');
  d.style.setProperty('--vm-top', up ? 'auto' : `${r.bottom + 6}px`);
  d.style.setProperty('--vm-bottom', up ? `${innerHeight - r.top + 6}px` : 'auto');
  d.classList.toggle('up', up);
  openSheet('#dlg-views', (b) => fill(b, h('ul', { class: 'menu', role: 'menu' }, Object.entries(VIEWS).map(([v, name]) =>
    h('li', null, h('button', { type: 'button', class: 'menu-btn', role: 'menuitemradio', 'aria-checked': String(v === S.view), 'data-view': v,
      onclick: () => { closeSheet('#dlg-views'); setView(v); } },
    h('span', { class: 'name', text: name }), v === S.view && icon('check')))))));
}

// ---------- event detail ----------
const URL_RE = /\bhttps?:\/\/[^\s<>"')]+/g;
/** Link for a server-supplied URL: only http(s) becomes a link; anything else is shown as plain text. */
function webLink(u, label) {
  const url = String(u).trim();
  return /^https?:\/\//i.test(url) ? h('a', { href: url, target: '_blank', rel: 'noopener noreferrer', text: label }) : h('span', { text: url });
}
function linkify(text) {
  const out = [];
  let i = 0;
  for (const m of String(text).matchAll(URL_RE)) {
    out.push(text.slice(i, m.index), h('a', { href: m[0], target: '_blank', rel: 'noopener', text: m[0] }));
    i = m.index + m[0].length;
  }
  out.push(text.slice(i));
  return out;
}
function whenText(x) {
  const long = { weekday: 'long', day: 'numeric', month: 'long' };
  if (x.all_day) {
    const last = addDays(x.endDate, -1);
    return last === x.startDate ? [fmtD(x.startDate, long), 'All day'] : [`${fmtD(x.startDate, { day: 'numeric', month: 'short' })} – ${fmtD(last, { day: 'numeric', month: 'short', year: 'numeric' })}`, plural(diffDays(x.startDate, x.endDate), 'day', 'days')];
  }
  if (x.startDate === x.endDate) return [fmtD(x.startDate, long), `${fmtT(x.start)} – ${fmtT(x.end)}`];
  return [`${fmtD(x.startDate, { day: 'numeric', month: 'short' })}, ${fmtT(x.start)} –`, `${fmtD(x.endDate, { day: 'numeric', month: 'short' })}, ${fmtT(x.end)}`];
}
function openEvent(x) {
  const ev = S.events.get(x.ev.id) || x.ev;
  const c = S.cals.get(ev.calendar_id);
  const [w1, w2] = whenText(x);
  const key = (i) => `${i.ev.id}@${i.start}`;
  const also = isLong(x) ? [] : overlapping({ key: key(x), start: x.start, end: x.end },
    instances(x.startDate, diffDays(x.startDate, x.endDate) + 1).map((i) => ({ key: key(i), start: i.start, end: i.end, long: isLong(i), i })))
    .map((o) => o.i);
  openSheet('#dlg-event', (b) => fill(b,
    h('div', { class: 'det-head' }, h('span', { class: 'ldot ct', style: { '--t': colorOf(c) } }), h('h2', { text: evTitle(ev) })),
    h('ul', { class: 'det' },
      h('li', null, icon('clock'), h('div', null, w1, h('small', { text: w2 }))),
      ev.repeat && h('li', null, icon('repeat'), h('div', null, describe(ev.repeat), ev.repeat_until && h('small', { text: `until ${fmtD(ev.repeat_until, { day: 'numeric', month: 'long', year: 'numeric' })}` }))),
      ev.series_id && !ev.repeat && h('li', null, icon('repeat'), h('div', { text: 'Part of a repeating series' })),
      (ev.reminder != null || ev.reminder_via) && h('li', null, icon('bell'), h('div', { text: remText(ev.reminder, ev.all_day, ev.reminder_via) })),
      ev.location && h('li', null, icon('place'), h('div', null, linkify(ev.location))),
      ev.meeting_url && h('li', null, icon('video'), h('div', null, webLink(ev.meeting_url, 'Join meeting'))),
      ev.notes && h('li', null, icon('notes'), h('div', { class: 'notes' }, linkify(ev.notes))),
      ev.attendees?.length && h('li', null, icon('users'), h('div', null, ev.attendees.map((a) => h('div', null, a.name || a.email,
        a.status && h('small', { style: { display: 'inline', 'margin-left': '6px' }, text: a.status })))) ),
      h('li', null, icon('cal'), h('div', null, c?.name || 'Unknown calendar', c && c.kind !== 'local' && h('small', { text: KIND[c.kind] }))),
      ev.url && h('li', null, icon('link'), h('div', null, webLink(ev.url, 'Open original'))),
      ev.sync_error && h('li', { class: 'sync-err' }, icon('cloud'), h('div', null, `Not synced to ${KIND[c?.kind] || 'the calendar'}`, h('small', { text: ev.sync_error })))),
    also.length > 0 && h('div', { class: 'also' }, h('h3', { class: 'sec', text: 'Also at this time' }),
      h('ul', { class: 'also-list' }, also.map((o) => h('li', null, h('button', { type: 'button', class: 'srch-row ct', style: tint(o),
        onclick: () => openEvent(o) }, h('span', { class: 'ldot' }),
      h('span', { class: 'srch-body' }, h('b', { text: evTitle(o.ev) }), h('span', { text: `${fmtT(o.start)} - ${fmtT(o.end)}` }))))))),
    canEdit(ev)
      ? h('div', { class: 'sheet-acts' },
        h('button', { type: 'button', class: 'btn', onclick: () => askDelete(x) }, icon('trash'), 'Delete'),
        h('button', { type: 'button', class: 'btn primary', onclick: () => { closeSheet('#dlg-event'); openEdit({ inst: x }); } }, icon('edit'), 'Edit'))
      : [h('p', { class: 'ro-note' }, `Read-only${c && KIND[c.kind] ? `: synced from ${KIND[c.kind]}` : ''}.`,
        outlookCal(c) && [' ', h('a', { href: outlookDay(x.startDate), target: '_blank', rel: 'noopener noreferrer', 'data-outlook': '', title: 'Opens this day in Outlook (o)', text: 'Open Outlook' })]),
      h('div', { class: 'sheet-acts' }, h('button', { type: 'button', class: 'btn', 'data-act': 'copy', onclick: () => copyToCalendar(x) }, icon('cal'), 'Copy to calendar…'))]));
}

// ---------- search ----------
/** Show `day` and open the event instance `x` (what a reminder link does too). */
function showInstance(x) {
  S.date = x.date;
  render();
  openEvent(x);
}
function searchRow(x) {
  const c = S.cals.get(x.ev.calendar_id);
  const when = x.all_day ? `${fmtD(x.startDate, { weekday: 'short', day: 'numeric', month: 'short', year: 'numeric' })}, all day`
    : `${fmtD(x.startDate, { weekday: 'short', day: 'numeric', month: 'short', year: 'numeric' })}, ${fmtT(x.start)}`;
  return h('li', null, h('button', { type: 'button', class: 'srch-row', style: { '--t': colorOf(c) },
    onclick: () => { closeSheet('#dlg-search'); showInstance(x); } },
  h('span', { class: 'ldot ct' }),
  h('span', { class: 'srch-body' }, h('b', { text: evTitle(x.ev) }), h('span', { text: when }),
    h('small', null, c?.name || '', x.ev.location && ` · ${x.ev.location}`, x.ev.repeat && ' · repeats'))));
}
function drawSearch(list, q) {
  const query = q.trim();
  if (!query) { fill(list, h('p', { class: 'srch-hint', text: 'Type words from a title, note, place or calendar name, or a date such as "next monday", "dec 5" or "5.12.".' })); return; }
  const day = parseDate(query, today());
  const gone = movingAway(S.events.values());
  const evs = [...S.events.values()].filter((e) => isShown(S.cals.get(e.calendar_id)) && !gone.has(e.id));
  const { upcoming, past } = searchEvents(evs, S.cals, query, Date.now(), S.tz);
  fill(list,
    day && h('li', null, h('button', { type: 'button', class: 'srch-row srch-go', onclick: () => { closeSheet('#dlg-search'); S.date = day; render(); } },
      icon('cal'), h('span', { class: 'srch-body' }, h('b', { text: `Go to ${fmtD(day, { weekday: 'long', day: 'numeric', month: 'long', year: 'numeric' })}` })))),
    upcoming.map(searchRow),
    past.length > 0 && h('li', { class: 'srch-sec', text: 'Past' }),
    past.map(searchRow),
    !day && !upcoming.length && !past.length && h('p', { class: 'srch-hint', text: 'No events found.' }));
}
function openSearch() {
  if ($('#app').hidden) return;
  const list = h('ul', { class: 'srch-list' });
  const input = h('input', { type: 'search', class: 'srch-input', placeholder: 'Search events or a date', autocomplete: 'off',
    autocapitalize: 'none', spellcheck: 'false', enterkeyhint: 'search', 'aria-label': 'Search',
    oninput: () => drawSearch(list, input.value),
    onkeydown: (e) => { if (e.key === 'Enter') { e.preventDefault(); list.querySelector('button')?.click(); } } });
  openSheet('#dlg-search', (b) => fill(b, h('div', { class: 'srch-box' }, icon('search'), input), list));
  drawSearch(list, '');
  input.focus();
}
$('#search-btn').addEventListener('click', openSearch);

// ---------- repeating events: this, following or all ----------
/**
 * Ask which events of a repeating series a change is for, then `run(scope)` with scope
 * "one", "following" or "all". `verb` is "save" or "delete"; `one: false` leaves out "This event"
 * (a change of the repeat rule is for a series); `following: false` leaves out "This and following events"
 * (a Google series changes calendar as a whole).
 */
function askScope(x, verb, run, { one = true, following = true, onCancel } = {}) {
  let picked = false;
  const pick = (scope) => { picked = true; closeSheet('#dlg-scope'); run(scope); };
  const del = verb === 'delete';
  const item = (scope, name, n) => h('li', null, h('button', { type: 'button', class: `menu-btn${del && scope === 'all' ? ' danger' : ''}`, 'data-scope': scope,
    onclick: () => pick(scope) }, icon(del ? 'trash' : scope === 'one' ? 'cal' : 'repeat'), h('span', { class: 'name', text: name }), n && h('span', { class: 'n', text: n })));
  const d = openSheet('#dlg-scope', (b) => fill(b,
    h('h2', { text: del ? 'Delete repeating event' : 'Save repeating event' }),
    h('ul', { class: 'menu' },
      one && item('one', 'This event', fmtD(x.date, { day: 'numeric', month: 'short' })),
      following && item('following', 'This and following events'),
      item('all', 'All events')),
    h('div', { class: 'sheet-acts' }, h('button', { type: 'button', class: 'btn', text: 'Cancel', onclick: () => closeSheet('#dlg-scope') }))));
  d.addEventListener('close', () => { if (!picked) onCancel?.(); }, { once: true });
}

/** The changes that undo `changes`, from the records as they are now. */
function inverse(changes) {
  return changes.filter((c) => c.entity === 'event').map((c) => {
    const cur = S.events.get(c.id);
    if (!cur) return { entity: 'event', id: c.id, fields: { deleted: true } };
    const fields = {};
    for (const k in c.fields) if (k !== 'scope') fields[k] = cur[k] ?? null;
    if (c.fields.scope) fields.scope = c.fields.scope === 'one' ? 'one' : undefined;
    return { entity: 'event', id: c.id, fields };
  });
}
/** Commit, with Undo in the toast. A change of a remote series (following or all) has no Undo. */
async function commitWithUndo(changes, text, scope) {
  const remote = changes.some((c) => c.fields.scope && c.fields.scope !== 'one');
  const back = remote ? null : inverse(changes).map((c) => ({ ...c, fields: Object.fromEntries(Object.entries(c.fields).filter(([, v]) => v !== undefined)) }));
  await commit(changes);
  toast(text, back && { label: 'Undo', run: () => commit(back) });
}

/** Where an instance sits in its local series: the series row, the original start and date, the override row. */
function seriesPlace(ev, x) {
  const m = localMaster(ev);
  if (!m) return { master: ev, occ: x.occ, occDate: x.date, override: null };
  const occ = ev.occurrence_start;
  return { master: m, occ, occDate: m.all_day ? occ : dateOf(Date.parse(occ), m.tz || S.tz), override: ev };
}
const firstDate = (m) => (m.all_day ? m.start : dateOf(Date.parse(m.start), m.tz || S.tz));
const occDateOf = (o, m) => (m.all_day ? o.occurrence_start : dateOf(Date.parse(o.occurrence_start), m.tz || S.tz));
/** Edited occurrences of local series `m` from `date` on (all of them without a date). */
const overridesOf = (m, date) => [...S.events.values()].filter((o) => !o.deleted && o.series_id === m.id && o.occurrence_start
  && !isRemote(S.cals.get(o.calendar_id)) && (!date || occDateOf(o, m) >= date));
const del = (id) => ({ entity: 'event', id, fields: { deleted: true } });

/** Start and end of `base` (a start string of the same kind) moved as the instance `x` moved to `start`/`end`. */
function movedAs(base, x, start, end, allDay) {
  if (allDay) { const s = addDays(base, diffDays(x.startDate, start)); return { start: s, end: addDays(s, diffDays(start, end)) }; }
  const s = Date.parse(base) + Date.parse(start) - x.start;
  return { start: isoUtc(s), end: isoUtc(s + Date.parse(end) - Date.parse(start)) };
}
const diffOf = (ev, fields) => {
  const d = {};
  for (const k in fields) if (JSON.stringify(fields[k] ?? null) !== JSON.stringify(ev[k] ?? null)) d[k] = fields[k];
  return d;
};
const COPY = ['title', 'all_day', 'calendar_id', 'location', 'notes', 'reminder', 'reminder_via', 'tz'];

/**
 * Changes for an edit of instance `x` of event `ev`: `fields` are the new values (start and end those of
 * this instance). `scope` is for repeating events. Returns the changes (maybe none) or an error text.
 */
function planEdit(ev, x, fields, scope) {
  const out = [];
  if (!inSeries(ev) || remoteSeries(ev)) {
    // One row: a plain event, or one occurrence of a Google/CalDAV series (the server applies the scope).
    const { repeat, repeat_until, ...rest } = fields;
    const diff = diffOf(ev, remoteSeries(ev) ? rest : fields);
    if (Object.keys(diff).length) out.push({ entity: 'event', id: ev.id, fields: remoteSeries(ev) ? { ...diff, scope: scope || 'one' } : diff });
    return out;
  }
  const { master, occ, occDate, override } = seriesPlace(ev, x);
  const sameKind = (fields.all_day ?? master.all_day) === !!master.all_day;
  if (scope === 'following' && occDate <= firstDate(master)) scope = 'all';
  if (scope === 'one') {
    const { repeat, repeat_until, ...one } = fields;
    if (override) {
      const diff = diffOf(override, one);
      if (Object.keys(diff).length) out.push({ entity: 'event', id: override.id, fields: diff });
      return out;
    }
    const id = uuid();
    const base = Object.fromEntries(COPY.map((k) => [k, master[k] ?? null]));
    out.push({ entity: 'event', id, base: { id, deleted: false }, fields: { ...base, tz: master.tz || S.tz, ...one, repeat: null, repeat_until: null,
      exdates: [], series_id: master.id, occurrence_start: occ, created_by: S.user?.id ?? null } });
    return out;
  }
  if (scope === 'all') {
    const f = { ...fields };
    if (sameKind && 'start' in f) Object.assign(f, movedAs(master.start, x, f.start, f.end, !!master.all_day));
    const diff = diffOf(master, f);
    if (override) {
      // Its own changes go into the series; the series then has this occurrence again.
      out.push(del(override.id));
    }
    if (Object.keys(diff).length) out.push({ entity: 'event', id: master.id, fields: diff });
    return out;
  }
  // This and following: the series ends the day before; a new series starts at this occurrence.
  const f = { ...fields };
  if ('start' in f && sameKind) Object.assign(f, movedAs(occ, x, f.start, f.end, !!master.all_day));
  else if (!('start' in f)) Object.assign(f, override ? { start: occ, end: occ } : { start: isoUtc(x.start), end: isoUtc(x.end) });
  const until = 'repeat_until' in f ? f.repeat_until : master.repeat_until;
  if (until && until < occDate) return 'The repeat ends before this event.';
  const id = uuid();
  const base = Object.fromEntries(COPY.map((k) => [k, master[k] ?? null]));
  out.push({ entity: 'event', id: master.id, fields: { repeat_until: addDays(occDate, -1) } });
  out.push({ entity: 'event', id, base: { id, deleted: false }, fields: { ...base, tz: master.tz || S.tz, repeat: master.repeat, ...f,
    repeat_until: until || null, exdates: (master.exdates || []).filter((d) => d > occDate), created_by: S.user?.id ?? null } });
  for (const o of overridesOf(master, occDate)) out.push(del(o.id));
  return out;
}

/** Changes that delete instance `x` of `ev` (for a series: this one, this and the following, or all). */
function planDelete(ev, x, scope) {
  if (!inSeries(ev)) return [del(ev.id)];
  if (remoteSeries(ev)) return [{ entity: 'event', id: ev.id, fields: { deleted: true, scope: scope || 'one' } }];
  const { master, occDate, override } = seriesPlace(ev, x);
  if (scope === 'following' && occDate <= firstDate(master)) scope = 'all';
  if (scope === 'one') {
    const ex = master.exdates || [];
    return [...(ex.includes(occDate) ? [] : [{ entity: 'event', id: master.id, fields: { exdates: [...ex, occDate] } }]), ...(override ? [del(override.id)] : [])];
  }
  if (scope === 'following') return [{ entity: 'event', id: master.id, fields: { repeat_until: addDays(occDate, -1) } }, ...overridesOf(master, occDate).map((o) => del(o.id))];
  return [del(master.id), ...overridesOf(master).map((o) => del(o.id))];
}

// ---------- delete ----------
async function deleteEvent(ev, scope, x) {
  closeSheet('#dlg-event');
  closeSheet('#dlg-edit');
  const changes = planDelete(ev, x, scope);
  await commitWithUndo(changes, scope === 'all' ? 'All events deleted' : scope === 'following' ? 'Events deleted' : 'Event deleted');
}
function askDelete(x) {
  const ev = S.events.get(x.ev.id) || x.ev;
  if (!inSeries(ev)) { deleteEvent(ev, null, x); return; }
  askScope(x, 'delete', (scope) => deleteEvent(ev, scope, x));
}

// ---------- edit ----------
/**
 * Edit sheet. `inst`: an instance to edit; otherwise a new event at `date` (+ `min` to `endMin` minutes, or all day).
 * Saving an instance of a repeating series asks which events change.
 */
function defaultCalId() {
  const lastCal = S.cals.get(S.lastCal);  // an Outlook calendar is the default only when it was the last pick
  return (lastCal && !lastCal.deleted && (lastCal.writable !== false || outlookCal(lastCal)) ? lastCal : writableCals().find((c) => isShown(c) && c.owner === S.user?.id) || writableCals().find(isShown) || writableCals()[0])?.id || null;
}

/**
 * Calendar pills, used by the editor and quick add. `onPick(cal, event)` runs after a pick. The box has
 * `pick(id)` (press a pill from code) and arrow keys: left/right or h/l move between the pills, Enter picks.
 */
function calPicker(cals, current, onPick) {
  const box = h('div', { class: 'sc-picks', role: 'group', 'aria-label': 'Calendar' }, cals.map((c) => h('button', {
    type: 'button', class: 'sp ct', style: { '--t': colorOf(c) }, 'data-cal': c.id, 'aria-pressed': String(c.id === current),
    onclick: (e) => { box.pick(c.id); onPick(c, e); } }, h('span', { class: 'ldot' }), calLabel(c))));
  box.pick = (id) => {
    for (const b of box.children) {
      const on = b.dataset.cal === id;
      b.setAttribute('aria-pressed', String(on));
      if (on) b.scrollIntoView?.({ block: 'nearest', inline: 'nearest' });
    }
  };
  box.addEventListener('keydown', (e) => {
    const k = { ArrowLeft: -1, h: -1, ArrowRight: 1, l: 1 }[e.key];
    const at = [...box.children].indexOf(e.target);
    if (e.ctrlKey || e.metaKey || e.altKey || e.isComposing || at < 0) return;
    const to = e.key === 'Home' ? 0 : e.key === 'End' ? box.children.length - 1 : k ? Math.max(0, Math.min(box.children.length - 1, at + k)) : -1;
    if (to < 0) return;
    e.preventDefault();
    box.children[to].focus();
  });
  return box;
}

function openEdit({ inst, date, min, endMin, allDay, prefill } = {}) {
  const ev = inst ? S.events.get(inst.ev.id) || inst.ev : null;
  const nowMin = Math.ceil(dayMin(Date.now()) / 30) * 30;
  date ||= S.view === 'month' && S.date.slice(0, 7) !== today().slice(0, 7) ? S.date : today();
  const m0 = min ?? Math.min(23 * 60, date === today() ? nowMin : 9 * 60);
  const defCal = defaultCalId();
  const st = ev ? {
    title: ev.title || '', all_day: !!ev.all_day,
    sd: inst.startDate, ed: inst.all_day ? addDays(inst.endDate, -1) : inst.endDate,
    stime: inst.all_day ? '09:00' : hm(inst.start), etime: inst.all_day ? '10:00' : hm(inst.end),
    cal: ev.calendar_id, reminder: remToStr(ev.reminder), via: ev.reminder_via || '', repeat: (localMaster(ev) || ev).repeat || null, until: (localMaster(ev) || ev).repeat_until || '', location: ev.location || '', notes: ev.notes || '',
  } : {
    title: '', all_day: !!allDay, sd: date, ed: date,
    stime: `${pad(Math.floor(m0 / 60))}:${pad(m0 % 60)}`,
    etime: endMin != null ? `${pad(Math.floor(Math.min(endMin, 1439) / 60))}:${pad(Math.min(endMin, 1439) % 60)}` : `${pad(Math.min(23, Math.floor(m0 / 60) + 1))}:${pad(m0 % 60)}`,
    cal: defCal, reminder: '', via: '', repeat: null, until: '', location: '', notes: '',
  };
  if (!ev && st.etime <= st.stime) st.etime = '23:59';
  if (!ev && prefill) Object.assign(st, prefill);
  const toMin = (t) => { const [a, b] = t.split(':').map(Number); return a * 60 + b; };
  const fromMin = (m) => `${pad(Math.floor(m / 60))}:${pad(m % 60)}`;

  const d = openSheet('#dlg-edit', (b) => {
    const err = h('p', { class: 'msg warn', role: 'alert', hidden: true });
    // New event: a date/time typed in the title ("Dentist 14.jan 16:00") sets the fields and is left out of the title on save.
    const base = { all_day: st.all_day, sd: st.sd, ed: st.ed, stime: st.stime, etime: st.etime };
    let parsed = null;
    const ttlHint = h('p', { class: 'msg ed-hint', hidden: true });
    const readTitle = (text) => {
      const p = !ev && text.trim() ? planQuick(text, new Date()) : null;
      const phrase = p?.phrase || null;
      if (phrase === (parsed?.phrase || null)) { if (p) parsed = p; return; }
      parsed = phrase ? p : null;
      Object.assign(st, parsed ? { all_day: p.allDay, sd: p.sd, ed: p.ed, stime: p.stime, etime: p.etime } : base);
      sw.setAttribute('aria-checked', String(st.all_day));
      drawWhen();
      prev = { sd: st.sd, stime: st.stime };
      ttlHint.hidden = !parsed;
      if (parsed) ttlHint.textContent = `${describePlan(parsed)} (from "${phrase}")`;
    };
    const ttl = h('input', { class: 'ttl', name: 'title', value: st.title, placeholder: 'Title', autocomplete: 'off', enterkeyhint: 'done', 'aria-label': 'Title',
      oninput: (e) => { st.title = e.target.value; readTitle(st.title); } });
    const inp = (type, key, label, cls) => h('label', { class: `field${cls ? ` ${cls}` : ''}` },
      h('input', { type, name: key, value: st[key], required: true, 'aria-label': label, oninput: (e) => onWhen(key, e.target.value) }));
    const whenBox = h('div');
    const drawWhen = () => fill(whenBox,
      h('div', { class: `when${st.all_day ? ' allday' : ''}` }, h('span', { class: 'wl', text: 'Starts' }), inp('date', 'sd', 'Start date'), inp('time', 'stime', 'Start time', 'tf')),
      h('div', { class: `when${st.all_day ? ' allday' : ''}` }, h('span', { class: 'wl', text: 'Ends' }), inp('date', 'ed', 'End date'), inp('time', 'etime', 'End time', 'tf')));
    // Moving the start keeps the duration; an end before the start is pulled along.
    let prev = { sd: st.sd, stime: st.stime };
    function onWhen(key, v) {
      if (!v) return;
      if (key === 'sd') { st.ed = addDays(st.ed, diffDays(prev.sd, v)); st.sd = v; drawWhen(); }
      else if (key === 'stime') {
        const delta = toMin(v) - toMin(prev.stime);
        st.stime = v;
        if (st.sd === st.ed) { const e = Math.max(toMin(v), Math.min(1439, toMin(st.etime) + delta)); st.etime = fromMin(e); whenBox.querySelector('[name=etime]').value = st.etime; }
      } else st[key] = v;
      prev = { sd: st.sd, stime: st.stime };
    }
    drawWhen();
    const sw = h('button', { type: 'button', class: 'switch', role: 'switch', 'aria-checked': String(st.all_day), 'aria-label': 'All day',
      onclick: () => { st.all_day = !st.all_day; sw.setAttribute('aria-checked', String(st.all_day)); drawWhen(); } });

    // An event can go to every calendar it may be written to. Inside an account the server moves it (local to local,
    // Google to Google); anywhere else it is copied there and the original goes once the copy exists (see move.js).
    // A repeating event, or one with guests, only gets the native moves.
    const here = ev && S.cals.get(ev.calendar_id);
    const targets = ev ? moveTargets({ here, cals: newEventCals(), attendees: ev.attendees, repeating: inSeries(ev) }) : { cals: newEventCals(), note: null };
    const cals = targets.cals;
    const calBox = cals.length ? calPicker(cals, st.cal, (c) => { st.cal = c.id; showRepeat(); showSmtp(); }) : null;
    const moveNote = targets.note && h('p', { class: 'msg ed-hint', text: targets.note });
    const crossMove = () => !!ev && !!S.cals.get(st.cal) && !isNativeMove(here, S.cals.get(st.cal));
    // Shown while no calendar is picked (none yet, or only an Outlook one that was not the last pick).
    const calHint = h('p', { class: 'msg', text: 'A new calendar "Personal" will be created for this event.' });

    const toOutlook = () => outlookCal(S.cals.get(st.cal));
    const repBox = h('div', { class: 'sc-picks' });
    const repLbl = h('p', { class: 'ed-lbl', text: 'Repeat' });
    const viaSel = h('select', { name: 'via', 'aria-label': 'Send reminder by', onchange: (e) => { st.via = e.target.value; showSmtp(); } },
      VIA_OPTS.map(([v, t]) => h('option', { value: v, text: t, selected: v === st.via })));
    const smtpHint = h('p', { class: 'msg warn ed-hint', hidden: true, text: 'Email is not set up on this server, so this reminder will not be sent by email.' });
    let smtp = null;
    const showSmtp = async () => {
      if (MOCK || !(st.via === 'email' || st.via === 'both') || toOutlook()) { smtpHint.hidden = true; return; }
      if (smtp == null) { try { smtp = !!(await api('api/cal/reminders')).smtp; } catch { smtp = true; } }
      smtpHint.hidden = smtp || !(st.via === 'email' || st.via === 'both') || toOutlook();
    };
    showSmtp();
    // New repeating events can't be made in Google/CalDAV calendars yet.
    // An Outlook calendar has no repeat, reminder or reminder channel here; Save opens Outlook instead.
    const remRow = h('div', { class: 'ed-two' });
    const goBtn = h('button', { type: 'button', class: 'sh-go', text: 'Save', onclick: () => save() });
    const showRepeat = () => {
      const ol = toOutlook();
      repLbl.hidden = repBox.hidden = isRemote(S.cals.get(st.cal));
      remRow.hidden = ol;
      calHint.hidden = !!S.cals.get(st.cal);
      goBtn.textContent = ol ? 'Open in Outlook' : 'Save';
      if (ev) repLbl.hidden = repBox.hidden = repLbl.hidden || crossMove();  // a copy in another account does not repeat
    };
    const drawRepeat = () => {
      const r = parseRule(st.repeat);
      const pick = (label, unit) => h('button', { type: 'button', class: 'sp', 'aria-pressed': String(unit ? r?.unit === unit : !r),
        onclick: () => {
          if (!unit) st.repeat = null;
          else if (r?.unit !== unit) st.repeat = formatRule({ unit, n: 1, days: unit === 'w' ? [WEEKDAYS[weekday(st.sd)]] : null });
          drawRepeat();
        }, text: label });
      fill(repBox, pick('None', null), pick('Daily', 'd'), pick('Weekly', 'w'), pick('Monthly', 'm'), pick('Yearly', 'y'),
        r && h('label', { class: 'sp-n' }, 'Every ',
          h('input', { type: 'number', min: 1, max: 365, inputmode: 'numeric', class: 'sp-in sp-num', value: r.n, 'aria-label': 'Repeat every',
            oninput: (e) => { st.repeat = formatRule({ ...parseRule(st.repeat), n: Math.min(365, Math.max(1, Math.floor(+e.target.value) || 1)) }); } }),
          { d: 'days', w: 'weeks', m: 'months', y: 'years' }[r.unit]),
        r?.unit === 'w' && h('div', { class: 'sp-days' }, WEEKDAYS.map((wd, k) => h('button', { type: 'button', class: 'sp sp-day',
          'aria-pressed': String(!!r.days?.includes(wd)), 'aria-label': ['Monday', 'Tuesday', 'Wednesday', 'Thursday', 'Friday', 'Saturday', 'Sunday'][k],
          text: 'MTWTFSS'[k], onclick: () => {
            const set = new Set(parseRule(st.repeat).days || []);
            if (!set.delete(wd)) set.add(wd);
            st.repeat = formatRule({ ...parseRule(st.repeat), days: set.size ? WEEKDAYS.filter((x) => set.has(x)) : null });
            drawRepeat();
          } }))),
        r && h('label', { class: 'sp-n' }, 'Until ',
          h('input', { type: 'date', class: 'sp-in', value: st.until, 'aria-label': 'Repeat until', oninput: (e) => { st.until = e.target.value; } }),
          st.until ? '' : h('span', { text: '(no end)' })));
    };
    drawRepeat();
    showRepeat();

    const grow = (t) => { t.style.height = 'auto'; t.style.height = `${t.scrollHeight}px`; };
    const notesTa = h('textarea', { name: 'notes', rows: 1, placeholder: 'Notes', 'aria-label': 'Notes', oninput: (e) => { st.notes = e.target.value; grow(e.target); } }, st.notes);
    setTimeout(() => grow(notesTa), 0);
    let saving = false;
    const openInOutlook = () => {
      if (parsed && parsed.title) st.title = parsed.title;
      const bad = whenError(st);
      if (bad) { err.textContent = bad; err.hidden = false; return; }
      err.hidden = true;
      window.open(outlookUrl({ title: st.title.trim() || 'New event', allDay: st.all_day, sd: st.sd, ed: st.ed, stime: st.stime, etime: st.etime,
        location: st.location.trim(), notes: ev ? withLinks(st.notes, ev, S.cals.get(st.cal)) : st.notes }), '_blank', 'noopener');
      S.lastCal = st.cal;
      d.close();
      if (ev) askSavedInOutlook(ev.id); else toast(OUTLOOK_TOAST);  // a move: we can't see Outlook, so ask
    };
    const save = async (scope) => {
      if (saving || !d.open) return;  // a second tap or Enter while saving must not add the event again
      if (toOutlook()) { openInOutlook(); return; }  // no await before window.open: it must stay in the user's gesture
      saving = true;
      try {
        if (isRemote(S.cals.get(st.cal))) st.repeat = null;
        if (parsed && parsed.title) st.title = parsed.title;
        const f = await buildFields(ev, inst, st, scope);
        if (typeof f === 'string') { err.textContent = f; err.hidden = false; return; }
        if (f && f.ask) { askScope(inst, 'save', (sc) => save(sc), { one: f.one, following: f.following }); return; }
        d.close();
        if (f) toast(ev ? 'Saved' : 'Event added');
      } finally {
        saving = false;
      }
    };
    fill(remRow,
      h('label', { class: 'field' }, 'Reminder', h('select', { name: 'reminder', onchange: (e) => { st.reminder = e.target.value; } },
        REMINDER_OPTS.map(([v, t]) => h('option', { value: v, text: t, selected: v === st.reminder })))),
      h('label', { class: 'field' }, 'Send by', viaSel));
    fill(b,
      h('div', { class: 'ed-head' }, h('h2', { text: ev ? 'Edit event' : 'New event' }), h('span', { text: 'All day' }), sw),
      err,
      h('div', { class: 'ed' },
        h('label', { class: 'field' }, ttl),
        ttlHint,
        whenBox,
        h('p', { class: 'ed-lbl', text: 'Calendar' }), calBox, moveNote, calHint,
        repLbl, repBox,
        remRow,
        smtpHint,
        h('label', { class: 'field' }, h('input', { name: 'location', value: st.location, placeholder: 'Location', 'aria-label': 'Location', autocomplete: 'off', oninput: (e) => { st.location = e.target.value; } })),
        h('label', { class: 'field' }, notesTa),
        h('div', { class: 'ed-foot' },
          ev && h('button', { type: 'button', class: 'sh-del', onclick: () => askDelete(inst) }, icon('trash'), 'Delete'),
          h('button', { type: 'button', class: 'sh-done', text: 'Cancel', onclick: () => d.close() }),
          goBtn)));
    b.onkeydown = (e) => { if (e.key === 'Enter' && (e.ctrlKey || e.metaKey || e.target === ttl)) { e.preventDefault(); save(); } };
    showRepeat();
    if (!ev) setTimeout(() => ttl.focus(), 50);
  });
}

/** Text quick-add: one input, a live preview of what it understood, the calendar, "More" opens the full editor. */
function openQuick() {
  let cal = defaultCalId();
  let plan = null, saving = false;
  const newId = uuid();  // one event per sheet, however often Add is pressed
  openSheet('#dlg-quick', (b) => {
    const inp = h('input', { class: 'ttl', name: 'quick', placeholder: 'Dentist monday 5pm', autocomplete: 'off', enterkeyhint: 'done', 'aria-label': 'New event', 'aria-describedby': 'qa-prev' });
    const prev = h('p', { id: 'qa-prev', class: 'qa-prev', 'aria-live': 'polite' });
    const more = h('button', { type: 'button', class: 'sh-done', text: 'More' });
    const add = h('button', { type: 'button', class: 'sh-go', text: 'Add', disabled: true });
    // The calendar: pills under the preview (not shown with one choice). Up and Down in the text field pick the
    // previous / next one; Tab goes on to the pills, where the arrows or h and l move and Enter picks.
    const cals = newEventCals();
    const picks = cals.length > 1 ? calPicker(cals, cal, (c, e) => {
      cal = c.id;
      update();
      if (e.detail > 0 && LAPTOP.matches) inp.focus({ preventScroll: true });  // a click: back to typing; the phone keyboard stays closed
    }) : null;
    const update = () => {
      const text = inp.value.trim();
      plan = text ? planQuick(text, new Date()) : null;
      add.disabled = more.disabled = !plan;
      const c = S.cals.get(cal);
      add.textContent = outlookCal(c) ? 'Open in Outlook' : 'Add';
      fill(prev, plan ? [describePlan(plan), c ? ` · ${calLabel(c)}` : ' · Personal'] : 'Type a title with a day and time, like "Lunch friday 12".');
      prev.classList.toggle('none', !plan);
    };
    const step = (dir) => { const id = cycle(cals.map((c) => c.id), cal, dir); if (id) { cal = id; picks.pick(id); update(); } };
    const go = async () => {
      if (!plan || saving || !$('#dlg-quick').open) return;
      if (outlookCal(S.cals.get(cal))) {  // before any await: window.open must stay in the user's gesture
        const bad = whenError(planToState(plan, cal));
        if (bad) { fill(prev, bad); return; }
        window.open(outlookUrl({ title: plan.title.trim() || 'New event', allDay: plan.allDay, sd: plan.sd, ed: plan.ed, stime: plan.stime, etime: plan.etime }), '_blank', 'noopener');
        S.lastCal = cal;
        closeSheet('#dlg-quick');
        toast(OUTLOOK_TOAST);
        return;
      }
      saving = true;
      try {
        const st = { ...planToState(plan, cal), reminder: '', via: '', repeat: null, until: '', location: '', notes: '', newId };
        const f = await buildFields(null, null, st);
        if (typeof f === 'string') { fill(prev, f); return; }
        closeSheet('#dlg-quick');
        toast('Saved');
      } finally {
        saving = false;
      }
    };
    inp.addEventListener('input', update);
    inp.addEventListener('keydown', (e) => {
      if (e.isComposing) return;
      if (e.key === 'Enter') { e.preventDefault(); go(); }
      else if (picks && (e.key === 'ArrowDown' || e.key === 'ArrowUp') && !e.shiftKey && !e.ctrlKey && !e.metaKey && !e.altKey) { e.preventDefault(); step(e.key === 'ArrowDown' ? 1 : -1); }
    });
    more.onclick = () => { if (!plan) return; const pf = planToState(plan, cal); closeSheet('#dlg-quick'); openEdit({ prefill: pf }); };
    add.onclick = go;
    fill(b, h('div', { class: 'qa' }, h('label', { class: 'field' }, inp), prev,
      picks && h('div', { class: 'qa-cals' }, picks, h('span', { class: 'qa-keys', 'aria-hidden': 'true' }, h('kbd', { text: '↑' }), h('kbd', { text: '↓' }), ' calendar')),
      h('div', { class: 'ed-foot' }, more, add)));
    update();
    setTimeout(() => { inp.focus(); picks?.pick(cal); }, 50);
  });
}

/**
 * After "Open in Outlook" for an existing event: we can't see whether it was saved there, so ask before the
 * original goes. Keep is the default (focus, Esc, a tap outside); only "Yes" deletes it here.
 */
function askSavedInOutlook(id) {
  const ev = S.events.get(id);
  if (!ev || ev.deleted) return;
  const keep = h('button', { type: 'button', class: 'btn primary', text: 'Keep it here', onclick: () => closeSheet('#dlg-delete') });
  const d = openSheet('#dlg-delete', (b) => fill(b,
    h('h2', { text: 'Did you save it in Outlook?' }),
    h('p', { class: 'msg', text: `"${evTitle(ev)}" stays here until you say so.` }),
    h('div', { class: 'sheet-acts' },
      h('button', { type: 'button', class: 'btn danger', text: 'Yes, delete it here', onclick: () => { closeSheet('#dlg-delete'); commitWithUndo(planDelete(S.events.get(id) || ev, null, null), 'Event deleted'); } }),
      keep)));
  setTimeout(() => keep.focus(), 0);
  return d;
}

/** Copy of an event of a read-only calendar: the new-event form, filled in, for any calendar but the source. */
function copyToCalendar(x) {
  const ev = S.events.get(x.ev.id) || x.ev;
  const other = (id) => id !== ev.calendar_id;
  const def = defaultCalId();
  const cal = def && other(def) ? def : newEventCals().find((c) => other(c.id) && isShown(c) && c.writable !== false)?.id
    || newEventCals().find((c) => other(c.id))?.id || null;
  closeSheet('#dlg-event');
  openEdit({ date: x.startDate, prefill: {
    title: ev.title || '', all_day: !!x.all_day, sd: x.startDate, ed: x.all_day ? addDays(x.endDate, -1) : x.endDate,
    stime: x.all_day ? '09:00' : hm(x.start), etime: x.all_day ? '10:00' : hm(x.end),
    location: ev.location || '', notes: withLinks(ev.notes, ev, null), cal } });
}

/** Error text when the dates and times of the editor state are not a valid event, else null. */
function whenError(st) {
  if (!st.sd || !st.ed) return 'Pick a start and an end date.';
  if (st.all_day) return st.ed < st.sd ? 'The event ends before it starts.' : null;
  const [a, b] = st.stime.split(':').map(Number), [c, e] = st.etime.split(':').map(Number);
  return zoned(st.ed, c, e, 0, S.tz) < zoned(st.sd, a, b, 0, S.tz) ? 'The event ends before it starts.' : null;
}

/**
 * Turn the edit state into a commit. Returns an error text, or true once the change is shown (the write
 * goes on; a failure shows in a toast). For an instance of a repeating series without `scope` it saves
 * nothing and returns {ask, one}: ask which events change. A new event gets the id `st.newId` (made on
 * the first save), so saving the same editor twice cannot add it twice.
 */
async function buildFields(ev, inst, st, scope) {
  const bad = whenError(st);
  if (bad) return bad;
  let start, end;
  if (st.all_day) {
    start = st.sd; end = addDays(st.ed, 1);
  } else {
    const [a, b] = st.stime.split(':').map(Number), [c, e] = st.etime.split(':').map(Number);
    start = isoUtc(zoned(st.sd, a, b, 0, S.tz)); end = isoUtc(zoned(st.ed, c, e, 0, S.tz));
  }
  const changes = [];
  let calId = st.cal;
  if (!calId || !S.cals.get(calId)) {
    calId = st.cal = uuid();  // saved twice: the same new calendar
    changes.push({ entity: 'calendar', id: calId, fields: { name: 'Personal', color: PALETTE[0] },
      base: { id: calId, kind: 'local', writable: true, owner: S.user?.id, members: [S.user?.id], deleted: false, hidden: false, my_color: null } });
  }
  S.lastCal = calId;
  const fields = { title: st.title.trim() || 'New event', all_day: st.all_day, start, end, calendar_id: calId,
    location: st.location.trim(), notes: st.notes, reminder: remFromStr(st.reminder), reminder_via: st.via || null, repeat: st.repeat || null, repeat_until: st.repeat && st.until ? st.until : null };
  if (st.repeat && st.until && st.until < st.sd) return 'The repeat ends before the first event.';
  if (!ev) {
    const id = st.newId ||= uuid();
    changes.push({ entity: 'event', id, fields: { ...fields, tz: S.tz, exdates: [], created_by: S.user?.id ?? null },
      base: { id, deleted: false } });
  } else if (!isNativeMove(S.cals.get(ev.calendar_id), S.cals.get(calId))) {
    // Another account: a copy with `move_from`. The server deletes the original once the copy is at its provider.
    const target = S.cals.get(calId);
    const id = st.newId ||= uuid();
    const links = target.kind === 'local' ? { url: ev.url ?? null, meeting_url: ev.meeting_url ?? null } : {};
    changes.push({ entity: 'event', id, base: { id, deleted: false }, fields: { ...fields, ...links, notes: withLinks(st.notes, ev, target),
      repeat: null, repeat_until: null, exdates: [], tz: ev.tz || S.tz, created_by: S.user?.id ?? null, move_from: ev.id } });
  } else {
    if (!st.all_day && ev.all_day) fields.tz = S.tz;
    if (isRemote(S.cals.get(ev.calendar_id))) { delete fields.repeat; delete fields.repeat_until; }
    if (inSeries(ev) && inst && !scope) {
      if (!planEdit(ev, inst, fields, 'all').length && !planEdit(ev, inst, fields, 'one').length) return true;
      const m = localMaster(ev) || ev;
      const ruleChanged = !remoteSeries(ev) && ((fields.repeat ?? null) !== (m.repeat ?? null) || (fields.repeat_until ?? null) !== (m.repeat_until ?? null));
      const moved = remoteSeries(ev) && calId !== ev.calendar_id;  // a Google series changes calendar as a whole
      return { ask: true, one: !ruleChanged && !moved, following: !moved };
    }
    const planned = planEdit(ev, inst, fields, scope);
    if (typeof planned === 'string') return planned;
    if (!planned.length) return true;
    changes.push(...planned);
  }
  commit(changes).catch((e) => toast(`Not saved: ${e?.message || e}`, null, 8000));
  return true;
}

// ---------- calendars: sidebar, drawer, one calendar ----------
function calList() {
  const cals = liveCals();
  return h('ul', { class: 'menu' }, cals.map((c) => h('li', { class: `cal-row ct${c.hidden ? ' off' : ''}`, style: { '--t': colorOf(c) } },
    h('button', { type: 'button', class: 'cal-tog', role: 'checkbox', 'aria-checked': String(!c.hidden), 'aria-label': `Show ${c.name}`,
      onclick: () => commit([{ entity: 'cal_view', id: c.id, fields: { hidden: !c.hidden } }]) }, icon('check')),
    h('button', { type: 'button', class: 'menu-btn', onclick: () => openCal(c.id) },
      h('span', { class: 'name', text: c.name }),
      (c.members?.length || 0) > 1 && h('span', { class: 'cal-kind', title: 'Shared' }, icon('users')),
      KIND[c.kind] && h('span', { class: 'cal-kind', text: KIND[c.kind] })))),
  !cals.length && h('li', null, h('p', { class: 'ag-none', text: 'No calendars yet.' })));
}
function calsBody(b, drawer) {
  fill(b,
    !drawer && miniMonth(),
    h('h3', { class: 'sec', text: 'Calendars' }),
    calList(),
    h('button', { type: 'button', class: 'side-act', onclick: () => openCal(null) }, icon('plus'), 'New calendar'),
    h('div', { class: 'side-foot' },
      h('button', { type: 'button', class: 'side-act', onclick: openSettings }, icon('gear'), 'Settings and sources'),
      LAPTOP.matches && h('button', { type: 'button', class: 'side-act', onclick: () => keys.help() }, h('kbd', { text: '?', style: { width: '20px', 'text-align': 'center' } }), 'Keyboard shortcuts'),
      h('a', { class: 'side-act', href: '../todo/' }, icon('check'), 'Open Todo')));
}
function drawSide() {
  const side = $('#side');
  if (getComputedStyle(side).display !== 'none') calsBody(side, false);
  if ($('#dlg-cals').open) calsBody($('#dlg-cals .sheet-body'), true);
}
function miniMonth() {
  const m = S.mini || monthFirst(S.date);
  const start = weekStart(m, prefs.firstDay);
  const p = period(S.view, S.date), pEnd = addDays(p.start, p.n);
  const t0 = today();
  const box = h('div', { class: 'mini-m side-mini' },
    h('div', { class: 'mm-h' },
      h('button', { type: 'button', 'aria-label': 'Previous month', onclick: () => { S.mini = addMonths(m, -1); drawSide(); } }, icon('left')),
      h('span', { text: fmtD(m, { month: 'long', year: 'numeric' }) }),
      h('button', { type: 'button', 'aria-label': 'Next month', onclick: () => { S.mini = addMonths(m, 1); drawSide(); } }, icon('right'))),
    h('div', { class: 'mm-g' },
      Array.from({ length: 7 }, (_, i) => h('span', { text: fmtD(addDays(start, i), { weekday: 'narrow' }) })),
      Array.from({ length: 42 }, (_, i) => {
        const d = addDays(start, i);
        const cls = [d.slice(0, 7) !== m.slice(0, 7) && 'out', d >= p.start && d < pEnd && S.view !== 'month' && 'inp', d === t0 && 'today', d === S.date && 'sel'].filter(Boolean).join(' ');
        return h('button', { type: 'button', class: cls, text: String(+d.slice(8)), onclick: () => { S.mini = null; S.date = d; render(); } });
      })));
  return box;
}
function openDrawer() { openSheet('#dlg-cals', (b) => calsBody(b, true)); }

const myId = () => S.user?.id;
function setColor(c, hex) {
  if (c.kind === 'local' && c.owner === myId() && c.writable !== false) return commit([{ entity: 'calendar', id: c.id, fields: { color: hex } }]);
  return commit([{ entity: 'cal_view', id: c.id, fields: { my_color: hex } }]);
}
function openCal(id) {
  const c = id && S.cals.get(id);
  openSheet('#dlg-cal', (b) => {
    const st = { name: c?.name || '', color: c ? colorOf(c) : PALETTE[(S.cals.size + 1) % PALETTE.length] };
    const sw = h('div', { class: 'swatches' }, PALETTE.map((hex) => h('button', { type: 'button', class: 'swatch ct', style: { '--t': hex }, 'aria-label': hex, 'aria-pressed': String(hex === st.color),
      onclick: async (e) => {
        st.color = hex;
        for (const x of sw.children) x.setAttribute('aria-pressed', String(x === e.currentTarget));
        if (c) await setColor(c, hex);
      } }, icon('check'))));
    const name = h('input', { name: 'name', value: st.name, autocomplete: 'off', placeholder: 'Name', oninput: (e) => { st.name = e.target.value; } });
    if (!c) {
      const create = async (e) => {
        e?.preventDefault();
        const n = st.name.trim();
        if (!n) { name.focus(); return; }
        const nid = uuid();
        await commit([{ entity: 'calendar', id: nid, fields: { name: n, color: st.color },
          base: { id: nid, kind: 'local', writable: true, owner: myId(), members: [myId()], deleted: false, hidden: false, my_color: null } }]);
        $('#dlg-cal').close();
      };
      fill(b, h('h2', { text: 'New calendar' }), h('form', { onsubmit: create }, h('label', { class: 'field' }, 'Name', name),
        h('p', { class: 'ed-lbl', text: 'Colour' }), sw, h('div', { class: 'row-btns' }, h('button', { type: 'submit', class: 'btn primary big', style: { flex: 1 }, text: 'Create' }))));
      setTimeout(() => name.focus(), 50);
      return;
    }
    const own = c.owner === myId();
    const members = c.members?.length || 1;
    const rename = c.kind === 'local' && c.writable !== false && h('label', { class: 'field' }, 'Name', h('input', { name: 'name', value: c.name, autocomplete: 'off',
      onchange: (e) => { const n = e.target.value.trim(); if (n && n !== c.name) commit([{ entity: 'calendar', id: c.id, fields: { name: n } }]); } }));
    fill(b, h('div', { class: 'tidy' },
      h('h2', { text: c.name }),
      KIND[c.kind] && h('p', { class: 'msg', text: `Synced from ${KIND[c.kind]}, read-only.${outlookCal(c) ? ' New events open in Outlook on the web.' : ''}${own ? ' Remove or rename it under Settings > Sources.' : ''}` }),
      rename,
      h('h3', { class: 'sec', text: c.my_color && c.kind !== 'local' ? 'Colour (only for you)' : 'Colour' }), sw,
      h('h3', { class: 'sec', text: 'People' }),
      h('ul', { class: 'menu' },
        h('li', null, h('button', { type: 'button', class: 'menu-btn', onclick: () => openShare(c.id) }, icon('users'),
          h('span', { class: 'name', text: members > 1 ? `Shared with ${plural(members - 1, 'person', 'people')}` : 'Share' }), icon('right'))),
        h('li', null, h('button', { type: 'button', class: 'menu-btn', onclick: async () => { await commit([{ entity: 'cal_view', id: c.id, fields: { hidden: !c.hidden } }]); openCal(c.id); } },
          icon(c.hidden ? 'cal' : 'check'), h('span', { class: 'name', text: c.hidden ? 'Show in views' : 'Hide from views' }))),
        h('li', null, h('button', { type: 'button', class: 'menu-btn', onclick: async () => { await commit([{ entity: 'cal_view', id: c.id, fields: { muted: !c.muted } }]); openCal(c.id); } },
          icon('bell'), h('span', { class: 'name', text: c.muted ? 'Unmute reminders' : 'Mute reminders' })))),
      h('h3', { class: 'sec', text: 'Remove' }),
      h('ul', { class: 'menu' },
        (members > 1 || !own) && h('li', null, h('button', { type: 'button', class: 'menu-btn danger', onclick: () => leaveCal(c) }, icon('logout'), h('span', { class: 'name', text: 'Leave calendar' }))),
        own && c.kind === 'local' && h('li', null, h('button', { type: 'button', class: 'menu-btn danger', onclick: () => deleteCal(c) }, icon('trash'), h('span', { class: 'name', text: 'Delete calendar' })))),
      h('p', { class: 'msg warn', id: 'cal-msg', hidden: true })));
  });
}
async function deleteCal(c) {
  const n = [...S.events.values()].filter((e) => e.calendar_id === c.id && !e.deleted).length;
  if (!confirm(`Delete "${c.name}"${n ? ` and its ${plural(n, 'event', 'events')}` : ''} for everyone?`)) return;
  $('#dlg-cal').close();
  await commit([{ entity: 'calendar', id: c.id, fields: { deleted: true } }]);
  toast('Calendar deleted', { label: 'Undo', run: () => commit([{ entity: 'calendar', id: c.id, fields: { deleted: false } }]) });
}
async function leaveCal(c) {
  if (!confirm(`Leave "${c.name}"? It disappears from your devices.`)) return;
  const m = $('#cal-msg');
  try {
    await api(`api/cal/calendars/${c.id}/members/${myId()}`, { method: 'DELETE' });
  } catch (err) {
    if (m) { m.textContent = err.message === 'offline' ? OFFLINE_MSG : err.message; m.hidden = false; }
    return;
  }
  await tx(['calendars', 'events'], 'readwrite', async (s) => {
    s.calendars.delete(c.id);
    for (const k of await req(s.events.index('calendar_id').getAllKeys(c.id))) s.events.delete(k);
  });
  $('#dlg-cal').close();
  await refresh();
  toast(`Left "${clip(c.name)}"`);
}

// ---------- reminders ----------
const REMINDER_OPTS = [['', 'Default'], ['none', 'None'], ['0', 'At start'], ['5', '5 min before'], ['10', '10 min before'],
  ['15', '15 min before'], ['30', '30 min before'], ['60', '1 hour before'], ['1440', '1 day before']];
const remToStr = (r) => (r == null ? '' : r < 0 ? 'none' : String(r));
const remFromStr = (v) => (v === '' ? null : v === 'none' ? -1 : +v);
const VIA_OPTS = [['', 'Default'], ['push', 'Push'], ['email', 'Email'], ['both', 'Push + email']];
const VIA_TEXT = { push: 'push', email: 'email', both: 'push + email' };
const remText = (r, allDay, via) => [remLead(r, allDay), r !== -1 && VIA_TEXT[via]].filter(Boolean).join(' · ');
const remLead = (r, allDay) => (r == null ? 'Default reminder' : r < 0 ? 'No reminder'
  : r === 0 ? (allDay ? 'On the day' : 'At start')
    : r % 1440 === 0 ? `${plural(r / 1440, 'day', 'days')} before` : r % 60 === 0 ? `${plural(r / 60, 'hour', 'hours')} before` : `${r} min before`);

// Same subscribe flow and endpoint as the todo app (web/todo/app.js): one push system on the server.
const pushSupported = () => 'serviceWorker' in navigator && 'PushManager' in window && 'Notification' in window;
const b64ToBytes = (b64) => Uint8Array.from(atob(b64.replace(/-/g, '+').replace(/_/g, '/').padEnd(Math.ceil(b64.length / 4) * 4, '=')), (c) => c.charCodeAt(0));
/** 'on' | 'off' | 'denied' | 'unsupported' */
async function pushState() {
  if (!pushSupported()) return 'unsupported';
  if (Notification.permission === 'denied') return 'denied';
  if (Notification.permission !== 'granted') return 'off';
  const sub = await (await navigator.serviceWorker.ready).pushManager.getSubscription();
  return sub ? 'on' : 'off';
}
async function enablePush() {
  if (!pushSupported()) return 'unsupported';
  if (Notification.permission === 'default') await Notification.requestPermission();
  if (Notification.permission !== 'granted') return pushState();
  const reg = await navigator.serviceWorker.ready;
  let sub = await reg.pushManager.getSubscription();
  if (!sub) {
    const { key } = await api('api/push/key');
    sub = await reg.pushManager.subscribe({ userVisibleOnly: true, applicationServerKey: b64ToBytes(key) });
  }
  await api('api/push/subscribe', { method: 'POST', body: { ...sub.toJSON(), app: 'calendar' } });
  return 'on';
}

async function drawReminders(box) {
  fill(box, h('p', { class: 'ro-note', text: navigator.onLine ? 'Loading…' : OFFLINE_MSG }));
  let cfg, state;
  try { [cfg, state] = await Promise.all([api('api/cal/reminders'), pushState()]); }
  catch (err) { fill(box, h('p', { class: 'msg warn', text: errText(err) })); return; }
  const save = async (ch) => {
    try { cfg = await api('api/cal/reminders', { method: 'PUT', body: ch }); } catch (err) { toast(errText(err)); }
    return drawReminders(box);
  };
  const dev = { on: 'On', off: 'Off', denied: 'Blocked in browser settings', unsupported: 'Not supported here' }[state];
  const lead = h('select', { class: 'pref', 'aria-label': 'Default reminder', onchange: (e) => save({ lead_min: +e.target.value }) },
    [0, 5, 10, 15, 30, 60, 120, 1440].map((m) => h('option', { value: m, selected: m === cfg.lead_min, text: m === 0 ? 'At start' : `${remText(m)}` })));
  const hhmm = `${pad(Math.floor(cfg.all_day_min / 60))}:${pad(cfg.all_day_min % 60)}`;
  const adt = h('input', { type: 'time', class: 'pref', value: hhmm, 'aria-label': 'All-day reminder time', required: true,
    onchange: (e) => { const [a, b] = e.target.value.split(':').map(Number); if (!Number.isNaN(a)) save({ all_day_min: a * 60 + b }); } });
  const en = h('button', { type: 'button', class: 'switch', role: 'switch', 'aria-checked': String(cfg.enabled), 'aria-label': 'Reminders',
    onclick: () => save({ enabled: !cfg.enabled }) });
  const chan = (key, label, ok) => h('button', { type: 'button', class: 'switch', role: 'switch', 'aria-label': label,
    'aria-checked': String(ok && cfg[key]), disabled: !ok, onclick: () => save({ [key]: !cfg[key] }) });
  fill(box,
    h('div', { class: 'stat' }, h('span', { text: 'Notifications on this device' }), h('span', { text: dev })),
    state === 'off' && h('button', { type: 'button', class: 'link-btn', text: 'Turn on notifications',
      onclick: async (e) => { const b = e.currentTarget; if (b.disabled) return; b.disabled = true; b.textContent = 'Enabling…'; try { await enablePush(); } catch (err) { toast(errText(err)); } drawReminders(box); } }),
    h('div', { class: 'stat' }, h('span', { text: 'Reminders' }), en),
    h('div', { class: 'stat' }, h('span', { text: 'Send by push' }), chan('push', 'Send by push', true)),
    h('div', { class: 'stat' }, h('span', { text: 'Send by email' }), chan('email', 'Send by email', cfg.smtp)),
    !cfg.smtp && h('p', { class: 'hint-txt', text: 'Email is not set up on this server.' }),
    h('div', { class: 'stat' }, h('span', { text: 'Default reminder' }), lead),
    h('div', { class: 'stat' }, h('span', { text: 'All-day events at' }), adt),
    h('button', { type: 'button', class: 'link-btn', text: 'Send test', disabled: !(cfg.push && state === 'on') && !(cfg.email && cfg.smtp),
      onclick: async (e) => {
        const b = e.currentTarget; // currentTarget is null once the handler awaits
        b.disabled = true;
        try { const r = await api('api/cal/reminders/test', { method: 'POST', body: {} }); toast(r.devices || r.email ? 'Test sent' : 'No device is subscribed'); }
        catch (err) { toast(errText(err)); }
        b.disabled = false;
      } }),
    h('p', { class: 'hint-txt', text: 'Reminders you set on an event, and the muted calendars, apply to your account. They are not sent to Google or CalDAV.' }));
}

// ---------- online-only API ----------
async function api(path, { method = 'GET', body } = {}) {
  let r;
  try {
    r = await fetch(apiUrl(path), { method, body: body && JSON.stringify(body),
      headers: { authorization: `Bearer ${S.token}`, 'content-type': 'application/json' } });
  } catch {
    throw new Error('offline');
  }
  if (r.status === 401) { authLost(); throw new Error('Please log in again.'); }
  const data = await r.json().catch(() => ({}));
  if (!r.ok) throw new Error(typeof data.detail === 'string' ? data.detail : `Server error (HTTP ${r.status})`);
  return data;
}
const OFFLINE_MSG = "You're offline. This needs a connection; try again when you're back online.";
const errText = (err) => (err.message === 'offline' ? OFFLINE_MSG : err.message);

async function openShare(calId) {
  const c = S.cals.get(calId);
  if (!c) return;
  const draw = (b, users, msg) => {
    const byId = new Map((users || S.users).map((u) => [u.id, u]));
    const members = c.members || [];
    const others = (users || []).filter((u) => !members.includes(u.id));
    const sel = h('select', { name: 'user' }, [h('option', { value: '', text: others.length ? 'Choose…' : 'No one to choose' }),
      ...others.map((u) => h('option', { value: u.id, text: u.display_name || u.username }))]);
    // From the public address the list only has people already sharing with you, so a name can be typed too.
    const typed = h('input', { name: 'typed', autocomplete: 'off', autocapitalize: 'none', placeholder: 'or type a username' });
    const form = h('form', null, h('label', { class: 'field' }, 'Add a person', sel), h('label', { class: 'field' }, typed),
      h('button', { type: 'submit', class: 'btn primary big', style: { width: '100%' } }, icon('users'), 'Share'));
    form.addEventListener('submit', async (e) => {
      e.preventDefault();
      const body = typed.value.trim() ? { username: typed.value.trim() } : sel.value ? { user_id: +sel.value } : null;
      if (!body) return;
      try { await updateMembers(c, await api(`api/cal/calendars/${c.id}/members`, { method: 'POST', body })); openShare(calId); }
      catch (err) { draw(b, users, errText(err)); }
    });
    fill(b, h('h2', { text: `Share "${c.name}"` }),
      msg && h('p', { class: 'msg warn', role: 'alert', text: msg }),
      h('ul', { class: 'menu' }, members.map((uid) => {
        const u = byId.get(uid);
        const me = uid === myId();
        return h('li', null, h('div', { class: 'menu-btn' },
          h('span', { class: 'avatar', text: initials(u) }),
          h('span', { class: 'name', text: `${u?.display_name || u?.username || `User ${uid}`}${me ? ' (you)' : ''}` }),
          !me && users && h('button', { type: 'button', class: 'link-btn', text: 'Remove', onclick: async () => {
            try { await updateMembers(c, await api(`api/cal/calendars/${c.id}/members/${uid}`, { method: 'DELETE' })); openShare(calId); }
            catch (err) { draw(b, users, errText(err)); }
          } })));
      })),
      users && [h('h3', { text: 'Invite' }), form]);
  };
  const d = openSheet('#dlg-share', (b) => draw(b, null, navigator.onLine ? 'Loading…' : OFFLINE_MSG));
  if (!navigator.onLine) return;
  try {
    const users = await api('api/users');
    if (d.open) draw(d.querySelector('.sheet-body'), users, null);
  } catch (err) {
    if (d.open) draw(d.querySelector('.sheet-body'), null, errText(err));
  }
}
async function updateMembers(c, cal) {
  await tx(['calendars'], 'readwrite', async (s) => {
    const cur = await req(s.calendars.get(c.id));
    if (cur) s.calendars.put({ ...cur, members: cal.members });
  });
  c.members = cal.members;
  render();
  if ($('#dlg-cal').open) openCal(c.id);
}

// ---------- settings ----------
function ago(t) {
  if (!t) return 'never';
  const s = Math.round((Date.now() - t) / 1000);
  if (s < 10) return 'just now';
  if (s < 60) return `${s} s ago`;
  if (s < 3600) return `${Math.round(s / 60)} min ago`;
  return new Date(t).toLocaleString();
}
function drawSyncStat() {
  const el = $('#sync-stat');
  if (!el) return;
  fill(el, h('span', { text: S.sync.error ? `Not synced: ${S.sync.error}` : S.pending.size ? `${plural(S.pending.size, 'change', 'changes')} waiting` : `Synced ${ago(S.sync.last)}` }),
    h('button', { type: 'button', class: 'link-btn', text: 'Sync now', onclick: () => runSync() }));
}
/** On/Off segmented control for one per-device pref (same look as the todo app's Settings). */
const onOff = [[true, 'On'], [false, 'Off']];
const prefSeg = (key, label, opts) => {
  const seg = h('div', { class: 'seg', role: 'group', 'aria-label': label, 'data-pref': key },
    opts.map(([v, t]) => h('button', { type: 'button', 'data-v': String(v), 'aria-pressed': String(prefs[key] === v), text: t,
      onclick: () => { setPref(key, v); for (const b of seg.children) b.setAttribute('aria-pressed', String(b.dataset.v === String(v))); } })));
  return h('div', { class: 'set' }, h('h3', { text: label }), seg);
};
const updateSection = setupUpdate('cal', h, icon);
/** Summary texts for the main Settings list; the async ones are kept from the last fetch. */
const setSum = { accounts: '', reminders: '', app: '' };
const setSumEl = (key) => $(`#dlg-settings [data-sum="${key}"]`);
const putSum = (key, text) => { setSum[key] = text; const el = setSumEl(key); if (el) el.textContent = text; };
const srcSummary = (srcs) => {
  const bad = srcs.filter((x) => x.status !== 'ok').length;
  return !srcs.length ? 'None' : bad ? plural(bad, 'error', 'errors') : `${srcs.length} connected`;
};
const prefSummary = {
  view: () => [{ 0: 'Monday', 6: 'Sunday', 5: 'Saturday' }[prefs.firstDay], prefs.weekNums && 'Week numbers', prefs.hideWeekends && 'No weekends'].filter(Boolean).join(' · '),
  onehand: () => [prefs.bottomBar && 'Bottom bar', prefs.fabLeft && '+ on left'].filter(Boolean).join(' · ') || 'Off',
};
async function refreshSummaries() {
  api('api/cal/sources').then((srcs) => putSum('accounts', srcSummary(srcs))).catch(() => {});
  if (!MOCK) api('api/cal/reminders').then((cfg) => putSum('reminders', cfg.enabled
    ? ['On', [cfg.push && 'Push', cfg.email && cfg.smtp && 'Email'].filter(Boolean).join(' + ')].filter(Boolean).join(' · ') : 'Off')).catch(() => {});
  try {
    const k = (await caches.keys()).find((n) => n.startsWith('cal-shell-v'));
    if (k) putSum('app', k.slice('cal-shell-v'.length));
  } catch { /* no caches API */ }
}
function openSettings(start) {
  closeSheet('#dlg-cals');
  const oauthErr = new URLSearchParams(location.search).get('oauth_error');
  const d = $('#dlg-settings');
  const sel = (key, opts) => h('select', { class: 'pref', name: key, onchange: (e) => {
    prefs[key] = key === 'firstDay' ? +e.target.value : e.target.value; savePrefs(); render();
  } }, opts.map(([v, t]) => h('option', { value: v, text: t, selected: String(prefs[key]) === String(v) })));
  const sw = (key, label) => {
    const b = h('button', { type: 'button', class: 'switch', role: 'switch', 'aria-checked': String(prefs[key]), 'aria-label': label,
      onclick: () => { prefs[key] = !prefs[key]; b.setAttribute('aria-checked', String(prefs[key])); savePrefs(); render(); } });
    return b;
  };
  const PAGES = {
    accounts: { title: 'Accounts', icon: 'link', body: () => { const box = h('div', { id: 'src-box' }); drawSources(box); return box; } },
    reminders: { title: 'Reminders', icon: 'bell', hidden: MOCK, body: () => { const box = h('div', { id: 'rem-box' }); drawReminders(box); return box; } },
    view: { title: 'View', icon: 'cal', body: () => h('div', null,
      h('div', { class: 'stat' }, h('span', { text: 'First day of week' }), sel('firstDay', [[0, 'Monday'], [6, 'Sunday'], [5, 'Saturday']])),
      h('div', { class: 'stat' }, h('span', { text: 'Start in' }), sel('defaultView', [['auto', 'Agenda on phones, else Week'], ...Object.entries(VIEWS)])),
      h('div', { class: 'stat' }, h('span', { text: 'Week numbers' }), sw('weekNums', 'Week numbers')),
      h('div', { class: 'stat' }, h('span', { text: 'Hide weekends' }), sw('hideWeekends', 'Hide weekends'))) },
    onehand: { title: 'One hand', icon: 'phone', body: () => h('div', { class: 'tgroup' },
      prefSeg('bottomBar', 'Controls at the bottom', onOff),
      prefSeg('fabLeft', '+ button on the left', onOff),
      h('p', { class: 'hint-txt', text: 'On phones: the bar and view switch move to the bottom, within thumb reach. Saved on this device only.' })) },
    devices: { title: 'Devices', icon: 'phone', body: () => devicesPage({ h, fill, api, toast }) },
    app: { title: 'App', icon: 'sync', body: () => h('div', null, ...updateSection('hint-txt')) },
  };
  const mainPage = () => h('div', { class: 'tidy' },
    h('h2', { text: 'Settings' }),
    h('div', { class: 'me' }, h('span', { class: 'avatar', text: initials(S.user) }),
      h('div', null, h('b', { text: S.user?.display_name || S.user?.username || '' }), h('small', { text: S.user?.username || '' }))),
    h('div', { class: 'stat', id: 'sync-stat' }),
    oauthErr && h('p', { class: 'msg warn', role: 'alert', text: `Connecting failed: ${oauthErr}` }),
    h('ul', { class: 'menu set-list' }, Object.entries(PAGES).filter(([, pg]) => !pg.hidden).map(([key, pg]) =>
      h('li', null, h('button', { type: 'button', class: 'menu-btn', 'data-page': key, onclick: () => go(key) },
        icon(pg.icon), h('span', { class: 'name', text: pg.title }),
        h('span', { class: 'sum', 'data-sum': key, text: setSum[key] ?? prefSummary[key]?.() ?? '' }), icon('right', 'go'))))),
    h('ul', { class: 'menu set-acts' },
      h('li', null, h('a', { class: 'menu-btn', href: '../todo/' }, icon('check'), h('span', { class: 'name', text: 'Open Todo' }))),
      S.user?.is_admin && h('li', null, h('a', { class: 'menu-btn', 'data-act': 'admin', href: '/admin/' }, icon('users'), h('span', { class: 'name', text: 'Open Admin' }))),
      h('li', null, h('button', { type: 'button', class: 'menu-btn danger', onclick: logout }, icon('logout'), h('span', { class: 'name', text: 'Log out' })))),
    MOCK && h('p', { class: 'ro-note', text: 'Mock data' }));
  const subPage = (key) => h('div', { class: 'tidy' },
    h('button', { type: 'button', class: 'link-btn back', 'data-act': 'settings-back', onclick: () => back() }, icon('left'), 'Settings'),
    h('h2', { text: PAGES[key].title }),
    PAGES[key].body());
  const showMain = () => {
    d._sub = null; d._extra = 0;
    fill(d.querySelector('.sheet-body'), mainPage());
    d.querySelector('.sheet-body').scrollTop = 0;
    drawSyncStat();
    for (const k of Object.keys(prefSummary)) putSum2(k);
    refreshSummaries();
  };
  const putSum2 = (k) => { const el = setSumEl(k); if (el) el.textContent = prefSummary[k](); };
  // One extra history entry per subpage, so the phone back gesture returns to the list instead of closing the sheet.
  function go(key) {
    fill(d.querySelector('.sheet-body'), subPage(key));
    d.querySelector('.sheet-body').scrollTop = 0;
    if (d._extra) return;
    try { history.pushState({ layer: 1 }, '', location.href); d._extra = 1; } catch { /* no history entry */ }
    d._sub = showMain;
  }
  function back() { if (d._extra) history.back(); else showMain(); }
  if (!d._cancelSet) {
    d._cancelSet = true;
    d.addEventListener('cancel', (e) => { if (d._sub) { e.preventDefault(); d._back(); } });
  }
  d._back = back;
  d._sub = null; d._extra = d._extra || 0;
  openSheet('#dlg-settings', () => {});
  showMain();
  const first = typeof start === 'string' ? start : oauthErr ? 'accounts' : '';
  if (PAGES[first]) go(first);
}

async function drawSources(box) {
  fill(box, h('p', { class: 'ro-note', text: navigator.onLine ? 'Loading…' : OFFLINE_MSG }));
  let srcs, cfg;
  try {
    [srcs, cfg] = await Promise.all([api('api/cal/sources'), api('api/cal/config').catch(() => ({}))]);
  } catch (err) { fill(box, h('p', { class: 'msg warn', text: errText(err) })); return; }
  putSum('accounts', srcSummary(srcs));
  const redraw = () => drawSources(box);
  const act = (fn) => async (e) => {
    const btn = e.currentTarget;
    btn.disabled = true;
    try { await fn(); await redraw(); runSync(); }
    catch (err) { btn.disabled = false; toast(errText(err)); }
  };
  const STATUS = { ok: 'OK', error: 'Error', reauth: 'Sign in again' };
  fill(box,
    srcs.map((s) => h('div', { class: 'src' },
      h('div', { class: 'src-h' }, h('span', { text: s.label || KIND[s.kind] }), h('i', { class: `src-st ${s.status}`, text: STATUS[s.status] || s.status })),
      h('p', { class: 'src-sub', text: `${KIND[s.kind]} · synced ${ago(s.last_sync ? s.last_sync * (s.last_sync < 1e12 ? 1000 : 1) : 0)}` }),
      s.error && h('p', { class: 'src-err', text: s.error }),
      s.kind === 'ics' && h('div', { class: 'src-new' }, h('span', { class: 'src-new-l', id: `new-${s.id}`, text: 'New events' }),
        h('div', { class: 'sc-picks', role: 'group', 'aria-labelledby': `new-${s.id}` }, NEW_EVENTS.map(([v, t]) => h('button', { type: 'button', class: 'sp',
          'aria-pressed': String((s.create_in || null) === v), onclick: act(() => api(`api/cal/sources/${s.id}`, { method: 'PATCH', body: { create_in: v } })) }, t)))),
      s.calendars?.length > 0 && h('div', { class: 'sc-picks' }, s.calendars.map((rc) => h('button', { type: 'button', class: 'sp ct', style: { '--t': rc.color || '#64748b' },
        'aria-pressed': String(!!rc.selected), onclick: act(() => api(`api/cal/sources/${s.id}/calendars`, { method: 'PUT',
          body: { selected: s.calendars.filter((x) => (x === rc ? !x.selected : x.selected)).map((x) => x.remote_id) } })) },
      h('span', { class: 'ldot' }), rc.name))),
      h('div', { class: 'src-acts' },
        s.status === 'reauth' && h('button', { type: 'button', class: 'link-btn', text: 'Sign in again', onclick: () => oauth(s.kind) }),
        s.status !== 'reauth' && s.reconnect_to_edit && h('button', { type: 'button', class: 'link-btn', text: 'Reconnect to allow editing', onclick: () => oauth(s.kind) }),
        h('button', { type: 'button', class: 'link-btn', text: 'Refresh', onclick: act(() => api(`api/cal/sources/${s.id}/refresh`, { method: 'POST' })) }),
        h('button', { type: 'button', class: 'link-btn', text: 'Remove', onclick: act(async () => {
          if (!confirm(`Remove "${s.label}" and its calendars from everyone's view?`)) throw new Error('Not removed.');
          await api(`api/cal/sources/${s.id}`, { method: 'DELETE' });
        }) })))),
    !srcs.length && h('p', { class: 'ro-note', text: 'No sources yet. Connect an account or add a feed to see its events here.' }),
    h('div', { class: 'add-src' },
      cfg.google && h('button', { type: 'button', class: 'btn', text: 'Google', onclick: () => oauth('google') }),
      cfg.outlook && h('button', { type: 'button', class: 'btn', text: 'Outlook', onclick: () => oauth('outlook') }),
      h('button', { type: 'button', class: 'btn', text: 'ICS link', onclick: () => addSource('ics', redraw) }),
      h('button', { type: 'button', class: 'btn', text: 'CalDAV', onclick: () => addSource('caldav', redraw) })));
}
async function oauth(kind) {
  try { const { url } = await api(`api/cal/oauth/${kind}/start`); location.assign(url); }
  catch (err) { toast(errText(err)); }
}
function addSource(kind, done) {
  openSheet('#dlg-src', (b) => {
    const msg = h('p', { class: 'msg warn', role: 'alert', hidden: true });
    const field = (label, name, type = 'text', more = {}) => h('label', { class: 'field' }, label, h('input', { name, type, required: true, autocomplete: 'off', autocapitalize: 'none', ...more }));
    let createIn = null;
    const newPicks = h('div', { class: 'sc-picks', role: 'group', 'aria-labelledby': 'new-add' }, NEW_EVENTS.map(([v, t]) => h('button', { type: 'button', class: 'sp',
      'aria-pressed': String(v === createIn), onclick: () => { createIn = v; for (const x of newPicks.children) x.setAttribute('aria-pressed', String(x.textContent === t)); } }, t)));
    const form = h('form', null, msg,
      kind === 'ics'
        ? [field('Name', 'name', 'text', { autocapitalize: 'sentences', placeholder: 'Holidays' }), field('Link (https or webcal)', 'url', 'url', { placeholder: 'https://…/calendar.ics' }),
          h('div', { class: 'src-new' }, h('span', { class: 'src-new-l', id: 'new-add', text: 'New events' }), newPicks)]
        : [field('Server', 'server', 'url', { placeholder: 'https://dav.example.com' }), field('Username', 'username'), field('Password', 'password', 'password', { autocomplete: 'off' })],
      h('button', { type: 'submit', class: 'btn primary big', style: { width: '100%' }, text: 'Add' }));
    form.addEventListener('submit', async (e) => {
      e.preventDefault();
      const btn = form.querySelector('[type=submit]');
      const v = Object.fromEntries(new FormData(form));
      btn.disabled = true;
      try {
        await api('api/cal/sources', { method: 'POST', body: { kind, ...v, ...(kind === 'ics' && createIn ? { create_in: createIn } : {}) } });
        $('#dlg-src').close();
        done();
        runSync();
      } catch (err) { msg.textContent = errText(err); msg.hidden = false; btn.disabled = false; }
    });
    fill(b, h('h2', { text: kind === 'ics' ? 'Add an ICS link' : 'Add a CalDAV account' }), form);
  });
}

// ---------- login ----------
async function wipe() {
  await tx(['kv', 'calendars', 'events', 'outbox'], 'readwrite', (s) => {
    for (const n of ['kv', 'calendars', 'events', 'outbox']) s[n].clear();
  }, true);
  await loadState();
}
async function logout() {
  if (S.pending.size && !confirm(`${plural(S.pending.size, 'change has', 'changes have')} not reached the server yet and will be lost. Log out anyway?`)) return;
  for (const d of document.querySelectorAll('dialog[open]')) d.close();
  fetch(apiUrl('api/logout'), { method: 'POST', headers: { authorization: `Bearer ${S.token}` } }).catch(() => {});
  await clearAllApps();
  await wipe();
  S.token = null;
  showLogin('');
}
function showLogin(msg) {
  for (const d of document.querySelectorAll('dialog[open]')) d.close();
  $('#app').hidden = true;
  $('#login').hidden = false;
  $('#login-error').textContent = msg || '';
  const f = $('#login-form');
  if (S.user && !f.username.value) f.username.value = S.user.username;
  (f.username.value ? f.password : f.username).focus();
}
function showApp() {
  $('#login').hidden = true;
  $('#app').hidden = false;
}
async function authLost() {
  // A todo token that the server refused is not imported again.
  if (S.fromTodo && S.token) await tx(['kv'], 'readwrite', (s) => { s.kv.put(S.token, 'todo_token_bad'); });
  S.token = null;
  showLogin('Your session ended. Log in again; unsynced changes are kept.');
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
      r = await fetch(apiUrl('api/login'), { method: 'POST', headers: { 'content-type': 'application/json' },
        body: JSON.stringify({ username: f.username.value.trim(), password: f.password.value,
          device: `cal-${navigator.userAgentData?.platform || 'web'}`.toLowerCase().slice(0, 40) }) });
    } catch {
      err.textContent = "Can't reach the server. Check your connection.";
      return;
    }
    let data = await r.json().catch(() => ({}));
    if (r.status === 202) {
      // Public address: an admin has to approve this device first.
      data = await awaitApproval(apiUrl, data, { form: f, panel: $('#waiting'), cancel: $('#wait-cancel'), code: $('#wait-code') });
      if (data.status === 'cancelled') return;
      if (data.status !== 'approved') { err.textContent = declined(data.status); return; }
    } else if (!r.ok) { err.textContent = r.status === 401 ? 'Wrong username or password.' : data.detail || `Error ${r.status}`; return; }
    if (S.user && S.user.id !== data.user.id) await wipe();
    await tx(['kv'], 'readwrite', (s) => { s.kv.put(data.token, 'token'); s.kv.put(data.user, 'user'); }, true);
    S.token = data.token;
    S.user = data.user;
    S.fromTodo = false;
    f.password.value = '';
    navigator.storage?.persist?.().catch(() => {});
    showApp();
    render();
    await runSync();
  } finally {
    btn.disabled = false;
  }
});

// ---------- wiring ----------
$('#prev').addEventListener('click', () => go(-1));
$('#next').addEventListener('click', () => go(1));
$('#today').addEventListener('click', goToday);
$('#fab').addEventListener('click', () => openQuick());
$('#menu-btn').addEventListener('click', openDrawer);
$('#me-btn').addEventListener('click', openSettings);
$('#view-btn').addEventListener('click', openViewMenu);
$('#views').addEventListener('click', (e) => { const b = e.target.closest('[data-view]'); if (b) setView(b.dataset.view); });
$('#title').parentElement.addEventListener('click', () => { if (S.view !== 'month') setView('month'); });

const keys = initKeys({ h, fill, openSheet, go, setView, goToday, newEvent: () => openEdit({}), quickAdd: () => openQuick(), search: () => openSearch(), VIEWS,
  openOutlook: () => { if (!liveCals().some(outlookCal)) return false; window.open(outlookDay(S.date), '_blank', 'noopener'); return true; } });

let resizeT = 0;
addEventListener('resize', () => { clearTimeout(resizeT); resizeT = setTimeout(render, 150); });
addEventListener('online', () => runSync());
document.addEventListener('visibilitychange', () => { if (document.visibilityState === 'visible') { runSync(); render(); } });
let shownDay = null;
setInterval(() => {
  if (document.visibilityState !== 'visible' || !S.token) return;
  if (today() !== shownDay) { shownDay = today(); render(); return; }
  for (const n of document.querySelectorAll('.now')) n.style.top = `calc(${dayMin(Date.now()) / 60} * var(--H))`;
}, 60e3);
setInterval(() => { if (document.visibilityState === 'visible') runSync(); }, 5 * 60e3);

/** A reminder links to /calendar/#event=<id>&date=<day>: show that day and open the event. */
function openFromHash() {
  const p = new URLSearchParams(location.hash.slice(1));
  const id = p.get('event');
  if (!id) return;
  history.replaceState(null, '', location.pathname + location.search);
  const ev = S.events.get(id);
  const date = /^\d{4}-\d{2}-\d{2}$/.test(p.get('date') || '') ? p.get('date') : null;
  if (date) { S.date = date; render(); }
  if (!ev || ev.deleted) { toast('That event is no longer in your calendar'); return; }
  const x = instances(date || S.date, 1).find((i) => i.ev.id === id);
  if (x) openEvent(x);
}
window.addEventListener('hashchange', () => { if (S.token) openFromHash(); });

async function boot() {
  navigator.storage?.persist?.().catch(() => {}); // ask Chrome not to clear the stored sign-in and data
  await loadState();
  if (!S.token) {
    const t = await todoSession();
    const bad = await kvGet('todo_token_bad');
    if (t && t.token !== bad) {
      if (S.user && t.user && S.user.id !== t.user.id) await wipe();
      await tx(['kv'], 'readwrite', (s) => { s.kv.put(t.token, 'token'); if (t.user) s.kv.put(t.user, 'user'); s.kv.put(true, 'from_todo'); });
      S.token = t.token;
      S.user = t.user || S.user;
    }
  }
  S.fromTodo = !!(await kvGet('from_todo'));
  S.lastCal = await kvGet('last_cal');
  S.date = today();
  shownDay = S.date;
  S.view = prefs.defaultView === 'auto' ? (innerWidth < 700 ? 'agenda' : 'week') : prefs.defaultView;
  if (!S.token) showLogin('');
  else {
    showApp();
    render();
    runSync();
    // Re-register the push subscription (tags it with this app, and with the logged-in user).
    if (pushSupported() && Notification.permission === 'granted') enablePush().catch(() => {});
    if (location.hash === '#sources') {
      history.replaceState(null, '', location.pathname + location.search);
      openSettings('accounts');
    } else openFromHash();
  }
  window.__booted = true;
}
await boot();

if (!MOCK && 'serviceWorker' in navigator) {
  const reg = () => {
    navigator.serviceWorker.register('sw.js', { type: 'module' })
      .then(() => navigator.serviceWorker.ready)
      .then((r) => r.active?.postMessage({ type: 'get-version' }))
      .catch(() => {});
  };
  // boot() is awaited above, so the load event may already have fired.
  if (document.readyState === 'complete') reg(); else addEventListener('load', reg);
}

// Debug hook for tests.
window.__cal = { S, render, setView, openEdit, openQuick, openEvent, openSettings, openDrawer, instances };
