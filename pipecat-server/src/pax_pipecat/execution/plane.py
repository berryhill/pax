"""Multi-bridge Pax execution plane adapter for Pipecat Lane 2 sessions."""

from __future__ import annotations

import asyncio
import logging
from typing import Any, Awaitable, Callable

from pipecat.adapters.llm.schemas.function_schema import FunctionSchema
from pipecat.adapters.llm.schemas.tools_schema import ToolsSchema

from pax_pipecat.execution.bridge_client import (
    BridgeEndpointConfig,
    McpToolDef,
    PaxBridgeMcpClient,
)

logger = logging.getLogger(__name__)

FANOUT_READ_TOOLS = frozenset({"list_agents", "list_sessions", "browser_status"})
EventSink = Callable[[str, dict[str, Any]], Awaitable[None]]


def format_push_event(bridge_name: str, method: str, params: dict[str, Any]) -> tuple[str, dict[str, Any]] | None:
    """Convert pax-fleet-bridge SSE push notifications into concise spoken-ready updates."""
    if method == "notifications/fleet_update":
        handle = params.get("handle") or params.get("job_id") or ""
        agent = params.get("agent") or "agent"
        status = params.get("status") or "updated"
        title = params.get("title") or ""
        summary = params.get("summary") or ""
        links = params.get("links") or []
        header = f"Background task {handle} ({agent} on {bridge_name}) {status}"
        if title:
            header = f"{header}: {title}"
        parts = [header]
        if summary:
            parts.append(str(summary))
        if isinstance(links, list) and links:
            parts.append(f"Links: {', '.join(str(x) for x in links[:5])}")
        provenance = {
            "source": "pax-fleet-bridge",
            "bridge": params.get("bridge_name") or bridge_name,
            "event": method,
            "task_id": handle or None,
            "agent": agent,
            "status": status,
        }
        return ("\n".join(parts), provenance)

    if method == "notifications/room_turn":
        room_id = params.get("room_id") or "room"
        speaker = params.get("speaker") or params.get("agent") or "participant"
        spoken = params.get("spoken_prompt") or params.get("text") or ""
        if not spoken:
            return None
        provenance = {
            "source": "pax-fleet-bridge",
            "bridge": params.get("bridge_name") or bridge_name,
            "event": method,
            "room_id": room_id,
            "speaker": speaker,
        }
        return (f"Room {room_id} update from {speaker}: {spoken}", provenance)

    if method == "notifications/room_event":
        room_id = params.get("room_id") or "room"
        action = params.get("event") or params.get("action") or "updated"
        provenance = {
            "source": "pax-fleet-bridge",
            "bridge": params.get("bridge_name") or bridge_name,
            "event": method,
            "room_id": room_id,
        }
        return (f"Room {room_id} event: {action}", provenance)

    return None


def _mcp_tool_to_function_schema(
    tool: McpToolDef,
    *,
    inject_bridge_param: bool = False,
) -> FunctionSchema:
    schema = tool.input_schema or {}
    properties = dict(schema.get("properties") or {})
    required = list(schema.get("required") or [])
    if inject_bridge_param and "bridge" not in properties:
        properties["bridge"] = {
            "type": "string",
            "description": "Optional target bridge name or bridge_id when multiple bridges are connected.",
        }
    return FunctionSchema(
        name=tool.name,
        description=tool.description or f"Execute Pax bridge MCP tool '{tool.name}'.",
        properties=properties,
        required=required,
    )


