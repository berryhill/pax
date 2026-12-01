from __future__ import annotations

import asyncio
import hmac
import json
import logging
import os
import time
import uuid
from contextlib import asynccontextmanager
from dataclasses import replace
from pathlib import Path
from typing import Any

from fastapi import FastAPI, HTTPException, Query, Request, Response
from fastapi.responses import JSONResponse, StreamingResponse

from .adapters import build_default_registry
from .config import BridgeConfig
from .jobs import JobManager
from .mcp_proxy import McpProxyManager
from .memory import Memory
from .skills import SkillRegistry

logger = logging.getLogger(__name__)

PROTOCOL_VERSION = "2024-11-05"
SERVER_INFO = {"name": "voicerr-fleet-bridge", "version": "0.3.1"}
BRIDGE_ROOT = Path(__file__).resolve().parents[2]
FLEET_CONTEXT_PATH = BRIDGE_ROOT / "fleet_context.md"
AUDIT_LOG_PATH = BRIDGE_ROOT / "logs" / "events.jsonl"

TOOL_DEFINITIONS: list[dict[str, Any]] = [
    {
        "name": "list_agents",
        "description": (
            "List all dispatchable agents configured in the bridge along with their capabilities "
            "and availability. Usually not needed if you already have the fleet briefing."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {},
        },
    },
    {
        "name": "dispatch_task",
        "description": (
            "Asynchronously dispatch a task directly to the exact agent requested by the user "
            "(e.g. 'agy', 'agy_workstation', 'hermes', 'remote_hermes', 'hermes_worker', 'hermes_doer'). "
            "Returns immediately while the agent executes in the background; an automatic fleet "
            "update arrives when finished."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "agent": {
                    "type": "string",
                    "description": "Exact target agent name matching what the user asked for.",
                },
                "prompt": {
                    "type": "string",
                    "description": "Direct, self-contained instructions for the agent (include repo, issue number, and host when relevant).",
                },
                "skills": {
                    "type": "array",
                    "items": {"type": "string"},
                    "description": "Optional skill names (from manage_skills) to preload into the target agent for this task.",
                },
                "workdir": {
                    "type": "string",
                    "description": "Optional project/repo directory name or path (e.g. 'voicerr' or '~/code/voicerr') to run the agent in.",
                },
                "conversation_id": {
                    "type": "string",
                    "description": "Optional Antigravity conversation ID to resume an earlier agy task.",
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


MEMORY_TOOLS = [
    {'name': name, 'description': description, 'inputSchema': {'type':'object','properties':fields,'required':required}}
    for name, description, fields, required in [
        ('remember_fact','Save a fact to persistent voice memory.',{'content':{'type':'string'}},['content']),
        ('recall_memory','Search your saved memory.',{'query':{'type':'string'}},[]),
        ('forget_memory','Forget specified records. Only omit all filters when explicitly asked to forget everything.',{'id':{'type':'string'},'session_id':{'type':'string'},'since':{'type':'number'}},[]),
    ]
]

WEB_TOOLS: list[dict[str, Any]] = [
    {
        "name": "web_search",
        "description": (
            "Search the web directly via DuckDuckGo (fast, on-device). Use for up-to-date facts, "
            "documentation, news, and quick research before escalating to remote agents."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "query": {
                    "type": "string",
                    "description": "Focused web search query.",
                },
                "max_results": {
                    "type": "integer",
                    "description": "Optional maximum number of results (1-10, default 5).",
                },
                "region": {
                    "type": "string",
                    "description": "Optional DuckDuckGo region code (e.g. 'us-en', 'wt-wt').",
                },
                "safesearch": {
                    "type": "string",
                    "enum": ["strict", "moderate", "off"],
                    "description": "Optional SafeSearch level.",
                },
            },
            "required": ["query"],
        },
    },
    {
        "name": "web_fetch",
        "description": (
            "Fetch and extract readable page text from a public http(s) URL via DuckDuckGo MCP. "
            "Use after web_search to verify details directly from primary sources."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "url": {
                    "type": "string",
                    "description": "Public http:// or https:// URL to fetch.",
                },
            },
            "required": ["url"],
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
            **{k: data[k] for k in ('active_sessions','elapsed_ms','is_error') if k in data},
        }
        if AUDIT_LOG_PATH.exists() and AUDIT_LOG_PATH.stat().st_size > 1024 * 1024:
            AUDIT_LOG_PATH.replace(AUDIT_LOG_PATH.with_suffix('.old'))
        with open(AUDIT_LOG_PATH, 'a', encoding='utf-8', opener=lambda p,f: os.open(p,f,0o600)) as fh:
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
            "Pushing %s to %d SSE client(s)",
            method,
            len(self._sessions),

        )
        for sid, queue in list(self._sessions.items()):
            await queue.put(message)
            logger.debug("Queued server notification for SSE session %s", sid)

    def count(self) -> int:
        return len(self._sessions)


def _is_loopback_host(host: str | None) -> bool:
    if not host:
        return False
    normalized = host.strip().lower()
    return normalized in ("127.0.0.1", "::1", "localhost")


def verify_bridge_auth(request: Request, cfg: BridgeConfig) -> None:
    """Enforce bridge-level transport authentication.

    - If FLEET_BEARER_TOKEN is configured: require matching `Authorization: Bearer <token>`.
    - If FLEET_BEARER_TOKEN is unset: allow only when both bridge bind host and client peer
      are loopback (local Termux / dev mode); fail closed with 401 otherwise.
    """
    if cfg.bearer_token:
        scheme, _, token = request.headers.get("authorization", "").partition(" ")
        if (
            scheme.lower() == "bearer"
            and token
            and hmac.compare_digest(token.encode(), cfg.bearer_token.encode())
        ):
            return
        raise HTTPException(status_code=401, detail="Unauthorized")

    peer_host = request.client.host if request.client else None
    if _is_loopback_host(cfg.host) and _is_loopback_host(peer_host):
        return
    raise HTTPException(
        status_code=401,
        detail="Unauthorized: FLEET_BEARER_TOKEN required for non-loopback access",
    )


def create_app(config: BridgeConfig | None = None) -> FastAPI:
    cfg = config or BridgeConfig.from_env()
    namespace = cfg.context_namespace
    data_dir = cfg.data_dir or Path(os.getenv("FLEET_DATA_DIR", Path.home() / ".local/share/voicerr"))
    memory = Memory(data_dir, memory_chars=cfg.memory_chars)
    session_incognito: dict[str, bool] = {}
    pools: dict[tuple[str, int, str | None], tuple[JobManager, dict[str, str]]] = {}
    warm_sessions: dict[tuple[str, int], tuple[str, float]] = {}

    sessions = SseSessionRegistry()
    skills = SkillRegistry(list(cfg.skill_dirs))
    mcp_proxy = McpProxyManager.from_file(cfg.mcp_servers_file, BRIDGE_ROOT)

    def _agent_metadata() -> list[dict[str, Any]]:
        if pools:
            return next(iter(pools.values()))[0].list_agents()
        return [
            {
                "name": adapter.info.name,
                "kind": adapter.info.kind,
                "available": adapter.info.available,
                "busy": adapter.is_busy,
                "description": adapter.info.description,
            }
            for adapter in build_default_registry(cfg, skill_loader=skills.load).values()
        ]

    def manager(sid: str, private: bool) -> tuple[JobManager, dict[str, str], int]:
        enabled, epoch = memory.settings(namespace)
        ephemeral = private or not enabled
        key = (namespace, epoch, sid if ephemeral else None)
        if key not in pools:
            scoped = replace(
                cfg,
                hermes_session=None if ephemeral else f"{cfg.hermes_session}-e{epoch}",
                hermes_doer_session=None if ephemeral else f"{cfg.hermes_doer_session}-e{epoch}",
            )
            origins: dict[str, str] = {}

            async def notify(message: dict[str, Any]) -> None:
                if memory.settings(namespace)[1] != epoch:
                    return
                data = message["params"]
                origin_sid = origins.pop(data["job_id"], "")
                if not ephemeral:
                    memory.put(
                        namespace,
                        origin_sid,
                        "agent_summary",
                        f"[Result <- {data['agent']}] {data['summary']}",
                    )
                    memory.put(
                        namespace,
                        origin_sid,
                        "job",
                        json.dumps(
                            {
                                "agent": data["agent"],
                                "status": data["status"],
                                "summary": data["summary"][:2000],
                            }
                        ),
                        data["job_id"],
                    )
                for target, is_incog in list(session_incognito.items()):
                    if (ephemeral and target == sid) or (not ephemeral and not is_incog):
                        target_queue = sessions.get(target)
                        if target_queue is not None:
                            await target_queue.put(message)

            pools[key] = (
                JobManager(
                    build_default_registry(scoped, skill_loader=skills.load),
                    notify,
                    cfg.max_job_history,
                ),
                origins,
            )
        pool_jobs, pool_origins = pools[key]
        return pool_jobs, pool_origins, epoch

    @asynccontextmanager
    async def lifespan(_app: FastAPI):
        async def sweep():
            while True:
                await asyncio.sleep(3600)
                memory.sweep()

        cleaner = asyncio.create_task(sweep())
        agents_meta = _agent_metadata()
        logger.info(
            "Fleet MCP bridge v%s ready (context=%s, skills=%d, mcp=%s, agents=%s)",
            SERVER_INFO["version"],
            FLEET_CONTEXT_PATH.name if FLEET_CONTEXT_PATH.is_file() else "fallback",
            skills.count(),
            ", ".join(
                f"{name}({info.get('status')})" for name, info in mcp_proxy.health().items()
            )
            or "none",
            ", ".join(
                f"{a['name']}({'ok' if a['available'] else 'missing'})"
                for a in agents_meta
            ),
        )
        try:
            yield
        finally:
            cleaner.cancel()
            await asyncio.gather(cleaner, return_exceptions=True)
            for pool, _ in pools.values():
                await pool.shutdown()
            await mcp_proxy.shutdown()
            memory.db.close()

    app = FastAPI(title="Voicerr Fleet MCP SSE Bridge", version=SERVER_INFO["version"], lifespan=lifespan)
    app.state.config = cfg
    app.state.sessions = sessions
    app.state.skills = skills
    app.state.mcp_proxy = mcp_proxy
    app.state.memory = memory
    app.state.get_manager = manager

    @app.get("/api/v1/memory/settings")
    async def settings(request: Request):
        verify_bridge_auth(request, cfg)
        return {"memory_enabled": memory.settings(namespace)[0]}

    @app.patch("/api/v1/memory/settings")
    async def change_settings(request: Request):
        verify_bridge_auth(request, cfg)
        on = (await request.json()).get("memory_enabled")
        if type(on) is not bool:
            raise HTTPException(422, "Expected boolean memory_enabled")
        memory.enable(namespace, on)
        return {"memory_enabled": on}

    @app.get("/api/v1/memory")
    @app.get("/api/v1/memory/export")
    async def inspect(request: Request, q: str = ""):
        verify_bridge_auth(request, cfg)
        return {"records": memory.rows(namespace, q, limit=-1)}

    @app.delete("/api/v1/memory")
    async def forget(
        request: Request,
        id: str | None = None,
        since: float | None = None,
        session_id: str | None = None,
    ):
        verify_bridge_auth(request, cfg)
        memory.forget(namespace, id, since, session_id)
        return {"forgotten": True}

    @app.post("/api/v1/context/turns")
    async def ingest_context_turns(request: Request) -> Response:
        verify_bridge_auth(request, cfg)
        if request.headers.get("x-fleet-incognito") == "1" or not memory.settings(namespace)[0]:
            return Response(status_code=204)

        try:
            body = await request.json()
        except Exception as exc:
            raise HTTPException(status_code=400, detail=f"Invalid JSON: {exc}") from exc

        if not isinstance(body, dict):
            raise HTTPException(status_code=400, detail="Payload must be a JSON object")

        raw_turns = body.get("turns")
        if not isinstance(raw_turns, list):
            raise HTTPException(status_code=422, detail="'turns' must be a list")

        session_id = str(body.get("session_id") or "").strip() or "voice"
        stored = 0
        for item in raw_turns:
            if not isinstance(item, dict):
                continue
            text = str(item.get("text") or "").strip()
            if not text:
                continue
            role = str(item.get("role") or "user").strip().lower()
            tag = "[User]" if role == "user" else "[Voice]"
            raw_id = item.get("id") or item.get("identifier")
            identifier = str(raw_id).strip() if raw_id is not None else None
            if identifier == "":
                identifier = None
            if memory.put(namespace, session_id, "voice_turn", f"{tag} {text}", identifier=identifier):
                stored += 1
        return JSONResponse({"stored": stored})

    @app.get("/health")
    async def health() -> JSONResponse:
        return JSONResponse(
            {
                "status": "ok",
                "server": SERVER_INFO,
                "termux_mode": cfg.termux_mode,
                "auth_enabled": bool(cfg.bearer_token),
                "memory_enabled": memory.settings(namespace)[0],
                "fleet_context_chars": len(_load_fleet_instructions()),
                "skills_indexed": skills.count(),
                "active_sse_sessions": sessions.count(),
                "active_jobs": sum(pool.active_job_count() for pool, _ in pools.values()),
                "mcp_servers": mcp_proxy.health(),
                "agents": _agent_metadata(),
            }
        )

    @app.get("/mcp_server/sse")
    async def mcp_sse(request: Request) -> StreamingResponse:
        verify_bridge_auth(request, cfg)
        session_id, queue = sessions.create()
        session_incognito[session_id] = request.headers.get("x-fleet-incognito") == "1"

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
                session_incognito.pop(session_id, None)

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
        verify_bridge_auth(request, cfg)
        if session_id not in session_incognito:
            raise HTTPException(404, "Unknown or expired MCP SSE session")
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

        private = session_incognito[session_id] or (not memory.settings(namespace)[0])
        scoped_jobs, origins, epoch = manager(session_id, private)
        response_payload = await _handle_rpc_request(
            msg_id,
            method,
            params,
            scoped_jobs,
            skills,
            mcp_proxy,
            session_id,
            memory,
            namespace,
            private,
            origins,
            epoch,
            warm_sessions,
        )
        await queue.put(response_payload)
        return Response(status_code=202)

    return app


async def _handle_rpc_request(
    msg_id: Any,
    method: str | None,
    params: dict[str, Any],
    jobs: JobManager,
    skills: SkillRegistry,
    mcp_proxy: McpProxyManager,
    session_id: str,
    memory: Memory,
    namespace: str,
    private: bool,
    origins: dict[str, str],
    epoch: int = 0,
    warm_sessions: dict[tuple[str, int], tuple[str, float]] | None = None,
) -> dict[str, Any]:
    if warm_sessions is None:
        warm_sessions = {}
    if method == "initialize":
        instructions = _load_fleet_instructions()
        if not private and (brief := memory.briefing(namespace)):
            instructions += "\n\n" + brief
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
                "privateSession": private,
            },
        }

    if method == "ping":
        return {"jsonrpc": "2.0", "id": msg_id, "result": {}}

    if method == "tools/list":
        agent_names = [a["name"] for a in jobs.list_agents() if a.get("available")]
        tools_payload: list[dict[str, Any]] = []
        for t in TOOL_DEFINITIONS:
            if t["name"] == "dispatch_task" and agent_names:
                joined = ", ".join(f"'{n}'" for n in agent_names)
                t_copy = json.loads(json.dumps(t))
                t_copy["description"] = (
                    f"Asynchronously dispatch a task directly to the exact agent requested by the user "
                    f"(available: {joined}). Returns immediately while the agent executes in the background; "
                    f"an automatic fleet update arrives when finished."
                )
                t_copy["inputSchema"]["properties"]["agent"]["description"] = (
                    f"Exact target agent name ({joined}). Match the exact agent and host the user asked for."
                )
                tools_payload.append(t_copy)
            else:
                tools_payload.append(t)
        if mcp_proxy.has_enabled_server("ddg-search"):
            tools_payload.extend(WEB_TOOLS)
        return {
            "jsonrpc": "2.0",
            "id": msg_id,
            "result": {"tools": tools_payload + ([] if private else MEMORY_TOOLS)},
        }

    if method == "tools/call":
        t0 = time.monotonic()
        tool_name = params.get("name", "")
        arguments = params.get("arguments") or {}
        if not isinstance(arguments, dict):
            arguments = {}
        if tool_name == "remember_fact" and not private and str(arguments.get("content", "")).strip():
            result_obj, is_error = {"id": memory.put(namespace, session_id, "fact", str(arguments["content"]))}, False
        elif tool_name == "recall_memory" and not private:
            result_obj, is_error = {"records": memory.rows(namespace, str(arguments.get("query", "")), limit=20)}, False
        elif tool_name == "forget_memory" and not private:
            memory.forget(namespace, arguments.get("id"), arguments.get("since"), arguments.get("session_id"))
            result_obj, is_error = {"forgotten": True}, False
        elif tool_name == "web_search":
            raw_max = arguments.get("max_results")
            try:
                max_results = int(raw_max) if raw_max is not None else None
            except (TypeError, ValueError):
                max_results = None
            result_obj, is_error = await mcp_proxy.web_search(
                query=str(arguments.get("query") or ""),
                max_results=max_results,
                region=str(arguments.get("region")) if arguments.get("region") else None,
                safesearch=str(arguments.get("safesearch")) if arguments.get("safesearch") else None,
            )
        elif tool_name == "web_fetch":
            result_obj, is_error = await mcp_proxy.web_fetch(
                url=str(arguments.get("url") or ""),
            )
        else:
            original = str(arguments.get("prompt", ""))
            effective_agent: str | None = None
            effective_session_key: str | None = None
            if tool_name == "dispatch_task" and not private and original.strip():
                requested_agent = str(arguments.get("agent") or "hermes")
                try:
                    effective_agent, effective_session_key = jobs.resolve_effective_session(requested_agent)
                except KeyError:
                    effective_agent, effective_session_key = None, None
                warm = warm_sessions.get((namespace, epoch))
                if (
                    effective_agent == "hermes"
                    and effective_session_key is not None
                    and warm is not None
                    and warm[0] == effective_session_key
                ):
                    brief = memory.delta_briefing(namespace, since=warm[1])
                else:
                    brief = memory.briefing(namespace)
                if brief:
                    arguments = {**arguments, "prompt": original + "\n\n" + brief}
            result_obj, is_error = _execute_tool_call(tool_name, arguments, jobs, skills)
            if tool_name == "dispatch_task" and not is_error and not private:
                origins[result_obj["job_id"]] = session_id
                memory.put(
                    namespace,
                    session_id,
                    "dispatch_prompt",
                    f"[Dispatch -> {result_obj['agent']}] {original}",
                )
                if effective_agent == "hermes" and effective_session_key is not None:
                    warm_sessions[(namespace, epoch)] = (effective_session_key, time.time())
            if tool_name == "check_status" and not private:
                jid = arguments.get("job_id")
                durable = memory.rows(namespace, kind="job", identifier=jid, limit=8)
                if jid and durable and not result_obj.get("found"):
                    result_obj = {"found": True, "job": {"job_id": jid, "summary": durable[0]["content"]}}
                elif not jid:
                    result_obj["stored"] = durable
        elapsed_ms = round((time.monotonic() - t0) * 1000, 1)
        logger.info(
            "TOOL CALL -> err=%s in %.1fms",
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
            workdir = arguments.get("workdir")
            conversation_id = arguments.get("conversation_id")
            if not prompt:
                return {"error": "prompt is required"}, True
            rec = jobs.dispatch(
                agent,
                prompt,
                skills=skill_list,
                workdir=str(workdir) if workdir else None,
                conversation_id=str(conversation_id) if conversation_id else None,
            )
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
        logger.warning("Tool call failed (%s)", type(exc).__name__)
        return {"error": str(exc)}, True
