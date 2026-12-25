# Architecture

This document describes the ROM layout, the GVX1 video stream, audio timing,
and the encoder pipeline. GVX1 is an all-new, purpose-built codec designed
from scratch for the GBA's tile VRAM rather than an off-the-shelf format. The
Rust GUI/CLI and `src/pipeline.rs` orchestrate these components and handle
input splitting.

## Video path

- The GBA displays the 240×160 canvas 1:1 using Mode 0, regular text BG2,
  8bpp (`REG_DISPCNT = 0x0400`, `REG_BG2CNT = 0x1480`).
- Tile data occupies VRAM char base block 0 at `0x06000000` (600 tiles =
  38,400 bytes). The 32×32 tilemap lives at `0x0600A000` (screen base block
  20) and maps tiles `y*30+x` for `x < 30, y < 20`.
- The visible tile data is the previous reconstructed frame. Changed tiles
  are decoded into a VRAM staging copy at `0x0600B000` (reading reference
  pixels for `COPY`/`COPY_GLOBAL` from the still-unchanged visible tiles),
  then copied to the visible tiles during VBlank. No EWRAM framebuffer or
  full-frame copy is used.
- Hot firmware functions (decoder, VBlank ISR, audio renderer, copy/present)
  execute from IWRAM via `<section(".iwram.text")>` and the linker script's
  `*(.iwram*)` placement.
- A new video record is decoded during the 4-display-frame period and
  presented on the next VBlank boundary, locking playback to
  `4 × 280,896` CPU cycles per video frame.

## Audio path

- Source audio is downmixed to mono, loudness-normalised
  (`loudnorm=I=-8:TP=-1.8:LRA=5`), and resampled with
  `aresample=16777216/924:resampler=soxr` to ≈18,157.16 Hz.
- Python encodes 160-sample/33-byte GSM 06.10 frames through `libgsm` via
  `ctypes` (bundled `lib/libgsm.so.1` on Linux, `lib/libgsm.dll` on Windows,
  with an ffmpeg `libgsm` fallback if no libgsm is found).
- Firmware decodes GSM in IWRAM to signed 8-bit FIFO samples with 2:1 linear
  interpolation at 36,314.32 Hz (`Timer 0` period 462 CPU cycles), producing
  608 FIFO bytes per display frame.
- An 8-buffer × 608-byte IWRAM ring is prefilled to 7 buffers. The VBlank ISR
  switches DMA1 to the next pre-rendered buffer; the main loop keeps the ring
  topped up and increments `audio_underruns` if it ever falls behind.
  Timer 0 and DMA1 start phase-locked to the first video VBlank; DMA1 uses
  Special/FIFO mode (`0xB640`), 32-bit transfers, repeat, fixed destination
  `0x040000A0`.
- Playback stops at `REC_END`, waits out the final video frame's display
  cadence, silences the FIFO, and holds the last image.

## Firmware template and payload layout

Conversion at runtime does **not** require an ARM toolchain. The fixed
firmware is stored in `gba/firmware_template.bin` (template magic
`GVXFIRM1`, 448-byte code prefix + 7920-byte suffix for the current build).
The packer writes:

1. the code prefix with the ROM title at `0xA0..0xAB` and updated header
   checksum at `0xBD`;
2. a 16-byte payload header (`GVXPAY1\0` + little-endian `audio_len`,
   `video_len`);
3. the GSM audio bytes, padded to 4-byte alignment;
4. the GVX1 video stream, padded to 4-byte alignment;
5. the firmware suffix (IWRAM/EWRAM data load image and code), then `0xFF`
   padding to exactly 32 MiB.

Firmware code and startup read the lengths from the payload header, so any
audio/video lengths can be spliced without relinking. Regenerate the template
after firmware changes:

```bash
# build a raw ROM containing any valid payload (e.g. build/gba.raw.gba)
python tools/make_firmware_template.py --raw build/gba.raw.gba \
  -o gba/firmware_template.bin
./tools/build_appimage.sh
```

To relink firmware from source during development, an ARM bare-metal
toolchain is needed (`arm-none-eabi-gcc`/`objcopy`); pass `--cross PREFIX` to
`encoder/encode.py`/`mix_gops.py` if it is not on `PATH`. Normal app/CLI use
always uses the template.

## GVX1 stream format

