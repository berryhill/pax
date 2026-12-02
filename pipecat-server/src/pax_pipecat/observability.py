"""Per-session metrics, percentiles, JSONL export, and optional OpenTelemetry setup."""

from __future__ import annotations

import json
import logging
import math
import os
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from pipecat.observers.service_metrics_observer import (
    ServiceLatencyRecord,
    ServiceMetricsObserver,
    ServiceUsageRecord,
)
from pipecat.observers.turn_tracking_observer import TurnTrackingObserver
from pipecat.observers.user_bot_latency_observer import (
    LatencyBreakdown,
    UserBotLatencyObserver,
)

logger = logging.getLogger(__name__)


def percentile(values: list[float], pct: float) -> float | None:
    """Compute a deterministic nearest-rank / interpolated percentile in ms."""
    if not values:
        return None
    ordered = sorted(values)
    if len(ordered) == 1:
        return round(ordered[0], 2)
    rank = (pct / 100.0) * (len(ordered) - 1)
    low = math.floor(rank)
    high = math.ceil(rank)
    if low == high:
        return round(ordered[low], 2)
    frac = rank - low
    return round(ordered[low] + (ordered[high] - ordered[low]) * frac, 2)


def configure_tracing(enabled: bool, service_name: str = "pax-pipecat-server") -> bool:
    """Enable Pipecat OpenTelemetry tracing when requested and installed."""
    if not enabled:
        return False
    from pipecat.utils.tracing.setup import is_tracing_available, setup_tracing

    if not is_tracing_available():
        logger.warning("OpenTelemetry tracing requested but SDK packages are unavailable.")
        return False
    return bool(setup_tracing(service_name=service_name, console_export=False))


