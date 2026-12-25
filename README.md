# GBA Video Converter

Convert ordinary video files into self-contained **32 MiB GBA ROMs** with
native 240×160 video and GSM audio.

![GBA Video Converter GUI](assets/gba-video-converter.png)

## Features

- **All-new GVX1 video codec** — a custom, from-scratch tile codec built
  specifically for the GBA's Mode 0 8bpp VRAM: per-GOP 256-colour palettes,
  sparse tile updates, motion-copy ops, bit-packed intra tiles, and keyframe/
  interframe records decoded directly into VRAM by the bundled firmware.
- **Native 240×160 GBA video** — 1:1 pixels, no scaling or letterboxing for
  default center-cropped input; 30×20 tiles, 8×8 px, 256-colour palettes per
  GOP, Mode 0 8bpp BG2.
- **Original 4-display-frame cadence** — one video frame every 4 display
  frames = `65536/4389` ≈ **14.9319 fps**.
- **GSM 06.10 full-rate audio** — mono loudness-normalised audio at
  18,157.16 Hz input, played through DMA1/FIFO A with 2:1 interpolation at
  36,314.32 Hz.
- **Classic GBA-style boot animation** — an original GVX1 wordmark flies in
  with rainbow colours, settles to blue, shimmers pink-white, and fades to
  white over the static magenta VIDEO caption, with an original two-phase
  startup chime. Enabled by default; can be disabled in the GUI or with
  `--no-boot`.
- **Exactly 32 MiB per ROM** — every `.gba` is 33,554,432 bytes, padded with
  `0xFF`.
- **Automatic splitting** — inputs longer than ~25 minutes become multiple
  ROMs (`_part01.gba`, `_part02.gba`, ...).
- **Fast and Best modes** — Fast is one greedy/RD pass; Best evaluates 8
  Lagrangian candidates per GOP and mixes the best GOPs under the ROM budget.
- **Portable Linux AppImage and Windows x86_64 zip** — Rust GUI/CLI, Python,
  numpy, Pillow, ffmpeg, libgsm, and the encoder are bundled; nothing needs to
  be installed on the target machine.
- **No ARM toolchain needed at runtime** — ROMs are built by splicing payloads
  into the prebuilt `gba/firmware_template.bin`.

## Quick start

