// Dev-only mock server for the calendar (open /calendar/?mock=1 or tests/mock.html).
// It replaces fetch for /api/ calls with an in-memory server and seeds IndexedDB with a
// logged-in user. Not part of the service worker shell.
import { tx } from '../db.js';
import { addDays, weekStart, localZone, zoned, isoUtc, dateOf } from '../expand.js';

const ME = { id: 1, username: 'alice', display_name: 'Alice' };
const USERS = [ME, { id: 2, username: 'maja', display_name: 'Maja' }, { id: 3, username: 'tine', display_name: 'Tine' }];

function fixtures() {
  const tz = localZone();
  const t0 = dateOf(Date.now(), tz);
  const T = (off, h, mi = 0) => isoUtc(zoned(addDays(t0, off), h, mi, 0, tz));
  const D = (off) => addDays(t0, off);
  const mon = weekStart(t0, 0);
  const cal = (id, name, color, kind, extra = {}) => ({ id, name, color, kind, source_id: null, writable: kind === 'local',
    owner: 1, members: [1], deleted: false, deleted_at: null, hidden: false, my_color: null, ...extra });
  const cals = [
    cal('c-personal', 'Personal', '#4f46e5', 'local'),
    cal('c-family', 'Family', '#059669', 'local', { owner: 2, members: [2, 1, 3] }),
    cal('c-work', 'Work', '#ea580c', 'google', { source_id: 's-google' }),
    cal('c-hol', 'Holidays', '#dc2626', 'ics', { source_id: 's-ics' }),
  ];
  let n = 0;
  const ev = (calendar_id, title, start, end, extra = {}) => ({ id: `e${++n}`, calendar_id, title, all_day: start.length === 10,
    start, end, tz, location: '', notes: '', url: null, meeting_url: null, attendees: null, repeat: null, repeat_until: null,
    exdates: [], series_id: null, occurrence_start: null, created_by: 1, deleted: false, deleted_at: null, ...extra });
  const events = [
    ev('c-work', 'Design review', T(0, 10), T(0, 11, 30), { location: 'Room 2.14', meeting_url: 'https://meet.example.com/abc-defg',
      url: 'https://calendar.example.com/event/1', notes: 'Agenda and slides: https://docs.example.com/review\nBring the test results.',
      attendees: [{ email: 'maja@example.com', name: 'Maja', status: 'accepted' }, { email: 'tine@example.com', name: 'Tine', status: 'tentative' }] }),
    ev('c-personal', 'Dentist', T(0, 10, 30), T(0, 11, 15), { location: 'Zdravstveni dom' }),
    ev('c-family', 'Call with Ana', T(0, 11), T(0, 12)),
    ev('c-personal', 'Lunch', T(0, 12, 30), T(0, 13, 15)),
    ev('c-family', 'Dinner at grandma', T(-1, 18), T(-1, 20, 30), { location: 'Kranj' }),
    ev('c-personal', 'Climbing', T(diffFrom(t0, mon), 18), T(diffFrom(t0, mon), 19, 30),
      { repeat: 'w:1:mo,th', location: 'Climbing gym' }),
    ev('c-personal', 'Yoga', T(-6, 7), T(-6, 7, 45), { repeat: 'd:2' }),
    ev('c-family', 'Pay rent', D(-40), D(-39), { repeat: 'm:1:1' }),
    ev('c-hol', 'Public holiday', D(3), D(4), { created_by: null }),
    ev('c-family', 'Trip to Split', D(5), D(9), { location: 'Split' }),
    ev('c-work', 'Conference', T(12, 14), T(13, 12), { location: 'Ljubljana' }),
    ev('c-work', 'Sprint planning', T(1, 13), T(1, 15)),
    ev('c-personal', 'Coffee with Tine', T(1, 13), T(1, 13, 30)),
    ev('c-family', 'School pickup', T(1, 13, 45), T(1, 14, 15)),
    ev('c-work', 'Interview: backend engineer', T(1, 14), T(1, 16)),
    ev('c-personal', 'Gym', T(3, 17), T(3, 18, 30)),
    ev('c-work', 'Quarterly planning workshop', T(3, 16), T(3, 19)),
    ev('c-personal', 'Car service', T(2, 8), T(2, 9)),
    ev('c-work', 'Review notes', T(2, 9), T(2, 9, 15)),
    ev('c-family', 'Birthday: Maja', D(2), D(3), { repeat: 'y:1' }),
  ];
  for (let k = -7; k <= 21; k++) {
    const d = addDays(t0, k);
    const wd = (new Date(`${d}T00:00:00Z`).getUTCDay() + 6) % 7;
    if (wd < 5) events.push(ev('c-work', 'Standup', T(k, 9), T(k, 9, 15), { id: `c-work:standup-${d}`, series_id: 'standup', occurrence_start: T(k, 9) }));
  }
  const sources = [
    { id: 's-google', kind: 'google', label: 'alice@example.com', status: 'ok', error: null, last_sync: Math.floor(Date.now() / 1000) - 240,
      calendars: [{ remote_id: 'primary', name: 'Work', color: '#ea580c', selected: true, calendar_id: 'c-work' },
        { remote_id: 'bdays', name: 'Birthdays', color: '#7c3aed', selected: false, calendar_id: null }] },
    { id: 's-ics', kind: 'ics', label: 'Holidays', status: 'error', error: 'HTTP 404 from calendar.example.com', last_sync: Math.floor(Date.now() / 1000) - 86400,
      calendars: [{ remote_id: 'ics', name: 'Holidays', color: '#dc2626', selected: true, calendar_id: 'c-hol' }] },
  ];
  return { cals, events, sources };
}
const diffFrom = (a, b) => Math.round((Date.parse(b) - Date.parse(a)) / 864e5);

