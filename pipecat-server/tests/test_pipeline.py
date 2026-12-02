"""Tests for pax_pipecat.pipeline."""

from __future__ import annotations

import pytest
from pipecat.observers.service_metrics_observer import ServiceMetricsObserver
from pipecat.observers.turn_tracking_observer import TurnTrackingObserver
from pipecat.observers.user_bot_latency_observer import UserBotLatencyObserver
from pipecat.pipeline.worker import PipelineWorker
from pipecat.processors.frame_processor import FrameProcessor
from pipecat.services.google.gemini_live.llm import GeminiLiveLLMService
from pipecat.transports.smallwebrtc.connection import SmallWebRTCConnection

from pax_pipecat.config import ServerConfig
from pax_pipecat.pipeline import (
    build_gemini_live_service,
    build_session_bundle,
    build_transport_params,
)
from pax_pipecat.providers import ProviderNotConfiguredError


class _DummyLLM(FrameProcessor):
    """Minimal FrameProcessor stub to test pipeline wiring without network calls."""


def test_build_gemini_live_service_requires_key() -> None:
    cfg = ServerConfig(gemini_api_key="")
    with pytest.raises(ProviderNotConfiguredError, match="GEMINI_API_KEY"):
        build_gemini_live_service(cfg)


def test_build_gemini_live_service_uses_settings_without_deprecation() -> None:
    cfg = ServerConfig(
        gemini_api_key="test-key-placeholder",
        gemini_model="models/gemini-3.1-flash-live-preview",
        gemini_voice="Kore",
        gemini_language="en-US",
        enable_context_compression=True,
    )
    svc = build_gemini_live_service(cfg)
    assert isinstance(svc, GeminiLiveLLMService)
    assert svc._settings.model == "models/gemini-3.1-flash-live-preview"
    assert svc._settings.voice == "Kore"


def test_build_transport_params_enables_audio_and_camera_video() -> None:
    cfg = ServerConfig(camera_fps=2, audio_in_sample_rate=16000, audio_out_sample_rate=24000)
    params = build_transport_params(cfg)
    assert params.audio_in_enabled is True
    assert params.audio_out_enabled is True
    assert params.audio_in_sample_rate == 16000
    assert params.audio_out_sample_rate == 24000
    assert params.video_in_enabled is True
    assert "camera" in params.video_in_sources
    assert params.video_in_sources["camera"].framerate == 2


def test_build_session_bundle_wires_pipeline_worker_and_observers() -> None:
    cfg = ServerConfig(gemini_api_key="test-key-placeholder", camera_fps=1, enable_silero_vad=False)
    conn = SmallWebRTCConnection(ice_servers=cfg.pipecat_ice_servers())

    bundle = build_session_bundle(
        webrtc_connection=conn,
        config=cfg,
        session_id="sess-abc123",
        llm_service=_DummyLLM(),
        enable_silero_vad=False,
    )
    assert isinstance(bundle.worker, PipelineWorker)
    assert bundle.worker._params.enable_metrics is True
    assert bundle.worker._params.enable_usage_metrics is True

    observer_types = {type(obs) for obs in bundle.observers}
    assert UserBotLatencyObserver in observer_types
    assert ServiceMetricsObserver in observer_types
    assert TurnTrackingObserver in observer_types
    assert bundle.worker._observer is not None
    attached_types = {type(obs) for obs in bundle.worker._observer._observers}
    assert {UserBotLatencyObserver, ServiceMetricsObserver, TurnTrackingObserver}.issubset(
        attached_types
    )
