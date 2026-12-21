// Unit tests for web/todo/dates.js. Run: node web/tests/dates.test.mjs
import assert from 'node:assert/strict';
import { findDates, parseDate, stripPhrase } from '../todo/dates.js';

const NOW = new Date(2026, 10, 16, 10, 30); // Monday 16 Nov 2026, 10:30 local
let n = 0;
const hm = (d) => d && `${String(d.getHours()).padStart(2, '0')}:${String(d.getMinutes()).padStart(2, '0')}`;
const ymd = (d) => `${d.getFullYear()}-${String(d.getMonth() + 1).padStart(2, '0')}-${String(d.getDate()).padStart(2, '0')}`;
function t(text, phrase, due, time = null) {
  const m = parseDate(text, NOW);
  assert.ok(m, `no match in "${text}"`);
  assert.equal(m.phrase, phrase, text);
  assert.equal(m.due, due, text);
  assert.equal(m.remind ? hm(m.remind) : null, time, text);
  n++;
}
function none(text) { assert.equal(parseDate(text, NOW), null, text); n++; }

t('Call mum today', 'today', '2026-11-16');
t('Dinner tonight', 'tonight', '2026-11-16');
t('x tomorrow', 'tomorrow', '2026-11-17');
t('x tmr', 'tmr', '2026-11-17');
t('Call mum tomorrow at 9', 'tomorrow at 9', '2026-11-17', '09:00');
t('Call mum Tomorrow At 9', 'Tomorrow At 9', '2026-11-17', '09:00');
t('x monday', 'monday', '2026-11-23'); // today is Monday: the next one
t('x mon', 'mon', '2026-11-23');
t('x wed', 'wed', '2026-11-18');
t('x next friday', 'next friday', '2026-11-20');
t('fri 17:00', 'fri 17:00', '2026-11-20', '17:00');
t('Meeting 14.jan 16:00', '14.jan 16:00', '2027-01-14', '16:00');
t('Meeting 14. jan 16:00', '14. jan 16:00', '2027-01-14', '16:00');
none('v14.jan');
t('x in 3 days', 'in 3 days', '2026-11-19');
t('x in 2 weeks', 'in 2 weeks', '2026-11-30');
t('x in 2 hours', 'in 2 hours', '2026-11-16', '12:30');
t('x in 30 min', 'in 30 min', '2026-11-16', '11:00');
t('x in 14 hours', 'in 14 hours', '2026-11-17', '00:30');
t('x next week', 'next week', '2026-11-23');
t('x 21 nov', '21 nov', '2026-11-21');
t('x nov 21', 'nov 21', '2026-11-21');
t('x 21st November', '21st November', '2026-11-21');
t('x 21.11.', '21.11.', '2026-11-21');
t('x 21/11', '21/11', '2026-11-21');
t('x 3 nov', '3 nov', '2027-11-03'); // already past this year
t('x 21.11.2027', '21.11.2027', '2027-11-21');
t('x at 5pm', 'at 5pm', '2026-11-16', '17:00');
t('x 5:30pm', '5:30pm', '2026-11-16', '17:30');
t('x 17:30', '17:30', '2026-11-16', '17:30');
t('x at 9', 'at 9', '2026-11-17', '09:00'); // 9:00 is past today: tomorrow
t('x at 11', 'at 11', '2026-11-16', '11:00');
t('x 9am', '9am', '2026-11-17', '09:00');
t('x noon', 'noon', '2026-11-16', '12:00');
t('x tomorrow noon', 'tomorrow noon', '2026-11-17', '12:00');
t('x at 5pm tomorrow', 'at 5pm tomorrow', '2026-11-17', '17:00');
t('x tomorrow, 8:15', 'tomorrow, 8:15', '2026-11-17', '08:15');
t('x 21 nov at 5pm', '21 nov at 5pm', '2026-11-21', '17:00');
t('x tonight at 8', 'tonight at 8', '2026-11-16', '20:00');
t('x today at 9', 'today at 9', '2026-11-16', '09:00'); // explicit today stays today
t('Pay rent on the 1st tomorrow', 'tomorrow', '2026-11-17');

