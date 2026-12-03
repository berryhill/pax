"""Tests for WS8 (#89): recoverable Lane 2 session state, secret redaction, isolation & bridge sync."""

from __future__ import annotations

import base64
import json
import logging
import os
from pathlib import Path
from typing import Any

import httpx
import pytest
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
from fastapi.testclient import TestClient
from pipecat.frames.frames import (
    InterruptionFrame,
    LLMFullResponseEndFrame,
    LLMFullResponseStartFrame,
    LLMTextFrame,
    TranscriptionFrame,
    TTSTextFrame,
)
from pipecat.observers.base_observer import FramePushed
from pipecat.processors.frame_processor import FrameDirection, FrameProcessor

from pax_pipecat.auth import PaxAuthVerifier
from pax_pipecat.config import ServerConfig
from pax_pipecat.delegation.models import DelegationStatus, DelegationTaskRecord
from pax_pipecat.execution.bridge_client import BridgeEndpointConfig
from pax_pipecat.pipeline import build_session_bundle
from pax_pipecat.providers import (
    PrimaryS2SProvider,
    ProviderCapabilities,
    ProviderRegistry,
    SessionProviderSpec,
)
from pax_pipecat.server import create_app
from pax_pipecat.state import (
    BridgeMemorySyncClient,
    Lane2SessionStateRepository,
    SecretRedactingLogFilter,
    SessionAccessError,
    SessionStateObserver,
    redact_mapping,
    redact_text,
)


def _b64url(raw: bytes) -> str:
    return base64.urlsafe_b64encode(raw).decode("ascii").rstrip("=")


def _generate_ed25519_pair() -> tuple[str, str]:
    priv = Ed25519PrivateKey.generate()
    seed = priv.private_bytes_raw()
    pub = priv.public_key().public_bytes_raw()
    return _b64url(seed), _b64url(pub)


class _DummyProcessor(FrameProcessor):
    pass


class _StubProvider(PrimaryS2SProvider):
    provider_id = "stub_s2s"
    display_name = "Stub S2S"

    def __init__(self) -> None:
        self.last_spec: SessionProviderSpec | None = None

    def is_configured(self) -> bool:
        return True

    def default_model(self) -> str:
        return "stub-model"

    def default_voice(self) -> str:
        return "stub-voice"

    def supported_models(self) -> list[str]:
        return ["stub-model"]

    def capabilities(self, model: str | None = None) -> ProviderCapabilities:
        return ProviderCapabilities(
            supports_full_duplex=True,
            supports_video_stream=True,
            max_recommended_fps=2,
            supports_single_image=True,
            supports_native_tools=True,
            supports_context_injection=True,
            supports_voice_selection=True,
            supports_session_resumption=True,
        )

    def build_llm_service(self, spec: SessionProviderSpec) -> FrameProcessor:
        self.last_spec = spec
        return _DummyProcessor()


class _FakeWebRtcConnection:
    def __init__(self, pc_id: str = "pc-state-test") -> None:
        self.pc_id = pc_id
        self._handlers: dict[str, list[Any]] = {}

    def event_handler(self, name: str):
        def _decorator(fn):
            self._handlers.setdefault(name, []).append(fn)
            return fn

        return _decorator


class _FakeWebRtcHandler:
    def __init__(self) -> None:
        self.closed = False

    async def handle_web_request(self, *, request: Any, webrtc_connection_callback: Any) -> dict[str, Any]:
        conn = _FakeWebRtcConnection(pc_id="pc-recover-1")
        await webrtc_connection_callback(conn)
        return {"sdp": "v=0\r\n", "type": "answer", "pc_id": conn.pc_id}

    async def handle_patch_request(self, _req: Any) -> None:
        return None

    async def close(self) -> None:
        self.closed = True


