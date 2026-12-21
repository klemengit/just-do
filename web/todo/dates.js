// Natural-language date and time phrases for the add box (English, offline, local time zone).
// Hours without am/pm and without a leading zero: 7 to 11 as written, 1 to 6 are the afternoon; "03:00", 0 and 12 to 23 are literal.
// parseDate("Call mum tomorrow at 9", now) -> {start, end, phrase, due: "2026-11-17", remind: Date}

const DAYS = ['sun', 'mon', 'tue', 'wed', 'thu', 'fri', 'sat'];
const DAY_RE = 'mon(?:day)?|tue(?:s|sday)?|wed(?:s|nesday)?|thu(?:r|rs|rsday)?|fri(?:day)?|sat(?:urday)?|sun(?:day)?';
const MONTH_RE = 'jan(?:uary)?|feb(?:ruary)?|mar(?:ch)?|apr(?:il)?|may|june?|july?|aug(?:ust)?|sep(?:t|tember)?|oct(?:ober)?|nov(?:ember)?|dec(?:ember)?';
const MONTHS = ['jan', 'feb', 'mar', 'apr', 'may', 'jun', 'jul', 'aug', 'sep', 'oct', 'nov', 'dec'];
const L = '(?<![\\w@#])'; // not inside a word, not a @store or #tag
const N = '(?<![\\w@#.:/])'; // same, and not part of a number like 1.5 or 10:30

const ymd = (d) => `${d.getFullYear()}-${String(d.getMonth() + 1).padStart(2, '0')}-${String(d.getDate()).padStart(2, '0')}`;
const addDays = (d, n) => new Date(d.getFullYear(), d.getMonth(), d.getDate() + n);

/** Date for day/month (and optional year); without a year the next one that is not in the past. */
function dm(d, m, y, today) {
  if (m < 0 || m > 11 || d < 1 || d > 31) return null;
  let year = y || today.getFullYear();
  let r = new Date(year, m, d);
  if (r.getMonth() !== m) return null;
  if (!y && r < today) { year++; r = new Date(year, m, d); if (r.getMonth() !== m) return null; }
  return r;
}

/** True for an hour written without am/pm that can mean two times: no leading zero, 1 to 11 ("3", "11"; not "03", "0", "12"). */
const amb = (hs) => /^(?:[1-9]|1[01])$/.test(hs);
const pad2 = (n) => String(n).padStart(2, '0');

/** Resolver for the range rule: {h, m, until: {h, m}, ampm, bare, prefixed}, or null when it is not a time range. */
function rangeFn(m) {
  const [, pre, h1s, m1s, a1, h2s, m2s, a2] = m;
  const h1 = +h1s, h2 = +h2s, mi1 = +(m1s || 0), mi2 = +(m2s || 0);
  if (mi1 > 59 || mi2 > 59) return null;
  const any = a1 || a2;
  const to24 = (h, ap) => (h % 12) + (ap === 'p' ? 12 : 0);
  let s, e, ap1 = a1 && a1.toLowerCase(), ap2 = a2 && a2.toLowerCase();
  if (any) {
    if (h1 < 1 || h1 > 12 || h2 < 1 || h2 > 12) return null;
    const flip = (a) => (a === 'a' ? 'p' : 'a');
    const tries = ap1 && ap2 ? [[ap1, ap2]] : ap2 ? [[ap2, ap2], [flip(ap2), ap2]] : [[ap1, ap1], [ap1, flip(ap1)]];
    const ok = tries.find(([x, y]) => to24(h1, x) * 60 + mi1 < to24(h2, y) * 60 + mi2);
    if (!ok) return null;
    s = to24(h1, ok[0]); e = to24(h2, ok[1]);
  } else {
    if (h1 > 23 || h2 > 23) return null;
    s = h1; e = h2;
    // no am/pm and no leading zero: 1 to 6 on the clock means the afternoon, and the end follows when it is ambiguous too
    if (amb(h1s) && h1 <= 6 && amb(h2s)) { s += 12; e += 12; }
    if (s * 60 + mi1 >= e * 60 + mi2) return null;
  }
  const bare = !any && m1s === undefined && m2s === undefined;
  return { h: s, m: mi1, until: { h: e, m: mi2 }, ampm: !!any, bare, prefixed: !!pre };
}

