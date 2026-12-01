from __future__ import annotations

import io
import wave
from pathlib import Path

from fastapi.testclient import TestClient

from fleet_bridge.config import BridgeConfig
from fleet_bridge.server import create_app
from fleet_bridge.voices import (
    DEFAULT_VOICE,
    PREBUILT_VOICES,
    VoiceInfo,
    VoiceSynthesisError,
    pcm16_to_wav,
)


def _make_app(tmp_path: Path, *, gemini_api_key: str = ""):
    cfg = BridgeConfig(
        bearer_token="test-token",
        data_dir=tmp_path,
        enable_agy=False,
        enable_doer=False,
        gemini_api_key=gemini_api_key,
    )
    return create_app(cfg)


def _auth_headers(extra: dict[str, str] | None = None) -> dict[str, str]:
    headers = {"Authorization": "Bearer test-token"}
    if extra:
        headers.update(extra)
    return headers


def test_list_voices_requires_auth_and_returns_catalog(tmp_path: Path):
    app = _make_app(tmp_path)
    with TestClient(app) as client:
        unauth = client.get("/api/v1/voices")
        assert unauth.status_code == 401

        resp = client.get("/api/v1/voices", headers=_auth_headers())
        assert resp.status_code == 200
        body = resp.json()
        assert body["default_voice"] == DEFAULT_VOICE
        assert body["synthesis_configured"] is False
        assert len(body["voices"]) == len(PREBUILT_VOICES) == 30
        names = [v["name"] for v in body["voices"]]
        assert "Aoede" in names
        assert "Puck" in names
        assert "Zubenelgenubi" in names
        first = body["voices"][0]
        assert first["preview_url"] == f"/api/v1/voices/{first['name']}/preview"
        assert first["cached"] is False


def test_voice_preview_errors_unknown_and_unconfigured(tmp_path: Path):
    app = _make_app(tmp_path)
    with TestClient(app) as client:
        not_found = client.get("/api/v1/voices/NotARealVoice/preview", headers=_auth_headers())
        assert not_found.status_code == 404

        unconfigured = client.get("/api/v1/voices/Aoede/preview", headers=_auth_headers())
        assert unconfigured.status_code == 503


def test_voice_preview_synthesizes_caches_and_clears(tmp_path: Path):
    app = _make_app(tmp_path)
    calls: list[tuple[str, str, str]] = []

    async def fake_synth(voice: VoiceInfo, prompt_text: str, api_key: str) -> bytes:
        calls.append((voice.name, prompt_text, api_key))
        # 100ms of silence at 24kHz 16-bit mono
        return pcm16_to_wav(b"\x00\x00" * 2400, sample_rate=24000)

    app.state.voice_previews._synthesizer = fake_synth

    with TestClient(app) as client:
        # Case-insensitive lookup + client-provided API key header
        r1 = client.get(
            "/api/v1/voices/aoede/preview",
            headers=_auth_headers({"X-Gemini-Api-Key": "client-key-123"}),
        )
        assert r1.status_code == 200
        assert r1.headers["content-type"] == "audio/wav"
        assert r1.headers["x-voice-name"] == "Aoede"
        assert r1.headers["x-voice-cache"] == "miss"
        assert len(calls) == 1
        assert calls[0][0] == "Aoede"
        assert calls[0][2] == "client-key-123"

        # Validate WAV container
        with wave.open(io.BytesIO(r1.content), "rb") as wf:
            assert wf.getnchannels() == 1
            assert wf.getsampwidth() == 2
            assert wf.getframerate() == 24000
            assert wf.getnframes() == 2400

        # Second request hits disk cache without calling synthesizer again
        r2 = client.get("/api/v1/voices/Aoede/preview", headers=_auth_headers())
        assert r2.status_code == 200
        assert r2.headers["x-voice-cache"] == "hit"
        assert r2.content == r1.content
        assert len(calls) == 1

        # Catalog now reflects cached=True for Aoede
        catalog = client.get("/api/v1/voices", headers=_auth_headers()).json()
        aoede = next(v for v in catalog["voices"] if v["name"] == "Aoede")
        assert aoede["cached"] is True

        # Custom text gets its own cache entry
        r3 = client.get(
            "/api/v1/voices/Aoede/preview?text=Testing%20custom%20sample",
            headers=_auth_headers(),
        )
        assert r3.status_code == 200
        assert r3.headers["x-voice-cache"] == "miss"
        assert len(calls) == 2
        assert calls[1][1] == "Testing custom sample"

        # Refresh forces re-synthesis
        r4 = client.get("/api/v1/voices/Aoede/preview?refresh=true", headers=_auth_headers())
        assert r4.status_code == 200
        assert r4.headers["x-voice-cache"] == "miss"
        assert len(calls) == 3

        # Clear cache removes both default and custom cached files for Aoede
        cleared = client.delete("/api/v1/voices/cache?voice=aoede", headers=_auth_headers())
        assert cleared.status_code == 200
        assert cleared.json()["cleared"] == 2


def test_voice_preview_upstream_error_returns_502(tmp_path: Path):
    app = _make_app(tmp_path, gemini_api_key="server-key")

    async def failing_synth(_voice: VoiceInfo, _prompt: str, _key: str) -> bytes:
        raise VoiceSynthesisError("upstream unavailable")

    app.state.voice_previews._synthesizer = failing_synth

    with TestClient(app) as client:
        resp = client.get("/api/v1/voices/Puck/preview", headers=_auth_headers())
        assert resp.status_code == 502