def test_secret_redaction_and_log_filter() -> None:
    secret_text = (
        "Use Bearer eyJhbGciOiJIUzI1NiIsInR5cCI6IkpXVCJ9.eyJzdWIiOiIxMjM0NTY3ODkwIn0.abcDEF123456789 "
        "and api_key=sk-proj-superSecretKey123456 with https://alice:topsecret@example.com/db "
        "and -----BEGIN PRIVATE KEY-----\nMIIBVQIBADANBgkqh\n-----END PRIVATE KEY-----"
    )
    cleaned = redact_text(secret_text)
    assert "sk-proj-superSecretKey" not in cleaned
    assert "topsecret" not in cleaned
    assert "MIIBVQIBADANBgkqh" not in cleaned
    assert "eyJhbGciOiJIUzI1NiIsInR5cCI6IkpXVCJ9" not in cleaned
    assert "[redacted]" in cleaned

    redacted_map = redact_mapping(
        {
            "safe": "hello",
            "api_key": "AIzaSySecretValue12345678",
            "nested": {"note": "token=ghp_1234567890abcdef", "password": "pw"},
        }
    )
    assert redacted_map["safe"] == "hello"
    assert redacted_map["api_key"] == "[redacted]"
    assert redacted_map["nested"]["password"] == "[redacted]"
    assert "ghp_1234567890abcdef" not in redacted_map["nested"]["note"]

    filt = SecretRedactingLogFilter()
    rec = logging.LogRecord(
        name="pax_pipecat.test",
        level=logging.INFO,
        pathname=__file__,
        lineno=1,
        msg="Connected with Bearer %s",
        args=("secret-token-xyz12345",),
        exc_info=None,
    )
    assert filt.filter(rec) is True
    assert "secret-token-xyz12345" not in rec.getMessage()


def test_user_session_isolation_fts_incognito_and_ttl(tmp_path: Path) -> None:
    db_file = tmp_path / "lane2_state.sqlite3"
    repo = Lane2SessionStateRepository(db_file, ttl_days=7)
    try:
        assert (os.stat(db_file).st_mode & 0o777) == 0o600

        base_ts = 1_700_000_000.0
        repo.create_or_resume_session("sess-a", user_id="user-alice", provider_id="gemini_live", now=base_ts)
        t1 = repo.append_turn(
            "sess-a",
            role="user",
            text="Deploy the Blackwell GPU cluster with api_key=AIzaSySecret987654321",
            user_id="user-alice",
            created_at=base_ts + 1,
        )
        t2 = repo.append_turn(
            "sess-a",
            role="assistant",
            text="Blackwell cluster deployment plan is ready.",
            user_id="user-alice",
            created_at=base_ts + 2,
        )
        assert t1 is not None and t1["seq"] == 1
        assert t2 is not None and t2["seq"] == 2
        assert "AIzaSySecret987654321" not in t1["text"]

        repo.create_or_resume_session("sess-b", user_id="user-bob", provider_id="gemini_live", now=base_ts)
        repo.append_turn("sess-b", role="user", text="Bob private Blackwell note", user_id="user-bob", created_at=base_ts + 3)

        assert repo.get_session("sess-b", user_id="user-alice") is None
        with pytest.raises(SessionAccessError):
            repo.append_turn("sess-a", role="user", text="hijack", user_id="user-bob")
        with pytest.raises(SessionAccessError):
            repo.build_recovery_bundle("sess-a", user_id="user-bob")

        alice_hits = repo.search_turns("Blackwell", user_id="user-alice")
        assert len(alice_hits) == 2
        assert all(hit["user_id"] == "user-alice" for hit in alice_hits)

        bob_hits = repo.search_turns("Blackwell", user_id="user-bob")
        assert len(bob_hits) == 1
        assert bob_hits[0]["session_id"] == "sess-b"

        inc = repo.create_or_resume_session("sess-incog", user_id="user-alice", incognito=True)
        assert inc["persisted"] is False
        assert repo.append_turn("sess-incog", role="user", text="Secret whisper", user_id="user-alice") is None
        assert repo.record_visual_summary("sess-incog", summary="Private screen", user_id="user-alice") is None
        assert repo.get_session("sess-incog", user_id="user-alice") is None
        assert repo.search_turns("whisper", user_id="user-alice") == []

        vis = repo.record_visual_summary(
            "sess-a",
            summary="Whiteboard showing token=sk-live-secret99999999 architecture diagram",
            user_id="user-alice",
            source="glasses",
            capture_id="cap-1",
            width=640,
            height=480,
            created_at=base_ts + 4,
        )
        assert vis is not None
        assert "sk-live-secret99999999" not in vis["summary"]

        deleg_rec = DelegationTaskRecord(
            task_id="task-1",
            session_id="sess-a",
            specialist="gpu1_specialist",
            executed_specialist="cloud_reasoning",
            kind="cloud_openai",
            deployment_tier="cloud",
            status=DelegationStatus.SUCCEEDED,
            prompt="Check auth token=ghp_1234567890abcdef",
            result_text="Verified 2x RTX 5060 Ti topology.",
            created_at=base_ts + 5,
            finished_at=base_ts + 6,
            provenance={"fallback_used": True, "api_key": "must-redact"},
        )
        stored_deleg = repo.upsert_delegation_record(deleg_rec, user_id="user-alice")
        assert stored_deleg is not None
        assert "ghp_1234567890abcdef" not in stored_deleg["prompt"]
        assert stored_deleg["provenance"]["api_key"] == "[redacted]"

        purged = repo.purge_expired(now=base_ts + (8 * 86400.0))
        assert purged["turns_deleted"] == 3
        assert purged["visual_summaries_deleted"] == 1
        assert purged["delegation_records_deleted"] == 1
        assert purged["sessions_deleted"] == 2
        assert repo.list_sessions(user_id="user-alice") == []
    finally:
        repo.close()


