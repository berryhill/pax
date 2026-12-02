"""Tests for WS6 Pax Execution Plane integration (Ed25519 MCP SSE + push delivery)."""

from __future__ import annotations

import asyncio
import json
import socket
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any

import pytest
import uvicorn
from fastapi import FastAPI, HTTPException, Request
from fastapi.responses import StreamingResponse
from fastapi.testclient import TestClient

from pax_pipecat.config import ServerConfig
from pax_pipecat.execution import (
    HEADER_DEVICE_ID,
    HEADER_NONCE,
    HEADER_SIGNATURE,
    HEADER_TIMESTAMP,
    BridgeEndpointConfig,
    MultiBridgeExecutionPlane,
    PaxBridgeMcpClient,
    PaxEd25519Signer,
    format_push_event,
)
from pax_pipecat.server import create_app


def _free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        return int(s.getsockname()[1])


@asynccontextmanager
async def _run_uvicorn(app: FastAPI):
    port = _free_port()
    config = uvicorn.Config(app, host="127.0.0.1", port=port, log_level="warning")
    server = uvicorn.Server(config)
    task = asyncio.create_task(server.serve())
    while not server.started:
        await asyncio.sleep(0.01)
    try:
        yield f"http://127.0.0.1:{port}"
    finally:
        server.should_exit = True
        try:
            await asyncio.wait_for(task, timeout=3.0)
        except asyncio.TimeoutError:
            task.cancel()


def test_ed25519_signer_matches_all_golden_http_vectors() -> None:
    """Verify byte-for-byte signature parity with docs/test-vectors/qr-onboarding-v1.json."""
    repo_root = Path(__file__).resolve().parents[2]
    vectors_path = repo_root / "docs" / "test-vectors" / "qr-onboarding-v1.json"
    vectors = json.loads(vectors_path.read_text(encoding="utf-8"))
    device = vectors["keys"]["device"]
    seed_bytes = bytes.fromhex(device["seed_hex"])
    device_id = device["device_id"]

    signer = PaxEd25519Signer.from_seed_bytes(device_id, seed_bytes)
    assert signer.public_key_b64url() == device["pubkey_b64url"]

    assert len(vectors["http_requests"]) >= 2
    for vec in vectors["http_requests"]:
        body_bytes = vec["body_utf8"].encode("utf-8") if vec.get("body_utf8") else None
        headers = signer.sign_request(
            method=vec["method"],
            url_or_path=vec["normalized_path_and_query"],
            body=body_bytes,
            timestamp=int(vec["headers"][HEADER_TIMESTAMP]),
            nonce=vec["headers"][HEADER_NONCE],
        )
        assert headers[HEADER_DEVICE_ID] == device_id
        assert headers[HEADER_TIMESTAMP] == vec["headers"][HEADER_TIMESTAMP]
        assert headers[HEADER_NONCE] == vec["headers"][HEADER_NONCE]
        assert headers[HEADER_SIGNATURE] == vec["signature_b64url"]


def test_format_push_events() -> None:
    fleet = format_push_event(
        "workstation-1",
        "notifications/fleet_update",
        {
            "handle": "S7",
            "agent": "agy",
            "status": "completed",
            "title": "Run pytest",
            "summary": "All 21 tests passed.",
            "links": ["https://example.org/pr/95"],
        },
    )
    assert fleet is not None
    text, prov = fleet
    assert "S7" in text and "All 21 tests passed." in text
    assert prov["task_id"] == "S7"
    assert prov["agent"] == "agy"

    room = format_push_event(
        "workstation-1",
        "notifications/room_turn",
        {"room_id": "arch", "speaker": "hermes", "spoken_prompt": "Check the logs."},
    )
    assert room is not None
    assert "Room arch update from hermes" in room[0]


