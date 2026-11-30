from __future__ import annotations

import asyncio
import hmac
import json
import logging
import time
import uuid
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any

from fastapi import FastAPI, HTTPException, Query, Request, Response
from fastapi.responses import JSONResponse, StreamingResponse

from .adapters import build_default_registry
from .config import BridgeConfig
from .jobs import JobManager
from .skills import SkillRegistry

logger = logging.getLogger(__name__)

PROTOCOL_VERSION = "2024-11-05"
SERVER_INFO = {"name": "voicerr-fleet-bridge", "version": "0.3.0"}
BRIDGE_ROOT = Path(__file__).resolve().parents[2]
FLEET_CONTEXT_PATH = BRIDGE_ROOT / "fleet_context.md"
AUDIT_LOG_PATH = BRIDGE_ROOT / "logs" / "events.jsonl"

TOOL_DEFINITIONS: list[dict[str, Any]] = [
    {
        "name": "list_agents",
        "description": (
            "List available dispatchable agents in the local bridge (hermes, hermes_worker, "
            "hermes_doer, agy). Usually not needed if you already have the fleet briefing."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {},
        },
    },
    {
        "name": "dispatch_task",
        "description": (
            "Asynchronously dispatch a task to a fleet agent ('hermes' default, 'hermes_worker', "
            "'hermes_doer', or 'agy'). Returns immediately while the agent runs in the background; "
            "a fleet update arrives automatically when finished."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "agent": {
                    "type": "string",
                    "description": "Target agent name ('hermes' by default, or 'hermes_worker', 'hermes_doer', 'agy').",
                },
                "prompt": {
                    "type": "string",
                    "description": "Direct, specific instructions for the agent (include relevant names/hosts).",
                },
                "skills": {
                    "type": "array",
                    "items": {"type": "string"},
                    "description": "Optional skill names (from manage_skills) to preload into Hermes for this task.",
                },
            },
            "required": ["agent", "prompt"],
        },
    },
    {
        "name": "manage_skills",
        "description": (
            "Discover and load local SKILL.md workflows (voice, Antigravity, and Hermes skills) "
            "into your active session context. Use action='search' with a query to find relevant "
            "skills, action='list' to browse categories, or action='load' with an exact skill name."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "action": {
                    "type": "string",
                    "enum": ["search", "load", "list"],
                    "description": "Operation: 'search' by topic, 'load' full skill instructions, or 'list' categories.",
                },
                "query": {
                    "type": "string",
                    "description": "Search keywords (for action='search') or optional category filter (for action='list').",
                },
                "name": {
                    "type": "string",
                    "description": "Exact skill name to load (required for action='load').",
                },
            },
            "required": ["action"],
        },
    },
    {
        "name": "check_status",
        "description": (
            "Check status of a background job ONLY when the user explicitly asks for status."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "job_id": {
                    "type": "string",
                    "description": "Optional internal job_id. Omit to check all active/recent jobs.",
                }
            },
        },
    },
    {
        "name": "cancel_task",
        "description": "Cancel a currently running background fleet job by its job_id.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "job_id": {
                    "type": "string",
                    "description": "The internal job_id to cancel.",
                }
            },
            "required": ["job_id"],
        },
    },
]


def _load_fleet_instructions() -> str:
    if FLEET_CONTEXT_PATH.is_file():
        try:
            return FLEET_CONTEXT_PATH.read_text(encoding="utf-8").strip()
        except Exception as exc:
            logger.warning("Failed to read %s: %s", FLEET_CONTEXT_PATH, exc)
    return (
        "Default agent is 'hermes'. Confirm dispatches briefly without speaking job IDs aloud, "
        "and wait for [Fleet update] push-back notifications."
    )


def _audit_event(event_type: str, data: dict[str, Any]) -> None:
    try:
        AUDIT_LOG_PATH.parent.mkdir(parents=True, exist_ok=True)
        record = {
            "ts": round(time.time(), 3),
            "iso": time.strftime("%Y-%m-%dT%H:%M:%S%z"),
            "event": event_type,
            **data,
        }
        with AUDIT_LOG_PATH.open("a", encoding="utf-8") as fh:
            fh.write(json.dumps(record, ensure_ascii=False) + "\n")
    except Exception:
        logger.debug("Failed writing audit event", exc_info=True)