@pytest.mark.asyncio
async def test_session_state_observer_and_crash_recovery_rehydrates_pipeline(tmp_path: Path) -> None:
    db_file = tmp_path / "checkpoint.sqlite3"
    repo1 = Lane2SessionStateRepository(db_file)
    repo1.create_or_resume_session("sess-crash", user_id="dev-1", provider_id="stub_s2s")

    observer = SessionStateObserver(session_id="sess-crash", user_id="dev-1", repository=repo1)
    src = _DummyProcessor()
    dst = _DummyProcessor()

    def _evt(frame: Any, first_push: bool = True) -> FramePushed:
        return FramePushed(
            source=src,
            destination=dst,
            frame=frame,
            direction=FrameDirection.DOWNSTREAM,
            timestamp=1,
            first_push=first_push,
        )

    await observer.on_push_frame(_evt(TranscriptionFrame(text="First turn before crash", user_id="dev-1", timestamp="1")))
    await observer.on_push_frame(_evt(TranscriptionFrame(text="First turn before crash", user_id="dev-1", timestamp="1"), first_push=False))
    await observer.on_push_frame(_evt(LLMFullResponseStartFrame()))
    await observer.on_push_frame(_evt(TTSTextFrame(text="Acknowledged, ", text_type="sentence")))
    await observer.on_push_frame(_evt(TTSTextFrame(text="tracking your cluster.", text_type="sentence")))
    await observer.on_push_frame(_evt(LLMFullResponseEndFrame()))
    await observer.on_push_frame(_evt(LLMTextFrame(text="Partial spoken before barge-in")))
    await observer.on_push_frame(_evt(InterruptionFrame()))
    repo1.close()

    repo2 = Lane2SessionStateRepository(db_file)
    try:
        recovery = repo2.build_recovery_bundle("sess-crash", user_id="dev-1")
        assert recovery.source == "local_sqlite"
        assert [t["text"] for t in recovery.turns] == [
            "First turn before crash",
            "Acknowledged, tracking your cluster.",
            "Partial spoken before barge-in",
        ]
        assert recovery.last_seq == 3

        stub = _StubProvider()
        bundle = build_session_bundle(
            _FakeWebRtcConnection("pc-rehydrate"),  # type: ignore[arg-type]
            ServerConfig(enable_silero_vad=False),
            "sess-crash",
            provider=stub,
            state_repository=repo2,
            recovery_bundle=recovery,
            user_id="dev-1",
            enable_silero_vad=False,
        )
        assert stub.last_spec is not None
        assert "<recovered_session>" in (stub.last_spec.system_instruction or "")
        assert "First turn before crash" in (stub.last_spec.system_instruction or "")
        assert any(isinstance(obs, SessionStateObserver) for obs in bundle.observers)
    finally:
        repo2.close()


