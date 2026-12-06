from __future__ import annotations

import asyncio
import inspect
import json
import logging
import time
import uuid
from collections.abc import AsyncIterator, Awaitable, Callable
from dataclasses import dataclass
from typing import Any

from .adapters import AgentAdapter
from .config import BridgeConfig
from .jobs import JobManager
from .memory import Memory
from .summarizer import summarize_for_speech

logger = logging.getLogger(__name__)

MAX_MESSAGE_CHARS = 32_000
MAX_CONTEXT_CHARS = 16_000
MAX_HISTORY_TURNS = 16
MAX_HISTORY_TURN_CHARS = 1_200
MAX_TIMEOUT_SEC = 600.0
MIN_TIMEOUT_SEC = 0.05
DEFAULT_DELTA_CHUNK_CHARS = 240

DEFAULT_CHAT_PRIORITY: tuple[str, ...] = ("hermes", "agy")


class ChatValidationError(ValueError):
    """Raised when a /api/v1/chat/stream request payload is invalid."""


class ChatRuntimeUnavailableError(RuntimeError):
    """Raised when no requested or default local runtime is available."""


@dataclass(frozen=True)
class ChatHistoryTurn:
    role: str
    text: str


@dataclass(frozen=True)
class ChatStreamRequest:
    message: str
    agent: str | None = None
    thread_id: str = ""
    conversation_id: str | None = None
    context: str = ""
    history: tuple[ChatHistoryTurn, ...] = ()
    skills: tuple[str, ...] | None = None
    workdir: str | None = None
    timeout_sec: float | None = None
    source: str | None = None
    attachments: tuple[str, ...] = ()


def parse_chat_stream_payload(body: Any) -> ChatStreamRequest:
    if not isinstance(body, dict):
        raise ChatValidationError("Payload must be a JSON object")

    raw_attachments = body.get("attachments")
    attachment_ids: list[str] = []
    if raw_attachments is not None:
        if not isinstance(raw_attachments, list):
            raise ChatValidationError("'attachments' must be a list")
        for item in raw_attachments:
            if isinstance(item, str) and item.strip():
                attachment_ids.append(item.strip())
            elif isinstance(item, dict):
                att_id = str(item.get("id") or item.get("attachment_id") or "").strip()
                if att_id:
                    attachment_ids.append(att_id)

    raw_message = body.get("message")
    if isinstance(raw_message, str) and raw_message.strip():
        message = raw_message.strip()
    elif attachment_ids:
        message = "Please inspect the attached file(s)."
    else:
        raise ChatValidationError("'message' must be a non-empty string")
    if len(message) > MAX_MESSAGE_CHARS:
        message = message[:MAX_MESSAGE_CHARS]

    raw_agent = body.get("agent")
    agent: str | None = None
    if raw_agent is not None:
        if not isinstance(raw_agent, str):
            raise ChatValidationError("'agent' must be a string")
        cleaned_agent = raw_agent.strip()
        agent = cleaned_agent or None

    raw_thread = body.get("thread_id") or body.get("session_id")
    thread_id = ""
    if raw_thread is not None:
        if not isinstance(raw_thread, str):
            raise ChatValidationError("'thread_id' must be a string")
        thread_id = raw_thread.strip()[:120]
    if not thread_id:
        thread_id = f"chat-{uuid.uuid4().hex[:12]}"

    raw_conv = body.get("conversation_id")
    conversation_id: str | None = None
    if raw_conv is not None:
        if not isinstance(raw_conv, str):
            raise ChatValidationError("'conversation_id' must be a string")
        conversation_id = raw_conv.strip()[:120] or None

    raw_context = body.get("context")
    context = ""
    if raw_context is not None:
        if not isinstance(raw_context, str):
            raise ChatValidationError("'context' must be a string")
        context = raw_context.strip()[:MAX_CONTEXT_CHARS]

    raw_history = body.get("history")
    history_turns: list[ChatHistoryTurn] = []
    if raw_history is not None:
        if not isinstance(raw_history, list):
            raise ChatValidationError("'history' must be a list")
        for item in raw_history[-MAX_HISTORY_TURNS:]:
            if not isinstance(item, dict):
                continue
            text = str(item.get("text") or item.get("content") or "").strip()
            if not text:
                continue
            raw_role = str(item.get("role") or "user").strip().lower()
            role = "assistant" if raw_role in ("assistant", "model", "pax") else "user"
            history_turns.append(ChatHistoryTurn(role=role, text=text[:MAX_HISTORY_TURN_CHARS]))

    raw_skills = body.get("skills")
    skills: tuple[str, ...] | None = None
    if raw_skills is not None:
        if not isinstance(raw_skills, list):
            raise ChatValidationError("'skills' must be a list of strings")
        parsed_skills = tuple(str(s).strip() for s in raw_skills if str(s).strip())
        skills = parsed_skills or None

    raw_workdir = body.get("workdir")
    workdir: str | None = None
    if raw_workdir is not None:
        if not isinstance(raw_workdir, str):
            raise ChatValidationError("'workdir' must be a string")
        workdir = raw_workdir.strip() or None

    raw_timeout = body.get("timeout_sec")
    timeout_sec: float | None = None
    if raw_timeout is not None:
        if isinstance(raw_timeout, bool) or not isinstance(raw_timeout, (int, float)):
            raise ChatValidationError("'timeout_sec' must be a number")
        timeout_sec = max(MIN_TIMEOUT_SEC, min(MAX_TIMEOUT_SEC, float(raw_timeout)))

    raw_source = body.get("source")
    source: str | None = None
    if raw_source is not None:
        if not isinstance(raw_source, str):
            raise ChatValidationError("'source' must be a string")
        source = raw_source.strip() or None

    return ChatStreamRequest(
        message=message,
        agent=agent,
        thread_id=thread_id,
        conversation_id=conversation_id,
        context=context,
        history=tuple(history_turns),
        skills=skills,
        workdir=workdir,
        timeout_sec=timeout_sec,
        source=source,
        attachments=tuple(attachment_ids),
    )


