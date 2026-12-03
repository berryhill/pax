"""Tests for pax_pipecat.server FastAPI endpoints and WebRTC signaling."""

from __future__ import annotations

from typing import Any

from fastapi.testclient import TestClient

from pax_pipecat.config import ServerConfig
from pax_pipecat.server import create_app


class _FakeWebRTCHandler:
    def __init__(self) -> None:
        self.offers: list[Any] = []
        self.patches: list[Any] = []
        self.closed = False

    async def handle_web_request(self, request, webrtc_connection_callback):
        self.offers.append(request)
        return {"sdp": "v=0\r\nfake-answer", "type": "answer", "pc_id": "pc-fake-1"}

    async def handle_patch_request(self, request):
        self.patches.append(request)

    async def close(self):
        self.closed = True


def test_health_sessions_and_metrics_endpoints() -> None:
    cfg = ServerConfig(gemini_api_key="", mount_prebuilt_ui=False)
    handler = _FakeWebRTCHandler()
    app = create_app(cfg, webrtc_handler=handler)

    with TestClient(app) as client:
        res = client.get("/health")
        assert res.status_code == 200
        data = res.json()
        assert data["status"] == "ok"
        assert data["lane"] == "lane2-pipecat"
        assert data["webrtc_transport"] == "smallwebrtc"
        assert data["provider"] == "gemini_live"
        assert data["camera_fps"] == 1
        assert data["gemini_configured"] is False
        assert data["active_sessions"] == 0

        sessions_res = client.get("/api/v1/sessions")
        assert sessions_res.status_code == 200
        assert sessions_res.json()["sessions"] == []

        metrics_res = client.get("/api/v1/metrics/summary")
        assert metrics_res.status_code == 200
        assert metrics_res.json()["sessions_total"] == 0

    assert handler.closed is True


def test_offer_returns_503_when_gemini_key_missing() -> None:
    cfg = ServerConfig(gemini_api_key="", mount_prebuilt_ui=False)
    handler = _FakeWebRTCHandler()
    app = create_app(cfg, webrtc_handler=handler)

    with TestClient(app) as client:
        res = client.post("/api/offer", json={"sdp": "v=0", "type": "offer"})
        assert res.status_code == 503
        assert "GEMINI_API_KEY" in res.json()["detail"]


def test_offer_and_patch_delegate_to_webrtc_handler() -> None:
    cfg = ServerConfig(gemini_api_key="test-key-placeholder", mount_prebuilt_ui=False)
    handler = _FakeWebRTCHandler()
    app = create_app(cfg, webrtc_handler=handler)

    with TestClient(app) as client:
        offer_res = client.post("/api/offer", json={"sdp": "v=0\r\noffer", "type": "offer"})
        assert offer_res.status_code == 200
        assert offer_res.json()["pc_id"] == "pc-fake-1"
        assert len(handler.offers) == 1

        patch_res = client.patch(
            "/api/offer",
            json={
                "pc_id": "pc-fake-1",
                "candidates": [
                    {
                        "candidate": "candidate:1 1 UDP 2122252543 192.0.2.1 54321 typ host",
                        "sdp_mid": "0",
                        "sdp_mline_index": 0,
                    }
                ],
            },
        )
        assert patch_res.status_code == 200
        assert patch_res.json() == {"status": "ok"}
        assert len(handler.patches) == 1
        assert handler.patches[0].pc_id == "pc-fake-1"
        assert len(handler.patches[0].candidates) == 1


def test_invalid_offer_payload_returns_400() -> None:
    cfg = ServerConfig(gemini_api_key="test-key-placeholder", mount_prebuilt_ui=False)
    handler = _FakeWebRTCHandler()
    app = create_app(cfg, webrtc_handler=handler)

    with TestClient(app) as client:
        res = client.post("/api/offer", json={"bad": "payload"})
        assert res.status_code == 400


def test_prebuilt_ui_mounted_at_client() -> None:
    cfg = ServerConfig(gemini_api_key="", mount_prebuilt_ui=True)
    handler = _FakeWebRTCHandler()
    app = create_app(cfg, webrtc_handler=handler)

    with TestClient(app) as client:
        health_res = client.get("/health")
        assert health_res.status_code == 200
        assert health_res.json()["prebuilt_ui_mounted"] is True

        ui_res = client.get("/client/index.html")
        assert ui_res.status_code == 200
        assert "html" in ui_res.text.lower()


def test_providers_discovery_and_capability_gating_on_offer() -> None:
    cfg = ServerConfig(gemini_api_key="test-key-placeholder", mount_prebuilt_ui=False)
    handler = _FakeWebRTCHandler()
    app = create_app(cfg, webrtc_handler=handler)

    with TestClient(app) as client:
        prov_res = client.get("/api/v1/providers")
        assert prov_res.status_code == 200
        body = prov_res.json()
        assert body["default_provider"] == "gemini_live"
        by_id = {p["provider_id"]: p for p in body["providers"]}
        assert set(by_id.keys()) == {"realtime_venus", "minicpm_o", "gemini_live"}
        assert by_id["gemini_live"]["capabilities"]["supports_video_stream"] is True

        # Unknown provider -> 400
        bad_prov = client.post(
            "/api/offer",
            json={"sdp": "v=0", "type": "offer", "request_data": {"provider": "nonexistent"}},
        )
        assert bad_prov.status_code == 400
        assert bad_prov.json()["detail"]["code"] == "PROVIDER_NOT_FOUND"

        # Unsupported capability (voice cloning on Gemini) -> 400
        bad_cap = client.post(
            "/api/offer",
            json={
                "sdp": "v=0",
                "type": "offer",
                "request_data": {"reference_voice_path": "/tmp/voice.wav"},
            },
        )
        assert bad_cap.status_code == 400
        assert bad_cap.json()["detail"]["code"] == "UNSUPPORTED_CAPABILITY"

        # Valid session-start override succeeds and returns session_id + provider/model
        ok_offer = client.post(
            "/api/offer",
            json={
                "sdp": "v=0",
                "type": "offer",
                "request_data": {
                    "provider": "gemini_live",
                    "model": "models/gemini-3.8-live",
                    "voice": "Aoede",
                    "camera_fps": 2,
                },
            },
        )
        assert ok_offer.status_code == 200
        assert ok_offer.json()["provider_id"] == "gemini_live"
        assert ok_offer.json()["model"] == "models/gemini-3.8-live"
        assert ok_offer.json()["session_id"]

        # Unknown session context/interrupt -> 404
        assert client.post("/api/v1/sessions/missing/context", json={"text": "hi"}).status_code == 404
        assert client.post("/api/v1/sessions/missing/interrupt").status_code == 404
