"""Pipecat 1.17.0 PipelineWorker factory for Lane 2 capability-aware sessions."""

from __future__ import annotations

import logging
from dataclasses import dataclass
from typing import Any

from pipecat.adapters.llm.schemas.tools_schema import ToolsSchema
from pipecat.audio.vad.silero import SileroVADAnalyzer
from pipecat.pipeline.pipeline import Pipeline
from pipecat.pipeline.worker import PipelineParams, PipelineWorker, ProcessorUnusablePolicy
from pipecat.processors.aggregators.llm_context import LLMContext
from pipecat.processors.aggregators.llm_response_universal import (
    LLMContextAggregatorPair,
    LLMUserAggregatorParams,
)
from pipecat.services.google.gemini_live.llm import GeminiLiveLLMService
from pipecat.transports.base_transport import TransportParams, VideoInSourceParams
from pipecat.transports.smallwebrtc.connection import SmallWebRTCConnection
from pipecat.transports.smallwebrtc.transport import SmallWebRTCTransport

from pax_pipecat.config import ServerConfig
from pax_pipecat.delegation.coordinator import SpecialistDelegationCoordinator
from pax_pipecat.delegation.models import DelegationRequest
from pax_pipecat.execution.plane import MultiBridgeExecutionPlane
from pax_pipecat.observability import SessionMetricsCollector
from pax_pipecat.providers import (
    CapabilityValidationResult,
    GeminiLiveProvider,
    Lane2SessionController,
    PrimaryS2SProvider,
    ProviderCapabilities,
    SessionProviderSpec,
    VllmOmniDuplexLLMService,
    validate_session_request,
)
from pax_pipecat.state import (
    DEFAULT_USER_ID,
    BridgeMemorySyncClient,
    Lane2SessionStateRepository,
    SessionRecoveryBundle,
    SessionStateObserver,
)

logger = logging.getLogger(__name__)


@dataclass
class SessionBundle:
    """Assembled Lane 2 session components ready to execute on WorkerRunner."""

    session_id: str
    pc_id: str
    transport: SmallWebRTCTransport
    llm: Any
    pipeline: Pipeline
    worker: PipelineWorker
    metrics: SessionMetricsCollector
    observers: tuple[Any, ...]
    controller: Lane2SessionController
    capabilities: ProviderCapabilities
    validation: CapabilityValidationResult


def build_gemini_live_service(config: ServerConfig) -> GeminiLiveLLMService:
    """Construct GeminiLiveLLMService via GeminiLiveProvider (non-deprecated Settings)."""
    return GeminiLiveProvider(config).build_llm_service(SessionProviderSpec())


def build_transport_params(
    config: ServerConfig,
    *,
    capabilities: ProviderCapabilities | None = None,
    validation: CapabilityValidationResult | None = None,
) -> TransportParams:
    """Build SmallWebRTCTransport params honoring provider audio/video capabilities."""
    audio_in_rate = capabilities.input_sample_rate if capabilities else config.audio_in_sample_rate
    audio_out_rate = capabilities.output_sample_rate if capabilities else config.audio_out_sample_rate

    if validation is not None:
        video_enabled = validation.effective_video_enabled
        camera_fps = validation.effective_camera_fps
    else:
        video_enabled = True
        camera_fps = config.camera_fps

    video_sources = (
        {"camera": VideoInSourceParams(framerate=max(1, camera_fps))}
        if video_enabled
        else {}
    )
    return TransportParams(
        audio_in_enabled=True,
        audio_out_enabled=True,
        audio_in_sample_rate=audio_in_rate,
        audio_out_sample_rate=audio_out_rate,
        video_in_enabled=video_enabled,
        video_in_sources=video_sources,
    )


