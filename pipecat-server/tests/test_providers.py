"""Contract tests for capability-based PrimaryS2SProvider abstraction (WS4 #84)."""

from __future__ import annotations

from typing import Any

import pytest
from pipecat.frames.frames import InterruptionFrame, LLMMessagesAppendFrame
from pipecat.processors.frame_processor import FrameProcessor
from pipecat.transports.smallwebrtc.connection import SmallWebRTCConnection

from pax_pipecat.config import ServerConfig
from pax_pipecat.pipeline import build_session_bundle
from pax_pipecat.providers import (
    GeminiLiveProvider,
    PrimaryS2SProvider,
    ProviderCapabilities,
    ProviderLifecycleError,
    ProviderNotConfiguredError,
    ProviderNotFoundError,
    ProviderRegistry,
    SessionProviderSpec,
    UnsupportedCapabilityError,
    validate_session_request,
)


class _StubLLM(FrameProcessor):
    pass


class _AudioOnlyMockProvider(PrimaryS2SProvider):
    """Simulates a restricted full-duplex audio-only model (e.g. Moshi / PersonaPlex)."""

    provider_id = "audio_only_mock"
    display_name = "Audio-Only Mock S2S"

    def __init__(self, configured: bool = True) -> None:
        self._configured = configured

    def is_configured(self) -> bool:
        return self._configured

    def default_model(self) -> str:
        return "mock-audio-7b"

    def default_voice(self) -> str:
        return "NATF0.pt"

    def supported_models(self) -> list[str]:
        return ["mock-audio-7b"]

    def capabilities(self, model: str | None = None) -> ProviderCapabilities:
        return ProviderCapabilities(
            supports_audio_in=True,
            supports_audio_out=True,
            input_sample_rate=24000,
            output_sample_rate=24000,
            supports_full_duplex=True,
            supports_video_stream=False,
            max_recommended_fps=0,
            supports_single_image=False,
            supports_native_tools=False,
            supports_context_injection=False,
            supports_voice_selection=True,
            supports_voice_cloning_ref=True,
        )

    def build_llm_service(self, spec: SessionProviderSpec) -> FrameProcessor:
        if not self._configured:
            raise ProviderNotConfiguredError("Mock provider not configured")
        return _StubLLM()


class _QueuedFrameWorker:
    """Minimal worker double capturing queued frames for controller tests."""

    def __init__(self, finished: bool = False) -> None:
        self._finished = finished
        self.frames: list[Any] = []

    def has_finished(self) -> bool:
        return self._finished

    async def queue_frame(self, frame: Any) -> None:
        self.frames.append(frame)


def test_gemini_live_provider_capabilities_and_model_version_gating() -> None:
    cfg = ServerConfig(gemini_api_key="test-key", gemini_model="models/gemini-4-live")
    provider = GeminiLiveProvider(cfg)

    assert provider.is_configured() is True
    assert provider.supported_models()[0] == "models/gemini-4-live"

    caps_4 = provider.capabilities("models/gemini-4-live")
    assert caps_4.supports_video_stream is True
    assert caps_4.supports_native_tools is True
    assert caps_4.supports_context_injection is True
    assert caps_4.supports_voice_cloning_ref is False
    assert caps_4.supports_async_tool_streaming is True

    caps_31 = provider.capabilities("models/gemini-3.1-flash-live-preview")
    assert caps_31.supports_video_stream is True
    assert caps_31.supports_native_tools is True
    assert caps_31.supports_context_injection is True
    assert caps_31.supports_voice_cloning_ref is False
    assert caps_31.supports_async_tool_streaming is False

    caps_38 = provider.capabilities("models/gemini-3.8-live")
    assert caps_38.supports_async_tool_streaming is True

    desc = provider.describe()
    assert desc["provider_id"] == "gemini_live"
    assert desc["configured"] is True
    assert desc["capabilities"]["supports_video_stream"] is True


