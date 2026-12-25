#!/usr/bin/env python3
"""Encode a video into a self-contained, playable 32 MB GBA ROM (GVX1 codec)."""
from __future__ import annotations

import argparse
import ctypes
import json
import math
import os
import shutil
import subprocess
import sys
import time
from pathlib import Path

import numpy as np

HERE = Path(__file__).resolve().parent
ROOT = HERE.parent
sys.path.insert(0, str(HERE))
import vcodec as vc  # noqa: E402
import firmware as fw  # noqa: E402

LOGO = bytes([
    0x24, 0xFF, 0xAE, 0x51, 0x69, 0x9A, 0xA2, 0x21, 0x3D, 0x84, 0x82, 0x0A, 0x84, 0xE4, 0x09, 0xAD,
    0x11, 0x24, 0x8B, 0x98, 0xC0, 0x81, 0x7F, 0x21, 0xA3, 0x52, 0xBE, 0x19, 0x93, 0x09, 0xCE, 0x20,
    0x10, 0x46, 0x4A, 0x4A, 0xF8, 0x27, 0x31, 0xEC, 0x58, 0xC7, 0xE8, 0x33, 0x82, 0xE3, 0xCE, 0xBF,
    0x85, 0xF4, 0xDF, 0x94, 0xCE, 0x4B, 0x09, 0xC1, 0x94, 0x56, 0x8A, 0xC0, 0x13, 0x72, 0xA7, 0xFC,
    0x9F, 0x84, 0x4D, 0x73, 0xA3, 0xCA, 0x9A, 0x61, 0x58, 0x97, 0xA3, 0x27, 0xFC, 0x03, 0x98, 0x76,
    0x23, 0x1D, 0xC7, 0x61, 0x03, 0x04, 0xAE, 0x56, 0xBF, 0x38, 0x84, 0x00, 0x40, 0xA7, 0x0E, 0xFD,
    0xFF, 0x52, 0xFE, 0x03, 0x6F, 0x95, 0x30, 0xF1, 0x97, 0xFB, 0xC0, 0x85, 0x60, 0xD6, 0x80, 0x25,
    0xA9, 0x63, 0xBE, 0x03, 0x01, 0x4E, 0x38, 0xE2, 0xF9, 0xA2, 0x34, 0xFF, 0xBB, 0x3E, 0x03, 0x44,
    0x78, 0x00, 0x90, 0xCB, 0x88, 0x11, 0x3A, 0x94, 0x65, 0xC0, 0x7C, 0x63, 0x87, 0xF0, 0x3C, 0xAF,
    0xD6, 0x25, 0xE4, 0x8B, 0x38, 0x0A, 0xAC, 0x72, 0x21, 0xD4, 0xF8, 0x07,
])


def parse_size(text: str) -> int:
    t = text.strip().upper()
    mult = 1
    if t.endswith("M"):
        mult, t = 1024 * 1024, t[:-1]
    elif t.endswith("K"):
        mult, t = 1024, t[:-1]
    elif t.endswith("G"):
        mult, t = 1024 * 1024 * 1024, t[:-1]
    value = int(t, 0) * mult
    if value <= 0:
        raise argparse.ArgumentTypeError("size must be positive")
    return value


def parse_lambdas(text: str) -> list[float]:
    vals: list[float] = []
    for part in text.split(","):
        part = part.strip()
        if not part:
            continue
        try:
            v = float(part)
        except ValueError as exc:
            raise argparse.ArgumentTypeError(f"invalid lambda: {part!r}") from exc
        if not math.isfinite(v) or v <= 0.0:
            raise argparse.ArgumentTypeError("lambdas must be positive finite numbers")
        if v not in vals:
            vals.append(v)
    if not vals:
        raise argparse.ArgumentTypeError("lambda list cannot be empty")
    return vals


def _lam_tag(lam: float) -> str:
    return f"{lam:g}"


def generate_header(title: str) -> str:
    title_ascii = title.encode("ascii", "replace")[:12].ljust(12, b" ")
    fixed = title_ascii + b"AGVE" + b"00" + bytes([0x96, 0, 0]) + bytes(7) + bytes([0])
    assert len(fixed) == 29
    chk = (-(0x19 + sum(fixed))) & 0xFF
    lines = [
        "/* Generated GBA cartridge header (valid logo + complement checksum). */",
        '    .section .gbaheader,"ax",%progbits',
        "    .arm",
        "    .global _header",
        "_header:",
        "    b _start",
    ]
    for i in range(0, len(LOGO), 16):
        lines.append("    .byte " + ", ".join(f"0x{b:02X}" for b in LOGO[i:i + 16]))
    lines.append(f'    .ascii "{title_ascii.decode("ascii")}"')
    lines.append('    .ascii "AGVE"')
    lines.append('    .ascii "00"')
    lines.append("    .byte 0x96, 0x00, 0x00, 0x00, 0x00, 0x00, 0x00, 0x00, 0x00, 0x00, 0x00")
    lines.append(f"    .byte 0x{chk:02X}, 0x00, 0x00")
    return "\n".join(lines) + "\n"


def run(cmd: list[str], **kwargs) -> None:
    subprocess.run(cmd, check=True, **kwargs)


def extract_video_frames(src: str, work: Path, start: float | None, duration: float | None,
                         aspect: str = "crop") -> tuple[Path, int]:
    path = work / "frames.rgb"
    cmd = ["ffmpeg", "-v", "error", "-y"]
    if start is not None:
        cmd += ["-ss", str(start)]
    if duration is not None:
        cmd += ["-t", str(duration)]
    if aspect == "crop":
        # Center-crop the source to the GBA's native 3:2 frame before scaling,
        # so the picture fills the native 240x160 GBA canvas without geometric
        # distortion.
        prefilter = ("crop=w='trunc(min(iw,ih*3/2)/2)*2':"
                     "h='trunc(min(ih,iw*2/3)/2)*2',")
        vf = f"fps={vc.VIDEO_FPS_NUM}/{vc.VIDEO_FPS_DEN},{prefilter}scale={vc.W}:{vc.H}:flags=area"
    elif aspect == "letterbox":
        vf = (f"fps={vc.VIDEO_FPS_NUM}/{vc.VIDEO_FPS_DEN},"
              f"scale={vc.W}:{vc.H}:force_original_aspect_ratio=decrease:flags=area,"
              f"pad={vc.W}:{vc.H}:(ow-iw)/2:(oh-ih)/2:color=black")
    elif aspect == "stretch":
        vf = f"fps={vc.VIDEO_FPS_NUM}/{vc.VIDEO_FPS_DEN},scale={vc.W}:{vc.H}:flags=area"
    else:
        raise ValueError(f"unknown aspect mode: {aspect}")
    cmd += ["-i", src, "-an", "-vf", vf,
            "-f", "rawvideo", "-pix_fmt", "rgb24", str(path)]
    run(cmd)
    size = path.stat().st_size
    stride = vc.W * vc.H * 3
    n = size // stride
    if n <= 0:
        raise RuntimeError("ffmpeg produced no video frames")
    return path, n


