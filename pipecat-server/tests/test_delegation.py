"""Tests for WS7 (#88): model-agnostic async specialist delegation, RoutingPolicy seam & cancellation isolation."""

from __future__ import annotations

import asyncio
import json
import socket

import httpx
import pytest
import uvicorn
from fastapi import FastAPI
from fastapi.testclient import TestClient
from pipecat.frames.frames import (
    BackgroundWorkFinishedFrame,
    BackgroundWorkStartedFrame,
    InterruptionFrame,
    LLMMessagesAppendFrame,
)

from pax_pipecat.config import ServerConfig
from pax_pipecat.delegation import (
    BridgeAgentSpecialistBackend,
    DelegationPriority,
    DelegationQuotaError,
    DelegationRequest,
    DelegationStatus,
    GeminiRestSpecialistBackend,
    OpenAICompatibleSpecialistBackend,
    SpecialistBackend,
    SpecialistDelegationCoordinator,
    SpecialistEndpointConfig,
    SpecialistOutput,
)
from pax_pipecat.observability import SessionMetricsCollector
from pax_pipecat.providers.capabilities import SessionProviderSpec, validate_session_request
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


class _StubSpecialist(SpecialistBackend):
    def __init__(
        self,
        config: SpecialistEndpointConfig,
        *,
        delay_sec: float = 0.0,
        fail_times: int = 0,
        always_fail: bool = False,
        response_text: str = "specialist result",
    ) -> None:
        super().__init__(config)
        self.delay_sec = delay_sec
        self.fail_times = fail_times
        self.always_fail = always_fail
        self.response_text = response_text
        self.calls = 0

    async def execute(self, request: DelegationRequest) -> SpecialistOutput:
        self.calls += 1
        if self.delay_sec > 0:
            await asyncio.sleep(self.delay_sec)
        if self.always_fail or self.calls <= self.fail_times:
            raise RuntimeError(f"simulated failure on {self.name} call #{self.calls}")
        return SpecialistOutput(
            text=f"{self.response_text}: {request.prompt}",
            structured={"calls": self.calls},
            model=self.config.model or self.name,
            usage={"prompt_tokens": 12, "completion_tokens": 8},
        )


class _StubExecutionPlane:
    def __init__(self) -> None:
        self.dispatched = []

    async def call_tool(self, name: str, arguments: dict) -> dict:
        self.dispatched.append((name, arguments))
        return {"summary": f"Dispatched {arguments.get('agent')}: {arguments.get('prompt')}", "handle": "S9"}


class _StubLLM:
    def __init__(self) -> None:
        self.registered = {}

    def register_function(self, name: str, handler, *, cancel_on_interruption: bool = True) -> None:
        self.registered[name] = (handler, cancel_on_interruption)


