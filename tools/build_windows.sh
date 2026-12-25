#!/usr/bin/env bash
# Build a portable Windows x86_64 zip for GBA Video Converter.
# Intended for Windows (Git Bash) with Rust/MSVC, MinGW-w64 gcc, and Python 3.
# The zip bundles the exe, ffmpeg/ffprobe, standalone CPython + numpy/Pillow,
# firmware template, encoder scripts, and compiled fastcodec.dll/libgsm.dll.
set -euo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
OUT_DIR="${OUT_DIR:-$ROOT/dist}"
BUILD_DIR="${BUILD_DIR:-$ROOT/build/windows}"
CACHE_DIR="${WINDOWS_CACHE:-$BUILD_DIR/cache}"
APP_NAME="gba-video-converter-win64"
APP="$BUILD_DIR/$APP_NAME"
OUTPUT="$OUT_DIR/$APP_NAME.zip"
CC="${MINGW_CC:-${CC:-gcc}}"
PYTHON_TOOL="${PYTHON_TOOL:-python}"
TARGET_DIR="${CARGO_TARGET_DIR:-$ROOT/target}"

FFMPEG_URL="${FFMPEG_URL:-https://github.com/BtbN/FFmpeg-Builds/releases/download/latest/ffmpeg-n8.1-latest-win64-gpl-8.1.zip}"
PYTHON_URL="${PYTHON_URL:-https://github.com/astral-sh/python-build-standalone/releases/download/20261215/cpython-3.12.16%2B20261215-x86_64-pc-windows-msvc-install_only.tar.gz}"
GSM_URL="${GSM_URL:-https://www.quut.com/gsm/gsm-1.0.22.tar.gz}"
GSM_VERSION="1.0-pl22"

fetch() {
    local url="$1" dest="$2"
    if [ ! -f "$dest" ]; then
        mkdir -p "$(dirname "$dest")"
        echo "Downloading $url"
        curl -L --fail --retry 3 --retry-delay 2 -o "$dest.tmp" "$url"
        mv "$dest.tmp" "$dest"
    fi
}

for tool in cargo "$CC" "$PYTHON_TOOL" curl tar; do
    if ! command -v "$tool" >/dev/null 2>&1; then
        echo "error: required tool not found: $tool" >&2
        exit 1
    fi
done

rm -rf "$APP"
mkdir -p "$APP/encoder" "$APP/lib" "$CACHE_DIR" "$OUT_DIR"

echo "==> Building Rust executable"
(cd "$ROOT" && cargo build --release)
BIN="$TARGET_DIR/release/gba-video-converter.exe"
if [ ! -f "$BIN" ]; then
    echo "error: expected Windows binary at $BIN" >&2
    exit 1
fi
cp "$BIN" "$APP/gba-video-converter.exe"

echo "==> Copying encoder scripts and firmware template"
for f in encode.py mix_gops.py vcodec.py firmware.py; do
    cp "$ROOT/encoder/$f" "$APP/encoder/$f"
done
cp "$ROOT/gba/firmware_template.bin" "$APP/firmware_template.bin"
cp "$ROOT/README.md" "$APP/README.md"
cp "$ROOT/gba/gsm/TOAST-COPYRIGHT.txt" "$APP/GSM-COPYRIGHT.txt"

echo "==> Building encoder/fastcodec.dll"
"$CC" -O3 -shared -static -fno-math-errno -ffp-contract=off \
    "$ROOT/encoder/fastcodec.c" -o "$APP/encoder/fastcodec.dll" -lm

echo "==> Building lib/libgsm.dll"
GSM_ARCHIVE="$CACHE_DIR/gsm-1.0.22.tar.gz"
fetch "$GSM_URL" "$GSM_ARCHIVE"
rm -rf "$BUILD_DIR/gsm-src"
mkdir -p "$BUILD_DIR/gsm-src"
tar -xzf "$GSM_ARCHIVE" -C "$BUILD_DIR/gsm-src"
GSM_SRC="$BUILD_DIR/gsm-src/gsm-$GSM_VERSION"
if [ ! -d "$GSM_SRC/src" ]; then
    echo "error: unexpected GSM source layout in $GSM_ARCHIVE" >&2
    exit 1
fi
"$CC" -O2 -shared -DNeedFunctionPrototypes=1 -DSASR -I"$GSM_SRC/inc" \
    "$GSM_SRC/src/add.c" \
    "$GSM_SRC/src/code.c" \
    "$GSM_SRC/src/debug.c" \
    "$GSM_SRC/src/decode.c" \
    "$GSM_SRC/src/gsm_create.c" \
    "$GSM_SRC/src/gsm_decode.c" \
    "$GSM_SRC/src/gsm_destroy.c" \
    "$GSM_SRC/src/gsm_encode.c" \
    "$GSM_SRC/src/gsm_explode.c" \
    "$GSM_SRC/src/gsm_implode.c" \
    "$GSM_SRC/src/gsm_option.c" \
    "$GSM_SRC/src/gsm_print.c" \
    "$GSM_SRC/src/long_term.c" \
    "$GSM_SRC/src/lpc.c" \
    "$GSM_SRC/src/preprocess.c" \
    "$GSM_SRC/src/rpe.c" \
    "$GSM_SRC/src/short_term.c" \
    "$GSM_SRC/src/table.c" \
    -o "$APP/lib/libgsm.dll" -static -Wl,--export-all-symbols

