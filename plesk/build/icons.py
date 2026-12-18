"""The extension's icons (32, 64 and 128 px): a white envelope on a blue rounded square. Standard library only.

    python3 plesk/build/icons.py      -> plesk/_meta/icons/{32x32,64x64,128x128}.png
"""

import struct
import zlib
from pathlib import Path

BLUE = (31, 111, 235)
WHITE = (255, 255, 255)
OUT = Path(__file__).resolve().parent.parent / "_meta" / "icons"


def pixel(x: float, y: float) -> tuple[int, int, int, int]:
    """Colour at (x, y) in a 1x1 square."""
    radius = 0.18
    cx = min(max(x, radius), 1 - radius)
    cy = min(max(y, radius), 1 - radius)
    if (x - cx) ** 2 + (y - cy) ** 2 > radius**2:
        return (0, 0, 0, 0)
    left, right, top, bottom = 0.2, 0.8, 0.3, 0.72
    inside = left <= x <= right and top <= y <= bottom
    if not inside:
        return (*BLUE, 255)
    # The flap: two lines from the top corners to the middle; drawn in blue on the white envelope.
    middle = (left + right) / 2
    flap_y = top + (bottom - top) * 0.55 * (1 - abs(x - middle) / (middle - left))
    border = 0.035
    if abs(y - flap_y) < border or x - left < border or right - x < border or y - top < border or bottom - y < border:
        return (*BLUE, 255)
    return (*WHITE, 255)


def png(size: int) -> bytes:
    samples = 4
    rows = []
    for row in range(size):
        line = bytearray([0])
        for column in range(size):
            total = [0, 0, 0, 0]
            for sy in range(samples):
                for sx in range(samples):
                    colour = pixel((column + (sx + 0.5) / samples) / size, (row + (sy + 0.5) / samples) / size)
                    for i in range(4):
                        total[i] += colour[i]
            line.extend(value // (samples * samples) for value in total)
        rows.append(bytes(line))

    def chunk(kind: bytes, data: bytes) -> bytes:
        return struct.pack(">I", len(data)) + kind + data + struct.pack(">I", zlib.crc32(kind + data) & 0xFFFFFFFF)

    header = struct.pack(">IIBBBBB", size, size, 8, 6, 0, 0, 0)
    return (
        b"\x89PNG\r\n\x1a\n"
        + chunk(b"IHDR", header)
        + chunk(b"IDAT", zlib.compress(b"".join(rows), 9))
        + chunk(b"IEND", b"")
    )


if __name__ == "__main__":
    OUT.mkdir(parents=True, exist_ok=True)
    for size in (32, 64, 128):
        (OUT / f"{size}x{size}.png").write_bytes(png(size))
        print(OUT / f"{size}x{size}.png")
