"""Typed models for WS10 (#91) soft real-time benchmarks and Laya-ready routing telemetry."""

from __future__ import annotations

import time
from typing import Any

from pydantic import BaseModel, Field

from pax_pipecat.observability import percentile


class SoftRealtimeTargets(BaseModel):
    """Proposed initial soft real-time objectives for Pax conversational infrastructure.

    Applies strictly to Pax's real-time media and control plane — NOT Hermes autonomous
    reasoning or long-running background task execution.
    """

    control_event_propagation_p95_ms: float = 10.0
    server_orchestration_overhead_p95_ms: float = 20.0
    barge_in_silence_p95_ms: float = 200.0
    barge_in_silence_stretch_ms: float = 100.0
    eot_to_audio_p50_ms: float = 600.0
    eot_to_audio_p95_ms: float = 1000.0
    eot_to_audio_stretch_max_ms: float = 500.0
    min_visual_fps: float = 1.0
    max_sync_delegation_block_ms: float = 10.0


class GpuTelemetrySample(BaseModel):
    """Per-GPU VRAM, utilization, and real-time factor snapshot (Fast Voice Box / GB10)."""

    gpu_index: int
    gpu_name: str = ""
    vram_used_mb: float = 0.0
    vram_total_mb: float = 0.0
    utilization_pct: float = 0.0
    rtf: float | None = None


class BenchmarkTurnSample(BaseModel):
    """Single evaluated conversational turn / control-flow measurement."""

    turn_index: int
    scenario: str
    provider_id: str
    model: str
    hardware_profile: str = "local-cpu"
    control_event_ms: float | None = None
    orchestration_overhead_ms: float | None = None
    barge_in_local_flush_ms: float | None = None
    barge_in_semantic_confirm_ms: float | None = None
    eot_to_audio_ms: float | None = None
    ttfa_ms: float | None = None
    visual_fps: float | None = None
    delegation_dispatch_ms: float | None = None
    delegation_total_ms: float | None = None
    speech_blocked_by_delegation: bool = False
    cost_usd: float = 0.0
    outcome: str = "ok"
    gpu_samples: list[GpuTelemetrySample] = Field(default_factory=list)


class MetricStats(BaseModel):
    count: int = 0
    p50: float | None = None
    p95: float | None = None
    p99: float | None = None
    min: float | None = None
    max: float | None = None

    @classmethod
    def from_values(cls, values: list[float]) -> "MetricStats":
        if not values:
            return cls()
        return cls(
            count=len(values),
            p50=percentile(values, 50),
            p95=percentile(values, 95),
            p99=percentile(values, 99),
            min=round(min(values), 3),
            max=round(max(values), 3),
        )


class TargetCheckResult(BaseModel):
    metric: str
    observed: float | None
    target: float
    passed: bool | None
    stretch_target: float | None = None
    stretch_met: bool | None = None
    note: str = ""


class BenchmarkRunReport(BaseModel):
    """Serializable benchmark report comparing providers against soft real-time objectives."""

    run_id: str
    created_at: float = Field(default_factory=time.time)
    lane: str = "lane2-pipecat"
    mode: str = "local-sim"
    provider_id: str
    model: str
    hardware_profile: str = "local-cpu"
    quantization: str = "n/a"
    eval_config: str = "baseline"
    targets: SoftRealtimeTargets = Field(default_factory=SoftRealtimeTargets)
    turn_count: int = 0
    control_event_ms: MetricStats = Field(default_factory=MetricStats)
    orchestration_overhead_ms: MetricStats = Field(default_factory=MetricStats)
    barge_in_local_flush_ms: MetricStats = Field(default_factory=MetricStats)
    barge_in_semantic_confirm_ms: MetricStats = Field(default_factory=MetricStats)
    eot_to_audio_ms: MetricStats = Field(default_factory=MetricStats)
    ttfa_ms: MetricStats = Field(default_factory=MetricStats)
    delegation_dispatch_ms: MetricStats = Field(default_factory=MetricStats)
    delegation_total_ms: MetricStats = Field(default_factory=MetricStats)
    visual_fps_avg: float | None = None
    speech_blocked_count: int = 0
    peak_vram_mb_by_gpu: dict[str, float] = Field(default_factory=dict)
    cost_per_session_minute_usd: float = 0.0
    target_checks: list[TargetCheckResult] = Field(default_factory=list)
    routing_telemetry_count: int = 0
    notes: list[str] = Field(default_factory=list)
    samples: list[BenchmarkTurnSample] = Field(default_factory=list)

    def all_evaluated_targets_passed(self) -> bool:
        evaluated = [c for c in self.target_checks if c.passed is not None]
        return bool(evaluated) and all(c.passed for c in evaluated)

    def compact_summary(self) -> dict[str, Any]:
        return {
            "run_id": self.run_id,
            "lane": self.lane,
            "mode": self.mode,
            "provider_id": self.provider_id,
            "model": self.model,
            "hardware_profile": self.hardware_profile,
            "quantization": self.quantization,
            "eval_config": self.eval_config,
            "turn_count": self.turn_count,
            "control_event_p95_ms": self.control_event_ms.p95,
            "orchestration_overhead_p95_ms": self.orchestration_overhead_ms.p95,
            "barge_in_local_flush_p95_ms": self.barge_in_local_flush_ms.p95,
            "barge_in_semantic_p95_ms": self.barge_in_semantic_confirm_ms.p95,
            "eot_to_audio_p50_ms": self.eot_to_audio_ms.p50,
            "eot_to_audio_p95_ms": self.eot_to_audio_ms.p95,
            "visual_fps_avg": self.visual_fps_avg,
            "speech_blocked_count": self.speech_blocked_count,
            "peak_vram_mb_by_gpu": self.peak_vram_mb_by_gpu,
            "cost_per_session_minute_usd": self.cost_per_session_minute_usd,
            "all_targets_passed": self.all_evaluated_targets_passed(),
            "routing_telemetry_count": self.routing_telemetry_count,
        }
