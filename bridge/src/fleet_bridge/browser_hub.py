from __future__ import annotations

import asyncio
import base64
import collections
import hmac
import json
import logging
import os
import secrets
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from fastapi import WebSocket, WebSocketDisconnect

logger = logging.getLogger(__name__)

BROWSER_PROTOCOL_VERSION = "1.0"
DEFAULT_COMMAND_TIMEOUT_SEC = 30.0
HANDSHAKE_TIMEOUT_SEC = 10.0
MAX_RECENT_EVENTS = 200
MAX_SAVED_SCREENSHOTS = 50


class BrowserHubError(Exception):
    def __init__(
        self,
        code: str,
        message: str,
        *,
        status_code: int = 400,
        details: Any = None,
    ) -> None:
        super().__init__(message)
        self.code = code
        self.message = message
        self.status_code = status_code
        self.details = details

    def to_dict(self) -> dict[str, Any]:
        payload: dict[str, Any] = {"code": self.code, "message": self.message}
        if self.details is not None:
            payload["details"] = self.details
        return payload


@dataclass
class BrowserExtensionSession:
    client_id: str
    session_id: str
    websocket: WebSocket
    connected_at: float
    last_seen_at: float
    meta: dict[str, Any] = field(default_factory=dict)
    send_lock: asyncio.Lock = field(default_factory=asyncio.Lock)

    async def send_json(self, payload: dict[str, Any]) -> None:
        async with self.send_lock:
            await self.websocket.send_text(json.dumps(payload, separators=(",", ":")))

    def to_public_dict(self) -> dict[str, Any]:
        return {
            "clientId": self.client_id,
            "sessionId": self.session_id,
            "connectedAt": int(self.connected_at * 1000),
            "lastSeenAt": int(self.last_seen_at * 1000),
            "meta": self.meta,
        }


@dataclass
class ControllerSession:
    controller_id: str
    session_id: str
    websocket: WebSocket
    connected_at: float
    subscribe_events: bool = True
    send_lock: asyncio.Lock = field(default_factory=asyncio.Lock)

    async def send_json(self, payload: dict[str, Any]) -> None:
        async with self.send_lock:
            await self.websocket.send_text(json.dumps(payload, separators=(",", ":")))


@dataclass
class _PendingCommand:
    client_id: str
    method: str
    future: asyncio.Future[Any]


def _extract_ws_bearer(websocket: WebSocket) -> str:
    auth_header = websocket.headers.get("authorization", "")
    scheme, _, token = auth_header.partition(" ")
    if scheme.lower() == "bearer" and token:
        return token.strip()
    return (websocket.query_params.get("token") or "").strip()


def _is_loopback_host(host: str | None) -> bool:
    if not host:
        return False
    return host.strip().lower() in ("127.0.0.1", "::1", "localhost", "testclient")


def _verify_ws_token(
    *,
    expected_token: str,
    provided_token: str,
    bind_host: str,
    peer_host: str | None,
) -> bool:
    if expected_token:
        return bool(provided_token) and hmac.compare_digest(
            provided_token.encode("utf-8"),
            expected_token.encode("utf-8"),
        )
    return _is_loopback_host(bind_host) and _is_loopback_host(peer_host)


