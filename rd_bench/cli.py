"""Command-line entry point for rd-bench."""

from __future__ import annotations

import argparse
import functools
import http.server
import json
import subprocess
import sys
from pathlib import Path

from .analyzer import analyze_video
from .netem import PROFILES, apply_netem, clear_netem, netem_guard
from .report import format_markdown_table, write_report


def _find_workload_dir() -> Path:
    candidates = (
        Path(__file__).resolve().parent.parent / "workload",
        Path(sys.prefix) / "share" / "rd-bench" / "workload",
        Path(sys.base_prefix) / "share" / "rd-bench" / "workload",
    )
    for path in candidates:
        if (path / "index.html").is_file():
            return path
    return candidates[0]


def cmd_serve(args: argparse.Namespace) -> int:
    workload_dir = _find_workload_dir()
    if not (workload_dir / "index.html").is_file():
        raise SystemExit(f"rd-bench workload assets not found in {workload_dir}")
    handler = functools.partial(http.server.SimpleHTTPRequestHandler, directory=str(workload_dir))
    with http.server.ThreadingHTTPServer((args.host, args.port), handler) as httpd:
        print(f"rd-bench workload listening on http://{args.host}:{args.port}/?fps=60", flush=True)
        try:
            httpd.serve_forever()
        except KeyboardInterrupt:
            pass
    return 0


def cmd_analyze(args: argparse.Namespace) -> int:
    ref = Path(args.reference) if args.reference else None
    result = analyze_video(
        Path(args.video),
        tool_name=args.tool,
        network_profile=args.network,
        reference_png=ref,
        source_fps=args.source_fps,
    )
    if args.out:
        out_path = Path(args.out)
        out_path.parent.mkdir(parents=True, exist_ok=True)
        out_path.write_text(json.dumps(result, indent=2) + "\n", encoding="utf-8")
    print(json.dumps(result, indent=2))
    return 0


def cmd_compare(args: argparse.Namespace) -> int:
    results = [json.loads(Path(p).read_text(encoding="utf-8")) for p in args.inputs]
    if args.out_dir:
        j_path, m_path = write_report(results, Path(args.out_dir))
        print(f"Wrote {j_path} and {m_path}")
    print(format_markdown_table(results))
    return 0


def cmd_netem_apply(args: argparse.Namespace) -> int:
    apply_netem(args.iface, args.profile, ssh_host=args.ssh)
    print(f"Applied netem profile '{args.profile}' on {args.iface} (persists until 'rd-bench netem clear')")
    return 0


def cmd_netem_clear(args: argparse.Namespace) -> int:
    removed = clear_netem(args.iface, ssh_host=args.ssh)
    print(f"{'Cleared' if removed else 'No rd-bench qdisc on'} {args.iface}")
    return 0


def cmd_netem_run(args: argparse.Namespace) -> int:
    cmd = list(args.cmd)
    if cmd and cmd[0] == "--":
        cmd = cmd[1:]
    if not cmd:
        raise SystemExit("netem run requires a command after --")
    with netem_guard(args.iface, args.profile, ssh_host=args.ssh):
        return subprocess.call(cmd)


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(prog="rd-bench", description="Black-box E2E benchmark harness for remote desktop tools")
    sub = p.add_subparsers(dest="command", required=True)

    s_serve = sub.add_parser("serve", help="Serve the deterministic visual workload locally")
    s_serve.add_argument("--host", default="127.0.0.1")
    s_serve.add_argument("--port", type=int, default=8787)
    s_serve.set_defaults(func=cmd_serve)

    s_an = sub.add_parser("analyze", help="Analyze a recorded viewer video")
    s_an.add_argument("video", help="Path to recorded viewer video (.mp4/.mkv/.mov)")
    s_an.add_argument("--tool", default="unknown", help="Tool label (e.g. RDP, VNC, Moonlight)")
    s_an.add_argument("--network", default="clean", help="Network profile label")
    s_an.add_argument("--reference", help="Optional lossless ground-truth PNG for post-scroll SSIM/PSNR")
    s_an.add_argument("--source-fps", type=float, default=None, help="Optional known host workload FPS")
    s_an.add_argument("--out", help="Write JSON result to path")
    s_an.set_defaults(func=cmd_analyze)

    s_cmp = sub.add_parser("compare", help="Combine multiple analyze JSON files into a comparison table")
    s_cmp.add_argument("inputs", nargs="+", help="Paths to result JSON files")
    s_cmp.add_argument("--out-dir", help="Optional output directory for results.json and report.md")
    s_cmp.set_defaults(func=cmd_compare)

    s_net = sub.add_parser("netem", help="Manage Linux tc netem network impairment")
    net_sub = s_net.add_subparsers(dest="netem_action", required=True)

    n_apply = net_sub.add_parser("apply", help="Apply a netem profile (persists until 'clear')")
    n_apply.add_argument("--iface", required=True, help="Network interface (e.g. tailscale0, eth0)")
    n_apply.add_argument("--profile", default="clean", choices=list(PROFILES.keys()))
    n_apply.add_argument("--ssh", help="Optional SSH target (e.g. user@192.0.2.10)")
    n_apply.set_defaults(func=cmd_netem_apply)

    n_clear = net_sub.add_parser("clear", help="Remove rd-bench netem qdisc")
    n_clear.add_argument("--iface", required=True, help="Network interface")
    n_clear.add_argument("--ssh", help="Optional SSH target")
    n_clear.set_defaults(func=cmd_netem_clear)

    n_run = net_sub.add_parser("run", help="Run a command under netem_guard with automatic cleanup")
    n_run.add_argument("--iface", required=True, help="Network interface")
    n_run.add_argument("--profile", default="clean", choices=list(PROFILES.keys()))
    n_run.add_argument("--ssh", help="Optional SSH target")
    n_run.add_argument("cmd", nargs=argparse.REMAINDER, help="Command to run (prefix with --)")
    n_run.set_defaults(func=cmd_netem_run)

    return p


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    return args.func(args)


if __name__ == "__main__":
    raise SystemExit(main())