@pytest.mark.asyncio
async def test_openai_and_gemini_specialist_backends_over_http() -> None:
    mock_api = FastAPI()
    captured = {}

    @mock_api.post("/v1/chat/completions")
    async def chat_completions(payload: dict) -> dict:
        captured["openai"] = payload
        return {
            "model": payload["model"],
            "choices": [
                {
                    "finish_reason": "stop",
                    "message": {
                        "content": "<think>internal chain of thought</think>The whiteboard shows three sprint milestones."
                    },
                }
            ],
            "usage": {"prompt_tokens": 20, "completion_tokens": 10},
        }

    @mock_api.post("/v1beta/models/{model_id}:generateContent")
    async def gemini_generate(model_id: str, payload: dict) -> dict:
        captured["gemini"] = (model_id, payload)
        return {
            "candidates": [
                {"content": {"parts": [{"text": "Cloud Gemini summary complete."}]}}
            ],
            "usageMetadata": {"promptTokenCount": 15, "candidatesTokenCount": 7},
        }

    sock = socket.socket()
    sock.bind(("127.0.0.1", 0))
    port = sock.getsockname()[1]
    sock.close()

    server = uvicorn.Server(uvicorn.Config(mock_api, host="127.0.0.1", port=port, log_level="error"))
    srv_task = asyncio.create_task(server.serve())
    while not server.started:
        await asyncio.sleep(0.02)

    try:
        base = f"http://127.0.0.1:{port}"
        oai_backend = OpenAICompatibleSpecialistBackend(
            SpecialistEndpointConfig(
                name="gpu1_vl",
                kind="qwen3_vl_8b",
                deployment_tier="fast_voice_gpu1",
                base_url=base,
                model="Qwen/Qwen3-VL-8B-Instruct",
                supports_vision=True,
            )
        )
        oai_out = await oai_backend.execute(
            DelegationRequest(
                session_id="s1",
                specialist="gpu1_vl",
                prompt="Describe this board",
                image_base64="ZmFrZWpwZWc=",
            )
        )
        assert oai_out.text == "The whiteboard shows three sprint milestones."
        assert oai_out.reasoning_summary == "internal chain of thought"
        assert oai_out.structured["used_vision"] is True
        await oai_backend.close()

        gem_backend = GeminiRestSpecialistBackend(
            SpecialistEndpointConfig(
                name="gemini_cloud",
                kind="gemini",
                deployment_tier="cloud",
                base_url=f"{base}/v1beta",
                model="gemini-2.5-flash",
                api_key="test-gemini-key",
            )
        )
        gem_out = await gem_backend.execute(
            DelegationRequest(
                session_id="s1",
                specialist="gemini_cloud",
                prompt="Summarize architecture tradeoffs",
            )
        )
        assert gem_out.text == "Cloud Gemini summary complete."
        assert captured["gemini"][0] == "gemini-2.5-flash"
        await gem_backend.close()
    finally:
        server.should_exit = True
        await srv_task


@pytest.mark.asyncio
async def test_graceful_local_to_cloud_fallback_retries_and_telemetry(tmp_path) -> None:
    telemetry_file = tmp_path / "routing_telemetry.jsonl"
    local_gpu1 = _StubSpecialist(
        SpecialistEndpointConfig(
            name="gpu1_qwen3",
            kind="qwen3_8b",
            deployment_tier="fast_voice_gpu1",
            fallback_specialist="cloud_reasoning",
            max_retries=1,
        ),
        always_fail=True,
    )
    cloud_fallback = _StubSpecialist(
        SpecialistEndpointConfig(
            name="cloud_reasoning",
            kind="cloud_openai",
            deployment_tier="cloud",
            model="gpt-4o-mini",
            max_retries=1,
        ),
        fail_times=1,  # Fails once, succeeds on retry
        response_text="Cloud fallback answer",
    )

    delivered = []
    frames = []
    coord = SpecialistDelegationCoordinator(
        backends={"gpu1_qwen3": local_gpu1, "cloud_reasoning": cloud_fallback},
        retry_backoff_base_sec=0.01,
        telemetry_path=str(telemetry_file),
    )

    async def _sink(rec) -> None:
        delivered.append(rec)

    async def _frame_sink(sid: str, frame) -> None:
        frames.append((sid, frame))

    coord.set_result_sink(_sink)
    coord.set_frame_sink(_frame_sink)

    rec = await coord.submit(
        DelegationRequest(
            session_id="sess-fb",
            specialist="gpu1_qwen3",
            prompt="Analyze deployment logs",
            task_category="reasoning",
        )
    )
    done = await coord.wait_for_task(rec.task_id, timeout=5.0)
    assert done.status == DelegationStatus.SUCCEEDED
    assert done.executed_specialist == "cloud_reasoning"
    assert done.fallback_used is True
    assert done.deployment_tier == "cloud"
    assert done.result_text == "Cloud fallback answer: Analyze deployment logs"
    assert local_gpu1.calls == 2  # initial + 1 retry
    assert cloud_fallback.calls == 2  # failed once + retry succeeded
    assert len(delivered) == 1
    assert isinstance(frames[0][1], BackgroundWorkStartedFrame)
    assert isinstance(frames[-1][1], BackgroundWorkFinishedFrame)

    lines = [json.loads(line) for line in telemetry_file.read_text(encoding="utf-8").splitlines() if line.strip()]
    assert len(lines) == 1
    assert lines[0]["policy_name"] == "static_config"
    assert lines[0]["requested_specialist"] == "gpu1_qwen3"
    assert lines[0]["executed_specialist"] == "cloud_reasoning"
    assert lines[0]["fallback_used"] is True
    assert lines[0]["status"] == "succeeded"
    await coord.close()


