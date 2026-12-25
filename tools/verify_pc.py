#!/usr/bin/env python3
"""Independent PC-side verification of a native 240x160 GVX1 32MB GBA ROM.

Checks the cartridge header, template/payload splice, GSM audio payload and
stream, every GVX1 video record, stats consistency, and (when a frames.rgb
dump is supplied) recomputes PSNR directly from the ROM payload.
"""
from __future__ import annotations

import argparse
import ctypes
import json
import math
import os
import struct
import sys
from pathlib import Path

import numpy as np

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "encoder"))
import firmware as fw  # noqa: E402
import vcodec as vc  # noqa: E402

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


def decode_gsm(audio: bytes) -> np.ndarray:
    lib_path = vc.find_libgsm()
    if lib_path is None:
        raise RuntimeError("libgsm not found; set GBA_LIBGSM to the bundled libgsm library")
    lib = vc.load_cdll(lib_path)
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


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--rom", required=True)
    ap.add_argument("--stats", default=None, help="stats JSON (default: ROM path with .json)")
    ap.add_argument("--template", default=str(ROOT / "gba" / "firmware_template.bin"))
    ap.add_argument("--frames", default=None,
                    help="optional frames.rgb to recompute PSNR against the source")
    args = ap.parse_args()

    rom_path = Path(args.rom)
    stats_path = Path(args.stats) if args.stats else rom_path.with_suffix(".json")
    st = json.loads(stats_path.read_text())
    vc.set_frames_per_video(int(st.get("frames_per_video_frame", 4)))
    fpv = vc.FRAMES_PER_VIDEO

    print(f"ROM {rom_path} ({rom_path.stat().st_size} bytes)")
    rom = rom_path.read_bytes()
    assert len(rom) == 32 * 1024 * 1024, f"expected exactly 32 MiB, got {len(rom)}"
    assert st.get("width") == vc.W == 240 and st.get("height") == vc.H == 160, \
        f"stats are not native 240x160: {st.get('width')}x{st.get('height')}"

    # Cartridge header.
    assert rom[4:4 + len(LOGO)] == LOGO, "Nintendo logo mismatch"
    assert rom[0xB2] == 0x96, "fixed header byte 0xB2 mismatch"
    title = rom[0xA0:0xAC].decode("ascii")
    assert all(32 <= ord(c) < 127 for c in title), f"non-printable title {title!r}"
    chk = (-(0x19 + sum(rom[0xA0:0xBD]))) & 0xFF
    assert chk == rom[0xBD], f"header checksum {rom[0xBD]:#x}, expected {chk:#x}"
    print(f"header title {title!r} checksum {rom[0xBD]:#x} OK")

    # Template splice and payload header.
    prefix_t, guard_t, suffix_t = fw.load_template(args.template)
    assert not guard_t, "template has unexpected guard bytes"
    hdr_off = len(prefix_t)
    assert rom[hdr_off:hdr_off + 8] == fw.PAYLOAD_MAGIC, "payload magic mismatch"
    audio_len, video_len, flags = struct.unpack_from("<III", rom, hdr_off + 8)
    assert flags & ~fw.BOOT_FLAG == 0, f"unknown payload flags {flags:#x}"
    boot_animation = bool(flags & fw.BOOT_FLAG)
    if "boot_animation" in st:
        assert bool(st["boot_animation"]) == boot_animation, \
            (st["boot_animation"], boot_animation)
    audio_start = hdr_off + fw.PAYLOAD_HEADER_BYTES
    video_start = (audio_start + audio_len + 3) & ~3
    video_end = video_start + video_len
    suffix_start = (video_end + 3) & ~3
    raw_end = suffix_start + len(suffix_t)
    audio = rom[audio_start:audio_start + audio_len]
    video = rom[video_start:video_end]
    suffix = rom[suffix_start:raw_end]
    assert not any(rom[audio_start + audio_len:video_start]), "nonzero audio/video padding"
    assert not any(rom[video_end:suffix_start]), "nonzero video/suffix padding"
    assert suffix == suffix_t, "firmware suffix mismatch"
    assert all(b == 0xFF for b in rom[raw_end:]), "ROM pad is not 0xFF"

    # Rebuild the expected prefix around the ROM's title and compare everything.
    exp_prefix = bytearray(prefix_t)
    exp_prefix[0xA0:0xAC] = title.encode("ascii")
    exp_prefix[0xBD] = (-(0x19 + sum(exp_prefix[0xA0:0xBD]))) & 0xFF
    assert rom[:hdr_off] == bytes(exp_prefix), "firmware prefix mismatch"
    print(f"layout prefix={len(prefix_t)} audio={audio_len} video={video_len} "
          f"suffix={len(suffix_t)} raw={raw_end} code={raw_end - audio_len - video_len} "
          f"boot={'on' if boot_animation else 'off'}")

    # Stats consistency.
    assert st["video_bytes"] == video_len
    assert st["audio"]["bytes"] == audio_len
    assert st.get("rom_bytes") == len(rom)
    if "code_bytes" in st:
        assert st["code_bytes"] == raw_end - audio_len - video_len, \
            (st["code_bytes"], raw_end - audio_len - video_len)
    total_video_budget = st["rom_size"] - st["reserve"] - audio_len
    assert st["video_budget"] == total_video_budget
    assert len(video) <= total_video_budget, (len(video), total_video_budget)
    assert len(video) > 0
    print(f"stats budget video {len(video)} / {total_video_budget} bytes, "
          f"keyframes {st.get('keyframes')}, key {st.get('key_bytes')} B, "
          f"normal {st.get('normal_used')} B")

    # Audio payload.
    n_frames = int(st["frames"])
    n_gsm = len(audio) // vc.GSM_FRAME_BYTES
    assert len(audio) % vc.GSM_FRAME_BYTES == 0
    expected_gsm = (n_frames * vc.AUDIO_IN_PER_VIDEO + vc.GSM_FRAME_SAMPLES - 1) // vc.GSM_FRAME_SAMPLES
    assert n_gsm == expected_gsm, (n_gsm, expected_gsm)
    aud = st["audio"]
    if aud.get("enabled", True):
        assert aud["bytes"] == audio_len
        assert aud["gsm_frames"] == n_gsm
        assert aud["gsm_frame_bytes"] == vc.GSM_FRAME_BYTES
        assert abs(aud["rate_hz"] - vc.GSM_INPUT_RATE) < 1e-3
        assert abs(aud["output_rate_hz"] - vc.AUDIO_OUTPUT_RATE) < 1e-3
        assert aud["samples_per_video_frame"] == vc.AUDIO_IN_PER_VIDEO
        assert aud["output_bytes_per_video_frame"] == vc.AUDIO_OUT_BYTES_PER_VIDEO
        pcm = decode_gsm(audio)
        played = n_frames * vc.AUDIO_IN_PER_VIDEO
        assert len(pcm) >= played
        p = pcm[:played]
        print(f"audio GSM {n_gsm} frames, {len(pcm)} samples decoded, played {played}, "
              f"min/max {int(p.min())}/{int(p.max())}, rms {float(np.sqrt((p.astype(np.float64) ** 2).mean())):.1f}")
    else:
        assert audio_len == 0
        print("audio disabled (0 bytes)")

    # Video stream decode (and optional independent PSNR against source frames).
    frames_path = Path(args.frames) if args.frames else None
    if frames_path is None:
        work = st.get("work_dir")
        if work and (Path(work) / "frames.rgb").exists():
            frames_path = Path(work) / "frames.rgb"
    frames = None
    if frames_path and frames_path.exists():
        stride = vc.W * vc.H * 3
        assert frames_path.stat().st_size == n_frames * stride, \
            f"{frames_path} does not match {n_frames} native frames"
        frames = np.memmap(frames_path, dtype=np.uint8, mode="r",
                           shape=(n_frames, vc.H, vc.W, 3))
        print(f"source frames {frames_path} ({n_frames} frames)")

    dec = vc.StreamDecoder(video)
    kinds = {}
    mse_total = 0
    sample_total = 0
    for i in range(n_frames):
        k, _ = dec.next_record()
        if k == vc.REC_END:
            raise AssertionError(f"unexpected REC_END at frame {i}")
        kinds[k] = kinds.get(k, 0) + 1
        if frames is not None:
            pred = dec.rgb()
            src = np.asarray(frames[i])
            d = pred.astype(np.int16) - src.astype(np.int16)
            mse_total += int((d.astype(np.int32) ** 2).sum())
            sample_total += src.size
    k, _ = dec.next_record()
    assert k == vc.REC_END, f"missing REC_END, got {k}"
    assert dec.pos == len(video), f"trailing video bytes: pos {dec.pos} len {len(video)}"
    print(f"video stream OK: frames {n_frames} @ {fpv} display frames each "
          f"({vc.VIDEO_FPS_NUM / vc.VIDEO_FPS_DEN:.4f} fps), records {kinds}, "
          f"avg {(len(video) - 1) / n_frames:.1f} B/frame")

    assert st["frames"] == n_frames
    assert st["frames_per_video_frame"] == fpv
    if "psnr_db_vs_source" in st:
        if frames is not None:
            psnr = 10.0 * math.log10((255.0 * 255.0) / max(mse_total / sample_total, 1e-12))
            print(f"independent PSNR vs source {psnr:.4f} dB (stats {st['psnr_db_vs_source']:.4f} dB)")
            assert abs(psnr - st["psnr_db_vs_source"]) < 1e-4, (psnr, st["psnr_db_vs_source"])
            if "psnr_db_vs_120x80_source" in st:
                assert abs(st["psnr_db_vs_120x80_source"] - st["psnr_db_vs_source"]) < 1e-9
        else:
            print(f"PSNR (from stats, source frames unavailable): {st['psnr_db_vs_source']:.4f} dB")
    print("PC verification OK")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