echo "==> Fetching ffmpeg.exe and ffprobe.exe"
FFMPEG_ZIP="$CACHE_DIR/ffmpeg-win64-gpl.zip"
fetch "$FFMPEG_URL" "$FFMPEG_ZIP"
"$PYTHON_TOOL" - "$(cygpath -w "$FFMPEG_ZIP" 2>/dev/null || printf '%s' "$FFMPEG_ZIP")" \
    "$(cygpath -w "$APP" 2>/dev/null || printf '%s' "$APP")" <<'PY'
import shutil
import sys
import zipfile
from pathlib import Path

archive, dest = sys.argv[1], Path(sys.argv[2])
wanted = {"ffmpeg.exe", "ffprobe.exe"}
found = set()
with zipfile.ZipFile(archive) as zf:
    for member in zf.namelist():
        name = member.rsplit("/", 1)[-1]
        if name in wanted and "/bin/" in member:
            with zf.open(member) as src, open(dest / name, "wb") as out:
                shutil.copyfileobj(src, out)
            found.add(name)
if found != wanted:
    raise SystemExit(f"missing ffmpeg binaries in archive: {sorted(wanted - found)}")
PY
if ! "$APP/ffmpeg.exe" -hide_banner -buildconf 2>/dev/null | grep -q -- '--enable-libsoxr'; then
    echo "error: downloaded ffmpeg lacks libsoxr" >&2
    exit 1
fi

echo "==> Fetching standalone Python + numpy/Pillow"
PY_ARCHIVE="$CACHE_DIR/python-3.12-win64.tar.gz"
fetch "$PYTHON_URL" "$PY_ARCHIVE"
rm -rf "$APP/python"
tar -xzf "$PY_ARCHIVE" -C "$APP"
if [ ! -f "$APP/python/python.exe" ]; then
    echo "error: unexpected Python archive layout" >&2
    exit 1
fi
find "$APP/python" -name '*.pdb' -delete
rm -rf \
    "$APP/python/include" "$APP/python/libs" "$APP/python/Scripts" \
    "$APP/python/tcl" "$APP/python/Lib/ensurepip" "$APP/python/Lib/idlelib" \
    "$APP/python/Lib/tkinter" "$APP/python/Lib/turtledemo" \
    "$APP/python/Lib/pydoc_data" "$APP/python/Lib/lib2to3" "$APP/python/Lib/test" \
    "$APP/python/DLLs"/tcl* "$APP/python/DLLs"/tk* "$APP/python/DLLs/_tkinter.pyd"
"$APP/python/python.exe" -m pip install --no-cache-dir --only-binary=:all: \
    --no-warn-script-location --disable-pip-version-check --break-system-packages numpy pillow
"$APP/python/python.exe" -c "import numpy, PIL; print('bundled numpy', numpy.__version__, 'Pillow', PIL.__version__)"
rm -rf "$APP/python/Lib/site-packages/pip" "$APP/python"/Lib/site-packages/pip-*.dist-info
find "$APP/python/Lib" -type d -name __pycache__ -prune -exec rm -rf {} +

echo "==> Verifying bundled native helpers"
(cd "$APP" && ./python/python.exe -c "import sys; sys.path.insert(0,'encoder'); import vcodec; assert vcodec._FAST_LIB is not None, 'fastcodec.dll did not load'; assert vcodec.find_libgsm(), 'libgsm.dll did not load'; print('fastcodec.dll and libgsm.dll load OK')")

echo "==> Creating $OUTPUT"
rm -f "$OUTPUT"
"$PYTHON_TOOL" - "$(cygpath -w "$APP" 2>/dev/null || printf '%s' "$APP")" \
    "$(cygpath -w "$OUTPUT" 2>/dev/null || printf '%s' "$OUTPUT")" "$APP_NAME" <<'PY'
import sys
import zipfile
from pathlib import Path

src, out, root = Path(sys.argv[1]), Path(sys.argv[2]), sys.argv[3]
with zipfile.ZipFile(out, "w", zipfile.ZIP_DEFLATED, compresslevel=6) as zf:
    for path in sorted(src.rglob("*")):
        if path.is_file():
            arcname = f"{root}/{path.relative_to(src).as_posix()}"
            zf.write(path, arcname)
print(f"wrote {out} ({out.stat().st_size:,} bytes)")
PY
echo "Built $OUTPUT"
