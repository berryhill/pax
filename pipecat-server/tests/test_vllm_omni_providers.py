"""Mock-WebSocket contract and duplex tests for shared vLLM-Omni adapter (Realtime-Venus Omni & MiniCPM-o 4.5)."""

from __future__ import annotations

import asyncio
import base64
import json
from typing import Any

import pytest
from fastapi.testclient import TestClient
from pipecat.clocks.system_clock import SystemClock
from pipecat.frames.frames import (
    EndFrame,
    InputAudioRawFrame,
    InputImageRawFrame,
    InterruptionFrame,
    LLMFullResponseEndFrame,
    LLMFullResponseStartFrame,
    LLMMessagesAppendFrame,
    OutputAudioRawFrame,
    StartFrame,
    TranscriptionFrame,
    TTSTextFrame,
    UserImageRawFrame,
)
from pipecat.processors.frame_processor import FrameDirection, FrameProcessorSetup
from pipecat.utils.asyncio.task_manager import TaskManager

from pax_pipecat.config import ServerConfig
from pax_pipecat.delegation import (
    DelegationStatus,
    SpecialistBackend,
    SpecialistDelegationCoordinator,
    SpecialistEndpointConfig,
    SpecialistOutput,
)
from pax_pipecat.providers import (
    MiniCpmOProvider,
    ProviderNotConfiguredError,
    RealtimeVenusProvider,
    SessionProviderSpec,
    VllmOmniDuplexLLMService,
    VllmOmniEndpointConfig,
    build_default_registry,
    validate_session_request,
)
from pax_pipecat.server import create_app


class _FakeDuplexWebSocket:
    """In-memory async WebSocket simulating vLLM-Omni `/v1/realtime?duplex=1`."""

    def __init__(self) -> None:
        self.sent: list[dict[str, Any]] = []
        self._incoming: asyncio.Queue[str | None] = asyncio.Queue()
        self.closed = False

    async def send(self, payload: str) -> None:
        self.sent.append(json.loads(payload))

    def push_server_event(self, event: dict[str, Any]) -> None:
        self._incoming.put_nowait(json.dumps(event))

    async def close(self) -> None:
        if not self.closed:
            self.closed = True
            self._incoming.put_nowait(None)

    def __aiter__(self):
        return self

    async def __anext__(self) -> str:
        item = await self._incoming.get()
        if item is None:
            raise StopAsyncIteration
        return item


class _StubSpecialistBackend(SpecialistBackend):
    def __init__(self, cfg: SpecialistEndpointConfig, delay_sec: float = 0.05) -> None:
        super().__init__(cfg)
        self.delay_sec = delay_sec
        self.prompts: list[str] = []

    async def execute(self, request) -> SpecialistOutput:
        self.prompts.append(request.prompt)
        await asyncio.sleep(self.delay_sec)
        return SpecialistOutput(
            text=f"Pax Bridge result for: {request.prompt}",
            model=self.config.model,
        )


