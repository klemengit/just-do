import { test } from 'node:test';
import assert from 'node:assert/strict';
import { isNativeMove, moveTargets, withLinks, movingAway, cycle, NO_SERIES, NO_GUESTS } from '../move.js';

const loc = (id) => ({ id, kind: 'local' });
const g = (id, source_id) => ({ id, kind: 'google', source_id });
const dav = { id: 'd1', kind: 'caldav', source_id: 's3' };
const ics = { id: 'o1', kind: 'ics' };
const ALL = [loc('l1'), loc('l2'), g('g1', 's1'), g('g2', 's1'), g('g3', 's2'), dav, ics];
const ids = (r) => r.cals.map((c) => c.id);

test('native moves: local to local, one Google account, same calendar; the rest is a copy', () => {
  assert.ok(isNativeMove(loc('l1'), loc('l2')));
  assert.ok(isNativeMove(g('g1', 's1'), g('g2', 's1')));
  assert.ok(!isNativeMove(g('g1', 's1'), g('g3', 's2')));
  assert.ok(!isNativeMove(loc('l1'), g('g1', 's1')));
  assert.ok(!isNativeMove(dav, { ...dav, id: 'd2' }));
  assert.ok(isNativeMove(dav, dav));
  assert.ok(!isNativeMove(g('g1', 's1'), ics));
});

test('a single event can go to every calendar', () => {
  const r = moveTargets({ here: loc('l1'), cals: ALL, attendees: null, repeating: false });
  assert.deepEqual(ids(r), ['l1', 'l2', 'g1', 'g2', 'g3', 'd1', 'o1']);
  assert.equal(r.note, null);
});

test('a repeating event keeps its native moves and says why there are no more', () => {
  const r = moveTargets({ here: loc('l1'), cals: ALL, attendees: null, repeating: true });
  assert.deepEqual(ids(r), ['l1', 'l2']);
  assert.equal(r.note, NO_SERIES);
  const s = moveTargets({ here: g('g1', 's1'), cals: ALL, attendees: [], repeating: true });
  assert.deepEqual(ids(s), ['g1', 'g2']);
});

test('an event with guests keeps its native moves and says why', () => {
  const r = moveTargets({ here: g('g1', 's1'), cals: ALL, attendees: [{ email: 'a@b.c' }], repeating: false });
  assert.deepEqual(ids(r), ['g1', 'g2']);
  assert.equal(r.note, NO_GUESTS);
});

test('no line when there is nothing else to offer', () => {
  const r = moveTargets({ here: dav, cals: [dav, loc('l1')], attendees: null, repeating: true });
  assert.deepEqual(ids(r), ['d1']);
  assert.equal(r.note, NO_SERIES);
  const only = moveTargets({ here: dav, cals: [dav], attendees: null, repeating: true });
  assert.equal(only.note, null);
});

test('links go into the notes when the target cannot store them', () => {
  const ev = { meeting_url: 'https://meet.example/x', url: 'https://example.org/e', location: '' };
  assert.equal(withLinks('Agenda', ev, loc('l1')), 'Agenda');
  assert.equal(withLinks('Agenda', ev, g('g1', 's1')), 'Agenda\nhttps://meet.example/x\nhttps://example.org/e');
  assert.equal(withLinks('', ev, dav), 'https://meet.example/x\nhttps://example.org/e');
  assert.equal(withLinks('Join https://meet.example/x', ev, dav), 'Join https://meet.example/x\nhttps://example.org/e');
  assert.equal(withLinks('n', { meeting_url: null, url: null }, dav), 'n');
});

test('originals of a pending move are hidden until the copy fails or is gone', () => {
  const evs = [
    { id: 'a', move_from: 'o1' },
    { id: 'b', move_from: 'o2', sync_error: 'Move not finished' },
    { id: 'c', move_from: 'o3', deleted: true },
    { id: 'd', move_from: null },
  ];
  assert.deepEqual([...movingAway(evs)], ['o1']);
});

test('cycle wraps in both directions', () => {
  assert.equal(cycle(['a', 'b', 'c'], 'a', 1), 'b');
  assert.equal(cycle(['a', 'b', 'c'], 'c', 1), 'a');
  assert.equal(cycle(['a', 'b', 'c'], 'a', -1), 'c');
  assert.equal(cycle(['a', 'b', 'c'], 'zz', 1), 'a');
  assert.equal(cycle([], 'a', 1), null);
});
