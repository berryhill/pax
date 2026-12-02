"""Tests for pax_pipecat.config."""

from __future__ import annotations

import json

import pytest

from pax_pipecat.config import ServerConfig


def test_defaults_and_secret_redaction(monkeypatch: pytest.MonkeyPatch, tmp_path) -> None:
    for key in (
        "GEMINI_API_KEY",
        "GOOGLE_API_KEY",
        "PAX_PIPECAT_PORT",
        "PAX_PIPECAT_GEMINI_MODEL",
        "PAX_PIPECAT_ICE_SERVERS_JSON",
        "PAX_PIPECAT_METRICS_PATH",
    ):
        monkeypatch.delenv(key, raising=False)

    empty_env = tmp_path / ".env"
    empty_env.write_text("", encoding="utf-8")

    cfg = ServerConfig.from_env(env_file=empty_env)
    assert cfg.port == 8766
    assert cfg.gemini_model == "models/gemini-3.1-flash-live-preview"
    assert cfg.gemini_voice == "Kore"
    assert cfg.camera_fps == 1
    assert cfg.sctp_max_chunk_size == 1100
    assert cfg.enable_silero_vad is True
    assert cfg.safe_summary()["gemini_configured"] is False


def test_env_overrides_and_ice_redaction(monkeypatch: pytest.MonkeyPatch, tmp_path) -> None:
    empty_env = tmp_path / ".env"
    empty_env.write_text("", encoding="utf-8")

    monkeypatch.setenv("GEMINI_API_KEY", "test-secret-api-key-value")
    monkeypatch.setenv("PAX_PIPECAT_PORT", "9001")
    monkeypatch.setenv("PAX_PIPECAT_CAMERA_FPS", "2")
    monkeypatch.setenv(
        "PAX_PIPECAT_ICE_SERVERS_JSON",
        json.dumps(
            [
                {"urls": "stun:stun.example.org:19302"},
                {
                    "urls": "turn:turn.example.org:3478",
                    "username": "turn-user",
                    "credential": "super-secret-turn-password",
                },
            ]
        ),
    )

    cfg = ServerConfig.from_env(env_file=empty_env)
    assert cfg.port == 9001
    assert cfg.camera_fps == 2
    assert len(cfg.pipecat_ice_servers()) == 2

    summary = cfg.safe_summary()
    serialized = json.dumps(summary)
    assert summary["gemini_configured"] is True
    assert "test-secret-api-key-value" not in serialized
    assert "super-secret-turn-password" not in serialized
    assert "test-secret-api-key-value" not in repr(cfg)
    assert summary["ice_servers"][0]["has_credentials"] is False
    assert summary["ice_servers"][1]["has_credentials"] is True


def test_invalid_ice_json_raises(monkeypatch: pytest.MonkeyPatch, tmp_path) -> None:
    empty_env = tmp_path / ".env"
    empty_env.write_text("", encoding="utf-8")
    monkeypatch.setenv("PAX_PIPECAT_ICE_SERVERS_JSON", '{"not": "a list"}')

    with pytest.raises(ValueError, match="JSON array"):
        ServerConfig.from_env(env_file=empty_env)
