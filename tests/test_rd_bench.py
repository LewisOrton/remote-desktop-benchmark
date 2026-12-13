"""Black-box self-tests for rd-bench (barcode CRC, pillarboxing, VFR, terminal freeze, multi-segment, SSIM)."""

from __future__ import annotations

import subprocess
import tempfile
import unittest
from pathlib import Path
from typing import Optional

from rd_bench.analyzer import (
    DecodedSample,
    _extract_png,
    _find_frame_index,
    _summarize_segments,
    analyze_video,
    probe_decoded_frame_timing,
)
from rd_bench.barcode import BarcodeReading, TOTAL_CELLS, crc8, decode_frame, encode_bits
from rd_bench.cli import build_parser
from rd_bench.netem import _interface_lock
from rd_bench.report import format_markdown_table


def _make_rgb_frame(
    width: int,
    height: int,
    mode_id: int,
    phase_id: int,
    frame_id: int,
    chrome_offset_y: int = 0,
    pillar_margin_x: int = 0,
    blur_body: bool = False,
) -> bytes:
    """Render a synthetic RGB24 frame with optional top chrome, horizontal pillarboxing, and barcode."""
    buf = bytearray(width * height * 3)
    if chrome_offset_y > 0:
        chrome_row = bytes([42, 46, 54]) * width
        for y in range(chrome_offset_y):
            buf[y * width * 3 : (y + 1) * width * 3] = chrome_row

    x0 = pillar_margin_x
    x1 = width - pillar_margin_x
    span_w = x1 - x0
    bits = encode_bits(mode_id, phase_id, frame_id)
    bar_row = bytearray(width * 3)
    cell_w = span_w / TOTAL_CELLS
    for x in range(x0, x1):
        cell_idx = min(TOTAL_CELLS - 1, int((x - x0) / cell_w))
        v = 250 if bits[cell_idx] else 8
        idx = x * 3
        bar_row[idx] = v
        bar_row[idx + 1] = v
        bar_row[idx + 2] = v

    band_h = 24
    for y in range(chrome_offset_y, min(height, chrome_offset_y + band_h)):
        buf[y * width * 3 : (y + 1) * width * 3] = bar_row

    body_start = chrome_offset_y + band_h + 4
    sharp_row = bytearray(width * 3)
    blur_row = bytearray(width * 3)
    for x in range(x0, x1):
        idx = x * 3
        is_glyph = ((x - x0) % 12) < 5
        sharp_row[idx] = 230 if is_glyph else 16
        sharp_row[idx + 1] = 235 if is_glyph else 20
        sharp_row[idx + 2] = 240 if is_glyph else 26
        blur_row[idx] = 110
        blur_row[idx + 1] = 115
        blur_row[idx + 2] = 120

    row_bytes = blur_row if blur_body else sharp_row
    for y in range(body_start, height):
        if (y % 16) < 8:
            buf[y * width * 3 : (y + 1) * width * 3] = row_bytes
    return bytes(buf)


def _encode_synthetic_mp4(
    out_mp4: Path,
    width: int,
    height: int,
    fps: int,
    frame_specs: list[Optional[tuple[int, int, int, bool]]],
    chrome_offset_y: int = 0,
    pillar_margin_x: int = 0,
    crf: int = 24,
) -> None:
    cmd = [
        "ffmpeg",
        "-v",
        "error",
        "-y",
        "-f",
        "rawvideo",
        "-pix_fmt",
        "rgb24",
        "-s",
        f"{width}x{height}",
        "-r",
        str(fps),
        "-i",
        "-",
        "-c:v",
        "libx264",
        "-preset",
        "ultrafast",
        "-crf",
        str(crf),
        "-pix_fmt",
        "yuv420p",
        str(out_mp4),
    ]
    proc = subprocess.Popen(cmd, stdin=subprocess.PIPE, stderr=subprocess.PIPE)
    assert proc.stdin is not None
    blank_frame = bytes(width * height * 3)
    try:
        for spec in frame_specs:
            if spec is None:
                proc.stdin.write(blank_frame)
                continue
            mode_id, phase_id, frame_id, blur_body = spec
            proc.stdin.write(
                _make_rgb_frame(
                    width,
                    height,
                    mode_id,
                    phase_id,
                    frame_id,
                    chrome_offset_y=chrome_offset_y,
                    pillar_margin_x=pillar_margin_x,
                    blur_body=blur_body,
                )
            )
    finally:
        proc.stdin.close()
        stderr = ""
        if proc.stderr:
            stderr = proc.stderr.read().decode("utf-8", errors="replace")
            proc.stderr.close()
        rc = proc.wait()
        if rc != 0:
            raise RuntimeError(f"ffmpeg failed ({rc}): {stderr}")