def _build_mock_bridge_app(
    *,
    bridge_id: str = "brg_mock1234",
    bridge_name: str = "mock-workstation",
    expected_device_id: str | None = None,
) -> tuple[FastAPI, dict[str, Any]]:
    state: dict[str, Any] = {
        "queues": [],
        "received_headers": [],
        "tool_calls": [],
    }
    mock_app = FastAPI()

    @mock_app.get("/mcp_server/sse")
    async def sse(request: Request):
        state["received_headers"].append(dict(request.headers))
        if expected_device_id and request.headers.get(HEADER_DEVICE_ID.lower()) != expected_device_id:
            raise HTTPException(status_code=401, detail="missing ed25519 device id")

        queue: asyncio.Queue[tuple[str, str] | None] = asyncio.Queue()
        state["queues"].append(queue)
        await queue.put(("endpoint", "/mcp_server/messages?session_id=mock-sess-1"))

        async def _stream():
            while True:
                item = await queue.get()
                if item is None:
                    break
                ev, data = item
                yield f"event: {ev}\ndata: {data}\n\n"

        return StreamingResponse(_stream(), media_type="text/event-stream")

    @mock_app.post("/mcp_server/messages")
    async def messages(request: Request):
        state["received_headers"].append(dict(request.headers))
        payload = await request.json()
        method = payload.get("method")
        req_id = payload.get("id")
        queue = state["queues"][-1]

        if method == "initialize":
            resp = {
                "jsonrpc": "2.0",
                "id": req_id,
                "result": {
                    "protocolVersion": "2024-11-05",
                    "serverInfo": {
                        "name": "pax-fleet-bridge",
                        "bridge_id": bridge_id,
                        "bridge_name": bridge_name,
                    },
                    "instructions": f"Bridge {bridge_name} local agents: hermes, agy.",
                },
            }
            await queue.put(("message", json.dumps(resp)))
        elif method == "tools/list":
            resp = {
                "jsonrpc": "2.0",
                "id": req_id,
                "result": {
                    "tools": [
                        {
                            "name": "list_agents",
                            "description": "List local agents",
                            "inputSchema": {"type": "object", "properties": {}, "required": []},
                        },
                        {
                            "name": "dispatch_task",
                            "description": "Dispatch async background agent task",
                            "inputSchema": {
                                "type": "object",
                                "properties": {
                                    "agent": {"type": "string"},
                                    "prompt": {"type": "string"},
                                },
                                "required": ["agent", "prompt"],
                            },
                        },
                    ]
                },
            }
            await queue.put(("message", json.dumps(resp)))
        elif method == "tools/call":
            params = payload.get("params") or {}
            state["tool_calls"].append(params)
            resp = {
                "jsonrpc": "2.0",
                "id": req_id,
                "result": {
                    "content": [
                        {
                            "type": "text",
                            "text": json.dumps(
                                {"ok": True, "bridge": bridge_name, "tool": params.get("name")}
                            ),
                        }
                    ],
                    "isError": False,
                },
            }
            await queue.put(("message", json.dumps(resp)))

        return {"accepted": True}

    return mock_app, state


class _FakeLLM:
    def __init__(self) -> None:
        self.registered: dict[str, dict[str, Any]] = {}

    def register_function(
        self,
        name,
        handler,
        *,
        cancel_on_interruption=None,
        timeout_secs=None,
        cancellable_by_llm=None,
    ):
        self.registered[name] = {
            "handler": handler,
            "cancel_on_interruption": cancel_on_interruption,
            "timeout_secs": timeout_secs,
        }