def build_session_bundle(
    webrtc_connection: SmallWebRTCConnection,
    config: ServerConfig,
    session_id: str,
    *,
    provider: PrimaryS2SProvider | None = None,
    session_spec: SessionProviderSpec | None = None,
    execution_plane: MultiBridgeExecutionPlane | None = None,
    delegation_coordinator: SpecialistDelegationCoordinator | None = None,
    state_repository: Lane2SessionStateRepository | None = None,
    bridge_sync: BridgeMemorySyncClient | None = None,
    recovery_bundle: SessionRecoveryBundle | None = None,
    user_id: str = DEFAULT_USER_ID,
    llm_service: Any | None = None,
    enable_silero_vad: bool | None = None,
) -> SessionBundle:
    """Assemble a canonical Pipecat 1.17.0 PipelineWorker for a capability-gated WebRTC session."""
    active_provider = provider if provider is not None else GeminiLiveProvider(config)
    spec = session_spec if session_spec is not None else SessionProviderSpec()
    resolved_model = (spec.model or active_provider.default_model()).strip()
    resolved_voice = (spec.voice or active_provider.default_voice()).strip()

    capabilities = active_provider.capabilities(resolved_model)
    validation = validate_session_request(
        capabilities,
        spec,
        default_camera_fps=config.camera_fps,
    )

    standard_tools: list[Any] = []
    effective_spec = spec
    if execution_plane is not None and validation.effective_tools_enabled:
        bridge_schema = execution_plane.build_tools_schema()
        if bridge_schema is not None:
            standard_tools.extend(bridge_schema.standard_tools)
        briefing = execution_plane.merged_instructions()
        if briefing:
            base_prompt = (
                spec.system_instruction
                if spec.system_instruction is not None
                else config.system_instruction
            )
            merged_prompt = f"<fleet_briefing>\n{briefing}\n</fleet_briefing>\n\n{base_prompt}"
            effective_spec = spec.model_copy(update={"system_instruction": merged_prompt})

    if delegation_coordinator is not None and validation.effective_tools_enabled:
        standard_tools.extend(delegation_coordinator.build_function_schemas())

    if recovery_bundle is not None and recovery_bundle.turns:
        recovery_brief = recovery_bundle.to_system_briefing()
        if recovery_brief:
            base_prompt = (
                effective_spec.system_instruction
                if effective_spec.system_instruction is not None
                else config.system_instruction
            )
            effective_spec = effective_spec.model_copy(
                update={
                    "system_instruction": (
                        f"<recovered_session>\n{recovery_brief}\n</recovered_session>\n\n{base_prompt}"
                    )
                }
            )

    tools_schema = ToolsSchema(standard_tools=standard_tools) if standard_tools else None

    transport = SmallWebRTCTransport(
        webrtc_connection=webrtc_connection,
        params=build_transport_params(
            config,
            capabilities=capabilities,
            validation=validation,
        ),
    )

    llm = llm_service if llm_service is not None else active_provider.build_llm_service(effective_spec)
    if execution_plane is not None and validation.effective_tools_enabled:
        execution_plane.register_on_llm(llm)
    if delegation_coordinator is not None and validation.effective_tools_enabled:
        delegation_coordinator.register_on_llm(llm, session_id)
        if isinstance(llm, VllmOmniDuplexLLMService):

            async def _bridge_vllm_delegate(prompt: str, call_id: str | None) -> dict[str, Any]:
                record = await delegation_coordinator.submit(
                    DelegationRequest(
                        session_id=session_id,
                        prompt=prompt,
                        task_category="general",
                        metadata={
                            "source_provider": active_provider.provider_id,
                            "call_id": call_id,
                        },
                    )
                )
                return {
                    "status": "accepted_async",
                    "task_id": record.task_id,
                    "specialist": record.executed_specialist,
                    "message": (
                        "Delegated asynchronously to Pax backend; continue conversing naturally "
                        "and incorporate the result when it arrives."
                    ),
                }

            llm.set_delegate_callback(_bridge_vllm_delegate)

    use_vad = config.enable_silero_vad if enable_silero_vad is None else enable_silero_vad
    vad_analyzer = SileroVADAnalyzer() if use_vad else None

    initial_messages = recovery_bundle.to_llm_messages() if recovery_bundle is not None else []
    context = (
        LLMContext(messages=initial_messages, tools=tools_schema)
        if tools_schema is not None
        else LLMContext(messages=initial_messages)
    )
    context_aggregator = LLMContextAggregatorPair(
        context,
        user_params=LLMUserAggregatorParams(vad_analyzer=vad_analyzer),
    )

    pipeline = Pipeline(
        [
            transport.input(),
            context_aggregator.user(),
            llm,
            transport.output(),
            context_aggregator.assistant(),
        ]
    )

    metrics = SessionMetricsCollector(
        session_id=session_id,
        provider=active_provider.provider_id,
        model=resolved_model,
        metrics_path=config.metrics_path,
    )
    latency_obs, service_obs, turn_obs = metrics.create_observers()
    observers_list: list[Any] = [latency_obs, service_obs, turn_obs]
    if state_repository is not None:
        observers_list.append(
            SessionStateObserver(
                session_id=session_id,
                user_id=user_id,
                repository=state_repository,
                bridge_sync=bridge_sync,
            )
        )

    worker = PipelineWorker(
        pipeline,
        name=f"pax-session-{session_id}",
        conversation_id=session_id,
        enable_tracing=config.enable_tracing,
        enable_turn_tracking=True,
        additional_span_attributes={
            "pax.lane": "lane2-pipecat",
            "pax.provider": active_provider.provider_id,
            "pax.model": resolved_model,
        },
        processor_unusable_policy=ProcessorUnusablePolicy.END,
        params=PipelineParams(
            audio_in_sample_rate=capabilities.input_sample_rate,
            audio_out_sample_rate=capabilities.output_sample_rate,
            enable_metrics=True,
            enable_usage_metrics=True,
        ),
        observers=observers_list,
    )

    controller = Lane2SessionController(
        session_id=session_id,
        provider=active_provider,
        model=resolved_model,
        voice=resolved_voice,
        capabilities=capabilities,
        validation=validation,
        worker=worker,
        metrics=metrics,
    )

    @transport.event_handler("on_client_disconnected")
    async def _on_client_disconnected(_transport: Any, _client: Any) -> None:
        logger.info(
            "Lane 2 client disconnected (session=%s, provider=%s, pc_id=%s)",
            session_id,
            active_provider.provider_id,
            webrtc_connection.pc_id,
        )
        metrics.mark_ended()
        await worker.cancel()

    return SessionBundle(
        session_id=session_id,
        pc_id=getattr(webrtc_connection, "pc_id", session_id),
        transport=transport,
        llm=llm,
        pipeline=pipeline,
        worker=worker,
        metrics=metrics,
        observers=tuple(observers_list),
        controller=controller,
        capabilities=capabilities,
        validation=validation,
    )
