#!/usr/bin/env bash
# Build a self-contained Linux x86_64 AppImage for GBA Video Converter.
# Bundles the Rust GUI/CLI, native-240x160 encoder scripts, firmware template,
# standalone Python 3.12 + numpy + Pillow, and static ffmpeg/ffprobe.
set -euo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
OUT_DIR="${OUT_DIR:-$ROOT/dist}"
BUILD_DIR="${BUILD_DIR:-$ROOT/build/appimage}"
CACHE_DIR="${APPIMAGE_CACHE:-$BUILD_DIR/cache}"
APPDIR="$BUILD_DIR/AppDir"
OUTPUT="$OUT_DIR/gba-video-converter-x86_64.AppImage"
# BtbN GPL static build includes libsoxr (needed for the exact resampler) and
# audio filters. GSM encoding is done in Python via bundled libgsm.
FFMPEG_URL="https://github.com/BtbN/FFmpeg-Builds/releases/download/latest/ffmpeg-n8.1-latest-linux64-gpl-8.1.tar.xz"
TOOL_URL="https://github.com/AppImage/appimagetool/releases/download/continuous/appimagetool-x86_64.AppImage"

mkdir -p "$OUT_DIR" "$CACHE_DIR" "$APPDIR"

# 1. Release binary.
(cd "$ROOT" && cargo build --release)
install -Dm755 "$ROOT/target/release/gba-video-converter" "$APPDIR/usr/bin/gba-video-converter"

# 2. Encoder scripts and firmware template.
rm -rf "$APPDIR/usr/share/gba-converter/encoder"
mkdir -p "$APPDIR/usr/share/gba-converter/encoder"
for f in encode.py mix_gops.py vcodec.py firmware.py; do
    install -Dm644 "$ROOT/encoder/$f" "$APPDIR/usr/share/gba-converter/encoder/$f"
done
# Native CPU fast paths for the GVX1 encoder (pure-Python fallback remains).
HOST_CC="${HOST_CC:-gcc}"
if command -v "$HOST_CC" >/dev/null 2>&1; then
    "$HOST_CC" -O3 -fPIC -shared -fno-math-errno -ffp-contract=off \
        "$ROOT/encoder/fastcodec.c" -o "$APPDIR/usr/share/gba-converter/encoder/libfastcodec.so" -lm
else
    echo "warning: host C compiler not found; encoder will use slower pure-Python path" >&2
fi
install -Dm644 "$ROOT/gba/firmware_template.bin" "$APPDIR/usr/share/gba-converter/firmware_template.bin"
# Bundle libgsm for the Python ctypes GSM encoder (the bundled static ffmpeg
# is built without libgsm, and users should not need a system libgsm).
LIBGSM="${LIBGSM_SO:-}"
if [ -z "$LIBGSM" ]; then
    for cand in /usr/lib/libgsm.so.1 /usr/lib/x86_64-linux-gnu/libgsm.so.1 \
                /usr/lib/aarch64-linux-gnu/libgsm.so.1; do
        if [ -e "$cand" ]; then LIBGSM="$cand"; break; fi
    done
fi
if [ -z "$LIBGSM" ] && command -v ldconfig >/dev/null 2>&1; then
    LIBGSM="$(ldconfig -p | awk '/libgsm\.so\.1 .*x86-64/ {print $NF; exit}')"
fi
if [ -n "$LIBGSM" ] && [ -e "$LIBGSM" ]; then
    install -Dm644 "$(readlink -f "$LIBGSM")" "$APPDIR/usr/share/gba-converter/lib/libgsm.so.1"
else
    echo "warning: libgsm.so.1 not found; AppImage will require ffmpeg libgsm support" >&2
fi

# 3. Static ffmpeg/ffprobe.
FFMPEG_ARCHIVE="$CACHE_DIR/ffmpeg-btbn-n8.1-linux64-gpl.tar.xz"
if [ ! -f "$FFMPEG_ARCHIVE" ]; then
    curl -L --fail --retry 3 -o "$FFMPEG_ARCHIVE.tmp" "$FFMPEG_URL"
    mv "$FFMPEG_ARCHIVE.tmp" "$FFMPEG_ARCHIVE"
fi
rm -rf "$BUILD_DIR/ffmpeg-src"
mkdir -p "$BUILD_DIR/ffmpeg-src"
tar -xf "$FFMPEG_ARCHIVE" -C "$BUILD_DIR/ffmpeg-src"
FFMPEG_DIR="$(find "$BUILD_DIR/ffmpeg-src" -mindepth 1 -maxdepth 1 -type d | head -n 1)"
test -n "$FFMPEG_DIR"
install -Dm755 "$FFMPEG_DIR/bin/ffmpeg" "$APPDIR/usr/bin/ffmpeg"
install -Dm755 "$FFMPEG_DIR/bin/ffprobe" "$APPDIR/usr/bin/ffprobe"
if ! "$APPDIR/usr/bin/ffmpeg" -hide_banner -buildconf 2>/dev/null | grep -q -- '--enable-libsoxr'; then
    echo "error: bundled ffmpeg lacks libsoxr" >&2
    exit 1
fi

