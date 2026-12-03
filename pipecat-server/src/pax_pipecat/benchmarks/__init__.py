"""WS10 (#91) soft real-time benchmark suite and Laya-ready routing telemetry harness."""

from pax_pipecat.benchmarks.models import (
    BenchmarkRunReport,
    BenchmarkTurnSample,
    GpuTelemetrySample,
    MetricStats,
    SoftRealtimeTargets,
    TargetCheckResult,
)
from pax_pipecat.benchmarks.report import render_markdown_comparison
from pax_pipecat.benchmarks.runner import (
    evaluate_targets,
    export_routing_telemetry_jsonl,
    probe_live_pipecat_server,
    probe_local_gpus,
    run_local_control_plane_benchmark,
    summarize_samples,
)

__all__ = [
    "BenchmarkRunReport",
    "BenchmarkTurnSample",
    "GpuTelemetrySample",
    "MetricStats",
    "SoftRealtimeTargets",
    "TargetCheckResult",
    "evaluate_targets",
    "export_routing_telemetry_jsonl",
    "probe_live_pipecat_server",
    "probe_local_gpus",
    "render_markdown_comparison",
    "run_local_control_plane_benchmark",
    "summarize_samples",
]
