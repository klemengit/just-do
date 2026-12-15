import { test } from 'node:test';
import assert from 'node:assert/strict';
import { snap, createRange, moveRange, resizeEnd, shiftTimed } from '../drag.js';

test('snap: nearest 15 minutes', () => {
  assert.equal(snap(7), 0); assert.equal(snap(8), 15); assert.equal(snap(-8), -15); assert.equal(snap(100), 105);
});

test('createRange: rounds outwards, either direction, at least 15 minutes', () => {
  assert.deepEqual(createRange(603, 655), { start: 600, end: 660 });
  assert.deepEqual(createRange(655, 603), { start: 600, end: 660 });
  assert.deepEqual(createRange(600, 600), { start: 600, end: 615 });
  assert.deepEqual(createRange(601, 602), { start: 600, end: 615 });
});

test('createRange: stays inside the day', () => {
  assert.deepEqual(createRange(-50, 20), { start: 0, end: 30 });
  assert.deepEqual(createRange(1430, 1500), { start: 1425, end: 1440 });
  assert.deepEqual(createRange(1440, 1440), { start: 1425, end: 1440 });
});

test('moveRange: keeps the length, snaps the shift, clamps to the day', () => {
  assert.deepEqual(moveRange(600, 660, 22), { start: 615, end: 675 });
  assert.deepEqual(moveRange(605, 665, 0), { start: 605, end: 665 }); // no shift, no rounding of the start
  assert.deepEqual(moveRange(60, 120, -500), { start: 0, end: 60 });
  assert.deepEqual(moveRange(1380, 1430, 300), { start: 1390, end: 1440 });
});

test('resizeEnd: snaps, minimum 15 minutes, at most midnight, end stays after start', () => {
  assert.deepEqual(resizeEnd(600, 660, 40), { start: 600, end: 705 });
  assert.deepEqual(resizeEnd(600, 660, -500), { start: 600, end: 615 });
  assert.deepEqual(resizeEnd(1400, 1420, 500), { start: 1400, end: 1440 });
  assert.deepEqual(resizeEnd(1435, 1438, -30), { start: 1435, end: 1440 });
});

test('shiftTimed: moves start and end together, keeping the length', () => {
  const ev = { start: '2026-03-10T10:00:00Z', end: '2026-03-10T11:30:00Z', tz: 'UTC' };
  assert.deepEqual(shiftTimed(ev, { minutes: 45 }, 'UTC'), { start: '2026-03-10T10:45:00Z', end: '2026-03-10T12:15:00Z' });
  assert.deepEqual(shiftTimed(ev, { days: 2, minutes: -600 }, 'UTC'), { start: '2026-03-12T00:00:00Z', end: '2026-03-12T01:30:00Z' });
  assert.deepEqual(shiftTimed(ev, { days: 1 }, 'UTC'), { start: '2026-03-11T10:00:00Z', end: '2026-03-11T11:30:00Z' });
});

test('shiftTimed: resize changes only the end', () => {
  const ev = { start: '2026-03-10T10:00:00Z', end: '2026-03-10T11:00:00Z', tz: 'UTC' };
  assert.deepEqual(shiftTimed(ev, { lenMin: 30 }, 'UTC'), { start: '2026-03-10T10:00:00Z', end: '2026-03-10T11:30:00Z' });
});

test('shiftTimed: wall time in the event zone survives a DST change', () => {
  // 09:00 in Ljubljana on 27 Mar 2027 (UTC+1); moving it one day lands after the switch (UTC+2).
  const ev = { start: '2027-03-27T08:00:00Z', end: '2027-03-27T09:00:00Z', tz: 'Europe/Ljubljana' };
  assert.deepEqual(shiftTimed(ev, { days: 1 }, 'Europe/Ljubljana'), { start: '2027-03-28T07:00:00Z', end: '2027-03-28T08:00:00Z' });
});

test('shiftTimed: uses the event zone, not the viewer zone, for the series base', () => {
  const ev = { start: '2026-01-05T23:30:00Z', end: '2026-01-06T00:30:00Z', tz: 'Europe/Ljubljana' }; // 00:30 on 6 Jan there
  assert.deepEqual(shiftTimed(ev, { minutes: -60 }, 'America/New_York'), { start: '2026-01-05T22:30:00Z', end: '2026-01-05T23:30:00Z' });
});