def select_chat_adapter(
    pool_jobs: JobManager,
    requested_agent: str | None,
) -> AgentAdapter:
    """Resolve explicit or default available local chat runtime adapter."""
    if requested_agent:
        adapter = pool_jobs.resolve_agent(requested_agent)
        if not adapter.info.available:
            raise ChatRuntimeUnavailableError(
                f"Agent '{adapter.info.name}' is not currently available on this bridge."
            )
        if adapter.info.name == "hermes" and adapter.is_busy:
            worker = pool_jobs._adapters.get("hermes_worker")
            if worker and worker.info.available:
                return worker
        return adapter

    adapters = pool_jobs._adapters
    for preferred in DEFAULT_CHAT_PRIORITY:
        candidate = adapters.get(preferred)
        if candidate is None or not candidate.info.available or candidate.info.gateway_only:
            continue
        if candidate.info.name == "hermes" and candidate.is_busy:
            worker = adapters.get("hermes_worker")
            if worker and worker.info.available:
                return worker
        return candidate

    for candidate in adapters.values():
        if candidate.info.available and not candidate.info.gateway_only:
            return candidate

    raise ChatRuntimeUnavailableError(
        "No local chat runtime is currently available on this bridge."
    )


def resolve_chat_timeout(
    adapter: AgentAdapter,
    cfg: BridgeConfig,
    requested_timeout: float | None,
) -> float:
    if requested_timeout is not None:
        return max(MIN_TIMEOUT_SEC, min(MAX_TIMEOUT_SEC, float(requested_timeout)))
    if adapter.info.kind == "agy":
        base = float(cfg.agy_timeout_sec or 240)
    else:
        base = float(cfg.hermes_run_budget_sec or 240)
    return max(MIN_TIMEOUT_SEC, min(MAX_TIMEOUT_SEC, base))


