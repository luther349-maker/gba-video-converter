"""GVX1 video codec: shared encoder primitives and PC-side stream helpers.

GVX1 is a tile-based interframe codec for the Game Boy Advance:
  * Native 240x160 GBA canvas, 256-colour palettes, 30x20 tiles of 8x8 pixels
  * keyframes carry a palette and intra-coded tiles
  * normal frames carry a 600-bit tile mask; per changed tile the encoder
    picks skip / motion copy / global copy / solid / 2-colour / 4-colour / raw
  * holds cost one byte
"""
from __future__ import annotations

import ctypes
import ctypes.util
import math
import os
import struct
import sys
from dataclasses import dataclass
from typing import Iterable, List, Optional, Sequence, Tuple

import numpy as np
from numpy.lib.stride_tricks import sliding_window_view
from PIL import Image

# Optional native CPU fast paths (encoder/fastcodec.c).  The pure-Python
# implementations below remain authoritative and are used if the library is
# unavailable or built for an incompatible ABI.
class _FastCand(ctypes.Structure):
    _fields_ = [
        ("dist", ctypes.c_double),
        ("cost", ctypes.c_int32),
        ("op", ctypes.c_int32),
        ("payload_len", ctypes.c_int32),
        ("has_out", ctypes.c_int32),
        ("payload", ctypes.c_uint8 * 65),
        ("out", ctypes.c_uint8 * 64),
    ]


class _FastCandList(ctypes.Structure):
    _fields_ = [("n", ctypes.c_int32), ("c", _FastCand * 6)]


def fastcodec_filename() -> str:
    if sys.platform == "win32":
        return "fastcodec.dll"
    if sys.platform == "darwin":
        return "libfastcodec.dylib"
    return "libfastcodec.so"


def load_cdll(path: str):
    """Load a shared library, including sibling DLL dependencies on Windows."""
    if os.name == "nt":
        folder = os.path.dirname(os.path.abspath(path))
        handle = None
        if os.path.isdir(folder):
            try:
                handle = os.add_dll_directory(folder)
            except (AttributeError, OSError):
                handle = None
        try:
            return ctypes.CDLL(path)
        finally:
            if handle is not None:
                handle.close()
    return ctypes.CDLL(path)


def _load_fastcodec():
    path = os.environ.get("GVX_FASTCODEC") or os.path.join(
        os.path.dirname(os.path.abspath(__file__)), fastcodec_filename())
    try:
        lib = load_cdll(path)
        lib.gw_fastcandlist_size.argtypes = []
        lib.gw_fastcandlist_size.restype = ctypes.c_int
        if lib.gw_fastcandlist_size() != ctypes.sizeof(_FastCandList):
            return None
        lib.gw_search_shifts_grid.argtypes = [
            ctypes.c_void_p, ctypes.c_void_p, ctypes.c_void_p,
            ctypes.c_int32, ctypes.c_int32, ctypes.c_int32, ctypes.c_int32,
            ctypes.c_void_p, ctypes.c_void_p, ctypes.c_void_p,
        ]
        lib.gw_search_shifts_grid.restype = None
        lib.gw_intra_tile.argtypes = [
            ctypes.c_void_p, ctypes.c_void_p, ctypes.c_void_p, ctypes.c_void_p,
        ]
        lib.gw_intra_tile.restype = None
        lib.gw_quantize_frame.argtypes = [
            ctypes.c_void_p, ctypes.c_int32, ctypes.c_void_p, ctypes.c_void_p,
        ]
        lib.gw_quantize_frame.restype = None
        return lib
    except (OSError, AttributeError):
        return None


_FAST_LIB = _load_fastcodec()
_FAST_CAND_BUF = _FastCandList()


def find_libgsm() -> Optional[str]:
    """Locate libgsm (bundled DLL/so/dylib, env override, or system library)."""
    candidates = []
    env = os.environ.get("GBA_LIBGSM")
    if env:
        candidates.append(env)
    root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    for name in ("libgsm.dll", "gsm.dll", "libgsm.so.1", "libgsm.so", "libgsm.dylib"):
        candidates.append(os.path.join(root, "lib", name))
    if os.name != "nt":
        candidates.extend([
            "/usr/lib/libgsm.so.1",
            "/usr/lib/x86_64-linux-gnu/libgsm.so.1",
            "/usr/lib/aarch64-linux-gnu/libgsm.so.1",
            "/usr/local/lib/libgsm.dylib",
            "/opt/homebrew/lib/libgsm.dylib",
        ])
    found = ctypes.util.find_library("gsm")
    if found:
        candidates.append(found)
    seen = set()
    for cand in candidates:
        if cand in seen:
            continue
        seen.add(cand)
        try:
            load_cdll(cand)
            return cand
        except OSError:
            continue
    return None

W, H = 240, 160
TILE = 8
COLS, ROWS = W // TILE, H // TILE
NTILES = COLS * ROWS
FRAME_PIXELS = W * H
MASK_BYTES = (NTILES + 7) // 8

# Record types
REC_NORMAL = 0x00
REC_NORMAL_GLOB = 0x01
REC_KEY = 0x02
REC_HOLD = 0x03
REC_END = 0xFF

# Tile opcodes
OP_COPY = 0x00
OP_SOLID = 0x01
OP_RAW = 0x02
OP_COPY_GLOBAL = 0x03
OP_INTRA2 = 0x04
OP_INTRA4 = 0x05
OP_INTRA8 = 0x06
OP_INTRA16 = 0x07

OP_NAMES = {
    OP_COPY: "copy",
    OP_SOLID: "solid",
    OP_RAW: "raw",
    OP_COPY_GLOBAL: "gcopy",
    OP_INTRA2: "i2",
    OP_INTRA4: "i4",
    OP_INTRA8: "i8",
    OP_INTRA16: "i16",
}

REFINE_MAX_K = 16
REFINE_ITERS = 4

OP_COST = {
    OP_COPY: 3,
    OP_SOLID: 2,
    OP_RAW: 65,
    OP_COPY_GLOBAL: 1,
    OP_INTRA2: 11,
    OP_INTRA4: 21,
    OP_INTRA8: 33,
    OP_INTRA16: 49,
}

# GBA display timing. A video frame lasts FRAMES_PER_VIDEO display frames:
# 5 * 280896 cycles at 16777216 Hz -> 262144/21945 fps (11.945500...).
GBA_CLOCK = 16777216
GBA_FRAME_CYCLES = 280896
FRAMES_PER_VIDEO = 5
VIDEO_FPS_NUM = 262144
VIDEO_FPS_DEN = 21945

# Audio: GSM 06.10 full-rate using the GSM Player GBA timing scheme.
# Input audio is resampled to 18,157.16 Hz (924 CPU cycles per sample),
# encoded as 160-sample / 33-byte GSM frames, then interpolated 2:1 to
# 36,314.32 Hz (462 cycles per FIFO sample). 304 input samples -> 608 output
# bytes per display frame; 5 display frames = 1520 input samples = 9.5 GSM
# frames per video frame (19 GSM frames per 2 video frames exactly).
AUDIO_TIMER_RELOAD = 0x10000 - 462
AUDIO_PERIOD = 462
AUDIO_OUTPUT_RATE = GBA_CLOCK / AUDIO_PERIOD
AUDIO_INPUT_SAMPLE_PERIOD = 924
GSM_INPUT_RATE = GBA_CLOCK / AUDIO_INPUT_SAMPLE_PERIOD
AUDIO_IN_PER_DISPLAY = 304
AUDIO_OUT_PER_DISPLAY = 608
GSM_FRAME_SAMPLES = 160
GSM_FRAME_BYTES = 33
AUDIO_IN_PER_VIDEO = AUDIO_IN_PER_DISPLAY * FRAMES_PER_VIDEO  # 1520
AUDIO_OUT_BYTES_PER_VIDEO = AUDIO_OUT_PER_DISPLAY * FRAMES_PER_VIDEO  # 3040