@pytest.mark.asyncio
async def test_speech_barge_in_does_not_cancel_specialist_but_explicit_cancel_does() -> None:
    slow_spec = _StubSpecialist(
        SpecialistEndpointConfig(
            name="slow_cloud",
            kind="cloud_openai",
            deployment_tier="cloud",
            default_timeout_sec=10.0,
            max_retries=0,
        ),
        delay_sec=0.25,
        response_text="Finished after barge-in",
    )
    cancellable_spec = _StubSpecialist(
        SpecialistEndpointConfig(
            name="long_gb10",
            kind="qwen3_omni",
            deployment_tier="gb10_big_brain",
            default_timeout_sec=10.0,
            max_retries=0,
        ),
        delay_sec=5.0,
    )

    cfg = ServerConfig(gemini_api_key="test-key", mount_prebuilt_ui=False)
    provider = GeminiLiveProvider(cfg)
    caps = provider.capabilities(cfg.gemini_model)
    worker = _StubWorker()
    ctrl = Lane2SessionController(
        session_id="sess-cancel-1",
        provider=provider,
        model=cfg.gemini_model,
        voice="Kore",
        capabilities=caps,
        validation=validate_session_request(caps, SessionProviderSpec()),
        worker=worker,  # type: ignore[arg-type]
        metrics=SessionMetricsCollector(session_id="sess-cancel-1", provider="gemini_live", model=cfg.gemini_model),
    )

    coord = SpecialistDelegationCoordinator(
        backends={"slow_cloud": slow_spec, "long_gb10": cancellable_spec},
        max_tasks_per_session=2,
    )

    async def _deliver(rec) -> None:
        await ctrl.inject_context(rec.result_text or "", role="developer", run_llm=True, provenance=rec.provenance)

    coord.set_result_sink(_deliver)

    # Start two concurrent tasks (hits session quota = 2)
    t1 = await coord.submit(DelegationRequest(session_id="sess-cancel-1", specialist="slow_cloud", prompt="Task A"))
    t2 = await coord.submit(DelegationRequest(session_id="sess-cancel-1", specialist="long_gb10", prompt="Task B"))

    # Third concurrent task in same session must be rejected by quota
    with pytest.raises(DelegationQuotaError):
        await coord.submit(DelegationRequest(session_id="sess-cancel-1", specialist="slow_cloud", prompt="Task C"))

    # Simulate user speech barge-in: must queue InterruptionFrame ONLY and leave t1/t2 running
    await ctrl.interrupt_speech()
    assert any(isinstance(f, InterruptionFrame) for f in worker.frames)
    assert not coord.get_task(t1.task_id).is_terminal  # type: ignore[union-attr]
    assert not coord.get_task(t2.task_id).is_terminal  # type: ignore[union-attr]

    # Explicit cancel terminates ONLY t2
    cancelled = await coord.cancel_task(t2.task_id)
    assert cancelled.status == DelegationStatus.CANCELLED

    # t1 completes normally and injects an UNINTERRUPTIBLE context frame with provenance
    finished_t1 = await coord.wait_for_task(t1.task_id, timeout=5.0)
    assert finished_t1.status == DelegationStatus.SUCCEEDED
    append_frames = [f for f in worker.frames if isinstance(f, LLMMessagesAppendFrame)]
    assert len(append_frames) == 1
    assert append_frames[0].interruptible is False
    assert t1.task_id in str(append_frames[0].messages)
    await coord.close()