// Each rule: regex, kind ('date' | 'time' | 'rel'), resolver(match, ctx) -> Date (date) | {h, m} (time) | Date (rel).
const RULES = [
  { re: new RegExp(`${L}(today|tonight|tomorrow|tmrw|tmr)(?!\\w)`, 'gi'), kind: 'date', fn: (m, c) => {
    const w = m[1].toLowerCase();
    c.tonight = w === 'tonight';
    return w === 'today' || w === 'tonight' ? c.today : addDays(c.today, 1);
  } },
  // "tom" = tomorrow only in lower case, so "Call Tom" stays a name.
  { re: new RegExp(`${L}tom(?!\\w)`, 'g'), kind: 'date', fn: (m, c) => addDays(c.today, 1) },
  { re: new RegExp(`${L}next\\s+week(?!\\w)`, 'gi'), kind: 'date', fn: (m, c) => addDays(c.today, (8 - c.today.getDay()) % 7 || 7) },
  { re: new RegExp(`${L}(?:next\\s+)?(${DAY_RE})(?!\\w)`, 'gi'), kind: 'date', fn: (m, c) => {
    const wd = DAYS.indexOf(m[1].slice(0, 3).toLowerCase());
    return addDays(c.today, (wd - c.today.getDay() + 7) % 7 || 7);
  } },
  { re: new RegExp(`${L}in\\s+(\\d+|an?)\\s+(day|week)s?(?!\\w)`, 'gi'), kind: 'date', fn: (m, c) => {
    const n = /^\d/.test(m[1]) ? +m[1] : 1;
    return addDays(c.today, n * (m[2].toLowerCase() === 'week' ? 7 : 1));
  } },
  { re: new RegExp(`${L}in\\s+(\\d+|an?)\\s*(hours?|hrs?|h|minutes?|mins?)(?!\\w)`, 'gi'), kind: 'rel', fn: (m, c) => {
    const n = /^\d/.test(m[1]) ? +m[1] : 1;
    const ms = m[2].toLowerCase().startsWith('h') ? 36e5 : 6e4;
    return new Date(Math.floor((c.now.getTime() + n * ms) / 6e4) * 6e4);
  } },
  { re: new RegExp(`${N}(\\d{1,2})(?:(?:st|nd|rd|th)?\\s+|\\.\\s*)(${MONTH_RE})\\.?(?:\\s+(\\d{4}))?(?![\\w:/])`, 'gi'), kind: 'date',
    fn: (m, c) => dm(+m[1], MONTHS.indexOf(m[2].slice(0, 3).toLowerCase()), +m[3] || 0, c.today) },
  { re: new RegExp(`${N}(${MONTH_RE})\\.?\\s+(\\d{1,2})(?:st|nd|rd|th)?(?![\\w:/])(?!\\.\\d)`, 'gi'), kind: 'date',
    fn: (m, c) => dm(+m[2], MONTHS.indexOf(m[1].slice(0, 3).toLowerCase()), 0, c.today) },
  { re: new RegExp(`${N}(\\d{1,2})\\.(\\d{1,2})\\.(?:(\\d{4})(?!\\d))?(?![\\w:/])`, 'g'), kind: 'date',
    fn: (m, c) => dm(+m[1], +m[2] - 1, +m[3] || 0, c.today) },
  { re: new RegExp(`${N}(\\d{1,2})/(\\d{1,2})(?:/(\\d{4}))?(?![\\w:/])`, 'g'), kind: 'date',
    fn: (m, c) => dm(+m[1], +m[2] - 1, +m[3] || 0, c.today) },
  // Time range: "5-6pm", "5pm-6pm", "17:00-18:30", "from 5 to 6pm". Bare "17-18" needs "at"/"from" or a date (checked in findDates).
  { re: new RegExp(`${N}((?:at|from)\\s+|@\\s*)?(\\d{1,2})(?::(\\d{2}))?\\s*(?:([ap])\\.?m\\.?)?(?:\\s*[-\u2013\u2014]\\s*|\\s+(?:to|until|till)\\s+)(\\d{1,2})(?::(\\d{2}))?\\s*(?:([ap])\\.?m\\.?)?(?![\\w:/]|\\.\\d|\\s+(?:${MONTH_RE})(?!\\w))`, 'gi'), kind: 'time', fn: rangeFn },
  { re: new RegExp(`${L}(?:(?:at|@)\\s+)?noon(?!\\w)`, 'gi'), kind: 'time', fn: () => ({ h: 12, m: 0 }) },
  { re: new RegExp(`${N}(?:(?:at|@)\\s+)?(\\d{1,2})(?::(\\d{2}))?\\s*([ap])\\.?m\\.?(?!\\w)`, 'gi'), kind: 'time', fn: (m) => {
    const h = +m[1], mi = +(m[2] || 0);
    if (h < 1 || h > 12 || mi > 59) return null;
    return { h: (h % 12) + (m[3].toLowerCase() === 'p' ? 12 : 0), m: mi, ampm: true };
  } },
  { re: new RegExp(`${N}(?:(?:at|@)\\s+)?(\\d{1,2}):(\\d{2})(?![\\w:])`, 'gid'), kind: 'time', fn: (m) =>
    +m[1] > 23 || +m[2] > 59 ? null : { h: +m[1], m: +m[2], amb: amb(m[1]), tok: [m.indices[1][0], m.indices[2][1]] } },
  { re: new RegExp(`${L}(?:at|@)\\s+(\\d{1,2})(?![\\w:.,/]|\\s*(?:st|nd|rd|th)\\b)`, 'gid'), kind: 'time', fn: (m) =>
    +m[1] > 23 ? null : { h: +m[1], m: 0, amb: amb(m[1]), tok: [m.indices[1][0], m.indices[1][1]] } },
];

