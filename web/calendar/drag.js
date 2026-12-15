// Pure helpers for dragging events in the time grid. No DOM, so node --test can run them.
// Times of day are minutes since local midnight (0 to 1440).
import { wall, zoned, dateOf, addDays, isoUtc } from './expand.js';

export const STEP = 15;
export const DAY_MIN = 1440;

/** Round a minute offset to the nearest step. */
export const snap = (m, step = STEP) => Math.round(m / step) * step;

/**
 * New event by dragging from minute `a` to minute `b` (either order): the range covers both
 * ends, rounded outwards to the step, at least one step long, inside the day.
 */
export function createRange(a, b, step = STEP) {
  const lo = Math.max(0, Math.min(a, b)), hi = Math.min(DAY_MIN, Math.max(a, b));
  let start = Math.min(DAY_MIN - step, Math.floor(lo / step) * step);
  let end = Math.min(DAY_MIN, Math.ceil(hi / step) * step);
  if (end - start < step) end = start + step;
  return { start, end };
}

/** Move a range by `delta` minutes (rounded to the step), keeping its length, inside the day. */
export function moveRange(start, end, delta, step = STEP) {
  const len = end - start;
  const s = Math.max(0, Math.min(DAY_MIN - len, start + snap(delta, step)));
  return { start: s, end: s + len };
}

/** Move the end by `delta` minutes (rounded to the step): at least one step after the start, at most midnight. */
export function resizeEnd(start, end, delta, step = STEP) {
  const e = Math.min(DAY_MIN, Math.max(start + step, end + snap(delta, step)));
  return { start, end: e };
}

/**
 * Start and end (ISO UTC) of timed event row `ev` after shifting it by `days` and `minutes` of wall
 * time in the event's own zone (so a repeating series keeps its local time across DST), with the
 * length changed by `lenMin`. For a repeating event the row is the whole series.
 */
export function shiftTimed(ev, { days = 0, minutes = 0, lenMin = 0 }, tz) {
  const etz = ev.tz || tz, s0 = Date.parse(ev.start), e0 = Date.parse(ev.end);
  const w = wall(s0, etz);
  const total = w.h * 60 + w.mi + minutes;
  const carry = Math.floor(total / DAY_MIN), m = total - carry * DAY_MIN;
  const start = zoned(addDays(dateOf(s0, etz), days + carry), Math.floor(m / 60), m % 60, w.s, etz);
  const len = Math.max(0, e0 - s0) + lenMin * 6e4;
  return { start: isoUtc(start), end: isoUtc(start + len) };
}