def test_vllm_omni_endpoint_url_normalization_and_default_registry() -> None:
    ep_http = VllmOmniEndpointConfig(base_url="http://127.0.0.1:8091", model="inclusionAI/Realtime-Venus-Omni")
    assert ep_http.build_realtime_ws_url() == "ws://127.0.0.1:8091/v1/realtime?duplex=1"

    ep_https = VllmOmniEndpointConfig(base_url="https://gpu.example.ts.net:8092/", model="openbmb/MiniCPM-o-4_5")
    assert ep_https.build_realtime_ws_url() == "wss://gpu.example.ts.net:8092/v1/realtime?duplex=1"

    ep_ws = VllmOmniEndpointConfig(base_url="ws://127.0.0.1:8091/v1/realtime?duplex=1", model="m")
    assert ep_ws.build_realtime_ws_url() == "ws://127.0.0.1:8091/v1/realtime?duplex=1"

    cfg = ServerConfig(
        gemini_api_key="test-key",
        realtime_venus=ep_http,
        minicpm_o=VllmOmniEndpointConfig(base_url="", model="openbmb/MiniCPM-o-4_5"),
    )
    registry = build_default_registry(cfg)
    assert registry.provider_ids() == ["realtime_venus", "minicpm_o", "gemini_live"]
    assert registry.get("realtime_venus").is_configured() is True
    assert registry.get("minicpm_o").is_configured() is False
    assert registry.get("gemini_live").is_configured() is True

    # Discovery endpoint exposes all three providers in priority order without leaking api keys
    app = create_app(cfg)
    with TestClient(app) as client:
        resp = client.get("/api/v1/providers")
        assert resp.status_code == 200
        body = resp.json()
        ids = [p["provider_id"] for p in body["providers"]]
        assert ids == ["realtime_venus", "minicpm_o", "gemini_live"]
        venus_desc = body["providers"][0]
        assert venus_desc["priority_rank"] == 1
        assert venus_desc["configured"] is True
        assert venus_desc["capabilities"]["supports_full_duplex"] is True
        assert venus_desc["capabilities"]["supports_async_tool_streaming"] is True

        minicpm_desc = body["providers"][1]
        assert minicpm_desc["priority_rank"] == 2
        assert minicpm_desc["configured"] is False
        assert minicpm_desc["capabilities"]["supports_full_duplex"] is True


def test_unconfigured_providers_fail_cleanly_and_capabilities_gate_audio_only() -> None:
    cfg = ServerConfig()
    venus = RealtimeVenusProvider(cfg)
    minicpm = MiniCpmOProvider(cfg)
    assert venus.is_configured() is False
    assert minicpm.is_configured() is False

    with pytest.raises(ProviderNotConfiguredError):
        venus.build_llm_service(SessionProviderSpec())
    with pytest.raises(ProviderNotConfiguredError):
        minicpm.build_llm_service(SessionProviderSpec())

    # Audio-only Venus variant advertises video_stream=False cleanly
    audio_caps = venus.capabilities("inclusionAI/Realtime-Venus-Audio")
    assert audio_caps.supports_video_stream is False
    assert audio_caps.supports_single_image is False
    res = validate_session_request(audio_caps, SessionProviderSpec())
    assert res.effective_video_enabled is False


async def _setup_processor(proc: VllmOmniDuplexLLMService) -> TaskManager:
    tm = TaskManager(loop=asyncio.get_running_loop())
    await proc.setup(
        FrameProcessorSetup(
            clock=SystemClock(),
            task_manager=tm,
            pipeline_worker=None,  # type: ignore[arg-type]
        )
    )
    return tm