const GAP = /^[\s,]*(?:on|at|@)?[\s,]*$/i;

/** All date/time phrases in `text`, in order, each {start, end, phrase, due, remind, until, alt} (until = range end Date or null; alt = the phrase
 * with its hour rewritten as the other reading in 24-hour time, only for a single hour without am/pm, else null; altTime = just that time, "03:00"). */
export function findDates(text, now = new Date()) {
  const ctx = { now, today: new Date(now.getFullYear(), now.getMonth(), now.getDate()), tonight: false };
  const parts = [];
  for (const rule of RULES) {
    for (const m of text.matchAll(rule.re)) {
      const start = m.index, end = start + m[0].length;
      if (parts.some((p) => start < p.end && p.start < end)) continue;
      ctx.tonight = false;
      const v = rule.fn(m, ctx);
      if (!v) continue;
      parts.push({ start, end, kind: rule.kind, v, tonight: ctx.tonight });
    }
  }
  parts.sort((a, b) => a.start - b.start);
  const out = [];
  for (let i = 0; i < parts.length; i++) {
    const a = parts[i];
    const b = parts[i + 1];
    let date = null, time = null, rel = null, end = a.end;
    const take = (p) => { if (p.kind === 'date') date = p; else if (p.kind === 'time') time = p; else rel = p; };
    take(a);
    if (b && a.kind !== 'rel' && b.kind !== 'rel' && a.kind !== b.kind && GAP.test(text.slice(a.end, b.start))) {
      take(b); end = b.end; i++;
    }
    if (time && time.v.bare && !time.v.prefixed && !date) continue; // "2-3 items", "page 5-6"
    let due, remind = null, until = null, alt = null, altTime = null;
    const tonight = !!date?.tonight;
    let h = time ? time.v.h : 0;
    if (time && time.v.amb && !tonight && h >= 1 && h <= 6) h += 12; // "at 3" is the afternoon
    if (time && tonight && !time.v.ampm && h >= 1 && h < 12) h += 12;
    const upto = (day) => new Date(day.getFullYear(), day.getMonth(), day.getDate(), time.v.until.h + (h - time.v.h), time.v.until.m);
    if (rel) { remind = rel.v; due = ymd(remind); }
    else if (date) {
      const d = date.v;
      due = ymd(d);
      if (time) {
        remind = new Date(d.getFullYear(), d.getMonth(), d.getDate(), h, time.v.m);
        if (time.v.until) until = upto(d);
      }
    } else {
      let at = new Date(ctx.today.getFullYear(), ctx.today.getMonth(), ctx.today.getDate(), h, time.v.m);
      if (at <= now) at = new Date(at.getFullYear(), at.getMonth(), at.getDate() + 1, h, time.v.m);
      remind = at; due = ymd(at);
      if (time.v.until) until = upto(at);
    }
    if (time && time.v.amb && !tonight && !rel) {
      const other = h === time.v.h ? h + 12 : time.v.h; // the reading that was not chosen, as explicit 24-hour time
      altTime = `${pad2(other)}:${pad2(time.v.m)}`;
      alt = `${text.slice(a.start, time.v.tok[0])}${altTime}${text.slice(time.v.tok[1], end)}`;
    }
    out.push({ start: a.start, end, phrase: text.slice(a.start, end), due, remind, until, alt, altTime });
  }
  return out;
}

/** First phrase whose lower-cased text is not in the `dropped` set, else null. */
export function parseDate(text, now = new Date(), dropped = new Set()) {
  return findDates(text, now).find((m) => !dropped.has(m.phrase.toLowerCase())) || null;
}

/** `text` without the matched phrase, spaces collapsed; the original text when nothing would be left. */
export function stripPhrase(text, m) {
  if (!m) return text.trim();
  const s = `${text.slice(0, m.start)} ${text.slice(m.end)}`.replace(/\s+/g, ' ').trim();
  return s || text.trim();
}
