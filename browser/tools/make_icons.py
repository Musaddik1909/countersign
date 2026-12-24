#!/usr/bin/env python3
"""Draw the toolbar icons (a seal with a tick) as PNGs with nothing but the standard library."""
import math
import struct
import zlib
from pathlib import Path

OUT = Path(__file__).resolve().parents[1] / "icons"
INK = (31, 111, 80)
PAPER = (255, 255, 255)


def png(size: int, pixels) -> bytes:
    raw = b"".join(b"\x00" + bytes(v for px in row for v in px) for row in pixels)
    def chunk(kind, data):
        return struct.pack(">I", len(data)) + kind + data + struct.pack(">I", zlib.crc32(kind + data) & 0xFFFFFFFF)
    return (b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", struct.pack(">IIBBBBB", size, size, 8, 6, 0, 0, 0))
            + chunk(b"IDAT", zlib.compress(raw, 9)) + chunk(b"IEND", b""))


def seg_dist(px, py, ax, ay, bx, by):
    dx, dy = bx - ax, by - ay
    t = max(0.0, min(1.0, ((px - ax) * dx + (py - ay) * dy) / (dx * dx + dy * dy)))
    return math.hypot(px - (ax + t * dx), py - (ay + t * dy))


def draw(size: int):
    n = 4                                  # samples per pixel side
    rows = []
    for y in range(size):
        row = []
        for x in range(size):
            ink = tick = 0
            for sy in range(n):
                for sx in range(n):
                    u = (x + (sx + .5) / n) / size
                    v = (y + (sy + .5) / n) / size
                    r = math.hypot(u - .5, v - .5)
                    # a seal: a disc with a notched rim
                    a = math.atan2(v - .5, u - .5)
                    rim = .47 + .018 * math.cos(a * 16)
                    if r <= rim:
                        ink += 1
                        w = .085 if size >= 32 else .11
                        if seg_dist(u, v, .29, .52, .44, .67) < w / 2 or seg_dist(u, v, .44, .67, .72, .36) < w / 2:
                            tick += 1
            total = n * n
            if not ink:
                row.append((0, 0, 0, 0))
                continue
            f = tick / ink
            colour = tuple(round(INK[i] * (1 - f) + PAPER[i] * f) for i in range(3))
            row.append(colour + (round(255 * ink / total),))
        rows.append(row)
    return rows


if __name__ == "__main__":
    OUT.mkdir(exist_ok=True)
    for s in (16, 32, 48, 128):
        (OUT / f"{s}.png").write_bytes(png(s, draw(s)))
        print(f"icons/{s}.png")