def set_frames_per_video(n: int) -> None:
    """Set the video cadence (display frames per video frame) globally."""
    global FRAMES_PER_VIDEO, VIDEO_FPS_NUM, VIDEO_FPS_DEN
    global AUDIO_IN_PER_VIDEO, AUDIO_OUT_BYTES_PER_VIDEO
    n = int(n)
    if n < 1 or n > 10:
        raise ValueError("frames per video must be 1..10")
    FRAMES_PER_VIDEO = n
    g = math.gcd(GBA_CLOCK, GBA_FRAME_CYCLES * n)
    VIDEO_FPS_NUM = GBA_CLOCK // g
    VIDEO_FPS_DEN = (GBA_FRAME_CYCLES * n) // g
    AUDIO_IN_PER_VIDEO = AUDIO_IN_PER_DISPLAY * n
    AUDIO_OUT_BYTES_PER_VIDEO = AUDIO_OUT_PER_DISPLAY * n


@dataclass(slots=True)
class Palette:
    rgb: np.ndarray        # (256,3) uint8, 5-bit expanded to 8-bit
    rgb5: np.ndarray        # (256,3) uint8, 5-bit values 0..31
    color16: np.ndarray     # (256,) uint16 little-endian BGR555 values
    dist: np.ndarray        # (256,256) int32 RGB SSD between palette colours
    lut: Optional[np.ndarray]  # unused legacy field; exact quantizer needs no LUT
    rgb_f: np.ndarray       # (256,3) float32 palette RGB
    rgb_f2: np.ndarray      # (256,) float32 squared norm of rgb_f

    def to_bytes(self) -> bytes:
        return self.color16.astype("<u2").tobytes()


@dataclass(slots=True)
class Candidate:
    cost: int
    dist: float
    op: int
    payload: bytes
    out: Optional[np.ndarray]  # (8,8) uint8 for skip/copy/intra; None for raw


def _nearest_palette_colors(points: np.ndarray, pal_rgb: np.ndarray) -> np.ndarray:
    """Return nearest palette index (int) for each RGB point."""
    p = points.astype(np.float32)
    c = pal_rgb.astype(np.float32)
    cc = (c * c).sum(1)
    d = (p * p).sum(1)[:, None] + cc[None, :] - 2.0 * (p @ c.T)
    return np.argmin(d, axis=1).astype(np.uint8)


_EXP5 = np.array([(v << 3) | (v >> 2) for v in range(32)], dtype=np.float32)


def _palette_from_rgb5(rgb5: np.ndarray) -> Palette:
    rgb5 = np.clip(rgb5, 0, 31).astype(np.uint8)
    rgb = ((rgb5 << 3) | (rgb5 >> 2)).astype(np.uint8)
    color16 = (rgb5[:, 0].astype(np.uint16)
               | (rgb5[:, 1].astype(np.uint16) << 5)
               | (rgb5[:, 2].astype(np.uint16) << 10))
    rf = rgb.astype(np.int32)
    dist = ((rf[:, None, :] - rf[None, :, :]) ** 2).sum(2).astype(np.int32)
    rgb_f = rgb.astype(np.float32)
    rgb_f2 = (rgb_f * rgb_f).sum(1)
    # quantize_frame() now does exact nearest expanded-palette lookup, so the
    # legacy 5-bit LUT is no longer needed.
    return Palette(rgb=rgb, rgb5=rgb5, color16=color16, dist=dist, lut=None,
                   rgb_f=rgb_f, rgb_f2=rgb_f2)


def build_palette(samples: np.ndarray, kmeans_iters: int = 40, seed: int = 1,
                  discrete_iters: int = 6) -> Palette:
    """Build a 256-colour GBA palette from RGB8 samples.

    Trains weighted Lloyd k-means in the 8-bit source domain, snaps the result
    to the GBA's 5-bit RGB grid by local weighted search, then runs discrete
    Lloyd refinement directly on expanded 5-bit RGB values.  The encoder's
    quantizer (quantize_frame) picks the exact nearest expanded palette colour
    for every source pixel, so this objective matches the actual video error.
    """
    if samples.size < 3:
        raise ValueError("no palette samples")
    samples = np.ascontiguousarray(samples, dtype=np.uint8).reshape(-1, 3)
    if len(samples) > 60000:
        rng = np.random.default_rng(seed ^ 0x5A17)
        pick = rng.choice(len(samples), 60000, replace=False)
        samples = samples[np.sort(pick)]
    n = len(samples)
    # Pillow median-cut initialisation. Pad to a rectangular RGB image.
    rows = (n + 255) // 256
    padded = np.zeros((rows * 256, 3), dtype=np.uint8)
    padded[:n] = samples
    img = Image.fromarray(padded.reshape(rows, 256, 3), "RGB")
    q = img.quantize(colors=256, method=Image.Quantize.MEDIANCUT, dither=Image.Dither.NONE)
    C = np.array(q.getpalette()[:768], dtype=np.float32).reshape(256, 3)
    X = samples.astype(np.float32)
    rng = np.random.default_rng(seed)

    # Clamp median-cut centroids to the RGB cube before Lloyd iterations.
    C = np.clip(C, 0.0, 255.0)
    for _ in range(kmeans_iters):
        labels = np.empty(n, dtype=np.int32)
        cc = (C * C).sum(1)
        for st in range(0, n, 8192):
            x = X[st:st + 8192]
            d = (x * x).sum(1)[:, None] + cc[None, :] - 2.0 * (x @ C.T)
            labels[st:st + 8192] = np.argmin(d, axis=1)
        counts = np.bincount(labels, minlength=256)
        sums = np.stack([np.bincount(labels, weights=X[:, ch], minlength=256)
                         for ch in range(3)], axis=1)
        nz = counts > 0
        newC = C.copy()
        newC[nz] = sums[nz] / counts[nz, None]
        empty = np.flatnonzero(~nz)
        if len(empty):
            # Re-seed empty clusters with the worst-represented samples.
            dmin = ((X - C[labels]) ** 2).sum(1)
            far = np.argpartition(dmin, -len(empty))[-len(empty):]
            newC[empty] = X[far]
        shift = float(np.abs(newC - C).max())
        C = newC
        if shift < 0.01:
            break

    # Assign once more and snap every centroid to the best nearby 5-bit RGB
    # colour for its own cluster (exact expanded RGB values, +/-1 per channel).
    def assign(cents: np.ndarray) -> np.ndarray:
        lab = np.empty(n, dtype=np.int32)
        cc = (cents * cents).sum(1)
        for st in range(0, n, 8192):
            x = X[st:st + 8192]
            d = (x * x).sum(1)[:, None] + cc[None, :] - 2.0 * (x @ cents.T)
            lab[st:st + 8192] = np.argmin(d, axis=1)
        return lab

    offs = [(dr, dg, db) for dr in (-1, 0, 1) for dg in (-1, 0, 1) for db in (-1, 0, 1)]
    offs_arr = np.asarray(offs, dtype=np.int32)

    def best_color(mean: np.ndarray, pts: np.ndarray) -> np.ndarray:
        base = np.clip(np.rint(mean / 8.0).astype(np.int32), 0, 31)
        cand = np.clip(base[None, :] + offs_arr, 0, 31)
        vals = _EXP5[cand]                      # (27,3)
        # SSE of each candidate against this cluster's points.
        d = ((pts[None, :, :] - vals[:, None, :]) ** 2).sum(axis=2).sum(axis=1)
        return cand[int(np.argmin(d))]

    labels = assign(C)
    p5 = np.empty((256, 3), dtype=np.int32)
    for k in range(256):
        idx = np.flatnonzero(labels == k)
        if len(idx) == 0:
            p5[k] = np.clip(np.rint(C[k] / 8.0).astype(np.int32), 0, 31)
        else:
            pts = X[idx]
            p5[k] = best_color(pts.mean(0), pts)

    # Discrete Lloyd: re-assign against expanded 5-bit palette colours and
    # update each palette entry by exact local search.
    pal: Optional[Palette] = None
    for _ in range(discrete_iters):
        pal = _palette_from_rgb5(p5)
        labels = assign(pal.rgb_f)
        counts = np.bincount(labels, minlength=256)
        sums = np.stack([np.bincount(labels, weights=X[:, ch], minlength=256)
                         for ch in range(3)], axis=1)
        new5 = p5.copy()
        for k in range(256):
            if counts[k] == 0:
                continue
            pts = X[labels == k]
            new5[k] = best_color(sums[k] / counts[k], pts)
        if np.array_equal(new5, p5):
            break
        p5 = new5
    return _palette_from_rgb5(p5)