class RdBenchSelfTest(unittest.TestCase):
    def test_barcode_crc_chrome_and_pillarboxing(self) -> None:
        # CRC-8/SMBUS (poly 0x07, init 0x00) known test vectors
        self.assertEqual(crc8(b"123456789"), 0xF4)
        self.assertEqual(crc8(b"\xa0\x00\x01"), 0x4F)
        # 1152px canvas centered in a 1280px recording (64px black bars on each side) + 48px top chrome
        frame = _make_rgb_frame(
            1280, 720, mode_id=2, phase_id=1, frame_id=4321, chrome_offset_y=48, pillar_margin_x=64
        )
        reading = decode_frame(frame, 1280, 720)
        self.assertIsNotNone(reading)
        assert reading is not None
        self.assertEqual(reading.mode_id, 2)
        self.assertEqual(reading.phase_id, 1)
        self.assertEqual(reading.frame_id, 4321)
        self.assertGreaterEqual(reading.row_y, 48)
        self.assertAlmostEqual(reading.x0, 64, delta=6)
        self.assertAlmostEqual(reading.x1, 1216, delta=6)

    def test_terminal_freeze_vfr_hold_and_long_outage_drops(self) -> None:
        # Terminal VFR hold: 2 frames at 0ms & 16.7ms, where frame 2 is displayed for 1.5s
        r0 = BarcodeReading(0, 0, 10, 10, 0, 1280)
        r1 = BarcodeReading(0, 0, 11, 10, 0, 1280)
        seg = [DecodedSample(0.0, 0.0167, r0), DecodedSample(0.0167, 1.5, r1)]
        summary = _summarize_segments([seg], source_fps=60.0)
        self.assertEqual(summary["freeze_count"], 1)
        self.assertGreater(summary["freeze_total_ms"], 1400.0)
        self.assertLess(summary["delivered_fps"], 3.0)
        self.assertGreater(summary["drop_pct"], 80.0)

        # Without explicit source_fps, terminal freeze is reported without inventing drop counts
        summary_no_fps = _summarize_segments([seg])
        self.assertEqual(summary_no_fps["freeze_count"], 1)
        self.assertEqual(summary_no_fps["drop_pct"], 0.0)

        # Long outage (> 1000 frame_id jump over 20s at 60fps = 1200 frames)
        seg_outage = [
            DecodedSample(0.0, 0.0167, BarcodeReading(0, 0, 0, 10, 0, 1280)),
            DecodedSample(20.0, 0.0167, BarcodeReading(0, 0, 1200, 10, 0, 1280)),
        ]
        s_out = _summarize_segments([seg_outage])
        self.assertGreater(s_out["drop_pct"], 99.0)
        self.assertEqual(s_out["freeze_count"], 1)

    def test_contiguous_segments_no_cross_mode_gap(self) -> None:
        dt = 1.0 / 60.0
        seg1 = [DecodedSample(i * dt, dt, BarcodeReading(0, 0, i, 10, 0, 1280)) for i in range(60)]
        seg2 = [DecodedSample(6.0 + i * dt, dt, BarcodeReading(0, 0, 360 + i, 10, 0, 1280)) for i in range(60)]
        s = _summarize_segments([seg1, seg2])
        self.assertEqual(s["freeze_count"], 0)
        self.assertAlmostEqual(s["delivered_fps"], 60.0, delta=1.0)
        self.assertEqual(s["drop_pct"], 0.0)

    def test_cli_netem_run_parses_options_before_command(self) -> None:
        parser = build_parser()
        args = parser.parse_args(["netem", "run", "--iface", "eth0", "--profile", "bw_4mbps", "--", "true"])
        self.assertEqual(args.iface, "eth0")
        self.assertEqual(args.profile, "bw_4mbps")
        self.assertEqual(args.cmd, ["--", "true"])

    def test_heavy_compression_drops_freezes_and_ssim_recovery(self) -> None:
        with tempfile.TemporaryDirectory(prefix="rd_bench_test_") as tmp:
            mp4 = Path(tmp) / "synthetic.mp4"
            specs: list[tuple[int, int, int, bool]] = []
            for i in range(180):
                if i < 20:
                    specs.append((0, 0, i, False))
                elif i < 38:
                    specs.append((0, 0, 19, False))
                elif i < 60:
                    specs.append((0, 0, i, False))
                else:
                    specs.append((0, 1, i, i < 75))

            _encode_synthetic_mp4(
                mp4,
                width=1280,
                height=720,
                fps=60,
                frame_specs=specs,
                chrome_offset_y=40,
                pillar_margin_x=64,
                crf=32,
            )

            res = analyze_video(mp4, tool_name="Synthetic", network_profile="loss_3pct_80ms")
            self.assertGreaterEqual(res["barcode_decode_rate_pct"], 98.0)
            ov = res["overall"]
            self.assertGreaterEqual(ov["freeze_count"], 1)
            self.assertGreater(ov["drop_pct"], 5.0)

            clarity = res["post_scroll_clarity"]
            self.assertEqual(clarity["mode"], "temporal_convergence")
            samples = clarity["samples"]
            self.assertIn("0ms", samples)
            self.assertIn("500ms", samples)
            self.assertLess(samples["0ms"]["ssim"], samples["500ms"]["ssim"])

            md = format_markdown_table([res])
            self.assertIn("| **Synthetic** |", md)

    def test_leading_and_trailing_undecodable_duration_reported(self) -> None:
        with tempfile.TemporaryDirectory(prefix="rd_bench_undec_") as tmp:
            mp4 = Path(tmp) / "undecodable.mp4"
            specs: list[Optional[tuple[int, int, int, bool]]] = (
                [None] * 30
                + [(0, 0, i, False) for i in range(60)]
                + [None] * 18
            )
            _encode_synthetic_mp4(mp4, width=640, height=360, fps=60, frame_specs=specs, crf=24)

            res = analyze_video(mp4, tool_name="LeadTrail", network_profile="clean")
            self.assertAlmostEqual(res["leading_undecodable_sec"], 0.5, delta=0.05)
            self.assertAlmostEqual(res["trailing_undecodable_sec"], 0.3, delta=0.05)
            self.assertAlmostEqual(res["undecodable_sec"], 0.8, delta=0.05)

            md = format_markdown_table([res])
            self.assertIn("only leading/trailing spans are excluded from cadence", md)
            self.assertIn("0.80s total (0.50s leading, 0.30s trailing)", md)

    def test_natural_texture_mode_barcode_and_analysis(self) -> None:
        frame = _make_rgb_frame(1280, 720, mode_id=3, phase_id=0, frame_id=1234)
        reading = decode_frame(frame, 1280, 720)
        self.assertIsNotNone(reading)
        assert reading is not None
        self.assertEqual(reading.mode_id, 3)
        self.assertEqual(reading.phase_id, 0)
        self.assertEqual(reading.frame_id, 1234)
        self.assertEqual(reading.mode_name, "natural_texture")

        with tempfile.TemporaryDirectory(prefix="rd_bench_tex_") as tmp:
            mp4 = Path(tmp) / "natural_texture.mp4"
            specs: list[Optional[tuple[int, int, int, bool]]] = (
                [(1, 0, i, False) for i in range(30)]
                + [(3, 0, 30 + i, False) for i in range(60)]
            )
            _encode_synthetic_mp4(mp4, width=640, height=360, fps=60, frame_specs=specs, crf=24)

            res = analyze_video(mp4, tool_name="TexCheck", network_profile="clean")
            self.assertGreaterEqual(res["barcode_decode_rate_pct"], 98.0)
            self.assertIn("ui_motion", res["scenarios"])
            self.assertIn("natural_texture", res["scenarios"])
            tex = res["scenarios"]["natural_texture"]
            self.assertEqual(tex["unique_frames"], 60)
            self.assertAlmostEqual(tex["delivered_fps"], 60.0, delta=1.5)
            self.assertEqual(tex["drop_pct"], 0.0)

    def test_exact_frame_extraction_at_repeating_decimal_timestamp(self) -> None:
        with tempfile.TemporaryDirectory(prefix="rd_bench_seek_") as tmp:
            mp4 = Path(tmp) / "seek61.mp4"
            out_png = Path(tmp) / "frame61.png"
            specs: list[Optional[tuple[int, int, int, bool]]] = [(0, 0, i, False) for i in range(90)]
            _encode_synthetic_mp4(mp4, width=640, height=360, fps=60, frame_specs=specs, crf=20)

            timing = probe_decoded_frame_timing(mp4, 60.0)
            stream_start = timing[0][0]
            rel_61 = timing[61][0] - stream_start  # ~1.016667s
            idx = _find_frame_index(timing, stream_start, rel_61, 60.0)
            self.assertEqual(idx, 61)
            self.assertTrue(_extract_png(mp4, idx, out_png, 640, 360))

            raw = subprocess.check_output(
                ["ffmpeg", "-v", "error", "-i", str(out_png), "-f", "rawvideo", "-pix_fmt", "rgb24", "-"]
            )
            reading = decode_frame(raw, 640, 360)
            self.assertIsNotNone(reading)
            assert reading is not None
            self.assertEqual(reading.frame_id, 61)

    def test_netem_interface_lock_rejects_concurrent_session(self) -> None:
        with _interface_lock("test_eth0", ssh_host="unit-host"):
            with self.assertRaises(RuntimeError):
                with _interface_lock("test_eth0", ssh_host="unit-host"):
                    pass
        # Re-acquiring after release must succeed
        with _interface_lock("test_eth0", ssh_host="unit-host"):
            pass


if __name__ == "__main__":
    unittest.main()
