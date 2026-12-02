"""Async MCP SSE client for pax-fleet-bridge with Ed25519 signing and push notifications."""

from __future__ import annotations

import asyncio
import json
import logging
from dataclasses import dataclass, field
from typing import Any, Awaitable, Callable
from urllib.parse import urljoin, urlsplit

import httpx
from pydantic import BaseModel, Field

from pax_pipecat.execution.auth import PaxEd25519Signer

logger = logging.getLogger(__name__)

MCP_PROTOCOL_VERSION = "2024-11-05"


class BridgeEndpointConfig(BaseModel):
    """Configuration for a paired pax-fleet-bridge endpoint."""

    name: str = "primary"
    url: str
    device_id: str | None = None
    private_key_path: str | None = None
    private_seed_b64url: str | None = Field(default=None, repr=False)
    bearer_token: str | None = Field(default=None, repr=False)
    enabled: bool = True
    request_timeout_sec: float = Field(default=60.0, ge=5.0, le=300.0)

    def build_signer(self) -> PaxEd25519Signer | None:
        if not self.device_id:
            return None
        if self.private_seed_b64url:
            return PaxEd25519Signer.from_seed_b64url(self.device_id, self.private_seed_b64url)
        if self.private_key_path:
            return PaxEd25519Signer.from_pem_file(self.device_id, self.private_key_path)
        return None

    def redacted(self) -> dict[str, Any]:
        auth_mode = "loopback"
        if self.device_id and (self.private_seed_b64url or self.private_key_path):
            auth_mode = "ed25519"
        elif self.bearer_token:
            auth_mode = "bearer"
        return {
            "name": self.name,
            "url": self.url.rstrip("/"),
            "enabled": self.enabled,
            "auth_mode": auth_mode,
        }


@dataclass
class McpToolDef:
    """Normalized MCP tool definition discovered from a pax-fleet-bridge."""

    name: str
    description: str
    input_schema: dict[str, Any] = field(default_factory=dict)
    bridge_name: str = ""
    bridge_id: str = ""


PushCallback = Callable[[str, str, dict[str, Any]], Awaitable[None]]


def _same_origin(base_url: str, target_url: str) -> bool:
    a = urlsplit(base_url)
    b = urlsplit(target_url)
    return (a.scheme, a.hostname, a.port) == (b.scheme, b.hostname, b.port)


