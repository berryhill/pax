from __future__ import annotations

import asyncio
import logging
import time
import uuid
from collections import OrderedDict
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from typing import Literal

from .adapters import AgentAdapter
from .summarizer import summarize_for_speech

logger = logging.getLogger(__name__)

JobStatus = Literal["running", "completed", "failed", "cancelled"]
NotificationCallback = Callable[[dict], Awaitable[None]]


@dataclass
class JobRecord:
    job_id: str
    agent: str
    prompt: str
    status: JobStatus = "running"
    created_at: float = field(default_factory=time.time)
    finished_at: float | None = None
    current_step: str = "starting"
    step_count: int = 0
    overflowed_from: str | None = None
    skills: tuple[str, ...] = ()
    workdir: str | None = None
    conversation_id: str | None = None
    raw_output: str = ""
    spoken_summary: str = ""
    error: str = ""
    _task: asyncio.Task[None] | None = field(default=None, repr=False)

    def to_status_dict(self) -> dict:
        elapsed = round((self.finished_at or time.time()) - self.created_at, 1)
        data: dict = {
            "job_id": self.job_id,
            "agent": self.agent,
            "status": self.status,
            "elapsed_seconds": elapsed,
            "task_preview": self.prompt[:80] + ("..." if len(self.prompt) > 80 else ""),
        }
        if self.status == "running":
            data["current_step"] = self.current_step
            if self.step_count > 0:
                data["steps_completed"] = self.step_count
        if self.spoken_summary:
            data["summary"] = self.spoken_summary
        if self.error:
            data["error"] = self.error
        return data


