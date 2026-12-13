"""Streaming black-box video analyzer (pure Python stdlib + ffmpeg)."""

from __future__ import annotations

import json
import math
import re
import subprocess
import tempfile
from dataclasses import asdict, dataclass, replace
from pathlib import Path
from typing import Optional

from .barcode import BarcodeReading, decode_frame, find_band_bottom

FREEZE_THRESHOLD_MS = 200.0
POST_STOP_OFFSETS_MS = (0, 200, 500, 1000)


@dataclass
class VideoMeta:
    width: int
    height: int
    fps: float
    duration_sec: float


@dataclass(frozen=True)
class DecodedSample:
    pts: float
    dur: float
    reading: BarcodeReading


@dataclass(frozen=True)
class StopWindow:
    start_rel_sec: float
    end_rel_sec: float
    scaled_x0: int
    scaled_x1: int
    scaled_band_bottom_y: int


def probe_video(video_path: Path) -> VideoMeta:
    cmd = [
        "ffprobe",
        "-v",
        "error",
        "-select_streams",
        "v:0",
        "-show_entries",
        "stream=width,height,avg_frame_rate,r_frame_rate:format=duration",
        "-of",
        "json",
        str(video_path),
    ]
    out = subprocess.check_output(cmd, text=True)
    info = json.loads(out)
    stream = info["streams"][0]
    width = int(stream["width"])
    height = int(stream["height"])
    rate_str = stream.get("avg_frame_rate") or stream.get("r_frame_rate") or "60/1"
    if "/" in rate_str:
        num, den = rate_str.split("/", 1)
        fps = float(num) / float(den) if float(den) > 0 else 60.0
    else:
        fps = float(rate_str)
    if not math.isfinite(fps) or fps <= 0:
        fps = 60.0
    duration = float(info.get("format", {}).get("duration") or 0.0)
    return VideoMeta(width=width, height=height, fps=fps, duration_sec=duration)


def probe_decoded_frame_timing(video_path: Path, fallback_fps: float) -> list[tuple[float, float]]:
    """Probe exact decoded-frame presentation timestamps and durations via ffprobe."""
    cmd = [
        "ffprobe",
        "-v",
        "error",
        "-select_streams",
        "v:0",
        "-show_entries",
        "frame=best_effort_timestamp_time,duration_time,pkt_duration_time",
        "-of",
        "json",
        str(video_path),
    ]
    proc = subprocess.run(cmd, capture_output=True, text=True, check=True)
    frames = json.loads(proc.stdout).get("frames", [])
    default_dur = 1.0 / max(1.0, fallback_fps)
    timing: list[tuple[float, float]] = []
    for idx, fr in enumerate(frames):
        pts_raw = fr.get("best_effort_timestamp_time")
        pts = float(pts_raw) if pts_raw not in (None, "", "N/A") else idx * default_dur
        dur_raw = fr.get("duration_time") or fr.get("pkt_duration_time")
        dur = float(dur_raw) if dur_raw not in (None, "", "N/A") else default_dur
        if not math.isfinite(dur) or dur <= 0:
            dur = default_dur
        timing.append((pts, dur))
    # Fill missing durations from adjacent PTS differences if needed
    for i in range(len(timing) - 1):
        pts_i, dur_i = timing[i]
        next_pts = timing[i + 1][0]
        if next_pts > pts_i and abs(dur_i - default_dur) < 1e-6:
            timing[i] = (pts_i, next_pts - pts_i)
    return timing


def _percentile(sorted_vals: list[float], pct: float) -> float:
    if not sorted_vals:
        return 0.0
    if len(sorted_vals) == 1:
        return sorted_vals[0]
    k = (len(sorted_vals) - 1) * (pct / 100.0)
    f = math.floor(k)
    c = math.ceil(k)
    if f == c:
        return sorted_vals[int(k)]
    return sorted_vals[f] * (c - k) + sorted_vals[c] * (k - f)