@pytest.mark.asyncio
async def test_ed25519_bridge_sync_and_vastai_destroy_cold_boot_recovery() -> None:
    """Prove zero lost turns even when ephemeral Vast.ai local SQLite is completely destroyed."""
    seed_b64, pub_b64 = _generate_ed25519_pair()
    device_id = "dev_pipecat_vastai01"
    verifier = PaxAuthVerifier({device_id: pub_b64})

    bridge_records: list[dict[str, Any]] = []
    verified_requests = 0

    def _mock_bridge_handler(request: httpx.Request) -> httpx.Response:
        nonlocal verified_requests
        path_with_q = request.url.path + (f"?{request.url.query.decode()}" if request.url.query else "")
        authed = verifier.verify_request(
            method=request.method,
            url_or_path=path_with_q,
            body=request.content,
            headers=request.headers,
        )
        assert authed == device_id
        verified_requests += 1

        if request.method == "POST" and request.url.path == "/api/v1/context/turns":
            if request.headers.get("x-fleet-incognito") == "1":
                return httpx.Response(204)
            body = json.loads(request.content.decode("utf-8"))
            sid = body["session_id"]
            stored = 0
            for item in body["turns"]:
                role = item["role"]
                tag = "[User]" if role == "user" else "[Voice]"
                bridge_records.append(
                    {
                        "id": item["id"],
                        "session_id": sid,
                        "kind": "voice_turn",
                        "content": f"{tag} {item['text']}",
                        "created": item["ts"],
                    }
                )
                stored += 1
            return httpx.Response(200, json={"stored": stored})

        if request.method == "GET" and request.url.path == "/api/v1/memory":
            return httpx.Response(200, json={"records": bridge_records})

        return httpx.Response(404)

    bridge_cfg = BridgeEndpointConfig(
        name="primary-bridge",
        url="http://bridge.tailnet.internal:8765",
        device_id=device_id,
        private_seed_b64url=seed_b64,
    )

    transport = httpx.MockTransport(_mock_bridge_handler)
    async with httpx.AsyncClient(transport=transport) as http_client:
        repo_instance_1 = Lane2SessionStateRepository(":memory:")
        sync_1 = BridgeMemorySyncClient([bridge_cfg], repo_instance_1, http_client=http_client)

        repo_instance_1.create_or_resume_session("sess-vast-42", user_id="user-phone")
        repo_instance_1.append_turn(
            "sess-vast-42",
            role="user",
            text="Start Realtime-Venus benchmark with secret=sk-proj-neverLeak9999999",
            user_id="user-phone",
            created_at=1000.0,
        )
        repo_instance_1.append_turn(
            "sess-vast-42",
            role="assistant",
            text="Running Realtime-Venus benchmark on GPU 0 now.",
            user_id="user-phone",
            created_at=1001.0,
        )
        repo_instance_1.create_or_resume_session("sess-incog-99", user_id="user-phone", incognito=True)
        repo_instance_1.append_turn("sess-incog-99", role="user", text="Do not sync me", user_id="user-phone")

        sync_res = await sync_1.sync_pending()
        assert sync_res["synced"] == 2
        assert sync_res["errors"] == []
        assert len(bridge_records) == 2
        assert all("sk-proj-neverLeak9999999" not in rec["content"] for rec in bridge_records)
        assert repo_instance_1.get_unsynced_turns() == []
        repo_instance_1.close()

        repo_instance_2 = Lane2SessionStateRepository(":memory:")
        sync_2 = BridgeMemorySyncClient([bridge_cfg], repo_instance_2, http_client=http_client)

        recovered_from_bridge = await sync_2.fetch_session_turns("sess-vast-42")
        assert len(recovered_from_bridge) == 2
        bundle = repo_instance_2.build_recovery_bundle(
            "sess-vast-42",
            user_id="user-phone",
            bridge_turns=recovered_from_bridge,
        )
        assert bundle.source == "bridge_memory"
        assert len(bundle.turns) == 2
        assert bundle.turns[0]["role"] == "user"
        assert "Start Realtime-Venus benchmark" in bundle.turns[0]["text"]
        assert bundle.turns[1]["role"] == "assistant"
        assert bundle.turns[1]["text"] == "Running Realtime-Venus benchmark on GPU 0 now."
        assert len(repo_instance_2.get_turns("sess-vast-42", user_id="user-phone")) == 2
        assert repo_instance_2.get_unsynced_turns() == []
        assert verified_requests == 2
        repo_instance_2.close()