Download the latest AppImage from
[Releases](https://github.com/luther349-maker/gba-video-converter/releases/latest),
then run it with no arguments to open the GUI:

```bash
chmod +x gba-video-converter-x86_64.AppImage
./gba-video-converter-x86_64.AppImage
```

On Windows, download `gba-video-converter-win64.zip`, extract it anywhere,
and run `gba-video-converter.exe` from the extracted folder:

```powershell
.\gba-video-converter-win64\gba-video-converter.exe
```

Keep the extracted folder together; the executable finds its bundled Python,
ffmpeg, encoder scripts, firmware template, and native DLLs beside itself.

The GUI has input/output pickers, an editable ROM title (12 ASCII characters
max), Fast/Best selection, a checkbox to enable or disable the GBA-style GVX1
boot animation, Convert/Cancel, live progress and logs, and a final summary.

### Command line

```bash
# Linux AppImage
./gba-video-converter-x86_64.AppImage --cli \
  -i "input-video.mp4" \
  -o output_dir \
  --title "MY VIDEO" \
  --max-quality
```

```powershell
# Windows portable build
.\gba-video-converter-win64\gba-video-converter.exe --cli `
  -i "input-video.mp4" `
  -o output_dir `
  --title "MY VIDEO" `
  --max-quality
```

Options:

| Option | Meaning |
| --- | --- |
| `--cli` | Run without opening the GUI |
| `-i PATH` | Input video (anything ffmpeg reads) |
| `-o DIR` | Output directory |
| `--title TEXT` | ROM title, up to 12 printable ASCII characters |
| `--fast` | Fast single-pass encode |
| `--max-quality` | Best 8-candidate mixed encode (default) |
| `--boot` | Include the GVX1/VIDEO boot animation and chime (default) |
| `--no-boot` | Skip the boot animation and start the video immediately |
| `--help` | Show all options |

Outputs go to `output_dir/<input-stem>.gba` and `.json` stats. Longer inputs
produce numbered `_partNN.gba` files instead. Each ROM is exactly 32 MiB.

## How it works

The firmware first shows an optional original GVX1/VIDEO boot animation and
PSG startup chime (about 4.1 seconds, enabled by default), then plays an
all-new GVX1 video stream from ROM using a custom tile-based codec designed
from scratch for the GBA's VRAM, decodes GSM audio in IWRAM, and feeds the GBA
DMA sound FIFO. The encoder extracts frames
with ffmpeg, trains a 256-colour palette per GOP, spends the 32 MiB budget
with Lagrangian rate-distortion tile coding, and splices the audio/video
payloads into the prebuilt firmware.

Best mode runs 8 global-λ states through one shared GOP traversal. Palette
quantization and intra-tile candidate search are computed once per frame and
shared across λ, and a small native C library (`encoder/fastcodec.c`)
accelerates the exact hot paths with a pure-Python fallback. Short clips use
λ `50…400`; segments over 10 minutes use the higher long-clip ladder
`400…3000` so full episodes fit the native 240×160 frame budget.

See [`docs/ARCHITECTURE.md`](docs/ARCHITECTURE.md) for the ROM layout, GVX1
stream format, audio timing, and encoder details.

## Build from source

### AppImage

Dependencies: Rust/Cargo, a C compiler, `curl`/`tar`, and network access on the
first run to download the static ffmpeg and `appimagetool` into the build cache.

```bash
./tools/build_appimage.sh
```

This produces `dist/gba-video-converter-x86_64.AppImage`. See
[`tools/build_appimage.sh`](tools/build_appimage.sh) for the exact bundled
components.

### Windows portable zip

The Windows build is produced by GitHub Actions on `windows-latest`
([`.github/workflows/windows.yml`](.github/workflows/windows.yml)). It builds
the Rust executable with a static CRT, native `fastcodec.dll` and
`libgsm.dll`, downloads static ffmpeg/ffprobe and standalone CPython 3.12 with
numpy/Pillow, runs smoke tests, uploads the zip as a workflow artifact, and
attaches it to a release for `v*` tags. The Linux AppImage is built and
smoke-tested by [`.github/workflows/linux.yml`](.github/workflows/linux.yml)
and attached to the same `v*` release.

To build locally on Windows (Git Bash, Rust/MSVC, MinGW-w64 UCRT64 gcc, Python 3):

```bash
export PATH="/c/msys64/ucrt64/bin:$PATH"
PYTHON_TOOL=python MINGW_CC=gcc bash tools/build_windows.sh
```

This writes `dist/gba-video-converter-win64.zip`. The zip layout is:

```
gba-video-converter-win64/
  gba-video-converter.exe      Rust GUI/CLI
  ffmpeg.exe, ffprobe.exe      static ffmpeg with libsoxr
  firmware_template.bin        prebuilt GBA player firmware
  encoder/                     Python encoder + fastcodec.dll
  python/                      standalone CPython 3.12 + numpy + Pillow
  lib/libgsm.dll               GSM 06.10 encoder
```

### Local CLI development

```bash
# Optional exact native CPU fast paths
gcc -O3 -fPIC -shared -fno-math-errno -ffp-contract=off \
  encoder/fastcodec.c -o encoder/libfastcodec.so -lm

cargo build --release
target/release/gba-video-converter --cli \
  -i input.mp4 -o out_dir --title "MY VIDEO"
```

The encoder falls back to pure Python if `encoder/libfastcodec.so` is absent.
Runtime Python dependencies are numpy, Pillow, and libgsm; ffmpeg must support
`loudnorm` and `aresample=...:resampler=soxr`. Normal conversion uses the
prebuilt firmware template; relinking firmware from source additionally needs
`arm-none-eabi-gcc` and `objcopy`.

## Verification

Tools are included to check generated ROMs independently:

- [`tools/verify_pc.py`](tools/verify_pc.py) — validates cartridge header,
  template splice, payload sizes, GSM audio, every GVX1 record, stats
  consistency, and (with extracted frames) computed PSNR.
- [`tools/mgba_fullcheck.c`](tools/mgba_fullcheck.c) +
  [`tools/verify_mgba.py`](tools/verify_mgba.py) — run a ROM in headless mGBA
  and compare screenshots and captured audio against the PC decoder.

The final build was tested on a full 23.83-minute episode (21,354 frames, 331
GOPs, 33,554,432-byte ROM): PC verification passed including independent PSNR
(32.28 dB), and a complete 86,000-display-frame mGBA run passed with 5/5 exact
screenshots, matching GSM audio, and `audio_underruns=0`. Boot animation on/off
builds are verified separately in Sim/headless captures (classic caption
position, settled blue wordmark, chime timing, and immediate video start with
`--no-boot`). Detailed results and commands are in
[`docs/VERIFICATION.md`](docs/VERIFICATION.md).

## Repository layout

```
src/main.rs                    Rust egui GUI + CLI entry point
src/pipeline.rs                Conversion pipeline, segmentation, best-mode mixing
encoder/vcodec.py              GVX1 codec, palette training, PC decoder
encoder/encode.py              ffmpeg -> GVX1 + GSM -> ROM payload
encoder/mix_gops.py            Per-GOP multi-λ mixer and ROM builder
encoder/fastcodec.c            Exact native CPU fast paths (AVX2/FMA clones on ELF)
encoder/firmware.py            Firmware template loader and payload packer
gba/                           Native 240×160 player firmware and GSM decoder
gba/firmware_template.bin      Prebuilt firmware used at runtime
.github/workflows/windows.yml  GitHub CI: portable Windows zip + smoke tests
tools/build_windows.sh         Portable Windows package builder
tools/                         AppImage builder, template tool, verifiers
docs/                          Architecture, stream format, and verification notes
```

## Credits

The GSM 06.10 decoder in `gba/gsm/` and the Windows `libgsm.dll` encoder are
derived from Jutta Degener and Carsten Bormann's GSM library; see
`gba/gsm/TOAST-COPYRIGHT.txt`.