Little-endian throughout. A stream is a sequence of frame records ending in
`REC_END`.

### Frame records

| Byte | Type | Layout |
| --- | --- | --- |
| `0x00` | `REC_NORMAL` | 75-byte tile mask (600 bits, LSB-first) + tile ops for set bits |
| `0x01` | `REC_NORMAL_GLOB` | signed `dx, dy` (2 B) + 75-byte mask + tile ops |
| `0x02` | `REC_KEY` | 512-byte palette (256 × BGR555 uint16) + 600 tile ops |
| `0x03` | `REC_HOLD` | 1 byte; repeats the previous frame for one video period |
| `0xFF` | `REC_END` | 1 byte; end of stream |

Tiles skipped by the mask retain pixels from the previous reconstructed frame.
Palettes change only on keyframes; each GOP starts with a keyframe and ends at
the next keyframe or `REC_END`.

### Tile ops

Each tile is 8×8 = 64 palette-index bytes, row-major. Bit-packed pixel codes
are LSB-first within each byte/row.

| Opcode | Name | Size | Payload |
| --- | --- | --- | --- |
| `0x00` | `COPY` | 3 B | `dx, dy` (s8): copy tile from previous frame at offset |
| `0x01` | `SOLID` | 2 B | one palette colour index |
| `0x02` | `RAW` | 65 B | 64 palette indices |
| `0x03` | `COPY_GLOBAL` | 1 B | copy using the record's global `dx, dy` |
| `0x04` | `INTRA2` | 11 B | 2 palette indices + 8 B (1bpp, 64 pixels) |
| `0x05` | `INTRA4` | 21 B | 4 palette indices + 16 B (2bpp, 4 px/byte) |
| `0x06` | `INTRA8` | 33 B | 8 palette indices + 24 B (3bpp, 8 px per 3-byte row) |
| `0x07` | `INTRA16` | 49 B | 16 palette indices + 32 B (4bpp, 4 px per 2 bytes) |

## Encoder pipeline

`encoder/encode.py` performs: ffmpeg frame/audio extraction, scene-cut GOP
detection, per-GOP palette training, keyframe + interframe tile coding under
the 32 MiB budget, and template-based ROM packing. `--jobs N` encodes
independent GOPs in parallel.

### Key details

- **Aspect**: default center-crop to the native 3:2 GBA frame
  (`crop=...` then `scale=240:160:flags=area`) so output fills the screen with
  no distortion. `--aspect letterbox` preserves the full frame with black
  bars; `--aspect stretch` distorts to fill.
- **Palettes**: unbiased random per-frame samples are initialized with Pillow
  median-cut, refined with 40 Lloyd iterations, snapped to the GBA 5-bit RGB
  grid with exact ±1 local search, then refined on the expanded BGR555
  colours the hardware displays. Quantization maps every pixel to the exact
  nearest expanded palette colour.
- **Tile coding**: skip, `COPY`, `COPY_GLOBAL`, `SOLID`, `INTRA2/4/8/16`
  (greedy local palette selection up to K=16), and `RAW` candidates with
  motion search. Global pan vectors are found by FFT luma cross-correlation.
- **Rate control**: without `--lambda`, per-frame byte budgets with greedy
  leftover upgrades. With `--lambda L`, each tile/keyframe op minimizes
  `SSD + λ × bytes` globally within the GOP.
- **Best mode**: `encoder/encode.py --lambdas ... --multi-dir DIR` traverses
  each GOP once for all 8 global-λ states. Short clips use
  `50,75,100,150,200,250,300,400`; segments longer than 10 minutes switch to
  the higher ladder `400,600,800,1000,1200,1500,2000,3000` because native
  240×160 frames need ~1.3 KB/frame to fit 28 MiB of video in a 32 MiB ROM.
  Quantization and per-tile intra candidate analysis depend only on the target
  frame/palette, so they are computed once per frame and shared across λ; a
  per-GOP tile cache also reuses identical 8×8 tiles. Each λ keeps its own
  motion search, reference reconstruction and RD selection, producing results
  byte-identical to independent single-λ passes. With fewer GOPs than workers,
  the λ list is split into balanced groups so all cores help.
  `encoder/mix_gops.py` then selects the best candidate GOP per GOP via lower
  convex hulls and spends leftover bytes on the best marginal upgrade under
  the exact ROM budget, writing a normal GVX1 stream.