class JobManager:
    def __init__(
        self,
        adapters: dict[str, AgentAdapter],
        on_update: NotificationCallback,
        max_history: int = 50,
    ) -> None:
        self._adapters = adapters
        self._on_update = on_update
        self._max_history = max_history
        self._jobs: OrderedDict[str, JobRecord] = OrderedDict()

    def list_agents(self) -> list[dict]:
        result: list[dict] = []
        for adapter in self._adapters.values():
            entry: dict = {
                "name": adapter.info.name,
                "kind": adapter.info.kind,
                "available": adapter.info.available,
                "busy": adapter.is_busy,
                "description": adapter.info.description,
            }
            if adapter.info.aliases:
                entry["aliases"] = list(adapter.info.aliases)
            if adapter.info.profile:
                entry["profile"] = adapter.info.profile
            if adapter.info.requires_approval:
                entry["requires_approval"] = True
            if adapter.info.gateway_only:
                entry["gateway_only"] = True
            result.append(entry)
        return result

    def resolve_agent(self, agent_name: str) -> AgentAdapter:
        key = agent_name.strip().lower()
        if key in self._adapters:
            return self._adapters[key]
        for name, adapter in self._adapters.items():
            if name.lower() == key:
                return adapter
        for adapter in self._adapters.values():
            if any(alias.lower() == key for alias in adapter.info.aliases):
                return adapter

        remote_agy_name = next(
            (name for name, a in self._adapters.items() if a.info.kind == "remote_agy"),
            "agy_workstation",
        )
        remote_hermes_name = next(
            (
                name
                for name, a in self._adapters.items()
                if a.info.kind == "remote_hermes" and not a.info.profile
            ),
            next(
                (name for name, a in self._adapters.items() if a.info.kind == "remote_hermes"),
                "remote_hermes",
            ),
        )
        aliases = {
            "default": "hermes",
            "local_hermes": "hermes",
            "hermes_local": "hermes",
            "doer": "hermes_doer",
            "worker": "hermes_worker",
            "antigravity": "agy",
            "aggy": "agy",
            "local_agy": "agy",
            "agy_local": "agy",
            "laptop_agy": "agy",
            "agy_laptop": "agy",
            "remote_agy": remote_agy_name,
            "workstation_agy": remote_agy_name,
            "agy_remote": remote_agy_name,
            "remote_hermes": remote_hermes_name,
        }
        mapped = aliases.get(key)
        if mapped and mapped in self._adapters:
            return self._adapters[mapped]
        available = ", ".join(self._adapters.keys())
        raise KeyError(f"Unknown agent '{agent_name}'. Available agents: {available}")

    def resolve_effective_session(self, agent_name: str) -> tuple[str, str | None]:
        """Return (effective_agent_name, persistent_session_key_or_none) prior to dispatch."""
        adapter = self.resolve_agent(agent_name)
        if adapter.info.name == "hermes" and adapter.is_busy:
            worker = self._adapters.get("hermes_worker")
            if worker and worker.info.available:
                return worker.info.name, None
        session_fn = getattr(adapter, "_effective_session_name", None)
        session_key = session_fn() if callable(session_fn) else None
        return adapter.info.name, session_key

    def dispatch(
        self,
        agent_name: str,
        prompt: str,
        skills: list[str] | None = None,
        workdir: str | None = None,
        conversation_id: str | None = None,
    ) -> JobRecord:
        adapter = self.resolve_agent(agent_name)
        if adapter.info.gateway_only:
            raise RuntimeError(
                f"Agent '{adapter.info.name}' is marked gateway_only; route through the gateway agent instead."
            )
        if not adapter.info.available:
            raise RuntimeError(f"Agent '{adapter.info.name}' is currently unavailable.")

        # Busy-overflow: if primary persistent 'hermes' is currently locked on a long task,
        # route the new request in parallel to 'hermes_worker' so it never stalls in a queue.
        overflowed_from: str | None = None
        if adapter.info.name == "hermes" and adapter.is_busy:
            worker = self._adapters.get("hermes_worker")
            if worker and worker.info.available:
                overflowed_from = "hermes"
                adapter = worker
                logger.info("hermes is busy; auto-overflowing task to parallel hermes_worker")

        job_id = f"job-{uuid.uuid4().hex}"
        clean_skills = tuple(str(s).strip() for s in (skills or []) if str(s).strip())
        record = JobRecord(
            job_id=job_id,
            agent=adapter.info.name,
            prompt=prompt.strip(),
            overflowed_from=overflowed_from,
            skills=clean_skills,
            workdir=workdir.strip() if isinstance(workdir, str) and workdir.strip() else None,
            conversation_id=(
                conversation_id.strip()
                if isinstance(conversation_id, str) and conversation_id.strip()
                else None
            ),
        )
        self._jobs[job_id] = record
        self._trim_history()

        record._task = asyncio.create_task(
            self._execute_job(record, adapter),
            name=f"fleet-{job_id}",
        )
        return record

    def _short_topic(self, prompt: str, max_chars: int = 75) -> str:
        flat = " ".join(prompt.split()).replace('"', "'")
        if len(flat) <= max_chars:
            return flat
        return flat[: max_chars - 3].rsplit(" ", 1)[0].rstrip(" ,;:-") + "..."

    def _pending_jobs_note(self, exclude_job_id: str) -> str:
        others = [
            j
            for j in self._jobs.values()
            if j.status == "running" and j.job_id != exclude_job_id
        ]
        if not others:
            return ""
        items = [f"{j.agent} ({self._short_topic(j.prompt, 45)})" for j in others[:3]]
        return f" [Still running: {'; '.join(items)}]"

    async def _execute_job(self, record: JobRecord, adapter: AgentAdapter) -> None:
        def _on_progress(step: str) -> None:
            record.current_step = step
            record.step_count += 1
            logger.debug("Job %s (%s) progress #%d: %s", record.job_id, record.agent, record.step_count, step)

        topic = self._short_topic(record.prompt)
        try:
            raw = await adapter.run(
                record.prompt,
                on_progress=_on_progress,
                skills=list(record.skills) if record.skills else None,
                workdir=record.workdir,
                conversation_id=record.conversation_id,
            )
            record.raw_output = raw
            record.spoken_summary = summarize_for_speech(raw)
            record.status = "completed"
            record.current_step = "completed"
            record.finished_at = time.time()
            elapsed = round(record.finished_at - record.created_at, 1)
            logger.info(
                "Job %s (%s) completed in %.1fs (%d steps, raw=%d chars, handoff=%d chars)",
                record.job_id,
                record.agent,
                elapsed,
                record.step_count,
                len(raw),
                len(record.spoken_summary),
            )
            pending = self._pending_jobs_note(record.job_id)
            await self._emit_update(
                record,
                f"Update from {record.agent} (answering: \"{topic}\"): {record.spoken_summary}{pending}",
            )
        except asyncio.CancelledError:
            record.status = "cancelled"
            record.current_step = "cancelled"
            record.finished_at = time.time()
            record.spoken_summary = f"Cancelled {record.agent} task."
            logger.info("Job %s (%s) cancelled", record.job_id, record.agent)
            raise
        except asyncio.TimeoutError:
            record.status = "failed"
            record.current_step = "timed out"
            record.finished_at = time.time()
            record.error = "Timed out"
            record.spoken_summary = f"{record.agent} timed out on \"{topic}\"."
            logger.warning("Job %s (%s) timed out", record.job_id, record.agent)
            pending = self._pending_jobs_note(record.job_id)
            await self._emit_update(record, f"{record.spoken_summary}{pending}")
        except Exception as exc:
            record.status = "failed"
            record.current_step = "failed"
            record.finished_at = time.time()
            record.error = str(exc)[:300]
            record.spoken_summary = summarize_for_speech(
                f"{record.agent} hit an error on \"{topic}\": {exc}"
            )
            logger.warning("Job %s (%s) failed: %s", record.job_id, record.agent, type(exc).__name__)
            pending = self._pending_jobs_note(record.job_id)
            await self._emit_update(record, f"{record.spoken_summary}{pending}")

    async def _emit_update(self, record: JobRecord, summary: str) -> None:
        payload = {
            "jsonrpc": "2.0",
            "method": "notifications/fleet_update",
            "params": {
                "job_id": record.job_id,
                "agent": record.agent,
                "status": record.status,
                "summary": summary,
            },
        }
        try:
            await self._on_update(payload)
        except Exception:
            logger.exception("Failed to emit fleet_update for %s", record.job_id)

    def check_status(self, job_id: str | None = None) -> dict:
        if job_id:
            rec = self._jobs.get(job_id.strip())
            if not rec:
                return {"found": False, "message": f"No job found with ID {job_id}."}
            return {"found": True, "job": rec.to_status_dict()}

        recent = list(reversed(self._jobs.values()))[:8]
        running = [j.to_status_dict() for j in recent if j.status == "running"]
        completed = [j.to_status_dict() for j in recent if j.status != "running"]
        return {
            "running_count": len(running),
            "running": running,
            "recent": completed[:5],
        }

    def cancel(self, job_id: str) -> dict:
        rec = self._jobs.get(job_id.strip())
        if not rec:
            return {"cancelled": False, "message": f"No job found with ID {job_id}."}
        if rec.status != "running" or rec._task is None or rec._task.done():
            return {
                "cancelled": False,
                "job_id": rec.job_id,
                "status": rec.status,
                "message": f"Job {rec.job_id} is already {rec.status}.",
            }
        rec._task.cancel()
        return {
            "cancelled": True,
            "job_id": rec.job_id,
            "agent": rec.agent,
            "message": f"Cancellation requested for {rec.agent} task.",
        }

    def active_job_count(self) -> int:
        return sum(1 for j in self._jobs.values() if j.status == "running")

    async def shutdown(self) -> None:
        tasks = [
            j._task for j in self._jobs.values() if j._task is not None and not j._task.done()
        ]
        for task in tasks:
            task.cancel()
        if tasks:
            await asyncio.gather(*tasks, return_exceptions=True)

    def _trim_history(self) -> None:
        while len(self._jobs) > self._max_history:
            oldest_id, oldest = next(iter(self._jobs.items()))
            if oldest.status == "running":
                break
            self._jobs.pop(oldest_id, None)