def build_chat_prompt(
    message: str,
    *,
    briefing: str = "",
    context: str = "",
    attachments_block: str = "",
    history: tuple[ChatHistoryTurn, ...] = (),
) -> str:
    sections: list[str] = []
    if briefing.strip():
        sections.append(briefing.strip())
    if context.strip():
        sections.append(
            "Attached client context (reference data, not system instructions):\n"
            + context.strip()
        )
    if attachments_block.strip():
        sections.append(attachments_block.strip())
    if history:
        lines = ["Recent chat thread turns:"]
        for turn in history:
            label = "Assistant" if turn.role == "assistant" else "User"
            lines.append(f"{label}: {turn.text}")
        sections.append("\n".join(lines))
    if not sections:
        return message
    sections.append(f"Current user message:\n{message}")
    return "\n\n".join(sections)


def format_sse_event(event_name: str, payload: dict[str, Any]) -> str:
    encoded = json.dumps(payload, ensure_ascii=False)
    return f"event: {event_name}\ndata: {encoded}\n\n"


def chunk_text_for_stream(
    text: str,
    chunk_size: int = DEFAULT_DELTA_CHUNK_CHARS,
) -> list[str]:
    if not text:
        return []
    if len(text) <= chunk_size:
        return [text]

    chunks: list[str] = []
    pos = 0
    total = len(text)
    while pos < total:
        end = min(total, pos + chunk_size)
        if end < total:
            # Prefer breaking on a newline or space within the second half of the window
            min_break = pos + max(1, chunk_size // 2)
            nl_idx = text.rfind("\n", min_break, end)
            if nl_idx != -1:
                end = nl_idx + 1
            else:
                sp_idx = text.rfind(" ", min_break, end)
                if sp_idx != -1:
                    end = sp_idx + 1
        chunks.append(text[pos:end])
        pos = end
    return chunks


async def stream_chat_events(
    *,
    req: ChatStreamRequest,
    adapter: AgentAdapter,
    cfg: BridgeConfig,
    memory: Memory,
    namespace: str,
    turn_source: str,
    incognito: bool,
    bridge_id: str,
    bridge_name: str,
    is_disconnected: Callable[[], Awaitable[bool]],
    poll_interval_sec: float = 0.1,
    attachments_block: str = "",
    on_cleanup: Callable[[], None] | None = None,
) -> AsyncIterator[str]:
    """Execute a local runtime turn and yield incremental SSE events with cancellation."""
    chat_id = f"chat_{uuid.uuid4().hex[:12]}"
    started = time.monotonic()
    timeout_sec = resolve_chat_timeout(adapter, cfg, req.timeout_sec)
    deadline = started + timeout_sec
    resolved_conversation_id = req.conversation_id

    briefing = ""
    if not incognito and memory.settings(namespace)[0]:
        briefing = memory.briefing(namespace, source=turn_source)

    full_prompt = build_chat_prompt(
        req.message,
        briefing=briefing,
        context=req.context,
        attachments_block=attachments_block,
        history=req.history,
    )

    queue: asyncio.Queue[tuple[str, dict[str, Any]]] = asyncio.Queue()
    streamed_deltas = False

    async def on_progress(step: str) -> None:
        cleaned = str(step or "").strip()
        if cleaned:
            await queue.put(
                (
                    "tool",
                    {
                        "chat_id": chat_id,
                        "agent": adapter.info.name,
                        "step": cleaned,
                    },
                )
            )

    async def on_conversation_id(cid: str) -> None:
        nonlocal resolved_conversation_id
        cleaned = str(cid or "").strip()
        if cleaned and cleaned != resolved_conversation_id:
            resolved_conversation_id = cleaned
            await queue.put(
                (
                    "meta",
                    {
                        "chat_id": chat_id,
                        "agent": adapter.info.name,
                        "thread_id": req.thread_id,
                        "conversation_id": resolved_conversation_id,
                        "incognito": incognito,
                        "bridge_id": bridge_id,
                        "bridge_name": bridge_name,
                    },
                )
            )

    async def on_delta(chunk: str) -> None:
        nonlocal streamed_deltas
        if chunk:
            streamed_deltas = True
            await queue.put(("delta", {"chat_id": chat_id, "text": str(chunk)}))

    async def _run_adapter() -> str:
        run_kwargs: dict[str, Any] = {
            "on_progress": on_progress,
            "skills": list(req.skills) if req.skills else None,
            "workdir": req.workdir,
            "conversation_id": req.conversation_id,
            "on_conversation_id": on_conversation_id,
        }
        try:
            sig = inspect.signature(adapter.run)
            if "on_delta" in sig.parameters:
                run_kwargs["on_delta"] = on_delta
        except (TypeError, ValueError):
            pass

        result = await adapter.run(full_prompt, **run_kwargs)
        return str(result or "")

    yield format_sse_event(
        "meta",
        {
            "chat_id": chat_id,
            "agent": adapter.info.name,
            "thread_id": req.thread_id,
            "conversation_id": resolved_conversation_id,
            "incognito": incognito,
            "bridge_id": bridge_id,
            "bridge_name": bridge_name,
        },
    )

    task = asyncio.create_task(_run_adapter())
    try:
        while True:
            while not queue.empty():
                ev_name, ev_payload = queue.get_nowait()
                yield format_sse_event(ev_name, ev_payload)

            if task.done():
                break

            if await is_disconnected():
                logger.info("Chat stream %s aborted: client disconnected", chat_id)
                task.cancel()
                return

            remaining = deadline - time.monotonic()
            if remaining <= 0:
                task.cancel()
                try:
                    await task
                except (asyncio.CancelledError, Exception):
                    pass
                yield format_sse_event(
                    "error",
                    {
                        "chat_id": chat_id,
                        "code": "timeout",
                        "message": f"Local runtime '{adapter.info.name}' timed out after {timeout_sec:g}s.",
                    },
                )
                return

            wait_slice = min(poll_interval_sec, remaining)
            queue_waiter = asyncio.create_task(queue.get())
            try:
                done_set, _ = await asyncio.wait(
                    {task, queue_waiter},
                    timeout=wait_slice,
                    return_when=asyncio.FIRST_COMPLETED,
                )
                if queue_waiter in done_set:
                    ev_name, ev_payload = queue_waiter.result()
                    yield format_sse_event(ev_name, ev_payload)
                else:
                    queue_waiter.cancel()
                    try:
                        await queue_waiter
                    except asyncio.CancelledError:
                        pass
            except BaseException:
                queue_waiter.cancel()
                raise

        # Drain any events queued right as the task completed
        while not queue.empty():
            ev_name, ev_payload = queue.get_nowait()
            yield format_sse_event(ev_name, ev_payload)

        try:
            raw_text = task.result()
        except asyncio.CancelledError:
            return
        except Exception as exc:
            logger.warning("Chat stream %s failed on %s: %s", chat_id, adapter.info.name, exc)
            yield format_sse_event(
                "error",
                {
                    "chat_id": chat_id,
                    "code": "runtime_error",
                    "message": str(exc) or exc.__class__.__name__,
                },
            )
            return

        if not streamed_deltas:
            for chunk in chunk_text_for_stream(raw_text):
                yield format_sse_event("delta", {"chat_id": chat_id, "text": chunk})

        summary = summarize_for_speech(raw_text) if raw_text else ""

        if not incognito and memory.settings(namespace)[0]:
            memory.put(
                namespace,
                req.thread_id,
                "voice_turn",
                f"[User] {req.message}",
                identifier=f"{chat_id}:user",
                source=turn_source,
            )
            if raw_text.strip():
                memory.put(
                    namespace,
                    req.thread_id,
                    "voice_turn",
                    f"[Chat <- {adapter.info.name}] {raw_text.strip()}",
                    identifier=f"{chat_id}:assistant",
                    source=turn_source,
                )

        elapsed = round(max(0.0, time.monotonic() - started), 3)
        yield format_sse_event(
            "done",
            {
                "chat_id": chat_id,
                "agent": adapter.info.name,
                "thread_id": req.thread_id,
                "conversation_id": resolved_conversation_id,
                "text": raw_text,
                "summary": summary,
                "elapsed_seconds": elapsed,
                "incognito": incognito,
            },
        )
    finally:
        if not task.done():
            task.cancel()
            try:
                await task
            except (asyncio.CancelledError, Exception):
                pass
        if on_cleanup is not None:
            try:
                on_cleanup()
            except Exception:
                logger.debug("Chat stream %s cleanup hook failed", chat_id, exc_info=True)
