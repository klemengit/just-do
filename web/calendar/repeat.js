// Repeat rules: "<unit>:<n>[:<extra>]" with unit d, w, m, y and n 1..365.
//   d:3  w:2  w:1:mo,th  m:1  m:1:31  y:1
// Same format and same next-date rules as the server.

export const WEEKDAYS = ['mo', 'tu', 'we', 'th', 'fr', 'sa', 'su']; // Monday first
const NAMES = { mo: 'Mon', tu: 'Tue', we: 'Wed', th: 'Thu', fr: 'Fri', sa: 'Sat', su: 'Sun' };

/** Rule string -> {unit, n, days: ['mo',…] | null, dom: 1..31 | null}, or null when invalid. */
export function parseRule(s) {
  if (typeof s !== 'string') return null;
  const p = s.split(':');
  if (p.length < 2 || p.length > 3 || p[0].length !== 1 || !'dwmy'.includes(p[0])) return null;
  if (!/^\d+$/.test(p[1])) return null;
  const n = +p[1];
  if (n < 1 || n > 365) return null;
  const r = { unit: p[0], n, days: null, dom: null };
  if (p.length === 3) {
    if (p[0] === 'w') {
      const days = p[2].split(',');
      if (days.some((d) => !WEEKDAYS.includes(d)) || new Set(days).size !== days.length) return null;
      r.days = WEEKDAYS.filter((d) => days.includes(d));
    } else if (p[0] === 'm') {
      if (!/^\d+$/.test(p[2]) || +p[2] < 1 || +p[2] > 31) return null;
      r.dom = +p[2];
    } else return null;
  }
  return r;
}

/** Rule object -> string. */
export function formatRule({ unit, n, days = null, dom = null }) {
  let s = `${unit}:${n}`;
  if (unit === 'w' && days?.length) s += ':' + WEEKDAYS.filter((d) => days.includes(d)).join(',');
  if (unit === 'm' && dom) s += `:${dom}`;
  return s;
}

export const isValidRule = (s) => parseRule(s) !== null;

/** Short label: "Daily", "Every 2 weeks · Mon, Thu", "Monthly", "Yearly". */
export function describe(rule) {
  const r = typeof rule === 'string' ? parseRule(rule) : rule;
  if (!r) return '';
  const word = { d: 'day', w: 'week', m: 'month', y: 'year' }[r.unit];
  const adv = { d: 'Daily', w: 'Weekly', m: 'Monthly', y: 'Yearly' }[r.unit];
  let s = r.n === 1 ? adv : `Every ${r.n} ${word}s`;
  if (r.unit === 'w' && r.days?.length) s += ` · ${r.days.map((d) => NAMES[d]).join(', ')}`;
  if (r.unit === 'm' && r.dom) s += ` · day ${r.dom}`;
  return s;
}

// Calendar dates as UTC day numbers keep the arithmetic free of time zones and DST.
const DAY = 864e5;
const num = (y, m, d) => Date.UTC(y, m, d) / DAY;
const fromStr = (s) => { const [y, m, d] = s.split('-').map(Number); return num(y, m - 1, d); };
const dt = (n) => new Date(n * DAY);
const toStr = (n) => dt(n).toISOString().slice(0, 10);
const monthLen = (y, m) => new Date(Date.UTC(y, m + 1, 0)).getUTCDate();
const localYmd = (d) => `${d.getFullYear()}-${String(d.getMonth() + 1).padStart(2, '0')}-${String(d.getDate()).padStart(2, '0')}`;
const wd = (n) => (dt(n).getUTCDay() + 6) % 7; // Monday = 0

/** Candidate k of a d/m/y (or plain w) rule from base b, as a day number. */
function candidate(r, b, k) {
  if (r.unit === 'd') return num(b.y, b.m, b.d + k * r.n);
  if (r.unit === 'w') return num(b.y, b.m, b.d + 7 * k * r.n);
  if (r.unit === 'm') {
    const t = b.m + k * r.n, y = b.y + Math.floor(t / 12), m = t % 12;
    return num(y, m, Math.min(r.dom || b.d, monthLen(y, m)));
  }
  const y = b.y + k * r.n;
  return num(y, b.m, Math.min(b.d, monthLen(y, b.m)));
}

