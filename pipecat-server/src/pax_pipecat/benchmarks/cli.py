"""CLI entrypoint (`pax-pipecat-bench`) for WS10 soft real-time benchmarking & telemetry export."""

from __future__ import annotations

import argparse
import asyncio
import json
from pathlib import Path

from pax_pipecat.benchmarks.models import BenchmarkRunReport
from pax_pipecat.benchmarks.report import render_markdown_comparison
from pax_pipecat.benchmarks.runner import (
    export_routing_telemetry_jsonl,
    probe_live_pipecat_server,
    run_local_control_plane_benchmark,
)


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="pax-pipecat-bench",
        description="Pax Lane 2 soft real-time benchmark & Laya routing telemetry harness (WS10 / #91).",
    )
    parser.add_argument(
        "--mode",
        choices=["local-sim", "live-server", "compare"],
        default="local-sim",
        help="local-sim (Exp 0 control-plane baseline), live-server (probe running server), compare (render markdown from JSON reports).",
    )
    parser.add_argument("--provider", default="realtime_venus", help="Target primary provider ID.")
    parser.add_argument("--model", default="inclusionAI/Realtime-Venus-Omni", help="Target model ID.")
    parser.add_argument("--turns", type=int, default=10, help="Number of turns for local-sim.")
    parser.add_argument("--hardware-profile", default="local-cpu-baseline")
    parser.add_argument("--quantization", default="n/a")
    parser.add_argument("--eval-config", default="exp0-control-plane")
    parser.add_argument("--server-url", default="http://127.0.0.1:8766")
    parser.add_argument("--out-json", default=None, help="Write JSON report to this path.")
    parser.add_argument("--out-md", default=None, help="Write Markdown report to this path.")
    parser.add_argument("--telemetry-jsonl", default=None, help="Append routing telemetry JSONL (0o600).")
    parser.add_argument("--compare-inputs", nargs="*", default=[], help="JSON report paths for --mode compare.")
    return parser


async def _run_async(args: argparse.Namespace) -> int:
    if args.mode == "local-sim":
        report, telemetry = await run_local_control_plane_benchmark(
            provider_id=args.provider,
            model=args.model,
            turns=args.turns,
            hardware_profile=args.hardware_profile,
            quantization=args.quantization,
            eval_config=args.eval_config,
        )
        if args.telemetry_jsonl and telemetry:
            export_routing_telemetry_jsonl(telemetry, args.telemetry_jsonl)
        if args.out_json:
            Path(args.out_json).write_text(report.model_dump_json(indent=2), encoding="utf-8")
        md = render_markdown_comparison([report])
        if args.out_md:
            Path(args.out_md).write_text(md, encoding="utf-8")
        print(json.dumps(report.compact_summary(), indent=2))
        return 0

    if args.mode == "live-server":
        snapshot = await probe_live_pipecat_server(args.server_url)
        if args.out_json:
            Path(args.out_json).write_text(json.dumps(snapshot, indent=2), encoding="utf-8")
        print(json.dumps(snapshot, indent=2))
        return 0

    if args.mode == "compare":
        reports = [
            BenchmarkRunReport.model_validate_json(Path(p).read_text(encoding="utf-8"))
            for p in args.compare_inputs
        ]
        md = render_markdown_comparison(reports)
        if args.out_md:
            Path(args.out_md).write_text(md, encoding="utf-8")
        print(md)
        return 0

    return 1


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    return asyncio.run(_run_async(args))


if __name__ == "__main__":
    raise SystemExit(main())
