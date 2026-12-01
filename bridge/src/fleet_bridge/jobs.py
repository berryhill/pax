from __future__ import annotations

import asyncio
import inspect
import logging
import os
import re
import threading
import time
import uuid
from collections import OrderedDict
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any, Literal

from .adapters import AgentAdapter, create_git_worktree, derive_task_title
from .summarizer import extract_links, format_links_for_tools, summarize_for_speech

if TYPE_CHECKING:
    from .memory import Memory

logger = logging.getLogger(__name__)

JobStatus = Literal["running", "completed", "failed", "cancelled", "interrupted"]
NotificationCallback = Callable[[dict], Awaitable[None]]

_ISSUE_TAG_RE = re.compile(r"\b(?:issue|epic|pr)\s*#?(\d+)\b", re.IGNORECASE)


class WorkdirConflictError(RuntimeError):
    """Raised when an agy session is already running in the same workdir without isolation."""

    def __init__(self, message: str, *, active_sessions: list[dict[str, Any]]) -> None:
        super().__init__(message)
        self.active_sessions = active_sessions


def _extract_tags(prompt: str, workdir: str | None, branch: str | None) -> tuple[str, ...]:
    tags: set[str] = set()
    if workdir:
        base = os.path.basename(workdir.rstrip("/"))
        if base and base not in (".", "~"):
            tags.add(base.lower())
    if branch:
        tags.add(branch.lower())
    base_prompt = (prompt or "").split("Prior conversation context", 1)[0]
    for m in _ISSUE_TAG_RE.finditer(base_prompt):
        tags.add(f"issue-{m.group(1)}")
    return tuple(sorted(tags))


@dataclass
class JobRecord:
    job_id: str
    agent: str
    prompt: str
    handle: str = ""
    title: str = ""
    status: JobStatus = "running"
    created_at: float = field(default_factory=time.time)
    finished_at: float | None = None
    current_step: str = "starting"
    step_count: int = 0
    overflowed_from: str | None = None
    skills: tuple[str, ...] = ()
    workdir: str | None = None
    worktree_path: str | None = None
    branch: str | None = None
    conversation_id: str | None = None
    origin_voice_session: str | None = None
    tags: tuple[str, ...] = ()
    raw_output: str = ""
    spoken_summary: str = ""
    links: list[dict[str, str]] = field(default_factory=list)
    error: str = ""
    delivered: bool = False
    _task: asyncio.Task[None] | None = field(default=None, repr=False)

    def __post_init__(self) -> None:
        if not self.title:
            self.title = derive_task_title(self.prompt, max_chars=72)

    @property
    def effective_dir(self) -> str | None:
        return self.worktree_path or self.workdir

    def to_compact_dict(self) -> dict[str, Any]:
        elapsed = round((self.finished_at or time.time()) - self.created_at, 1)
        data: dict[str, Any] = {
            "handle": self.handle,
            "job_id": self.job_id,
            "agent": self.agent,
            "title": self.title,
            "status": self.status,
            "elapsed_seconds": elapsed,
        }
        if self.status == "running" and self.current_step:
            data["current_step"] = self.current_step
        if self.workdir:
            data["workdir"] = os.path.basename(self.workdir.rstrip("/")) or self.workdir
        if self.branch:
            data["branch"] = self.branch
        if self.conversation_id:
            data["conversation_id"] = self.conversation_id
        return data

    def to_status_dict(self, *, include_output: bool = False) -> dict[str, Any]:
        elapsed = round((self.finished_at or time.time()) - self.created_at, 1)
        data: dict[str, Any] = {
            "job_id": self.job_id,
            "handle": self.handle,
            "agent": self.agent,
            "title": self.title,
            "status": self.status,
            "elapsed_seconds": elapsed,
            "task_preview": self.title,
        }
        if self.workdir:
            data["workdir"] = self.workdir
        if self.worktree_path:
            data["worktree_path"] = self.worktree_path
        if self.branch:
            data["branch"] = self.branch
        if self.conversation_id:
            data["conversation_id"] = self.conversation_id
            data["resumable"] = True
        if self.tags:
            data["tags"] = list(self.tags)
        if self.status == "running":
            data["current_step"] = self.current_step
            if self.step_count > 0:
                data["steps_completed"] = self.step_count
        if self.spoken_summary:
            data["summary"] = self.spoken_summary
        if self.links:
            data["links"] = list(self.links)
        if include_output and self.raw_output:
            data["raw_output"] = self.raw_output[:8000]
        if self.error:
            data["error"] = self.error
        if self.status in ("completed", "failed", "interrupted") and self.delivered:
            data["already_delivered"] = True
        return data