none('monogram');
none('Sunday'.slice(0, 0) + 'sunny day');
none('meet at the pub');
none('at');
none('Buy 2 at the shop');
none('1.5 kg flour');
none('tomorrowland');
none('Satisfy the client');
none('Wednesdays are busy'.replace('Wednesdays', 'Wedding'));
none('32 nov');
none('31.2.');
none('in 3 dayz');
none('x 25:00');

// two phrases: first one wins; dropping it exposes the next
let all = findDates('Call tomorrow and friday', NOW);
assert.equal(all.length, 2); n++;
assert.equal(parseDate('Call tomorrow and friday', NOW, new Set(['tomorrow'])).phrase, 'friday'); n++;

// strip
const s = (text) => stripPhrase(text, parseDate(text, NOW));
assert.equal(s('Call mum tomorrow at 9'), 'Call mum'); n++;
assert.equal(s('Call tomorrow at 9 mum'), 'Call mum'); n++;
assert.equal(s('tomorrow'), 'tomorrow'); n++; // nothing left: keep the text
assert.equal(s('  Pay   fri 17:00  rent '), 'Pay rent'); n++;
assert.equal(s('Dentist tom 3pm'), 'Dentist'); n++;
t('Dentist tom 3pm', 'tom 3pm', '2026-11-17', '15:00');
t('x tom', 'tom', '2026-11-17');
none('Call Tom');
none('Buy tomatoes');
// time ranges
function r(text, phrase, due, from, to) {
  const m = parseDate(text, NOW);
  assert.ok(m, `no match in "${text}"`);
  assert.equal(m.phrase, phrase, text);
  assert.equal(m.due, due, text);
  assert.equal(hm(m.remind), from, text);
  assert.equal(hm(m.until), to, text);
  assert.equal(ymd(m.until), due, text);
  n++;
}
r('Dentist monday 5-6pm', 'monday 5-6pm', '2026-11-23', '17:00', '18:00');
r('x tomorrow 5pm-6pm', 'tomorrow 5pm-6pm', '2026-11-17', '17:00', '18:00');
r('x tomorrow 5 - 6 pm', 'tomorrow 5 - 6 pm', '2026-11-17', '17:00', '18:00');
r('x fri 17:00-18:30', 'fri 17:00-18:30', '2026-11-20', '17:00', '18:30');
r('x fri 17-18', 'fri 17-18', '2026-11-20', '17:00', '18:00');
r('x at 17-18', 'at 17-18', '2026-11-16', '17:00', '18:00');
r('x from 17-18', 'from 17-18', '2026-11-16', '17:00', '18:00');
r('x tomorrow from 5 to 6pm', 'tomorrow from 5 to 6pm', '2026-11-17', '17:00', '18:00');
r('x tomorrow 9:30-11am', 'tomorrow 9:30-11am', '2026-11-17', '09:30', '11:00');
r('x tomorrow 11-1pm', 'tomorrow 11-1pm', '2026-11-17', '11:00', '13:00');
r('x tomorrow 5pm-6', 'tomorrow 5pm-6', '2026-11-17', '17:00', '18:00');
r('x 21 nov 2-3pm', '21 nov 2-3pm', '2026-11-21', '14:00', '15:00');
assert.equal(parseDate('Call tomorrow at 9', NOW).until, null); n++;
assert.equal(parseDate('x tomorrow', NOW).until, null); n++;
assert.equal(s('Dentist monday 5-6pm'), 'Dentist'); n++;
assert.equal(s('Dentist 5-6pm monday ok'), 'Dentist ok'); n++;
assert.equal(hm(parseDate('x tonight 7-9', NOW).until), '21:00'); n++;
none('Buy 2-3 items');
none('Read page 5-6');
none('Score 3-1');
none('Buy 2 to 3 items');
assert.equal(parseDate('Pages 21-22 nov', NOW).remind, null); n++; // date only, no time range