def gsm_frame_count(n_video_frames: int) -> int:
    """GSM frames needed for n video frames (19 per 2 video frames, rounded up)."""
    return (n_video_frames * vc.AUDIO_IN_PER_VIDEO + vc.GSM_FRAME_SAMPLES - 1) // vc.GSM_FRAME_SAMPLES


def _find_libgsm() -> str | None:
    return vc.find_libgsm()

def encode_gsm_bytes(data: bytes, n_gsm: int, work: Path) -> bytes:
    """Encode 8 kHz signed 16-bit mono PCM to GSM 06.10 frames via libgsm."""
    lib_path = _find_libgsm()
    if lib_path is None:
        gsm_path = work / "audio.gsm"
        trim_path = work / "audio_trim.s16"
        run(["ffmpeg", "-v", "error", "-y", "-f", "s16le", "-ar", "8000", "-ac", "1",
             "-i", str(trim_path), "-c:a", "libgsm", "-f", "gsm", str(gsm_path)])
        return gsm_path.read_bytes()
    lib = vc.load_cdll(lib_path)
    lib.gsm_create.restype = ctypes.c_void_p
    lib.gsm_destroy.argtypes = [ctypes.c_void_p]
    lib.gsm_encode.argtypes = [
        ctypes.c_void_p,
        ctypes.POINTER(ctypes.c_short),
        ctypes.POINTER(ctypes.c_ubyte),
    ]
    lib.gsm_encode.restype = None
    state = lib.gsm_create()
    if not state:
        raise RuntimeError("libgsm gsm_create() failed")
    try:
        pcm = np.frombuffer(data, dtype="<i2")
        src = (ctypes.c_short * vc.GSM_FRAME_SAMPLES)()
        dst = (ctypes.c_ubyte * vc.GSM_FRAME_BYTES)()
        out = bytearray()
        for i in range(n_gsm):
            src[:] = pcm[i * vc.GSM_FRAME_SAMPLES:(i + 1) * vc.GSM_FRAME_SAMPLES].tolist()
            lib.gsm_encode(state, src, dst)
            out += bytes(dst)
        return bytes(out)
    finally:
        lib.gsm_destroy(state)


def extract_audio(src: str, work: Path, start: float | None, duration: float | None,
                  n_frames: int, no_audio: bool) -> bytes:
    """Resample/normalise audio and encode as GSM 06.10 at the GSM Player rate."""
    if no_audio:
        return b""
    n_gsm = gsm_frame_count(n_frames)
    target_samples = n_gsm * vc.GSM_FRAME_SAMPLES
    raw_path = work / "audio_resampled.s16"
    trim_path = work / "audio_trim.s16"
    gsm_path = work / "audio.gsm"

    # Mono, loudness-normalised, then resampled to the 18,157.16 Hz playback
    # rate.  The GSM encoder is told this is 8 kHz (the GSM Player trick), so
    # its bitstream is decoded and played back at 18,157.16 Hz.
    af = ("pan=mono|c0=0.5*c0+0.5*c1,"
          "loudnorm=I=-8:TP=-1.8:LRA=5,"
          f"aresample={vc.GSM_INPUT_RATE:.9f}:resampler=soxr")
    cmd = ["ffmpeg", "-v", "error", "-y"]
    if start is not None:
        cmd += ["-ss", str(start)]
    if duration is not None:
        cmd += ["-t", str(duration)]
    cmd += ["-i", src, "-vn", "-af", af, "-ac", "1", "-f", "s16le", str(raw_path)]
    try:
        run(cmd)
        data = raw_path.read_bytes()
    except Exception as exc:  # video without audio track, etc.
        print(f"warning: audio extraction failed ({exc}); using silence", file=sys.stderr)
        data = b""
    need = target_samples * 2
    if len(data) < need:
        data = data + bytes(need - len(data))
    else:
        data = data[:need]
    trim_path.write_bytes(data)
    audio = encode_gsm_bytes(data, n_gsm, work)
    gsm_path.write_bytes(audio)
    expected = n_gsm * vc.GSM_FRAME_BYTES
    if len(audio) != expected:
        raise RuntimeError(f"libgsm produced {len(audio)} bytes, expected {expected}")
    return audio


def detect_gops(frames: np.memmap, n: int, cut_mad: float, min_gop: int, max_gop: int):
    mad = np.empty(n, dtype=np.float32)
    mad[0] = 0.0
    step = 64
    for s in range(1, n, step):
        e = min(n, s + step)
        d = np.abs(frames[s:e].astype(np.int16) - frames[s - 1:e - 1].astype(np.int16))
        mad[s:e] = d.mean(axis=(1, 2, 3))
    del d
    gops = []
    start = 0
    forced = 0
    cuts = 0
    for i in range(1, n):
        length = i - start
        is_cut = float(mad[i]) > cut_mad
        if is_cut and length >= min_gop:
            gops.append((start, i))
            start = i
            cuts += 1
        elif length >= max_gop:
            gops.append((start, i))
            start = i
            forced += 1
    gops.append((start, n))
    return gops, mad, cuts, forced


