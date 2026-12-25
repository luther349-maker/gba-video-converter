"""Build a GBA ROM from a prebuilt firmware template + GVX1 payloads.

The firmware template stores the fixed code around the payloads and the
runtime data copy image.  The payload header carries the audio/video lengths
so the firmware (and this packer) locate everything without relinking, which
lets the converter build arbitrary-length ROMs with no ARM toolchain.
"""
from __future__ import annotations

import struct
from pathlib import Path

MAGIC = b"GVXFIRM1"
PAYLOAD_MAGIC = b"GVXPAY1\0"
PAYLOAD_HEADER_BYTES = 20
BOOT_FLAG = 1 << 0


def payload_header(audio_len: int, video_len: int, boot_animation: bool = True) -> bytes:
    flags = BOOT_FLAG if boot_animation else 0
    return PAYLOAD_MAGIC + struct.pack("<III", int(audio_len), int(video_len), flags)


def load_template(path: str | Path) -> tuple[bytes, bytes, bytes]:
    data = Path(path).read_bytes()
    if len(data) < 20 or data[:8] != MAGIC:
        raise RuntimeError(f"bad firmware template: {path}")
    prefix_len, guard_len, suffix_len = struct.unpack_from("<III", data, 8)
    body = data[20:]
    if len(body) != prefix_len + guard_len + suffix_len:
        raise RuntimeError("firmware template length mismatch")
    prefix = body[:prefix_len]
    guard = body[prefix_len:prefix_len + guard_len]
    suffix = body[prefix_len + guard_len:]
    return prefix, guard, suffix


def save_template(path: str | Path, prefix: bytes, guard: bytes, suffix: bytes) -> None:
    Path(path).write_bytes(MAGIC + struct.pack("<III", len(prefix), len(guard), len(suffix))
                           + prefix + guard + suffix)


def align4(data: bytes) -> bytes:
    return bytes((-len(data)) & 3)


def pack_rom_from_template(template_path: str | Path, audio: bytes, video: bytes,
                           title: str, rom_size: int, no_pad: bool = False,
                           boot_animation: bool = True) -> tuple[bytes, bytes, int]:
    prefix, guard, suffix = load_template(template_path)
    if guard:
        raise RuntimeError("firmware template has unexpected guard bytes")
    prefix = bytearray(prefix)
    # Header title is 12 bytes at 0xA0; cartridge header checksum covers 0xA0..0xBC.
    title_ascii = title.encode("ascii", "replace")[:12].ljust(12, b" ")
    prefix[0xA0:0xAC] = title_ascii
    prefix[0xBD] = (-(0x19 + sum(prefix[0xA0:0xBD]))) & 0xFF
    raw = bytes(prefix) + payload_header(len(audio), len(video), boot_animation)
    raw += audio
    raw += align4(raw)
    raw += video
    raw += align4(raw)
    raw += suffix
    if len(raw) > rom_size:
        raise RuntimeError(f"built ROM ({len(raw)} bytes) exceeds --rom-size {rom_size}")
    rom = raw if no_pad else raw + bytes([0xFF]) * (rom_size - len(raw))
    code_bytes = len(raw) - len(audio) - len(video)
    return raw, rom, code_bytes
