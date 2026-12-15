// Dates, time zones and the expansion of repeating local events. Pure module:
// no DOM, no IndexedDB, so node --test can run it.
//
// Dates are "YYYY-MM-DD" strings or UTC day numbers (days since 1970-01-01).
// Instants are epoch milliseconds. A zone is an IANA name ("Europe/Ljubljana").

import { parseRule, WEEKDAYS } from './repeat.js';

export const DAY = 864e5;
const pad = (n) => String(n).padStart(2, '0');

export const dayNum = (s) => { const [y, m, d] = s.split('-').map(Number); return Date.UTC(y, m - 1, d) / DAY; };
export const dayStr = (n) => new Date(n * DAY).toISOString().slice(0, 10);
export const addDays = (s, k) => dayStr(dayNum(s) + k);
export const diffDays = (a, b) => dayNum(b) - dayNum(a);
/** Monday = 0 … Sunday = 6. */
export const weekday = (s) => (new Date(dayNum(s) * DAY).getUTCDay() + 6) % 7;
const monthLen = (y, m) => new Date(Date.UTC(y, m + 1, 0)).getUTCDate();

export const localZone = () => Intl.DateTimeFormat().resolvedOptions().timeZone || 'UTC';

const fmts = new Map();
function fmt(tz) {
  let f = fmts.get(tz);
  if (!f) {
    try {
      f = new Intl.DateTimeFormat('en-US', { timeZone: tz, hourCycle: 'h23', year: 'numeric', month: 'numeric',
        day: 'numeric', hour: 'numeric', minute: 'numeric', second: 'numeric' });
    } catch { f = fmt('UTC'); }
    fmts.set(tz, f);
  }
  return f;
}

/** Wall-clock parts of instant `ms` in `tz`: {y, m (1-12), d, h, mi, s}. */
export function wall(ms, tz) {
  const o = {};
  for (const p of fmt(tz).formatToParts(new Date(ms))) if (p.type !== 'literal') o[p.type] = +p.value;
  return { y: o.year, m: o.month, d: o.day, h: o.hour % 24, mi: o.minute, s: o.second };
}

const offset = (ms, tz) => { const w = wall(ms, tz); return Date.UTC(w.y, w.m - 1, w.d, w.h, w.mi, w.s) - Math.floor(ms / 1000) * 1000; };

/**
 * Instant of wall time `date` + h:mi:s in `tz`. A time that does not exist (spring
 * forward gap) moves forward by the gap; an ambiguous one takes the first instant.
 */
export function zoned(date, h, mi, s, tz) {
  const [y, m, d] = date.split('-').map(Number);
  const w = Date.UTC(y, m - 1, d, h, mi, s);
  const same = (x) => { const v = wall(x, tz); return Date.UTC(v.y, v.m - 1, v.d, v.h, v.mi, v.s) === w; };
  const o1 = offset(w - offset(w, tz), tz);
  let t = w - o1;
  const o2 = offset(t, tz);
  if (o2 !== o1) { const t2 = w - o2; t = same(t) ? t : same(t2) ? t2 : Math.max(t, t2); } // crossed a transition
  // Ambiguous: prefer the earlier instant when it shows the same wall time.
  if (same(t - 36e5)) t -= 36e5;
  return t;
}

/** Local date "YYYY-MM-DD" of instant `ms` in `tz`. */
export function dateOf(ms, tz) { const w = wall(ms, tz); return `${w.y}-${pad(w.m)}-${pad(w.d)}`; }
/** Local midnight of `date` in `tz`. */
export const midnight = (date, tz) => zoned(date, 0, 0, 0, tz);

/** Timed: ISO UTC string -> ms. All-day: "YYYY-MM-DD" -> midnight in `tz`. */
export const toMs = (s, allDay, tz) => (allDay ? midnight(s, tz) : Date.parse(s));
export const isoUtc = (ms) => new Date(ms).toISOString().replace(/\.\d+Z$/, 'Z');

/** First day of the week that contains `date`; firstDay 0 = Monday … 6 = Sunday. */
export const weekStart = (date, firstDay = 0) => addDays(date, -((weekday(date) - firstDay + 7) % 7));
/** ISO 8601 week number of `date`. */
export function isoWeek(date) {
  const n = dayNum(date) + 3 - weekday(date); // Thursday of this week
  const y = new Date(n * DAY).getUTCFullYear();
  return Math.floor((n - Date.UTC(y, 0, 1) / DAY) / 7) + 1;
}

/**
 * Occurrence dates of rule `r` from base date `base`, limited to [lo, hi] (day numbers).
 * The base itself is always the first occurrence.
 */
