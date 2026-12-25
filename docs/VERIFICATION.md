# Verification

Two independent tools check generated ROMs without trusting the encoder's own
stats.

## PC verification

`tools/verify_pc.py` checks:

- cartridge title, logo, and header checksum;
- exact 32 MiB size and `0xFF` padding;
- firmware template splice and 20-byte payload header lengths/flags (including
  the boot-animation flag);
- stats consistency;
- GSM frame count and decoded audio;
- every GVX1 record through the PC `StreamDecoder`;
- optionally, independent PSNR recomputation from extracted source frames.

```bash
python tools/verify_pc.py --rom out/video.gba \
  --stats out/video.json --frames /path/to/work/frames.rgb
```

## mGBA verification

`tools/mgba_fullcheck.c` is a headless mGBA capture harness. It records
display screenshots and stereo audio, and can print emulated-memory telemetry
via `MGBA_WATCH=ADDR:NAME,...`.

Build it against an mGBA checkout/build with development headers (the exact
paths depend on where mGBA is built):

```bash
gcc -O2 -I"$MGBA_SRC/include" -I"$MGBA_BUILD" -I"$MGBA_SRC/src" \
  tools/mgba_fullcheck.c -L"$MGBA_BUILD" -lmgba -Wl,-rpath,"$MGBA_BUILD" \
  -o /tmp/mgba_fullcheck
```

Capture sample frames and audio, then verify them:

```bash
MGBA_WATCH='0x03001ef0:vblank_count,0x03001f00:audio_underruns' \
  /tmp/mgba_fullcheck out/video.gba /tmp/shot 960 /tmp/audio.raw \
  20 100 200 950 > /tmp/mgba.log 2>&1

python tools/verify_mgba.py --rom out/video.gba --stats out/video.json \
  --shots-prefix /tmp/shot --audio /tmp/audio.raw --mgba-log /tmp/mgba.log \
  --expect-watch audio_underruns=0
```

`verify_mgba.py` checks that:

- every captured video screenshot is pixel-exact (5-bit GBA RGB) against a
  PC-decoded stream frame, with a constant startup offset and cadence;
- for boot-enabled ROMs, non-video screenshots are accepted only before the
  earliest possible first video frame and must look like the white-background
  boot animation; the boot animation delay is included in the offset;
- captured audio aligns with the GSM payload's 2:1 interpolated FIFO
  waveform, with consistent chunks and silence after the stream ends; for
  boot-enabled ROMs the startup chime must be present and non-silent before
  the video audio begins;
- optional telemetry matches expected values (for example,
  `audio_underruns=0`).

## Windows portable package CI

`.github/workflows/windows.yml` builds the portable Windows zip on
`windows-latest` and verifies the extracted package without installing
anything else:

- bundled `python/python.exe` loads both `encoder/fastcodec.dll` and
  `lib/libgsm.dll`;
- bundled `ffmpeg.exe` generates a synthetic 4-second MP4 with video and
  audio;
- `gba-video-converter.exe --cli --fast` and `--max-quality` each produce a
  exactly 33,554,432-byte ROM using the packaged Python, ffmpeg, template,
  and DLLs;
- `tools/verify_pc.py` validates both ROMs, their stats, every GVX1 record,
  and the GSM stream; stats confirm native 240×160 dimensions and the
  expected `budget` / `mixed_lambda` rate-control modes.

The packaged executable uses the static MSVC CRT and the DLLs use static
MinGW runtime libraries, so the zip is portable to clean Windows x86_64
machines.

## Linux AppImage CI

`.github/workflows/linux.yml` builds the AppImage on `ubuntu-latest` with the
bundled standalone Python and static ffmpeg, then runs the AppImage without
FUSE (`APPIMAGE_EXTRACT_AND_RUN=1`) on a generated 4-second MP4:

- Fast and Best conversions must produce exactly 33,554,432-byte ROMs;
- `tools/verify_pc.py` must validate the GVX1 records, decoded video, GSM
  audio, and stats for both ROMs;
- stats must confirm native 240×160 dimensions and the `budget` /
  `mixed_lambda` rate-control modes.

## Test results (native 240×160, cadence 4)

- **Full 23.83-minute episode** (1280×720 source):
  - 21,354 frames, 331 GOPs, 8 long-clip λ candidates mixed to
    28,165,876 / 28,166,061 video bytes, 5,355,603 GSM bytes, exactly
    33,554,432 bytes;
  - PSNR 32.2827 dB; `verify_pc.py` independently recomputed PSNR over all
    21,354 source frames and passed;
  - complete 86,000-display-frame mGBA run (1439.9 s): 5/5 exact screenshots
    at display frames 20, 1,000, 10,000, 40,000, and 85,415; audio correlation
    median 0.9963 across 48 × 30 s chunks; silent tail after stream end;
    `audio_underruns=0`;
  - full AppImage CLI conversion completed in 659 s and produced a verified
    32 MiB ROM (PSNR 32.2822 dB, 1142 spare bytes).
- **15-second Fast sample** (1280×720 source): 224 frames, 4,563,739 video
  bytes, 56,199 audio bytes, PSNR 39.3060 dB; 32/32 screenshots pixel-exact,
  audio correlation median 0.9979, `audio_underruns=0`.
- **15-second Best sample**: 5 GOPs mixed to 2,495,307 video bytes, PSNR
  38.8063 dB; screenshot, audio, and telemetry checks pass.
- **15-second Fast AppImage test**: 45 frames, PSNR 39.2456 dB; 19/19 exact
  screenshots, audio correlation 0.9998/0.9974, `audio_underruns=0`.
- **Split mode** (`GBA_MAX_SEGMENT_SECONDS=1`): 3 × 32 MiB ROMs, all pass
  `verify_pc.py`.
- **Pan test** (223 frames, 14 scene cuts): Fast encode 223 frames, PSNR
  27.14 dB; 90 sampled frames matched PC decode, audio nonzero,
  `audio_underruns=0`.
- **Synthetic high-detail test** (223 frames): 898,022-byte video stream,
  PSNR 41.95 dB; 90 sampled frames matched PC decode and captured audio
  matched the GSM payload.