@pytest.mark.asyncio
async def test_venus_duplex_audio_video_playback_ack_interruption_and_direct_ws7_delegation() -> None:
    fake_ws = _FakeDuplexWebSocket()
    connected_urls: list[str] = []

    async def _connector(url: str, _headers: dict[str, str]) -> _FakeDuplexWebSocket:
        connected_urls.append(url)
        return fake_ws

    cfg = ServerConfig(
        realtime_venus=VllmOmniEndpointConfig(
            base_url="http://127.0.0.1:8091",
            model="inclusionAI/Realtime-Venus-Omni",
            gpu_device="0",
            quantization="fp8",
            reference_audio_path="/workspace/ref/pax.wav",
        )
    )
    provider = RealtimeVenusProvider(cfg, ws_connector=_connector)
    llm = provider.build_llm_service(SessionProviderSpec())

    pushed_frames: list[Any] = []

    async def _capture_push(frame: Any, direction: FrameDirection = FrameDirection.DOWNSTREAM) -> None:
        pushed_frames.append(frame)

    llm.push_frame = _capture_push  # type: ignore[method-assign]

    # Bind WS7 SpecialistDelegationCoordinator directly (reusing Pax backend, zero Venus harness)
    backend_cfg = SpecialistEndpointConfig(
        name="hermes_bridge",
        kind="bridge_agent",
        deployment_tier="existing_bridge",
        model="hermes",
    )
    stub_backend = _StubSpecialistBackend(backend_cfg, delay_sec=0.04)
    coordinator = SpecialistDelegationCoordinator(backends={"hermes_bridge": stub_backend})
    completed_records = []

    async def _on_result(rec) -> None:
        completed_records.append(rec)
        # Inject uninterruptible result back into Venus duplex service
        frame = provider.build_context_injection_frame(
            rec.result_text or "",
            role="developer",
            run_llm=True,
            provenance=rec.provenance,
        )
        await llm.process_frame(frame, FrameDirection.DOWNSTREAM)

    coordinator.set_result_sink(_on_result)

    async def _bridge_delegate(prompt: str, call_id: str | None) -> dict[str, Any]:
        from pax_pipecat.delegation import DelegationRequest

        rec = await coordinator.submit(
            DelegationRequest(session_id="sess-venus-1", prompt=prompt, specialist="hermes_bridge")
        )
        return {"status": "accepted_async", "task_id": rec.task_id}

    llm.set_delegate_callback(_bridge_delegate)

    # 1. StartFrame opens `/v1/realtime?duplex=1` and sends `session.update`
    await _setup_processor(llm)
    await llm.process_frame(StartFrame(), FrameDirection.DOWNSTREAM)
    assert connected_urls == ["ws://127.0.0.1:8091/v1/realtime?duplex=1"]
    assert fake_ws.sent[0]["type"] == "session.update"
    session_cfg = fake_ws.sent[0]["session"]
    assert session_cfg["duplex"]["overlap_policy"] == "listen_only"
    assert session_cfg["duplex"]["playback_commit_policy"] == "ack_only"
    assert any(t["name"] == "delegate" for t in session_cfg["tools"])
    assert session_cfg["audio_params"]["voice_cloning"]["reference_audio_path"] == "/workspace/ref/pax.wav"

    # 2. Inbound 16 kHz audio + 1 FPS camera video + single-still glasses image
    await llm.process_frame(InputAudioRawFrame(audio=b"\x01\x02" * 160, sample_rate=16000, num_channels=1), FrameDirection.DOWNSTREAM)
    rgb_2x2 = b"\xff\x00\x00" * 4
    await llm.process_frame(InputImageRawFrame(image=rgb_2x2, size=(2, 2), format="RGB"), FrameDirection.DOWNSTREAM)
    await llm.process_frame(
        UserImageRawFrame(image=rgb_2x2, size=(2, 2), format="RGB", user_id="u1", text="What is this?", run_llm=True),
        FrameDirection.DOWNSTREAM,
    )
    sent_types = [m["type"] for m in fake_ws.sent]
    assert "input_audio_buffer.append" in sent_types
    assert "input_video_frame.append" in sent_types
    assert "conversation.item.create" in sent_types

    # 3. Server emits response audio + inline split `<delegate>` + native `delegate` tool call + transcript
    pcm_out = b"\x10\x20" * 240
    fake_ws.push_server_event({"type": "conversation.item.input_audio_transcription.completed", "transcript": "Check my PRs"})
    fake_ws.push_server_event({"type": "response.created"})
    fake_ws.push_server_event(
        {"type": "response.audio.delta", "item_id": "itm_1", "chunk_id": 1, "delta": base64.b64encode(pcm_out).decode()}
    )
    fake_ws.push_server_event({"type": "response.audio_transcript.delta", "delta": "Sure thing <del"})
    fake_ws.push_server_event({"type": "response.audio_transcript.delta", "delta": "egate>List open PRs on berryhill/pax</delegate> checking now."})
    fake_ws.push_server_event(
        {
            "type": "response.function_call_arguments.done",
            "name": "delegate",
            "call_id": "call_99",
            "arguments": json.dumps({"question": "Run pytest on bridge"}),
        }
    )
    fake_ws.push_server_event({"type": "response.done"})

    # Wait briefly for receive loop + async WS7 tasks to finish
    await asyncio.sleep(0.12)

    # Verify audio output + playback.ack commitment
    audio_frames = [f for f in pushed_frames if isinstance(f, OutputAudioRawFrame)]
    assert len(audio_frames) == 1
    assert audio_frames[0].sample_rate == 24000
    assert audio_frames[0].audio == pcm_out
    acks = [m for m in fake_ws.sent if m["type"] == "playback.ack"]
    assert len(acks) == 1
    assert acks[0]["item_id"] == "itm_1"
    assert acks[0]["bytes_played"] == len(pcm_out)

    # Verify raw `<delegate>` XML was stripped from spoken TTSTextFrame output!
    spoken_text = "".join(f.text for f in pushed_frames if isinstance(f, TTSTextFrame))
    assert "<delegate>" not in spoken_text
    assert "Sure thing " in spoken_text
    assert "checking now." in spoken_text

    # Verify TranscriptionFrame + response start/end emitted
    assert any(isinstance(f, TranscriptionFrame) and f.text == "Check my PRs" for f in pushed_frames)
    assert any(isinstance(f, LLMFullResponseStartFrame) for f in pushed_frames)
    assert any(isinstance(f, LLMFullResponseEndFrame) for f in pushed_frames)

    # Verify BOTH inline `<delegate>` and native `delegate` tool call ran through WS7!
    assert "List open PRs on berryhill/pax" in stub_backend.prompts
    assert "Run pytest on bridge" in stub_backend.prompts
    assert len(completed_records) == 2
    assert all(r.status == DelegationStatus.SUCCEEDED for r in completed_records)

    # Verify function_call_output + uninterruptible developer context injection sent back to Venus
    fn_outputs = [
        m for m in fake_ws.sent
        if m["type"] == "conversation.item.create" and m.get("item", {}).get("type") == "function_call_output"
    ]
    assert len(fn_outputs) == 1
    assert fn_outputs[0]["item"]["call_id"] == "call_99"

    injected_msgs = [
        m for m in fake_ws.sent
        if m["type"] == "conversation.item.create" and m.get("interruptible") is False
    ]
    assert len(injected_msgs) == 2

    # 4. Speech-only barge-in interruption sends response.cancel (never cancels background tasks)
    await llm.process_frame(InterruptionFrame(), FrameDirection.DOWNSTREAM)
    fake_ws.push_server_event({"type": "duplex.semantic_interruption"})
    await asyncio.sleep(0.05)
    cancels = [m for m in fake_ws.sent if m["type"] == "response.cancel"]
    assert len(cancels) == 1
    assert cancels[0]["scope"] == "speech_only"
    stats = llm.runtime_stats()
    assert stats["interruptions_sent"] == 1
    assert stats["semantic_interruptions_received"] == 1
    assert stats["delegations_dispatched"] == 2

    await llm.process_frame(EndFrame(), FrameDirection.DOWNSTREAM)
    await llm.cleanup()
    await coordinator.close()
    assert fake_ws.closed is True


