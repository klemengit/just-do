import { test } from 'node:test';
import assert from 'node:assert/strict';
import { planQuick, describePlan, planToState } from '../quickadd.js';

const NOW = new Date(2026, 10, 18, 14, 20); // Wed 18 Nov 2026, 14:20

test('day and time: one hour', () => {
  const p = planQuick('Dentist monday 5pm', NOW);
  assert.deepEqual([p.title, p.sd, p.ed, p.stime, p.etime, p.allDay], ['Dentist', '2026-11-23', '2026-11-23', '17:00', '18:00', false]);
  assert.equal(describePlan(p), 'Mon 23 Nov, 17:00–18:00');
});

test('range: start to until', () => {
  const p = planQuick('Dentist monday 5-6pm', NOW);
  assert.deepEqual([p.stime, p.etime], ['17:00', '18:00']);
  const q = planQuick('Workshop tomorrow 9:30-11', NOW);
  assert.deepEqual([q.sd, q.stime, q.etime], ['2026-11-19', '09:30', '11:00']);
});

test('hour without am/pm: 1 to 6 is the afternoon', () => {
  const p = planQuick('Dentist monday at 3', NOW);
  assert.deepEqual([p.sd, p.stime, p.etime], ['2026-11-23', '15:00', '16:00']);
  const q = planQuick('Dentist monday 5-6', NOW);
  assert.deepEqual([q.stime, q.etime], ['17:00', '18:00']);
  assert.equal(planQuick('Dentist monday at 03:00', NOW).stime, '03:00');
});

test('date only: all day', () => {
  const p = planQuick('Holiday 3 dec', NOW);
  assert.equal(p.allDay, true);
  assert.deepEqual([p.sd, p.ed], ['2026-12-03', '2026-12-03']);
  assert.equal(describePlan(p), 'Thu 3 Dec · all day');
});

test('no date phrase: next full hour today, 1 hour', () => {
  const p = planQuick('Call mum', NOW);
  assert.deepEqual([p.title, p.sd, p.stime, p.etime, p.allDay, p.phrase], ['Call mum', '2026-11-18', '15:00', '16:00', false, null]);
});

test('no date phrase at 23:30: next full hour is after midnight', () => {
  const p = planQuick('Call mum', new Date(2026, 10, 18, 23, 30));
  assert.deepEqual([p.sd, p.stime, p.ed, p.etime], ['2026-11-19', '00:00', '2026-11-19', '01:00']);
});

test('time that runs past midnight spans two days', () => {
  const p = planQuick('Party tomorrow 23:00-01:00', NOW);
  assert.ok(p.ed >= p.sd);
  assert.match(describePlan(p), /^Thu 19 Nov, 23:00/);
});

test('phrase range and state', () => {
  const t = 'Dentist monday 5pm';
  const p = planQuick(t, NOW);
  assert.equal(t.slice(p.start, p.end), 'monday 5pm');
  assert.deepEqual(planToState(p, 'c1'), { title: 'Dentist', all_day: false, sd: '2026-11-23', ed: '2026-11-23', stime: '17:00', etime: '18:00', cal: 'c1' });
});
