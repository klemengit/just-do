// "Open in Outlook": the Outlook on the web compose link for a new event. Pure functions, no network.
export const OUTLOOK_COMPOSE = 'https://outlook.office.com/calendar/0/deeplink/compose';

const DATE_KEYS = new Set(['startdt', 'enddt']); // digits, '-' and ':' only: sent as they are
const pad = (n) => String(n).padStart(2, '0');

/** The day after `ymd` ("YYYY-MM-DD"), calendar arithmetic only (no time zone, no DST). */
function nextDay(ymd) {
  const [y, m, d] = ymd.split('-').map(Number);
  const t = new Date(Date.UTC(y, m - 1, d + 1));
  return `${t.getUTCFullYear()}-${pad(t.getUTCMonth() + 1)}-${pad(t.getUTCDate())}`;
}

/**
 * Link to `ymd` in Outlook's day view. One event can't be linked: that needs Outlook's own item id, which
 * an ICS feed does not have.
 */
export function outlookDay(ymd) {
  return `https://outlook.office.com/calendar/view/day/${ymd.split('-').map(Number).join('/')}`;
}

/**
 * Link that opens Outlook on the web with a new event filled in.
 * `st` is the editor state: {title, allDay, sd, ed, stime, etime, location, notes}. `ed` is the last day
 * (inclusive). Timed events use local wall time without an offset; an all-day event ends on the day after `ed`.
 * Empty location and notes are left out. Values are percent-encoded (space is %20).
 */
export function outlookUrl({ title, allDay, sd, ed, stime, etime, location, notes }) {
  const q = [['subject', title || '']];
  if (allDay) q.push(['startdt', sd], ['enddt', nextDay(ed)]);
  else q.push(['startdt', `${sd}T${stime}:00`], ['enddt', `${ed}T${etime}:00`]);
  if (location) q.push(['location', location]);
  if (notes) q.push(['body', notes]);
  q.push(['allday', String(!!allDay)]);
  return `${OUTLOOK_COMPOSE}?${q.map(([k, v]) => `${k}=${DATE_KEYS.has(k) ? v : encodeURIComponent(v)}`).join('&')}`;
}
