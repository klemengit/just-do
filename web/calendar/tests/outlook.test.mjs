import { test } from 'node:test';
import assert from 'node:assert/strict';
import { outlookUrl, outlookDay } from '../outlook.js';

const B = 'https://outlook.office.com/calendar/0/deeplink/compose?';

test('timed event: local wall time, no offset, spaces as %20', () => {
  const u = outlookUrl({ title: 'Team lunch', allDay: false, sd: '2026-12-22', ed: '2026-12-22', stime: '09:00', etime: '10:00', location: 'Cafe', notes: 'Bring slides' });
  assert.equal(u, `${B}subject=Team%20lunch&startdt=2026-12-22T09:00:00&enddt=2026-12-22T10:00:00&location=Cafe&body=Bring%20slides&allday=false`);
  assert.ok(!u.includes('+'));
});

test('empty location and notes are left out', () => {
  const u = outlookUrl({ title: 'A', allDay: false, sd: '2026-12-22', ed: '2026-12-22', stime: '09:00', etime: '10:00', location: '', notes: '' });
  assert.ok(!u.includes('location=') && !u.includes('body='));
});

test('all day: end is the day after the last day', () => {
  const u = outlookUrl({ title: 'Holiday', allDay: true, sd: '2026-12-24', ed: '2026-12-24', stime: '09:00', etime: '10:00' });
  assert.equal(u, `${B}subject=Holiday&startdt=2026-12-24&enddt=2026-12-25&allday=true`);
});

test('multi-day all day, month and year rollover, leap day', () => {
  assert.ok(outlookUrl({ title: 'x', allDay: true, sd: '2026-12-30', ed: '2026-12-31' }).includes('startdt=2026-12-30&enddt=2027-01-01'));
  assert.ok(outlookUrl({ title: 'x', allDay: true, sd: '2028-02-28', ed: '2028-02-28' }).includes('enddt=2028-02-29'));
  assert.ok(outlookUrl({ title: 'x', allDay: true, sd: '2026-02-27', ed: '2026-02-28' }).includes('enddt=2026-03-01'));
});

test('multi-day timed event keeps both dates', () => {
  const u = outlookUrl({ title: 'Trip', allDay: false, sd: '2026-12-22', ed: '2026-12-24', stime: '22:30', etime: '06:15' });
  assert.ok(u.includes('startdt=2026-12-22T22:30:00&enddt=2026-12-24T06:15:00'));
});

test('special characters are encoded', () => {
  const u = outlookUrl({ title: 'Čšž & a+b #1', allDay: false, sd: '2026-12-22', ed: '2026-12-22', stime: '09:00', etime: '10:00', location: 'A&B', notes: 'line1\nline2 = x' });
  const q = new URL(u).searchParams;
  assert.equal(q.get('subject'), 'Čšž & a+b #1');
  assert.equal(q.get('location'), 'A&B');
  assert.equal(q.get('body'), 'line1\nline2 = x');
  assert.ok(u.includes('subject=%C4%8C%C5%A1%C5%BE%20%26%20a%2Bb%20%231'));
  assert.ok(u.includes('body=line1%0Aline2%20%3D%20x'));
  assert.equal(u.split('#').length, 1);
});

test('day link: no zero padding', () => {
  assert.equal(outlookDay('2026-12-21'), 'https://outlook.office.com/calendar/view/day/2026/12/21');
  assert.equal(outlookDay('2027-01-05'), 'https://outlook.office.com/calendar/view/day/2027/1/5');
});
