"""Tests for POST /api/v1/chat/stream streaming local text-chat endpoint (#151)."""

from __future__ import annotations

import asyncio
import json
import secrets
import time
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient

from fleet_bridge.adapters import AgentAdapter, AgentInfo
from fleet_bridge.chat_stream import (
    ChatStreamRequest,
    chunk_text_for_stream,
    stream_chat_events,
)
from fleet_bridge.config import BridgeConfig
from fleet_bridge.memory import Memory
from fleet_bridge.pairing import create_pairing_session
from fleet_bridge.protocol import (
    HEADER_DEVICE_ID,
    HEADER_NONCE,
    HEADER_SIGNATURE,
    HEADER_TIMESTAMP,
    b64url_encode,
    body_sha256_hex,
    canonical_http_request,
    canonical_pair_request,
    derive_device_id,
    ed25519_keypair_from_seed,
    ed25519_sign,
)
from fleet_bridge.server import create_app


class _FakeStreamingAdapter(AgentAdapter):
    def __init__(
        self,
        name: str = "hermes",
        *,
        available: bool = True,
        response_text: str = "Local bridge reply.",
        delay_sec: float = 0.0,
        steps: list[str] | None = None,
        stream_deltas: list[str] | None = None,
        fail_with: Exception | None = None,
    ) -> None:
        self.info = AgentInfo(
            name=name,
            kind=name,
            description=f"Fake {name} adapter",
            available=available,
        )
        self.response_text = response_text
        self.delay_sec = delay_sec
        self.steps = steps or []
        self.stream_deltas = stream_deltas
        self.fail_with = fail_with
        self.seen_prompts: list[str] = []
        self.cancelled = False

    async def run(
        self,
        prompt: str,
        on_progress=None,
        skills=None,
        workdir=None,
        conversation_id=None,
        on_conversation_id=None,
        on_delta=None,
    ) -> str:
        self.seen_prompts.append(prompt)
        try:
            if on_conversation_id is not None:
                await on_conversation_id(conversation_id or "conv-local-1")
            for step in self.steps:
                if on_progress is not None:
                    await on_progress(step)
            if self.delay_sec > 0:
                await asyncio.sleep(self.delay_sec)
            if self.fail_with is not None:
                raise self.fail_with
            if self.stream_deltas and on_delta is not None:
                for chunk in self.stream_deltas:
                    await on_delta(chunk)
                return "".join(self.stream_deltas)
            return self.response_text
        except asyncio.CancelledError:
            self.cancelled = True
            raise


def _parse_sse(raw: str) -> list[tuple[str, dict[str, Any]]]:
    events: list[tuple[str, dict[str, Any]]] = []
    for block in raw.strip().split("\n\n"):
        if not block.strip():
            continue
        event_name = "message"
        data_lines: list[str] = []
        for line in block.splitlines():
            if line.startswith("event:"):
                event_name = line.split(":", 1)[1].strip()
            elif line.startswith("data:"):
                data_lines.append(line.split(":", 1)[1].strip())
        if data_lines:
            events.append((event_name, json.loads("\n".join(data_lines))))
    return events


def _pair_and_sign(client: TestClient, body_bytes: bytes, path: str = "/api/v1/chat/stream") -> dict[str, str]:
    app = client.app
    session = create_pairing_session(
        identity=app.state.identity,
        registry=app.state.device_registry,
        bridge_name="test-bridge",
        bridge_url="https://bridge.example.ts.net:8765",
    )
    seed, pub = ed25519_keypair_from_seed(secrets.token_bytes(32))
    pub_b64 = b64url_encode(pub)
    dev_id = derive_device_id(pub)
    ts = int(time.time())
    nonce = b64url_encode(secrets.token_bytes(16))
    pair_canonical = canonical_pair_request(
        device_id=dev_id,
        device_name="Chrome Extension",
        pubkey=pub_b64,
        token=session.payload.token,
        timestamp=ts,
        nonce=nonce,
    )
    resp = client.post(
        "/pair/complete",
        json={
            "v": 1,
            "device_id": dev_id,
            "device_name": "Chrome Extension",
            "pubkey": pub_b64,
            "token": session.payload.token,
            "timestamp": ts,
            "nonce": nonce,
            "signature": ed25519_sign(seed, pair_canonical.encode("utf-8")),
        },
    )
    assert resp.status_code == 200, resp.text

    req_ts = int(time.time())
    req_nonce = b64url_encode(secrets.token_bytes(16))
    canonical = canonical_http_request(
        method="POST",
        path_and_query=path,
        body_sha256=body_sha256_hex(body_bytes),
        timestamp=req_ts,
        nonce=req_nonce,
        device_id=dev_id,
    )
    return {
        HEADER_DEVICE_ID: dev_id,
        HEADER_TIMESTAMP: str(req_ts),
        HEADER_NONCE: req_nonce,
        HEADER_SIGNATURE: ed25519_sign(seed, canonical.encode("utf-8")),
        "Content-Type": "application/json",
    }


