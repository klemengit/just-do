// Pure math for the vertical zoom (hour height) of the time grid. No DOM, so node --test can run them.

export const MIN_H = 20, MAX_H = 160;

/** Keep an hour height inside the allowed range; `min` is the lowest height now (see fitH). */
export const clampH = (h, min = MIN_H) => Math.max(min, Math.min(MAX_H, h));

/** The lowest hour height: the 24 hours exactly fill a scroll area `areaH` high (`off` = space above midnight), never under 20 px. */
export const fitH = (areaH, off = 8) => Math.max(MIN_H, Math.min(MAX_H, (areaH - off) / 24));

/** The default hour height: from the height of the grid area, between 36 and 64 px. */
export const defaultH = (vpH) => Math.max(36, Math.min(64, Math.round(vpH / 11)));

/**
 * Zoom around a point. `H` is the hour height before, `scale` the factor, `top` the scroll offset,
 * `min` the lowest height, `off` the distance from the top of the scrolled content to midnight, `y` the point's distance
 * from the top of the scroll area before and `y2` after (they differ when two fingers move).
 * The time under the point stays under the point. Returns the new hour height and scroll offset.
 */
export function zoomAt({ H, scale, top, off, y, y2 = y, min = MIN_H }) {
  const H2 = clampH(H * scale, min);
  const hour = (top + y - off) / H; // hours since midnight under the point
  return { H: H2, top: Math.max(0, hour * H2 + off - y2) };
}

/** How many hours between two labels, so that labels do not overlap. */
export const hourStep = (H) => (H >= 32 ? 1 : H >= 24 ? 2 : 3);

/** Factor for one wheel event with Ctrl held (mouse notch or trackpad pinch). */
export const wheelScale = (deltaY, deltaMode = 0) => Math.exp(-Math.max(-100, Math.min(100, deltaMode === 1 ? deltaY * 33 : deltaY)) * 0.002);