class PaxBridgeMcpClient:
    """Maintains an authenticated MCP SSE session against one pax-fleet-bridge."""

    def __init__(
        self,
        config: BridgeEndpointConfig,
        *,
        on_push_notification: PushCallback | None = None,
        http_client: httpx.AsyncClient | None = None,
    ) -> None:
        self.config = config
        self.base_url = config.url.rstrip("/")
        self._signer = config.build_signer()
        self._on_push = on_push_notification
        self._external_http = http_client is not None
        self._http = http_client or httpx.AsyncClient(
            timeout=httpx.Timeout(connect=10.0, read=None, write=30.0, pool=10.0),
            follow_redirects=False,
        )

        self._sse_task: asyncio.Task[None] | None = None
        self._endpoint_ready = asyncio.Event()
        self._message_url: str | None = None
        self._pending: dict[int, asyncio.Future[dict[str, Any]]] = {}
        self._next_id = 1
        self._closed = False

        self.connected = False
        self.bridge_id: str = ""
        self.bridge_name: str = config.name
        self.server_instructions: str = ""
        self.tools: list[McpToolDef] = []
        self.last_error: str | None = None

    def _auth_headers(self, method: str, url: str, body: bytes | None = None) -> dict[str, str]:
        headers: dict[str, str] = {"X-Fleet-Incognito": "0"}
        if self._signer is not None:
            headers.update(self._signer.sign_request(method=method, url_or_path=url, body=body))
        elif self.config.bearer_token:
            headers["Authorization"] = f"Bearer {self.config.bearer_token}"
        return headers

    async def connect(self, timeout_sec: float = 15.0) -> None:
        """Open SSE stream, complete MCP initialize handshake, and fetch tools/list."""
        if self._sse_task is None or self._sse_task.done():
            self._closed = False
            self._endpoint_ready.clear()
            self._message_url = None
            self._sse_task = asyncio.create_task(
                self._sse_loop(),
                name=f"pax-bridge-sse-{self.config.name}",
            )

        await asyncio.wait_for(self._endpoint_ready.wait(), timeout=timeout_sec)

        init_resp = await self._rpc(
            "initialize",
            {
                "protocolVersion": MCP_PROTOCOL_VERSION,
                "capabilities": {},
                "clientInfo": {"name": "pax-pipecat-server", "version": "0.1.0"},
            },
            timeout_sec=timeout_sec,
        )
        result = init_resp.get("result") or {}
        server_info = result.get("serverInfo") or {}
        self.bridge_id = str(server_info.get("bridge_id") or "")
        self.bridge_name = str(server_info.get("bridge_name") or self.config.name)
        self.server_instructions = str(result.get("instructions") or "")

        await self._notify("notifications/initialized", {})
        await self.refresh_tools(timeout_sec=timeout_sec)
        self.connected = True
        self.last_error = None

    async def refresh_tools(self, timeout_sec: float = 15.0) -> list[McpToolDef]:
        resp = await self._rpc("tools/list", {}, timeout_sec=timeout_sec)
        raw_tools = (resp.get("result") or {}).get("tools") or []
        parsed: list[McpToolDef] = []
        for item in raw_tools:
            if not isinstance(item, dict) or not item.get("name"):
                continue
            parsed.append(
                McpToolDef(
                    name=str(item["name"]),
                    description=str(item.get("description") or ""),
                    input_schema=dict(item.get("inputSchema") or {}),
                    bridge_name=self.bridge_name,
                    bridge_id=self.bridge_id,
                )
            )
        self.tools = parsed
        return parsed

    async def call_tool(
        self,
        name: str,
        arguments: dict[str, Any] | None = None,
        *,
        timeout_sec: float | None = None,
    ) -> dict[str, Any]:
        """Invoke a remote MCP tool on this bridge and return structured result text/data."""
        resp = await self._rpc(
            "tools/call",
            {"name": name, "arguments": arguments or {}},
            timeout_sec=timeout_sec or self.config.request_timeout_sec,
        )
        if "error" in resp:
            err = resp["error"]
            return {"isError": True, "error": err.get("message", str(err))}

        result = resp.get("result") or {}
        content = result.get("content") or []
        texts = [
            str(block.get("text", ""))
            for block in content
            if isinstance(block, dict) and block.get("type") == "text"
        ]
        joined = "\n".join(t for t in texts if t).strip()
        is_error = bool(result.get("isError", False))

        # Preserve structured JSON payloads if the tool returned serialized JSON
        parsed_data: Any = None
        if joined:
            try:
                parsed_data = json.loads(joined)
            except json.JSONDecodeError:
                parsed_data = None

        payload: dict[str, Any] = {
            "bridge": self.bridge_name,
            "bridge_id": self.bridge_id,
            "isError": is_error,
        }
        if parsed_data is not None:
            payload["data"] = parsed_data
        else:
            payload["text"] = joined or json.dumps(result)
        return payload

    async def close(self) -> None:
        self._closed = True
        self.connected = False
        if self._sse_task is not None and not self._sse_task.done():
            self._sse_task.cancel()
            try:
                await self._sse_task
            except asyncio.CancelledError:
                pass
        for fut in self._pending.values():
            if not fut.done():
                fut.cancel()
        self._pending.clear()
        if not self._external_http:
            await self._http.aclose()

    def status_summary(self) -> dict[str, Any]:
        return {
            **self.config.redacted(),
            "bridge_id": self.bridge_id,
            "bridge_name": self.bridge_name,
            "connected": self.connected,
            "tool_count": len(self.tools),
            "last_error": self.last_error,
        }

    async def _rpc(
        self, method: str, params: dict[str, Any], *, timeout_sec: float = 30.0
    ) -> dict[str, Any]:
        if not self._message_url:
            raise RuntimeError(f"Bridge '{self.config.name}' SSE endpoint not initialized")
        req_id = self._next_id
        self._next_id += 1
        loop = asyncio.get_running_loop()
        fut: asyncio.Future[dict[str, Any]] = loop.create_future()
        self._pending[req_id] = fut

        body = json.dumps(
            {"jsonrpc": "2.0", "id": req_id, "method": method, "params": params},
            separators=(",", ":"),
        ).encode("utf-8")
        headers = {
            "Content-Type": "application/json",
            **self._auth_headers("POST", self._message_url, body),
        }
        try:
            res = await self._http.post(
                self._message_url,
                content=body,
                headers=headers,
                timeout=timeout_sec,
            )
            if res.status_code >= 400:
                raise RuntimeError(
                    f"Bridge '{self.config.name}' HTTP {res.status_code} on {method}: {res.text[:200]}"
                )
            return await asyncio.wait_for(fut, timeout=timeout_sec)
        finally:
            self._pending.pop(req_id, None)

    async def _notify(self, method: str, params: dict[str, Any]) -> None:
        if not self._message_url:
            return
        body = json.dumps(
            {"jsonrpc": "2.0", "method": method, "params": params},
            separators=(",", ":"),
        ).encode("utf-8")
        headers = {
            "Content-Type": "application/json",
            **self._auth_headers("POST", self._message_url, body),
        }
        await self._http.post(self._message_url, content=body, headers=headers, timeout=15.0)

    async def _sse_loop(self) -> None:
        sse_url = f"{self.base_url}/mcp_server/sse"
        try:
            headers = {
                "Accept": "text/event-stream",
                **self._auth_headers("GET", sse_url, None),
            }
            async with self._http.stream("GET", sse_url, headers=headers) as response:
                if response.status_code >= 400:
                    body = await response.aread()
                    self.last_error = f"HTTP {response.status_code}: {body.decode('utf-8', 'replace')[:200]}"
                    raise RuntimeError(self.last_error)

                event_name = "message"
                data_lines: list[str] = []

                async for line in response.aiter_lines():
                    if self._closed:
                        break
                    if line == "":
                        if data_lines:
                            await self._handle_sse_event(event_name, "\n".join(data_lines))
                            data_lines = []
                            event_name = "message"
                        continue
                    if line.startswith(":"):
                        continue
                    if line.startswith("event:"):
                        event_name = line[len("event:") :].strip()
                    elif line.startswith("data:"):
                        data_lines.append(line[len("data:") :].strip())
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            self.last_error = str(exc)
            logger.warning("Bridge '%s' SSE stream ended: %s", self.config.name, exc)
        finally:
            self.connected = False
            for fut in list(self._pending.values()):
                if not fut.done():
                    fut.set_exception(ConnectionError(f"Bridge '{self.config.name}' SSE disconnected"))

    async def _handle_sse_event(self, event_name: str, data: str) -> None:
        if event_name == "endpoint":
            target = urljoin(f"{self.base_url}/", data.lstrip("/")) if not data.startswith("http") else data
            if not _same_origin(self.base_url, target):
                raise RuntimeError(f"Rejected cross-origin SSE message endpoint: {target}")
            self._message_url = target
            self._endpoint_ready.set()
            return

        if event_name != "message":
            return

        try:
            msg = json.loads(data)
        except json.JSONDecodeError:
            logger.debug("Ignoring non-JSON SSE message from bridge '%s'", self.config.name)
            return

        if not isinstance(msg, dict):
            return

        if "id" in msg and msg["id"] in self._pending:
            fut = self._pending[msg["id"]]
            if not fut.done():
                fut.set_result(msg)
            return

        method = msg.get("method")
        if isinstance(method, str) and method.startswith("notifications/"):
            params = msg.get("params") or {}
            if self._on_push is not None and isinstance(params, dict):
                try:
                    await self._on_push(self.bridge_name, method, params)
                except Exception as exc:
                    logger.warning("Push notification handler error (%s): %s", method, exc)
