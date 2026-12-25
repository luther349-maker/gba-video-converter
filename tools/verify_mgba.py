#!/usr/bin/env python3
"""Verify mGBA captures of a native 240x160 GVX1 ROM.

Checks:
  * every captured display screenshot is pixel-exact (5-bit GBA RGB) against a
    PC-decoded stream frame, with a single constant startup offset and the
    configured cadence (video frame = FRAMES_PER_VIDEO display frames);
  * captured stereo audio matches the GSM payload's 2:1 interpolated FIFO
    waveform (allowing the mGBA 0.75 output scaling and startup filtering),
    has no dropouts/desync, and is silent after the stream ends;
  * optional WATCH telemetry printed by mgba_fullcheck (e.g. audio_underruns).
"""
from __future__ import annotations

import argparse
import ctypes
import glob
import json
import os
import re
import struct
import sys
from pathlib import Path

import numpy as np

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "encoder"))
import firmware as fw  # noqa: E402
import vcodec as vc  # noqa: E402


def decode_gsm(audio: bytes) -> np.ndarray:
    lib = ctypes.CDLL("libgsm.so.1")
    lib.gsm_create.restype = ctypes.c_void_p
    lib.gsm_decode.argtypes = [ctypes.c_void_p, ctypes.c_char_p, ctypes.POINTER(ctypes.c_short)]
    lib.gsm_destroy.argtypes = [ctypes.c_void_p]
    g = lib.gsm_create()
    if not g:
        raise RuntimeError("libgsm gsm_create() failed")
    out = (ctypes.c_short * vc.GSM_FRAME_SAMPLES)()
    n_gsm = len(audio) // vc.GSM_FRAME_BYTES
    pcm = np.empty(n_gsm * vc.GSM_FRAME_SAMPLES, dtype=np.int16)
    try:
        for i in range(n_gsm):
            fr = audio[i * vc.GSM_FRAME_BYTES:(i + 1) * vc.GSM_FRAME_BYTES]
            if lib.gsm_decode(g, fr, out) != 0:
                pcm[i * vc.GSM_FRAME_SAMPLES:(i + 1) * vc.GSM_FRAME_SAMPLES] = 0
            else:
                pcm[i * vc.GSM_FRAME_SAMPLES:(i + 1) * vc.GSM_FRAME_SAMPLES] = np.frombuffer(out, dtype=np.int16)
    finally:
        lib.gsm_destroy(g)
    return pcm


