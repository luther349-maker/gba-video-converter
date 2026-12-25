#!/usr/bin/env python3
"""Extract a firmware template from a known-good build/gba.raw.gba.

Usage: tools/make_firmware_template.py --raw build/gba.raw.gba \
           -o gba/firmware_template.bin
The template is tied to the firmware build's payload header/layout (gba/main.c,
gba/crt0.s, gba/data.s).  It contains the fixed code prefix and the .iwram/.data
load image that follows the video payload.
"""
import argparse
import struct
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "encoder"))
from firmware import PAYLOAD_MAGIC, save_template


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--raw", default=str(ROOT / "build" / "gba.raw.gba"))
    ap.add_argument("-o", "--output", default=str(ROOT / "gba" / "firmware_template.bin"))
    args = ap.parse_args()
    raw = Path(args.raw).read_bytes()
    hdr = raw.find(PAYLOAD_MAGIC)
    if hdr < 0:
        raise SystemExit("payload header not found in raw firmware")
    if raw.find(PAYLOAD_MAGIC, hdr + 1) >= 0:
        raise SystemExit("payload header magic is not unique")
    audio_len, video_len, flags = struct.unpack_from("<III", raw, hdr + 8)
    if flags & ~1:
        raise SystemExit(f"unexpected payload flags 0x{flags:x}")
    audio_start = hdr + 20
    video_start = (audio_start + audio_len + 3) & ~3
    suffix_start = (video_start + video_len + 3) & ~3
    if suffix_start > len(raw):
        raise SystemExit("payload lengths exceed raw firmware size")
    prefix = raw[:hdr]
    audio = raw[audio_start:audio_start + audio_len]
    video = raw[video_start:video_start + video_len]
    if any(raw[audio_start + audio_len:video_start]) or any(raw[video_start + video_len:suffix_start]):
        raise SystemExit("nonzero payload alignment padding in raw firmware")
    suffix = raw[suffix_start:]
    save_template(args.output, prefix, b"", suffix)
    print(f"template {args.output}: prefix {len(prefix)}, audio {len(audio)}, "
          f"video {len(video)}, suffix {len(suffix)}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
