"""Noise-resistant 32-bit CRC-8 binary barcode decoder (pure Python stdlib)."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Optional

TOTAL_CELLS = 36  # [0, 1] + 32 payload bits + [1, 0]
SYNC_NIBBLE = 0xA
MODE_NAMES = {0: "code_scroll", 1: "ui_motion", 2: "video_motion", 3: "natural_texture"}


@dataclass(frozen=True)
class BarcodeReading:
    mode_id: int
    phase_id: int  # 0 = moving/scrolling, 1 = stopped/static
    frame_id: int
    row_y: int
    x0: int
    x1: int  # exclusive

    @property
    def mode_name(self) -> str:
        return MODE_NAMES.get(self.mode_id, f"mode_{self.mode_id}")


def crc8(data: bytes) -> int:
    crc = 0
    for b in data:
        crc ^= b
        for _ in range(8):
            crc = ((crc << 1) ^ 0x07) & 0xFF if (crc & 0x80) else (crc << 1) & 0xFF
    return crc


def encode_bits(mode_id: int, phase_id: int, frame_id: int) -> list[int]:
    b0 = (SYNC_NIBBLE << 4) | ((mode_id & 0x3) << 2) | (phase_id & 0x3)
    b1 = (frame_id >> 8) & 0xFF
    b2 = frame_id & 0xFF
    b3 = crc8(bytes((b0, b1, b2)))
    bits = [0, 1]
    for byte in (b0, b1, b2, b3):
        for shift in range(7, -1, -1):
            bits.append((byte >> shift) & 1)
    bits.extend((1, 0))
    return bits


def _luma(rgb: bytes, idx: int) -> int:
    return (299 * rgb[idx] + 587 * rgb[idx + 1] + 114 * rgb[idx + 2]) >> 10


def _decode_span(rgb: bytes, width: int, y: int, x0: int, x1: int) -> Optional[BarcodeReading]:
    span_w = x1 - x0
    cell_w = span_w / TOTAL_CELLS
    if cell_w < 3.0:
        return None

    row_start = y * width * 3
    lum = []
    for i in range(TOTAL_CELLS):
        cx0 = x0 + int(i * cell_w + cell_w * 0.25)
        cx1 = max(cx0 + 1, x0 + int((i + 1) * cell_w - cell_w * 0.25))
        step = max(1, (cx1 - cx0) // 6)
        acc = 0
        cnt = 0
        for x in range(cx0, min(width, cx1), step):
            acc += _luma(rgb, row_start + x * 3)
            cnt += 1
        if cnt == 0:
            return None
        lum.append(acc / cnt)

    # Guard cells: [0]=black, [1]=white, [34]=white, [35]=black
    black_ref = 0.5 * (lum[0] + lum[35])
    white_ref = 0.5 * (lum[1] + lum[34])
    if white_ref - black_ref < 55.0:
        return None
    if lum[0] >= lum[1] - 35.0 or lum[35] >= lum[34] - 35.0:
        return None

    thresh = 0.5 * (black_ref + white_ref)
    payload_bytes = bytearray(4)
    for byte_idx in range(4):
        val = 0
        base = 2 + byte_idx * 8
        for bit_idx in range(8):
            val = (val << 1) | (1 if lum[base + bit_idx] >= thresh else 0)
        payload_bytes[byte_idx] = val

    if (payload_bytes[0] >> 4) != SYNC_NIBBLE:
        return None
    if crc8(bytes(payload_bytes[:3])) != payload_bytes[3]:
        return None

    mode_id = (payload_bytes[0] >> 2) & 0x3
    phase_id = payload_bytes[0] & 0x3
    frame_id = (payload_bytes[1] << 8) | payload_bytes[2]
    return BarcodeReading(
        mode_id=mode_id,
        phase_id=phase_id,
        frame_id=frame_id,
        row_y=y,
        x0=x0,
        x1=x1,
    )


def find_band_bottom(rgb: bytes, width: int, height: int, hit: BarcodeReading) -> int:
    """Walk downward from a decoded barcode row to find the exact bottom pixel of the barcode strip."""
    y = hit.row_y
    limit = min(height, hit.row_y + max(32, int(height * 0.08)))
    last_good = y
    while y + 1 < limit:
        y += 1
        nxt = _decode_span(rgb, width, y, hit.x0, hit.x1)
        if nxt is not None and nxt.frame_id == hit.frame_id:
            last_good = y
        else:
            break
    # +4px guard margin below barcode
    return min(height, last_good + 5)


def _find_horizontal_bounds(rgb: bytes, width: int, y: int) -> Optional[tuple[int, int]]:
    """Locate a horizontally pillarboxed/letterboxed barcode via its bright white guard cells [1] and [34]."""
    row_start = y * width * 3
    row_lum = [_luma(rgb, row_start + x * 3) for x in range(width)]
    lo = min(row_lum)
    hi = max(row_lum)
    if hi - lo < 70:
        return None
    thresh = (lo + hi) * 0.5

    # Find first and last bright pixels (corresponding to outer edges of guard cell 1 and cell 34)
    first_w = -1
    last_w = -1
    for x, v in enumerate(row_lum):
        if v >= thresh:
            if first_w == -1:
                first_w = x
            last_w = x
    if first_w < 0 or last_w - first_w < TOTAL_CELLS * 2:
        return None

    # Cells 1..34 span 34 cells; cell 0 is 1 cell left of first_w, cell 35 is 1 cell right of last_w
    est_cell_w = (last_w - first_w + 1) / 34.0
    x0 = max(0, int(round(first_w - est_cell_w)))
    x1 = min(width, int(round(last_w + 1 + est_cell_w)))
    return (x0, x1) if (x1 - x0) >= TOTAL_CELLS * 3 else None


def decode_frame(
    rgb: bytes,
    width: int,
    height: int,
    hint: Optional[tuple[int, int, int]] = None,
) -> Optional[BarcodeReading]:
    """Locate and decode the barcode strip in an RGB24 frame.

    `hint` is `(row_y, x0, x1)` for O(1) steady-state decoding. Handles top window
    chrome (scans top 25%) and horizontal pillarboxing automatically.
    """
    if hint is not None:
        hy, hx0, hx1 = hint
        if 0 <= hy < height and 0 <= hx0 < hx1 <= width:
            hit = _decode_span(rgb, width, hy, hx0, hx1)
            if hit is not None:
                return hit

    max_y = max(4, min(height, int(height * 0.25)))
    step = max(2, height // 180)
    for y in range(2, max_y, step):
        hit = _decode_span(rgb, width, y, 0, width)
        if hit is not None:
            return hit
        bounds = _find_horizontal_bounds(rgb, width, y)
        if bounds is not None:
            hit = _decode_span(rgb, width, y, bounds[0], bounds[1])
            if hit is not None:
                return hit
    return None