class SseSessionRegistry:
    def __init__(self) -> None:
        self._sessions: dict[str, asyncio.Queue[dict[str, Any]]] = {}

    def create(self) -> tuple[str, asyncio.Queue[dict[str, Any]]]:
        session_id = uuid.uuid4().hex
        queue: asyncio.Queue[dict[str, Any]] = asyncio.Queue()
        self._sessions[session_id] = queue
        logger.info("SSE session opened: %s (total=%d)", session_id, len(self._sessions))
        _audit_event("sse_open", {"session_id": session_id, "active_sessions": len(self._sessions)})
        return session_id, queue

    def remove(self, session_id: str) -> None:
        if session_id in self._sessions:
            del self._sessions[session_id]
            logger.info("SSE session closed: %s (total=%d)", session_id, len(self._sessions))
            _audit_event("sse_close", {"session_id": session_id, "active_sessions": len(self._sessions)})

    def get(self, session_id: str) -> asyncio.Queue[dict[str, Any]] | None:
        return self._sessions.get(session_id)

    async def broadcast(self, message: dict[str, Any]) -> None:
        method = message.get("method")
        params = message.get("params") or {}
        _audit_event(
            "sse_push",
            {
                "method": method,
                "active_sessions": len(self._sessions),
                "job_id": params.get("job_id"),
                "agent": params.get("agent"),
                "status": params.get("status"),
                "summary": params.get("summary"),
            },
        )
        if not self._sessions:
            logger.info("No active SSE clients to receive notification: %s", method)
            return
        logger.info(
            "Pushing %s to %d SSE client(s): %s",
            method,
            len(self._sessions),
            str(params.get("summary", ""))[:200],
        )
        for sid, queue in list(self._sessions.items()):
            await queue.put(message)
            logger.debug("Queued server notification for SSE session %s", sid)

    def count(self) -> int:
        return len(self._sessions)


def create_app(config: BridgeConfig | None = None) -> FastAPI:
    cfg = config or BridgeConfig.from_env()
    sessions = SseSessionRegistry()
    adapters = build_default_registry(cfg)
    skills = SkillRegistry(list(cfg.skill_dirs))
    jobs = JobManager(
        adapters=adapters,
        on_update=sessions.broadcast,
        max_history=cfg.max_job_history,
    )

    @asynccontextmanager
    async def lifespan(_app: FastAPI):
        if not cfg.bearer_token:
            logger.warning(
                "FLEET_BEARER_TOKEN is unset — MCP endpoints allow unauthenticated requests!"
            )
        logger.info(
            "Fleet MCP bridge v%s ready (context=%s, skills=%d, agents=%s)",
            SERVER_INFO["version"],
            FLEET_CONTEXT_PATH.name if FLEET_CONTEXT_PATH.is_file() else "fallback",
            skills.count(),
            ", ".join(
                f"{a.info.name}({'ok' if a.info.available else 'missing'})"
                for a in adapters.values()
            ),
        )
        try:
            yield
        finally:
            await jobs.shutdown()

    app = FastAPI(title="Voicerr Fleet MCP SSE Bridge", version=SERVER_INFO["version"], lifespan=lifespan)
    app.state.config = cfg
    app.state.sessions = sessions
    app.state.jobs = jobs
    app.state.skills = skills

    def _require_auth(request: Request) -> None:
        expected = cfg.bearer_token
        if not expected:
            return
        auth = request.headers.get("authorization", "")
        if not auth.startswith("Bearer "):
            raise HTTPException(status_code=401, detail="Missing Bearer token")
        provided = auth[len("Bearer ") :].strip()
        if not hmac.compare_digest(provided, expected):
            raise HTTPException(status_code=401, detail="Invalid Bearer token")

    @app.get("/health")
    async def health() -> JSONResponse:
        return JSONResponse(
            {
                "status": "ok",
                "server": SERVER_INFO,
                "auth_enabled": bool(cfg.bearer_token),
                "fleet_context_chars": len(_load_fleet_instructions()),
                "skills_indexed": skills.count(),
                "active_sse_sessions": sessions.count(),
                "active_jobs": jobs.active_job_count(),
                "agents": jobs.list_agents(),
            }
        )

    @app.get("/mcp_server/sse")
    async def mcp_sse(request: Request) -> StreamingResponse:
        _require_auth(request)
        session_id, queue = sessions.create()

        async def event_stream():
            try:
                endpoint_path = f"/mcp_server/messages?session_id={session_id}"
                yield f"event: endpoint\ndata: {endpoint_path}\n\n"

                while True:
                    if await request.is_disconnected():
                        break
                    try:
                        payload = await asyncio.wait_for(
                            queue.get(), timeout=cfg.heartbeat_interval_sec
                        )
                        encoded = json.dumps(payload, separators=(",", ":"))
                        yield f"event: message\ndata: {encoded}\n\n"
                    except asyncio.TimeoutError:
                        yield ": heartbeat\n\n"
            except asyncio.CancelledError:
                pass
            finally:
                sessions.remove(session_id)

        return StreamingResponse(
            event_stream(),
            media_type="text/event-stream",
            headers={
                "Cache-Control": "no-cache",
                "Connection": "keep-alive",
                "X-Accel-Buffering": "no",
            },
        )

    @app.post("/mcp_server/messages")
    async def mcp_messages(
        request: Request,
        session_id: str = Query(..., description="SSE session_id from endpoint event"),
    ) -> Response:
        _require_auth(request)
        queue = sessions.get(session_id)
        if queue is None:
            raise HTTPException(status_code=404, detail="Unknown or expired MCP SSE session")

        try:
            body = await request.json()
        except Exception as exc:
            raise HTTPException(status_code=400, detail=f"Invalid JSON: {exc}") from exc

        if not isinstance(body, dict):
            raise HTTPException(status_code=400, detail="JSON-RPC payload must be an object")

        msg_id = body.get("id")
        method = body.get("method")
        params = body.get("params") or {}

        if msg_id is None:
            logger.debug("Received MCP notification: %s", method)
            return Response(status_code=202)

        response_payload = _handle_rpc_request(msg_id, method, params, jobs, skills, session_id)
        await queue.put(response_payload)
        return Response(status_code=202)

    return app