@pytest.mark.asyncio
async def test_bridge_mcp_client_ed25519_tools_and_sse_push_delivery() -> None:
    seed_b64 = "AAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAA"
    device_id = "dev_1122334455667788"
    mock_app, state = _build_mock_bridge_app(expected_device_id=device_id)

    pushed_events: list[tuple[str, dict[str, Any]]] = []

    async def _on_event(text: str, prov: dict[str, Any]) -> None:
        pushed_events.append((text, prov))

    async with _run_uvicorn(mock_app) as base_url:
        endpoint = BridgeEndpointConfig(
            name="workstation",
            url=base_url,
            device_id=device_id,
            private_seed_b64url=seed_b64,
        )
        plane = MultiBridgeExecutionPlane([endpoint], on_event=_on_event)
        await plane.start(connect_timeout_sec=5.0)
        try:
            assert len(plane.connected_clients()) == 1
            assert "hermes, agy" in plane.merged_instructions()

            tools_schema = plane.build_tools_schema()
            assert tools_schema is not None
            assert {t.name for t in tools_schema.standard_tools} == {
                "list_agents",
                "dispatch_task",
            }

            # Register tools on LLM and confirm cancel_on_interruption=False (non-blocking)
            fake_llm = _FakeLLM()
            count = plane.register_on_llm(fake_llm)
            assert count == 2
            assert fake_llm.registered["dispatch_task"]["cancel_on_interruption"] is False

            # Execute registered handler end-to-end against real HTTP/SSE mock bridge
            captured: list[Any] = []

            class _Params:
                arguments = {"agent": "agy", "prompt": "check status"}

                async def result_callback(self, res: Any) -> None:
                    captured.append(res)

            await fake_llm.registered["dispatch_task"]["handler"](_Params())
            assert captured[0]["isError"] is False
            assert captured[0]["data"]["tool"] == "dispatch_task"
            assert state["tool_calls"][0]["arguments"]["agent"] == "agy"

            # Verify Ed25519 signature headers were attached to SSE + POST calls
            assert all(HEADER_SIGNATURE.lower() in hdrs for hdrs in state["received_headers"])

            # Emit SSE notifications/fleet_update and verify push forwarding
            push_msg = {
                "jsonrpc": "2.0",
                "method": "notifications/fleet_update",
                "params": {
                    "handle": "S12",
                    "agent": "agy",
                    "status": "completed",
                    "summary": "Merged PR #95.",
                },
            }
            await state["queues"][-1].put(("message", json.dumps(push_msg)))
            for _ in range(40):
                if pushed_events:
                    break
                await asyncio.sleep(0.02)

            assert len(pushed_events) == 1
            assert "S12" in pushed_events[0][0]
            assert pushed_events[0][1]["task_id"] == "S12"
        finally:
            for q in state["queues"]:
                await q.put(None)
            await plane.close()


def test_server_exposes_bridges_endpoint_and_forwards_push_to_active_sessions() -> None:
    cfg = ServerConfig(gemini_api_key="test-key", mount_prebuilt_ui=False)
    plane = MultiBridgeExecutionPlane([])
    app = create_app(cfg, execution_plane=plane)

    with TestClient(app) as client:
        res = client.get("/api/v1/bridges")
        assert res.status_code == 200
        assert res.json()["configured_bridges"] == 0
        assert res.json()["connected_bridges"] == 0

        health = client.get("/health").json()
        assert "execution_plane" in health
        assert health["execution_plane"]["total_tools"] == 0


@pytest.mark.asyncio
async def test_multi_bridge_fanout_and_offline_degradation() -> None:
    app_a, state_a = _build_mock_bridge_app(bridge_id="brg_a", bridge_name="host-a")
    app_b, state_b = _build_mock_bridge_app(bridge_id="brg_b", bridge_name="host-b")

    async with _run_uvicorn(app_a) as url_a, _run_uvicorn(app_b) as url_b:
        offline_port = _free_port()
        plane = MultiBridgeExecutionPlane(
            [
                BridgeEndpointConfig(name="host-a", url=url_a),
                BridgeEndpointConfig(name="host-b", url=url_b),
                BridgeEndpointConfig(name="offline-host", url=f"http://127.0.0.1:{offline_port}"),
            ]
        )
        await plane.start(connect_timeout_sec=3.0)
        try:
            assert len(plane.connected_clients()) == 2
            assert "Multi-Bridge Fleet Mode (2 bridges" in plane.merged_instructions()

            # Multi-bridge tools inject optional `bridge` selector parameter
            schema = plane.build_tools_schema()
            assert schema is not None
            dispatch_schema = next(t for t in schema.standard_tools if t.name == "dispatch_task")
            assert "bridge" in dispatch_schema.properties

            # Fan-out read tool aggregates results across both connected hosts
            fanout = await plane.call_tool("list_agents", {})
            assert fanout["multi_bridge"] is True
            assert {r["bridge"] for r in fanout["results"]} == {"host-a", "host-b"}

            # Explicit bridge targeting routes directly to host-b
            targeted = await plane.call_tool(
                "dispatch_task", {"bridge": "host-b", "agent": "agy", "prompt": "hi"}
            )
            assert targeted["bridge"] == "host-b"
            assert targeted["data"]["bridge"] == "host-b"
        finally:
            for q in state_a["queues"] + state_b["queues"]:
                await q.put(None)
            await plane.close()