- **Native CPU fast paths**: `encoder/fastcodec.c` (`libfastcodec.so` on
  Linux, `fastcodec.dll` on Windows, loaded via ctypes with a pure-Python
  fallback) accelerates exact palette quantization, per-tile motion SSD
  search, and greedy intra-candidate generation. On ELF targets optional
  AVX2/FMA runtime clones keep baseline x86-64 compatibility while preserving
  bit-exact results; MinGW builds use portable baseline code. Target-frame
  FFTs are shared across all λ states, and palette luma tables are cached.
- **Quality stats**: JSON reports `psnr_db_vs_source` against the native
  240×160 source frames (5-bit palette expanded to 8-bit).
  `psnr_db_vs_120x80_source` is retained as a legacy alias with the same
  value.

### Useful `encode.py` options

```text
--start S --duration D        encode a segment
--rom-size 32M --reserve 32K  ROM size and header/code reserve
--frames-per-video 4          display frames per video frame (app uses 4;
                              CLI default is 5 = 11.9455 fps)
--title "NAME"                up to 12 ASCII characters
--aspect crop|letterbox|stretch
--cut-mad 45                  scene-cut MAD threshold
--lambda L                    global Lagrangian RD mode
--local-rx 5 --local-ry 3     per-tile motion search radius
--no-global-motion            disable global pan detection
--no-audio                    build a silent ROM
--jobs N                      parallel GOP workers
--work DIR                    frames/audio work directory
--firmware-template PATH      pack with a prebuilt template (no toolchain)
--cross PREFIX                ARM toolchain prefix when relinking firmware
--save-gops DIR               save each GOP stream for mixing
--payload-dir DIR             write audio.bin/video.bin/payload_header.bin
--palette-cache DIR           cache per-GOP palettes across passes
--stats PATH                  JSON stats path
--skip-build                  encode payloads only
--allow-overrun               allow candidate passes over 32 MiB (for mixing)
--lambdas L1,L2,...           multi-λ shared traversal (with --multi-dir)
--multi-dir DIR               output directory for per-λ GOP streams/stats
--reuse-frames --reuse-audio  reuse existing work files
```

## Portable packaging

The Linux AppImage layout puts the binary at `usr/bin/gba-video-converter`
and resources under `usr/share/gba-converter/`; `AppRun` exports
`GBA_CONVERTER_ROOT`, `GBA_PYTHON`, `PYTHONHOME`, and `PATH`.

The Windows x86_64 zip is a flat extracted folder: the Rust executable,
`ffmpeg.exe`, `ffprobe.exe`, `firmware_template.bin`, `encoder/`, `python/`,
and `lib/libgsm.dll` all sit beside each other. `src/pipeline.rs` resolves
resources from the executable directory, prepends that directory to `PATH`
for child processes, finds the bundled standalone CPython (`python.exe` with
`Lib/encodings/__init__.py`), passes `PYTHONHOME`, and sets
`GBA_LIBGSM` to the bundled DLL. The executable is built with the static MSVC
CRT (`.cargo/config.toml`), and the DLLs are linked with static MinGW runtime
libraries, so the zip needs no Visual C++ redistributable or MSYS2 install.

`tools/build_windows.sh` performs the packaging: Cargo release build, MinGW
DLL builds (`fastcodec.dll` and GSM 1.0.22 `libgsm.dll`), static ffmpeg
extraction, standalone CPython 3.12 with numpy/Pillow, and zip creation.
`.github/workflows/windows.yml` runs that script on `windows-latest`, then
smoke-tests Fast and Best conversions with the extracted zip and
`tools/verify_pc.py`, uploads the zip artifact, and attaches it to `v*`
GitHub releases. `.github/workflows/linux.yml` builds and smoke-tests the
AppImage on `ubuntu-latest` and attaches it to the same release.

## Best-mode performance notes

On the 15-second native fixture, the shared 8-λ encode stage dropped from
62.6 s (shared traversal before native fast paths) to 4.4 s (~14×), and from
the earlier independent 8-pass baseline (single λ pass 35.8 s) to a single
5 s command; per-λ GOP streams and stats remained byte-identical in parity
tests. On the full 23.83-minute episode the 8-λ encode stage took 228 s;
end-to-end AppImage runtime is dominated by one-time static-ffmpeg
frame/audio extraction and per-GOP palette training.
