// Text quick-add: "Dentist monday 5-6pm" -> an event plan. Pure functions, local time of the device.
import { parseDate, stripPhrase } from '../todo/dates.js';

const pad = (n) => String(n).padStart(2, '0');
const ymd = (d) => `${d.getFullYear()}-${pad(d.getMonth() + 1)}-${pad(d.getDate())}`;
const hhmm = (d) => `${pad(d.getHours())}:${pad(d.getMinutes())}`;
const HOUR = 36e5;

/**
 * Turn typed text into {title, sd, ed, stime, etime, allDay, phrase, start, end}.
 * `ed` is the last day (inclusive) as in the editor; `phrase` is the matched date text with its
 * index range [start, end) in `text` (null when there is none).
 * A date alone is all day; a time alone is 1 hour; "5-6pm" is that range; no date phrase at all is
 * the next full hour today, for 1 hour.
 */
export function planQuick(text, now = new Date()) {
  const m = parseDate(text, now);
  const title = stripPhrase(text, m);
  let s, e, allDay = false;
  if (!m) {
    s = new Date(now.getFullYear(), now.getMonth(), now.getDate(), now.getHours() + 1);
    e = new Date(s.getTime() + HOUR);
  } else if (!m.remind) {
    const [y, mo, d] = m.due.split('-').map(Number);
    s = e = new Date(y, mo - 1, d);
    allDay = true;
  } else {
    s = m.remind;
    e = m.until && m.until > s ? m.until : new Date(s.getTime() + HOUR);
  }
  return {
    title, allDay, sd: ymd(s), ed: ymd(e),
    stime: allDay ? '09:00' : hhmm(s), etime: allDay ? '10:00' : hhmm(e),
    phrase: m ? m.phrase : null, start: m ? m.start : -1, end: m ? m.end : -1,
  };
}

const dayLabel = (s) => {
  const [y, mo, d] = s.split('-').map(Number);
  return new Date(Date.UTC(y, mo - 1, d)).toLocaleDateString('en-GB', { weekday: 'short', day: 'numeric', month: 'short', timeZone: 'UTC' });
};

/** One line for the live preview: "Mon 23 Nov, 17:00–18:00" or "Mon 23 Nov · all day". */
export function describePlan(p) {
  if (p.allDay) return `${dayLabel(p.sd)} · all day`;
  if (p.sd === p.ed) return `${dayLabel(p.sd)}, ${p.stime}–${p.etime}`;
  return `${dayLabel(p.sd)}, ${p.stime}–${dayLabel(p.ed)}, ${p.etime}`;
}

/** Editor state (`st` in openEdit) fields for a plan. */
export function planToState(p, cal) {
  return { title: p.title, all_day: p.allDay, sd: p.sd, ed: p.ed, stime: p.stime, etime: p.etime, cal };
}
