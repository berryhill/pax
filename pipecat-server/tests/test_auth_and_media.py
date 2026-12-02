"""Tests for Ed25519 signaling auth, Coturn TURN minting, and single-still image injection."""

from __future__ import annotations

import base64
import hashlib
import hmac
import io
import json
import time

import pytest
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
from fastapi.testclient import TestClient
from PIL import Image
from pipecat.frames.frames import InputImageRawFrame, UserImageRawFrame

from pax_pipecat.auth import (
    AuthError,
    PaxAuthVerifier,
    SignalingTokenManager,
    load_allowed_devices,
    mint_coturn_ice_servers,
)
from pax_pipecat.config import ServerConfig
from pax_pipecat.execution.auth import PaxEd25519Signer
from pax_pipecat.observability import SessionMetricsCollector
from pax_pipecat.providers.capabilities import (
    ProviderCapabilities,
    SessionProviderSpec,
    validate_session_request,
)
from pax_pipecat.providers.gemini_live import GeminiLiveProvider
from pax_pipecat.providers.session_controller import Lane2SessionController
from pax_pipecat.server import create_app


class _StubWorker:
    def __init__(self) -> None:
        self.frames = []
        self._finished = False

    def has_finished(self) -> bool:
        return self._finished

    async def queue_frame(self, frame) -> None:
        self.frames.append(frame)


def _make_jpeg_bytes(width: int = 32, height: int = 24) -> bytes:
    buf = io.BytesIO()
    img = Image.new("RGB", (width, height), color=(20, 120, 220))
    img.save(buf, format="JPEG")
    return buf.getvalue()


def test_ed25519_verifier_and_replay_protection() -> None:
    signer = PaxEd25519Signer("dev_pixel_test", Ed25519PrivateKey.generate())
    verifier = PaxAuthVerifier({"dev_pixel_test": signer.public_key_b64url()})

    body = b'{"sdp":"v=0"}'
    now = int(time.time())
    headers = signer.sign_request(
        method="POST",
        url_or_path="/api/offer",
        body=body,
        timestamp=now,
        nonce="nonce-unique-1",
    )

    assert (
        verifier.verify_request(
            method="POST",
            url_or_path="/api/offer",
            body=body,
            headers=headers,
            now=now,
        )
        == "dev_pixel_test"
    )

    # Same nonce must be rejected as replay
    with pytest.raises(AuthError) as exc_info:
        verifier.verify_request(
            method="POST",
            url_or_path="/api/offer",
            body=body,
            headers=headers,
            now=now + 1,
        )
    assert exc_info.value.code == "REPLAY_NONCE"

    # Tampered body must fail signature verification
    headers2 = signer.sign_request(
        method="POST",
        url_or_path="/api/offer",
        body=body,
        timestamp=now,
        nonce="nonce-unique-2",
    )
    with pytest.raises(AuthError) as exc_info:
        verifier.verify_request(
            method="POST",
            url_or_path="/api/offer",
            body=b'{"sdp":"tampered"}',
            headers=headers2,
            now=now,
        )
    assert exc_info.value.code == "INVALID_SIGNATURE"


def test_load_allowed_devices_supports_bridge_paired_devices_format(tmp_path) -> None:
    paired_file = tmp_path / "paired_devices.json"
    paired_file.write_text(
        json.dumps(
            {
                "devices": {
                    "dev_active": {"public_key": "AAA", "revoked": False},
                    "dev_revoked": {"public_key": "BBB", "revoked": True},
                }
            }
        ),
        encoding="utf-8",
    )
    loaded = load_allowed_devices(
        paired_devices_path=paired_file,
        inline_json='{"dev_inline": "CCC"}',
    )
    assert loaded == {"dev_active": "AAA", "dev_inline": "CCC"}


def test_coturn_ephemeral_turn_credentials_match_rfc_hmac_sha1() -> None:
    now = 1_700_000_000
    secret = "shared-coturn-secret"
    servers = mint_coturn_ice_servers(
        ["turn:turn.example.com:3478?transport=udp", "turns:turn.example.com:5349?transport=tcp"],
        secret,
        device_id="dev_pixel_1",
        ttl_seconds=600,
        now=now,
    )
    assert len(servers) == 2
    expected_user = f"{now + 600}:dev_pixel_1"
    expected_cred = base64.b64encode(
        hmac.new(secret.encode("utf-8"), expected_user.encode("utf-8"), hashlib.sha1).digest()
    ).decode("ascii")
    assert servers[0]["urls"] == "turn:turn.example.com:3478?transport=udp"
    assert servers[0]["username"] == expected_user
    assert servers[0]["credential"] == expected_cred


