#!/usr/bin/env python3
"""Generate the original GVX1 boot-animation pixel font (gba/boot_font.h).

The glyphs are an original slanted geometric design.  Big letters ("GVX1")
are 4bpp 64x64 sprites whose strokes are split into eight x-bands so the
firmware can colour each band independently (rainbow fly-in -> blue settle ->
shimmer).  Small letters ("VIDEO") are 4bpp 32x32 sprites using colour index 1.

Usage: tools/gen_boot_font.py [--preview out.png]
"""
from __future__ import annotations

import argparse
import math
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent

BIG_BASE_W = 26.0
BIG_H = 40.0
BIG_SHEAR = 6
BIG_BBOX_W = 32
BIG_BBOX_H = 40
BIG_CELL = 64
BIG_X0 = (BIG_CELL - BIG_BBOX_W) // 2
BIG_Y0 = (BIG_CELL - BIG_BBOX_H) // 2

SMALL_BASE_W = 15.0
SMALL_H = 16.0
SMALL_SHEAR = 3
SMALL_BBOX_W = 18
SMALL_BBOX_H = 16
SMALL_CELL = 32
SMALL_X0 = (SMALL_CELL - SMALL_BBOX_W) // 2
SMALL_Y0 = (SMALL_CELL - SMALL_BBOX_H) // 2

SS = 4  # supersampling factor per axis


def rounded_rect(x: float, y: float, x0: float, y0: float, x1: float, y1: float, r: float) -> bool:
    if x < x0 or x > x1 or y < y0 or y > y1:
        return False
    r = min(r, (x1 - x0) * 0.5, (y1 - y0) * 0.5)
    dx = max(x0 + r - x, 0.0, x - (x1 - r))
    dy = max(y0 + r - y, 0.0, y - (y1 - r))
    return dx * dx + dy * dy <= r * r


def in_poly(x: float, y: float, pts: list[tuple[float, float]]) -> bool:
    inside = False
    n = len(pts)
    j = n - 1
    for i in range(n):
        xi, yi = pts[i]
        xj, yj = pts[j]
        if ((yi > y) != (yj > y)) and (x < (xj - xi) * (y - yi) / (yj - yi) + xi):
            inside = not inside
        j = i
    return inside


def big_shape(ch: str, x: float, y: float) -> bool:
    if ch == "G":
        outer = rounded_rect(x, y, 0.0, 0.0, 26.0, 40.0, 8.0)
        inner = rounded_rect(x, y, 7.0, 7.0, 19.0, 33.0, 4.0)
        ring = outer and not inner
        gap = x > 14.0 and 7.5 < y < 16.4
        bar = 11.5 <= x <= 26.0 and 16.4 <= y <= 23.6
        return (ring and not gap) or bar
    if ch == "V":
        return in_poly(x, y, [(0, 0), (8, 0), (13, 26), (18, 0), (26, 0), (17.5, 40), (8.5, 40)])
    if ch == "X":
        return (in_poly(x, y, [(0, 0), (8.6, 0), (26, 40), (17.4, 40)])
                or in_poly(x, y, [(17.4, 0), (26, 0), (8.6, 40), (0, 40)]))
    if ch == "1":
        stem = 10.0 <= x <= 18.5 and 0.0 <= y <= 40.0
        flag = in_poly(x, y, [(0.5, 11.0), (10.0, 2.0), (10.0, 12.0), (5.0, 15.5)])
        base = 3.0 <= x <= 25.0 and 32.0 <= y <= 40.0
        return stem or flag or base
    raise ValueError(ch)


def small_shape(ch: str, x: float, y: float) -> bool:
    # Shapes are authored on a 13-wide canvas and stretched to 15.
    x = x * (13.0 / 15.0)
    if ch == "V":
        return in_poly(x, y, [(0, 0), (3.9, 0), (6.5, 11.2), (9.1, 0), (13.0, 0), (8.2, 16), (4.8, 16)])
    if ch == "I":
        return 4.9 <= x <= 8.1 and 0.0 <= y <= 16.0
    if ch == "D":
        # Flat upright left stem plus a round right-hand bowl, so D reads
        # clearly against the oval O even in the slanted pixel font.
        stem = 0.2 <= x <= 5.0 and 0.0 <= y <= 16.0
        top = 0.2 <= x <= 9.0 and 0.0 <= y <= 4.0
        bottom = 0.2 <= x <= 9.0 and 12.0 <= y <= 16.0
        bowl = rounded_rect(x, y, 2.0, 0.0, 13.0, 16.0, 4.8)
        hole = rounded_rect(x, y, 5.0, 3.8, 9.8, 12.2, 2.0)
        return (stem or top or bottom or bowl) and not hole
    if ch == "E":
        if x < 0.0 or x > 13.0 or y < 0.0 or y > 16.0:
            return False
        return (x <= 4.0) or (y <= 3.6) or (6.0 <= y <= 9.2 and x <= 10.8) or (y >= 12.4)
    if ch == "O":
        outer = rounded_rect(x, y, 0.2, 0.0, 13.0, 16.0, 4.8)
        hole = rounded_rect(x, y, 3.7, 3.5, 9.5, 12.5, 2.2)
        return outer and not hole
    raise ValueError(ch)