def test_capability_validation_rejects_explicit_unsupported_and_degrades_defaults() -> None:
    audio_only = _AudioOnlyMockProvider()
    caps = audio_only.capabilities()

    # Unspecified optional features degrade gracefully with warnings
    default_result = validate_session_request(caps, SessionProviderSpec(), default_camera_fps=1)
    assert default_result.effective_video_enabled is False
    assert default_result.effective_camera_fps == 0
    assert default_result.effective_tools_enabled is False
    assert len(default_result.warnings) == 2

    # Explicitly requesting unsupported features raises UnsupportedCapabilityError
    with pytest.raises(UnsupportedCapabilityError, match="video streaming"):
        validate_session_request(caps, SessionProviderSpec(enable_video=True))

    with pytest.raises(UnsupportedCapabilityError, match="tool invocation"):
        validate_session_request(caps, SessionProviderSpec(enable_tools=True))

    # Reference voice cloning succeeds on provider advertising support
    cloning_ok = validate_session_request(
        caps, SessionProviderSpec(reference_voice_path="/tmp/ref.wav")
    )
    assert cloning_ok.effective_video_enabled is False

    # Gemini rejects reference voice cloning and excessive FPS
    gemini_caps = GeminiLiveProvider(ServerConfig(gemini_api_key="test-key")).capabilities()
    with pytest.raises(UnsupportedCapabilityError, match="voice cloning"):
        validate_session_request(gemini_caps, SessionProviderSpec(reference_voice_path="/tmp/ref.wav"))

    with pytest.raises(UnsupportedCapabilityError, match="max_recommended_fps"):
        validate_session_request(gemini_caps, SessionProviderSpec(camera_fps=10))


def test_context_injection_frame_is_uninterruptible_and_gated() -> None:
    gemini = GeminiLiveProvider(ServerConfig(gemini_api_key="test-key"))
    frame = gemini.build_context_injection_frame(
        "Build succeeded on main.",
        provenance={"task_id": "S4", "source": "agy"},
    )
    assert isinstance(frame, LLMMessagesAppendFrame)
    assert frame.interruptible is False
    assert frame.run_llm is True
    assert "source=agy" in frame.messages[0]["content"]
    assert "task_id=S4" in frame.messages[0]["content"]

    audio_only = _AudioOnlyMockProvider()
    with pytest.raises(UnsupportedCapabilityError, match="context injection"):
        audio_only.build_context_injection_frame("Update ready")


def test_provider_registry_resolution_and_errors() -> None:
    reg = ProviderRegistry(default_provider_id="audio_only_mock")
    reg.register(_AudioOnlyMockProvider())
    assert reg.resolve().provider_id == "audio_only_mock"
    assert reg.resolve("audio_only_mock").provider_id == "audio_only_mock"

    with pytest.raises(ProviderNotFoundError, match="missing_provider"):
        reg.resolve("missing_provider")


@pytest.mark.asyncio
async def test_session_controller_speech_interrupt_vs_context_injection() -> None:
    cfg = ServerConfig(gemini_api_key="test-key", enable_silero_vad=False)
    conn = SmallWebRTCConnection(ice_servers=cfg.pipecat_ice_servers())
    bundle = build_session_bundle(
        conn,
        cfg,
        "sess-ctrl-1",
        provider=GeminiLiveProvider(cfg),
        llm_service=_StubLLM(),
        enable_silero_vad=False,
    )
    fake_worker = _QueuedFrameWorker()
    bundle.controller.worker = fake_worker  # type: ignore[assignment]

    ctx_res = await bundle.controller.inject_context(
        "Specialist Qwen3-Omni finished analysis.",
        provenance={"task_id": "T9", "specialist": "qwen3-omni"},
    )
    assert ctx_res["injected"] is True
    assert ctx_res["interruptible"] is False
    assert isinstance(fake_worker.frames[-1], LLMMessagesAppendFrame)
    assert fake_worker.frames[-1].interruptible is False

    int_res = await bundle.controller.interrupt_speech()
    assert int_res["interrupted"] is True
    assert int_res["scope"] == "speech_only"
    assert isinstance(fake_worker.frames[-1], InterruptionFrame)

    bundle.controller.record_error("RATE_LIMIT", "Transient 429", fatal=False)
    summary = bundle.controller.summary()
    assert summary["context_injections"] == 1
    assert summary["speech_interruptions"] == 1
    assert summary["error_count"] == 1

    # Inactive session rejects injection
    bundle.metrics.mark_ended()
    with pytest.raises(ProviderLifecycleError, match="not active"):
        await bundle.controller.inject_context("Too late")


def test_pipeline_gates_transport_video_for_audio_only_provider() -> None:
    cfg = ServerConfig(enable_silero_vad=False)
    conn = SmallWebRTCConnection(ice_servers=cfg.pipecat_ice_servers())
    bundle = build_session_bundle(
        conn,
        cfg,
        "sess-audio-only",
        provider=_AudioOnlyMockProvider(),
        enable_silero_vad=False,
    )
    assert bundle.capabilities.supports_video_stream is False
    assert bundle.validation.effective_video_enabled is False
    assert bundle.transport._params.video_in_enabled is False
    assert bundle.transport._params.audio_in_sample_rate == 24000
    assert bundle.transport._params.audio_out_sample_rate == 24000