def _make_app_with_fake_adapter(tmp_path: Path, adapter: _FakeStreamingAdapter, *, bearer_token: str = "chat-secret"):
    cfg = BridgeConfig(
        host="127.0.0.1",
        port=8765,
        bearer_token=bearer_token,
        data_dir=tmp_path,
        mcp_servers_file=tmp_path / "no-mcp.json",
    )
    app = create_app(cfg)

    # Prime default pool and inject fake adapter cleanly
    pool_jobs, _, _ = app.state.get_manager("chat-test", False)
    pool_jobs.refresh_adapters({adapter.info.name: adapter})
    return app, cfg


def test_chat_stream_requires_auth_and_validates_payload(tmp_path: Path):
    adapter = _FakeStreamingAdapter()
    app, _ = _make_app_with_fake_adapter(tmp_path, adapter)
    client = TestClient(app)

    assert client.get("/health").json()["chat_stream_enabled"] is True

    # Fail-closed without auth
    assert client.post("/api/v1/chat/stream", json={"message": "hello"}).status_code == 401

    headers = {"Authorization": "Bearer chat-secret"}
    # Empty message -> 422
    assert client.post("/api/v1/chat/stream", headers=headers, json={"message": "   "}).status_code == 422
    # Unknown agent -> 404
    assert (
        client.post("/api/v1/chat/stream", headers=headers, json={"message": "hi", "agent": "ghost"}).status_code
        == 404
    )


def test_chat_stream_ed25519_streams_tool_deltas_and_persists_memory(tmp_path: Path):
    adapter = _FakeStreamingAdapter(
        name="hermes",
        steps=["Inspecting repo", "Running check"],
        stream_deltas=["Hello ", "from ", "local bridge!"],
    )
    app, _ = _make_app_with_fake_adapter(tmp_path, adapter)
    app.state.memory.put("default", "seed", "fact", "User prefers concise Rust code", source="chrome")
    client = TestClient(app)

    payload = {
        "message": "Explain the local runtime",
        "thread_id": "browser-thread-1",
        "context": "Active tab: https://example.dev/docs",
        "history": [{"role": "user", "text": "Earlier question"}],
        "source": "chrome",
    }
    body_bytes = json.dumps(payload).encode("utf-8")
    headers = _pair_and_sign(client, body_bytes)

    resp = client.post("/api/v1/chat/stream", content=body_bytes, headers=headers)
    assert resp.status_code == 200
    assert resp.headers["content-type"].startswith("text/event-stream")

    events = _parse_sse(resp.text)
    names = [name for name, _ in events]
    assert names[0] == "meta"
    assert "tool" in names
    assert "delta" in names
    assert names[-1] == "done"

    deltas = [data["text"] for name, data in events if name == "delta"]
    assert "".join(deltas) == "Hello from local bridge!"

    done_payload = events[-1][1]
    assert done_payload["agent"] == "hermes"
    assert done_payload["thread_id"] == "browser-thread-1"
    assert done_payload["conversation_id"] == "conv-local-1"
    assert done_payload["text"] == "Hello from local bridge!"
    assert done_payload["incognito"] is False

    # Prompt included bridge memory briefing + attached context + history
    assert len(adapter.seen_prompts) == 1
    seen = adapter.seen_prompts[0]
    assert "User prefers concise Rust code" in seen
    assert "https://example.dev/docs" in seen
    assert "Earlier question" in seen
    assert "Explain the local runtime" in seen

    # Turns persisted into bridge memory
    rows = app.state.memory.rows("default", session_id="browser-thread-1")
    contents = [r["content"] for r in rows]
    assert any("Explain the local runtime" in c for c in contents)
    assert any("Hello from local bridge!" in c for c in contents)