@dataclass
class SessionMetricsCollector:
    """Collects per-turn latency, service TTFB/usage, and interruption metrics for a session."""

    session_id: str
    provider: str
    model: str
    metrics_path: str | None = None
    started_at: float = field(default_factory=time.time)
    ended_at: float | None = None
    user_bot_latencies_ms: list[float] = field(default_factory=list)
    first_bot_speech_latency_ms: float | None = None
    service_latencies_ms: list[dict[str, Any]] = field(default_factory=list)
    service_usage_records: list[dict[str, Any]] = field(default_factory=list)
    turns_started: int = 0
    turns_completed: int = 0
    turns_interrupted: int = 0
    turn_durations_ms: list[float] = field(default_factory=list)
    recent_breakdowns: list[dict[str, Any]] = field(default_factory=list)
    _max_samples: int = 500

    def create_observers(
        self,
    ) -> tuple[UserBotLatencyObserver, ServiceMetricsObserver, TurnTrackingObserver]:
        """Instantiate Pipecat observers wired directly to this collector."""
        latency_observer = UserBotLatencyObserver()
        service_observer = ServiceMetricsObserver()
        turn_observer = TurnTrackingObserver()

        @latency_observer.event_handler("on_first_bot_speech_latency")
        async def _on_first_bot_speech(_obs: Any, latency_secs: float) -> None:
            ms = round(latency_secs * 1000.0, 2)
            self.first_bot_speech_latency_ms = ms
            self._emit_jsonl({"event": "first_bot_speech_latency", "latency_ms": ms})

        @latency_observer.event_handler("on_latency_measured")
        async def _on_latency_measured(_obs: Any, latency_secs: float) -> None:
            ms = round(latency_secs * 1000.0, 2)
            self._append_bounded(self.user_bot_latencies_ms, ms)
            self._emit_jsonl({"event": "user_bot_latency", "latency_ms": ms})

        @latency_observer.event_handler("on_latency_breakdown")
        async def _on_latency_breakdown(_obs: Any, breakdown: LatencyBreakdown) -> None:
            payload = breakdown.model_dump(mode="json")
            self._append_bounded(self.recent_breakdowns, payload, limit=25)
            self._emit_jsonl({"event": "latency_breakdown", "breakdown": payload})

        @service_observer.event_handler("on_service_latency")
        async def _on_service_latency(_obs: Any, record: ServiceLatencyRecord) -> None:
            payload = record.model_dump(mode="json")
            self._append_bounded(self.service_latencies_ms, payload)
            self._emit_jsonl({"event": "service_latency", "record": payload})

        @service_observer.event_handler("on_service_usage")
        async def _on_service_usage(_obs: Any, record: ServiceUsageRecord) -> None:
            payload = record.model_dump(mode="json")
            self._append_bounded(self.service_usage_records, payload)
            self._emit_jsonl({"event": "service_usage", "record": payload})

        @turn_observer.event_handler("on_turn_started")
        async def _on_turn_started(_obs: Any, turn_number: int) -> None:
            self.turns_started = max(self.turns_started, turn_number)
            self._emit_jsonl({"event": "turn_started", "turn_number": turn_number})

        @turn_observer.event_handler("on_turn_ended")
        async def _on_turn_ended(
            _obs: Any, turn_number: int, duration_secs: float, was_interrupted: bool
        ) -> None:
            self.turns_completed += 1
            if was_interrupted:
                self.turns_interrupted += 1
            duration_ms = round(duration_secs * 1000.0, 2)
            self._append_bounded(self.turn_durations_ms, duration_ms)
            self._emit_jsonl(
                {
                    "event": "turn_ended",
                    "turn_number": turn_number,
                    "duration_ms": duration_ms,
                    "was_interrupted": was_interrupted,
                }
            )

        return latency_observer, service_observer, turn_observer

    def mark_ended(self) -> None:
        if self.ended_at is None:
            self.ended_at = time.time()
            self._emit_jsonl({"event": "session_ended", "summary": self.summary()})

    def summary(self) -> dict[str, Any]:
        ttfb_values_ms = [
            round(float(item["seconds"]) * 1000.0, 2)
            for item in self.service_latencies_ms
            if item.get("kind") in {"ttfb", "ttfa", "ttfat"} and item.get("seconds") is not None
        ]
        prompt_tokens = sum(int(u.get("prompt_tokens") or 0) for u in self.service_usage_records)
        completion_tokens = sum(
            int(u.get("completion_tokens") or 0) for u in self.service_usage_records
        )
        total_tokens = sum(
            int(u.get("total_tokens") or ((u.get("prompt_tokens") or 0) + (u.get("completion_tokens") or 0)))
            for u in self.service_usage_records
        )
        return {
            "session_id": self.session_id,
            "provider": self.provider,
            "model": self.model,
            "started_at": self.started_at,
            "ended_at": self.ended_at,
            "active": self.ended_at is None,
            "first_bot_speech_latency_ms": self.first_bot_speech_latency_ms,
            "user_bot_latency_ms": {
                "count": len(self.user_bot_latencies_ms),
                "p50": percentile(self.user_bot_latencies_ms, 50),
                "p95": percentile(self.user_bot_latencies_ms, 95),
            },
            "service_latency_ms": {
                "count": len(ttfb_values_ms),
                "p50": percentile(ttfb_values_ms, 50),
                "p95": percentile(ttfb_values_ms, 95),
            },
            "turns": {
                "started": self.turns_started,
                "completed": self.turns_completed,
                "interrupted": self.turns_interrupted,
            },
            "usage": {
                "events": len(self.service_usage_records),
                "prompt_tokens": prompt_tokens,
                "completion_tokens": completion_tokens,
                "total_tokens": total_tokens,
            },
        }

    def _append_bounded(
        self, target: list[Any], item: Any, limit: int | None = None
    ) -> None:
        cap = limit if limit is not None else self._max_samples
        target.append(item)
        if len(target) > cap:
            del target[: len(target) - cap]

    def _emit_jsonl(self, payload: dict[str, Any]) -> None:
        if not self.metrics_path:
            return
        record = {
            "ts": round(time.time(), 3),
            "session_id": self.session_id,
            "provider": self.provider,
            "model": self.model,
            **payload,
        }
        try:
            path = Path(self.metrics_path)
            path.parent.mkdir(parents=True, exist_ok=True)
            fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o600)
            with os.fdopen(fd, "a", encoding="utf-8") as fh:
                fh.write(json.dumps(record, default=str) + "\n")
        except OSError as exc:
            logger.warning("Failed to append metrics record to %s: %s", self.metrics_path, exc)


def aggregate_metrics(collectors: list[SessionMetricsCollector]) -> dict[str, Any]:
    """Compute cross-session aggregate latency and turn percentiles."""
    all_user_bot_ms: list[float] = []
    all_service_ms: list[float] = []
    turns_started = 0
    turns_completed = 0
    turns_interrupted = 0
    usage_events = 0

    for collector in collectors:
        all_user_bot_ms.extend(collector.user_bot_latencies_ms)
        for item in collector.service_latencies_ms:
            if item.get("kind") in {"ttfb", "ttfa", "ttfat"} and item.get("seconds") is not None:
                all_service_ms.append(round(float(item["seconds"]) * 1000.0, 2))
        turns_started += collector.turns_started
        turns_completed += collector.turns_completed
        turns_interrupted += collector.turns_interrupted
        usage_events += len(collector.service_usage_records)

    return {
        "sessions_total": len(collectors),
        "sessions_active": sum(1 for c in collectors if c.ended_at is None),
        "user_bot_latency_ms": {
            "count": len(all_user_bot_ms),
            "p50": percentile(all_user_bot_ms, 50),
            "p95": percentile(all_user_bot_ms, 95),
            "p99": percentile(all_user_bot_ms, 99),
        },
        "service_latency_ms": {
            "count": len(all_service_ms),
            "p50": percentile(all_service_ms, 50),
            "p95": percentile(all_service_ms, 95),
            "p99": percentile(all_service_ms, 99),
        },
        "turns": {
            "started": turns_started,
            "completed": turns_completed,
            "interrupted": turns_interrupted,
        },
        "usage_events": usage_events,
    }
