"""Asynchronous specialist delegation coordinator with RoutingPolicy seam, graceful fallback & cancellation isolation."""

from __future__ import annotations

import asyncio
import json
import logging
import os
import time
import uuid
from collections import OrderedDict
from pathlib import Path
from typing import Any, Awaitable, Callable

from pipecat.adapters.llm.schemas.function_schema import FunctionSchema
from pipecat.adapters.llm.schemas.tools_schema import ToolsSchema
from pipecat.frames.frames import BackgroundWorkFinishedFrame, BackgroundWorkStartedFrame
from pipecat.services.llm_service import FunctionCallParams

from pax_pipecat.delegation.backends import (
    BridgeAgentSpecialistBackend,
    GeminiRestSpecialistBackend,
    OpenAICompatibleSpecialistBackend,
    SpecialistBackend,
)
from pax_pipecat.delegation.models import (
    DelegationPriority,
    DelegationRequest,
    DelegationStatus,
    DelegationTaskRecord,
    RoutingTelemetryRecord,
    SpecialistEndpointConfig,
)
from pax_pipecat.delegation.routing import (
    RoutingPolicy,
    SpecialistNotFoundError,
    StaticConfigRoutingPolicy,
)
from pax_pipecat.execution.plane import MultiBridgeExecutionPlane

logger = logging.getLogger(__name__)

ResultSink = Callable[[DelegationTaskRecord], Awaitable[None]]
FrameSink = Callable[[str, Any], Awaitable[None]]
RecordObserver = Callable[[DelegationTaskRecord], None]
TelemetryObserver = Callable[[RoutingTelemetryRecord], None]


class DelegationQuotaError(RuntimeError):
    """Raised when per-session concurrent task quotas are exceeded."""


