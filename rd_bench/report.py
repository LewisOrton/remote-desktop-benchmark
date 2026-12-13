"""Markdown and JSON report generator for rd-bench runs."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any


def format_markdown_table(results: list[dict[str, Any]]) -> str:
    if not results:
        return "_No benchmark results._\n"

    lines = [
        "| Tool | Network | Delivered FPS | Drop % | Frame Interval p50 / p95 / p99 (ms) | Freezes (>200ms) | Post-Scroll SSIM (0 / 500ms) | Host RAM / CPU |",
        "| --- | --- | ---: | ---: | ---: | ---: | ---: | ---: |",
    ]
    undec_notes: list[str] = []
    for r in results:
        ov = r.get("overall", {})
        fps = f"{ov.get('delivered_fps', 0.0):.1f}"
        drop = f"{ov.get('drop_pct', 0.0):.1f}%"
        p50 = ov.get("interval_p50_ms", 0.0)
        p95 = ov.get("interval_p95_ms", 0.0)
        p99 = ov.get("interval_p99_ms", 0.0)
        intervals = f"{p50:.1f} / {p95:.1f} / {p99:.1f}"
        fc = ov.get("freeze_count", 0)
        ft = ov.get("freeze_total_ms", 0.0)
        freezes = f"{fc} ({ft:.0f} ms)" if fc else "0"

        clarity_block = r.get("post_scroll_clarity", {})
        clarity = clarity_block.get("samples", clarity_block)
        clarity_mode = clarity_block.get("mode", "") if isinstance(clarity_block, dict) else ""
        mode_tag = " (ref)" if clarity_mode == "ground_truth" else (" (conv)" if clarity_mode else "")
        s0 = clarity.get("0ms", {}).get("ssim") if isinstance(clarity, dict) else None
        s500 = clarity.get("500ms", {}).get("ssim") if isinstance(clarity, dict) else None
        if s0 is not None or s500 is not None:
            s0_s = f"{s0:.3f}" if s0 is not None else "-"
            s500_s = f"{s500:.3f}" if s500 is not None else "-"
            ssim_str = f"{s0_s} -> {s500_s}{mode_tag}"
        else:
            ssim_str = "-"

        res = r.get("resources", {})
        ram = res.get("host_rss_mb")
        cpu = res.get("host_cpu_pct")
        if ram is not None or cpu is not None:
            ram_s = f"{ram:.1f} MB" if ram is not None else "-"
            cpu_s = f"{cpu:.1f}%" if cpu is not None else "-"
            res_str = f"{ram_s} / {cpu_s}"
        else:
            res_str = "-"

        lines.append(
            f"| **{r.get('tool', 'unknown')}** | `{r.get('network', 'clean')}` | {fps} | {drop} | {intervals} | {freezes} | {ssim_str} | {res_str} |"
        )
        undec_sec = r.get("undecodable_sec", 0.0) or 0.0
        if undec_sec > 0.0:
            lead_s = r.get("leading_undecodable_sec", 0.0) or 0.0
            trail_s = r.get("trailing_undecodable_sec", 0.0) or 0.0
            undec_notes.append(
                f"**{r.get('tool', 'unknown')}** (`{r.get('network', 'clean')}`): "
                f"{undec_sec:.2f}s total ({lead_s:.2f}s leading, {trail_s:.2f}s trailing)"
            )
    if undec_notes:
        lines.append("")
        lines.append(
            "> Undecodable footage (only leading/trailing spans are excluded from cadence; interior gaps remain counted in cadence/freeze metrics): "
            + "; ".join(undec_notes)
            + "."
        )
    return "\n".join(lines) + "\n"


def write_report(results: list[dict[str, Any]], out_dir: Path) -> tuple[Path, Path]:
    out_dir.mkdir(parents=True, exist_ok=True)
    json_path = out_dir / "results.json"
    md_path = out_dir / "report.md"
    json_path.write_text(json.dumps(results, indent=2) + "\n", encoding="utf-8")

    md = [
        "# Remote Desktop E2E Benchmark Report (`rd-bench`)",
        "",
        format_markdown_table(results),
    ]
    md_path.write_text("\n".join(md), encoding="utf-8")
    return json_path, md_path
