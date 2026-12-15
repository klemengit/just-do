import { test } from 'node:test';
import assert from 'node:assert/strict';
import { fitH, clampH, defaultH, zoomAt, hourStep, wheelScale, MIN_H, MAX_H } from '../zoom.js';

test('clampH: keeps 20 to 160', () => {
  assert.equal(clampH(5), MIN_H); assert.equal(clampH(999), MAX_H); assert.equal(clampH(50), 50);
});

test('defaultH: screen based, 36 to 64', () => {
  assert.equal(defaultH(300), 36); assert.equal(defaultH(1000), 64); assert.equal(defaultH(616), 56);
});

test('zoomAt: the time under the point stays under the point', () => {
  const a = { H: 50, scale: 2, top: 300, off: 8, y: 200 };
  const r = zoomAt(a);
  assert.equal(r.H, 100);
  assert.ok(Math.abs((a.top + a.y - a.off) / a.H - (r.top + a.y - a.off) / r.H) < 1e-9);
});

test('zoomAt: a moving midpoint carries the time with it', () => {
  const r = zoomAt({ H: 40, scale: 1.5, top: 100, off: 8, y: 250, y2: 220 });
  const hourBefore = (100 + 250 - 8) / 40, hourAfter = (r.top + 220 - 8) / r.H;
  assert.ok(Math.abs(hourBefore - hourAfter) < 1e-9);
});

test('zoomAt: limits and no negative scroll', () => {
  assert.equal(zoomAt({ H: 150, scale: 3, top: 0, off: 8, y: 0 }).H, MAX_H);
  const r = zoomAt({ H: 30, scale: 0.1, top: 40, off: 8, y: 500 });
  assert.equal(r.H, MIN_H); assert.equal(r.top, 0);
});

test('hourStep: thins labels at small heights', () => {
  assert.equal(hourStep(48), 1); assert.equal(hourStep(28), 2); assert.equal(hourStep(20), 3);
});

test('wheelScale: wheel up zooms in, down zooms out, bounded', () => {
  assert.ok(wheelScale(-100) > 1); assert.ok(wheelScale(100) < 1);
  assert.equal(wheelScale(-5000), wheelScale(-100)); assert.equal(wheelScale(0), 1);
});

test('fitH: 24 hours fill the area, never under 20 px, never over the maximum', () => {
  assert.equal(fitH(488), 20); assert.equal(fitH(680), 28); assert.equal(fitH(100), MIN_H); assert.equal(fitH(99999), MAX_H);
});

test('zoomAt and clampH: a raised minimum wins over the global one', () => {
  assert.equal(clampH(20, 28), 28);
  assert.equal(zoomAt({ H: 40, scale: 0.1, top: 0, off: 8, y: 100, min: 28 }).H, 28);
});