def quantize_frame(rgb: np.ndarray, pal: Palette) -> np.ndarray:
    """Map an (H,W,3) RGB8 frame to exact nearest expanded palette indices."""
    if _FAST_LIB is not None:
        src = np.ascontiguousarray(rgb, dtype=np.uint8)
        prgb = np.ascontiguousarray(pal.rgb, dtype=np.uint8)
        out = np.empty(src.shape[0] * src.shape[1], dtype=np.uint8)
        _FAST_LIB.gw_quantize_frame(src.ctypes.data,
                                    int(out.size),
                                    prgb.ctypes.data,
                                    out.ctypes.data)
        return out.reshape(src.shape[0], src.shape[1])
    x = rgb.reshape(-1, 3).astype(np.float32)
    C = pal.rgb_f
    cc = pal.rgb_f2
    out = np.empty(x.shape[0], dtype=np.uint8)
    for st in range(0, x.shape[0], 4096):
        xb = x[st:st + 4096]
        d = (xb * xb).sum(1)[:, None] + cc[None, :] - 2.0 * (xb @ C.T)
        out[st:st + 4096] = np.argmin(d, axis=1)
    return out.reshape(rgb.shape[0], rgb.shape[1])


def _tiles(idx: np.ndarray) -> np.ndarray:
    return idx.reshape(ROWS, TILE, COLS, TILE).transpose(0, 2, 1, 3).reshape(NTILES, TILE, TILE)


def _unpack_tiles(tiles: np.ndarray, dst: np.ndarray) -> None:
    dst[:] = tiles.reshape(ROWS, COLS, TILE, TILE).transpose(0, 2, 1, 3).reshape(H, W)


def _tile_distances(target: np.ndarray, rec: np.ndarray, pal: Palette) -> np.ndarray:
    d = pal.dist[target, rec]
    return d.reshape(ROWS, TILE, COLS, TILE).sum(axis=(1, 3)).reshape(NTILES).astype(np.int64)


def make_intra2(t_idx: np.ndarray, pal: Palette) -> Optional[Candidate]:
    """2-colour tile: op + 2 colours + 8-byte 1bpp bitmap = 11 bytes."""
    flat = t_idx.reshape(-1)
    uniq = np.unique(flat)
    pal_f = pal.rgb.astype(np.float32)
    if len(uniq) <= 2:
        if len(uniq) == 1:
            c0 = c1 = int(uniq[0])
            code = np.zeros(64, dtype=np.uint8)
        else:
            c0, c1 = int(uniq[0]), int(uniq[1])
            code = (flat == c1).astype(np.uint8)
        out = np.where(code.reshape(8, 8) != 0, c1, c0).astype(np.uint8)
        payload = bytes((OP_INTRA2, c0, c1)) + np.packbits(code, bitorder="little").tobytes()
        return Candidate(11, 0.0, OP_INTRA2, payload, out)

    t_rgb = pal_f[flat]
    mean = t_rgb.mean(0)
    c0 = t_rgb[int(np.argmax(((t_rgb - mean) ** 2).sum(1)))]
    c1 = t_rgb[int(np.argmax(((t_rgb - c0) ** 2).sum(1)))]
    for _ in range(4):
        d0 = ((t_rgb - c0) ** 2).sum(1)
        d1 = ((t_rgb - c1) ** 2).sum(1)
        a = d1 < d0
        if (~a).any():
            c0 = t_rgb[~a].mean(0)
        if a.any():
            c1 = t_rgb[a].mean(0)
    p = _nearest_palette_colors(np.stack([c0, c1]), pal.rgb)
    i0, i1 = int(p[0]), int(p[1])
    if i0 == i1:
        return None
    p0, p1 = pal_f[i0], pal_f[i1]
    d0 = ((t_rgb - p0) ** 2).sum(1)
    d1 = ((t_rgb - p1) ** 2).sum(1)
    a = d1 < d0
    code = a.astype(np.uint8)
    out = np.where(a.reshape(8, 8), i1, i0).astype(np.uint8)
    dist = float(np.minimum(d0, d1).sum())
    payload = bytes((OP_INTRA2, i0, i1)) + np.packbits(code, bitorder="little").tobytes()
    return Candidate(11, dist, OP_INTRA2, payload, out)


def _pack4(colors: Sequence[int], code: np.ndarray) -> bytes:
    g = code.reshape(16, 4).astype(np.uint8)
    packed = g[:, 0] | (g[:, 1] << 2) | (g[:, 2] << 4) | (g[:, 3] << 6)
    return bytes(int(c) for c in colors) + packed.tobytes()


def _assign4(t_rgb: np.ndarray, cols: Sequence[int], pal_f: np.ndarray):
    c = pal_f[np.asarray(cols, dtype=np.int64)]
    d = ((t_rgb[:, None, :] - c[None, :, :]) ** 2).sum(2)
    code = np.argmin(d, axis=1).astype(np.uint8)
    dist = float(d[np.arange(64), code].sum())
    return code, dist


def make_intra4(t_idx: np.ndarray, pal: Palette) -> Candidate:
    """4-colour tile: op + 4 colours + 16-byte 2bpp indices = 21 bytes."""
    flat = t_idx.reshape(-1)
    uniq = np.unique(flat)
    pal_f = pal.rgb.astype(np.float32)
    if len(uniq) <= 4:
        cols = [int(v) for v in uniq]
        while len(cols) < 4:
            cols.append(cols[-1])
        code = np.zeros(64, dtype=np.uint8)
        for j, c in enumerate(uniq):
            code[flat == c] = j
        out = np.asarray(cols, dtype=np.uint8)[code].reshape(8, 8)
        return Candidate(21, 0.0, OP_INTRA4, bytes((OP_INTRA4,)) + _pack4(cols, code), out)

    t_rgb = pal_f[flat]
    # Candidate A: four most frequent palette colours in the tile.
    counts = np.bincount(flat, minlength=256)
    top = np.argsort(counts, kind="stable")[-4:][::-1].astype(np.int64)
    code_a, dist_a = _assign4(t_rgb, top, pal_f)
    best_cols = [int(c) for c in top]
    best_code, best_dist = code_a, dist_a

    # Candidate B: deterministic 4-means, then snap centroids to the palette.
    mean = t_rgb.mean(0)
    cents = [t_rgb[int(np.argmax(((t_rgb - mean) ** 2).sum(1)))]]
    for _ in range(3):
        cc = np.stack(cents)
        d = ((t_rgb[:, None, :] - cc[None, :, :]) ** 2).sum(2)
        cents.append(t_rgb[int(np.argmax(d.min(1)))])
    cents = np.stack(cents)
    for _ in range(5):
        d = ((t_rgb[:, None, :] - cents[None, :, :]) ** 2).sum(2)
        lab = np.argmin(d, axis=1)
        for k in range(4):
            m = lab == k
            if m.any():
                cents[k] = t_rgb[m].mean(0)
    snapped = [int(v) for v in _nearest_palette_colors(cents, pal.rgb)]
    code_b, dist_b = _assign4(t_rgb, snapped, pal_f)
    if dist_b < best_dist:
        best_cols, best_code, best_dist = snapped, code_b, dist_b

    out = np.asarray(best_cols, dtype=np.uint8)[best_code].reshape(8, 8)
    return Candidate(21, best_dist, OP_INTRA4, bytes((OP_INTRA4,)) + _pack4(best_cols, best_code), out)