def _handle_rpc_request(
    msg_id: Any,
    method: str | None,
    params: dict[str, Any],
    jobs: JobManager,
    skills: SkillRegistry,
    session_id: str,
) -> dict[str, Any]:
    if method == "initialize":
        instructions = _load_fleet_instructions()
        logger.info("MCP initialize (session=%s, instructions=%d chars)", session_id[:8], len(instructions))
        return {
            "jsonrpc": "2.0",
            "id": msg_id,
            "result": {
                "protocolVersion": PROTOCOL_VERSION,
                "capabilities": {
                    "tools": {"listChanged": False},
                },
                "serverInfo": SERVER_INFO,
                "instructions": instructions,
            },
        }

    if method == "ping":
        return {"jsonrpc": "2.0", "id": msg_id, "result": {}}

    if method == "tools/list":
        return {
            "jsonrpc": "2.0",
            "id": msg_id,
            "result": {"tools": TOOL_DEFINITIONS},
        }

    if method == "tools/call":
        t0 = time.monotonic()
        tool_name = params.get("name", "")
        arguments = params.get("arguments") or {}
        if not isinstance(arguments, dict):
            arguments = {}
        result_obj, is_error = _execute_tool_call(tool_name, arguments, jobs, skills)
        elapsed_ms = round((time.monotonic() - t0) * 1000, 1)
        logger.info(
            "TOOL CALL %s(%s) -> err=%s in %.1fms",
            tool_name,
            json.dumps(arguments, ensure_ascii=False)[:180],
            is_error,
            elapsed_ms,
        )
        _audit_event(
            "tool_call",
            {
                "session_id": session_id,
                "tool": tool_name,
                "arguments": arguments,
                "is_error": is_error,
                "elapsed_ms": elapsed_ms,
                "result": result_obj,
            },
        )
        return {
            "jsonrpc": "2.0",
            "id": msg_id,
            "result": {
                "content": [
                    {
                        "type": "text",
                        "text": json.dumps(result_obj, separators=(",", ":")),
                    }
                ],
                "isError": is_error,
            },
        }

    return {
        "jsonrpc": "2.0",
        "id": msg_id,
        "error": {
            "code": -32601,
            "message": f"Method not found: {method}",
        },
    }


def _execute_tool_call(
    tool_name: str,
    arguments: dict[str, Any],
    jobs: JobManager,
    skills: SkillRegistry,
) -> tuple[dict[str, Any], bool]:
    try:
        if tool_name == "list_agents":
            return {"agents": jobs.list_agents()}, False

        if tool_name == "manage_skills":
            action = str(arguments.get("action") or "search").strip().lower()
            query = str(arguments.get("query") or "").strip()
            name = str(arguments.get("name") or "").strip()
            if action == "list":
                return skills.list_categories(category_filter=query or None), False
            if action == "search":
                return skills.search(query or name), False
            if action == "load":
                if not name:
                    return {"error": "name is required for action='load'"}, True
                res = skills.load(name)
                return res, not bool(res.get("found"))
            return {"error": f"Unknown manage_skills action '{action}'. Use search, load, or list."}, True

        if tool_name == "dispatch_task":
            agent = str(arguments.get("agent") or "hermes")
            prompt = str(arguments.get("prompt") or "").strip()
            raw_skills = arguments.get("skills")
            skill_list = [str(s) for s in raw_skills] if isinstance(raw_skills, list) else None
            if not prompt:
                return {"error": "prompt is required"}, True
            rec = jobs.dispatch(agent, prompt, skills=skill_list)
            overflow_note = (
                f" ({rec.overflowed_from} was busy, so routed in parallel to {rec.agent})"
                if rec.overflowed_from
                else ""
            )
            return {
                "job_id": rec.job_id,
                "agent": rec.agent,
                "status": "dispatched",
                "message": (
                    f"Task sent to {rec.agent}{overflow_note}. Briefly acknowledge to the user without "
                    "reading the job_id aloud, keep chatting naturally, and wait for the "
                    "automatic fleet update."
                ),
            }, False

        if tool_name == "check_status":
            job_id = arguments.get("job_id")
            return jobs.check_status(str(job_id) if job_id else None), False

        if tool_name == "cancel_task":
            job_id = str(arguments.get("job_id") or "").strip()
            if not job_id:
                return {"error": "job_id is required"}, True
            return jobs.cancel(job_id), False

        return {"error": f"Unknown tool: {tool_name}"}, True
    except Exception as exc:
        logger.warning("Tool call %s error: %s", tool_name, exc)
        return {"error": str(exc)}, True