/**
 * Next occurrence strictly after `today` ("YYYY-MM-DD" or a Date, local).
 * Returns {due: "YYYY-MM-DD", remind_at: ISO UTC without ms | null}, or null for an invalid rule.
 * `remind_at` keeps its local wall-clock time on the new due date.
 */
export function nextOccurrence(rule, due, remind_at, today) {
  const r = typeof rule === 'string' ? parseRule(rule) : rule;
  if (!r) return null;
  const todayN = fromStr(typeof today === 'string' ? today : localYmd(today || new Date()));
  const rem = remind_at ? new Date(remind_at) : null;
  const baseN = due ? fromStr(due) : rem ? fromStr(localYmd(rem)) : todayN;
  const dd = dt(baseN);
  const b = { y: dd.getUTCFullYear(), m: dd.getUTCMonth(), d: dd.getUTCDate() };
  let out;
  if (r.unit === 'w' && r.days?.length) {
    const baseMon = baseN - wd(baseN);
    for (out = baseN + 1; ; out++) {
      if (out <= todayN) { out = todayN; continue; }
      if (r.days.includes(WEEKDAYS[wd(out)]) && ((out - wd(out) - baseMon) / 7) % r.n === 0) break;
    }
  } else {
    let k = 1;
    out = candidate(r, b, k);
    while (out <= todayN) out = candidate(r, b, ++k);
  }
  const res = { due: toStr(out), remind_at: null };
  if (rem) {
    const o = dt(out);
    const l = new Date(o.getUTCFullYear(), o.getUTCMonth(), o.getUTCDate(), rem.getHours(), rem.getMinutes(), 0);
    res.remind_at = l.toISOString().replace(/\.\d+Z$/, 'Z');
  }
  return res;
}

/** First date on or after `today` for a new rule that has no due date yet. */
export function firstOccurrence(rule, today) {
  const r = typeof rule === 'string' ? parseRule(rule) : rule;
  const t = typeof today === 'string' ? today : localYmd(today || new Date());
  if (r?.unit === 'w' && r.days?.length) {
    const n = fromStr(t);
    for (let i = 0; i < 7; i++) if (r.days.includes(WEEKDAYS[wd(n + i)])) return toStr(n + i);
  }
  return t;
}

// ---------- "every …" phrases in the add box (English) ----------
const DAY_WORDS = 'mon(?:day)?|tue(?:s|sday)?|wed(?:s|nesday)?|thu(?:r|rs|rsday)?|fri(?:day)?|sat(?:urday)?|sun(?:day)?';
const PHRASES = [
  { re: /(?<![\w@#])every\s+(?:(\d+|other)\s+)?(day|week|month|year)s?(?!\w)/i,
    rule: (m) => ({ unit: m[2][0].toLowerCase(), n: m[1] ? (m[1].toLowerCase() === 'other' ? 2 : +m[1]) : 1 }) },
  { re: /(?<![\w@#])(daily|weekly|monthly|yearly)(?!\w)/i, rule: (m) => ({ unit: m[1][0].toLowerCase(), n: 1 }) },
  { re: new RegExp(`(?<![\\w@#])every\\s+((?:${DAY_WORDS})(?:\\s*(?:,|and|&)\\s*(?:${DAY_WORDS}))*)(?!\\w)`, 'i'),
    rule: (m) => ({ unit: 'w', n: 1, days: m[1].toLowerCase().match(/mon|tue|wed|thu|fri|sat|sun/g)
      .map((d) => WEEKDAYS[['mon', 'tue', 'wed', 'thu', 'fri', 'sat', 'sun'].indexOf(d)]) }) },
];

/**
 * First repeat phrase in `text` that is not in the lower-cased `dropped` set:
 * {start, end, phrase, rule: "w:1:mo,th"} or null. "every other week" counts as every 2 weeks.
 */
export function findRepeat(text, dropped = new Set()) {
  let best = null;
  for (const p of PHRASES) {
    const m = p.re.exec(text);
    if (!m || dropped.has(m[0].toLowerCase()) || (best && best.start <= m.index)) continue;
    const r = p.rule(m);
    if (r.n < 1 || r.n > 365) continue;
    best = { start: m.index, end: m.index + m[0].length, phrase: m[0], rule: formatRule(r) };
  }
  return best;
}