@pytest.mark.asyncio
async def test_bridge_agent_specialist_llm_tools_and_timeout() -> None:
    plane = _StubExecutionPlane()
    hermes_backend = BridgeAgentSpecialistBackend(
        SpecialistEndpointConfig(
            name="hermes",
            kind="bridge_agent",
            deployment_tier="existing_bridge",
            agent_name="hermes",
            max_retries=0,
        ),
        plane,  # type: ignore[arg-type]
    )
    timeout_backend = _StubSpecialist(
        SpecialistEndpointConfig(
            name="timeout_spec",
            kind="cloud_openai",
            deployment_tier="cloud",
            default_timeout_sec=0.1,
            max_retries=0,
        ),
        delay_sec=1.0,
    )
    coord = SpecialistDelegationCoordinator(
        backends={"hermes": hermes_backend, "timeout_spec": timeout_backend},
    )

    # Register on LLM with cancel_on_interruption=False
    llm = _StubLLM()
    assert coord.register_on_llm(llm, "sess-tools") == 4
    for name in ("delegate_to_specialist", "check_specialist_task", "cancel_specialist_task", "list_specialists"):
        assert name in llm.registered
        assert llm.registered[name][1] is False

    # Inline <delegate> tag routing to Hermes bridge agent
    rec = await coord.handle_inline_delegate_tag(
        "sess-tools",
        {"specialist": "hermes", "prompt": "Check latest PR checks"},
    )
    done = await coord.wait_for_task(rec.task_id, timeout=5.0)
    assert done.status == DelegationStatus.SUCCEEDED
    assert plane.dispatched == [("dispatch_agent", {"agent": "hermes", "prompt": "Check latest PR checks"})]

    # Timeout isolation
    t_rec = await coord.submit(
        DelegationRequest(session_id="sess-tools", specialist="timeout_spec", prompt="Too slow", timeout_sec=0.1)
    )
    t_done = await coord.wait_for_task(t_rec.task_id, timeout=5.0)
    assert t_done.status == DelegationStatus.TIMED_OUT
    await coord.close()


def test_rest_delegation_endpoints_end_to_end() -> None:
    spec = _StubSpecialist(
        SpecialistEndpointConfig(
            name="cloud_fast",
            kind="cloud_openai",
            deployment_tier="cloud",
            model="gpt-4o-mini",
        ),
        response_text="REST specialist answer",
    )
    coord = SpecialistDelegationCoordinator(backends={"cloud_fast": spec})
    cfg = ServerConfig(gemini_api_key="test-key", mount_prebuilt_ui=False)
    app = create_app(cfg, delegation_coordinator=coord)

    with TestClient(app) as client:
        # Register active stub session
        provider = GeminiLiveProvider(cfg)
        caps = provider.capabilities(cfg.gemini_model)
        worker = _StubWorker()
        ctrl = Lane2SessionController(
            session_id="sess-rest-1",
            provider=provider,
            model=cfg.gemini_model,
            voice="Kore",
            capabilities=caps,
            validation=validate_session_request(caps, SessionProviderSpec()),
            worker=worker,  # type: ignore[arg-type]
            metrics=SessionMetricsCollector(session_id="sess-rest-1", provider="gemini_live", model=cfg.gemini_model),
        )
        app.state.registry.register(ctrl)

        specs_resp = client.get("/api/v1/specialists")
        assert specs_resp.status_code == 200
        assert specs_resp.json()["routing_policy"] == "static_config"
        assert specs_resp.json()["specialist_count"] == 1

        create_resp = client.post(
            "/api/v1/sessions/sess-rest-1/delegations",
            json={"specialist": "cloud_fast", "prompt": "Explain Pax Lane 2", "task_category": "architecture"},
        )
        assert create_resp.status_code == 200
        task_id = create_resp.json()["task_id"]

        # Poll briefly for completion
        task_data = {}
        for _ in range(40):
            r = client.get(f"/api/v1/delegations/{task_id}")
            assert r.status_code == 200
            task_data = r.json()
            if task_data["status"] == "succeeded":
                break
            import time
            time.sleep(0.02)

        assert task_data["status"] == "succeeded"
        assert task_data["result_text"] == "REST specialist answer: Explain Pax Lane 2"

        list_resp = client.get("/api/v1/sessions/sess-rest-1/delegations")
        assert list_resp.status_code == 200
        assert len(list_resp.json()["tasks"]) == 1

        tel_resp = client.get("/api/v1/routing/telemetry")
        assert tel_resp.status_code == 200
        assert len(tel_resp.json()["records"]) >= 1
        assert tel_resp.json()["records"][-1]["task_category"] == "architecture"