def test_chat_stream_incognito_skips_memory_injection_and_writes(tmp_path: Path):
    adapter = _FakeStreamingAdapter(name="hermes", response_text="Private reply.")
    cfg = BridgeConfig(
        host="127.0.0.1",
        port=8765,
        bearer_token="incog-secret",
        data_dir=tmp_path,
        mcp_servers_file=tmp_path / "no-mcp.json",
    )
    app = create_app(cfg)
    app.state.memory.put("default", "seed", "fact", "Secret remembered fact", source="chrome")
    # Inject fake adapter on the ephemeral pool for this incognito thread_id
    incog_pool, _, _ = app.state.get_manager("incog-thread-9", True)
    incog_pool.refresh_adapters({"hermes": adapter})

    client = TestClient(app)
    resp = client.post(
        "/api/v1/chat/stream",
        headers={
            "Authorization": "Bearer incog-secret",
            "X-Fleet-Incognito": "1",
            "X-Pax-Client": "chrome",
        },
        json={"message": "Do not store this", "thread_id": "incog-thread-9"},
    )
    assert resp.status_code == 200
    events = _parse_sse(resp.text)
    assert events[0][1]["incognito"] is True
    assert events[-1][0] == "done"
    assert events[-1][1]["text"] == "Private reply."

    # Zero memory briefing injected into prompt
    assert len(adapter.seen_prompts) == 1
    assert "Secret remembered fact" not in adapter.seen_prompts[0]

    # Zero turns written for the incognito thread
    assert app.state.memory.rows("default", session_id="incog-thread-9") == []


def test_chat_stream_timeout_cancels_adapter_and_emits_error(tmp_path: Path):
    adapter = _FakeStreamingAdapter(name="hermes", delay_sec=5.0, response_text="Never reached")
    app, _ = _make_app_with_fake_adapter(tmp_path, adapter)
    client = TestClient(app)

    resp = client.post(
        "/api/v1/chat/stream",
        headers={"Authorization": "Bearer chat-secret"},
        json={"message": "Take too long", "timeout_sec": 0.1},
    )
    assert resp.status_code == 200
    events = _parse_sse(resp.text)
    assert any(name == "error" and data.get("code") == "timeout" for name, data in events)
    assert adapter.cancelled is True


@pytest.mark.asyncio
async def test_chat_stream_client_disconnect_cancels_adapter(tmp_path: Path):
    adapter = _FakeStreamingAdapter(name="hermes", delay_sec=5.0)
    memory = Memory(tmp_path)
    cfg = BridgeConfig(host="127.0.0.1", port=8765, data_dir=tmp_path)
    calls = 0

    async def disconnected_after_two_polls() -> bool:
        nonlocal calls
        calls += 1
        return calls >= 2

    emitted: list[str] = []
    async for chunk in stream_chat_events(
        req=ChatStreamRequest(message="Long task", thread_id="disc-1"),
        adapter=adapter,
        cfg=cfg,
        memory=memory,
        namespace="default",
        turn_source="chrome",
        incognito=False,
        bridge_id="brg_test",
        bridge_name="test-bridge",
        is_disconnected=disconnected_after_two_polls,
        poll_interval_sec=0.05,
    ):
        emitted.append(chunk)

    assert all(chunk.startswith("event: meta\n") for chunk in emitted)
    assert adapter.cancelled is True
    assert memory.rows("default", session_id="disc-1") == []


def test_chunk_text_for_stream_reconstructs_exact_output():
    sample = ("Paragraph one with words.\n" * 20).strip()
    chunks = chunk_text_for_stream(sample, chunk_size=80)
    assert len(chunks) > 2
    assert "".join(chunks) == sample