def test_server_state_endpoints_and_offer_resume_flow() -> None:
    stub = _StubProvider()
    providers = ProviderRegistry(default_provider_id="stub_s2s")
    providers.register(stub)
    state_repo = Lane2SessionStateRepository(":memory:")
    fake_handler = _FakeWebRtcHandler()

    app = create_app(
        ServerConfig(default_provider="stub_s2s", enable_silero_vad=False),
        provider_registry=providers,
        state_repository=state_repo,
        webrtc_handler=fake_handler,  # type: ignore[arg-type]
    )

    with TestClient(app) as client:
        r1 = client.post(
            "/api/v1/state/sessions/sess-resume-1/turns",
            headers={"X-Pax-User-Id": "user-1"},
            json={"role": "user", "text": "Remember our Vast.ai setup uses 2x 5060 Ti"},
        )
        assert r1.status_code == 200
        assert r1.json()["persisted"] is True

        r2 = client.post(
            "/api/v1/state/sessions/sess-resume-1/turns",
            headers={"X-Pax-User-Id": "user-1"},
            json={"role": "assistant", "text": "Got it, two 16 GB RTX 5060 Ti GPUs."},
        )
        assert r2.status_code == 200

        r_inc = client.post(
            "/api/v1/state/sessions/sess-secret/turns",
            headers={"X-Pax-User-Id": "user-1", "X-Fleet-Incognito": "1"},
            json={"role": "user", "text": "Off the record"},
        )
        assert r_inc.status_code == 200
        assert r_inc.json()["persisted"] is False
        assert r_inc.json()["incognito"] is True

        r_other = client.get(
            "/api/v1/state/sessions/sess-resume-1",
            headers={"X-Pax-User-Id": "user-2"},
        )
        assert r_other.status_code == 404

        r_other_recover = client.post(
            "/api/v1/state/sessions/sess-resume-1/recover",
            headers={"X-Pax-User-Id": "user-2"},
        )
        assert r_other_recover.status_code == 403

        s1 = client.get(
            "/api/v1/state/search",
            headers={"X-Pax-User-Id": "user-1"},
            params={"q": "5060"},
        )
        assert s1.status_code == 200
        assert s1.json()["count"] == 2

        s2 = client.get(
            "/api/v1/state/search",
            headers={"X-Pax-User-Id": "user-2"},
            params={"q": "5060"},
        )
        assert s2.status_code == 200
        assert s2.json()["count"] == 0

        offer_resp = client.post(
            "/api/offer",
            headers={"X-Pax-User-Id": "user-1"},
            json={
                "sdp": "v=0\r\n",
                "type": "offer",
                "request_data": {
                    "provider_id": "stub_s2s",
                    "resume_session_id": "sess-resume-1",
                },
            },
        )
        assert offer_resp.status_code == 200
        offer_data = offer_resp.json()
        assert offer_data["session_id"] == "sess-resume-1"
        assert offer_data["recovered_turns"] == 2
        assert offer_data["recovery_source"] == "local_sqlite"
        assert offer_data["incognito"] is False
        assert stub.last_spec is not None
        assert "<recovered_session>" in (stub.last_spec.system_instruction or "")

        health = client.get("/health")
        assert health.status_code == 200
        hdata = health.json()
        assert hdata["session_state"]["turns_stored"] == 2
        assert "bridge_sync" in hdata

        del_resp = client.delete(
            "/api/v1/state/sessions/sess-resume-1",
            headers={"X-Pax-User-Id": "user-1"},
        )
        assert del_resp.status_code == 200
        assert del_resp.json()["forgotten"] is True

    state_repo.close()
