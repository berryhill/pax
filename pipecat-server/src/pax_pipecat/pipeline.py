"""Pipecat 1.17.0 PipelineWorker factory for Lane 2 reference sessions."""

from __future__ import annotations

import logging
from dataclasses import dataclass
from typing import Any

from pipecat.audio.vad.silero import SileroVADAnalyzer
from pipecat.pipeline.pipeline import Pipeline
from pipecat.pipeline.worker import PipelineParams, PipelineWorker, ProcessorUnusablePolicy
from pipecat.processors.aggregators.llm_context import LLMContext
from pipecat.processors.aggregators.llm_response_universal import (
    LLMContextAggregatorPair,
    LLMUserAggregatorParams,
)
from pipecat.services.google.gemini_live.llm import (
    ContextWindowCompressionParams,
    GeminiLiveLLMService,
    GeminiModalities,
)
from pipecat.transports.base_transport import TransportParams, VideoInSourceParams
from pipecat.transports.smallwebrtc.connection import SmallWebRTCConnection
from pipecat.transports.smallwebrtc.transport import SmallWebRTCTransport

from pax_pipecat.config import ServerConfig
from pax_pipecat.observability import SessionMetricsCollector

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


def build_gemini_live_service(config: ServerConfig) -> GeminiLiveLLMService:
    """Construct GeminiLiveLLMService using non-deprecated Pipecat 1.17.0 Settings."""
    if not config.gemini_api_key:
        raise ValueError("GEMINI_API_KEY is required to start a Gemini Live Lane 2 session")

    settings = GeminiLiveLLMService.Settings(
        model=config.gemini_model,
        voice=config.gemini_voice,
        language=config.gemini_language,
        modalities=GeminiModalities.AUDIO,
        system_instruction=config.system_instruction,
        context_window_compression=ContextWindowCompressionParams(
            enabled=config.enable_context_compression,
        ),
    )
    return GeminiLiveLLMService(
        api_key=config.gemini_api_key,
        settings=settings,
        inference_on_context_initialization=False,
    )


def build_transport_params(config: ServerConfig) -> TransportParams:
    """Build SmallWebRTCTransport params with bidirectional audio and >=1 FPS camera video."""
    return TransportParams(
        audio_in_enabled=True,
        audio_out_enabled=True,
        audio_in_sample_rate=config.audio_in_sample_rate,
        audio_out_sample_rate=config.audio_out_sample_rate,
        video_in_enabled=True,
        video_in_sources={
            "camera": VideoInSourceParams(framerate=config.camera_fps),
        },
    )


def build_session_bundle(
    webrtc_connection: SmallWebRTCConnection,
    config: ServerConfig,
    session_id: str,
    *,
    llm_service: Any | None = None,
    enable_silero_vad: bool | None = None,
) -> SessionBundle:
    """Assemble a canonical Pipecat 1.17.0 PipelineWorker for a WebRTC session."""
    transport = SmallWebRTCTransport(
        webrtc_connection=webrtc_connection,
        params=build_transport_params(config),
    )

    llm = llm_service if llm_service is not None else build_gemini_live_service(config)
    use_vad = config.enable_silero_vad if enable_silero_vad is None else enable_silero_vad
    vad_analyzer = SileroVADAnalyzer() if use_vad else None

    context = LLMContext()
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
        provider="gemini_live",
        model=config.gemini_model,
        metrics_path=config.metrics_path,
    )
    latency_obs, service_obs, turn_obs = metrics.create_observers()

    worker = PipelineWorker(
        pipeline,
        name=f"pax-session-{session_id}",
        conversation_id=session_id,
        enable_tracing=config.enable_tracing,
        enable_turn_tracking=True,
        additional_span_attributes={
            "pax.lane": "lane2-pipecat",
            "pax.provider": "gemini_live",
            "pax.model": config.gemini_model,
        },
        processor_unusable_policy=ProcessorUnusablePolicy.END,
        params=PipelineParams(
            audio_in_sample_rate=config.audio_in_sample_rate,
            audio_out_sample_rate=config.audio_out_sample_rate,
            enable_metrics=True,
            enable_usage_metrics=True,
        ),
        observers=[latency_obs, service_obs, turn_obs],
    )

    @transport.event_handler("on_client_disconnected")
    async def _on_client_disconnected(_transport: Any, _client: Any) -> None:
        logger.info("Lane 2 client disconnected (session=%s, pc_id=%s)", session_id, webrtc_connection.pc_id)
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
        observers=(latency_obs, service_obs, turn_obs),
    )