const json = (data, status = 200) => new Response(JSON.stringify(data), { status, headers: { 'content-type': 'application/json' } });

export async function install() {
  const { cals, events, sources } = fixtures();
  let rev = 0;
  const C = new Map(cals.map((c) => [c.id, { ...c, rev: ++rev }]));
  const E = new Map(events.map((e) => [e.id, { ...e, rev: ++rev }]));
  const view = (c) => ({ ...c, members: [...c.members] });
  const realFetch = fetch.bind(window);

  async function handle(path, method, body) {
    await new Promise((r) => setTimeout(r, 120));
    if (path === 'login') return json({ token: 'mock-token', user: ME });
    if (path === 'logout') return json({ ok: true });
    if (path === 'users') return json(USERS);
    if (path === 'client-log') return json({ ok: true });
    if (path === 'cal/config') return json({ google: true, outlook: false });
    if (path === 'cal/sync') {
      const rejected = [];
      for (const ch of body.changes || []) {
        if (ch.entity === 'cal_view') { const c = C.get(ch.id); if (c) Object.assign(c, ch.fields, { rev: ++rev }); continue; }
        const map = ch.entity === 'event' ? E : C;
        let r = map.get(ch.id);
        if (!r) {
          if (ch.entity === 'calendar') r = { id: ch.id, kind: 'local', writable: true, owner: 1, members: [1], deleted: false, hidden: false, my_color: null, source_id: null };
          else r = { id: ch.id, deleted: false };
          map.set(ch.id, r);
        }
        if (ch.entity === 'event' && C.get(ch.fields.calendar_id ?? r.calendar_id)?.writable === false) { rejected.push({ id: ch.id, reason: 'read-only' }); continue; }
        const { scope, ...fields } = ch.fields;
        Object.assign(r, fields, { rev: ++rev });
        if ('deleted' in fields) r.deleted_at = fields.deleted ? ch.ts : null;
        // One occurrence of a remote series: "following" and "all" reach its siblings too (start and end stay).
        if (ch.entity === 'event' && r.series_id && (scope === 'following' || scope === 'all')) {
          const { start, end, ...rest } = fields;
          for (const o of E.values()) if (o !== r && o.series_id === r.series_id && o.calendar_id === r.calendar_id
            && (scope === 'all' || o.occurrence_start > r.occurrence_start)) {
            Object.assign(o, rest, { rev: rev });
            if ('deleted' in rest) o.deleted_at = rest.deleted ? ch.ts : null;
          }
        }
      }
      const mine = [...C.values()].filter((c) => c.members.includes(1));
      const ids = new Set(mine.map((c) => c.id));
      return json({ cursor: rev, rejected, users: USERS, calendar_ids: [...ids],
        calendars: mine.filter((c) => c.rev > body.since).map(view),
        events: [...E.values()].filter((e) => e.rev > body.since && ids.has(e.calendar_id)) });
    }
    let m = path.match(/^cal\/calendars\/([^/]+)\/members(?:\/(\d+))?$/);
    if (m) {
      const c = C.get(m[1]);
      if (!c) return json({ detail: 'Calendar not found' }, 404);
      if (method === 'POST' && !c.members.includes(body.user_id)) c.members.push(body.user_id);
      if (method === 'DELETE') c.members = c.members.filter((u) => u !== +m[2]);
      c.rev = ++rev;
      return json(view(c));
    }
    if (path === 'cal/sources' && method === 'GET') return json(sources);
    if (path === 'cal/sources' && method === 'POST') {
      const s = { id: `s-${Date.now()}`, kind: body.kind, label: body.name || body.username || body.kind, status: 'ok', error: null, last_sync: null,
        calendars: [{ remote_id: 'r1', name: body.name || 'Calendar', color: '#0891b2', selected: body.kind === 'ics', calendar_id: null }] };
      sources.push(s);
      return json(s);
    }
    m = path.match(/^cal\/sources\/([^/]+)(\/calendars|\/refresh)?$/);
    if (m) {
      const s = sources.find((x) => x.id === m[1]);
      if (!s) return json({ detail: 'Source not found' }, 404);
      if (m[2] === '/calendars') for (const c of s.calendars) c.selected = body.selected.includes(c.remote_id);
      if (m[2] === '/refresh') s.last_sync = Math.floor(Date.now() / 1000);
      if (method === 'DELETE') sources.splice(sources.indexOf(s), 1);
      return json(s);
    }
    m = path.match(/^cal\/oauth\/(google|outlook)\/start$/);
    if (m) return json({ url: `${location.pathname}?mock=1&oauth_error=mock+server+has+no+${m[1]}#sources` });
    return json({ detail: `mock: no route for ${method} ${path}` }, 404);
  }

  window.fetch = async (input, init = {}) => {
    const url = new URL(typeof input === 'string' ? input : input.url, location.href);
    const i = url.pathname.indexOf('/api/');
    if (i < 0) return realFetch(input, init);
    const method = (init.method || 'GET').toUpperCase();
    const body = init.body ? JSON.parse(init.body) : null;
    return handle(url.pathname.slice(i + 5), method, body);
  };

  // Start from a clean, logged-in database. Ask before wiping a real session.
  const tok = await tx(['kv'], 'readonly', (s) => new Promise((r) => { const q = s.kv.get('token'); q.onsuccess = () => r(q.result); }));
  if (tok && tok !== 'mock-token' && !confirm('Mock mode replaces the local calendar data of this browser. Continue?')) {
    window.fetch = realFetch;
    return;
  }
  await tx(['kv', 'calendars', 'events', 'outbox'], 'readwrite', (s) => {
    for (const n of ['kv', 'calendars', 'events', 'outbox']) s[n].clear();
    s.kv.put('mock-token', 'token');
    s.kv.put(ME, 'user');
    s.kv.put(USERS, 'users');
  });
}