def _db_row_to_status_dict(row: dict[str, Any]) -> dict[str, Any]:
    created = float(row.get("created") or 0.0)
    finished = row.get("finished")
    elapsed = round(((float(finished) if finished is not None else time.time()) - created), 1) if created else 0.0
    data: dict[str, Any] = {
        "job_id": row["job_id"],
        "handle": row["handle"],
        "agent": row["agent"],
        "title": row["title"],
        "status": row["status"],
        "elapsed_seconds": max(0.0, elapsed),
        "task_preview": row["title"],
        "created_at": created,
        "updated_at": float(row.get("updated") or created),
    }
    if row.get("workdir"):
        data["workdir"] = row["workdir"]
    if row.get("worktree_path"):
        data["worktree_path"] = row["worktree_path"]
    if row.get("branch"):
        data["branch"] = row["branch"]
    if row.get("conversation_id"):
        data["conversation_id"] = row["conversation_id"]
        data["resumable"] = True
    if row.get("tags"):
        data["tags"] = list(row["tags"])
    if row.get("status") == "running" and row.get("current_step"):
        data["current_step"] = row["current_step"]
    if row.get("summary"):
        data["summary"] = row["summary"]
    if row.get("links"):
        data["links"] = list(row["links"])
    if row.get("error"):
        data["error"] = row["error"]
    if row.get("delivered") is None and row.get("status") in ("completed", "failed", "interrupted"):
        data["undelivered"] = True
    elif row.get("delivered") is not None and row.get("status") in ("completed", "failed", "interrupted"):
        data["already_delivered"] = True
    return data


def _normalize_handle_ref(ref: str) -> str:
    raw = (ref or "").strip().upper()
    if raw.startswith("#") and raw[1:].isdigit():
        return f"S{raw[1:]}"
    if raw.isdigit():
        return f"S{raw}"
    return raw


