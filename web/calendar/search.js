// Search for the calendar: words in events, and dates typed as text ("next monday", "dec 5", "5.12.").
// Pure module (no DOM, no IndexedDB) so node --test can run it. Every event of every calendar the
// user belongs to is already on the device (sync.js), so this needs no server and works offline.
import { DAY, dayNum, dayStr, addDays, weekday, expand } from './expand.js';

/** Lower case with accents removed, so "cesnja" finds "češnja". */
export const fold = (s) => (s || '').normalize('NFD').replace(/\p{M}/gu, '').toLowerCase();

const MONTHS = ['january', 'february', 'march', 'april', 'may', 'june', 'july', 'august', 'september', 'october', 'november', 'december'];
const DAYS = ['monday', 'tuesday', 'wednesday', 'thursday', 'friday', 'saturday', 'sunday']; // Monday = 0, like weekday()
const prefixIndex = (list, s) => {
  if (s.length < 3) return -1;
  return list.findIndex((n) => n === s || (n.startsWith(s) && s.length <= 4 && s.length < n.length) || n.slice(0, 3) === s);
};
const monthIndex = (s) => prefixIndex(MONTHS, s);
const dayIndex = (s) => prefixIndex(DAYS, s);
const pad = (n) => String(n).padStart(2, '0');

/** "YYYY-MM-DD" of y, m (0-11), d, or null when that day does not exist. */
function ymd(y, m, d) {
  if (y < 1900 || y > 2100 || m < 0 || m > 11 || d < 1 || d > 31) return null;
  const s = `${y}-${pad(m + 1)}-${pad(d)}`;
  return dayStr(dayNum(s)) === s ? s : null;
}

/**
 * The date a query names, as "YYYY-MM-DD", or null. `today` is "YYYY-MM-DD".
 * A week or a month means its first day; a bare weekday means the next one.
 */
export function parseDate(query, today) {
  const q = fold(query).trim().replace(/\s+/g, ' ');
  if (q.length < 3) return null;
  const [ty, tm] = today.split('-').map(Number);
  const next = (dow) => addDays(today, ((dow - weekday(today) + 7) % 7) || 7);
  const prev = (dow) => addDays(today, -(((weekday(today) - dow + 7) % 7) || 7));

  switch (q) {
    case 'today': return today;
    case 'tomorrow': return addDays(today, 1);
    case 'yesterday': return addDays(today, -1);
    case 'this week': return addDays(today, -weekday(today));
    case 'next week': return next(0);
    case 'last week': return addDays(today, -weekday(today) - 7);
    case 'this month': return ymd(ty, tm - 1, 1);
    case 'next month': return dayStr(Date.UTC(ty, tm, 1) / DAY);
    case 'last month': return dayStr(Date.UTC(ty, tm - 2, 1) / DAY);
    case 'this year': return ymd(ty, 0, 1);
    case 'next year': return ymd(ty + 1, 0, 1);
    case 'last year': return ymd(ty - 1, 0, 1);
    default:
  }
  let m;
  if ((m = q.match(/^(next|last) (\w+)$/))) { // next monday, last fri
    const dow = dayIndex(m[2]);
    if (dow >= 0) return m[1] === 'next' ? next(dow) : prev(dow);
  }
  if ((m = q.match(/^(\d{1,2})[./](\d{1,2})\.?(?:[./ ]?(\d{4}))?\.?$/))) { // 5.12.  5.12.2026  5/12
    return ymd(m[3] ? +m[3] : ty, +m[2] - 1, +m[1]);
  }
  if ((m = q.match(/^(\d{4})-(\d{2})-(\d{2})$/))) return ymd(+m[1], +m[2] - 1, +m[3]);
  if ((m = q.match(/^(\d{4})-(\d{2})$/))) return ymd(+m[1], +m[2] - 1, 1);
  if ((m = q.match(/^(\d{4})$/))) return ymd(+m[1], 0, 1);
  if ((m = q.match(/^([a-z]+) (\d{4})$/)) && monthIndex(m[1]) >= 0) return ymd(+m[2], monthIndex(m[1]), 1); // june 2026
  if ((m = q.match(/^(\d{1,2}) ([a-z]+)(?: (\d{4}))?$/)) && monthIndex(m[2]) >= 0) return ymd(m[3] ? +m[3] : ty, monthIndex(m[2]), +m[1]); // 15 june
  if ((m = q.match(/^([a-z]+) (\d{1,2})(?: (\d{4}))?$/)) && monthIndex(m[1]) >= 0) return ymd(m[3] ? +m[3] : ty, monthIndex(m[1]), +m[2]); // june 15
  if (/^[a-z]+$/.test(q)) {
    const dow = dayIndex(q);
    if (dow >= 0) return next(dow);
    const mi = monthIndex(q);
    if (mi >= 0) return ymd(tm - 1 <= mi ? ty : ty + 1, mi, 1);
  }
  return null;
}

const MAX_EACH = 50;
const SPAN = 2 * 365 * DAY;

/** The occurrence to show for `ev`: the next one (or the one running now), else the latest one in the past. */
function pick(ev, now, tz) {
  if (!ev.repeat) return { x: expand([ev], -1e13, 1e13, tz)[0] };
  const nx = expand([ev], now, now + SPAN, tz).find((x) => x.end > now || x.start >= now);
  if (nx) return { x: nx };
  const past = expand([ev], now - SPAN / 2, now, tz).at(-1);
  if (past) return { x: past };
  const s0 = ev.all_day ? expand([{ ...ev, repeat: null }], -1e13, 1e13, tz)[0]?.start : Date.parse(ev.start);
  return { x: expand([ev], s0 - 2 * DAY, s0 + 2 * DAY, tz).find((x) => x.ev === ev) };
}

/**
 * Events whose title, notes, location or calendar name contain every word of `query`.
 * `events` are the events to look in (the caller removes those of hidden calendars);
 * `cals` is a Map id -> calendar. Returns { upcoming, past }: lists of instances
 * (see expand.js), upcoming soonest first, past latest first, at most 50 each.
 */
export function searchEvents(events, cals, query, now, tz) {
  const words = fold(query).split(/\s+/).filter(Boolean);
  const out = { upcoming: [], past: [] };
  if (!words.length || (words.length === 1 && words[0].length < 2)) return out;
  for (const ev of events) {
    if (!ev || ev.deleted || !ev.start || !ev.end) continue;
    const hay = fold(`${ev.title}\n${ev.notes || ''}\n${ev.location || ''}\n${cals.get(ev.calendar_id)?.name || ''}`);
    if (!words.every((w) => hay.includes(w))) continue;
    const x = pick(ev, now, tz).x;
    if (x) (x.end > now || x.start >= now ? out.upcoming : out.past).push(x);
  }
  out.upcoming.sort((a, b) => a.start - b.start).splice(MAX_EACH);
  out.past.sort((a, b) => b.start - a.start).splice(MAX_EACH);
  return out;
}

