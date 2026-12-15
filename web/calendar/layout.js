// Layout of events for the time grid and the month/all-day rows. Pure module.

/**
 * Side-by-side columns for timed items of one day.
 * items: [{start, end, ...}] (any numbers, e.g. minutes). Returns new objects
 * {item, start, end, col, cols, span}: `cols` is the width of the overlap group,
 * `span` how many columns the item may stretch over to its right.
 * Items shorter than `minLen` take `minLen` of space, so tiny events stay tappable.
 */
export function columns(items, minLen = 0) {
  const boxes = items.map((item) => ({ item, start: item.start, end: Math.max(item.end, item.start + minLen), col: 0, cols: 1, span: 1 }))
    .sort((a, b) => a.start - b.start || b.end - a.end);
  let group = [], lanes = [], groupEnd = -Infinity;
  const close = () => {
    for (const b of group) {
      b.cols = lanes.length;
      // Stretch right over columns with nothing overlapping.
      let span = 1;
      for (let c = b.col + 1; c < lanes.length; c++) {
        if (group.some((o) => o.col === c && o.start < b.end && o.end > b.start)) break;
        span++;
      }
      b.span = span;
    }
    group = []; lanes = []; groupEnd = -Infinity;
  };
  for (const b of boxes) {
    if (b.start >= groupEnd) close();
    let c = lanes.findIndex((end) => end <= b.start);
    if (c < 0) { c = lanes.length; lanes.push(0); }
    lanes[c] = b.end;
    b.col = c;
    group.push(b);
    groupEnd = Math.max(groupEnd, b.end);
  }
  close();
  return boxes;
}

/**
 * Layout for timed items of one day. Items that start within `near` of each
 * other (and overlap) form a cluster and sit side by side, sharing the width.
 * A cluster that starts later than an item it overlaps cascades on top of it:
 * it is shifted right by `step` per level and reaches the right edge, even when
 * the group has only two items. `step` shrinks in deep groups so the top level
 * keeps at least half the width. Returns [{item, start, end, left, width, z, overlap}]
 * with left/width as fractions (0..1) of the day column; `overlap` is true when
 * the item shares time with another one.
 */
export function stack(items, minLen = 0, near = 20) {
  const boxes = items.map((item) => ({ item, start: item.start, end: Math.max(item.end, item.start + minLen), level: 0, k: 0, m: 1, overlap: false }))
    .sort((a, b) => a.start - b.start || b.end - a.end);
  const hit = (p, q) => p.start < q.end && q.start < p.end;
  // Clusters: same start time, side by side.
  const clusters = [];
  for (const b of boxes) {
    const c = clusters[clusters.length - 1];
    if (c && b.start - c[0].start <= near && hit(c[0], b)) c.push(b); else clusters.push([b]);
  }
  clusters.forEach((c, i) => {
    let level = 0;
    for (const p of clusters.slice(0, i).flat()) if (c.some((b) => hit(p, b))) level = Math.max(level, p.level + 1);
    c.forEach((b, j) => { b.level = level; b.k = j; b.m = c.length; });
  });
  for (const b of boxes) b.overlap = boxes.some((o) => o !== b && hit(o, b));
  // The cascade step of a box comes from the deepest level among the boxes it is chained to.
  const seen = new Set(), step = new Map();
  for (const b of boxes) {
    if (seen.has(b)) continue;
    const grp = [], todo = [b];
    seen.add(b);
    while (todo.length) { const p = todo.pop(); grp.push(p); for (const o of boxes) if (!seen.has(o) && hit(p, o)) { seen.add(o); todo.push(o); } }
    const depth = Math.max(...grp.map((p) => p.level));
    const st = depth ? Math.min(0.25, 0.5 / depth) : 0;
    for (const p of grp) step.set(p, st);
  }
  return boxes.map((b) => {
    const base = b.level * step.get(b), w = (1 - base) / b.m;
    return { item: b.item, start: b.start, end: b.end, left: base + b.k * w, width: w, z: b.level + 1, overlap: b.overlap };
  });
}

/**
 * Timed items that overlap `x` in time. items: [{key, start, end, long?}] (ms or
 * minutes); `long` marks all-day and 24 h+ items, which are left out (they overlap
 * everything). Returns [] when `x` itself is long. Sorted by start, then end.
 */
export function overlapping(x, items) {
  if (x.long) return [];
  const end = (o) => Math.max(o.end, o.start + 1);
  return items.filter((o) => !o.long && o.key !== x.key && o.start < end(x) && end(o) > x.start)
    .sort((a, b) => a.start - b.start || a.end - b.end);
}

/**
 * Pack bars into lanes over a row of `n` cells (a week in the month view, or the
 * all-day row of the time grid). items: [{c0, c1, ...}] with inclusive cell indexes;
 * they are packed in the given order (sort first: earlier, longer, all-day first).
 * With `max` lanes per cell, a cell that needs more shows max-1 lanes and a "+k".
 * Returns {bars: [{item, c0, c1, lane}], more: [k per cell], lanes: used lane count}.
 */
export function packRow(items, n, max = Infinity) {
  const used = []; // used[lane] = Set of cells
  const placed = [];
  for (const item of items) {
    const c0 = Math.max(0, item.c0), c1 = Math.min(n - 1, item.c1);
    if (c1 < c0) continue;
    let lane = 0;
    for (; ; lane++) {
      const u = used[lane] || (used[lane] = new Set());
      let free = true;
      for (let c = c0; c <= c1 && free; c++) if (u.has(c)) free = false;
      if (free) { for (let c = c0; c <= c1; c++) u.add(c); break; }
    }
    placed.push({ item, c0, c1, lane });
  }
  const total = Array(n).fill(0);
  for (const p of placed) for (let c = p.c0; c <= p.c1; c++) total[c]++;
  const limit = total.map((t) => (t > max ? max - 1 : max));
  const more = Array(n).fill(0);
  const bars = [];
  for (const p of placed) {
    let ok = true;
    for (let c = p.c0; c <= p.c1; c++) if (p.lane >= limit[c]) ok = false;
    if (ok) bars.push(p);
    else for (let c = p.c0; c <= p.c1; c++) more[c]++;
  }
  const lanes = bars.reduce((m, b) => Math.max(m, b.lane + 1), 0);
  return { bars, more, lanes };
}

/** Sort order for packRow: earlier first, then longer, then all-day, then by start time. */
export const barOrder = (a, b) => a.c0 - b.c0 || (b.c1 - b.c0) - (a.c1 - a.c0) || (b.all_day - a.all_day) || (a.start - b.start);
