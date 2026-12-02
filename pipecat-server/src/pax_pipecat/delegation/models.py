"""Typed contracts for Lane 2 asynchronous specialist delegation & routing telemetry (WS7 / #88)."""

from __future__ import annotations

import time
from enum import Enum
from typing import Any

from pydantic import BaseModel, Field


class DelegationPriority(str, Enum):
    LOW = "low"
    NORMAL = "normal"
    HIGH = "high"
    URGENT = "urgent"


class DelegationStatus(str, Enum):
    QUEUED = "queued"
    RUNNING = "running"
    SUCCEEDED = "succeeded"
    FAILED = "failed"
    TIMED_OUT = "timed_out"
    CANCELLED = "cancelled"


TERMINAL_STATUSES = frozenset(
    {
        DelegationStatus.SUCCEEDED,
        DelegationStatus.FAILED,
        DelegationStatus.TIMED_OUT,
        DelegationStatus.CANCELLED,
    }
)


class SpecialistEndpointConfig(BaseModel):
    """Configuration for a Lane 2 asynchronous specialist backend (cloud, bridge agent, or optional local GPU)."""

    name: str = Field(min_length=1, max_length=64)
    # Supported kinds: cloud_openai | gemini | local_openai | qwen3_8b | qwen3_vl_8b | qwen3_omni | bridge_agent
    kind: str = Field(default="cloud_openai")
    # Deployment tier metadata: cloud | existing_bridge | fast_voice_gpu1 | gb10_big_brain
    deployment_tier: str = Field(default="cloud")
    base_url: str | None = None
    model: str | None = None
    api_key: str = Field(default="", repr=False)
    bridge_name: str | None = None
    agent_name: str | None = None
    fallback_specialist: str | None = None
    description: str = ""
    supports_vision: bool = True
    supports_tools: bool = True
    max_concurrency: int = Field(default=2, ge=1, le=32)
    default_timeout_sec: float = Field(default=60.0, ge=0.1, le=600.0)
    max_retries: int = Field(default=1, ge=0, le=5)

    def redacted(self) -> dict[str, Any]:
        return {
            "name": self.name,
            "kind": self.kind,
            "deployment_tier": self.deployment_tier,
            "base_url": self.base_url,
            "model": self.model,
            "bridge_name": self.bridge_name,
            "agent_name": self.agent_name,
            "fallback_specialist": self.fallback_specialist,
            "description": self.description,
            "supports_vision": self.supports_vision,
            "supports_tools": self.supports_tools,
            "max_concurrency": self.max_concurrency,
            "default_timeout_sec": self.default_timeout_sec,
            "max_retries": self.max_retries,
            "has_api_key": bool(self.api_key),
        }


class DelegationRequest(BaseModel):
    """Structured request submitted to the asynchronous specialist delegation layer."""

    session_id: str = Field(min_length=1, max_length=128)
    specialist: str | None = Field(default=None, max_length=64)
    prompt: str = Field(min_length=1, max_length=32000)
    task_category: str = Field(default="general", max_length=64)
    priority: DelegationPriority = DelegationPriority.NORMAL
    timeout_sec: float | None = Field(default=None, ge=0.1, le=600.0)
    max_retries: int | None = Field(default=None, ge=0, le=5)
    image_base64: str | None = None
    context_summary: str | None = Field(default=None, max_length=16000)
    metadata: dict[str, Any] = Field(default_factory=dict)


class SpecialistOutput(BaseModel):
    """Normalized silent structured output returned by a specialist backend (never user-facing audio)."""

    text: str
    structured: dict[str, Any] = Field(default_factory=dict)
    model: str | None = None
    reasoning_summary: str | None = None
    usage: dict[str, Any] = Field(default_factory=dict)


class RoutingDecision(BaseModel):
    """Deterministic or policy-computed specialist routing plan (Lane 2 only)."""

    policy_name: str
    selected_specialist: str
    fallback_chain: list[str] = Field(default_factory=list)
    reason: str = "explicit_config"


class RoutingTelemetryRecord(BaseModel):
    """Structured per-task performance & routing telemetry record for benchmarking and future Laya evaluation."""

    ts: float = Field(default_factory=time.time)
    task_id: str
    session_id: str
    policy_name: str
    task_category: str
    requested_specialist: str | None
    executed_specialist: str
    deployment_tier: str
    model: str | None = None
    fallback_used: bool = False
    status: str
    attempts: int = 0
    duration_ms: float | None = None
    has_image: bool = False
    prompt_chars: int = 0
    response_chars: int = 0
    usage: dict[str, Any] = Field(default_factory=dict)
    error: str | None = None


class DelegationTaskRecord(BaseModel):
    """Authoritative live/historical record of a delegated specialist task."""

    task_id: str
    session_id: str
    specialist: str
    executed_specialist: str
    kind: str
    deployment_tier: str
    prompt: str
    task_category: str = "general"
    priority: DelegationPriority = DelegationPriority.NORMAL
    status: DelegationStatus = DelegationStatus.QUEUED
    created_at: float = Field(default_factory=time.time)
    started_at: float | None = None
    finished_at: float | None = None
    attempts: int = 0
    max_retries: int = 0
    timeout_sec: float = 60.0
    fallback_used: bool = False
    result_text: str | None = None
    structured_result: dict[str, Any] = Field(default_factory=dict)
    error: str | None = None
    provenance: dict[str, Any] = Field(default_factory=dict)

    @property
    def is_terminal(self) -> bool:
        return self.status in TERMINAL_STATUSES

    @property
    def duration_ms(self) -> float | None:
        if self.started_at is None or self.finished_at is None:
            return None
        return round((self.finished_at - self.started_at) * 1000.0, 2)

    def public_summary(self) -> dict[str, Any]:
        return {
            "task_id": self.task_id,
            "session_id": self.session_id,
            "specialist": self.specialist,
            "executed_specialist": self.executed_specialist,
            "kind": self.kind,
            "deployment_tier": self.deployment_tier,
            "task_category": self.task_category,
            "priority": self.priority.value,
            "status": self.status.value,
            "created_at": self.created_at,
            "started_at": self.started_at,
            "finished_at": self.finished_at,
            "duration_ms": self.duration_ms,
            "attempts": self.attempts,
            "fallback_used": self.fallback_used,
            "result_text": self.result_text,
            "structured_result": self.structured_result,
            "error": self.error,
            "provenance": self.provenance,
        }