def _decode_png_content_rect(png_path: Path) -> Optional[tuple[int, int, int, int]]:
    """Decode a PNG's barcode to return its exact body rectangle (x, y, w, h) below the barcode."""
    meta = probe_video(png_path)
    cmd = [
        "ffmpeg",
        "-v",
        "error",
        "-i",
        str(png_path),
        "-f",
        "rawvideo",
        "-pix_fmt",
        "rgb24",
        "-",
    ]
    res = subprocess.run(cmd, capture_output=True)
    if res.returncode != 0 or len(res.stdout) < meta.width * meta.height * 3:
        return None
    hit = decode_frame(res.stdout, meta.width, meta.height)
    if hit is None:
        return None
    bottom_y = find_band_bottom(res.stdout, meta.width, meta.height, hit)
    span_w = hit.x1 - hit.x0
    if span_w <= 16 or meta.height - bottom_y <= 16:
        return None
    return (hit.x0, bottom_y, span_w, meta.height - bottom_y)


def _ffmpeg_ssim_psnr(
    captured_png: Path,
    ref_png: Path,
    cap_crop: tuple[int, int, int, int],
    ref_crop: tuple[int, int, int, int],
) -> tuple[Optional[float], Optional[float]]:
    """Compute SSIM and PSNR using standard ffmpeg filters with aligned body rectangles."""
    cx, cy, cw, ch = cap_crop
    rx, ry, rw, rh = ref_crop
    if cw <= 16 or ch <= 16 or rw <= 16 or rh <= 16:
        return None, None

    # Match aspect ratio by trimming any bottom letterbox on the taller crop
    ref_aspect = rw / rh
    cap_aspect = cw / ch
    if cap_aspect < ref_aspect * 0.98:
        ch = max(16, int(round(cw / ref_aspect)))

    vf = (
        f"[0:v]crop={cw}:{ch}:{cx}:{cy},split=2[a1][a2];"
        f"[1:v]crop={rw}:{rh}:{rx}:{ry},scale={cw}:{ch}:flags=lanczos,split=2[b1][b2];"
        f"[a1][b1]ssim;[a2][b2]psnr"
    )
    cmd = [
        "ffmpeg",
        "-v",
        "info",
        "-i",
        str(captured_png),
        "-i",
        str(ref_png),
        "-lavfi",
        vf,
        "-f",
        "null",
        "-",
    ]
    proc = subprocess.run(cmd, capture_output=True, text=True)
    stderr = proc.stderr
    ssim_m = re.search(r"All:([0-9.]+)", stderr)
    psnr_m = re.search(r"average:([0-9.]+|inf)", stderr)
    ssim_val = float(ssim_m.group(1)) if ssim_m else None
    if psnr_m:
        psnr_val = 99.0 if psnr_m.group(1) == "inf" else float(psnr_m.group(1))
    else:
        psnr_val = None
    return ssim_val, psnr_val


def _find_frame_index(
    timing: list[tuple[float, float]],
    stream_start_pts: float,
    rel_sec: float,
    fallback_fps: float,
) -> int:
    """Return the exact 0-based decoded frame index active at relative timestamp `rel_sec`."""
    if not timing:
        return max(0, int(round(max(0.0, rel_sec) * max(1.0, fallback_fps))))
    target_pts = stream_start_pts + max(0.0, rel_sec)
    chosen = 0
    for idx, (pts, _dur) in enumerate(timing):
        if pts <= target_pts + 1e-6:
            chosen = idx
        else:
            break
    return chosen


def _extract_png(video_path: Path, frame_idx: int, out_png: Path, width: int, height: int) -> bool:
    idx = max(0, int(frame_idx))
    cmd = [
        "ffmpeg",
        "-v",
        "error",
        "-y",
        "-i",
        str(video_path),
        "-map",
        "0:v:0",
        "-fps_mode",
        "passthrough",
        "-vf",
        f"select=eq(n\\,{idx})",
        "-frames:v",
        "1",
        "-s",
        f"{width}x{height}",
        str(out_png),
    ]
    res = subprocess.run(cmd, capture_output=True)
    return res.returncode == 0 and out_png.exists()


