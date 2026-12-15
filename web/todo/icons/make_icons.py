"""Generate the PWA icons (PNG via stdlib zlib, plus an SVG). Run: uv run python make_icons.py"""

import math
import struct
import zlib
from pathlib import Path

HERE = Path(__file__).parent
TOP, BOT = (99, 102, 241), (139, 92, 246)  # indigo -> violet gradient
WHITE = (255, 255, 255)


def seg_dist(px, py, ax, ay, bx, by):
    dx, dy = bx - ax, by - ay
    t = max(0.0, min(1.0, ((px - ax) * dx + (py - ay) * dy) / (dx * dx + dy * dy)))
    return math.hypot(px - ax - t * dx, py - ay - t * dy)


def render(size, radius_frac, mark_scale, mark="check", ss=3):
    """RGBA rows. radius_frac=0 -> full bleed (maskable)."""
    r = radius_frac * size
    c = size / 2
    s = mark_scale * size
    if mark == "check":
        segs = [(c - 0.30 * s, c + 0.02 * s, c - 0.08 * s, c + 0.24 * s),
                (c - 0.08 * s, c + 0.24 * s, c + 0.32 * s, c - 0.20 * s)]
        w = 0.085 * s
    else:  # "plus"
        segs = [(c - 0.28 * s, c, c + 0.28 * s, c), (c, c - 0.28 * s, c, c + 0.28 * s)]
        w = 0.08 * s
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
                    if min(seg_dist(px, py, *sg) for sg in segs) < w:
                        mark_cov += 1
            n = ss * ss
            if not cover:
                row += b"\0\0\0\0"
                continue
            m = mark_cov / cover
            col = [round(bg[i] * (1 - m) + WHITE[i] * m) for i in range(3)]
            row += bytes(col + [round(255 * cover / n)])
        rows.append(bytes(row))
    return rows


def write_png(path, rows):
    h, w = len(rows), len(rows[0]) // 4
    raw = b"".join(b"\0" + r for r in rows)

    def chunk(t, d):
        return struct.pack(">I", len(d)) + t + d + struct.pack(">I", zlib.crc32(t + d) & 0xFFFFFFFF)

    png = b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", struct.pack(">IIBBBBB", w, h, 8, 6, 0, 0, 0))
    png += chunk(b"IDAT", zlib.compress(raw, 9)) + chunk(b"IEND", b"")
    path.write_bytes(png)


SVG = """<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 512 512">
<defs><linearGradient id="g" x1="0" y1="0" x2="0" y2="1">
<stop offset="0" stop-color="#6366f1"/><stop offset="1" stop-color="#8b5cf6"/></linearGradient></defs>
<rect width="512" height="512" rx="115" fill="url(#g)"/>
<path d="M156 266l79 79 145-158" fill="none" stroke="#fff" stroke-width="56" stroke-linecap="round" stroke-linejoin="round"/>
</svg>
"""

if __name__ == "__main__":
    for n in (192, 512):
        write_png(HERE / f"icon-{n}.png", render(n, 0.225, 0.72))
        write_png(HERE / f"maskable-{n}.png", render(n, 0, 0.5))
    write_png(HERE / "shortcut-shopping.png", render(96, 0.5, 0.6, "plus"))
    write_png(HERE / "shortcut-task.png", render(96, 0.5, 0.6))
    (HERE / "icon.svg").write_text(SVG)