# 4. Standalone Python + numpy/Pillow.
PY_SRC="${PYTHON_STANDALONE:-}"
if [ -z "$PY_SRC" ]; then
    for d in "$HOME"/.local/share/uv/python/cpython-3.12*-linux-x86_64-gnu; do
        [ -e "$d/bin/python3.12" ] || continue
        d="$(readlink -f "$d")"
        if [ -x "$d/bin/python3.12" ]; then PY_SRC="$d"; break; fi
    done
fi
if [ -n "$PY_SRC" ]; then
    PY_SRC="$(readlink -f "$PY_SRC")"
fi
if [ -z "$PY_SRC" ] || [ ! -x "$PY_SRC/bin/python3.12" ]; then
    echo "Standalone Python 3.12 not found. Set PYTHON_STANDALONE=/path/to/python-build." >&2
    echo "Install one with: uv python install 3.12" >&2
    exit 1
fi
PY_DST="$APPDIR/usr/share/gba-converter/python"
rm -rf "$PY_DST"
mkdir -p "$PY_DST"
# Copy directory contents rather than the directory itself so a uv-managed
# Python symlink is dereferenced into a self-contained tree.
cp -a "$PY_SRC/." "$PY_DST/"
if [ -L "$PY_DST" ] || [ ! -x "$PY_DST/bin/python3.12" ]; then
    echo "error: bundled Python is not a self-contained directory" >&2
    exit 1
fi
if ! "$PY_DST/bin/python3.12" -c 'import numpy, PIL' >/dev/null 2>&1; then
    if command -v uv >/dev/null 2>&1; then
        uv pip install --break-system-packages --python "$PY_DST/bin/python3.12" numpy pillow
    else
        "$PY_DST/bin/python3.12" -m pip install --break-system-packages numpy pillow
    fi
fi
# Trim parts of the standalone distribution unused by the converter.
rm -rf \
    "$PY_DST/include" "$PY_DST/share" "$PY_DST/bin/2to3"* "$PY_DST/bin/idle"* \
    "$PY_DST/bin/pip"* "$PY_DST/bin/pydoc"* "$PY_DST/bin/python3.12-config" \
    "$PY_DST/lib/pkgconfig" "$PY_DST/lib/tcl"* "$PY_DST/lib/tk"* \
    "$PY_DST/lib/itcl"* "$PY_DST/lib/thread"* "$PY_DST/lib/libtcl"* "$PY_DST/lib/libtk"* \
    "$PY_DST/lib/python3.12/idlelib" "$PY_DST/lib/python3.12/tkinter" \
    "$PY_DST/lib/python3.12/ensurepip" "$PY_DST/lib/python3.12/lib2to3" \
    "$PY_DST/lib/python3.12/pydoc_data" "$PY_DST/lib/python3.12/turtledemo" \
    "$PY_DST/lib/python3.12/test" \
    "$PY_DST/lib/python3.12/site-packages/pip" \
    "$PY_DST"/lib/python3.12/site-packages/pip-*.dist-info

# Guard against absolute symlinks that would point outside the AppImage on a
# user's machine (for example a development Python interpreter path).
if find "$APPDIR" -type l -lname '/*' | grep -q .; then
    echo "error: AppDir contains absolute symlinks:" >&2
    find "$APPDIR" -type l -lname '/*' >&2
    exit 1
fi

# 5. Desktop integration, AppRun, icon.
install -Dm644 "$ROOT/assets/gba-video-converter.png" "$APPDIR/gba-video-converter.png"
install -Dm644 "$ROOT/assets/gba-video-converter.png" \
    "$APPDIR/usr/share/icons/hicolor/256x256/apps/gba-video-converter.png"
cat > "$APPDIR/gba-video-converter.desktop" <<'DESKTOP'
[Desktop Entry]
Type=Application
Name=GBA Video Converter
Comment=Convert video into 32 MB native 240x160 GBA ROMs
Exec=gba-video-converter
Icon=gba-video-converter
Categories=AudioVideo;Video;
Terminal=false
DESKTOP
install -Dm644 "$APPDIR/gba-video-converter.desktop" \
    "$APPDIR/usr/share/applications/gba-video-converter.desktop"
cat > "$APPDIR/AppRun" <<'APPRUN'
#!/bin/sh
HERE="$(dirname "$(readlink -f "$0")")"
export GBA_CONVERTER_ROOT="$HERE/usr/share/gba-converter"
export GBA_PYTHON="$HERE/usr/share/gba-converter/python/bin/python3.12"
export PYTHONHOME="$HERE/usr/share/gba-converter/python"
export PATH="$HERE/usr/bin:$PATH"
exec "$HERE/usr/bin/gba-video-converter" "$@"
APPRUN
chmod +x "$APPDIR/AppRun"

# 6. Build AppImage.
TOOL="${APPIMAGETOOL:-$CACHE_DIR/appimagetool-x86_64.AppImage}"
if [ ! -x "$TOOL" ]; then
    curl -L --fail --retry 3 -o "$TOOL.tmp" "$TOOL_URL"
    chmod +x "$TOOL.tmp"
    mv "$TOOL.tmp" "$TOOL"
fi
rm -f "$OUTPUT"
APPIMAGE_EXTRACT_AND_RUN=1 ARCH=x86_64 "$TOOL" "$APPDIR" "$OUTPUT"
echo "Built $OUTPUT"
