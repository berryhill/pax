"""Tests for pax_pipecat.observability."""

from __future__ import annotations

import json
import stat

import pytest
from pipecat.observers.service_metrics_observer import (
    ServiceLatencyKind,
    ServiceLatencyRecord,
    ServiceUsageKind,
    ServiceUsageRecord,
)

from pax_pipecat.observability import SessionMetricsCollector, aggregate_metrics, percentile


def test_percentile_calculations() -> None:
    assert percentile([], 50) is None
    assert percentile([250.0], 95) == 250.0
    assert percentile([100.0, 200.0, 300.0, 400.0, 500.0], 50) == 300.0
    assert percentile([100.0, 200.0, 300.0, 400.0, 500.0], 95) == 480.0


@pytest.mark.asyncio
async def test_collector_captures_observer_events_and_writes_jsonl(tmp_path) -> None:
    metrics_file = tmp_path / "metrics.jsonl"
    collector = SessionMetricsCollector(
        session_id="sess-test-1",
        provider="gemini_live",
        model="models/gemini-3.1-flash-live-preview",
        metrics_path=str(metrics_file),
    )
    latency_obs, service_obs, turn_obs = collector.create_observers()

    await latency_obs._call_event_handler("on_first_bot_speech_latency", 0.42)
    await latency_obs._call_event_handler("on_latency_measured", 0.51)
    await latency_obs._call_event_handler("on_latency_measured", 0.79)
    await service_obs._call_event_handler(
        "on_service_latency",
        ServiceLatencyRecord(
            kind=ServiceLatencyKind.TTFB,
            processor="GeminiLiveLLMService",
            model="models/gemini-3.1-flash-live-preview",
            seconds=0.31,
            timestamp=1234.5,
        ),
    )
    await service_obs._call_event_handler(
        "on_service_usage",
        ServiceUsageRecord(
            kind=ServiceUsageKind.LLM,
            processor="GeminiLiveLLMService",
            model="models/gemini-3.1-flash-live-preview",
            prompt_tokens=120,
            completion_tokens=45,
            total_tokens=165,
            timestamp=1234.6,
        ),
    )
    await turn_obs._call_event_handler("on_turn_started", 1)
    await turn_obs._call_event_handler("on_turn_ended", 1, 2.4, False)
    await turn_obs._call_event_handler("on_turn_started", 2)
    await turn_obs._call_event_handler("on_turn_ended", 2, 0.8, True)
    await latency_obs.cleanup()
    await service_obs.cleanup()
    await turn_obs.cleanup()
    collector.mark_ended()

    summary = collector.summary()
    assert summary["active"] is False
    assert summary["first_bot_speech_latency_ms"] == 420.0
    assert summary["user_bot_latency_ms"]["count"] == 2
    assert summary["user_bot_latency_ms"]["p50"] == 650.0
    assert summary["service_latency_ms"]["count"] == 1
    assert summary["service_latency_ms"]["p50"] == 310.0
    assert summary["turns"] == {"started": 2, "completed": 2, "interrupted": 1}
    assert summary["usage"] == {
        "events": 1,
        "prompt_tokens": 120,
        "completion_tokens": 45,
        "total_tokens": 165,
    }

    agg = aggregate_metrics([collector])
    assert agg["sessions_total"] == 1
    assert agg["sessions_active"] == 0
    assert agg["turns"]["interrupted"] == 1
    assert agg["user_bot_latency_ms"]["count"] == 2

    lines = [json.loads(line) for line in metrics_file.read_text(encoding="utf-8").splitlines()]
    events = {line["event"] for line in lines}
    assert {
        "first_bot_speech_latency",
        "user_bot_latency",
        "service_latency",
        "service_usage",
        "turn_started",
        "turn_ended",
        "session_ended",
    }.issubset(events)
    mode = stat.S_IMODE(metrics_file.stat().st_mode)
    assert mode == 0o600