class SpecialistDelegationCoordinator:
    """Owns asynchronous specialist execution behind Lane 2's single primary S2S voice owner.

    Guarantees:
    - Specialists are silent (never emit user-facing audio directly).
    - Delegates to Cloud APIs, existing Hermes/agy bridge agents, or optional local GPUs
      (Fast Voice Box GPU 1 / Vast.ai GB10 Big Brain Box) without duplicating agent planning.
    - Speech barge-in never cancels background specialist tasks; only explicit cancel_task
      or timeout terminates a running specialist.
    - Supports automatic fallback along the RoutingPolicy's fallback chain when a local GPU
      specialist fails or is offline.
    - Persists structured RoutingTelemetryRecord entries to inform future Lane 2 Laya evaluation.
    """

    def __init__(
        self,
        configs: list[SpecialistEndpointConfig] | None = None,
        *,
        execution_plane: MultiBridgeExecutionPlane | None = None,
        backends: dict[str, SpecialistBackend] | None = None,
        routing_policy: RoutingPolicy | None = None,
        max_concurrent_tasks: int = 8,
        max_tasks_per_session: int = 4,
        max_task_history: int = 200,
        retry_backoff_base_sec: float = 0.25,
        telemetry_path: str | None = None,
    ) -> None:
        self._backends: OrderedDict[str, SpecialistBackend] = OrderedDict()
        self._semaphores: dict[str, asyncio.Semaphore] = {}
        self._active_per_specialist: dict[str, int] = {}
        self._routing_policy: RoutingPolicy = routing_policy or StaticConfigRoutingPolicy()
        self._global_semaphore = asyncio.Semaphore(max(1, max_concurrent_tasks))
        self._max_concurrent_tasks = max(1, max_concurrent_tasks)
        self._max_tasks_per_session = max(1, max_tasks_per_session)
        self._max_task_history = max(10, max_task_history)
        self._retry_backoff_base_sec = max(0.01, retry_backoff_base_sec)
        self._telemetry_path = telemetry_path

        self._records: OrderedDict[str, DelegationTaskRecord] = OrderedDict()
        self._telemetry: list[RoutingTelemetryRecord] = []
        self._tasks: dict[str, asyncio.Task[None]] = {}
        self._result_sink: ResultSink | None = None
        self._frame_sink: FrameSink | None = None
        self._observers: list[RecordObserver] = []
        self._telemetry_observers: list[TelemetryObserver] = []

        for cfg in configs or []:
            backend: SpecialistBackend
            if cfg.kind == "bridge_agent":
                if execution_plane is None:
                    raise ValueError(f"Bridge agent specialist '{cfg.name}' requires execution_plane")
                backend = BridgeAgentSpecialistBackend(cfg, execution_plane)
            elif cfg.kind == "gemini":
                backend = GeminiRestSpecialistBackend(cfg)
            else:
                backend = OpenAICompatibleSpecialistBackend(cfg)
            self.register_backend(backend)

        for backend in (backends or {}).values():
            self.register_backend(backend)

    @property
    def routing_policy(self) -> RoutingPolicy:
        return self._routing_policy

    def register_backend(self, backend: SpecialistBackend) -> None:
        self._backends[backend.name] = backend
        self._semaphores[backend.name] = asyncio.Semaphore(backend.config.max_concurrency)
        self._active_per_specialist.setdefault(backend.name, 0)

    def set_result_sink(self, sink: ResultSink) -> None:
        self._result_sink = sink

    def set_frame_sink(self, sink: FrameSink) -> None:
        self._frame_sink = sink

    def add_observer(self, observer: RecordObserver) -> None:
        self._observers.append(observer)

    def add_telemetry_observer(self, observer: TelemetryObserver) -> None:
        self._telemetry_observers.append(observer)

    def has_specialists(self) -> bool:
        return len(self._backends) > 0

    def list_specialists(self) -> list[dict[str, Any]]:
        out: list[dict[str, Any]] = []
        for name, backend in self._backends.items():
            item = backend.config.redacted()
            item["active_tasks"] = self._active_per_specialist.get(name, 0)
            out.append(item)
        return out

    def recent_telemetry(self, limit: int = 50) -> list[dict[str, Any]]:
        return [item.model_dump(mode="json") for item in self._telemetry[-max(1, limit) :]]

    def status_summary(self) -> dict[str, Any]:
        active = sum(1 for r in self._records.values() if not r.is_terminal)
        return {
            "routing_policy": self._routing_policy.policy_name,
            "specialist_count": len(self._backends),
            "active_tasks": active,
            "total_tasks": len(self._records),
            "telemetry_records": len(self._telemetry),
            "max_concurrent_tasks": self._max_concurrent_tasks,
            "max_tasks_per_session": self._max_tasks_per_session,
            "specialists": self.list_specialists(),
        }

    def get_task(self, task_id: str) -> DelegationTaskRecord | None:
        return self._records.get(task_id)

    def list_session_tasks(self, session_id: str) -> list[DelegationTaskRecord]:
        return [r for r in self._records.values() if r.session_id == session_id]

    async def submit(self, request: DelegationRequest) -> DelegationTaskRecord:
        available_configs = {name: b.config for name, b in self._backends.items()}
        decision = self._routing_policy.select_specialist(
            request,
            available_configs,
            self._active_per_specialist,
        )
        primary_backend = self._backends[decision.selected_specialist]

        active_for_session = sum(
            1
            for r in self._records.values()
            if r.session_id == request.session_id and not r.is_terminal
        )
        if active_for_session >= self._max_tasks_per_session:
            raise DelegationQuotaError(
                f"Session '{request.session_id}' reached concurrent specialist limit ({self._max_tasks_per_session})"
            )

        task_id = f"del_{uuid.uuid4().hex[:12]}"
        timeout_sec = (
            request.timeout_sec
            if request.timeout_sec is not None
            else primary_backend.config.default_timeout_sec
        )
        max_retries = (
            request.max_retries
            if request.max_retries is not None
            else primary_backend.config.max_retries
        )

        record = DelegationTaskRecord(
            task_id=task_id,
            session_id=request.session_id,
            specialist=primary_backend.name,
            executed_specialist=primary_backend.name,
            kind=primary_backend.kind,
            deployment_tier=primary_backend.config.deployment_tier,
            prompt=request.prompt,
            task_category=request.task_category,
            priority=request.priority,
            status=DelegationStatus.QUEUED,
            max_retries=max_retries,
            timeout_sec=timeout_sec,
            provenance={
                "task_id": task_id,
                "specialist": primary_backend.name,
                "kind": primary_backend.kind,
                "deployment_tier": primary_backend.config.deployment_tier,
                "routing_policy": decision.policy_name,
                "routing_reason": decision.reason,
                "priority": request.priority.value,
            },
        )
        self._records[task_id] = record
        self._trim_history()
        self._notify_observers(record)

        candidate_chain = [decision.selected_specialist, *decision.fallback_chain]
        bg_task = asyncio.create_task(
            self._run_task(record, candidate_chain, decision.policy_name, request),
            name=f"pax-specialist-{primary_backend.name}-{task_id}",
        )
        self._tasks[task_id] = bg_task
        return record

    async def cancel_task(self, task_id: str) -> DelegationTaskRecord:
        record = self._records.get(task_id)
        if record is None:
            raise KeyError(f"Delegation task '{task_id}' not found")
        if record.is_terminal:
            return record

        task = self._tasks.get(task_id)
        record.status = DelegationStatus.CANCELLED
        record.finished_at = time.time()
        record.error = "Cancelled by explicit request"
        self._notify_observers(record)
        if task is not None and not task.done():
            task.cancel()
            try:
                await task
            except asyncio.CancelledError:
                pass
        return record

    async def wait_for_task(self, task_id: str, timeout: float | None = None) -> DelegationTaskRecord:
        task = self._tasks.get(task_id)
        if task is not None and not task.done():
            await asyncio.wait_for(asyncio.shield(task), timeout=timeout)
        record = self._records.get(task_id)
        if record is None:
            raise KeyError(f"Delegation task '{task_id}' not found")
        return record

    async def handle_inline_delegate_tag(
        self,
        session_id: str,
        payload: dict[str, Any],
    ) -> DelegationTaskRecord:
        """Accept an inline <delegate> payload from local duplex S2S models (e.g. Realtime-Venus)."""
        specialist = str(payload.get("specialist") or "").strip() or None
        prompt = str(payload.get("prompt") or payload.get("query") or "").strip()
        priority_raw = str(payload.get("priority") or "normal").lower()
        try:
            priority = DelegationPriority(priority_raw)
        except ValueError:
            priority = DelegationPriority.NORMAL
        return await self.submit(
            DelegationRequest(
                session_id=session_id,
                specialist=specialist,
                prompt=prompt,
                task_category=str(payload.get("task_category") or "inline_delegate"),
                priority=priority,
                context_summary=payload.get("context_summary"),
                metadata={"trigger": "inline_delegate_tag"},
            )
        )

    async def close(self) -> None:
        running = [t for t in self._tasks.values() if not t.done()]
        for t in running:
            t.cancel()
        if running:
            await asyncio.gather(*running, return_exceptions=True)
        self._tasks.clear()
        for backend in self._backends.values():
            try:
                await backend.close()
            except Exception as exc:
                logger.warning("Error closing specialist backend '%s': %s", backend.name, exc)

    def build_function_schemas(self) -> list[FunctionSchema]:
        if not self._backends:
            return []
        specialist_names = ", ".join(self._backends.keys())
        return [
            FunctionSchema(
                name="delegate_to_specialist",
                description=(
                    "Delegate complex reasoning, multimodal inspection, or slow background work "
                    f"asynchronously to a configured backend specialist or agent ({specialist_names}). "
                    "Returns immediately with a task_id so conversation continues naturally."
                ),
                properties={
                    "specialist": {
                        "type": "string",
                        "description": f"Optional target specialist ({specialist_names}). Leave empty for default routing.",
                    },
                    "prompt": {
                        "type": "string",
                        "description": "Clear, self-contained task description for the specialist.",
                    },
                    "task_category": {
                        "type": "string",
                        "description": "Short task category (e.g. reasoning, vision, coding, research).",
                    },
                    "priority": {
                        "type": "string",
                        "enum": ["low", "normal", "high", "urgent"],
                        "description": "Task priority (default: normal).",
                    },
                },
                required=["prompt"],
            ),
            FunctionSchema(
                name="check_specialist_task",
                description="Check live status or result of a previously delegated specialist task.",
                properties={
                    "task_id": {
                        "type": "string",
                        "description": "The task_id returned by delegate_to_specialist.",
                    },
                },
                required=["task_id"],
            ),
            FunctionSchema(
                name="cancel_specialist_task",
                description="Explicitly cancel a running background specialist task by task_id.",
                properties={
                    "task_id": {
                        "type": "string",
                        "description": "The task_id to cancel.",
                    },
                },
                required=["task_id"],
            ),
            FunctionSchema(
                name="list_specialists",
                description="List available asynchronous specialists, their deployment tiers, and capabilities.",
                properties={},
                required=[],
            ),
        ]

    def build_tools_schema(self) -> ToolsSchema | None:
        schemas = self.build_function_schemas()
        return ToolsSchema(standard_tools=schemas) if schemas else None

    def register_on_llm(self, llm: Any, session_id: str) -> int:
        """Register async specialist delegation tools on a primary S2S LLM (cancel_on_interruption=False)."""
        if not self._backends:
            return 0

        async def _delegate(params: FunctionCallParams) -> None:
            args = dict(params.arguments or {})
            try:
                rec = await self.submit(
                    DelegationRequest(
                        session_id=session_id,
                        specialist=str(args.get("specialist") or "").strip() or None,
                        prompt=str(args.get("prompt") or "").strip(),
                        task_category=str(args.get("task_category") or "general").strip() or "general",
                        priority=DelegationPriority(str(args.get("priority") or "normal").lower()),
                    )
                )
                await params.result_callback(
                    {
                        "task_id": rec.task_id,
                        "specialist": rec.specialist,
                        "status": rec.status.value,
                        "message": "Delegated asynchronously; result will arrive automatically when ready.",
                    }
                )
            except Exception as exc:
                await params.result_callback({"error": str(exc)})

        async def _check(params: FunctionCallParams) -> None:
            tid = str((params.arguments or {}).get("task_id") or "").strip()
            rec = self.get_task(tid)
            if rec is None or rec.session_id != session_id:
                await params.result_callback({"error": f"Task '{tid}' not found in this session"})
                return
            await params.result_callback(rec.public_summary())

        async def _cancel(params: FunctionCallParams) -> None:
            tid = str((params.arguments or {}).get("task_id") or "").strip()
            rec = self.get_task(tid)
            if rec is None or rec.session_id != session_id:
                await params.result_callback({"error": f"Task '{tid}' not found in this session"})
                return
            cancelled = await self.cancel_task(tid)
            await params.result_callback(cancelled.public_summary())

        async def _list(params: FunctionCallParams) -> None:
            await params.result_callback({"specialists": self.list_specialists()})

        for name, handler in (
            ("delegate_to_specialist", _delegate),
            ("check_specialist_task", _check),
            ("cancel_specialist_task", _cancel),
            ("list_specialists", _list),
        ):
            llm.register_function(name, handler, cancel_on_interruption=False)
        return 4

    async def _run_task(
        self,
        record: DelegationTaskRecord,
        candidate_chain: list[str],
        policy_name: str,
        request: DelegationRequest,
    ) -> None:
        emitted_started = False
        usage: dict[str, Any] = {}
        final_model: str | None = None
        try:
            async with self._global_semaphore:
                record.status = DelegationStatus.RUNNING
                record.started_at = time.time()
                self._notify_observers(record)
                await self._emit_frame(
                    record.session_id,
                    BackgroundWorkStartedFrame(work_id=record.task_id),
                )
                emitted_started = True

                last_timed_out = False
                last_error_text: str | None = None

                for idx, candidate_name in enumerate(candidate_chain):
                    backend = self._backends[candidate_name]
                    spec_sem = self._semaphores[candidate_name]
                    retries = record.max_retries if idx == 0 else min(record.max_retries, backend.config.max_retries)
                    timeout_sec = request.timeout_sec if request.timeout_sec is not None else backend.config.default_timeout_sec

                    async with spec_sem:
                        self._active_per_specialist[candidate_name] = (
                            self._active_per_specialist.get(candidate_name, 0) + 1
                        )
                        try:
                            succeeded = False
                            for attempt in range(1, retries + 2):
                                record.attempts += 1
                                try:
                                    output = await asyncio.wait_for(
                                        backend.execute(request),
                                        timeout=timeout_sec,
                                    )
                                    record.status = DelegationStatus.SUCCEEDED
                                    record.finished_at = time.time()
                                    record.executed_specialist = candidate_name
                                    record.kind = backend.kind
                                    record.deployment_tier = backend.config.deployment_tier
                                    record.fallback_used = idx > 0
                                    record.result_text = output.text
                                    record.structured_result = output.structured
                                    record.error = None
                                    final_model = output.model
                                    usage = output.usage
                                    record.provenance.update(
                                        {
                                            "executed_specialist": candidate_name,
                                            "deployment_tier": backend.config.deployment_tier,
                                            "fallback_used": idx > 0,
                                            "model": output.model,
                                            "attempts": record.attempts,
                                            "duration_ms": record.duration_ms,
                                        }
                                    )
                                    self._notify_observers(record)
                                    succeeded = True
                                    break
                                except asyncio.CancelledError:
                                    raise
                                except asyncio.TimeoutError:
                                    last_timed_out = True
                                    last_error_text = f"Specialist '{candidate_name}' timed out after {timeout_sec}s"
                                    if attempt <= retries:
                                        await asyncio.sleep(self._retry_backoff_base_sec * (2 ** (attempt - 1)))
                                except Exception as exc:
                                    last_timed_out = False
                                    last_error_text = f"{type(exc).__name__}: {exc}"
                                    if attempt <= retries:
                                        await asyncio.sleep(self._retry_backoff_base_sec * (2 ** (attempt - 1)))
                            if succeeded:
                                break
                        finally:
                            self._active_per_specialist[candidate_name] = max(
                                0, self._active_per_specialist.get(candidate_name, 1) - 1
                            )

                if record.status != DelegationStatus.SUCCEEDED:
                    record.status = (
                        DelegationStatus.TIMED_OUT if last_timed_out else DelegationStatus.FAILED
                    )
                    record.finished_at = time.time()
                    record.error = last_error_text or "Specialist execution failed"
                    self._notify_observers(record)
        except asyncio.CancelledError:
            if record.status != DelegationStatus.CANCELLED:
                record.status = DelegationStatus.CANCELLED
                record.finished_at = time.time()
                record.error = "Cancelled"
                self._notify_observers(record)
            raise
        finally:
            if emitted_started:
                await self._emit_frame(
                    record.session_id,
                    BackgroundWorkFinishedFrame(work_id=record.task_id),
                )
            self._tasks.pop(record.task_id, None)
            self._record_telemetry(
                RoutingTelemetryRecord(
                    task_id=record.task_id,
                    session_id=record.session_id,
                    policy_name=policy_name,
                    task_category=record.task_category,
                    requested_specialist=request.specialist,
                    executed_specialist=record.executed_specialist,
                    deployment_tier=record.deployment_tier,
                    model=final_model,
                    fallback_used=record.fallback_used,
                    status=record.status.value,
                    attempts=record.attempts,
                    duration_ms=record.duration_ms,
                    has_image=bool(request.image_base64),
                    prompt_chars=len(request.prompt),
                    response_chars=len(record.result_text or ""),
                    usage=usage,
                    error=record.error,
                )
            )
            if record.status in {
                DelegationStatus.SUCCEEDED,
                DelegationStatus.FAILED,
                DelegationStatus.TIMED_OUT,
            }:
                await self._deliver_result(record)

    def _record_telemetry(self, item: RoutingTelemetryRecord) -> None:
        self._telemetry.append(item)
        if len(self._telemetry) > self._max_task_history:
            del self._telemetry[: len(self._telemetry) - self._max_task_history]
        for obs in self._telemetry_observers:
            try:
                obs(item)
            except Exception as exc:
                logger.warning("Telemetry observer failed: %s", exc)
        if self._telemetry_path:
            try:
                path = Path(self._telemetry_path).expanduser()
                path.parent.mkdir(parents=True, exist_ok=True)
                fd = os.open(str(path), os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o600)
                with os.fdopen(fd, "a", encoding="utf-8") as fh:
                    fh.write(json.dumps(item.model_dump(mode="json")) + "\n")
            except Exception as exc:
                logger.warning("Failed writing routing telemetry JSONL: %s", exc)

    async def _emit_frame(self, session_id: str, frame: Any) -> None:
        if self._frame_sink is None:
            return
        try:
            await self._frame_sink(session_id, frame)
        except Exception as exc:
            logger.debug("Ignoring frame sink error for session '%s': %s", session_id, exc)

    async def _deliver_result(self, record: DelegationTaskRecord) -> None:
        if self._result_sink is None:
            return
        try:
            await self._result_sink(record)
        except Exception as exc:
            logger.warning("Failed delivering delegation result '%s': %s", record.task_id, exc)

    def _notify_observers(self, record: DelegationTaskRecord) -> None:
        for observer in self._observers:
            try:
                observer(record)
            except Exception as exc:
                logger.warning("Delegation observer failed for '%s': %s", record.task_id, exc)

    def _trim_history(self) -> None:
        while len(self._records) > self._max_task_history:
            oldest_terminal = next(
                (k for k, v in self._records.items() if v.is_terminal),
                None,
            )
            if oldest_terminal is None:
                break
            self._records.pop(oldest_terminal, None)