def _summarize_segments(
    segments: list[list[DecodedSample]], source_fps: Optional[float] = None
) -> dict:
    """Summarize contiguous segments through each final frame's presentation end (pts + dur)."""
    total_decoded = 0
    total_unique = 0
    total_active_sec = 0.0
    total_received_steps = 0
    total_expected_steps = 0
    intervals_ms: list[float] = []
    freeze_count = 0
    freeze_total_ms = 0.0

    for seg in segments:
        if not seg:
            continue
        total_decoded += len(seg)
        seg_start_t = seg[0].pts
        seg_end_t = seg[-1].pts + seg[-1].dur
        seg_span_sec = max(0.0, seg_end_t - seg_start_t)
        total_active_sec += seg_span_sec

        unique_arrivals: list[tuple[float, int]] = []
        last_fid: Optional[int] = None
        for smp in seg:
            if last_fid is None or smp.reading.frame_id != last_fid:
                unique_arrivals.append((smp.pts, smp.reading.frame_id))
                last_fid = smp.reading.frame_id

        total_unique += len(unique_arrivals)
        for i in range(1, len(unique_arrivals)):
            t_prev, fid_prev = unique_arrivals[i - 1]
            t_curr, fid_curr = unique_arrivals[i]
            dt_sec = max(0.0, t_curr - t_prev)
            dt_ms = dt_sec * 1000.0
            intervals_ms.append(dt_ms)
            if dt_ms > FREEZE_THRESHOLD_MS:
                freeze_count += 1
                freeze_total_ms += dt_ms

            delta_fid = (fid_curr - fid_prev) & 0xFFFF
            max_plausible = max(120, int(dt_sec * 300.0) + 24)
            if 0 < delta_fid <= max_plausible:
                total_expected_steps += delta_fid
            else:
                total_expected_steps += 1
            total_received_steps += 1

        # Count trailing hold / terminal VFR freeze through seg_end_t (pts + dur)
        if unique_arrivals:
            trailing_ms = max(0.0, (seg_end_t - unique_arrivals[-1][0]) * 1000.0)
            if trailing_ms > FREEZE_THRESHOLD_MS:
                freeze_count += 1
                freeze_total_ms += trailing_ms
                intervals_ms.append(trailing_ms)
                # Only count terminal missed frames when source_fps is explicitly contracted
                if source_fps and source_fps > 0:
                    total_expected_steps += max(1, int(round((trailing_ms / 1000.0) * source_fps)))

    if total_active_sec <= 1e-6 or total_unique == 0:
        return {
            "decoded_frames": total_decoded,
            "unique_frames": total_unique,
            "delivered_fps": 0.0,
            "drop_pct": 0.0,
            "interval_p50_ms": 0.0,
            "interval_p95_ms": 0.0,
            "interval_p99_ms": 0.0,
            "freeze_count": freeze_count,
            "freeze_total_ms": round(freeze_total_ms, 1),
        }

    delivered_fps = total_unique / total_active_sec
    drop_pct = (
        max(0.0, (1.0 - total_received_steps / total_expected_steps) * 100.0)
        if total_expected_steps > 0
        else 0.0
    )
    intervals_ms.sort()

    return {
        "decoded_frames": total_decoded,
        "unique_frames": total_unique,
        "delivered_fps": round(delivered_fps, 2),
        "drop_pct": round(drop_pct, 2),
        "interval_p50_ms": round(_percentile(intervals_ms, 50), 2),
        "interval_p95_ms": round(_percentile(intervals_ms, 95), 2),
        "interval_p99_ms": round(_percentile(intervals_ms, 99), 2),
        "freeze_count": freeze_count,
        "freeze_total_ms": round(freeze_total_ms, 1),
    }


