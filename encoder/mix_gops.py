#!/usr/bin/env python3
"""Mix per-GOP streams from several global-lambda encodes under one ROM budget.

Each candidate is a --save-gops directory plus the --stats JSON produced by
encode.py for the same input/GOP partition.  GOPs are independent GVX1 streams,
so the mixer picks one candidate's stream per GOP to minimise total RGB SSD
subject to the 32 MB ROM budget, then builds the final ROM and stats JSON.
"""
from __future__ import annotations

import argparse
import json
import math
import os
import subprocess
import sys
import time
from pathlib import Path

HERE = Path(__file__).resolve().parent
ROOT = HERE.parent
sys.path.insert(0, str(HERE))
import vcodec as vc  # noqa: E402
import firmware as fw  # noqa: E402
from encode import generate_header, parse_size  # noqa: E402

OP_EXTRA = {
    vc.OP_COPY: 2,
    vc.OP_SOLID: 1,
    vc.OP_RAW: 64,
    vc.OP_COPY_GLOBAL: 0,
    vc.OP_INTRA2: 10,
    vc.OP_INTRA4: 20,
    vc.OP_INTRA8: 32,
    vc.OP_INTRA16: 48,
}


def parse_video_stats(video: bytes, expected_frames: int):
    """Count records/ops and keyframe bytes in a complete GVX1 stream."""
    op_counts = {}
    kinds = {"key": 0, "normal": 0, "normal_glob": 0, "hold": 0}
    pos = 0
    frame = 0
    while pos < len(video):
        kind = video[pos]
        pos += 1
        if kind == vc.REC_END:
            break
        if kind == vc.REC_HOLD:
            kinds["hold"] += 1
            frame += 1
            continue
        if kind == vc.REC_KEY:
            kinds["key"] += 1
            pos += 512
            nops = vc.NTILES
        elif kind in (vc.REC_NORMAL, vc.REC_NORMAL_GLOB):
            kinds["normal_glob" if kind == vc.REC_NORMAL_GLOB else "normal"] += 1
            if kind == vc.REC_NORMAL_GLOB:
                pos += 2
            mask = video[pos:pos + vc.MASK_BYTES]
            pos += vc.MASK_BYTES
            active = [t for t in range(vc.NTILES)
                      if mask[t >> 3] & (1 << (t & 7))]
            nops = None
        else:
            raise RuntimeError(f"bad record type 0x{kind:02X} at byte {pos - 1}")
        prefix = "key_" if kind == vc.REC_KEY else ""
        tiles = range(vc.NTILES) if nops is not None else active
        for _ in tiles:
            op = video[pos]
            pos += 1 + OP_EXTRA[op]
            name = prefix + vc.OP_NAMES[op]
            op_counts[name] = op_counts.get(name, 0) + 1
        if pos > len(video):
            raise RuntimeError("truncated GVX1 stream")
        frame += 1
    if frame != expected_frames or pos != len(video):
        raise RuntimeError(f"stream mismatch: frames {frame}/{expected_frames}, pos {pos}/{len(video)}")
    return op_counts, kinds