class BrowserHub:
    """Manages WebSocket connections from Pax Chrome Extensions and external controllers."""

    def __init__(
        self,
        *,
        bearer_token: str = "",
        bind_host: str = "127.0.0.1",
        screenshots_dir: Path | None = None,
        default_timeout_sec: float = DEFAULT_COMMAND_TIMEOUT_SEC,
    ) -> None:
        self.bearer_token = bearer_token
        self.bind_host = bind_host
        self.screenshots_dir = screenshots_dir
        self.default_timeout_sec = default_timeout_sec

        self._extensions: dict[str, BrowserExtensionSession] = {}
        self._controllers: dict[str, ControllerSession] = {}
        self._pending: dict[str, _PendingCommand] = {}
        self._recent_events: collections.deque[dict[str, Any]] = collections.deque(
            maxlen=MAX_RECENT_EVENTS
        )
        self._cmd_seq = 0

    def count(self) -> int:
        return len(self._extensions)

    def controller_count(self) -> int:
        return len(self._controllers)

    def list_clients(self) -> list[dict[str, Any]]:
        return [ext.to_public_dict() for ext in self._extensions.values()]

    def recent_events(self, limit: int = 50) -> list[dict[str, Any]]:
        clamped = max(1, min(int(limit), MAX_RECENT_EVENTS))
        items = list(self._recent_events)
        return items[-clamped:]

    def _resolve_extension(self, client_id: str | None = None) -> BrowserExtensionSession:
        if client_id:
            ext = self._extensions.get(client_id)
            if ext is None:
                raise BrowserHubError(
                    "CLIENT_NOT_FOUND",
                    f"Browser extension '{client_id}' is not connected",
                    status_code=503,
                )
            return ext

        if not self._extensions:
            raise BrowserHubError(
                "NO_CLIENT_CONNECTED",
                "No Pax browser extension is currently connected to the bridge",
                status_code=503,
            )

        return max(self._extensions.values(), key=lambda e: e.last_seen_at)

    async def _broadcast_event(self, payload: dict[str, Any]) -> None:
        self._recent_events.append(payload)
        dead: list[str] = []
        for sid, ctrl in list(self._controllers.items()):
            if not ctrl.subscribe_events:
                continue
            try:
                await ctrl.send_json(payload)
            except Exception:
                dead.append(sid)
        for sid in dead:
            self._controllers.pop(sid, None)

    def _fail_pending_for_client(self, client_id: str, reason: str) -> None:
        for cmd_id, pending in list(self._pending.items()):
            if pending.client_id == client_id:
                self._pending.pop(cmd_id, None)
                if not pending.future.done():
                    pending.future.set_exception(
                        BrowserHubError(
                            "CLIENT_DISCONNECTED",
                            f"Browser extension '{client_id}' disconnected while running '{pending.method}': {reason}",
                            status_code=503,
                        )
                    )

    async def send_command(
        self,
        method: str,
        params: dict[str, Any] | None = None,
        *,
        client_id: str | None = None,
        timeout_sec: float | None = None,
    ) -> Any:
        if not method or not isinstance(method, str):
            raise BrowserHubError("INVALID_PARAMS", "Command method must be a non-empty string", status_code=400)

        ext = self._resolve_extension(client_id)
        timeout = float(timeout_sec if timeout_sec is not None else self.default_timeout_sec)
        timeout = max(0.05, min(timeout, 300.0))

        self._cmd_seq += 1
        cmd_id = f"pax-cmd-{self._cmd_seq}-{secrets.token_hex(3)}"
        loop = asyncio.get_running_loop()
        fut: asyncio.Future[Any] = loop.create_future()
        self._pending[cmd_id] = _PendingCommand(
            client_id=ext.client_id,
            method=method,
            future=fut,
        )

        try:
            await ext.send_json(
                {
                    "type": "command",
                    "id": cmd_id,
                    "method": method,
                    "params": params or {},
                }
            )
        except Exception as exc:
            self._pending.pop(cmd_id, None)
            raise BrowserHubError(
                "SOCKET_CLOSED",
                f"Failed to send '{method}' to browser '{ext.client_id}': {exc}",
                status_code=503,
            ) from exc

        try:
            return await asyncio.wait_for(fut, timeout=timeout)
        except asyncio.TimeoutError as exc:
            self._pending.pop(cmd_id, None)
            raise BrowserHubError(
                "TIMEOUT",
                f"Browser command '{method}' timed out after {timeout:.1f}s",
                status_code=504,
            ) from exc

    def persist_screenshot_result(self, result: dict[str, Any], *, include_base64: bool = False) -> dict[str, Any]:
        """Save screenshot base64 payload to disk and trim bulky base64 from MCP output by default."""
        data_url = str(result.get("dataUrl") or "")
        raw_b64 = str(result.get("data") or "")
        if not raw_b64 and data_url.startswith("data:image/"):
            _, _, raw_b64 = data_url.partition(",")
        if not raw_b64:
            return result

        fmt = "jpeg" if result.get("format") == "jpeg" else "png"
        ext_name = "jpg" if fmt == "jpeg" else "png"
        raw_bytes = base64.b64decode(raw_b64)

        saved_path: str | None = None
        if self.screenshots_dir is not None:
            self.screenshots_dir.mkdir(parents=True, exist_ok=True)
            try:
                os.chmod(self.screenshots_dir, 0o700)
            except OSError:
                pass
            filename = f"shot-{int(time.time() * 1000)}-{secrets.token_hex(3)}.{ext_name}"
            target = self.screenshots_dir / filename
            fd = os.open(target, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
            with os.fdopen(fd, "wb") as fh:
                fh.write(raw_bytes)
            saved_path = str(target)

            # Prune older screenshots beyond retention cap
            try:
                existing = sorted(self.screenshots_dir.glob("shot-*"), key=lambda p: p.stat().st_mtime)
                for old in existing[:-MAX_SAVED_SCREENSHOTS]:
                    old.unlink(missing_ok=True)
            except OSError:
                pass

        compact: dict[str, Any] = {
            "tabId": result.get("tabId"),
            "format": fmt,
            "fullPage": bool(result.get("fullPage")),
            "via": result.get("via"),
            "bytes": len(raw_bytes),
        }
        if saved_path:
            compact["saved_path"] = saved_path
        if include_base64:
            compact["dataUrl"] = data_url or f"data:image/{fmt};base64,{raw_b64}"
        return compact

    async def handle_extension_ws(self, websocket: WebSocket) -> None:
        await websocket.accept()
        peer_host = websocket.client.host if websocket.client else None
        header_or_query_token = _extract_ws_bearer(websocket)
        session_id = f"sess-ext-{secrets.token_hex(6)}"
        registered_client_id: str | None = None

        try:
            # First frame must be a valid hello handshake
            try:
                raw_first = await asyncio.wait_for(websocket.receive_text(), timeout=HANDSHAKE_TIMEOUT_SEC)
            except asyncio.TimeoutError:
                await websocket.send_text(
                    json.dumps(
                        {
                            "type": "error",
                            "error": {"code": "TIMEOUT", "message": "Timed out waiting for hello handshake"},
                        }
                    )
                )
                await websocket.close(code=4008, reason="Handshake timeout")
                return

            try:
                first_msg = json.loads(raw_first)
            except Exception:
                await websocket.send_text(
                    json.dumps(
                        {
                            "type": "error",
                            "error": {"code": "INVALID_MESSAGE", "message": "Malformed JSON handshake"},
                        }
                    )
                )
                await websocket.close(code=4000, reason="Malformed JSON")
                return

            if not isinstance(first_msg, dict) or first_msg.get("type") != "hello":
                await websocket.send_text(
                    json.dumps(
                        {
                            "type": "error",
                            "error": {"code": "INVALID_MESSAGE", "message": "First message must be hello"},
                        }
                    )
                )
                await websocket.close(code=4000, reason="Expected hello")
                return

            provided_token = str(first_msg.get("token") or "").strip() or header_or_query_token
            if not _verify_ws_token(
                expected_token=self.bearer_token,
                provided_token=provided_token,
                bind_host=self.bind_host,
                peer_host=peer_host,
            ):
                await websocket.send_text(
                    json.dumps(
                        {
                            "type": "error",
                            "error": {"code": "UNAUTHORIZED", "message": "Invalid or missing bridge token"},
                        }
                    )
                )
                await websocket.close(code=4001, reason="Unauthorized")
                return

            client_id = str(first_msg.get("clientId") or f"pax-ext-{secrets.token_hex(4)}").strip()
            existing = self._extensions.get(client_id)
            if existing is not None and existing.websocket is not websocket:
                try:
                    await existing.websocket.close(code=4002, reason="Replaced by newer connection")
                except Exception:
                    pass

            now = time.time()
            meta = first_msg.get("meta") if isinstance(first_msg.get("meta"), dict) else {}
            session = BrowserExtensionSession(
                client_id=client_id,
                session_id=session_id,
                websocket=websocket,
                connected_at=now,
                last_seen_at=now,
                meta=meta,
            )
            self._extensions[client_id] = session
            registered_client_id = client_id

            await session.send_json(
                {
                    "type": "hello.ack",
                    "protocolVersion": BROWSER_PROTOCOL_VERSION,
                    "sessionId": session_id,
                    "clientId": client_id,
                    "serverTime": int(now * 1000),
                }
            )
            logger.info("Browser extension connected: %s (session=%s)", client_id, session_id)
            await self._broadcast_event(
                {
                    "type": "event",
                    "clientId": client_id,
                    "event": "bridge.clientConnected",
                    "ts": int(now * 1000),
                    "data": {"clientId": client_id, "sessionId": session_id, "meta": meta},
                }
            )

            while True:
                raw = await websocket.receive_text()
                try:
                    msg = json.loads(raw)
                except Exception:
                    await session.send_json(
                        {
                            "type": "error",
                            "error": {"code": "INVALID_MESSAGE", "message": "Malformed JSON message"},
                        }
                    )
                    continue

                if not isinstance(msg, dict):
                    continue

                session.last_seen_at = time.time()
                mtype = msg.get("type")

                if mtype == "ping":
                    await session.send_json({"type": "pong", "ts": msg.get("ts") or int(time.time() * 1000)})
                    continue

                if mtype == "response":
                    cmd_id = msg.get("id")
                    if isinstance(cmd_id, str):
                        pending = self._pending.pop(cmd_id, None)
                        if pending is not None and not pending.future.done():
                            if msg.get("ok"):
                                pending.future.set_result(msg.get("result"))
                            else:
                                err_obj = msg.get("error") if isinstance(msg.get("error"), dict) else {}
                                pending.future.set_exception(
                                    BrowserHubError(
                                        str(err_obj.get("code") or "COMMAND_FAILED"),
                                        str(err_obj.get("message") or "Browser extension command failed"),
                                        status_code=400,
                                        details=err_obj.get("details"),
                                    )
                                )
                    continue

                if mtype == "event":
                    await self._broadcast_event(
                        {
                            "type": "event",
                            "clientId": client_id,
                            "event": str(msg.get("event") or "unknown"),
                            "ts": msg.get("ts") or int(time.time() * 1000),
                            "data": msg.get("data"),
                        }
                    )
        except WebSocketDisconnect:
            pass
        except Exception as exc:
            logger.debug("Browser extension WS ended (%s): %s", registered_client_id or session_id, exc)
        finally:
            if registered_client_id:
                current = self._extensions.get(registered_client_id)
                if current is not None and current.websocket is websocket:
                    del self._extensions[registered_client_id]
                    self._fail_pending_for_client(registered_client_id, "Connection closed")
                    logger.info("Browser extension disconnected: %s", registered_client_id)
                    await self._broadcast_event(
                        {
                            "type": "event",
                            "clientId": registered_client_id,
                            "event": "bridge.clientDisconnected",
                            "ts": int(time.time() * 1000),
                            "data": {"clientId": registered_client_id},
                        }
                    )

    async def handle_controller_ws(self, websocket: WebSocket) -> None:
        await websocket.accept()
        peer_host = websocket.client.host if websocket.client else None
        header_or_query_token = _extract_ws_bearer(websocket)
        session_id = f"sess-ctrl-{secrets.token_hex(6)}"
        ctrl_session: ControllerSession | None = None
        inflight_tasks: set[asyncio.Task[None]] = set()

        async def _dispatch_controller_cmd(
            session_obj: ControllerSession,
            req_id: Any,
            method: str,
            params: dict[str, Any],
            client_id: str | None,
            timeout_sec: float,
        ) -> None:
            try:
                res = await self.send_command(
                    method,
                    params,
                    client_id=client_id,
                    timeout_sec=timeout_sec,
                )
                await session_obj.send_json({"type": "response", "id": req_id, "ok": True, "result": res})
            except BrowserHubError as exc:
                await session_obj.send_json({"type": "response", "id": req_id, "ok": False, "error": exc.to_dict()})
            except Exception as exc:
                logger.debug("Controller command send failed (%s): %s", method, exc)

        try:
            try:
                raw_first = await asyncio.wait_for(websocket.receive_text(), timeout=HANDSHAKE_TIMEOUT_SEC)
            except asyncio.TimeoutError:
                await websocket.close(code=4008, reason="Handshake timeout")
                return

            try:
                first_msg = json.loads(raw_first)
            except Exception:
                await websocket.close(code=4000, reason="Malformed JSON")
                return

            if not isinstance(first_msg, dict) or first_msg.get("type") != "hello":
                await websocket.send_text(
                    json.dumps(
                        {
                            "type": "error",
                            "error": {"code": "INVALID_MESSAGE", "message": "First message must be hello"},
                        }
                    )
                )
                await websocket.close(code=4000, reason="Expected hello")
                return

            provided_token = str(first_msg.get("token") or "").strip() or header_or_query_token
            if not _verify_ws_token(
                expected_token=self.bearer_token,
                provided_token=provided_token,
                bind_host=self.bind_host,
                peer_host=peer_host,
            ):
                await websocket.send_text(
                    json.dumps(
                        {
                            "type": "error",
                            "error": {"code": "UNAUTHORIZED", "message": "Invalid or missing bridge token"},
                        }
                    )
                )
                await websocket.close(code=4001, reason="Unauthorized")
                return

            controller_id = str(first_msg.get("clientId") or f"ctrl-{secrets.token_hex(4)}").strip()
            now = time.time()
            ctrl_session = ControllerSession(
                controller_id=controller_id,
                session_id=session_id,
                websocket=websocket,
                connected_at=now,
                subscribe_events=first_msg.get("subscribeEvents") is not False,
            )
            self._controllers[session_id] = ctrl_session

            await ctrl_session.send_json(
                {
                    "type": "hello.ack",
                    "protocolVersion": BROWSER_PROTOCOL_VERSION,
                    "sessionId": session_id,
                    "clientId": controller_id,
                    "serverTime": int(now * 1000),
                }
            )

            while True:
                raw = await websocket.receive_text()
                try:
                    msg = json.loads(raw)
                except Exception:
                    await ctrl_session.send_json(
                        {
                            "type": "error",
                            "error": {"code": "INVALID_MESSAGE", "message": "Malformed JSON message"},
                        }
                    )
                    continue

                if not isinstance(msg, dict):
                    continue

                mtype = msg.get("type")
                if mtype == "ping":
                    await ctrl_session.send_json({"type": "pong", "ts": msg.get("ts") or int(time.time() * 1000)})
                    continue

                if mtype == "command":
                    req_id = msg.get("id") or f"anon-{secrets.token_hex(4)}"
                    method = str(msg.get("method") or "")
                    params = msg.get("params") if isinstance(msg.get("params"), dict) else {}

                    if method == "bridge.clients":
                        await ctrl_session.send_json(
                            {"type": "response", "id": req_id, "ok": True, "result": {"clients": self.list_clients()}}
                        )
                        continue
                    if method == "bridge.ping":
                        await ctrl_session.send_json(
                            {
                                "type": "response",
                                "id": req_id,
                                "ok": True,
                                "result": {
                                    "pong": True,
                                    "serverTime": int(time.time() * 1000),
                                    "connectedClients": self.count(),
                                },
                            }
                        )
                        continue
                    if method == "bridge.subscribeEvents":
                        ctrl_session.subscribe_events = bool(params.get("enabled", True))
                        await ctrl_session.send_json(
                            {
                                "type": "response",
                                "id": req_id,
                                "ok": True,
                                "result": {"subscribeEvents": ctrl_session.subscribe_events},
                            }
                        )
                        continue

                    timeout_ms = msg.get("timeoutMs")
                    timeout_sec = float(timeout_ms) / 1000.0 if timeout_ms else self.default_timeout_sec
                    task = asyncio.create_task(
                        _dispatch_controller_cmd(
                            ctrl_session,
                            req_id,
                            method,
                            params,
                            msg.get("clientId"),
                            timeout_sec,
                        )
                    )
                    inflight_tasks.add(task)
                    task.add_done_callback(inflight_tasks.discard)
        except WebSocketDisconnect:
            pass
        except Exception as exc:
            logger.debug("Controller WS ended (%s): %s", session_id, exc)
        finally:
            for t in list(inflight_tasks):
                t.cancel()
            self._controllers.pop(session_id, None)

    async def shutdown(self) -> None:
        for ext in list(self._extensions.values()):
            try:
                await ext.websocket.close(code=1001, reason="Server shutting down")
            except Exception:
                pass
        for ctrl in list(self._controllers.values()):
            try:
                await ctrl.websocket.close(code=1001, reason="Server shutting down")
            except Exception:
                pass
        self._extensions.clear()
        self._controllers.clear()
        for cmd_id, pending in list(self._pending.items()):
            self._pending.pop(cmd_id, None)
            if not pending.future.done():
                pending.future.set_exception(
                    BrowserHubError("SERVER_SHUTDOWN", "Pax Bridge is shutting down", status_code=503)
                )