@pytest.mark.asyncio
async def test_minicpm_o_reuses_shared_vllm_omni_duplex_adapter() -> None:
    fake_ws = _FakeDuplexWebSocket()

    async def _connector(_url: str, _headers: dict[str, str]) -> _FakeDuplexWebSocket:
        return fake_ws

    cfg = ServerConfig(
        minicpm_o=VllmOmniEndpointConfig(
            base_url="http://127.0.0.1:8092",
            model="openbmb/MiniCPM-o-4_5-awq",
            gpu_device="0",
            quantization="awq",
        )
    )
    provider = MiniCpmOProvider(cfg, ws_connector=_connector)
    assert provider.is_configured() is True
    llm = provider.build_llm_service(SessionProviderSpec())
    assert isinstance(llm, VllmOmniDuplexLLMService)
    assert llm.provider_id == "minicpm_o"
    assert llm.model == "openbmb/MiniCPM-o-4_5-awq"

    await _setup_processor(llm)
    await llm.process_frame(StartFrame(), FrameDirection.DOWNSTREAM)
    assert fake_ws.sent[0]["type"] == "session.update"
    assert fake_ws.sent[0]["session"]["model"] == "openbmb/MiniCPM-o-4_5-awq"
    await llm.process_frame(EndFrame(), FrameDirection.DOWNSTREAM)
    await llm.cleanup()
