import { test } from 'node:test';
import assert from 'node:assert/strict';
import { expand, zoned, wall, dateOf, weekStart, isoWeek, addDays } from '../expand.js';

const TZ = 'Europe/Ljubljana';
const at = (s) => Date.parse(s);
const local = (ms) => { const w = wall(ms, TZ); return `${dateOf(ms, TZ)} ${String(w.h).padStart(2, '0')}:${String(w.mi).padStart(2, '0')}`; };
const ev = (o) => ({ id: 'e', title: 'x', all_day: false, tz: TZ, ...o });

test('zoned converts wall time across DST', () => {
  assert.equal(zoned('2026-01-15', 9, 0, 0, TZ), at('2026-01-15T08:00:00Z'));
  assert.equal(zoned('2026-07-15', 9, 0, 0, TZ), at('2026-07-15T07:00:00Z'));
  // Spring gap: 02:30 does not exist on 29 Mar 2026, moves forward to 03:30.
  assert.equal(local(zoned('2026-03-29', 2, 30, 0, TZ)), '2026-03-29 03:30');
  // Fall overlap: 02:30 happens twice on 25 Oct 2026, the first one wins.
  assert.equal(zoned('2026-10-25', 2, 30, 0, TZ), at('2026-10-25T00:30:00Z'));
});

test('weekly keeps local time across DST', () => {
  const e = ev({ start: '2026-03-20T08:00:00Z', end: '2026-03-20T09:00:00Z', repeat: 'w:1' }); // Fri 09:00 CET
  const xs = expand([e], at('2026-03-01T00:00:00Z'), at('2026-04-20T00:00:00Z'), TZ);
  assert.deepEqual(xs.map((x) => local(x.start)), ['2026-03-20 09:00', '2026-03-27 09:00', '2026-04-03 09:00', '2026-04-10 09:00', '2026-04-17 09:00']);
  assert.ok(xs.every((x) => x.end - x.start === 36e5));
  assert.equal(xs[2].start, at('2026-04-03T07:00:00Z'));
});

test('weekly with days and interval', () => {
  const e = ev({ start: '2026-05-04T06:00:00Z', end: '2026-05-04T07:00:00Z', repeat: 'w:2:mo,th' }); // Mon 4 May
  const xs = expand([e], at('2026-05-01T00:00:00Z'), at('2026-06-01T00:00:00Z'), TZ);
  assert.deepEqual(xs.map((x) => x.date), ['2026-05-04', '2026-05-07', '2026-05-18', '2026-05-21']);
});

test('daily from far in the past starts inside the window', () => {
  const e = ev({ start: '2020-01-01T10:00:00Z', end: '2020-01-01T10:30:00Z', repeat: 'd:3' });
  const xs = expand([e], at('2026-06-01T00:00:00Z'), at('2026-06-10T00:00:00Z'), TZ);
  assert.equal(xs.length, 3);
  assert.ok(xs.every((x) => local(x.start).endsWith('11:00'))); // 10:00Z in January = 11:00 CET, kept in summer
});

test('monthly clamps to the month length', () => {
  const e = ev({ start: '2026-01-31T09:00:00Z', end: '2026-01-31T10:00:00Z', repeat: 'm:1' });
  const xs = expand([e], at('2026-01-01T00:00:00Z'), at('2026-06-01T00:00:00Z'), TZ);
  assert.deepEqual(xs.map((x) => x.date), ['2026-01-31', '2026-02-28', '2026-03-31', '2026-04-30', '2026-05-31']);
  assert.ok(xs.every((x) => local(x.start).endsWith('10:00')));
});

test('monthly on a fixed day and yearly on 29 Feb', () => {
  const m = ev({ id: 'm', start: '2026-01-10T09:00:00Z', end: '2026-01-10T10:00:00Z', repeat: 'm:2:31' });
  const xs = expand([m], at('2026-01-01T00:00:00Z'), at('2026-08-01T00:00:00Z'), TZ);
  assert.deepEqual(xs.map((x) => x.date), ['2026-01-10', '2026-01-31', '2026-03-31', '2026-05-31', '2026-07-31']);
  const y = { id: 'y', title: 'b', all_day: true, start: '2024-02-29', end: '2024-03-01', repeat: 'y:1' };
  const ys = expand([y], at('2025-01-01T00:00:00Z'), at('2029-01-01T00:00:00Z'), TZ);
  assert.deepEqual(ys.map((x) => x.date), ['2025-02-28', '2026-02-28', '2027-02-28', '2028-02-29']);
});