def lower_hull(points):
    """Lower convex hull of (bytes, SSD, candidate) points, increasing bytes."""
    pts = sorted(points, key=lambda p: (p[0], p[1]))
    uniq = []
    for p in pts:
        if uniq and p[0] == uniq[-1][0]:
            if p[1] < uniq[-1][1]:
                uniq[-1] = p
        else:
            uniq.append(p)
    # Drop points dominated by a cheaper one.
    kept = []
    best = float("inf")
    for p in uniq:
        if p[1] < best:
            kept.append(p)
            best = p[1]
    hull = []
    for p in kept:
        while len(hull) >= 2:
            a, b = hull[-2], hull[-1]
            cross = ((b[0] - a[0]) * (p[1] - a[1])
                     - (b[1] - a[1]) * (p[0] - a[0]))
            if cross > 0:
                break
            hull.pop()
        hull.append(p)
    return hull


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--candidate", nargs=2, action="append", metavar=("GOP_DIR", "STATS_JSON"),
                    required=True, help="candidate --save-gops directory and stats JSON")
    ap.add_argument("-o", "--output", required=True, help="output .gba ROM")
    ap.add_argument("--stats", default=None, help="write combined JSON stats here (default: ROM path + .json)")
    ap.add_argument("--audio", default=None,
                    help="audio.bin to place in the ROM (default: first candidate dir or build/audio.bin)")
    ap.add_argument("--rom-size", type=parse_size, default=parse_size("32M"))
    ap.add_argument("--reserve", type=parse_size, default=parse_size("32K"))
    ap.add_argument("--title", default="GBA VIDEO")
    ap.add_argument("--boot", dest="boot_animation", action="store_true", default=True,
                    help="include the GVX1/VIDEO boot animation and startup chime (default)")
    ap.add_argument("--no-boot", dest="boot_animation", action="store_false",
                    help="skip the boot animation and start the video immediately")
    ap.add_argument("--payload-dir", default=str(ROOT / "build"))
    ap.add_argument("--cross", default=os.environ.get("CROSS", "arm-none-eabi-"))
    ap.add_argument("--firmware-template", default=os.environ.get("GBA_FIRMWARE_TEMPLATE"),
                    help="prebuilt firmware template (skips make/ARM toolchain)")
    ap.add_argument("--skip-build", action="store_true")
    ap.add_argument("--no-pad", action="store_true")
    args = ap.parse_args()

    t0 = time.time()
    cands = []
    for gop_dir, stats_path in args.candidate:
        st = json.load(open(stats_path))
        cands.append({"dir": Path(gop_dir), "stats": st, "path": stats_path})
    ref = cands[0]["stats"]
    cadence = int(ref.get("frames_per_video_frame", 5))
    vc.set_frames_per_video(cadence)
    gops = ref["gops"]
    ng = len(gops)
    frames = ref["frames"]
    for c in cands[1:]:
        if int(c["stats"].get("frames_per_video_frame", 5)) != cadence:
            raise RuntimeError("candidate cadences differ")
        if len(c["stats"]["gops"]) != ng:
            raise RuntimeError("candidate GOP counts differ")
        for a, b in zip(gops, c["stats"]["gops"]):
            if (a["start"], a["end"]) != (b["start"], b["end"]):
                raise RuntimeError("candidate GOP partitions differ")

    audio_path = Path(args.audio) if args.audio else (cands[0]["dir"] / "audio.bin")
    if not audio_path.exists():
        audio_path = ROOT / "build" / "audio.bin"
    audio = audio_path.read_bytes()
    total_video_budget = args.rom_size - args.reserve - len(audio)
    usable = total_video_budget - 1  # final REC_END byte

    # Build candidate points per GOP: (gop_bytes, total_SSD, cand_index).
    gop_choices = []
    for gi, g in enumerate(gops):
        npx = (g["end"] - g["start"]) * vc.FRAME_PIXELS * 3
        pts = []
        for ci, c in enumerate(cands):
            cg = c["stats"]["gops"][gi]
            p = c["dir"] / f"gop_{gi:04d}.bin"
            nbytes = p.stat().st_size
            if nbytes != cg["key_bytes"] + cg["normal_bytes"]:
                raise RuntimeError(f"{p}: size {nbytes} != stats {cg['key_bytes'] + cg['normal_bytes']}")
            ssd = float(cg["mse"]) * npx
            pts.append((nbytes, ssd, ci))
        gop_choices.append(pts)

    hulls = [lower_hull(pts) for pts in gop_choices]
    chosen_hull = [0] * ng
    used = 0
    ssd_total = 0.0
    for gi, h in enumerate(hulls):
        b, d, _ = h[0]
        used += b
        ssd_total += d
    segments = []
    for gi, h in enumerate(hulls):
        for k in range(len(h) - 1):
            db = h[k + 1][0] - h[k][0]
            dg = h[k][1] - h[k + 1][1]
            if db > 0 and dg > 0:
                segments.append((dg / db, gi, k, db, dg))
    segments.sort(reverse=True)
    for ratio, gi, k, db, dg in segments:
        if chosen_hull[gi] != k:
            continue
        if used + db <= usable:
            chosen_hull[gi] = k + 1
            used += db
            ssd_total -= dg

    # Convert hull choices to candidate indices, then fill leftover bytes with
    # the best fitting direct upgrade (including non-hull candidate points).
    chosen = [hulls[gi][chosen_hull[gi]][2] for gi in range(ng)]
    while True:
        leftover = usable - used
        best = None
        for gi, pts in enumerate(gop_choices):
            cur_b, cur_d, cur_ci = pts[chosen[gi]]
            for pi, (pb, pd, pci) in enumerate(pts):
                db = pb - cur_b
                if db <= 0 or db > leftover:
                    continue
                dg = cur_d - pd
                if dg <= 0:
                    continue
                ratio = dg / db
                if best is None or ratio > best[0]:
                    best = (ratio, gi, pi, db, dg)
        if best is None:
            break
        _, gi, pi, db, dg = best
        chosen[gi] = pi
        used += db
        ssd_total -= dg

    total_npx = sum((g["end"] - g["start"]) * vc.FRAME_PIXELS * 3 for g in gops)
    mse = ssd_total / total_npx
    psnr = 10.0 * math.log10(65025.0 / max(mse, 1e-12))

    payload_dir = Path(args.payload_dir)
    payload_dir.mkdir(parents=True, exist_ok=True)
    if not args.skip_build and payload_dir.resolve() != (ROOT / "build").resolve():
        ap.error("--payload-dir must be build/ unless --skip-build is used")
    (payload_dir / "audio.bin").write_bytes(audio)
    (payload_dir / "payload_header.bin").write_bytes(fw.payload_header(len(audio), 0, args.boot_animation))
    video = bytearray()
    combined_gops = []
    key_bytes_total = 0
    normal_used = 0
    for gi, g in enumerate(gops):
        ci = gop_choices[gi][chosen[gi]][2]
        c = cands[ci]
        cg = c["stats"]["gops"][gi]
        data = (c["dir"] / f"gop_{gi:04d}.bin").read_bytes()
        video += data
        key_bytes_total += cg["key_bytes"]
        normal_used += cg["normal_bytes"]
        lam_val = c["stats"].get("lambda")
        combined_gops.append({
            "start": g["start"], "end": g["end"],
            "key_bytes": cg["key_bytes"], "normal_bytes": cg["normal_bytes"],
            "mse": cg["mse"], "lambda": lam_val,
        })
    video.append(vc.REC_END)
    if len(video) > total_video_budget:
        raise RuntimeError(f"mixed stream over budget: {len(video)} > {total_video_budget}")
    (payload_dir / "video.bin").write_bytes(video)
    (payload_dir / "payload_header.bin").write_bytes(fw.payload_header(len(audio), len(video), args.boot_animation))
    op_counts, kinds = parse_video_stats(bytes(video), frames)

    stats = {
        "input": ref["input"],
        "output": os.path.abspath(args.output),
        "work_dir": ref.get("work_dir"),
        "width": vc.W, "height": vc.H,
        "display_fps": 16777216 / 280896,
        "video_fps": vc.VIDEO_FPS_NUM / vc.VIDEO_FPS_DEN,
        "frames_per_video_frame": vc.FRAMES_PER_VIDEO,
        "frames": frames,
        "duration_seconds": frames / (vc.VIDEO_FPS_NUM / vc.VIDEO_FPS_DEN),
        "audio": dict(ref["audio"], bytes=len(audio)),
        "rom_size": args.rom_size,
        "reserve": args.reserve,
        "video_budget": total_video_budget,
        "video_bytes": len(video),
        "keyframes": ng,
        "scene_cuts": ref["scene_cuts"],
        "max_length_splits": ref["max_length_splits"],
        "key_bytes": key_bytes_total,
        "normal_budget": total_video_budget - key_bytes_total - 1,
        "normal_used": normal_used,
        "normal_avg_bytes": normal_used / max(1, frames - ng),
        "key_budget_target": ref["key_budget_target"],
        "rate_control": "mixed_lambda",
        "boot_animation": bool(args.boot_animation),
        "lambda": None,
        "mix_candidates": [
            {"lambda": c["stats"].get("lambda"), "stats": os.path.abspath(c["path"]),
             "gops_selected": sum(1 for gi in range(ng)
                                  if gop_choices[gi][chosen[gi]][2] == ci)}
            for ci, c in enumerate(cands)
        ],
        "avg_record_bytes": (len(video) - 1) / frames,
        "psnr_db_vs_source": psnr,
        "psnr_db_vs_120x80_source": psnr,
        "record_kinds": kinds,
        "op_counts": op_counts,
        "gops": combined_gops,
    }

    rom_bytes = None
    code_bytes = None
    if not args.skip_build:
        build = ROOT / "build"
        build.mkdir(parents=True, exist_ok=True)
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
            subprocess.run(["make", "-B", "-C", str(ROOT), "build/gba.raw.gba",
                            f"CROSS={args.cross}", f"FRAMES_PER_VIDEO={cadence}"],
                           check=True)
            raw = (build / "gba.raw.gba").read_bytes()
            if len(raw) > args.rom_size:
                raise RuntimeError(f"built ROM ({len(raw)} bytes) exceeds --rom-size {args.rom_size}")
            if args.no_pad:
                rom = raw
            else:
                rom = raw + bytes([0xFF]) * (args.rom_size - len(raw))
            out_path.write_bytes(rom)
            rom_bytes = len(rom)
            code_bytes = len(raw) - len(audio) - len(video)
            stats["code_bytes"] = code_bytes
            stats["rom_bytes"] = rom_bytes
    stats["elapsed_seconds"] = time.time() - t0
    stats_path = Path(args.stats) if args.stats else Path(args.output).with_suffix(".json")
    stats_path.parent.mkdir(parents=True, exist_ok=True)
    stats_path.write_text(json.dumps(stats, indent=2))

    print(f"mixed {ng} GOPs: {len(video)} / {total_video_budget} bytes "
          f"({total_video_budget - len(video)} spare), PSNR {psnr:.4f} dB, MSE {mse:.4f}")
    print("selected:", {c["lambda"]: c["gops_selected"] for c in stats["mix_candidates"]})
    if rom_bytes:
        print(f"ROM: {args.output} ({rom_bytes} bytes), firmware {code_bytes} bytes, stats: {stats_path}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