def collect_samples(frames, start: int, end: int, target: int = 60000) -> np.ndarray:
    """Unbiased per-frame pixel sample for palette training.

    A fixed stride through the frame aliases with small strides and
    permanently misses pixel columns, which badly biases palettes.  Pick a
    random subset of each frame instead so every spatial region is covered.
    """
    length = end - start
    per_frame = max(128, min(vc.FRAME_PIXELS, target // max(1, length)))
    rng = np.random.default_rng(0xC0FFEE + start)
    out = np.empty((length * per_frame, 3), dtype=np.uint8)
    for k, i in enumerate(range(start, end)):
        flat = frames[i].reshape(-1, 3)
        if per_frame >= len(flat):
            out[k * per_frame:(k + 1) * per_frame] = flat[:per_frame]
        else:
            pick = rng.choice(len(flat), per_frame, replace=False)
            out[k * per_frame:(k + 1) * per_frame] = flat[pick]
    return out


# ---------------------------------------------------------------------------
# Parallel GOP encoding (one worker task per GOP; GOPs are independent streams).
# Worker globals are initialised from the memmapped source frames.
_WORKER_FRAMES = None


def _init_worker(frames_path: str, n_frames: int) -> None:
    global _WORKER_FRAMES
    _WORKER_FRAMES = np.memmap(frames_path, dtype=np.uint8, mode="r",
                               shape=(n_frames, vc.H, vc.W, 3))


def _load_or_build_palette(frames, s: int, e: int, gi: int, cache_dir):
    path = None
    if cache_dir:
        path = os.path.join(cache_dir, f"pal_{gi:04d}.npy")
        if os.path.exists(path):
            return vc._palette_from_rgb5(np.load(path))
    samples = collect_samples(frames, s, e)
    pal = vc.build_palette(samples, seed=gi + 1)
    if path is not None:
        os.makedirs(cache_dir, exist_ok=True)
        tmp = f"{path}.{os.getpid()}.tmp.npy"
        np.save(tmp, pal.rgb5)
        os.replace(tmp, path)
    return pal


def _encode_gop_key(task):
    gi, s, e, key_budget, lam, cache_dir = task
    frames = _WORKER_FRAMES
    pal = _load_or_build_palette(frames, s, e, gi, cache_dir)
    target_key = vc.quantize_frame(frames[s], pal)
    krec, krec_idx, kstats = vc.encode_keyframe(target_key, pal, key_budget, lam=lam)
    src = np.asarray(frames[s])
    diff = pal.rgb[krec_idx].astype(np.int16) - src.astype(np.int16)
    mse = int((diff.astype(np.int32) ** 2).sum())
    return gi, pal, krec, krec_idx, kstats, mse, src.size


def _encode_gop_frames(task):
    gi, s, e, pal, key_rec, gop_budget, cfg = task
    frames = _WORKER_FRAMES
    rec = key_rec.copy()
    out = bytearray()
    used = 0
    remaining = gop_budget
    remaining_frames = e - s - 1
    mse_sum = 0
    sample_count = 0
    op_counts = {}
    for i in range(s + 1, e):
        target = vc.quantize_frame(frames[i], pal)
        target_total = remaining // max(1, remaining_frames)
        record, new_rec, rec, stats = vc.encode_frame(
            target, rec, pal, max(1, target_total),
            motion_range=cfg["motion_range"],
            use_global=cfg["use_global"],
            lam=cfg.get("lam"),
        )
        out += record
        used += len(record)
        remaining -= len(record)
        remaining_frames -= 1
        for k, v in stats["op_counts"].items():
            op_counts[k] = op_counts.get(k, 0) + v
        src = np.asarray(frames[i])
        diff = pal.rgb[rec].astype(np.int16) - src.astype(np.int16)
        mse_sum += int((diff.astype(np.int32) ** 2).sum())
        sample_count += src.size
    return gi, bytes(out), used, mse_sum, sample_count, op_counts


def _encode_gop_multilambda(task):
    """Encode one GOP for several lambdas in one traversal.

    Quantization and _intra_candidates depend only on the target frame and
    palette, not on lambda or the reconstructed reference.  Computing them
    once per frame and sharing them across all lambda states removes ~90% of
    the repeated work of independent --lambda passes while keeping each
    lambda's motion search, reference reconstruction and RD selection exact.
    The per-GOP intra cache also reuses identical tiles across frames.
    """
    gi, s, e, lams, key_budget, cfg, palette_cache, multi_dir = task
    frames = _WORKER_FRAMES
    pal = _load_or_build_palette(frames, s, e, gi, palette_cache)
    pal_rgb16 = pal.rgb.astype(np.int16)

    key_cache = {}
    target_key = vc.quantize_frame(frames[s], pal)
    key_intra = vc.prepare_intra_candidates(target_key, pal, key_cache)
    src_key = np.asarray(frames[s]).astype(np.int16)
    states = []
    for lam in lams:
        krec, krec_idx, kstats = vc.encode_keyframe(
            target_key, pal, key_budget, lam=lam, intra_lists=key_intra)
        diff = pal_rgb16[krec_idx] - src_key
        ksse = int((diff.astype(np.int32) ** 2).sum())
        op_counts = {"key_" + k: v for k, v in kstats["op_counts"].items()}
        states.append({
            "lam": lam,
            "key_rec": krec,
            "rec": krec_idx,
            "key_bytes": len(krec),
            "normal": bytearray(),
            "normal_bytes": 0,
            "sse": ksse,
            "samples": int(src_key.size),
            "op_counts": op_counts,
        })

    intra_cache = {}
    for i in range(s + 1, e):
        target = vc.quantize_frame(frames[i], pal)
        need_intra = any(not np.array_equal(target, st["rec"]) for st in states)
        intra_lists = (vc.prepare_intra_candidates(target, pal, intra_cache)
                       if need_intra else None)
        global_fft = (vc.prepare_global_shift(target, pal)
                      if need_intra and cfg["use_global"] else None)
        src = np.asarray(frames[i]).astype(np.int16)
        for st in states:
            record, new_rec, rec, stats = vc.encode_frame(
                target, st["rec"], pal, 1,
                motion_range=cfg["motion_range"],
                use_global=cfg["use_global"],
                lam=st["lam"],
                intra_lists=intra_lists,
                global_fft=global_fft,
            )
            st["rec"] = rec
            st["normal"] += record
            st["normal_bytes"] += len(record)
            for k, v in stats["op_counts"].items():
                st["op_counts"][k] = st["op_counts"].get(k, 0) + v
            diff = pal_rgb16[rec] - src
            st["sse"] += int((diff.astype(np.int32) ** 2).sum())
            st["samples"] += int(src.size)

    out = []
    for st in states:
        tag = _lam_tag(st["lam"])
        gop_dir = Path(multi_dir) / f"gops_lam{tag}"
        gop_dir.mkdir(parents=True, exist_ok=True)
        (gop_dir / f"gop_{gi:04d}.bin").write_bytes(st["key_rec"] + bytes(st["normal"]))
        out.append({
            "lam": st["lam"],
            "key_bytes": st["key_bytes"],
            "normal_bytes": st["normal_bytes"],
            "sse": st["sse"],
            "samples": st["samples"],
            "op_counts": st["op_counts"],
        })
    return gi, out


def _prepare_gop_palette(task):
    gi, s, e, cache_dir = task
    _load_or_build_palette(_WORKER_FRAMES, s, e, gi, cache_dir)
    return gi


def close_memmaps(*objects) -> None:
    """Close np.memmap handles so Windows can unlink temporary files."""
    global _WORKER_FRAMES
    all_objects = list(objects)
    if _WORKER_FRAMES is not None:
        all_objects.append(_WORKER_FRAMES)
        _WORKER_FRAMES = None
    for obj in all_objects:
        mm = getattr(obj, "_mmap", None)
        if mm is not None:
            try:
                mm.close()
            except (BufferError, OSError, ValueError):
                pass


def _encode_multilambda(args, frames, frames_path: Path, n_frames: int, gops,
                        audio_bytes: int, total_video_budget: int, work: Path,
                        payload_dir: Path, t0: float, duration_s: float,
                        n_gsm: int, n_cuts: int, n_forced: int) -> int:
    lams = args.lambdas
    multi_dir = Path(args.multi_dir)
    multi_dir.mkdir(parents=True, exist_ok=True)
    for lam in lams:
        (multi_dir / f"gops_lam{_lam_tag(lam)}").mkdir(parents=True, exist_ok=True)
    cfg = {"motion_range": (args.local_rx, args.local_ry),
           "use_global": not args.no_global_motion, "lam": None}
    normal_count = n_frames - len(gops)
    palette_cache = args.palette_cache or str(work / "palettes")
    os.makedirs(palette_cache, exist_ok=True)
    missing_pal = [gi for gi in range(len(gops))
                   if not os.path.exists(os.path.join(palette_cache, f"pal_{gi:04d}.npy"))]
    if missing_pal:
        print(f"      building {len(missing_pal)} GOP palettes", flush=True)
        pal_tasks = [(gi, gops[gi][0], gops[gi][1], palette_cache) for gi in missing_pal]
        pal_workers = min(args.jobs, len(pal_tasks))
        if pal_workers > 1:
            from concurrent.futures import ProcessPoolExecutor
            with ProcessPoolExecutor(max_workers=pal_workers, initializer=_init_worker,
                                     initargs=(str(frames_path), n_frames)) as ex:
                list(ex.map(_prepare_gop_palette, pal_tasks))
        else:
            _init_worker(str(frames_path), n_frames)
            for t in pal_tasks:
                _prepare_gop_palette(t)

    # When there are fewer GOPs than workers, split the lambda list into
    # balanced groups so idle cores help with short clips.  Intra work is
    # repeated per group, but core count wins; with enough GOPs groups=1 and
    # each worker shares intra across all lambdas.
    n_groups = min(len(lams), max(1, args.jobs // max(1, len(gops))))
    base, extra = divmod(len(lams), n_groups)
    groups: list[list[float]] = []
    pos = 0
    for k in range(n_groups):
        sz = base + (1 if k < extra else 0)
        groups.append(lams[pos:pos + sz])
        pos += sz
    tasks = []
    for gi, (s, e) in enumerate(gops):
        for glams in groups:
            tasks.append((gi, s, e, glams, args.key_budget, cfg, palette_cache,
                          str(multi_dir)))

    print(f"[4/5] encoding frames for {len(lams)} lambdas in {len(tasks)} tasks "
          f"({len(gops)} GOPs, {n_groups} lambda group{'s' if n_groups != 1 else ''})",
          flush=True)
    results_by_lam = {lam: [None] * len(gops) for lam in lams}
    encode_t0 = time.time()
    last_log = 0.0
    work_done = 0
    total_work = normal_count * len(lams)
    if args.jobs > 1:
        from concurrent.futures import ProcessPoolExecutor, as_completed
        with ProcessPoolExecutor(max_workers=args.jobs, initializer=_init_worker,
                                 initargs=(str(frames_path), n_frames)) as ex:
            futures = [ex.submit(_encode_gop_multilambda, t) for t in tasks]
            for fut in as_completed(futures):
                gi, lam_results = fut.result()
                for item in lam_results:
                    results_by_lam[item["lam"]][gi] = item
                work_done += (gops[gi][1] - gops[gi][0] - 1) * len(lam_results)
                now = time.time()
                if now - last_log > 3.0 or work_done >= total_work:
                    elapsed = now - encode_t0
                    equiv = min(normal_count, int(round(work_done / len(lams))))
                    print(f"      {equiv}/{normal_count} normals | "
                          f"{work_done}/{total_work} lambda-work | "
                          f"elapsed {elapsed:.1f}s", flush=True)
                    last_log = now
    else:
        _init_worker(str(frames_path), n_frames)
        for task in tasks:
            gi, lam_results = _encode_gop_multilambda(task)
            for item in lam_results:
                results_by_lam[item["lam"]][gi] = item
            work_done += (gops[gi][1] - gops[gi][0] - 1) * len(lam_results)
            now = time.time()
            if now - last_log > 3.0 or work_done >= total_work:
                elapsed = now - encode_t0
                equiv = min(normal_count, int(round(work_done / len(lams))))
                print(f"      {equiv}/{normal_count} normals | "
                      f"{work_done}/{total_work} lambda-work | "
                      f"elapsed {elapsed:.1f}s", flush=True)
                last_log = now

    audio_stats = {
        "enabled": not args.no_audio,
        "codec": "GSM 06.10 full-rate (libgsm)",
        "rate_hz": vc.GSM_INPUT_RATE,
        "output_rate_hz": vc.AUDIO_OUTPUT_RATE,
        "bits": 8, "channels": 1,
        "gsm_frames": n_gsm,
        "gsm_frame_bytes": vc.GSM_FRAME_BYTES,
        "samples_per_video_frame": vc.AUDIO_IN_PER_VIDEO,
        "output_bytes_per_video_frame": vc.AUDIO_OUT_BYTES_PER_VIDEO,
        "bytes": audio_bytes,
    }
    accum = [{"key_bytes": 0, "normal_used": 0, "sse": 0, "samples": 0,
              "op_counts": {}, "gops": []} for _ in lams]
    for li, lam in enumerate(lams):
        for gi, (s, e) in enumerate(gops):
            item = results_by_lam[lam][gi]
            ac = accum[li]
            ac["key_bytes"] += item["key_bytes"]
            ac["normal_used"] += item["normal_bytes"]
            ac["sse"] += item["sse"]
            ac["samples"] += item["samples"]
            ac["gops"].append({
                "start": s, "end": e,
                "key_bytes": item["key_bytes"],
                "normal_bytes": item["normal_bytes"],
                "mse": item["sse"] / max(1, item["samples"]),
            })
            for k, v in item["op_counts"].items():
                ac["op_counts"][k] = ac["op_counts"].get(k, 0) + v

    for lam, ac in zip(lams, accum):
        key_bytes_total = ac["key_bytes"]
        normal_used = ac["normal_used"]
        video_bytes = key_bytes_total + normal_used + 1  # final REC_END
        mse = ac["sse"] / max(1, ac["samples"])
        psnr = 10.0 * math.log10((255.0 * 255.0) / max(mse, 1e-12))
        stats = {
            "input": os.path.abspath(args.input),
            "output": os.path.abspath(args.output),
            "work_dir": str(work.resolve()),
            "width": vc.W, "height": vc.H,
            "display_fps": 16777216 / 280896,
            "video_fps": vc.VIDEO_FPS_NUM / vc.VIDEO_FPS_DEN,
            "frames_per_video_frame": vc.FRAMES_PER_VIDEO,
            "frames": n_frames,
            "duration_seconds": duration_s,
            "audio": dict(audio_stats),
            "rom_size": args.rom_size,
            "reserve": args.reserve,
            "video_budget": total_video_budget,
            "video_bytes": video_bytes,
            "keyframes": len(gops),
            "scene_cuts": n_cuts,
            "max_length_splits": n_forced,
            "key_bytes": key_bytes_total,
            "normal_budget": total_video_budget - key_bytes_total - 1,
            "normal_used": normal_used,
            "normal_avg_bytes": normal_used / max(1, normal_count),
            "key_budget_target": args.key_budget,
            "rate_control": "lambda",
            "lambda": lam,
            "over_budget": video_bytes > total_video_budget,
            "avg_record_bytes": (video_bytes - 1) / max(1, n_frames),
            "psnr_db_vs_source": psnr,
            "psnr_db_vs_120x80_source": psnr,
            "op_counts": ac["op_counts"],
            "gops": ac["gops"],
            "elapsed_seconds": time.time() - t0,
        }
        stats_path = multi_dir / f"lam{_lam_tag(lam)}.json"
        stats_path.write_text(json.dumps(stats, indent=2))
        print(f"      lambda {_lam_tag(lam)}: video {video_bytes} bytes, "
              f"PSNR {psnr:.2f} dB, stats: {stats_path}", flush=True)

    if not args.keep_temp:
        close_memmaps(frames)
        for name in ("frames.rgb", "audio_resampled.s16", "audio_trim.s16",
                     "audio.gsm", "audio.raw"):
            try:
                (work / name).unlink()
            except (FileNotFoundError, PermissionError):
                pass
    return 0


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("-i", "--input", required=True, help="input video file (anything ffmpeg reads)")
    ap.add_argument("-o", "--output", required=True, help="output .gba ROM")
    ap.add_argument("--start", type=float, default=None, help="start time in seconds")
    ap.add_argument("--duration", type=float, default=None, help="duration in seconds")
    ap.add_argument("--rom-size", type=parse_size, default=parse_size("32M"),
                    help="padded ROM size (default 32M, maximum for GBA)")
    ap.add_argument("--reserve", type=parse_size, default=parse_size("128K"),
                    help="bytes reserved for header/code (default 128K)")
    ap.add_argument("--title", default="GBA VIDEO", help="up to 12 ASCII characters for the ROM header")
    ap.add_argument("--frames-per-video", type=int, default=5,
                    help="display frames per video frame (5 = 11.9455 fps, 4 = 14.9319 fps; default 5)")
    ap.add_argument("--cut-mad", type=float, default=45.0, help="scene-cut mean absolute difference threshold")
    ap.add_argument("--min-gop", type=int, default=None,
                    help="minimum GOP length in video frames (default scales with cadence: 12 at cadence 5)")
    ap.add_argument("--max-gop", type=int, default=None,
                    help="maximum GOP length in video frames (default scales with cadence: 144 at cadence 5)")
    ap.add_argument("--key-budget", type=int, default=None,
                    help="tile-op byte target for keyframes (palette adds 512 bytes; default 40 bytes per tile)")
    ap.add_argument("--lambda", dest="lam", type=float, default=None,
                    help="global Lagrangian RD mode: per-tile cost in distortion units per byte "
                         "(typical 300-500; reallocates bytes to hard frames instead of per-frame budgets)")
    ap.add_argument("--lambdas", type=parse_lambdas, default=None, metavar="L1,L2,...",
                    help="encode several --lambda candidates in one shared traversal (requires "
                         "--multi-dir and --skip-build); writes per-lambda GOP streams/stats")
    ap.add_argument("--multi-dir", default=None,
                    help="output directory for --lambdas gops_lam*/ and lam*.json candidate files")
    ap.add_argument("--local-rx", type=int, default=5, help="per-tile motion search radius x")
    ap.add_argument("--local-ry", type=int, default=3, help="per-tile motion search radius y")
    ap.add_argument("--no-global-motion", action="store_true", help="disable global pan vectors")
    ap.add_argument("--no-audio", action="store_true", help="omit audio (silent ROM)")
    ap.add_argument("--boot", dest="boot_animation", action="store_true", default=True,
                    help="include the GVX1/VIDEO boot animation and startup chime (default)")
    ap.add_argument("--no-boot", dest="boot_animation", action="store_false",
                    help="skip the boot animation and start the video immediately")
    ap.add_argument("--aspect", choices=("crop", "letterbox", "stretch"), default="crop",
                    help="how to fit non-3:2 sources to the GBA canvas: crop to fill (default), "
                         "letterbox, or stretch")
    ap.add_argument("--work", default=str(ROOT / "build" / "work"), help="temporary work directory")
    ap.add_argument("--reuse-frames", action="store_true",
                    help="reuse an existing <work>/frames.rgb instead of extracting video frames")
    ap.add_argument("--reuse-audio", action="store_true",
                    help="reuse an existing <work>/audio.gsm instead of running ffmpeg audio filters")
    ap.add_argument("--palette-cache", default=None,
                    help="directory to cache per-GOP 256-colour palettes across runs (pal_XXXX.npy)")
    ap.add_argument("--save-gops", default=None,
                    help="directory to save each GOP's encoded stream (gop_XXXX.bin) for budget mixing")
    ap.add_argument("--allow-overrun", action="store_true",
                    help="write payloads/stats even if a fixed-lambda candidate exceeds the ROM budget "
                         "(for use with encoder/mix_gops.py)")
    ap.add_argument("--payload-dir", default=None,
                    help="directory for audio.bin/video.bin (default build/; must be build/ if building ROM)")
    ap.add_argument("--keep-temp", action="store_true", help="keep frames.rgb and other temp files")
    ap.add_argument("--stats", default=None, help="write JSON stats here (default: output path + .json)")
    ap.add_argument("--cross", default=os.environ.get("CROSS", "arm-none-eabi-"),
                    help="toolchain prefix or absolute path prefix (default: arm-none-eabi-)")
    ap.add_argument("--firmware-template", default=os.environ.get("GBA_FIRMWARE_TEMPLATE"),
                    help="prebuilt firmware template (skips make/ARM toolchain)")
    ap.add_argument("--skip-build", action="store_true", help="write payloads only, do not build the ROM")
    ap.add_argument("--no-pad", action="store_true", help="do not pad the ROM to --rom-size (debug)")
    ap.add_argument("--jobs", type=int, default=1,
                    help="parallel GOP encode workers (default 1; GOPs are independent)")
    args = ap.parse_args()
    if args.frames_per_video < 1 or args.frames_per_video > 10:
        ap.error("--frames-per-video must be 1..10")
    if args.lambdas:
        if args.lam is not None:
            ap.error("--lambdas and --lambda are mutually exclusive")
        if not args.multi_dir:
            ap.error("--lambdas requires --multi-dir")
        if not args.skip_build:
            ap.error("--lambdas requires --skip-build")
    elif args.multi_dir:
        ap.error("--multi-dir requires --lambdas")
    vc.set_frames_per_video(args.frames_per_video)
    if args.key_budget is None:
        args.key_budget = 40 * vc.NTILES
    if args.min_gop is None:
        args.min_gop = max(2, round(12 * 5 / args.frames_per_video))
    if args.max_gop is None:
        args.max_gop = max(args.min_gop + 1, round(144 * 5 / args.frames_per_video))
    if args.rom_size < 256 * 1024 or (args.rom_size & (args.rom_size - 1)):
        ap.error("--rom-size must be a power of two and at least 256K")
    if args.rom_size > 32 * 1024 * 1024:
        ap.error("--rom-size cannot exceed 32M (largest GBA cartridge)")

    t0 = time.time()
    work = Path(args.work)
    work.mkdir(parents=True, exist_ok=True)
    build = ROOT / "build"
    build.mkdir(exist_ok=True)
    payload_dir = Path(args.payload_dir) if args.payload_dir else build
    payload_dir.mkdir(parents=True, exist_ok=True)
    if not args.skip_build and payload_dir.resolve() != build.resolve():
        ap.error("--payload-dir must be build/ unless --skip-build is used")

    if args.reuse_frames:
        frames_path = work / "frames.rgb"
        if not frames_path.exists():
            ap.error(f"--reuse-frames: {frames_path} does not exist")
        stride = vc.W * vc.H * 3
        n_frames = frames_path.stat().st_size // stride
        if n_frames <= 0 or frames_path.stat().st_size != n_frames * stride:
            ap.error(f"--reuse-frames: {frames_path} has an unexpected size")
        print(f"[1/5] reusing video frames ({vc.W}x{vc.H} @ {vc.VIDEO_FPS_NUM/vc.VIDEO_FPS_DEN:.4f} fps)", flush=True)
    else:
        print(f"[1/5] extracting video frames ({vc.W}x{vc.H} @ {vc.VIDEO_FPS_NUM/vc.VIDEO_FPS_DEN:.4f} fps)", flush=True)
        frames_path, n_frames = extract_video_frames(args.input, work, args.start, args.duration,
                                                      args.aspect)
    frames = np.memmap(frames_path, dtype=np.uint8, mode="r",
                       shape=(n_frames, vc.H, vc.W, 3))
    duration_s = n_frames / (vc.VIDEO_FPS_NUM / vc.VIDEO_FPS_DEN)
    print(f"      {n_frames} video frames, {duration_s:.2f} s of playback", flush=True)

    n_gsm = gsm_frame_count(n_frames)
    if args.reuse_audio and not args.no_audio:
        print(f"[2/5] reusing GSM audio ({vc.GSM_INPUT_RATE:.2f} Hz input, "
              f"{vc.AUDIO_IN_PER_VIDEO / vc.GSM_FRAME_SAMPLES:g} GSM frames / video frame)", flush=True)
        gsm_src = work / "audio.gsm"
        if not gsm_src.exists():
            ap.error(f"--reuse-audio: {gsm_src} does not exist")
        audio = gsm_src.read_bytes()
        expected = n_gsm * vc.GSM_FRAME_BYTES
        if len(audio) != expected:
            ap.error(f"--reuse-audio: {gsm_src} is {len(audio)} bytes, expected {expected}")
    else:
        print(f"[2/5] extracting GSM audio ({vc.GSM_INPUT_RATE:.2f} Hz input, "
              f"{vc.AUDIO_IN_PER_VIDEO / vc.GSM_FRAME_SAMPLES:g} GSM frames / video frame)", flush=True)
        audio = extract_audio(args.input, work, args.start, args.duration, n_frames, args.no_audio)
    audio_bytes = len(audio)
    (payload_dir / "audio.bin").write_bytes(audio)
    (payload_dir / "payload_header.bin").write_bytes(fw.payload_header(audio_bytes, 0, args.boot_animation))

    print("[3/5] scene detection and GOP palettes", flush=True)
    gops, mad, n_cuts, n_forced = detect_gops(frames, n_frames, args.cut_mad, args.min_gop, args.max_gop)
    print(f"      {len(gops)} GOPs ({n_cuts} scene cuts, {n_forced} max-length splits), "
          f"avg {n_frames/len(gops):.1f} frames", flush=True)

    total_video_budget = args.rom_size - args.reserve - audio_bytes
    if total_video_budget <= 0:
        raise RuntimeError(f"audio ({audio_bytes} bytes) does not fit in ROM budget")

    if args.lambdas:
        return _encode_multilambda(
            args, frames, frames_path, n_frames, gops, audio_bytes,
            total_video_budget, work, payload_dir, t0, duration_s, n_gsm,
            n_cuts, n_forced)

    key_infos = []
    key_bytes_total = 0
    key_t0 = time.time()
    if args.jobs > 1:
        from concurrent.futures import ProcessPoolExecutor
        key_tasks = [(gi, s, e, args.key_budget, args.lam, args.palette_cache)
                     for gi, (s, e) in enumerate(gops)]
        with ProcessPoolExecutor(max_workers=args.jobs, initializer=_init_worker,
                                 initargs=(str(frames_path), n_frames)) as ex:
            for gi, pal, krec, krec_idx, kstats, kmse, ksamples in ex.map(_encode_gop_key, key_tasks):
                s, e = gops[gi]
                key_infos.append({"palette": pal, "record": krec, "rec": krec_idx,
                                  "stats": kstats, "start": s, "end": e,
                                  "mse": kmse, "samples": ksamples})
                key_bytes_total += len(krec)
    else:
        for gi, (s, e) in enumerate(gops):
            pal = _load_or_build_palette(frames, s, e, gi, args.palette_cache)
            target_key = vc.quantize_frame(frames[s], pal)
            krec, krec_idx, kstats = vc.encode_keyframe(target_key, pal, args.key_budget, lam=args.lam)
            src = np.asarray(frames[s])
            diff = pal.rgb[krec_idx].astype(np.int16) - src.astype(np.int16)
            kmse = int((diff.astype(np.int32) ** 2).sum())
            key_infos.append({"palette": pal, "record": krec, "rec": krec_idx,
                              "stats": kstats, "start": s, "end": e,
                              "mse": kmse, "samples": src.size})
            key_bytes_total += len(krec)
    normal_count = n_frames - len(gops)
    min_required = key_bytes_total + 1 + normal_count  # end marker + at least hold per normal frame
    if min_required > total_video_budget:
        raise RuntimeError(
            f"video does not fit: need at least {min_required} bytes, budget is {total_video_budget} bytes "
            f"(ROM {args.rom_size}, reserve {args.reserve}, audio {audio_bytes}). "
            f"Use --no-audio, a shorter clip, or a larger --rom-size (up to 32M).")
    normal_budget = total_video_budget - key_bytes_total - 1
    print(f"      keyframes total {key_bytes_total} bytes; normal frames {normal_count}, "
          f"normal budget {normal_budget} bytes ({normal_budget/max(1,normal_count):.1f} B/frame), "
          f"palettes ready in {time.time()-key_t0:.1f}s", flush=True)

    print("[4/5] encoding frames", flush=True)
    video = bytearray()
    normal_used = 0
    normal_done = 0
    mse_sum = 0
    sample_count = 0
    op_counts = {}
    gop_normal_bytes = [0] * len(gops)
    gop_mse = [0.0] * len(gops)
    save_dir = None
    if args.save_gops:
        save_dir = Path(args.save_gops)
        save_dir.mkdir(parents=True, exist_ok=True)
    encode_t0 = time.time()
    last_log = time.time()
    cfg = {"motion_range": (args.local_rx, args.local_ry),
           "use_global": not args.no_global_motion,
           "lam": args.lam}

    if args.jobs > 1:
        from concurrent.futures import ProcessPoolExecutor
        results = [None] * len(gops)
        if args.lam is not None:
            tasks = []
            for gi, (s, e) in enumerate(gops):
                info = key_infos[gi]
                tasks.append((gi, s, e, info["palette"], info["rec"], 0, cfg))
            with ProcessPoolExecutor(max_workers=args.jobs, initializer=_init_worker,
                                     initargs=(str(frames_path), n_frames)) as ex:
                for res in ex.map(_encode_gop_frames, tasks):
                    results[res[0]] = res
        else:
            rem_budget = normal_budget
            rem_frames = normal_count
            tasks = []
            budgets = []
            for gi, (s, e) in enumerate(gops):
                ng = e - s - 1
                if ng <= 0:
                    gop_budget = 0
                elif rem_frames <= ng:
                    gop_budget = rem_budget
                else:
                    gop_budget = (rem_budget * ng) // rem_frames
                rem_budget -= gop_budget
                rem_frames -= ng
                budgets.append(gop_budget)
                info = key_infos[gi]
                tasks.append((gi, s, e, info["palette"], info["rec"], gop_budget, cfg))
            with ProcessPoolExecutor(max_workers=args.jobs, initializer=_init_worker,
                                     initargs=(str(frames_path), n_frames)) as ex:
                for res in ex.map(_encode_gop_frames, tasks):
                    results[res[0]] = res
            # GOP-level budgets lose any slack at GOP boundaries (e.g. last frame is
            # a hold).  Re-encode the binding GOPs with that slack redistributed.
            leftover = normal_budget - sum(r[2] for r in results)
            if leftover > 64:
                binders = [gi for gi, r in enumerate(results)
                           if budgets[gi] - r[2] <= 128 and gops[gi][1] - gops[gi][0] > 1]
                if not binders:
                    binders = [gi for gi in range(len(gops)) if gops[gi][1] - gops[gi][0] > 1]
                if binders:
                    slack_b = sum(budgets[gi] - results[gi][2] for gi in binders)
                    extra_total = leftover - slack_b
                else:
                    extra_total = 0
                if binders and extra_total > 0:
                    total_n = sum(gops[gi][1] - gops[gi][0] - 1 for gi in binders)
                    extra_left = extra_total
                    pass2 = []
                    for k, gi in enumerate(binders):
                        ng = gops[gi][1] - gops[gi][0] - 1
                        if k == len(binders) - 1:
                            extra = extra_left
                        else:
                            extra = (extra_total * ng) // max(1, total_n)
                        extra_left -= extra
                        s, e = gops[gi]
                        info = key_infos[gi]
                        pass2.append((gi, s, e, info["palette"], info["rec"], budgets[gi] + extra, cfg))
                    with ProcessPoolExecutor(max_workers=args.jobs, initializer=_init_worker,
                                             initargs=(str(frames_path), n_frames)) as ex:
                        for res in ex.map(_encode_gop_frames, pass2):
                            results[res[0]] = res
        for gi, res in enumerate(results):
            _, data, used, gmse, gsamples, gop_ops = res
            info = key_infos[gi]
            video += info["record"]
            video += data
            gop_normal_bytes[gi] = used
            gt_samples = info["samples"] + gsamples
            if save_dir is not None:
                (save_dir / f"gop_{gi:04d}.bin").write_bytes(bytes(info["record"]) + data)
            normal_used += used
            normal_done += gops[gi][1] - gops[gi][0] - 1
            mse_sum += info["mse"] + gmse
            sample_count += info["samples"] + gsamples
            gop_mse[gi] = (info["mse"] + gmse) / max(1, gt_samples)
            for k, v in info["stats"]["op_counts"].items():
                op_counts["key_" + k] = op_counts.get("key_" + k, 0) + v
            for k, v in gop_ops.items():
                op_counts[k] = op_counts.get(k, 0) + v
            info["rec"] = None
            now = time.time()
            if now - last_log > 10:
                elapsed = now - encode_t0
                rate = normal_done / max(elapsed, 1e-6)
                eta = (normal_count - normal_done) / max(rate, 1e-6)
                print(f"      {normal_done}/{normal_count} normals | "
                      f"avg {normal_used/max(1,normal_done):.0f} B/f | {rate:.1f} fps | ETA {eta:.0f}s",
                      flush=True)
                last_log = now
    else:
        for gi, (s, e) in enumerate(gops):
            info = key_infos[gi]
            pal: vc.Palette = info["palette"]
            gop_start_off = len(video)
            video += info["record"]
            rec = info["rec"].copy()
            # include keyframe in quality stats
            mse_sum += info["mse"]
            sample_count += info["samples"]
            gop_gmse = 0
            gop_gsamples = 0
            gop_nbytes = 0
            for k, v in info["stats"]["op_counts"].items():
                op_counts["key_" + k] = op_counts.get("key_" + k, 0) + v

            for i in range(s + 1, e):
                target = vc.quantize_frame(frames[i], pal)
                remaining_frames = normal_count - normal_done
                remaining_budget = normal_budget - normal_used
                target_total = remaining_budget // remaining_frames
                record, new_rec, rec, stats = vc.encode_frame(
                    target, rec, pal, max(1, target_total),
                    motion_range=cfg["motion_range"],
                    use_global=cfg["use_global"],
                    lam=args.lam,
                )
                video += record
                normal_used += len(record)
                normal_done += 1
                gop_nbytes += len(record)
                for k, v in stats["op_counts"].items():
                    op_counts[k] = op_counts.get(k, 0) + v
                src = np.asarray(frames[i])
                diff = pal.rgb[rec].astype(np.int16) - src.astype(np.int16)
                gdiff = int((diff.astype(np.int32) ** 2).sum())
                mse_sum += gdiff
                sample_count += src.size
                gop_gmse += gdiff
                gop_gsamples += src.size

                now = time.time()
                if normal_done % 200 == 0 or now - last_log > 20:
                    elapsed = now - encode_t0
                    rate = normal_done / max(elapsed, 1e-6)
                    eta = (normal_count - normal_done) / max(rate, 1e-6)
                    print(f"      frame {i+1}/{n_frames} | {normal_done}/{normal_count} normals | "
                          f"avg {normal_used/max(1,normal_done):.0f} B/f | {rate:.1f} fps | ETA {eta:.0f}s",
                          flush=True)
                    last_log = now
            gop_normal_bytes[gi] = gop_nbytes
            gop_mse[gi] = (info["mse"] + gop_gmse) / max(1, info["samples"] + gop_gsamples)
            if save_dir is not None:
                (save_dir / f"gop_{gi:04d}.bin").write_bytes(bytes(video[gop_start_off:]))
            # free palette references after use
            info["rec"] = None
    video.append(vc.REC_END)
    video_bytes = len(video)
    if video_bytes > total_video_budget and not args.allow_overrun:
        raise RuntimeError(f"internal budget overrun: video {video_bytes} > budget {total_video_budget}")
    (payload_dir / "video.bin").write_bytes(video)
    (payload_dir / "payload_header.bin").write_bytes(fw.payload_header(audio_bytes, len(video), args.boot_animation))

    mse = mse_sum / max(1, sample_count)
    psnr = 10.0 * math.log10((255.0 * 255.0) / max(mse, 1e-12))
    stats = {
        "input": os.path.abspath(args.input),
        "output": os.path.abspath(args.output),
        "work_dir": str(work.resolve()),
        "width": vc.W, "height": vc.H,
        "display_fps": 16777216 / 280896,
        "video_fps": vc.VIDEO_FPS_NUM / vc.VIDEO_FPS_DEN,
        "frames_per_video_frame": vc.FRAMES_PER_VIDEO,
        "frames": n_frames,
        "duration_seconds": duration_s,
        "audio": {
            "enabled": not args.no_audio,
            "codec": "GSM 06.10 full-rate (libgsm)",
            "rate_hz": vc.GSM_INPUT_RATE,
            "output_rate_hz": vc.AUDIO_OUTPUT_RATE,
            "bits": 8, "channels": 1,
            "gsm_frames": n_gsm,
            "gsm_frame_bytes": vc.GSM_FRAME_BYTES,
            "samples_per_video_frame": vc.AUDIO_IN_PER_VIDEO,
            "output_bytes_per_video_frame": vc.AUDIO_OUT_BYTES_PER_VIDEO,
            "bytes": audio_bytes,
        },
        "rom_size": args.rom_size,
        "reserve": args.reserve,
        "video_budget": total_video_budget,
        "video_bytes": video_bytes,
        "keyframes": len(gops),
        "scene_cuts": n_cuts,
        "max_length_splits": n_forced,
        "key_bytes": key_bytes_total,
        "normal_budget": normal_budget,
        "normal_used": normal_used,
        "normal_avg_bytes": normal_used / max(1, normal_count),
        "key_budget_target": args.key_budget,
        "rate_control": "lambda" if args.lam is not None else "budget",
        "boot_animation": bool(args.boot_animation),
        "lambda": args.lam,
        "over_budget": video_bytes > total_video_budget,
        "avg_record_bytes": (video_bytes - 1) / n_frames,
        "psnr_db_vs_source": psnr,
        "psnr_db_vs_120x80_source": psnr,
        "op_counts": op_counts,
        "gops": [{"start": s, "end": e, "key_bytes": len(info["record"]),
                  "normal_bytes": gop_normal_bytes[gi], "mse": gop_mse[gi]}
                 for gi, ((s, e), info) in enumerate(zip(gops, key_infos))],
    }

    rom_bytes = None
    if not args.skip_build:
        print("[5/5] building GBA ROM", flush=True)
        out_path = Path(args.output)
        out_path.parent.mkdir(parents=True, exist_ok=True)
        if args.firmware_template:
            raw, rom, code_bytes = fw.pack_rom_from_template(
                args.firmware_template, audio, bytes(video), args.title,
                args.rom_size, args.no_pad, args.boot_animation)
            (build / "gba.raw.gba").write_bytes(raw)
            out_path.write_bytes(rom)
            rom_bytes = len(rom)
            stats["code_bytes"] = code_bytes
            stats["rom_bytes"] = rom_bytes
        else:
            (build / "header.s").write_text(generate_header(args.title))
            cmd = ["make", "-B", "-C", str(ROOT), "build/gba.raw.gba",
                   f"CROSS={args.cross}", f"FRAMES_PER_VIDEO={vc.FRAMES_PER_VIDEO}"]
            run(cmd)
            raw = (build / "gba.raw.gba").read_bytes()
            if len(raw) > args.rom_size:
                raise RuntimeError(f"built ROM ({len(raw)} bytes) exceeds --rom-size {args.rom_size}")
            if args.no_pad:
                rom = raw
            else:
                rom = raw + bytes([0xFF]) * (args.rom_size - len(raw))
            out_path.write_bytes(rom)
            rom_bytes = len(rom)
            stats["code_bytes"] = len(raw) - audio_bytes - video_bytes
            stats["rom_bytes"] = rom_bytes
    stats["elapsed_seconds"] = time.time() - t0

    stats_path = Path(args.stats) if args.stats else Path(args.output).with_suffix(".json")
    stats_path.parent.mkdir(parents=True, exist_ok=True)
    stats_path.write_text(json.dumps(stats, indent=2))

    if not args.keep_temp:
        close_memmaps(frames)
        for name in ("frames.rgb", "audio_resampled.s16", "audio_trim.s16", "audio.gsm", "audio.raw"):
            try:
                (work / name).unlink()
            except (FileNotFoundError, PermissionError):
                pass

    print(f"done: {n_frames} frames, video {video_bytes} bytes "
          f"({(video_bytes - 1)/n_frames:.1f} B/frame), PSNR {psnr:.2f} dB, "
          f"elapsed {time.time()-t0:.1f}s", flush=True)
    if rom_bytes:
        print(f"ROM: {args.output} ({rom_bytes} bytes), stats: {stats_path}", flush=True)
    return 0


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except KeyboardInterrupt:
        raise SystemExit(130)
