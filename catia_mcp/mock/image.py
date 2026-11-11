"""Placeholder images for the mock viewer (no Pillow, no CATIA).

`CaptureToFile` on the mock viewer has no scene to render, so it writes a
small, valid, obviously artificial image: a flat grey JPEG (baseline, one
8x8 block per MCU, every block a zero DC difference and an end-of-block)
or a striped 24-bit BMP. The capture counter is embedded (JPEG comment
segment / BMP stripe phase) so two captures never have identical bytes,
exactly like two real captures of a changed view.
"""

from __future__ import annotations

import struct
from pathlib import Path

WIDTH = 320
HEIGHT = 240

# Standard luminance Huffman tables (ITU-T T.81 Annex K.3): with them the DC
# category 0 code is '00' and the AC end-of-block code is '1010'.
_DC_BITS = bytes([0, 1, 5, 1, 1, 1, 1, 1, 1, 0, 0, 0, 0, 0, 0, 0])
_DC_VALUES = bytes(range(12))
_AC_BITS = bytes([0, 2, 1, 3, 3, 2, 4, 3, 5, 5, 4, 4, 0, 0, 1, 0x7D])
_AC_VALUES = bytes.fromhex(
    "01020300041105122131410613516107227114328191a1082342b1c11552d1f0"
    "2433627282090a161718191a25262728292a3435363738393a43444546474849"
    "4a535455565758595a636465666768696a737475767778797a83848586878889"
    "8a92939495969798999aa2a3a4a5a6a7a8a9aab2b3b4b5b6b7b8b9bac2c3c4c5"
    "c6c7c8c9cad2d3d4d5d6d7d8d9dae1e2e3e4e5e6e7e8e9eaf1f2f3f4f5f6f7f8"
    "f9fa"
)


def _segment(marker: int, payload: bytes) -> bytes:
    return bytes([0xFF, marker]) + struct.pack(">H", len(payload) + 2) + payload


def placeholder_jpeg(note: str = "", width: int = WIDTH, height: int = HEIGHT) -> bytes:
    """A valid baseline greyscale JPEG, uniformly mid-grey."""
    blocks = ((width + 7) // 8) * ((height + 7) // 8)
    # Every block: DC difference 0 ('00') then end of block ('1010').
    bits = "001010" * blocks
    bits += "1" * (-len(bits) % 8)
    scan = bytes(int(bits[i : i + 8], 2) for i in range(0, len(bits), 8))
    scan = scan.replace(b"\xff", b"\xff\x00")
    comment = f"catia-mcp mock viewer placeholder; not a CATIA capture. {note}".encode("ascii", "replace")
    return b"".join(
        [
            b"\xff\xd8",
            _segment(0xE0, b"JFIF\x00\x01\x01\x00\x00\x01\x00\x01\x00\x00"),
            _segment(0xFE, comment),
            _segment(0xDB, b"\x00" + bytes([16] * 64)),
            _segment(0xC0, b"\x08" + struct.pack(">HH", height, width) + b"\x01\x01\x11\x00"),
            _segment(0xC4, b"\x00" + _DC_BITS + _DC_VALUES),
            _segment(0xC4, b"\x10" + _AC_BITS + _AC_VALUES),
            _segment(0xDA, b"\x01\x01\x00\x00\x3f\x00"),
            scan,
            b"\xff\xd9",
        ]
    )


def placeholder_bmp(phase: int = 0, width: int = WIDTH, height: int = HEIGHT) -> bytes:
    """A valid 24-bit BMP: grey with diagonal stripes shifted by `phase`."""
    row_size = (width * 3 + 3) & ~3
    rows = bytearray()
    for y in range(height):
        row = bytearray()
        for x in range(width):
            shade = 0xB4 if ((x + y + phase) // 16) % 2 else 0x9A
            row += bytes([shade, shade, shade])
        row += b"\x00" * (row_size - width * 3)
        rows += row
    header = b"BM" + struct.pack("<IHHI", 54 + len(rows), 0, 0, 54)
    info = struct.pack("<IiiHHIIiiII", 40, width, height, 1, 24, 0, len(rows), 2835, 2835, 0, 0)
    return header + info + bytes(rows)


def write_placeholder(path: str | Path, capture_format: int, counter: int, note: str = "") -> None:
    """Write the placeholder for a CATIA capture format code
    (CatCaptureFormat: 4 = BMP, 5 = JPEG). Other formats are not modelled."""
    target = Path(path)
    if capture_format == 5:
        target.write_bytes(placeholder_jpeg(f"capture {counter}. {note}"))
    elif capture_format == 4:
        target.write_bytes(placeholder_bmp(counter))
    else:
        raise RuntimeError(
            f"mock CATIA viewer captures JPEG (5) and BMP (4) only, not format {capture_format}"
        )
