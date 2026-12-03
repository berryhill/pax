"""Tests for WS10 (#91) soft real-time benchmark suite, target checks, Markdown reports & telemetry export."""

from __future__ import annotations

import json
import os
from pathlib import Path

import httpx
import pytest
from fastapi.testclient import TestClient

from pax_pipecat.benchmarks import (
    BenchmarkTurnSample,
    GpuTelemetrySample,
    export_routing_telemetry_jsonl,
    probe_live_pipecat_server,
    render_markdown_comparison,
    run_local_control_plane_benchmark,
    summarize_samples,
)
from pax_pipecat.benchmarks.cli import main as bench_cli_main
from pax_pipecat.config import ServerConfig
from pax_pipecat.server import create_app


@pytest.mark.asyncio
async def test_local_control_plane_benchmark_meets_soft_realtime_targets(tmp_path: Path) -> None:
    tel_path = tmp_path / "routing_telemetry.jsonl"
    report, telemetry = await run_local_control_plane_benchmark(
        provider_id="realtime_venus",
        model="inclusionAI/Realtime-Venus-Omni",
        turns=6,
        hardware_profile="local-cpu-exp0",
        eval_config="exp0-control-plane",
        telemetry_path=tel_path,
    )

    assert report.turn_count == 6
    assert report.control_event_ms.p95 is not None
    assert report.control_event_ms.p95 <= 10.0
    assert report.orchestration_overhead_ms.p95 is not None
    assert report.orchestration_overhead_ms.p95 <= 20.0
    assert report.speech_blocked_count == 0
    assert report.visual_fps_avg == 1.0
    assert report.eot_to_audio_ms.count == 0  # honestly omitted without live model
    assert report.all_evaluated_targets_passed() is True
    assert len(telemetry) == 6
    assert tel_path.is_file()
    assert (os.stat(tel_path).st_mode & 0o777) == 0o600


def test_three_way_comparison_markdown_and_target_failure_detection(tmp_path: Path) -> None:
    venus_samples = [
        BenchmarkTurnSample(
            turn_index=i,
            scenario="full_duplex_eval",
            provider_id="realtime_venus",
            model="inclusionAI/Realtime-Venus-Omni",
            hardware_profile="vastai-2x5060ti",
            control_event_ms=1.2,
            orchestration_overhead_ms=4.5,
            barge_in_local_flush_ms=45.0,
            barge_in_semantic_confirm_ms=140.0,
            eot_to_audio_ms=480.0 + i * 10,
            ttfa_ms=320.0,
            visual_fps=1.2,
            delegation_dispatch_ms=0.8,
            delegation_total_ms=1200.0,
            speech_blocked_by_delegation=False,
            gpu_samples=[
                GpuTelemetrySample(gpu_index=0, gpu_name="RTX 5060 Ti", vram_used_mb=13200, vram_total_mb=16384, utilization_pct=78.0),
                GpuTelemetrySample(gpu_index=1, gpu_name="RTX 5060 Ti", vram_used_mb=6100, vram_total_mb=16384, utilization_pct=35.0),
            ],
        )
        for i in range(1, 6)
    ]
    slow_samples = [
        BenchmarkTurnSample(
            turn_index=1,
            scenario="full_duplex_eval",
            provider_id="minicpm_o",
            model="openbmb/MiniCPM-o-4_5",
            hardware_profile="vastai-2x5060ti",
            control_event_ms=15.0,  # exceeds 10ms target
            orchestration_overhead_ms=25.0,  # exceeds 20ms target
            barge_in_local_flush_ms=250.0,  # exceeds 200ms target
            eot_to_audio_ms=1200.0,  # exceeds 1000ms target
            visual_fps=0.5,  # below 1 FPS
            speech_blocked_by_delegation=True,
        )
    ]

    venus_report = summarize_samples(
        venus_samples,
        run_id="venus-config-b",
        lane="lane2-pipecat",
        mode="live-gpu",
        provider_id="realtime_venus",
        model="inclusionAI/Realtime-Venus-Omni",
        hardware_profile="vastai-2x5060ti",
        quantization="fp8",
        eval_config="Config B",
        cost_per_session_minute_usd=0.005,
    )
    slow_report = summarize_samples(
        slow_samples,
        run_id="slow-check",
        lane="lane2-pipecat",
        mode="live-gpu",
        provider_id="minicpm_o",
        model="openbmb/MiniCPM-o-4_5",
        hardware_profile="vastai-2x5060ti",
        quantization="bf16",
        eval_config="Config D",
    )

    assert venus_report.all_evaluated_targets_passed() is True
    assert venus_report.peak_vram_mb_by_gpu == {"gpu0": 13200.0, "gpu1": 6100.0}
    assert slow_report.all_evaluated_targets_passed() is False

    md = render_markdown_comparison([venus_report, slow_report])
    assert "Realtime-Venus-Omni" in md
    assert "MiniCPM-o-4_5" in md
    assert "gpu0:13200MB" in md
    assert "**PASS**" in md
    assert "**CHECK**" in md

    out_tel = tmp_path / "laya_export.jsonl"
    written = export_routing_telemetry_jsonl(
        [{"provider_id": "realtime_venus", "latency_ms": 480.0, "outcome": "ok"}],
        out_tel,
    )
    assert written == 1
    assert (os.stat(out_tel).st_mode & 0o777) == 0o600


@pytest.mark.asyncio
async def test_probe_live_pipecat_server() -> None:
    app = create_app(ServerConfig(gemini_api_key="test-key", mount_prebuilt_ui=False))
    with TestClient(app):
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
            snap = await probe_live_pipecat_server("http://testserver", http_client=client)
            assert snap["health"]["status"] == "ok"
            assert "providers" in snap["providers"]
            assert "sessions_total" in snap["metrics_summary"]
            assert "routing_policy" in snap["routing_telemetry"]


def test_bench_cli_local_sim_and_compare(tmp_path: Path) -> None:
    out_json = tmp_path / "run.json"
    out_md = tmp_path / "run.md"
    out_tel = tmp_path / "tel.jsonl"
    rc = bench_cli_main(
        [
            "--mode",
            "local-sim",
            "--provider",
            "realtime_venus",
            "--turns",
            "4",
            "--out-json",
            str(out_json),
            "--out-md",
            str(out_md),
            "--telemetry-jsonl",
            str(out_tel),
        ]
    )
    assert rc == 0
    assert json.loads(out_json.read_text())["turn_count"] == 4
    assert "Pax Lane 2 Soft Real-Time Benchmark Comparison" in out_md.read_text()
    assert out_tel.is_file()

    compare_md = tmp_path / "compare.md"
    rc2 = bench_cli_main(
        [
            "--mode",
            "compare",
            "--compare-inputs",
            str(out_json),
            "--out-md",
            str(compare_md),
        ]
    )
    assert rc2 == 0
    assert "realtime_venus" in compare_md.read_text()