def rasterize(ch: str, *, small: bool) -> list[list[int]]:
    if small:
        w, h, shear = SMALL_BBOX_W, SMALL_BBOX_H, SMALL_SHEAR
        base_w, height = SMALL_BASE_W, SMALL_H
        shape = small_shape
    else:
        w, h, shear = BIG_BBOX_W, BIG_BBOX_H, BIG_SHEAR
        base_w, height = BIG_BASE_W, BIG_H
        shape = big_shape
    out: list[list[int]] = []
    for oy in range(h):
        row = []
        for ox in range(w):
            hits = 0
            for sy in range(SS):
                y = oy + (sy + 0.5) / SS
                for sx in range(SS):
                    x = ox + (sx + 0.5) / SS
                    # Inverse shear: top leans right by `shear` pixels.
                    bx = x - shear * (height - y) / height
                    if 0.0 <= bx <= base_w and 0.0 <= y <= height and shape(ch, bx, y):
                        hits += 1
            if hits * 2 >= SS * SS:
                if small:
                    row.append(1)
                else:
                    band = int((ox - 0.0) * 8 / w)
                    # Recover a stable band coordinate from un-sheared x.
                    bx_center = (ox + 0.5) - shear * (height - (oy + 0.5)) / height
                    band = int(bx_center * 8 / base_w)
                    band = max(0, min(7, band))
                    row.append(band + 1)
            else:
                row.append(0)
        out.append(row)
    return out


def pack_4bpp(mask: list[list[int]], cell: int, x0: int, y0: int) -> bytes:
    """Pack a cell x cell 4bpp sprite in 1-D (row-major 8x8 tile) layout."""
    # Build cell pixel grid.
    grid = [[0] * cell for _ in range(cell)]
    for y, row in enumerate(mask):
        for x, v in enumerate(row):
            if v:
                grid[y0 + y][x0 + x] = v & 0xF
    tiles_per_row = cell // 8
    data = bytearray()
    for ty in range(tiles_per_row):
        for tx in range(tiles_per_row):
            for ry in range(8):
                gy = ty * 8 + ry
                for rx in range(0, 8, 2):
                    a = grid[gy][tx * 8 + rx]
                    b = grid[gy][tx * 8 + rx + 1]
                    data.append(a | (b << 4))
    return bytes(data)


def c_array(name: str, glyphs: list[bytes]) -> str:
    lines = [f"static const u32 {name}[{len(glyphs)}][{len(glyphs[0]) // 4}] = {{"]
    for gi, g in enumerate(glyphs):
        words = [int.from_bytes(g[i:i + 4], "little") for i in range(0, len(g), 4)]
        lines.append("    {")
        for i in range(0, len(words), 8):
            chunk = ", ".join(f"0x{w:08X}u" for w in words[i:i + 8])
            comma = "," if i + 8 < len(words) else ""
            lines.append(f"        {chunk}{comma}")
        lines.append("    }," if gi + 1 < len(glyphs) else "    },")
    lines.append("};")
    return "\n".join(lines)


def make_preview(path: Path) -> None:
    from PIL import Image

    img = Image.new("RGB", (240, 160), (255, 255, 255))
    px = img.load()

    def draw(mask, x0, y0, color_fn):
        for y, row in enumerate(mask):
            for x, v in enumerate(row):
                if v:
                    X, Y = x0 + x, y0 + y
                    if 0 <= X < img.width and 0 <= Y < img.height:
                        px[X, Y] = color_fn(v, x, y)

    big = [rasterize(ch, small=False) for ch in "GVX1"]
    centers = [54 + 46 * i for i in range(4)]
    for i, m in enumerate(big):
        left = centers[i] - 16
        top = 60 - 20
        # big mask bbox is 32x40 mapped directly to screen offsets -16..+15, -20..+19
        draw(m, left, top, lambda v, x, y: (0, 0, 255))

    small = [rasterize(ch, small=True) for ch in "VIDEO"]
    for i, m in enumerate(small):
        cx = 78 + 22 * i
        draw(m, cx - 9, 118 - 8, lambda v, x, y: (255, 0, 255))

    path.parent.mkdir(parents=True, exist_ok=True)
    img.resize((720, 480), Image.NEAREST).save(path)


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--output", default=str(ROOT / "gba" / "boot_font.h"))
    ap.add_argument("--preview", default=None, help="optional PNG preview path")
    args = ap.parse_args()

    big_glyphs = []
    for ch in "GVX1":
        big_glyphs.append(pack_4bpp(rasterize(ch, small=False), BIG_CELL, BIG_X0, BIG_Y0))
    small_glyphs = []
    for ch in "VIDEO":
        small_glyphs.append(pack_4bpp(rasterize(ch, small=True), SMALL_CELL, SMALL_X0, SMALL_Y0))

    assert all(len(g) == 64 * 32 for g in big_glyphs)
    assert all(len(g) == 16 * 32 for g in small_glyphs)

    header = f"""/* Generated by tools/gen_boot_font.py -- original GVX1 / VIDEO boot glyphs.
 * 4bpp tiles in 1-D OBJ mapping order (row-major 8x8 tiles, 32 bytes/tile).
 * Big glyphs: 64x64 sprites ({64 * 32} bytes each, 64 tiles, colour index 1..8 = x bands).
 * Small glyphs: 32x32 sprites ({16 * 32} bytes each, 16 tiles, colour index 1).
 */
#ifndef BOOT_FONT_H
#define BOOT_FONT_H

#define BOOT_BIG_TILES 64
#define BOOT_SMALL_TILES 16
#define BOOT_BIG_COUNT 4
#define BOOT_SMALL_COUNT 5

{c_array("boot_big_glyphs", big_glyphs)}

{c_array("boot_small_glyphs", small_glyphs)}

#endif
"""
    Path(args.output).write_text(header)
    print(f"wrote {args.output}: big {len(big_glyphs)}x{len(big_glyphs[0])} B, "
          f"small {len(small_glyphs)}x{len(small_glyphs[0])} B")
    if args.preview:
        make_preview(Path(args.preview))
        print(f"wrote preview {args.preview}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