def make_solid(t_idx: np.ndarray, pal: Palette) -> Candidate:
    flat = t_idx.reshape(-1)
    t_rgb = pal.rgb[flat].astype(np.float32)
    mean = t_rgb.mean(0)
    c = int(_nearest_palette_colors(mean.reshape(1, 3), pal.rgb)[0])
    dist = float(((t_rgb - pal.rgb[c].astype(np.float32)) ** 2).sum())
    out = np.full((8, 8), c, dtype=np.uint8)
    return Candidate(2, dist, OP_SOLID, bytes((OP_SOLID, c)), out)


def _pack_codes(code: np.ndarray, bits: int) -> bytes:
    """Pack one local colour index per pixel: 1, 2, 3 or 4 bits LSB-first."""
    if bits == 1:
        return np.packbits(code.astype(np.uint8), bitorder="little").tobytes()
    if bits == 2:
        g = code.reshape(16, 4).astype(np.uint8)
        return (g[:, 0] | (g[:, 1] << 2) | (g[:, 2] << 4) | (g[:, 3] << 6)).tobytes()
    if bits == 3:
        g = code.reshape(8, 8).astype(np.uint32)
        w = (g[:, 0] | (g[:, 1] << 3) | (g[:, 2] << 6) | (g[:, 3] << 9)
             | (g[:, 4] << 12) | (g[:, 5] << 15) | (g[:, 6] << 18) | (g[:, 7] << 21))
        b = np.empty((8, 3), dtype=np.uint8)
        b[:, 0] = w & 0xFF
        b[:, 1] = (w >> 8) & 0xFF
        b[:, 2] = (w >> 16) & 0xFF
        return b.tobytes()
    if bits == 4:
        g = code.reshape(16, 4).astype(np.uint8)
        b = np.empty((16, 2), dtype=np.uint8)
        b[:, 0] = g[:, 0] | (g[:, 1] << 4)
        b[:, 1] = g[:, 2] | (g[:, 3] << 4)
        return b.tobytes()
    raise ValueError(bits)


def _unpack_codes(packed: bytes, bits: int) -> np.ndarray:
    if bits == 1:
        return np.unpackbits(np.frombuffer(packed, dtype=np.uint8), bitorder="little")[:64]
    code = np.empty(64, dtype=np.uint8)
    if bits == 2:
        b = np.frombuffer(packed, dtype=np.uint8)
        for j in range(16):
            v = b[j]
            code[j * 4:j * 4 + 4] = (v & 3, (v >> 2) & 3, (v >> 4) & 3, (v >> 6) & 3)
    elif bits == 3:
        b = np.frombuffer(packed, dtype=np.uint8).reshape(8, 3).astype(np.uint32)
        w = b[:, 0] | (b[:, 1] << 8) | (b[:, 2] << 16)
        for g in range(8):
            for j in range(8):
                code[g * 8 + j] = (w[g] >> (3 * j)) & 7
    elif bits == 4:
        b = np.frombuffer(packed, dtype=np.uint8).reshape(16, 2)
        for j in range(16):
            v0, v1 = int(b[j, 0]), int(b[j, 1])
            code[j * 4:j * 4 + 4] = (v0 & 15, (v0 >> 4) & 15, v1 & 15, (v1 >> 4) & 15)
    return code


def _intra_candidates(t_idx: np.ndarray, pal: Palette, pal_f: np.ndarray) -> List[Candidate]:
    """Generate solid / intra2 / intra4 / intra8 / intra16 (and raw if needed).

    Intra8 and intra16 use greedy facility-location colour selection directly
    on the tile's present palette colours, so the selected colours are always
    exact palette entries (no centroid snapping loss).  The greedy sequence is
    nested, giving 2/4/8/16-colour candidates in one pass.
    """
    if _FAST_LIB is not None:
        flat8 = np.ascontiguousarray(t_idx, dtype=np.uint8).reshape(-1)
        buf = _FAST_CAND_BUF
        buf.n = 0
        _FAST_LIB.gw_intra_tile(flat8.ctypes.data, pal_f.ctypes.data,
                                pal.dist.ctypes.data, ctypes.addressof(buf))
        out = []
        for i in range(buf.n):
            fc = buf.c[i]
            payload = ctypes.string_at(fc.payload, fc.payload_len)
            arr = None
            if fc.has_out:
                arr = np.frombuffer(ctypes.string_at(fc.out, 64),
                                    dtype=np.uint8).reshape(8, 8).copy()
            out.append(Candidate(fc.cost, fc.dist, fc.op, payload, arr))
        return out
    flat = np.ascontiguousarray(t_idx).reshape(-1)
    uniq, counts = np.unique(flat, return_counts=True)
    U = len(uniq)
    out: List[Candidate] = []

    # Solid tile.
    if U == 1:
        c = int(uniq[0])
        out.append(Candidate(2, 0.0, OP_SOLID, bytes((OP_SOLID, c)),
                             np.full((8, 8), c, dtype=np.uint8)))
        return out
    mean = (pal_f[uniq] * counts[:, None]).sum(0) / 64.0
    c = int(np.argmin(((pal_f - mean) ** 2).sum(1)))
    sdist = float((pal.dist[uniq, c].astype(np.int64) * counts).sum())
    out.append(Candidate(2, sdist, OP_SOLID, bytes((OP_SOLID, c)),
                         np.full((8, 8), c, dtype=np.uint8)))

    levels = (2, 4, 8, 16)
    # Greedy selection is needed for all K below U; the smallest K >= U is exact.
    first_exact = next((K for K in levels if K >= U), None)
    kmax = 16 if U > 16 else 0
    if kmax == 0:
        for K in levels:
            if K < U:
                kmax = K
    D = None
    greedy_cols: dict[int, np.ndarray] = {}
    greedy_dist: dict[int, float] = {}
    if kmax:
        D = pal.dist[np.ix_(uniq, uniq)].astype(np.float64)
        weighted = D * counts[None, :]
        sel: List[int] = [int(np.argmin(weighted.sum(axis=0)))]
        dmin = D[:, sel[0]].copy()
        for step in range(2, kmax + 1):
            gains = (np.maximum(0.0, dmin[:, None] - D) * counts[:, None]).sum(axis=0)
            j = int(np.argmax(gains))
            sel.append(j)
            dmin = np.minimum(dmin, D[:, j])
            if step in levels:
                greedy_cols[step] = uniq[sel].copy()
                greedy_dist[step] = float((dmin * counts).sum())

    uid = np.searchsorted(uniq, flat)
    uid_range = np.arange(U)
    pts = pal_f[uniq]
    pts2 = (pts * pts).sum(1)
    wts = counts.astype(np.float32)
    pal_f2 = pal.rgb_f2
    for K in levels:
        exact = first_exact is not None and K == first_exact
        if not exact and K >= U:
            continue
        if K > 16 or (first_exact is not None and K > first_exact):
            continue
        if K < U:
            cols = greedy_cols[K]
            dist = greedy_dist[K]
            # Refine with weighted k-means in RGB, then snap centroids back to
            # the GBA palette.  This can pick palette colours not present in the
            # tile, which is valuable on smooth gradients.
            if K <= REFINE_MAX_K:
                cents = pal_f[cols].copy()
                for _ in range(REFINE_ITERS):
                    dd = pts2[:, None] + (cents * cents).sum(1)[None, :] - 2.0 * (pts @ cents.T)
                    lab = np.argmin(dd, axis=1)
                    M = np.zeros((U, K), dtype=np.float32)
                    M[uid_range, lab] = wts
                    wsum = M.sum(0)
                    sums = M.T @ pts
                    nz = wsum > 0
                    cents[nz] = sums[nz] / wsum[nz, None]
                snapd = ((cents * cents).sum(1)[:, None] + pal_f2[None, :]
                         - 2.0 * (cents @ pal_f.T))
                scols = np.argmin(snapd, axis=1).astype(np.uint8)
                dsnap = pal.dist[np.ix_(uniq, scols)]
                slab = np.argmin(dsnap, axis=1)
                sdist = float((dsnap[uid_range, slab].astype(np.int64) * counts).sum())
                if sdist < dist:
                    cols = scols
                    dist = sdist
            subd = pal.dist[np.ix_(uniq, cols)][uid]
            code = np.argmin(subd, axis=1).astype(np.uint8)
        else:
            # Exact: one code per unique colour, padded to K entries.
            cols = np.empty(K, dtype=uniq.dtype)
            cols[:U] = uniq
            if K > U:
                cols[U:] = uniq[-1]
            code = np.searchsorted(uniq, flat).astype(np.uint8)
            dist = 0.0
        if K == 2:
            payload = bytes((OP_INTRA2, int(cols[0]), int(cols[1]))) + _pack_codes(code, 1)
            op = OP_INTRA2
        elif K == 4:
            payload = bytes((OP_INTRA4,)) + cols.astype(np.uint8).tobytes() + _pack_codes(code, 2)
            op = OP_INTRA4
        elif K == 8:
            payload = bytes((OP_INTRA8,)) + cols.astype(np.uint8).tobytes() + _pack_codes(code, 3)
            op = OP_INTRA8
        else:
            payload = bytes((OP_INTRA16,)) + cols.astype(np.uint8).tobytes() + _pack_codes(code, 4)
            op = OP_INTRA16
        out.append(Candidate(OP_COST[op], dist, op, payload,
                             cols[code].reshape(8, 8).astype(np.uint8)))

    if U > 16:
        out.append(Candidate(65, 0.0, OP_RAW, bytes((OP_RAW,)) + flat.astype(np.uint8).tobytes(), None))
    return out