test('repeat_until is inclusive and exdates are skipped', () => {
  const e = ev({ start: '2026-06-01T07:00:00Z', end: '2026-06-01T08:00:00Z', repeat: 'd:1', repeat_until: '2026-06-05', exdates: ['2026-06-03'] });
  const xs = expand([e], at('2026-05-01T00:00:00Z'), at('2026-07-01T00:00:00Z'), TZ);
  assert.deepEqual(xs.map((x) => x.date), ['2026-06-01', '2026-06-02', '2026-06-04', '2026-06-05']);
  assert.deepEqual(xs.map((x) => x.key), ['e@2026-06-01', 'e@2026-06-02', 'e@2026-06-04', 'e@2026-06-05']);
});

test('all-day spans use an exclusive end and overlap the window', () => {
  const e = { id: 'a', title: 'trip', all_day: true, start: '2026-05-03', end: '2026-05-06' };
  const xs = expand([e], at('2026-05-05T10:00:00Z'), at('2026-05-05T11:00:00Z'), TZ);
  assert.equal(xs.length, 1);
  assert.equal(xs[0].endDate, '2026-05-06');
  assert.equal(xs[0].end - xs[0].start, 3 * 864e5);
  assert.equal(expand([e], zoned('2026-05-06', 0, 0, 0, TZ), zoned('2026-05-07', 0, 0, 0, TZ), TZ).length, 0);
  // A repeating multi-day all-day event shows when it started before the window.
  const r = { ...e, id: 'r', repeat: 'w:1' };
  const rs = expand([r], zoned('2026-05-12', 0, 0, 0, TZ), zoned('2026-05-13', 0, 0, 0, TZ), TZ);
  assert.deepEqual(rs.map((x) => x.date), ['2026-05-10']);
  // All-day across the DST change keeps whole local days.
  const d = { id: 'd', title: 'dst', all_day: true, start: '2026-03-28', end: '2026-03-30' };
  const [x] = expand([d], at('2026-03-01T00:00:00Z'), at('2026-04-01T00:00:00Z'), TZ);
  assert.equal(x.end - x.start, 47 * 36e5);
});

test('timed event crossing midnight and deleted events', () => {
  const e = ev({ start: '2026-05-01T20:00:00Z', end: '2026-05-02T02:00:00Z' });
  const [x] = expand([e, { ...e, id: 'z', deleted: true }], at('2026-05-01T00:00:00Z'), at('2026-05-03T00:00:00Z'), TZ);
  assert.equal(x.startDate, '2026-05-01');
  assert.equal(x.endDate, '2026-05-02');
});

test('week helpers', () => {
  assert.equal(weekStart('2026-11-19', 0), '2026-11-16');
  assert.equal(weekStart('2026-11-19', 6), '2026-11-15');
  assert.equal(weekStart('2026-11-16', 0), '2026-11-16');
  assert.equal(isoWeek('2026-01-01'), 1);
  assert.equal(isoWeek('2027-01-01'), 53);
  assert.equal(addDays('2026-02-28', 1), '2026-03-01');
});

test('an edited occurrence replaces that one occurrence of its series', () => {
  const series = ev({ id: 's', start: '2026-05-04T08:00:00Z', end: '2026-05-04T09:00:00Z', repeat: 'd:2' });
  const over = ev({ id: 'o', title: 'late', start: '2026-05-06T14:00:00Z', end: '2026-05-06T15:00:00Z',
    series_id: 's', occurrence_start: '2026-05-06T08:00:00Z' });
  const got = expand([series, over], at('2026-05-04T00:00:00Z'), at('2026-05-09T00:00:00Z'), TZ);
  assert.deepEqual(got.map((i) => `${i.ev.id} ${local(i.start)}`),
    ['s 2026-05-04 10:00', 'o 2026-05-06 16:00', 's 2026-05-08 10:00']);
  assert.equal(got[0].occ, '2026-05-04T08:00:00Z');
  assert.equal(got[1].occ, undefined);
  // all-day: the key is the date; a deleted override brings the occurrence back
  const day = ev({ id: 'd', all_day: true, start: '2026-05-04', end: '2026-05-05', repeat: 'd:1' });
  const moved = ev({ id: 'm', all_day: true, start: '2026-05-10', end: '2026-05-11', series_id: 'd', occurrence_start: '2026-05-05' });
  const days = (list) => expand(list, at('2026-05-04T00:00:00Z'), at('2026-05-06T22:00:00Z'), TZ).map((i) => `${i.ev.id} ${i.date}`);
  assert.deepEqual(days([day, moved]), ['d 2026-05-04', 'd 2026-05-06']);
  assert.deepEqual(days([day, { ...moved, deleted: true }]), ['d 2026-05-04', 'd 2026-05-05', 'd 2026-05-06']);
});