def analyze_video(
    video_path: Path,
    tool_name: str = "unknown",
    network_profile: str = "clean",
    reference_png: Optional[Path] = None,
    source_fps: Optional[float] = None,
    max_width: int = 960,
) -> dict:
    """Analyze a recorded viewer video end-to-end using ffmpeg + pure-stdlib barcode decoding."""
    meta = probe_video(video_path)
    timing = probe_decoded_frame_timing(video_path, meta.fps)
    stream_start_pts = timing[0][0] if timing else 0.0
    default_dur = 1.0 / max(1.0, meta.fps)

    if meta.width > max_width:
        scale_w = max_width - (max_width % 2)
        scale_h = int(round(meta.height * (scale_w / meta.width)))
        scale_h -= scale_h % 2
    else:
        scale_w, scale_h = meta.width, meta.height

    frame_bytes = scale_w * scale_h * 3
    cmd = [
        "ffmpeg",
        "-v",
        "error",
        "-i",
        str(video_path),
        "-map",
        "0:v:0",
        "-fps_mode",
        "passthrough",
        "-vf",
        f"scale={scale_w}:{scale_h}:flags=fast_bilinear",
        "-f",
        "rawvideo",
        "-pix_fmt",
        "rgb24",
        "-",
    ]

    all_samples: list[DecodedSample] = []
    mode_segments: dict[str, list[list[DecodedSample]]] = {}
    stop_windows: list[StopWindow] = []

    hint: Optional[tuple[int, int, int]] = None
    active_mode: Optional[str] = None
    prev_mode_id: Optional[int] = None
    prev_phase_id: Optional[int] = None
    cur_stop: Optional[StopWindow] = None
    frame_idx = 0
    total_video_frames = 0
    undecodable_sec = 0.0
    leading_undecodable_sec = 0.0
    trailing_undecodable_sec = 0.0
    seen_decoded = False

    with tempfile.TemporaryFile() as stderr_file:
        proc = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=stderr_file)
        assert proc.stdout is not None
        try:
            while True:
                buf = proc.stdout.read(frame_bytes)
                if len(buf) < frame_bytes:
                    break
                total_video_frames += 1
                if frame_idx < len(timing):
                    pts_sec, dur_sec = timing[frame_idx]
                else:
                    pts_sec = stream_start_pts + frame_idx * default_dur
                    dur_sec = default_dur
                rel_sec = max(0.0, pts_sec - stream_start_pts)
                frame_idx += 1

                reading = decode_frame(buf, scale_w, scale_h, hint=hint)
                if reading is not None:
                    seen_decoded = True
                    trailing_undecodable_sec = 0.0
                    hint = (reading.row_y, reading.x0, reading.x1)
                    sample = DecodedSample(pts=pts_sec, dur=dur_sec, reading=reading)
                    all_samples.append(sample)
                    mname = reading.mode_name
                    if mname != active_mode:
                        mode_segments.setdefault(mname, []).append([])
                        active_mode = mname
                    mode_segments[mname][-1].append(sample)

                    if reading.mode_id == 0 and reading.phase_id == 1:
                        if prev_mode_id == 0 and prev_phase_id == 0:
                            band_bot = find_band_bottom(buf, scale_w, scale_h, reading)
                            cur_stop = StopWindow(
                                start_rel_sec=rel_sec,
                                end_rel_sec=rel_sec,
                                scaled_x0=reading.x0,
                                scaled_x1=reading.x1,
                                scaled_band_bottom_y=band_bot,
                            )
                    else:
                        if cur_stop is not None:
                            stop_windows.append(replace(cur_stop, end_rel_sec=rel_sec))
                            cur_stop = None

                    prev_mode_id = reading.mode_id
                    prev_phase_id = reading.phase_id
                else:
                    undecodable_sec += dur_sec
                    if not seen_decoded:
                        leading_undecodable_sec += dur_sec
                    else:
                        trailing_undecodable_sec += dur_sec

            if cur_stop is not None and all_samples:
                last_rel = max(0.0, (all_samples[-1].pts + all_samples[-1].dur) - stream_start_pts)
                stop_windows.append(replace(cur_stop, end_rel_sec=last_rel))
        except Exception:
            proc.terminate()
            proc.wait()
            raise
        finally:
            proc.stdout.close()
            rc = proc.wait()

        if rc != 0:
            stderr_file.seek(0)
            err_text = stderr_file.read().decode("utf-8", errors="replace").strip()
            raise RuntimeError(f"ffmpeg decode failed (exit {rc}): {err_text}")

    # Post-scroll text clarity recovery (SSIM / PSNR at 0, 200, 500, 1000 ms after stop)
    clarity_mode = "ground_truth" if (reference_png and reference_png.exists()) else "temporal_convergence"
    clarity_samples: dict[str, dict[str, Optional[float]]] = {}
    if stop_windows:
        win = stop_windows[0]
        stop_t = win.start_rel_sec
        stop_end_t = win.end_rel_sec
        sx = meta.width / scale_w
        sy = meta.height / scale_h
        full_x0 = max(0, int(round(win.scaled_x0 * sx)))
        full_x1 = min(meta.width, int(round(win.scaled_x1 * sx)))
        full_top = min(meta.height - 32, int(round(win.scaled_band_bottom_y * sy)))
        cap_crop = (full_x0, full_top, full_x1 - full_x0, meta.height - full_top)

        with tempfile.TemporaryDirectory(prefix="rd_bench_ssim_") as tmp:
            tmp_dir = Path(tmp)
            ref_path: Optional[Path] = None
            ref_crop: Optional[tuple[int, int, int, int]] = None

            if reference_png and reference_png.exists():
                ref_path = reference_png
                ref_crop = _decode_png_content_rect(ref_path)
                if ref_crop is None:
                    ref_meta = probe_video(ref_path)
                    ref_band = max(28, int(round(ref_meta.height * 0.042)))
                    ref_crop = (0, ref_band, ref_meta.width, ref_meta.height - ref_band)
            elif stop_end_t - stop_t >= 0.8:
                ref_path = tmp_dir / "ref.png"
                ref_ts = min(stop_end_t - 0.05, stop_t + 1.35)
                ref_idx = _find_frame_index(timing, stream_start_pts, ref_ts, meta.fps)
                if not _extract_png(video_path, ref_idx, ref_path, meta.width, meta.height):
                    ref_path = None
                else:
                    ref_crop = cap_crop

            if ref_path is not None and ref_crop is not None and ref_path.exists():
                for offset_ms in POST_STOP_OFFSETS_MS:
                    ts = stop_t + offset_ms / 1000.0
                    if ts >= stop_end_t:
                        continue
                    cap_png = tmp_dir / f"t_{offset_ms}.png"
                    cap_idx = _find_frame_index(timing, stream_start_pts, ts, meta.fps)
                    if _extract_png(video_path, cap_idx, cap_png, meta.width, meta.height):
                        ssim_v, psnr_v = _ffmpeg_ssim_psnr(cap_png, ref_path, cap_crop, ref_crop)
                        clarity_samples[f"{offset_ms}ms"] = {
                            "ssim": round(ssim_v, 4) if ssim_v is not None else None,
                            "psnr_db": round(psnr_v, 2) if psnr_v is not None else None,
                        }

    overall = _summarize_segments([all_samples], source_fps=source_fps) if all_samples else _summarize_segments([])
    per_mode = {m: _summarize_segments(segs, source_fps=source_fps) for m, segs in mode_segments.items()}
    decode_rate_pct = round((len(all_samples) / max(1, total_video_frames)) * 100.0, 1)

    return {
        "tool": tool_name,
        "network": network_profile,
        "video": asdict(meta),
        "total_video_frames": total_video_frames,
        "barcode_decode_rate_pct": decode_rate_pct,
        "undecodable_sec": round(undecodable_sec, 3),
        "leading_undecodable_sec": round(leading_undecodable_sec, 3),
        "trailing_undecodable_sec": round(trailing_undecodable_sec, 3),
        "overall": overall,
        "scenarios": per_mode,
        "post_scroll_clarity": {
            "mode": clarity_mode,
            "samples": clarity_samples,
        },
    }
