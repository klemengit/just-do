import { test } from 'node:test';
import assert from 'node:assert/strict';
import { parseDate, searchEvents, fold } from '../search.js';

const TZ = 'Europe/Ljubljana';
const TODAY = '2026-11-17'; // a Tuesday
const NOW = Date.parse('2026-11-17T12:00:00Z');

test('parseDate: relative words', () => {
  const p = (q) => parseDate(q, TODAY);
  assert.equal(p('today'), '2026-11-17');
  assert.equal(p('Tomorrow'), '2026-11-18');
  assert.equal(p('next monday'), '2026-11-23');
  assert.equal(p('next tuesday'), '2026-11-24');
  assert.equal(p('last fri'), '2026-11-13');
  assert.equal(p('friday'), '2026-11-20');
  assert.equal(p('next week'), '2026-11-23');
  assert.equal(p('this week'), '2026-11-16');
  assert.equal(p('next month'), '2026-12-01');
  assert.equal(p('last month'), '2026-10-01');
  assert.equal(p('next year'), '2027-01-01');
});

test('parseDate: dates', () => {
  const p = (q) => parseDate(q, TODAY);
  assert.equal(p('dec 5'), '2026-12-05');
  assert.equal(p('5 december'), '2026-12-05');
  assert.equal(p('december 5 2027'), '2027-12-05');
  assert.equal(p('5.12.'), '2026-12-05');
  assert.equal(p('5.12.2027'), '2027-12-05');
  assert.equal(p('2026-06-15'), '2026-06-15');
  assert.equal(p('june 2027'), '2027-06-01');
  assert.equal(p('june'), '2027-06-01');
  assert.equal(p('2030'), '2030-01-01');
});

test('parseDate: ordinary words and impossible dates are not dates', () => {
  const p = (q) => parseDate(q, TODAY);
  for (const q of ['dentist', 'ma', 'feb 31', '31.2.', 'meeting 5', 'mon day', '']) assert.equal(p(q), null, q);
});

const cals = new Map([['c1', { id: 'c1', name: 'Family' }], ['c2', { id: 'c2', name: 'Work' }]]);
const ev = (o) => ({ id: 'e', calendar_id: 'c1', title: 'x', all_day: false, tz: TZ, notes: '', location: '', ...o });

test('searchEvents: fields, accents, all words, split upcoming/past', () => {
  const evs = [
    ev({ id: 'a', title: 'Zobozdravnik', start: '2026-12-01T08:00:00Z', end: '2026-12-01T09:00:00Z' }),
    ev({ id: 'b', title: 'Lunch', location: 'Čebelica café', start: '2026-11-01T10:00:00Z', end: '2026-11-01T11:00:00Z' }),
    ev({ id: 'c', title: 'Notes', notes: 'bring the cebelica report', start: '2026-11-20T10:00:00Z', end: '2026-11-20T11:00:00Z' }),
    ev({ id: 'd', title: 'Sprint', calendar_id: 'c2', start: '2026-11-18T10:00:00Z', end: '2026-11-18T11:00:00Z' }),
    ev({ id: 'e', title: 'Gone', deleted: true, start: '2026-11-20T10:00:00Z', end: '2026-11-20T11:00:00Z' }),
  ];
  const s = (q) => searchEvents(evs, cals, q, NOW, TZ);
  assert.deepEqual(s('cebelica').upcoming.map((x) => x.ev.id), ['c']);
  assert.deepEqual(s('cebelica').past.map((x) => x.ev.id), ['b']);
  assert.deepEqual(s('work').upcoming.map((x) => x.ev.id), ['d']); // calendar name
  assert.deepEqual(s('sprint work').upcoming.map((x) => x.ev.id), ['d']);
  assert.deepEqual(s('sprint family').upcoming, []);
  assert.deepEqual(s('gone').upcoming, []); // deleted
  assert.deepEqual(s('s').upcoming, []); // one letter is too short
});

test('searchEvents: a repeating event shows its next occurrence, an ended one its last', () => {
  const weekly = ev({ id: 'w', title: 'Standup', start: '2026-11-03T08:00:00Z', end: '2026-11-03T08:30:00Z', repeat: 'w:1' }); // Tuesdays
  const r = searchEvents([weekly], cals, 'standup', NOW, TZ);
  assert.equal(r.upcoming.length, 1);
  assert.equal(r.upcoming[0].date, '2026-11-24'); // today's ended at 09:30 local
  assert.equal(r.past.length, 0);
  const ended = ev({ ...weekly, repeat_until: '2026-11-10' });
  const e = searchEvents([ended], cals, 'standup', NOW, TZ);
  assert.equal(e.upcoming.length, 0);
  assert.equal(e.past[0].date, '2026-11-10');
});