def rom_payload(rom_path: Path, template_path: Path):
    prefix, guard, suffix = fw.load_template(template_path)
    assert not guard
    rom = rom_path.read_bytes()
    assert len(rom) == 32 * 1024 * 1024
    off = len(prefix)
    assert rom[off:off + 8] == fw.PAYLOAD_MAGIC
    audio_len, video_len, flags = struct.unpack_from("<III", rom, off + 8)
    assert flags & ~fw.BOOT_FLAG == 0
    audio = rom[off + fw.PAYLOAD_HEADER_BYTES:off + fw.PAYLOAD_HEADER_BYTES + audio_len]
    vstart = (off + fw.PAYLOAD_HEADER_BYTES + audio_len + 3) & ~3
    video = rom[vstart:vstart + video_len]
    return audio, video, bool(flags & fw.BOOT_FLAG)


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--rom", required=True)
    ap.add_argument("--stats", default=None, help="stats JSON (default: ROM path with .json)")
    ap.add_argument("--template", default=str(ROOT / "gba" / "firmware_template.bin"))
    ap.add_argument("--shots-prefix", required=True,
                    help="prefix used with mgba_fullcheck (reads PREFIX_<frame>.raw)")
    ap.add_argument("--audio", required=True, help="captured s16le stereo raw from mgba_fullcheck")
    ap.add_argument("--mgba-log", default=None, help="optional mgba_fullcheck stderr log")
    ap.add_argument("--expect-watch", action="append", default=[], metavar="NAME=VALUE",
                    help="assert a WATCH telemetry value from --mgba-log")
    args = ap.parse_args()

    rom_path = Path(args.rom)
    stats_path = Path(args.stats) if args.stats else rom_path.with_suffix(".json")
    st = json.loads(stats_path.read_text())
    vc.set_frames_per_video(int(st.get("frames_per_video_frame", 4)))
    fpv = vc.FRAMES_PER_VIDEO
    nframes = int(st["frames"])
    assert st.get("width") == vc.W == 240 and st.get("height") == vc.H == 160
    audio, video, boot_animation = rom_payload(rom_path, Path(args.template))
    if "boot_animation" in st:
        assert bool(st["boot_animation"]) == boot_animation, \
            (st["boot_animation"], boot_animation)

    # ---- video screenshots -------------------------------------------------
    shot_files = {}
    for path in glob.glob(str(args.shots_prefix) + "_*.raw"):
        m = re.search(r"_(\d+)\.raw$", path)
        if m:
            shot_files[int(m.group(1))] = path
    if not shot_files:
        raise SystemExit(f"no screenshots matching {args.shots_prefix}_*.raw")
    print(f"video: {len(shot_files)} screenshots, {nframes} PC frames @ {fpv} display frames each "
          f"({vc.VIDEO_FPS_NUM / vc.VIDEO_FPS_DEN:.4f} fps)")

    # Allow for the boot animation plus power-on/VBlank startup delay when the
    # ROM enables it; boot-off builds should start within ~2 s.
    MAX_START = 420 if boot_animation else 120
    needed = set()
    for f in shot_files:
        base = f // fpv
        lo = max(0, base - MAX_START // fpv - 2)
        hi = min(nframes - 1, base + 1)
        needed.update(range(lo, hi + 1))
        if base >= nframes - 1:
            needed.add(nframes - 1)

    dec = vc.StreamDecoder(video)
    stored = {}
    for i in range(nframes):
        k, _ = dec.next_record()
        if k == vc.REC_END:
            raise SystemExit(f"unexpected REC_END at frame {i}")
        if i in needed:
            stored[i] = np.ascontiguousarray(dec.rgb() >> 3, dtype=np.uint8)
    k, _ = dec.next_record()
    assert k == vc.REC_END and dec.pos == len(video)

    allowed_O = np.ones(MAX_START + 1, dtype=bool)
    matches_log = []
    boot_shots = []
    for f in sorted(shot_files):
        raw = np.fromfile(shot_files[f], dtype="<u4").reshape(vc.H, vc.W)
        m5 = np.ascontiguousarray(np.stack([
            (raw & 0xFF) >> 3,
            ((raw >> 8) & 0xFF) >> 3,
            ((raw >> 16) & 0xFF) >> 3,
        ], axis=-1), dtype=np.uint8)
        base = f // fpv
        lo = max(0, base - MAX_START // fpv - 2)
        hi = min(nframes - 1, base + 1)
        if base >= nframes - 1:
            hi = nframes - 1
        exact = []
        best = (1e9, None)
        for i in range(lo, hi + 1):
            fr = stored.get(i)
            if fr is None:
                continue
            if np.array_equal(m5, fr):
                exact.append(i)
            else:
                mae = float(np.abs(m5.astype(np.int16) - fr.astype(np.int16)).mean())
                if mae < best[0]:
                    best = (mae, i)
        if not exact:
            if boot_animation:
                boot_shots.append((f, raw, best))
                continue
            raise AssertionError(f"display frame {f}: no exact PC frame match near {base} "
                                 f"(best MAE {best[0]:.4f} at frame {best[1]})")
        matches_log.append((f, exact))
        shot_ok = np.zeros(MAX_START + 1, dtype=bool)
        for i in exact:
            if i == nframes - 1:
                max_o = f - i * fpv
                if max_o >= 0:
                    shot_ok[:min(MAX_START, max_o) + 1] = True
            else:
                lo_o = max(0, f - i * fpv - (fpv - 1))
                hi_o = min(MAX_START, f - i * fpv)
                if lo_o <= hi_o:
                    shot_ok[lo_o:hi_o + 1] = True
        allowed_O &= shot_ok

    if not matches_log:
        raise AssertionError("no screenshot matched a PC video frame; "
                             f"unmatched: {[f for f, _, _ in boot_shots][:10]}")
    valid_O = np.flatnonzero(allowed_O)
    if len(valid_O) == 0:
        raise AssertionError("screenshots do not fit a constant cadence/startup offset; "
                             f"sample matches: {matches_log[:10]}")
    if boot_shots:
        # Screenshots without a PC-frame match can only belong to the boot
        # animation, so they must all precede the earliest possible first
        # video frame.
        earliest_video = int(valid_O[0])
        late = [(f, best) for f, _, best in boot_shots if f >= earliest_video]
        if late:
            f, best = late[0]
            raise AssertionError(f"display frame {f}: no exact PC frame match near {f // fpv} "
                                 f"(best MAE {best[0]:.4f} at frame {best[1]}); "
                                 f"video cannot start before display frame {earliest_video}")
        for f, raw, _ in boot_shots:
            mean = float(raw.mean())
            assert mean > 60.0, f"boot screenshot {f} is unexpectedly dark (mean {mean:.1f})"
        print(f"boot animation: {len(boot_shots)} screenshot(s) before video start: "
              f"{[f for f, _, _ in boot_shots]}")
    print(f"video exact: {len(matches_log)}/{len(matches_log)} video screenshots match PC frames; "
          f"cadence {fpv} verified; startup offset O in [{valid_O[0]}, {valid_O[-1]}] display frames"
          + (" (includes boot animation)" if boot_animation else ""))
    for f, exact in matches_log[:3] + (matches_log[-2:] if len(matches_log) > 3 else []):
        print(f"  display {f:5d} -> PC frame {exact[0]} (exact matches {exact[:4]})")

    # ---- audio capture -----------------------------------------------------
    au = np.fromfile(args.audio, dtype="<i2").reshape(-1, 2)
    L = au[:, 0].astype(np.float64)
    R = au[:, 1].astype(np.float64)
    SR = 32768.0
    print(f"audio: captured {len(au)} stereo pairs ({len(au) / SR:.3f} s), "
          f"L==R {bool(np.array_equal(au[:, 0], au[:, 1]))}, "
          f"min/max {int(au[:, 0].min())}/{int(au[:, 0].max())}")
    if not st["audio"].get("enabled", True) or len(audio) == 0:
        assert int(np.count_nonzero(au[:, 0])) == 0, "silent ROM produced audio"
        print("audio disabled OK")
    else:
        assert np.array_equal(au[:, 0], au[:, 1]), "left/right channels differ"
        assert int(np.count_nonzero(au[:, 0])) > 0, "capture is silent"
        pcm = decode_gsm(audio)
        played = nframes * vc.AUDIO_IN_PER_VIDEO
        assert len(pcm) >= played
        pcm = pcm[:played]
        e = np.empty(len(pcm) * 2, dtype=np.float64)
        e[0::2] = (np.r_[0, pcm[:-1]].astype(np.int64) + pcm.astype(np.int64)) >> 9
        e[1::2] = pcm.astype(np.int64) >> 8
        np.clip(e, -128, 127, out=e)
        e *= 256.0
        Fout = vc.AUDIO_OUTPUT_RATE
        ex = np.arange(len(e), dtype=np.float64)
        exp_sec = len(e) / Fout

        def resample(start_idx: int, count: int) -> np.ndarray:
            idx = (np.arange(start_idx, start_idx + count, dtype=np.float64) / SR) * Fout
            return np.interp(idx, ex, e)

        # Pick a 1 s reference (prefer 1..2 s; shorten for tiny clips).
        if exp_sec >= 2.5:
            ref_s, ref_n_s = 1.0, 1.0
        else:
            ref_s = max(0.05, exp_sec * 0.25)
            ref_n_s = max(0.1, min(1.0, exp_sec - ref_s - 0.05))
        ref_n = int(ref_n_s * SR)
        rr_head = resample(int(ref_s * SR), ref_n)
        if boot_animation:
            # Leave room for the boot animation/chime before video audio.
            search_len = min(len(L), int((ref_s + ref_n_s + 4.75) * SR))
        else:
            search_len = min(len(L), int((ref_s + 2.5) * SR))
        a = L[:search_len].copy()
        a -= a.mean()
        b = rr_head - rr_head.mean()
        nfft = 1 << int(np.ceil(np.log2(len(a) + len(b))))
        cc = np.fft.irfft(np.fft.rfft(a, nfft) * np.conj(np.fft.rfft(b, nfft)), nfft)
        max_lag = max(0, len(a) - len(b))
        if max_lag == 0:
            raise SystemExit("audio capture too short for alignment")
        lo_lag = int(ref_s * SR)
        if boot_animation:
            max_off = max(0, max_lag - lo_lag)
        else:
            # With no boot chime the stream must be silent before playback
            # starts, so the alignment offset cannot lie after the first
            # non-silent capture sample.  Limiting the search this way also
            # disambiguates periodic test tones whose cross-correlation has
            # many near-equal peaks.
            nz = np.flatnonzero(np.abs(L) > 4)
            first_nz = int(nz[0]) if len(nz) else 0
            max_off = min(first_nz + 64, max_lag - lo_lag)
        if max_off < 0:
            max_off = 0
        idx = lo_lag + int(np.argmax(cc[lo_lag:lo_lag + max_off + 1]))
        best = (-2.0, None)
        for lag in range(max(lo_lag, idx - 48), min(lo_lag + max_off, idx + 48) + 1):
            off = lag - int(ref_s * SR)
            if off < 0 or off + ref_n > len(L):
                continue
            cap = L[lag:lag + ref_n]
            if np.std(cap) < 1 or np.std(rr_head) < 1:
                continue
            c = float(np.corrcoef(cap, rr_head)[0, 1])
            if c > best[0]:
                best = (c, off)
        best_c, off = best
        assert off is not None and best_c > 0.80, f"audio alignment failed (corr {best_c:.3f})"
        print(f"audio alignment: startup offset {off} samples ({off / SR:.4f} s), "
              f"reference corr {best_c:.4f}")
        if boot_animation:
            pre = L[:max(0, off - int(0.03 * SR))]
            assert len(pre) and np.abs(pre).max() > 256, \
                "boot animation enabled but no chime was captured before video audio"
            print(f"boot chime: peak {int(np.abs(pre).max())} before video audio, "
                  f"{np.count_nonzero(np.abs(pre) > 4) / SR:.3f} s non-silent")

        ref_cap_len = int(len(e) / Fout * SR)
        avail = min(len(L) - off, ref_cap_len)
        chunk_s = 5.0 if exp_sec < 120.0 else 30.0
        chunk = int(chunk_s * SR)
        corrs, ratios, rmss = [], [], []
        for j0 in range(0, avail, chunk):
            n = min(chunk, avail - j0)
            if n < int(0.25 * SR):
                continue
            cap = L[off + j0:off + j0 + n]
            rr = resample(j0, n)
            if float(np.sqrt((rr ** 2).mean())) < 100.0:
                continue
            corr = float(np.corrcoef(cap, rr)[0, 1])
            ratio = float(np.sqrt((cap ** 2).mean()) / np.sqrt((rr ** 2).mean()))
            rmse = float(np.sqrt(((cap - 0.75 * rr) ** 2).mean()))
            corrs.append(corr)
            ratios.append(ratio)
            rmss.append(rmse)
        corrs = np.asarray(corrs)
        ratios = np.asarray(ratios)
        assert len(corrs) >= 1, "no non-silent audio chunks"
        print(f"audio chunks {len(corrs)} ({chunk_s:g} s): corr min/median/max "
              f"{corrs.min():.4f}/{np.median(corrs):.4f}/{corrs.max():.4f}, "
              f"rms ratio median {np.median(ratios):.4f}, rmse(0.75x) median {np.median(rmss):.1f}")
        if exp_sec >= 1.0:
            assert corrs.min() > 0.90, f"audio chunk correlation too low: {corrs.min():.4f}"
            assert np.median(corrs) > 0.99, f"audio median correlation too low: {np.median(corrs):.4f}"
            assert 0.55 < np.median(ratios) < 1.05, f"unexpected audio output scale {np.median(ratios):.4f}"
        # Stream must stop at the expected time and leave silence after it.
        tail_start = min(len(L), off + ref_cap_len + int(0.05 * SR))
        tail_max = int(np.abs(au[tail_start:, 0]).max()) if tail_start < len(L) else 0
        print(f"audio tail: expected end ~{off + ref_cap_len} samples, tail max after +50 ms {tail_max}")
        assert tail_max <= 2, f"audio continues after video end (tail max {tail_max})"

    # ---- optional telemetry -------------------------------------------------
    if args.mgba_log:
        watches = {}
        for line in Path(args.mgba_log).read_text(errors="replace").splitlines():
            m = re.match(r"\s*WATCH\s+(\S+)=(-?\d+)\s*$", line)
            if m:
                watches[m.group(1)] = int(m.group(2))
        for spec in args.expect_watch:
            k, v = spec.split("=", 1)
            actual = watches.get(k)
            print(f"telemetry {k}: observed {actual}, expected {int(v)}")
            assert actual == int(v), f"telemetry {k}={actual}, expected {v}"
    print("mGBA verification OK")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