// hours without am/pm: no leading zero, 1 to 11. 1 to 6 are the afternoon, 7 to 11 stay, the rest is literal
t('x at 3', 'at 3', '2026-11-16', '15:00');
t('x at 6', 'at 6', '2026-11-16', '18:00');
t('x at 7', 'at 7', '2026-11-17', '07:00'); // 7:00 is past today: tomorrow
t('x at 10', 'at 10', '2026-11-17', '10:00'); // 10:00 is past at 10:30
t('x at 03', 'at 03', '2026-11-17', '03:00');
t('x at 03:00', 'at 03:00', '2026-11-17', '03:00');
t('x 3:30', '3:30', '2026-11-16', '15:30');
t('x 03:30', '03:30', '2026-11-17', '03:30');
t('x at 12', 'at 12', '2026-11-16', '12:00');
t('x at 15', 'at 15', '2026-11-16', '15:00');
t('x at 0', 'at 0', '2026-11-17', '00:00');
t('x tomorrow at 3', 'tomorrow at 3', '2026-11-17', '15:00');
t('x tomorrow at 03:00', 'tomorrow at 03:00', '2026-11-17', '03:00');
t('x fri 5:15', 'fri 5:15', '2026-11-20', '17:15');
t('x at 3pm', 'at 3pm', '2026-11-16', '15:00');
t('x at 3am', 'at 3am', '2026-11-17', '03:00');
t('x tonight at 3', 'tonight at 3', '2026-11-16', '15:00');
t('x at 3 tomorrow', 'at 3 tomorrow', '2026-11-17', '15:00');
// ranges: the start hour decides, the end follows when it is ambiguous too
r('x from 3 to 5', 'from 3 to 5', '2026-11-16', '15:00', '17:00');
r('x tomorrow 5-6', 'tomorrow 5-6', '2026-11-17', '17:00', '18:00');
r('x tomorrow 5:00-6:30', 'tomorrow 5:00-6:30', '2026-11-17', '17:00', '18:30');
r('x tomorrow 5-9', 'tomorrow 5-9', '2026-11-17', '17:00', '21:00');
r('x tomorrow 9-11', 'tomorrow 9-11', '2026-11-17', '09:00', '11:00');
r('x tomorrow 5-17', 'tomorrow 5-17', '2026-11-17', '05:00', '17:00'); // end is literal: nothing shifts
r('x tomorrow 5-12', 'tomorrow 5-12', '2026-11-17', '05:00', '12:00');
r('x tomorrow 05-6', 'tomorrow 05-6', '2026-11-17', '05:00', '06:00');
r('x tomorrow 5-06', 'tomorrow 5-06', '2026-11-17', '05:00', '06:00');
r('x tomorrow 5-6pm', 'tomorrow 5-6pm', '2026-11-17', '17:00', '18:00');
// alt: the other reading as explicit 24-hour text, only for a single ambiguous hour
const alt = (text) => parseDate(text, NOW)?.alt ?? null;
assert.equal(alt('x at 3'), 'at 03:00'); n++;
assert.equal(alt('x tomorrow at 9'), 'tomorrow at 21:00'); n++;
assert.equal(alt('x 3:30'), '03:30'); n++;
assert.equal(alt('x at 3 tomorrow'), 'at 03:00 tomorrow'); n++;
assert.equal(alt('x tomorrow, 8:15'), 'tomorrow, 20:15'); n++;
assert.equal(alt('x @ 10'), '@ 22:00'); n++;
for (const a of ['at 03:00', 'at 3pm', 'at 15', 'tomorrow at 03:00', 'at 12', 'noon', 'tonight at 8', 'x tomorrow 5-6', 'tomorrow', 'in 2 hours']) assert.equal(alt(`x ${a}`), null, a), n++;
// the alt text parses to the other time and has no alt itself
for (const [text, other] of [['x at 3', '03:00'], ['x tomorrow at 9', '21:00'], ['x 3:30', '03:30'], ['x fri 11:15', '23:15']]) {
  const m = parseDate(text, NOW), m2 = parseDate(text.slice(0, m.start) + m.alt + text.slice(m.end), NOW);
  assert.equal(hm(m2.remind), other, text);
  assert.equal(m2.alt, null, text);
  assert.notEqual(hm(m.remind), hm(m2.remind), text);
  n++;
}

assert.equal(ymd(NOW), '2026-11-16'); n++;
console.log(`dates: ${n} checks passed`);