function* ruleDates(r, base, lo, hi) {
  const b0 = dayNum(base);
  const bd = new Date(b0 * DAY);
  const b = { y: bd.getUTCFullYear(), m: bd.getUTCMonth(), d: bd.getUTCDate() };
  if (b0 >= lo && b0 <= hi) yield b0;
  if (r.unit === 'd' || (r.unit === 'w' && !r.days?.length)) {
    const step = r.unit === 'd' ? r.n : 7 * r.n;
    for (let k = Math.max(1, Math.floor((lo - b0) / step)); ; k++) {
      const n = b0 + k * step;
      if (n > hi) return;
      if (n >= lo) yield n;
    }
  }
  if (r.unit === 'w') {
    const mon = b0 - weekday(base);
    const set = new Set(r.days.map((d) => WEEKDAYS.indexOf(d)));
    let w = Math.max(0, Math.floor((lo - mon) / 7 / r.n) - 1);
    for (; ; w++) {
      const m0 = mon + 7 * r.n * w;
      if (m0 > hi) return;
      for (let i = 0; i < 7; i++) {
        const n = m0 + i;
        if (n > b0 && n >= lo && n <= hi && set.has(i)) yield n;
      }
    }
  }
  const months = r.unit === 'm' ? r.n : 12 * r.n;
  const day = r.unit === 'm' && r.dom ? r.dom : b.d;
  const loD = new Date(lo * DAY);
  const gap = (loD.getUTCFullYear() - b.y) * 12 + loD.getUTCMonth() - b.m;
  for (let k = Math.max(0, Math.floor(gap / months) - 1); ; k++) {
    const t = b.m + k * months, y = b.y + Math.floor(t / 12), m = t % 12;
    const n = Date.UTC(y, m, Math.min(day, monthLen(y, m))) / DAY;
    if (n > hi) return;
    if (n > b0 && n >= lo) yield n;
  }
}

/**
 * Instances of `events` that overlap [from, to) (ms), sorted by start.
 * Instance: {key, ev, all_day, start, end (ms), date: occurrence date,
 *            startDate, endDate: local dates in `tz`, endDate exclusive for all-day}.
 * Repeating local events are expanded at the same wall time in `ev.tz` (DST safe);
 * `repeat_until` (inclusive) and `exdates` limit them. Deleted events are skipped.
 * An instance of a repeating event also has `occ`, its original start ("YYYY-MM-DD", or ISO UTC
 * when timed). An event with `series_id` and `occurrence_start` is an edited occurrence of that
 * series: it is shown in its place, and the series skips that occurrence.
 */
export function expand(events, from, to, tz = localZone()) {
  const out = [];
  const overridden = new Set();
  for (const ev of events) if (ev && !ev.deleted && ev.series_id && ev.occurrence_start) overridden.add(`${ev.series_id}|${ev.occurrence_start}`);
  const skip = (ev, occ) => overridden.has(`${ev.id}|${occ}`);
  const lo = dayNum(dateOf(from, tz)) - 1, hi = dayNum(dateOf(to, tz)) + 1;
  for (const ev of events) {
    if (!ev || ev.deleted || !ev.start || !ev.end) continue;
    const rule = ev.repeat ? parseRule(ev.repeat) : null;
    if (ev.all_day) {
      const len = Math.max(1, diffDays(ev.start, ev.end));
      const push = (d) => {
        const end = addDays(d, len);
        const s = midnight(d, tz), e = midnight(end, tz);
        if (rule && skip(ev, d)) return;
        if (s < to && e > from) out.push({ key: rule ? `${ev.id}@${d}` : ev.id, ev, all_day: true, start: s, end: e, date: d, startDate: d, endDate: end, ...(rule ? { occ: d } : {}) });
      };
      if (!rule) { push(ev.start); continue; }
      const until = ev.repeat_until ? dayNum(ev.repeat_until) : Infinity;
      const ex = new Set(ev.exdates || []);
      for (const n of ruleDates(rule, ev.start, lo - len, Math.min(hi, until))) {
        const d = dayStr(n);
        if (!ex.has(d)) push(d);
      }
      continue;
    }
    const s0 = Date.parse(ev.start), e0 = Date.parse(ev.end);
    if (Number.isNaN(s0) || Number.isNaN(e0)) continue;
    const dur = Math.max(0, e0 - s0);
    const inst = (s, d) => {
      const e = s + dur;
      if (rule && skip(ev, isoUtc(s))) return;
      if (s < to && (e > from || (dur === 0 && s >= from))) {
        out.push({ key: rule ? `${ev.id}@${d}` : ev.id, ev, all_day: false, start: s, end: e, date: d,
          startDate: dateOf(s, tz), endDate: dateOf(Math.max(s, e - 1), tz), ...(rule ? { occ: isoUtc(s) } : {}) });
      }
    };
    const etz = ev.tz || tz;
    const base = dateOf(s0, etz);
    if (!rule) { inst(s0, base); continue; }
    const w = wall(s0, etz);
    const until = ev.repeat_until ? dayNum(ev.repeat_until) : Infinity;
    const ex = new Set(ev.exdates || []);
    const back = Math.ceil(dur / DAY) + 1;
    for (const n of ruleDates(rule, base, lo - back, Math.min(hi + 1, until))) {
      const d = dayStr(n);
      if (!ex.has(d)) inst(zoned(d, w.h, w.mi, w.s, etz), d);
    }
  }
  out.sort((a, b) => a.start - b.start || (b.all_day - a.all_day) || (b.end - a.end) || String(a.ev.title).localeCompare(String(b.ev.title)));
  return out;
}

/** Shift wall time of an ISO UTC instant to another local date, keeping the clock time in `tz`. */
export function moveToDate(iso, date, tz) {
  const w = wall(Date.parse(iso), tz);
  return isoUtc(zoned(date, w.h, w.mi, w.s, tz));
}