class JobManager:
    def __init__(
        self,
        adapters: dict[str, AgentAdapter],
        on_update: NotificationCallback,
        max_history: int = 50,
        *,
        memory: Memory | None = None,
        namespace: str = "default",
        ephemeral: bool = False,
    ) -> None:
        self._adapters = adapters
        self._on_update = on_update
        self._max_history = max_history
        self._memory = memory
        self._namespace = namespace
        self._ephemeral = ephemeral
        self._jobs: OrderedDict[str, JobRecord] = OrderedDict()
        self._handle_lock = threading.Lock()
        self._local_handle_seq = 0
        if self._memory is not None and not self._ephemeral:
            interrupted = self._memory.mark_interrupted_running(self._namespace)
            if interrupted:
                logger.info("Marked %d pre-restart running session(s) as interrupted", interrupted)

    def _allocate_handle(self) -> str:
        with self._handle_lock:
            db_num = 0
            if self._memory is not None and not self._ephemeral and self._memory.settings(self._namespace)[0]:
                candidate = self._memory.next_session_handle(self._namespace)
                if candidate.upper().startswith("S") and candidate[1:].isdigit():
                    db_num = int(candidate[1:])
            existing_nums = [
                int(j.handle[1:])
                for j in self._jobs.values()
                if j.handle.upper().startswith("S") and j.handle[1:].isdigit()
            ]
            next_num = max(db_num, self._local_handle_seq + 1, max(existing_nums, default=0) + 1)
            self._local_handle_seq = next_num
            return f"S{next_num}"

    def _persist_new(self, record: JobRecord) -> None:
        if self._memory is None or self._ephemeral:
            return
        self._memory.upsert_session(
            self._namespace,
            job_id=record.job_id,
            handle=record.handle,
            agent=record.agent,
            title=record.title,
            prompt=record.prompt,
            status=record.status,
            workdir=record.workdir,
            worktree_path=record.worktree_path,
            branch=record.branch,
            conversation_id=record.conversation_id,
            origin_voice_session=record.origin_voice_session,
            current_step=record.current_step,
            summary=record.spoken_summary,
            error=record.error,
            tags=record.tags,
            links=record.links,
            created=record.created_at,
            updated=record.created_at,
            finished=record.finished_at,
        )

    def _persist_update(self, record: JobRecord, **fields: Any) -> None:
        if self._memory is None or self._ephemeral:
            return
        self._memory.update_session(self._namespace, record.job_id, **fields)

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
            "adji": "agy",
            "aji": "agy",
            "edgy": "agy",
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

    def resolve_session_ref(self, ref: str) -> tuple[JobRecord | None, dict[str, Any] | None]:
        """Resolve a handle (S4 / #4), job_id, conversation_id, or unique prefix.

        Returns (live_record_or_none, durable_row_or_none).
        """
        raw = (ref or "").strip()
        if not raw:
            return None, None
        norm_handle = _normalize_handle_ref(raw)

        live: JobRecord | None = None
        if raw in self._jobs:
            live = self._jobs[raw]
        else:
            for rec in reversed(self._jobs.values()):
                if rec.handle.upper() == norm_handle or (
                    rec.conversation_id and rec.conversation_id == raw
                ):
                    live = rec
                    break
            if live is None and len(raw) >= 6:
                matches = [
                    rec
                    for rec in self._jobs.values()
                    if rec.job_id.startswith(raw)
                    or (rec.conversation_id and rec.conversation_id.startswith(raw))
                ]
                if len(matches) == 1:
                    live = matches[0]

        durable: dict[str, Any] | None = None
        if self._memory is not None and not self._ephemeral:
            durable = self._memory.get_session(self._namespace, live.job_id if live else raw)
            if live is None and durable is not None and durable["job_id"] in self._jobs:
                live = self._jobs[durable["job_id"]]
        return live, durable

    def active_sessions_snapshot(self, exclude_job_id: str | None = None) -> list[dict[str, Any]]:
        return [
            j.to_compact_dict()
            for j in self._jobs.values()
            if j.status == "running" and j.job_id != exclude_job_id
        ]

    def _resolve_adapter_workdir(self, adapter: AgentAdapter, workdir: str | None) -> str | None:
        resolver = getattr(adapter, "resolve_workdir", None)
        if callable(resolver):
            try:
                return resolver(workdir)
            except Exception:
                return workdir
        return workdir

    def _find_workdir_conflicts(self, adapter_name: str, target_dir: str | None) -> list[dict[str, Any]]:
        if not target_dir:
            return []
        norm_target = os.path.realpath(target_dir) if os.path.exists(target_dir) else target_dir.rstrip("/")
        conflicts: list[dict[str, Any]] = []
        for job in self._jobs.values():
            if job.status != "running" or job.agent != adapter_name:
                continue
            job_dir = job.effective_dir
            if not job_dir:
                continue
            norm_job = os.path.realpath(job_dir) if os.path.exists(job_dir) else job_dir.rstrip("/")
            if norm_job == norm_target:
                conflicts.append(job.to_compact_dict())
        return conflicts

    async def dispatch_async(
        self,
        agent_name: str | None,
        prompt: str,
        *,
        skills: list[str] | None = None,
        workdir: str | None = None,
        conversation_id: str | None = None,
        session_ref: str | None = None,
        title: str | None = None,
        worktree: bool = False,
        allow_concurrent: bool = False,
        origin_voice_session: str | None = None,
    ) -> JobRecord:
        resumed_branch: str | None = None
        resumed_worktree: str | None = None
        resumed_title: str | None = None

        # Resolve prior session when continuing/resuming by handle (e.g. session="S4")
        if session_ref and session_ref.strip():
            live_prev, db_prev = self.resolve_session_ref(session_ref)
            if live_prev is None and db_prev is None:
                raise KeyError(f"Unknown session '{session_ref}'. Call list_sessions to see available handles.")
            prev_status = live_prev.status if live_prev else str(db_prev.get("status", ""))
            prev_handle = live_prev.handle if live_prev else str(db_prev.get("handle", session_ref))
            if prev_status == "running":
                raise RuntimeError(
                    f"Session {prev_handle} is still running right now. Wait for it to finish or cancel it first."
                )
            prev_agent = live_prev.agent if live_prev else str(db_prev.get("agent", ""))
            prev_conv = live_prev.conversation_id if live_prev else db_prev.get("conversation_id")
            prev_wt = live_prev.worktree_path if live_prev else db_prev.get("worktree_path")
            prev_wd = live_prev.workdir if live_prev else db_prev.get("workdir")
            prev_branch = live_prev.branch if live_prev else db_prev.get("branch")
            prev_title = live_prev.title if live_prev else db_prev.get("title")

            if not agent_name:
                agent_name = prev_agent
            if not conversation_id and prev_conv:
                conversation_id = str(prev_conv)
            if prev_wt and os.path.isdir(str(prev_wt)):
                resumed_worktree = str(prev_wt)
                if not workdir:
                    workdir = str(prev_wd or prev_wt)
            elif not workdir and prev_wd:
                workdir = str(prev_wd)
            if prev_branch:
                resumed_branch = str(prev_branch)
            if prev_title:
                resumed_title = str(prev_title)

        resolved_agent_name = (agent_name or "hermes").strip()
        adapter = self.resolve_agent(resolved_agent_name)
        if adapter.info.gateway_only:
            raise RuntimeError(
                f"Agent '{adapter.info.name}' is marked gateway_only; route through the gateway agent instead."
            )
        if not adapter.info.available:
            raise RuntimeError(f"Agent '{adapter.info.name}' is currently unavailable.")

        # Reject duplicate concurrent run on the exact same backend conversation_id
        clean_conv = conversation_id.strip() if isinstance(conversation_id, str) and conversation_id.strip() else None
        if clean_conv:
            for existing in self._jobs.values():
                if existing.status == "running" and existing.conversation_id == clean_conv:
                    raise RuntimeError(
                        f"Session {existing.handle} is already actively running on that conversation."
                    )

        # Busy-overflow for primary persistent 'hermes'
        overflowed_from: str | None = None
        if adapter.info.name == "hermes" and adapter.is_busy:
            worker = self._adapters.get("hermes_worker")
            if worker and worker.info.available:
                overflowed_from = "hermes"
                adapter = worker
                logger.info("hermes is busy; auto-overflowing task to parallel hermes_worker")

        clean_prompt = prompt.strip()
        clean_title = (
            title.strip()[:120]
            if isinstance(title, str) and title.strip()
            else (resumed_title or derive_task_title(clean_prompt, max_chars=72))
        )
        requested_workdir = workdir.strip() if isinstance(workdir, str) and workdir.strip() else None
        resolved_workdir = self._resolve_adapter_workdir(adapter, requested_workdir)

        worktree_path = resumed_worktree
        branch = resumed_branch
        will_create_worktree = bool(
            worktree and adapter.info.kind == "agy" and not worktree_path and resolved_workdir
        )

        # Per-workdir collision guard for agy / remote_agy when not isolated into a separate new worktree
        if (
            adapter.info.kind in ("agy", "remote_agy")
            and not allow_concurrent
            and not will_create_worktree
        ):
            effective_run_dir = worktree_path or resolved_workdir
            if effective_run_dir:
                conflicts = self._find_workdir_conflicts(adapter.info.name, effective_run_dir)
                if conflicts:
                    handles = ", ".join(f"{c['handle']} ({c['title']})" for c in conflicts)
                    raise WorkdirConflictError(
                        f"{adapter.info.name} already has an active session in this directory: {handles}. "
                        "Pass worktree=true to run in an isolated git worktree, allow_concurrent=true for a "
                        "read-only check, or cancel the existing session first.",
                        active_sessions=conflicts,
                    )

        handle = self._allocate_handle()

        # Optional isolated git worktree creation for local agy coding tasks
        if will_create_worktree:
            worktree_path, branch = await create_git_worktree(resolved_workdir, handle, clean_title)

        return self._create_and_start_job(
            adapter=adapter,
            handle=handle,
            prompt=clean_prompt,
            title=clean_title,
            overflowed_from=overflowed_from,
            skills=skills,
            workdir=resolved_workdir or requested_workdir,
            worktree_path=worktree_path,
            branch=branch,
            conversation_id=clean_conv,
            origin_voice_session=origin_voice_session,
        )

    def dispatch(
        self,
        agent_name: str,
        prompt: str,
        skills: list[str] | None = None,
        workdir: str | None = None,
        conversation_id: str | None = None,
        *,
        title: str | None = None,
        allow_concurrent: bool = False,
        origin_voice_session: str | None = None,
    ) -> JobRecord:
        adapter = self.resolve_agent(agent_name)
        if adapter.info.gateway_only:
            raise RuntimeError(
                f"Agent '{adapter.info.name}' is marked gateway_only; route through the gateway agent instead."
            )
        if not adapter.info.available:
            raise RuntimeError(f"Agent '{adapter.info.name}' is currently unavailable.")

        overflowed_from: str | None = None
        if adapter.info.name == "hermes" and adapter.is_busy:
            worker = self._adapters.get("hermes_worker")
            if worker and worker.info.available:
                overflowed_from = "hermes"
                adapter = worker
                logger.info("hermes is busy; auto-overflowing task to parallel hermes_worker")

        clean_prompt = prompt.strip()
        clean_title = (
            title.strip()[:120]
            if isinstance(title, str) and title.strip()
            else derive_task_title(clean_prompt, max_chars=72)
        )
        requested_workdir = workdir.strip() if isinstance(workdir, str) and workdir.strip() else None
        resolved_workdir = self._resolve_adapter_workdir(adapter, requested_workdir)

        if adapter.info.kind in ("agy", "remote_agy") and not allow_concurrent and resolved_workdir:
            conflicts = self._find_workdir_conflicts(adapter.info.name, resolved_workdir)
            if conflicts:
                handles = ", ".join(f"{c['handle']} ({c['title']})" for c in conflicts)
                raise WorkdirConflictError(
                    f"{adapter.info.name} already has an active session in this directory: {handles}. "
                    "Pass worktree=true for an isolated git worktree, allow_concurrent=true for a "
                    "read-only check, or cancel the existing session first.",
                    active_sessions=conflicts,
                )

        handle = self._allocate_handle()
        clean_conv = conversation_id.strip() if isinstance(conversation_id, str) and conversation_id.strip() else None
        return self._create_and_start_job(
            adapter=adapter,
            handle=handle,
            prompt=clean_prompt,
            title=clean_title,
            overflowed_from=overflowed_from,
            skills=skills,
            workdir=resolved_workdir or requested_workdir,
            worktree_path=None,
            branch=None,
            conversation_id=clean_conv,
            origin_voice_session=origin_voice_session,
        )

    def _create_and_start_job(
        self,
        *,
        adapter: AgentAdapter,
        handle: str,
        prompt: str,
        title: str,
        overflowed_from: str | None,
        skills: list[str] | None,
        workdir: str | None,
        worktree_path: str | None,
        branch: str | None,
        conversation_id: str | None,
        origin_voice_session: str | None,
    ) -> JobRecord:
        job_id = f"job-{uuid.uuid4().hex}"
        clean_skills = tuple(str(s).strip() for s in (skills or []) if str(s).strip())
        tags = _extract_tags(prompt, workdir, branch)
        record = JobRecord(
            job_id=job_id,
            handle=handle,
            agent=adapter.info.name,
            prompt=prompt,
            title=title,
            overflowed_from=overflowed_from,
            skills=clean_skills,
            workdir=workdir,
            worktree_path=worktree_path,
            branch=branch,
            conversation_id=conversation_id,
            origin_voice_session=origin_voice_session,
            tags=tags,
        )
        self._jobs[job_id] = record
        self._trim_history()
        self._persist_new(record)

        record._task = asyncio.create_task(
            self._execute_job(record, adapter),
            name=f"fleet-{record.handle}-{job_id}",
        )
        return record

    def _short_topic(self, prompt: str, max_chars: int = 75) -> str:
        return derive_task_title(prompt, max_chars=max_chars).replace('"', "'")

    def _pending_jobs_note(self, exclude_job_id: str) -> str:
        others = [
            j
            for j in self._jobs.values()
            if j.status == "running" and j.job_id != exclude_job_id
        ]
        if not others:
            return ""
        items = [f"{j.handle} {j.agent} ({self._short_topic(j.title, 45)})" for j in others[:4]]
        return f" [Still running: {'; '.join(items)}]"

    async def _execute_job(self, record: JobRecord, adapter: AgentAdapter) -> None:
        def _on_progress(step: str) -> None:
            record.current_step = step
            record.step_count += 1
            if record.step_count <= 3 or record.step_count % 5 == 0:
                self._persist_update(record, current_step=step)
            logger.debug("Job %s (%s/%s) progress #%d: %s", record.job_id, record.handle, record.agent, record.step_count, step)

        def _on_conversation_id(conv_id: str) -> None:
            if conv_id and conv_id != record.conversation_id:
                record.conversation_id = conv_id
                self._persist_update(record, conversation_id=conv_id)
                logger.info("Session %s (%s) bound conversation_id=%s", record.handle, record.agent, conv_id)

        topic = self._short_topic(record.title)
        run_kwargs: dict[str, Any] = {
            "on_progress": _on_progress,
            "skills": list(record.skills) if record.skills else None,
            "workdir": record.effective_dir,
            "conversation_id": record.conversation_id,
        }
        try:
            sig = inspect.signature(adapter.run)
            if "on_conversation_id" in sig.parameters or any(
                p.kind == inspect.Parameter.VAR_KEYWORD for p in sig.parameters.values()
            ):
                run_kwargs["on_conversation_id"] = _on_conversation_id
        except (TypeError, ValueError):
            pass

        try:
            raw = await adapter.run(record.prompt, **run_kwargs)
            record.raw_output = raw
            record.links = extract_links(raw)
            record.spoken_summary = summarize_for_speech(raw)
            record.status = "completed"
            record.current_step = "completed"
            record.finished_at = time.time()
            elapsed = round(record.finished_at - record.created_at, 1)
            logger.info(
                "Job %s (%s/%s) completed in %.1fs (%d steps, raw=%d chars, handoff=%d chars, links=%d, conv=%s)",
                record.job_id,
                record.handle,
                record.agent,
                elapsed,
                record.step_count,
                len(raw),
                len(record.spoken_summary),
                len(record.links),
                record.conversation_id or "none",
            )
            pending = self._pending_jobs_note(record.job_id)
            branch_note = f" [branch {record.branch}]" if record.branch else ""
            links_note = format_links_for_tools(record.links)
            links_suffix = f" {links_note}" if links_note else ""
            full_summary = f"Update from {record.agent} ({record.handle}{branch_note}, answering: \"{topic}\"): {record.spoken_summary}{links_suffix}{pending}"
            self._persist_update(
                record,
                status="completed",
                current_step="completed",
                summary=record.spoken_summary,
                links=record.links,
                finished=record.finished_at,
                conversation_id=record.conversation_id,
            )
            await self._emit_update(record, full_summary)
        except asyncio.CancelledError:
            record.status = "cancelled"
            record.current_step = "cancelled"
            record.finished_at = time.time()
            record.spoken_summary = f"Cancelled {record.handle} ({record.agent}): {record.title}."
            self._persist_update(
                record,
                status="cancelled",
                current_step="cancelled",
                summary=record.spoken_summary,
                finished=record.finished_at,
                delivered=record.finished_at,
            )
            logger.info("Job %s (%s/%s) cancelled", record.job_id, record.handle, record.agent)
            raise
        except asyncio.TimeoutError:
            record.status = "failed"
            record.current_step = "timed out"
            record.finished_at = time.time()
            record.error = "Timed out"
            resume_hint = f" You can resume {record.handle} to continue where it left off." if record.conversation_id else ""
            record.spoken_summary = f"{record.agent} ({record.handle}) timed out on \"{topic}\".{resume_hint}"
            logger.warning("Job %s (%s/%s) timed out", record.job_id, record.handle, record.agent)
            pending = self._pending_jobs_note(record.job_id)
            self._persist_update(
                record,
                status="failed",
                current_step="timed out",
                error=record.error,
                summary=record.spoken_summary,
                finished=record.finished_at,
                conversation_id=record.conversation_id,
            )
            await self._emit_update(record, f"{record.spoken_summary}{pending}")
        except Exception as exc:
            record.status = "failed"
            record.current_step = "failed"
            record.finished_at = time.time()
            record.error = str(exc)[:300]
            resume_hint = f" Session {record.handle} can still be resumed." if record.conversation_id else ""
            record.spoken_summary = summarize_for_speech(
                f"{record.agent} ({record.handle}) hit an error on \"{topic}\": {exc}.{resume_hint}"
            )
            logger.warning("Job %s (%s/%s) failed: %s", record.job_id, record.handle, record.agent, type(exc).__name__)
            pending = self._pending_jobs_note(record.job_id)
            self._persist_update(
                record,
                status="failed",
                current_step="failed",
                error=record.error,
                summary=record.spoken_summary,
                finished=record.finished_at,
                conversation_id=record.conversation_id,
            )
            await self._emit_update(record, f"{record.spoken_summary}{pending}")

    async def _emit_update(self, record: JobRecord, summary: str) -> None:
        active_remaining = self.active_sessions_snapshot(exclude_job_id=record.job_id)
        params: dict[str, Any] = {
            "job_id": record.job_id,
            "handle": record.handle,
            "agent": record.agent,
            "title": record.title,
            "status": record.status,
            "summary": summary,
            "active_sessions": active_remaining,
        }
        if record.conversation_id:
            params["conversation_id"] = record.conversation_id
        if record.branch:
            params["branch"] = record.branch
        if record.workdir:
            params["workdir"] = record.workdir
        if record.links:
            params["links"] = list(record.links)
        payload = {
            "jsonrpc": "2.0",
            "method": "notifications/fleet_update",
            "params": params,
        }
        try:
            await self._on_update(payload)
        except Exception:
            logger.exception("Failed to emit fleet_update for %s", record.job_id)

    def check_status(
        self,
        job_id: str | None = None,
        *,
        session: str | None = None,
        include_raw: bool = False,
    ) -> dict[str, Any]:
        ref = (session or job_id or "").strip()
        if ref:
            live, durable = self.resolve_session_ref(ref)
            if live is not None:
                return {
                    "found": True,
                    "job": live.to_status_dict(include_output=include_raw),
                    "active_sessions": self.active_sessions_snapshot(),
                }
            if durable is not None:
                return {
                    "found": True,
                    "job": _db_row_to_status_dict(durable),
                    "active_sessions": self.active_sessions_snapshot(),
                }
            return {
                "found": False,
                "message": f"No session found matching '{ref}'.",
                "active_sessions": self.active_sessions_snapshot(),
            }

        running = [j.to_status_dict() for j in reversed(self._jobs.values()) if j.status == "running"]
        running_ids = {j["job_id"] for j in running}

        recent_map: OrderedDict[str, dict[str, Any]] = OrderedDict()
        for j in reversed(self._jobs.values()):
            if j.status != "running":
                recent_map[j.job_id] = j.to_status_dict()

        undelivered: list[dict[str, Any]] = []
        if self._memory is not None and not self._ephemeral:
            for row in self._memory.list_sessions(self._namespace, limit=12):
                jid = row["job_id"]
                if jid in running_ids:
                    continue
                if jid not in recent_map:
                    recent_map[jid] = _db_row_to_status_dict(row)
                if row.get("delivered") is None and row.get("status") in ("completed", "failed", "interrupted"):
                    undelivered.append(_db_row_to_status_dict(row))

        return {
            "running_count": len(running),
            "running": running,
            "undelivered": undelivered[:5],
            "recent": list(recent_map.values())[:8],
        }

    def list_sessions(
        self,
        *,
        status: str | None = None,
        agent: str | None = None,
        workdir: str | None = None,
        query: str = "",
        limit: int = 15,
    ) -> list[dict[str, Any]]:
        norm_agent: str | None = None
        if agent and agent.strip():
            try:
                norm_agent = self.resolve_agent(agent).info.name
            except KeyError:
                norm_agent = agent.strip()

        by_id: OrderedDict[str, dict[str, Any]] = OrderedDict()
        # Live running jobs first (most authoritative)
        for j in reversed(self._jobs.values()):
            if j.status == "running":
                by_id[j.job_id] = j.to_status_dict()

        # Merge durable SQLite sessions
        if self._memory is not None and not self._ephemeral:
            rows = self._memory.list_sessions(
                self._namespace,
                status=status,
                agent=norm_agent,
                workdir=workdir,
                query=query,
                limit=max(limit, 25),
            )
            for row in rows:
                if row["job_id"] not in by_id:
                    by_id[row["job_id"]] = _db_row_to_status_dict(row)

        # Merge any ephemeral/in-memory non-running jobs
        for j in reversed(self._jobs.values()):
            if j.job_id not in by_id:
                by_id[j.job_id] = j.to_status_dict()

        # Apply filters uniformly across merged results
        st_filter = (status or "all").strip().lower()
        q_lower = (query or "").strip().lower()
        wd_lower = (workdir or "").strip().lower()
        filtered: list[dict[str, Any]] = []
        for item in by_id.values():
            item_st = str(item.get("status", "")).lower()
            if st_filter not in ("", "all", "any"):
                if st_filter == "active":
                    if item_st != "running":
                        continue
                elif st_filter == "undelivered":
                    if not item.get("undelivered"):
                        continue
                elif item_st != st_filter:
                    continue
            if norm_agent and str(item.get("agent", "")).lower() != norm_agent.lower():
                continue
            if wd_lower and wd_lower not in str(item.get("workdir") or "").lower():
                continue
            if q_lower:
                hay = " ".join(
                    [
                        str(item.get("handle") or ""),
                        str(item.get("title") or ""),
                        str(item.get("summary") or ""),
                        str(item.get("branch") or ""),
                        " ".join(item.get("tags") or []),
                    ]
                ).lower()
                if q_lower not in hay:
                    continue
            filtered.append(item)

        filtered.sort(
            key=lambda x: (0 if x.get("status") == "running" else 1, -float(x.get("updated_at") or 0.0))
        )
        return filtered[: max(1, min(50, limit))]

    def cancel(
        self,
        job_id: str | None = None,
        *,
        session: str | None = None,
        agent: str | None = None,
        cancel_all: bool = False,
    ) -> dict[str, Any]:
        if cancel_all:
            running = [
                j
                for j in self._jobs.values()
                if j.status == "running" and j._task is not None and not j._task.done()
            ]
            if not running:
                return {
                    "cancelled": False,
                    "cancelled_sessions": [],
                    "still_running": [],
                    "message": "No running sessions to cancel.",
                }
            cancelled_items: list[dict[str, Any]] = []
            now = time.time()
            for rec in running:
                rec.status = "cancelled"
                rec.current_step = "cancelled"
                rec.finished_at = now
                rec.spoken_summary = f"Cancelled {rec.handle} ({rec.agent}): {rec.title}."
                self._persist_update(
                    rec,
                    status="cancelled",
                    current_step="cancelled",
                    summary=rec.spoken_summary,
                    finished=now,
                    delivered=now,
                )
                assert rec._task is not None
                rec._task.cancel()
                cancelled_items.append(rec.to_compact_dict())
            return {
                "cancelled": True,
                "cancelled_count": len(cancelled_items),
                "cancelled_sessions": cancelled_items,
                "still_running": self.active_sessions_snapshot(),
                "message": f"Cancellation requested for {len(cancelled_items)} running session(s).",
            }

        ref = (session or job_id or "").strip()
        if ref:
            rec, durable = self.resolve_session_ref(ref)
            if rec is None:
                if durable is not None:
                    return {
                        "cancelled": False,
                        "handle": durable["handle"],
                        "job_id": durable["job_id"],
                        "status": durable["status"],
                        "still_running": self.active_sessions_snapshot(),
                        "message": f"Session {durable['handle']} ({durable['title']}) is already {durable['status']}.",
                    }
                return {
                    "cancelled": False,
                    "still_running": self.active_sessions_snapshot(),
                    "message": f"No session found matching '{ref}'.",
                }
            if rec.status != "running" or rec._task is None or rec._task.done():
                return {
                    "cancelled": False,
                    "handle": rec.handle,
                    "job_id": rec.job_id,
                    "status": rec.status,
                    "cancelled_title": rec.title,
                    "still_running": self.active_sessions_snapshot(),
                    "message": f"Session {rec.handle} ({rec.title}) is already {rec.status}.",
                }
            now = time.time()
            rec.status = "cancelled"
            rec.current_step = "cancelled"
            rec.finished_at = now
            rec.spoken_summary = f"Cancelled {rec.handle} ({rec.agent}): {rec.title}."
            self._persist_update(
                rec,
                status="cancelled",
                current_step="cancelled",
                summary=rec.spoken_summary,
                finished=now,
                delivered=now,
            )
            rec._task.cancel()
            remaining = self.active_sessions_snapshot(exclude_job_id=rec.job_id)
            return {
                "cancelled": True,
                "handle": rec.handle,
                "job_id": rec.job_id,
                "agent": rec.agent,
                "cancelled_title": rec.title,
                "cancelled_task": rec.prompt[:120],
                "still_running": remaining,
                "message": (
                    f"Cancelled {rec.handle} ({rec.agent}: {rec.title}). "
                    + (
                        f"Still running: {', '.join(r['handle'] + ' (' + r['title'] + ')' for r in remaining)}."
                        if remaining
                        else "No other sessions are running."
                    )
                ),
            }

        if agent and agent.strip():
            try:
                target_agent = self.resolve_agent(agent).info.name
            except KeyError as exc:
                return {
                    "cancelled": False,
                    "still_running": self.active_sessions_snapshot(),
                    "message": str(exc),
                }
            matching = [
                j
                for j in self._jobs.values()
                if j.status == "running"
                and j.agent == target_agent
                and j._task is not None
                and not j._task.done()
            ]
            if not matching:
                return {
                    "cancelled": False,
                    "still_running": self.active_sessions_snapshot(),
                    "message": f"No running sessions for {target_agent}.",
                }
            if len(matching) == 1:
                return self.cancel(matching[0].job_id)
            return {
                "cancelled": False,
                "ambiguous": True,
                "matching_running": [j.to_compact_dict() for j in matching],
                "still_running": self.active_sessions_snapshot(),
                "message": (
                    f"Multiple running sessions for {target_agent}: "
                    + "; ".join(f"{j.handle} ({j.title})" for j in matching)
                    + ". Specify session='<handle>' to cancel one, or all=true to cancel all."
                ),
            }

        running_all = self.active_sessions_snapshot()
        return {
            "cancelled": False,
            "still_running": running_all,
            "message": "Specify session (e.g. 'S2'), job_id, agent, or all=true to cancel.",
        }

    def mark_delivered(self, job_id: str) -> None:
        rec = self._jobs.get(job_id)
        if rec is not None:
            rec.delivered = True

    def refresh_adapters(self, adapters: dict[str, AgentAdapter]) -> None:
        """Hot-swap adapter instances without disturbing running jobs.

        Preserves existing `_session_lock` instances for matching adapter names so
        in-flight serialized jobs keep accurate `is_busy` and overflow behavior.
        """
        updated: dict[str, AgentAdapter] = {}
        for name, new_adapter in adapters.items():
            old_adapter = self._adapters.get(name)
            if old_adapter is not None:
                old_lock = getattr(old_adapter, "_session_lock", None)
                new_lock = getattr(new_adapter, "_session_lock", None)
                if old_lock is not None and new_lock is not None:
                    setattr(new_adapter, "_session_lock", old_lock)
            updated[name] = new_adapter
        self._adapters = updated

    def set_max_history(self, max_history: int) -> None:
        self._max_history = max(1, int(max_history))
        self._trim_history()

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
