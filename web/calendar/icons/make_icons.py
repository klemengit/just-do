"""Generate the calendar PWA icons (PNG via stdlib zlib, plus an SVG).

Same palette and PNG writer as ../../todo/icons/make_icons.py, with a calendar glyph.
Run: uv run python make_icons.py
"""

import math
import sys
from pathlib import Path

HERE = Path(__file__).parent
sys.path.insert(0, str(HERE.parent.parent / "todo" / "icons"))
from make_icons import BOT, TOP, WHITE, seg_dist, write_png  # noqa: E402


def rrect(px, py, cx, cy, hw, hh, r):
    """Signed distance from (px, py) to a rounded rectangle (negative inside)."""
    qx, qy = abs(px - cx) - hw + r, abs(py - cy) - hh + r
    return math.hypot(max(qx, 0), max(qy, 0)) + min(max(qx, qy), 0) - r


def glyph(px, py, c, s):
    """True where the white calendar glyph covers the point."""
    u, v = (px - c) / s, (py - c) / s
    d = rrect(u, v, 0, 0.04, 0.33, 0.28, 0.07)
    if -0.055 < d < 0:  # outline
        return True
    if d < 0 and v < -0.08:  # header band
        return True
    for x in (-0.16, 0.16):  # binder rings
        if seg_dist(u, v, x, -0.36, x, -0.2) < 0.04:
            return True
    for gx in (-0.16, 0, 0.16):  # date dots
        for gy in (0.04, 0.17):
            if math.hypot(u - gx, v - gy) < 0.04:
                return True
    return False


def render(size, radius_frac, mark_scale, ss=3):
    """RGBA rows. radius_frac=0 -> full bleed (maskable)."""
    r = radius_frac * size
    c = size / 2
    s = mark_scale * size
    rows = []
    for y in range(size):
        row = bytearray()
        g = y / (size - 1)
        bg = tuple(round(TOP[i] + (BOT[i] - TOP[i]) * g) for i in range(3))
        for x in range(size):
            cover = mark_cov = 0
            for sy in range(ss):
                for sx in range(ss):
                    px, py = x + (sx + 0.5) / ss, y + (sy + 0.5) / ss
                    if r:
                        qx = max(abs(px - c) - (c - r), 0)
                        qy = max(abs(py - c) - (c - r), 0)
                        if qx * qx + qy * qy > r * r:
                            continue
                    cover += 1
                    if glyph(px, py, c, s):
                        mark_cov += 1
            if not cover:
                row += b"\0\0\0\0"
                continue
            m = mark_cov / cover
            col = [round(bg[i] * (1 - m) + WHITE[i] * m) for i in range(3)]
            row += bytes(col + [round(255 * cover / (ss * ss))])
        rows.append(bytes(row))
    return rows


# 512 viewBox, glyph scale 0.72 (s = 368.64), centre 256.
SVG = """<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 512 512">
<defs><linearGradient id="g" x1="0" y1="0" x2="0" y2="1">
<stop offset="0" stop-color="#6366f1"/><stop offset="1" stop-color="#8b5cf6"/></linearGradient></defs>
<rect width="512" height="512" rx="115" fill="url(#g)"/>
<rect x="144.3" y="177.5" width="223.4" height="186.4" rx="16" fill="none" stroke="#fff" stroke-width="20.3"/>
<path d="M134.3 226.5v-33.2a25.8 25.8 0 0 1 25.8-25.8h191.8a25.8 25.8 0 0 1 25.8 25.8v33.2z" fill="#fff"/>
<path d="M197 123v59M315 123v59" stroke="#fff" stroke-width="30" stroke-linecap="round"/>
<g fill="#fff"><circle cx="197" cy="271" r="15"/><circle cx="256" cy="271" r="15"/><circle cx="315" cy="271" r="15"/>
<circle cx="197" cy="319" r="15"/><circle cx="256" cy="319" r="15"/><circle cx="315" cy="319" r="15"/></g>
</svg>
"""

def badge(size=96, ss=3):
    """Monochrome status-bar icon: the white calendar glyph on transparent (Android uses only the alpha)."""
    c, s = size / 2, 0.8 * size
    rows = []
    for y in range(size):
        row = bytearray()
        for x in range(size):
            n = sum(glyph(x + (i + 0.5) / ss, y + (j + 0.5) / ss, c, s) for i in range(ss) for j in range(ss))
            row += bytes([255, 255, 255, round(255 * n / (ss * ss))])
        rows.append(bytes(row))
    return rows


if __name__ == "__main__":
    write_png(HERE / "badge-96.png", badge())
    for n in (192, 512):
        write_png(HERE / f"icon-{n}.png", render(n, 0.225, 0.72))
        write_png(HERE / f"maskable-{n}.png", render(n, 0, 0.5))
    (HERE / "icon.svg").write_text(SVG)