def test_signaling_token_roundtrip_and_expiry() -> None:
    mgr = SignalingTokenManager("test-signaling-secret")
    token, exp = mgr.issue(device_id="dev_1", ttl_seconds=60, now=1000)
    assert exp == 1060
    assert mgr.verify(token, now=1030) == "dev_1"
    with pytest.raises(AuthError) as exc_info:
        mgr.verify(token, now=1061)
    assert exc_info.value.code == "TOKEN_EXPIRED"


def test_ice_config_and_authenticated_image_injection_endpoints() -> None:
    signer = PaxEd25519Signer("dev_pixel_auth", Ed25519PrivateKey.generate())
    cfg = ServerConfig(
        gemini_api_key="test-key",
        mount_prebuilt_ui=False,
        require_auth=True,
        allowed_devices={"dev_pixel_auth": signer.public_key_b64url()},
        turn_urls=["turn:turn.example.com:3478?transport=udp"],
        turn_secret="coturn-secret-123",
        turn_ttl_seconds=600,
    )
    app = create_app(cfg)

    with TestClient(app) as client:
        # Unauthenticated /api/v1/ice-config rejected when require_auth=True
        resp_unauth = client.post("/api/v1/ice-config")
        assert resp_unauth.status_code == 401

        # Ed25519-signed request succeeds and returns ephemeral TURN + signaling token
        signed_headers = signer.sign_request(method="POST", url_or_path="/api/v1/ice-config", body=b"")
        resp_auth = client.post("/api/v1/ice-config", headers=signed_headers)
        assert resp_auth.status_code == 200
        data = resp_auth.json()
        assert data["authenticated_device_id"] == "dev_pixel_auth"
        assert data["auth_required"] is True
        assert any(
            str(item.get("urls", "")).startswith("turn:turn.example.com")
            and item.get("username", "").endswith(":dev_pixel_auth")
            and item.get("credential")
            for item in data["ice_servers"]
        )
        signaling_token = data["signaling_token"]
        assert signaling_token.startswith("pax_sig_v1.")

        # Register a stub active session controller to test /image endpoint
        provider = GeminiLiveProvider(cfg)
        caps = provider.capabilities(cfg.gemini_model)
        worker = _StubWorker()
        ctrl = Lane2SessionController(
            session_id="sess-img-1",
            provider=provider,
            model=cfg.gemini_model,
            voice="Kore",
            capabilities=caps,
            validation=validate_session_request(caps, SessionProviderSpec()),
            worker=worker,  # type: ignore[arg-type]
            metrics=SessionMetricsCollector(session_id="sess-img-1", provider="gemini_live", model=cfg.gemini_model),
        )
        app.state.registry.register(ctrl, pc_id="pc-test-1")

        jpeg_b64 = base64.b64encode(_make_jpeg_bytes(40, 30)).decode("ascii")

        # Still image (Meta Ray-Ban glasses capture) authenticated via signaling token
        resp_still = client.post(
            "/api/v1/sessions/sess-img-1/image",
            headers={"Authorization": f"Bearer {signaling_token}"},
            json={
                "image_base64": jpeg_b64,
                "caption": "What is on this whiteboard?",
                "run_llm": True,
                "mode": "still",
                "source": "meta_glasses",
            },
        )
        assert resp_still.status_code == 200
        still_json = resp_still.json()
        assert still_json["injected"] is True
        assert still_json["width"] == 40
        assert still_json["height"] == 30
        assert isinstance(worker.frames[-1], UserImageRawFrame)
        assert worker.frames[-1].text == "What is on this whiteboard?"

        # Stream frame (external camera source)
        resp_stream = client.post(
            "/api/v1/sessions/sess-img-1/image",
            headers={"Authorization": f"Bearer {signaling_token}"},
            json={
                "image_base64": jpeg_b64,
                "mode": "stream",
            },
        )
        assert resp_stream.status_code == 200
        assert isinstance(worker.frames[-1], InputImageRawFrame)

        # Vision-disabled session rejects /image cleanly with 400
        audio_only_caps = ProviderCapabilities(
            supports_video_stream=False,
            supports_single_image=False,
        )
        ctrl_audio = Lane2SessionController(
            session_id="sess-audio-only",
            provider=provider,
            model="audio-1",
            voice="Kore",
            capabilities=audio_only_caps,
            validation=validate_session_request(audio_only_caps, SessionProviderSpec()),
            worker=_StubWorker(),  # type: ignore[arg-type]
            metrics=SessionMetricsCollector(session_id="sess-audio-only", provider="audio_only", model="audio-1"),
        )
        app.state.registry.register(ctrl_audio)
        resp_denied = client.post(
            "/api/v1/sessions/sess-audio-only/image",
            headers={"Authorization": f"Bearer {signaling_token}"},
            json={"image_base64": jpeg_b64, "mode": "still"},
        )
        assert resp_denied.status_code == 400
        assert resp_denied.json()["detail"]["code"] == "VISION_UNSUPPORTED"