_GRID_DIST_INVALID = 20_000_000
_GRID_DIST_PALETTE = None
_GRID_DIST_EXT = None


def _grid_dist_table(pal: Palette) -> np.ndarray:
    """Palette distance table padded with a 257th invalid-sentinel index."""
    global _GRID_DIST_PALETTE, _GRID_DIST_EXT
    if _GRID_DIST_PALETTE is pal and _GRID_DIST_EXT is not None:
        return _GRID_DIST_EXT
    ext = np.full((257, 257), _GRID_DIST_INVALID, dtype=np.int32)
    ext[:256, :256] = pal.dist
    _GRID_DIST_PALETTE = pal
    _GRID_DIST_EXT = ext
    return ext


def _search_shifts_grid(target: np.ndarray, rec: np.ndarray, pal: Palette,
                        min_dy: int, max_dy: int, min_dx: int, max_dx: int):
    """Vectorized exact SSD motion search for a dense rectangular shift grid.

    All shifts are batched through a padded uint16 view of rec; out-of-bounds
    pixels use sentinel palette index 256 with a distance above any valid 8x8
    tile score.  Argmin over shifts in (dy, dx) order preserves the original
    strict-< tie breaking, and invalid-only tiles return INF with dx=dy=0.
    """
    ny = max_dy - min_dy + 1
    nx = max_dx - min_dx + 1
    top, bottom = -min_dy, max_dy
    left, right = -min_dx, max_dx
    rec_pad = np.pad(rec.astype(np.uint16), ((top, bottom), (left, right)),
                     mode="constant", constant_values=256)
    windows = sliding_window_view(rec_pad, (H, W))  # (ny, nx, H, W)
    tgt = target.astype(np.uint16)
    dist = _grid_dist_table(pal)
    d = dist[tgt[None, None, :, :], windows]
    ts = d.reshape(ny, nx, ROWS, TILE, COLS, TILE).sum(axis=(3, 5)).astype(np.int64)
    INF = np.iinfo(np.int64).max
    ts[ts >= _GRID_DIST_INVALID] = INF
    flat = ts.reshape(ny * nx, NTILES)
    idx = np.argmin(flat, axis=0)
    cols = np.arange(NTILES)
    best = flat[idx, cols]
    valid = best < INF
    best_dx = np.where(valid, min_dx + (idx % nx), 0).astype(np.int16).reshape(ROWS, COLS)
    best_dy = np.where(valid, min_dy + (idx // nx), 0).astype(np.int16).reshape(ROWS, COLS)
    return best.reshape(ROWS, COLS), best_dx, best_dy


def _search_shifts(target: np.ndarray, rec: np.ndarray, pal: Palette,
                   shifts: Sequence[Tuple[int, int]]):
    """For each shift find per-tile SSD of target vs rec shifted by (dx,dy)."""
    # encode_frame's main search is a full ordered grid; use fast batched path.
    if len(shifts) >= 4:
        min_dy = min(s[0] for s in shifts)
        max_dy = max(s[0] for s in shifts)
        min_dx = min(s[1] for s in shifts)
        max_dx = max(s[1] for s in shifts)
        if (min_dy <= 0 <= max_dy and min_dx <= 0 <= max_dx
                and len(shifts) == (max_dy - min_dy + 1) * (max_dx - min_dx + 1)
                and list(shifts) == [(dy, dx)
                                     for dy in range(min_dy, max_dy + 1)
                                     for dx in range(min_dx, max_dx + 1)]):
            if _FAST_LIB is not None:
                t8 = np.ascontiguousarray(target, dtype=np.uint8)
                r8 = np.ascontiguousarray(rec, dtype=np.uint8)
                dtab = np.ascontiguousarray(pal.dist, dtype=np.int32)
                bd = np.empty((ROWS, COLS), dtype=np.int64)
                bx = np.empty((ROWS, COLS), dtype=np.int16)
                by = np.empty((ROWS, COLS), dtype=np.int16)
                _FAST_LIB.gw_search_shifts_grid(
                    t8.ctypes.data, r8.ctypes.data, dtab.ctypes.data,
                    min_dy, max_dy, min_dx, max_dx,
                    bd.ctypes.data, bx.ctypes.data, by.ctypes.data)
                return bd, bx, by
            return _search_shifts_grid(target, rec, pal,
                                       min_dy, max_dy, min_dx, max_dx)

    best_dist = np.full((ROWS, COLS), np.iinfo(np.int64).max, dtype=np.int64)
    best_dx = np.zeros((ROWS, COLS), dtype=np.int16)
    best_dy = np.zeros((ROWS, COLS), dtype=np.int16)
    d_full = np.empty((H, W), dtype=np.int32)

    for dy, dx in shifts:
        # Destination pixel (y,x) reads source (y+dy, x+dx).
        y0 = max(0, -dy)
        y1 = min(H, H - dy)
        x0 = max(0, -dx)
        x1 = min(W, W - dx)
        # Only tiles whose whole 8x8 destination rect is valid can use this shift.
        ty0 = (y0 + 7) // 8
        ty1 = y1 // 8
        tx0 = (x0 + 7) // 8
        tx1 = x1 // 8
        if ty1 <= ty0 or tx1 <= tx0:
            continue
        d_full[y0:y1, x0:x1] = pal.dist[target[y0:y1, x0:x1], rec[y0 + dy:y1 + dy, x0 + dx:x1 + dx]]
        ts = d_full.reshape(ROWS, TILE, COLS, TILE).sum(axis=(1, 3)).astype(np.int64)
        sub = ts[ty0:ty1, tx0:tx1]
        cur = best_dist[ty0:ty1, tx0:tx1]
        m = sub < cur
        if m.any():
            yy, xx = np.nonzero(m)
            yy += ty0
            xx += tx0
            best_dist[yy, xx] = sub[m]
            best_dx[yy, xx] = dx
            best_dy[yy, xx] = dy
    return best_dist, best_dx, best_dy


_LUMA_PAL = None
_LUMA_LUT = None


def _palette_luma(pal: Palette) -> np.ndarray:
    global _LUMA_PAL, _LUMA_LUT
    if _LUMA_PAL is pal and _LUMA_LUT is not None:
        return _LUMA_LUT
    lw = np.array([0.299, 0.587, 0.114], dtype=np.float32)
    _LUMA_PAL = pal
    _LUMA_LUT = (pal.rgb.astype(np.float32) @ lw).astype(np.float32)
    return _LUMA_LUT


def prepare_global_shift(target: np.ndarray, pal: Palette) -> np.ndarray:
    """Precompute the target half of the FFT global-motion correlation."""
    lut_luma = _palette_luma(pal)
    a = lut_luma[target]
    a = a - a.mean()
    return np.fft.rfft2(a, s=(2 * H, 2 * W))


def _find_global_shift(target: np.ndarray, rec: np.ndarray, pal: Palette,
                       rx: int = 16, ry: int = 10,
                       target_fft: Optional[np.ndarray] = None
                       ) -> Optional[Tuple[int, int, float]]:
    """Find a dominant frame translation with FFT cross-correlation of luma."""
    if np.array_equal(target, rec):
        return None
    lut_luma = _palette_luma(pal)
    if target_fft is None:
        a = lut_luma[target]
        a = a - a.mean()
        target_fft = np.fft.rfft2(a, s=(2 * H, 2 * W))
    b = lut_luma[rec]
    b = b - b.mean()
    ph, pw = 2 * H, 2 * W
    corr = np.fft.irfft2(target_fft * np.conj(np.fft.rfft2(b, s=(ph, pw))),
                         s=(ph, pw))
    # A source shift of (dx,dy) peaks at FFT lag index (-dy, -dx).
    ys = np.arange(-ry, ry + 1) % ph
    xs = np.arange(-rx, rx + 1) % pw
    sub = corr[np.ix_(ys, xs)]
    iy, ix = np.unravel_index(int(np.argmax(sub)), sub.shape)
    lag_y = int(ys[iy]) if ys[iy] <= ph // 2 else int(ys[iy]) - ph
    lag_x = int(xs[ix]) if xs[ix] <= pw // 2 else int(xs[ix]) - pw
    dy, dx = -lag_y, -lag_x
    if dx == 0 and dy == 0:
        return None
    total = H * W
    y0 = max(0, -dy)
    y1 = min(H, H - dy)
    x0 = max(0, -dx)
    x1 = min(W, W - dx)
    if (y1 - y0) * (x1 - x0) < 0.5 * total:
        return None
    base = float(pal.dist[target, rec].mean())
    score = float(pal.dist[target[y0:y1, x0:x1], rec[y0 + dy:y1 + dy, x0 + dx:x1 + dx]].mean())
    if score > base * 0.92:
        return None
    return dx, dy, score


def prepare_intra_candidates(
    target: np.ndarray,
    pal: Palette,
    cache: Optional[dict] = None,
    cache_limit: int = 8192,
) -> List[List[Candidate]]:
    """Build per-tile intra candidate lists once for reuse across lambdas.

    When cache is supplied, identical 8x8 palette-index tiles reuse their
    candidate list across frames in the same GOP/palette, which helps static
    and repeating regions.  Candidate lists are read-only during selection.
    """
    t_tiles = _tiles(target)
    pal_f = pal.rgb_f
    cand_lists: List[List[Candidate]] = []
    use_cache = cache is not None and cache_limit > 0
    for t in range(NTILES):
        t_idx = t_tiles[t]
        if use_cache:
            key = t_idx.tobytes()
            cs = cache.get(key)
            if cs is None:
                cs = _intra_candidates(t_idx, pal, pal_f)
                if len(cache) < cache_limit:
                    cache[key] = cs
            cand_lists.append(cs)
        else:
            cand_lists.append(_intra_candidates(t_idx, pal, pal_f))
    return cand_lists


def encode_frame(
    target: np.ndarray,
    rec: np.ndarray,
    pal: Palette,
    target_bytes: int,
    *,
    motion_range: Tuple[int, int] = (6, 4),
    use_global: bool = True,
    lam: Optional[float] = None,
    intra_lists: Optional[Sequence[Sequence[Candidate]]] = None,
    global_fft: Optional[np.ndarray] = None,
) -> Tuple[bytes, np.ndarray, np.ndarray, dict]:
    """Encode one normal interframe (or a hold).

    Returns (record_bytes, new_rec, new_rec_indices, stats).
    target_bytes is the total record size target (including header and mask).
    intra_lists may carry precomputed prepare_intra_candidates() output to
    avoid recomputing lambda-independent intra analysis in multi-lambda mode.
    """
    stats = {"op_counts": {}, "bytes": 0, "mse_ssd": 0}
    if np.array_equal(target, rec):
        return bytes((REC_HOLD,)), rec, rec, {"op_counts": {"hold": 1}, "bytes": 1, "mse_ssd": 0}

    t_tiles = _tiles(target)
    r_tiles = _tiles(rec)

    # Motion candidates: global vector plus per-tile local search.
    gshift = (_find_global_shift(target, rec, pal, target_fft=global_fft)
              if use_global else None)
    rx, ry = motion_range
    shifts = [(dy, dx) for dy in range(-ry, ry + 1) for dx in range(-rx, rx + 1)]
    copy_dist, copy_dx, copy_dy = _search_shifts(target, rec, pal, shifts)
    if gshift is not None:
        gdx, gdy, _ = gshift
        if (gdy, gdx) not in shifts:
            gd, gx, gy = _search_shifts(target, rec, pal, [(gdy, gdx)])
            # Merge the extra shift.
            m = (gd < copy_dist).reshape(ROWS, COLS)
            copy_dist = np.where(m, gd, copy_dist)
            copy_dx = np.where(m, gx, copy_dx)
            copy_dy = np.where(m, gy, copy_dy)

    skip_dist = _tile_distances(target, rec, pal).reshape(ROWS, COLS)
    pal_f = pal.rgb_f

    # Build per-tile candidate lists.
    cand_lists: List[List[Candidate]] = []
    for ty in range(ROWS):
        for tx in range(COLS):
            t_idx = t_tiles[ty * COLS + tx]
            r_idx = r_tiles[ty * COLS + tx]
            # Unchanged tile: skip (cost 0, distortion 0) dominates everything.
            if skip_dist[ty, tx] == 0:
                cand_lists.append([Candidate(0, 0.0, -1, b"", None)])
                continue
            cands: List[Candidate] = []
            c = Candidate(0, float(skip_dist[ty, tx]), -1, b"", None)
            cands.append(c)

            # Custom copy (cost 3).
            bd = int(copy_dist[ty, tx])
            dx = int(copy_dx[ty, tx])
            dy = int(copy_dy[ty, tx])
            if bd < np.iinfo(np.int64).max:
                src = rec[ty * 8 + dy:ty * 8 + dy + 8, tx * 8 + dx:tx * 8 + dx + 8]
                cands.append(Candidate(3, float(bd), OP_COPY,
                                       bytes((OP_COPY, dx & 0xFF, dy & 0xFF)), src.copy()))

            # Global copy (cost 1) if it is valid for this tile.
            if gshift is not None:
                gdx, gdy, _ = gshift
                sy, sx = ty * 8 + gdy, tx * 8 + gdx
                if sy >= 0 and sx >= 0 and sy + 8 <= H and sx + 8 <= W:
                    src = rec[sy:sy + 8, sx:sx + 8]
                    gd = float(pal.dist[t_idx, src].sum())
                    cands.append(Candidate(1, gd, OP_COPY_GLOBAL, bytes((OP_COPY_GLOBAL,)), src.copy()))

            if intra_lists is not None:
                cands.extend(intra_lists[ty * COLS + tx])
            else:
                cands.extend(_intra_candidates(t_idx, pal, pal_f))
            cand_lists.append(cands)

    fixed_overhead = 1 + MASK_BYTES
    # Conservative: reserve the 2-byte global header if global copy is possible.
    overhead_with_glob = fixed_overhead + (2 if gshift is not None else 0)
    target_ops = max(0, target_bytes - overhead_with_glob)
    if lam is None:
        chosen = _select_candidates(cand_lists, target_ops)
    else:
        chosen = _select_by_lambda(cand_lists, lam)
    ops_bytes = sum(c.cost for c in chosen)

    # If no tile selected a global copy, drop the global header and rebuild type 0.
    uses_global = any(c.op == OP_COPY_GLOBAL for c in chosen)
    header = bytearray()
    if uses_global:
        header.append(REC_NORMAL_GLOB)
        header.extend(struct.pack("bb", gshift[0], gshift[1]))
    else:
        header.append(REC_NORMAL)

    # Mask of tiles that receive an op (skip selected).
    mask = bytearray(MASK_BYTES)
    ops = bytearray()
    new_rec = rec.copy()
    for t, c in enumerate(chosen):
        if c.op == -1:
            continue
        mask[t >> 3] |= 1 << (t & 7)
        ops += c.payload
        ty, tx = divmod(t, COLS)
        if c.op == OP_RAW:
            # payload already holds the 64 index bytes after the opcode
            new_rec[ty * 8:ty * 8 + 8, tx * 8:tx * 8 + 8] = t_tiles[t]
        else:
            new_rec[ty * 8:ty * 8 + 8, tx * 8:tx * 8 + 8] = c.out
        name = "skip" if c.op == -1 else OP_NAMES[c.op]
        stats["op_counts"][name] = stats["op_counts"].get(name, 0) + 1

    record = bytes(header) + bytes(mask) + bytes(ops)
    # Holds are smaller than an empty normal frame.
    if not ops:
        return bytes((REC_HOLD,)), rec, rec, {"op_counts": {"hold": 1}, "bytes": 1, "mse_ssd": 0}

    stats["bytes"] = len(record)
    stats["ops_bytes"] = ops_bytes
    stats["gshift"] = None if gshift is None else (gshift[0], gshift[1])
    return record, new_rec, new_rec, stats


def encode_keyframe(target: np.ndarray, pal: Palette, target_ops_bytes: int,
                    lam: Optional[float] = None,
                    intra_lists: Optional[Sequence[Sequence[Candidate]]] = None) -> Tuple[bytes, np.ndarray, dict]:
    """Encode a keyframe: palette + one intra op per tile."""
    t_tiles = _tiles(target)
    pal_f = pal.rgb_f
    if intra_lists is None:
        cand_lists: List[List[Candidate]] = []
        for t in range(NTILES):
            t_idx = t_tiles[t]
            cand_lists.append(_intra_candidates(t_idx, pal, pal_f))
    else:
        cand_lists = list(intra_lists)

    if lam is None:
        chosen = _select_candidates(cand_lists, target_ops_bytes)
    else:
        chosen = _select_by_lambda(cand_lists, lam)
    ops = bytearray()
    new_rec = np.empty((H, W), dtype=np.uint8)
    counts = {}
    for t, c in enumerate(chosen):
        ops += c.payload
        name = OP_NAMES[c.op]
        counts[name] = counts.get(name, 0) + 1
        ty, tx = divmod(t, COLS)
        if c.op == OP_RAW:
            new_rec[ty * 8:ty * 8 + 8, tx * 8:tx * 8 + 8] = t_tiles[t]
        else:
            new_rec[ty * 8:ty * 8 + 8, tx * 8:tx * 8 + 8] = c.out
    record = bytes((REC_KEY,)) + pal.to_bytes() + bytes(ops)
    return record, new_rec, {"op_counts": counts, "bytes": len(record), "ops_bytes": len(ops)}


def _select_by_lambda(cand_lists: Sequence[Sequence[Candidate]], lam: float) -> List[Candidate]:
    """Unconstrained per-tile RD choice under a shared distortion/byte price."""
    chosen: List[Candidate] = []
    for cs in cand_lists:
        best = cs[0]
        best_v = best.dist + lam * best.cost
        for c in cs[1:]:
            v = c.dist + lam * c.cost
            if v < best_v:
                best, best_v = c, v
        chosen.append(best)
    return chosen


def _select_candidates(cand_lists: Sequence[Sequence[Candidate]], target_ops_bytes: int) -> List[Candidate]:
    """Rate-distortion selection under a byte budget for the op payloads."""
    n = len(cand_lists)
    maxk = max(len(c) for c in cand_lists)
    BIG = 1_000_000
    costs = np.full((n, maxk), BIG, dtype=np.int32)
    dists = np.full((n, maxk), np.inf, dtype=np.float64)
    for i, cs in enumerate(cand_lists):
        costs[i, :len(cs)] = [c.cost for c in cs]
        dists[i, :len(cs)] = [c.dist for c in cs]
    row = np.arange(n)

    def pick(lam: float):
        idx = np.argmin(dists + lam * costs, axis=1)
        chosen_here = [cand_lists[i][int(idx[i])] for i in range(n)]
        return chosen_here, int(costs[row, idx].sum())

    chosen, cost0 = pick(0.0)
    if cost0 > target_ops_bytes:
        lo, hi = 0.0, 1.0
        while True:
            chosen_hi, cost_hi = pick(hi)
            if cost_hi <= target_ops_bytes or hi > 1e12:
                break
            hi *= 2.0
        for _ in range(40):
            mid = 0.5 * (lo + hi)
            _, cost_mid = pick(mid)
            if cost_mid <= target_ops_bytes:
                hi = mid
            else:
                lo = mid
        chosen, cost = pick(hi)

    # Greedy upgrade with any leftover bytes, sorted by distortion saved per byte.
    used = sum(c.cost for c in chosen)
    remaining = target_ops_bytes - used
    if remaining > 0:
        upgrades = []
        for ti, cands in enumerate(cand_lists):
            cur = chosen[ti]
            for c in cands:
                extra = c.cost - cur.cost
                gain = cur.dist - c.dist
                if extra > 0 and gain > 0 and extra <= remaining:
                    upgrades.append((gain / extra, ti, c))
                elif extra == 0 and gain > 0:
                    upgrades.append((float("inf"), ti, c))
        upgrades.sort(key=lambda x: x[0], reverse=True)
        for ratio, ti, c in upgrades:
            cur = chosen[ti]
            extra = c.cost - cur.cost
            gain = cur.dist - c.dist
            if gain <= 0:
                continue
            if extra == 0:
                chosen[ti] = c
            elif extra <= remaining:
                chosen[ti] = c
                remaining -= extra
    return chosen


class StreamDecoder:
    """PC-side GVX1 decoder used to validate streams and render previews."""

    def __init__(self, stream: bytes, palette: Optional[Palette] = None):
        self.stream = stream
        self.pos = 0
        self.frame = np.zeros((H, W), dtype=np.uint8)
        self.palette_bytes = bytes(512)
        self.palette: Optional[Palette] = palette
        self.ended = False

    def _palette_rgb(self) -> np.ndarray:
        if self.palette is not None:
            return self.palette.rgb
        raw = np.frombuffer(self.palette_bytes, dtype="<u2")
        r5 = (raw & 31).astype(np.uint8)
        g5 = ((raw >> 5) & 31).astype(np.uint8)
        b5 = ((raw >> 10) & 31).astype(np.uint8)
        return np.stack([(r5 << 3) | (r5 >> 2), (g5 << 3) | (g5 >> 2), (b5 << 3) | (b5 >> 2)], axis=1)

    def next_record(self) -> Tuple[int, int]:
        p = self.stream
        if self.pos >= len(p):
            self.ended = True
            return REC_END, 0
        start = self.pos
        kind = p[self.pos]
        self.pos += 1
        if kind == REC_END:
            self.ended = True
            return REC_END, 1
        if kind == REC_HOLD:
            return REC_HOLD, 1
        if kind == REC_KEY:
            self.palette_bytes = p[self.pos:self.pos + 512]
            self.palette = None
            self.pos += 512
            new = np.empty_like(self.frame)
            for t in range(NTILES):
                op = p[self.pos]
                self.pos += 1
                ty, tx = divmod(t, COLS)
                if op == OP_SOLID:
                    c = p[self.pos]; self.pos += 1
                    new[ty * 8:ty * 8 + 8, tx * 8:tx * 8 + 8] = c
                elif op == OP_RAW:
                    tile = np.frombuffer(p[self.pos:self.pos + 64], dtype=np.uint8).reshape(8, 8)
                    self.pos += 64
                    new[ty * 8:ty * 8 + 8, tx * 8:tx * 8 + 8] = tile
                elif op == OP_INTRA2:
                    c0, c1 = p[self.pos], p[self.pos + 1]
                    bits = np.unpackbits(np.frombuffer(p[self.pos + 2:self.pos + 10], dtype=np.uint8),
                                         bitorder="little")
                    self.pos += 10
                    new[ty * 8:ty * 8 + 8, tx * 8:tx * 8 + 8] = np.where(bits.reshape(8, 8), c1, c0)
                elif op == OP_INTRA4:
                    cols = np.frombuffer(p[self.pos:self.pos + 4], dtype=np.uint8)
                    packed = np.frombuffer(p[self.pos + 4:self.pos + 20], dtype=np.uint8)
                    self.pos += 20
                    code = np.empty(64, dtype=np.uint8)
                    for j, b in enumerate(packed):
                        code[j * 4 + 0] = b & 3
                        code[j * 4 + 1] = (b >> 2) & 3
                        code[j * 4 + 2] = (b >> 4) & 3
                        code[j * 4 + 3] = (b >> 6) & 3
                    new[ty * 8:ty * 8 + 8, tx * 8:tx * 8 + 8] = cols[code].reshape(8, 8)
                elif op == OP_INTRA8:
                    cols = np.frombuffer(p[self.pos:self.pos + 8], dtype=np.uint8)
                    packed = p[self.pos + 8:self.pos + 32]
                    self.pos += 32
                    code = _unpack_codes(packed, 3)
                    new[ty * 8:ty * 8 + 8, tx * 8:tx * 8 + 8] = cols[code].reshape(8, 8)
                elif op == OP_INTRA16:
                    cols = np.frombuffer(p[self.pos:self.pos + 16], dtype=np.uint8)
                    packed = p[self.pos + 16:self.pos + 48]
                    self.pos += 48
                    code = _unpack_codes(packed, 4)
                    new[ty * 8:ty * 8 + 8, tx * 8:tx * 8 + 8] = cols[code].reshape(8, 8)
                else:
                    raise ValueError(f"bad keyframe op {op} at {self.pos - 1}")
            self.frame = new
            return REC_KEY, self.pos - start

        if kind in (REC_NORMAL, REC_NORMAL_GLOB):
            gdx = gdy = 0
            if kind == REC_NORMAL_GLOB:
                gdx, gdy = struct.unpack_from("bb", p, self.pos)
                self.pos += 2
            mask = p[self.pos:self.pos + MASK_BYTES]
            self.pos += MASK_BYTES
            new = self.frame.copy()
            for t in range(NTILES):
                if not (mask[t >> 3] & (1 << (t & 7))):
                    continue
                ty, tx = divmod(t, COLS)
                op = p[self.pos]; self.pos += 1
                if op == OP_COPY:
                    dx, dy = struct.unpack_from("bb", p, self.pos)
                    self.pos += 2
                    new[ty * 8:ty * 8 + 8, tx * 8:tx * 8 + 8] = \
                        self.frame[ty * 8 + dy:ty * 8 + dy + 8, tx * 8 + dx:tx * 8 + dx + 8]
                elif op == OP_COPY_GLOBAL:
                    new[ty * 8:ty * 8 + 8, tx * 8:tx * 8 + 8] = \
                        self.frame[ty * 8 + gdy:ty * 8 + gdy + 8, tx * 8 + gdx:tx * 8 + gdx + 8]
                elif op == OP_SOLID:
                    c = p[self.pos]; self.pos += 1
                    new[ty * 8:ty * 8 + 8, tx * 8:tx * 8 + 8] = c
                elif op == OP_RAW:
                    tile = np.frombuffer(p[self.pos:self.pos + 64], dtype=np.uint8).reshape(8, 8)
                    self.pos += 64
                    new[ty * 8:ty * 8 + 8, tx * 8:tx * 8 + 8] = tile
                elif op == OP_INTRA2:
                    c0, c1 = p[self.pos], p[self.pos + 1]
                    bits = np.unpackbits(np.frombuffer(p[self.pos + 2:self.pos + 10], dtype=np.uint8),
                                         bitorder="little")
                    self.pos += 10
                    new[ty * 8:ty * 8 + 8, tx * 8:tx * 8 + 8] = np.where(bits.reshape(8, 8), c1, c0)
                elif op == OP_INTRA4:
                    cols = np.frombuffer(p[self.pos:self.pos + 4], dtype=np.uint8)
                    packed = np.frombuffer(p[self.pos + 4:self.pos + 20], dtype=np.uint8)
                    self.pos += 20
                    code = np.empty(64, dtype=np.uint8)
                    for j, b in enumerate(packed):
                        code[j * 4 + 0] = b & 3
                        code[j * 4 + 1] = (b >> 2) & 3
                        code[j * 4 + 2] = (b >> 4) & 3
                        code[j * 4 + 3] = (b >> 6) & 3
                    new[ty * 8:ty * 8 + 8, tx * 8:tx * 8 + 8] = cols[code].reshape(8, 8)
                elif op == OP_INTRA8:
                    cols = np.frombuffer(p[self.pos:self.pos + 8], dtype=np.uint8)
                    packed = p[self.pos + 8:self.pos + 32]
                    self.pos += 32
                    code = _unpack_codes(packed, 3)
                    new[ty * 8:ty * 8 + 8, tx * 8:tx * 8 + 8] = cols[code].reshape(8, 8)
                elif op == OP_INTRA16:
                    cols = np.frombuffer(p[self.pos:self.pos + 16], dtype=np.uint8)
                    packed = p[self.pos + 16:self.pos + 48]
                    self.pos += 48
                    code = _unpack_codes(packed, 4)
                    new[ty * 8:ty * 8 + 8, tx * 8:tx * 8 + 8] = cols[code].reshape(8, 8)
                else:
                    raise ValueError(f"bad op {op} at {self.pos - 1}")
            self.frame = new
            return kind, self.pos - start
        raise ValueError(f"bad record type {kind} at {start}")

    def rgb(self) -> np.ndarray:
        return self._palette_rgb()[self.frame]
