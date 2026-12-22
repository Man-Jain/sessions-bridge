#!/usr/bin/env python3
"""Generate a clean rounded-squircle macOS AppIcon.icns with pure Python + iconutil."""

import math
import struct
import subprocess
import tempfile
import zlib
from pathlib import Path


def _write_png(path: Path, size: int) -> None:
    pixels = bytearray(size * size * 4)
    radius = size * 0.22
    pad = size * 0.06
    inner = size - 2 * pad
    cx = size / 2.0
    cy = size / 2.0

    for y in range(size):
        for x in range(size):
            # Rounded square SDF
            px = abs(x + 0.5 - cx) - (inner / 2.0 - radius)
            py = abs(y + 0.5 - cy) - (inner / 2.0 - radius)
            qx = max(px, 0.0)
            qy = max(py, 0.0)
            dist = math.hypot(qx, qy) + min(max(px, py), 0.0) - radius

            alpha = max(0.0, min(1.0, 0.5 - dist))
            if alpha <= 0.0:
                continue

            # Indigo -> Cyan gradient
            t = (x + y) / (2.0 * size)
            r = int((92 * (1 - t) + 14 * t))
            g = int((95 * (1 - t) + 165 * t))
            b = int((241 * (1 - t) + 233 * t))

            # Subtle inner highlight ring
            if -size * 0.025 < dist < 0:
                r = min(255, r + 35)
                g = min(255, g + 35)
                b = min(255, b + 35)

            # Draw sleek bridge symbol: two rounded chat pills connected by an arc/line
            nx = (x + 0.5) / size
            ny = (y + 0.5) / size
            fg = 0.0

            # Left rounded pill (0.24..0.46, 0.30..0.50)
            if 0.24 <= nx <= 0.48 and 0.31 <= ny <= 0.49:
                dx = max(0.0, abs(nx - 0.36) - 0.07)
                dy = max(0.0, abs(ny - 0.40) - 0.04)
                if math.hypot(dx, dy) <= 0.05:
                    fg = 1.0

            # Right rounded pill (0.52..0.76, 0.51..0.69)
            if 0.52 <= nx <= 0.76 and 0.51 <= ny <= 0.69:
                dx = max(0.0, abs(nx - 0.64) - 0.07)
                dy = max(0.0, abs(ny - 0.60) - 0.04)
                if math.hypot(dx, dy) <= 0.05:
                    fg = 0.92

            # Diagonal bridge connector
            # Line from (0.44, 0.44) to (0.56, 0.56)
            proj = max(0.0, min(1.0, ((nx - 0.44) * 0.12 + (ny - 0.44) * 0.12) / (0.12**2 + 0.12**2)))
            lx = 0.44 + proj * 0.12
            ly = 0.44 + proj * 0.12
            if math.hypot(nx - lx, ny - ly) <= 0.028:
                fg = 1.0

            if fg > 0:
                r = int(r * (1 - fg) + 255 * fg)
                g = int(g * (1 - fg) + 255 * fg)
                b = int(b * (1 - fg) + 255 * fg)

            idx = (y * size + x) * 4
            pixels[idx] = r
            pixels[idx + 1] = g
            pixels[idx + 2] = b
            pixels[idx + 3] = int(alpha * 255)

    def chunk(tag: bytes, data: bytes) -> bytes:
        return struct.pack(">I", len(data)) + tag + data + struct.pack(">I", zlib.crc32(tag + data) & 0xFFFFFFFF)

    raw_rows = bytearray()
    stride = size * 4
    for y in range(size):
        raw_rows.append(0)
        raw_rows.extend(pixels[y * stride : (y + 1) * stride])

    ihdr = struct.pack(">IIBBBBB", size, size, 8, 6, 0, 0, 0)
    png = b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", ihdr) + chunk(b"IDAT", zlib.compress(bytes(raw_rows), 6)) + chunk(b"IEND", b"")
    path.write_bytes(png)


def make_icns(dest_icns: Path) -> None:
    with tempfile.TemporaryDirectory() as tmp:
        iconset = Path(tmp) / "AppIcon.iconset"
        iconset.mkdir()
        sizes = [
            ("icon_16x16.png", 16),
            ("icon_16x16@2x.png", 32),
            ("icon_32x32.png", 32),
            ("icon_32x32@2x.png", 64),
            ("icon_128x128.png", 128),
            ("icon_128x128@2x.png", 256),
            ("icon_256x256.png", 256),
            ("icon_256x256@2x.png", 512),
            ("icon_512x512.png", 512),
            ("icon_512x512@2x.png", 1024),
        ]
        for fname, sz in sizes:
            _write_png(iconset / fname, sz)
        dest_icns.parent.mkdir(parents=True, exist_ok=True)
        subprocess.run(["iconutil", "-c", "icns", str(iconset), "-o", str(dest_icns)], check=True)


if __name__ == "__main__":
    import sys

    out = Path(sys.argv[1]) if len(sys.argv) > 1 else Path("AppIcon.icns")
    make_icns(out)
    print(f"Generated {out}")
