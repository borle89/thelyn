#!/usr/bin/env python3
"""Rasterize the Thelyn shortbow geometry using only the standard library.

All four icons use the default dark surface; maskable geometry stays within
the central 80% safe circle. Run from repository root to reproduce PNG data.
"""
import base64
import math
from pathlib import Path
import struct
import sys
import zlib

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))
from homelab_commander import web_brand


def chunk(kind, payload):
    return struct.pack(">I", len(payload)) + kind + payload + struct.pack(">I", zlib.crc32(kind + payload))


def rgb(color):
    return tuple(bytes.fromhex(color[1:]))


def render(size, maskable=False):
    # Threefold supersampling makes the diagonal edges and nodes crisp.
    n = 3
    width = size * n
    scale = width * (.68 if maskable else .91) / web_brand.VIEWBOX[0]
    ox = (width - web_brand.VIEWBOX[0] * scale) / 2
    oy = (width - web_brand.VIEWBOX[1] * scale) / 2
    surface = rgb(web_brand.DARK_SURFACE)
    colors = {"ink": rgb(web_brand.DARK_INK), "accent": rgb(web_brand.DARK_ACCENT)}
    pixels = bytearray(surface * (width * width))

    def span(y, left, right, color):
        if not 0 <= y < width:
            return
        start = max(0, math.ceil(left - .5))
        end = min(width, math.ceil(right - .5))
        if end > start:
            pixels[(y * width + start) * 3:(y * width + end) * 3] = bytes(color) * (end - start)

    for role, polygon in web_brand.POLYGONS:
        points = [(x * scale + ox, y * scale + oy) for x, y in polygon]
        edges = list(zip(points, points[1:] + points[:1]))
        for y in range(math.floor(min(p[1] for p in points)), math.ceil(max(p[1] for p in points))):
            sy = y + .5
            intersections = sorted(ax + (sy - ay) * (bx - ax) / (by - ay)
                                   for (ax, ay), (bx, by) in edges
                                   if min(ay, by) <= sy < max(ay, by))
            for left, right in zip(intersections[::2], intersections[1::2]):
                span(y, left, right, colors[role])
    for role, (x, y), radius in web_brand.CIRCLES:
        cx, cy = x * scale + ox, y * scale + oy
        radius *= scale
        for line in range(math.floor(cy - radius), math.ceil(cy + radius)):
            delta = line + .5 - cy
            if abs(delta) < radius:
                dx = math.sqrt(radius * radius - delta * delta)
                span(line, cx - dx, cx + dx, colors[role])

    rows = bytearray()
    for y in range(size):
        rows.append(0)
        for x in range(size):
            base = (y * n * width + x * n) * 3
            for channel in range(3):
                total = sum(pixels[base + (dy * width + dx) * 3 + channel]
                            for dy in range(n) for dx in range(n))
                rows.append(round(total / (n * n)))
    return (b"\x89PNG\r\n\x1a\n"
            + chunk(b"IHDR", struct.pack(">IIBBBBB", size, size, 8, 2, 0, 0, 0))
            + chunk(b"IDAT", zlib.compress(bytes(rows), 9)) + chunk(b"IEND", b""))


if __name__ == "__main__":
    destination = Path("src/homelab_commander/web_pwa_icons.py")
    with destination.open("w") as out:
        out.write('"""Generated PNG assets; see scripts/generate_pwa_icons.py."""\nimport base64\n\n')
        for name, size, maskable in (("ICON_192", 192, False), ("ICON_512", 512, False),
                                     ("ICON_MASKABLE_512", 512, True), ("APPLE_ICON", 180, False)):
            encoded = base64.b64encode(render(size, maskable)).decode("ascii")
            out.write(f"{name} = base64.b64decode(\n")
            for i in range(0, len(encoded), 100):
                out.write(f"    {encoded[i:i+100]!r}\n")
            out.write(")\n\n")
    destination.write_text(destination.read_text().rstrip() + "\n")