class MultiBridgeExecutionPlane:
    """Connects Lane 2 Pipecat sessions to one or more pax-fleet-bridge MCP servers."""

    def __init__(
        self,
        endpoints: list[BridgeEndpointConfig],
        *,
        on_event: EventSink | None = None,
        client_factory: Callable[..., PaxBridgeMcpClient] = PaxBridgeMcpClient,
    ) -> None:
        self._endpoints = [ep for ep in endpoints if ep.enabled]
        self._on_event = on_event
        self._client_factory = client_factory
        self._clients: dict[str, PaxBridgeMcpClient] = {}

    def set_event_sink(self, sink: EventSink | None) -> None:
        self._on_event = sink

    async def start(self, connect_timeout_sec: float = 10.0) -> None:
        """Connect to all enabled bridges concurrently; offline bridges degrade cleanly."""
        if not self._endpoints:
            return

        async def _connect_one(ep: BridgeEndpointConfig) -> None:
            client = self._client_factory(ep, on_push_notification=self._handle_bridge_push)
            self._clients[ep.name] = client
            try:
                await client.connect(timeout_sec=connect_timeout_sec)
                logger.info(
                    "Connected Lane 2 execution bridge '%s' (%s, %d MCP tools)",
                    client.bridge_name,
                    client.bridge_id or ep.url,
                    len(client.tools),
                )
            except Exception as exc:
                client.last_error = str(exc)
                logger.warning("Bridge '%s' offline at startup (%s); continuing degraded.", ep.name, exc)

        await asyncio.gather(*(_connect_one(ep) for ep in self._endpoints))

    async def close(self) -> None:
        if not self._clients:
            return
        await asyncio.gather(*(client.close() for client in self._clients.values()), return_exceptions=True)
        self._clients.clear()

    def connected_clients(self) -> list[PaxBridgeMcpClient]:
        return [client for client in self._clients.values() if client.connected]

    def merged_instructions(self) -> str:
        """Merge bridge fleet briefings into a single host-scoped block."""
        connected = [c for c in self.connected_clients() if c.server_instructions.strip()]
        if not connected:
            return ""
        if len(connected) == 1:
            return connected[0].server_instructions.strip()
        sections = [
            f"## Multi-Bridge Fleet Mode ({len(connected)} bridges connected simultaneously)"
        ]
        for client in connected:
            label = f"{client.bridge_name} ({client.bridge_id})" if client.bridge_id else client.bridge_name
            sections.append(f"=== Bridge: {label} ===\n{client.server_instructions.strip()}")
        return "\n\n".join(sections)

    def aggregated_tools(self) -> list[McpToolDef]:
        seen: dict[str, McpToolDef] = {}
        for client in self.connected_clients():
            for tool in client.tools:
                if tool.name not in seen:
                    seen[tool.name] = tool
        return list(seen.values())

    def build_tools_schema(self) -> ToolsSchema | None:
        tools = self.aggregated_tools()
        if not tools:
            return None
        multi = len(self.connected_clients()) > 1
        schemas = [_mcp_tool_to_function_schema(t, inject_bridge_param=multi) for t in tools]
        return ToolsSchema(standard_tools=schemas)

    def register_on_llm(self, llm: Any, *, timeout_secs: float = 60.0) -> int:
        """Register async non-blocking (cancel_on_interruption=False) handlers on an LLMService."""
        tools = self.aggregated_tools()
        if not tools or not hasattr(llm, "register_function"):
            return 0

        for tool in tools:
            tool_name = tool.name

            async def _handler(params: Any, _tool_name: str = tool_name) -> None:
                args = dict(getattr(params, "arguments", None) or {})
                try:
                    result = await self.call_tool(_tool_name, args)
                except Exception as exc:
                    result = {"isError": True, "error": str(exc)}
                await params.result_callback(result)

            llm.register_function(
                tool_name,
                _handler,
                cancel_on_interruption=False,
                timeout_secs=timeout_secs,
            )
        return len(tools)

    async def call_tool(self, name: str, arguments: dict[str, Any] | None = None) -> dict[str, Any]:
        args = dict(arguments or {})
        connected = self.connected_clients()
        if not connected:
            return {"isError": True, "error": "No pax-fleet-bridge instances are currently connected"}

        target_bridge = args.pop("bridge", None)
        if target_bridge:
            match = self._find_bridge(str(target_bridge), connected)
            if match is None:
                return {
                    "isError": True,
                    "error": f"Unknown bridge '{target_bridge}'. Connected: {[c.bridge_name for c in connected]}",
                }
            return await match.call_tool(name, args)

        if name in FANOUT_READ_TOOLS and len(connected) > 1:
            results = await asyncio.gather(
                *(c.call_tool(name, args) for c in connected),
                return_exceptions=True,
            )
            merged: list[dict[str, Any]] = []
            for client, res in zip(connected, results):
                if isinstance(res, Exception):
                    merged.append({"bridge": client.bridge_name, "isError": True, "error": str(res)})
                else:
                    merged.append(res)
            return {"multi_bridge": True, "results": merged}

        owners = [c for c in connected if any(t.name == name for t in c.tools)]
        if not owners:
            return {"isError": True, "error": f"Tool '{name}' is not available on any connected bridge"}
        return await owners[0].call_tool(name, args)

    def status_summary(self) -> dict[str, Any]:
        clients = list(self._clients.values())
        return {
            "configured_bridges": len(self._endpoints),
            "connected_bridges": len(self.connected_clients()),
            "total_tools": len(self.aggregated_tools()),
            "bridges": [c.status_summary() for c in clients],
        }

    def _find_bridge(
        self, target: str, connected: list[PaxBridgeMcpClient]
    ) -> PaxBridgeMcpClient | None:
        lower = target.strip().lower()
        for client in connected:
            if lower in {
                client.config.name.lower(),
                client.bridge_name.lower(),
                client.bridge_id.lower(),
            }:
                return client
        return None

    async def _handle_bridge_push(
        self, bridge_name: str, method: str, params: dict[str, Any]
    ) -> None:
        formatted = format_push_event(bridge_name, method, params)
        if formatted is None or self._on_event is None:
            return
        text, provenance = formatted
        await self._on_event(text, provenance)
