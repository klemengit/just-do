import { test } from 'node:test';
import assert from 'node:assert/strict';
import { overlapping, stack, columns, packRow, barOrder } from '../layout.js';

const byId = (boxes) => Object.fromEntries(boxes.map((b) => [b.item.id, b]));

test('columns: separate events get one column each', () => {
  const b = byId(columns([{ id: 'a', start: 0, end: 60 }, { id: 'b', start: 60, end: 120 }]));
  assert.equal(b.a.cols, 1); assert.equal(b.b.cols, 1); assert.equal(b.b.col, 0);
});

test('columns: overlaps share a group and reuse free columns', () => {
  const b = byId(columns([
    { id: 'a', start: 0, end: 120 }, { id: 'b', start: 30, end: 60 }, { id: 'c', start: 60, end: 90 }, { id: 'd', start: 200, end: 230 },
  ]));
  assert.deepEqual([b.a.col, b.b.col, b.c.col], [0, 1, 1]);
  assert.equal(b.a.cols, 2); assert.equal(b.c.cols, 2);
  assert.equal(b.d.cols, 1);
});

test('columns: span stretches over a free column to the right', () => {
  const b = byId(columns([
    { id: 'a', start: 0, end: 60 }, { id: 'b', start: 10, end: 30 }, { id: 'c', start: 20, end: 120 }, { id: 'e', start: 40, end: 50 },
  ]));
  assert.equal(b.a.cols, 3);
  assert.equal(b.b.col, 1); assert.equal(b.c.col, 2); assert.equal(b.e.col, 1);
  assert.equal(b.b.span, 1);
});

test('columns: minLen makes short events overlap', () => {
  const b = byId(columns([{ id: 'a', start: 0, end: 5 }, { id: 'b', start: 10, end: 20 }], 30));
  assert.equal(b.a.cols, 2);
});

test('stack: separate events are full width', () => {
  const b = byId(stack([{ id: 'a', start: 0, end: 60 }, { id: 'b', start: 60, end: 120 }]));
  assert.deepEqual([b.a.left, b.a.width, b.b.left, b.b.width], [0, 1, 0, 1]);
});

test('stack: events starting together split the width', () => {
  const b = byId(stack([{ id: 'a', start: 0, end: 120 }, { id: 'b', start: 10, end: 90 }]));
  assert.deepEqual([b.a.left, b.a.width, b.b.left, b.b.width], [0, 0.5, 0.5, 0.5]);
});

test('stack: a later start cascades on top, even for two events', () => {
  const b = byId(stack([{ id: 'a', start: 0, end: 120 }, { id: 'b', start: 60, end: 100 }]));
  assert.deepEqual([b.a.left, b.a.width], [0, 1]);
  assert.deepEqual([b.b.left, b.b.width], [0.25, 0.75]);
  assert.ok(b.b.z > b.a.z && b.a.overlap && b.b.overlap);
});

test('stack: an event expands right over free columns', () => {
  const b = byId(stack([{ id: 'a', start: 0, end: 60 }, { id: 'b', start: 10, end: 30 }, { id: 'c', start: 20, end: 120 }, { id: 'e', start: 40, end: 50 }]));
  assert.ok(Math.abs(b.b.width - 1 / 3) < 1e-9 || b.b.width > 1 / 3); // never narrower than a column
  assert.ok(b.c.left + b.c.width <= 1 + 1e-9);
});

test('stack: three staggered starts cascade to the right edge, later on top, last keeps half', () => {
  const b = byId(stack([{ id: 'a', start: 0, end: 120 }, { id: 'b', start: 30, end: 100 }, { id: 'c', start: 60, end: 90 }]));
  assert.deepEqual([b.a.left, b.b.left, b.c.left], [0, 0.25, 0.5]);
  for (const x of Object.values(b)) assert.ok(Math.abs(x.left + x.width - 1) < 1e-9);
  assert.ok(b.a.z < b.b.z && b.b.z < b.c.z);
});

test('overlapping: only real time overlaps, not the item itself or long items', () => {
  const x = { key: 'a', start: 60, end: 120 };
  const r = overlapping(x, [x, { key: 'b', start: 90, end: 150 }, { key: 'c', start: 120, end: 180 }, { key: 'd', start: 0, end: 60 },
    { key: 'e', start: 0, end: 1000, long: true }, { key: 'f', start: 30, end: 70 }, { key: 'g', start: 100, end: 100 }]);
  assert.deepEqual(r.map((o) => o.key), ['f', 'b', 'g']);
  assert.deepEqual(overlapping({ key: 'z', start: 0, end: 5, long: true }, [{ key: 'b', start: 0, end: 5 }]), []);
});

test('stack: no sliver while room is free beside an event', () => {
  // a is alone for 0-60, then b and c overlap it later: a still keeps a real width
  const b = byId(stack([{ id: 'a', start: 0, end: 200 }, { id: 'b', start: 100, end: 150 }]));
  assert.ok(b.a.width >= 0.5);
  const free = byId(stack([{ id: 'a', start: 0, end: 60 }, { id: 'b', start: 0, end: 200 }, { id: 'c', start: 100, end: 150 }]));
  assert.ok(free.a.width >= 0.5);
});

test('packRow: multi-day bars keep one lane', () => {
  const items = [{ id: 'long', c0: 1, c1: 4 }, { id: 'x', c0: 0, c1: 1 }, { id: 'y', c0: 2, c1: 2 }].map((x) => ({ ...x, all_day: true, start: 0 }));
  const { bars, more, lanes } = packRow(items.sort(barOrder), 7);
  const lane = Object.fromEntries(bars.map((b) => [b.item.id, b.lane]));
  assert.deepEqual(lane, { x: 0, long: 1, y: 0 });
  assert.equal(lanes, 2);
  assert.deepEqual(more, [0, 0, 0, 0, 0, 0, 0]);
});

test('packRow: overflow keeps max-1 lanes and counts the rest', () => {
  const items = [0, 1, 2, 3].map((i) => ({ id: 'e' + i, c0: 2, c1: 2 }));
  items.push({ id: 'w', c0: 0, c1: 6 });
  const { bars, more } = packRow(items, 7, 3);
  assert.deepEqual(bars.map((b) => b.item.id), ['e0', 'e1']);
  // e2, e3 hidden in cell 2; the week bar (lane 4) is hidden everywhere it would not fit.
  assert.equal(more[2], 3);
  assert.equal(more[0], 1);
});

test('packRow: clips to the row', () => {
  const { bars } = packRow([{ id: 'a', c0: -3, c1: 2 }, { id: 'b', c0: 5, c1: 9 }, { id: 'c', c0: 8, c1: 9 }], 7);
  assert.deepEqual(bars.map((b) => [b.c0, b.c1]), [[0, 2], [5, 6]]);
});
