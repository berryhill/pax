"""FastAPI + SmallWebRTCRequestHandler server for Pax Lane 2 PoC."""

from __future__ import annotations

import asyncio
import logging
import os
import uuid
from collections import OrderedDict
from contextlib import asynccontextmanager
from typing import Any, Callable

import pipecat
from fastapi import FastAPI, HTTPException
from fastapi.responses import RedirectResponse
from pipecat.transports.smallwebrtc.connection import SmallWebRTCConnection
from pipecat.transports.smallwebrtc.request_handler import (
    ConnectionMode,
    IceCandidate,
    SmallWebRTCPatchRequest,
    SmallWebRTCRequest,
    SmallWebRTCRequestHandler,
)
from pipecat.workers.runner import WorkerRunner
from pydantic import BaseModel, Field

from pax_pipecat import __version__ as SERVER_VERSION
from pax_pipecat.config import ServerConfig
from pax_pipecat.observability import (
    SessionMetricsCollector,
    aggregate_metrics,
    configure_tracing,
)
from pax_pipecat.pipeline import SessionBundle, build_session_bundle

logger = logging.getLogger(__name__)


class PatchCandidatePayload(BaseModel):
    candidate: str
    sdp_mid: str
    sdp_mline_index: int


class PatchOfferPayload(BaseModel):
    pc_id: str
    candidates: list[PatchCandidatePayload] = Field(default_factory=list)


class SessionRegistry:
    """Bounded in-memory registry of active and recent Lane 2 PoC sessions."""

    def __init__(self, max_history: int = 50) -> None:
        self._max_history = max_history
        self._sessions: OrderedDict[str, SessionMetricsCollector] = OrderedDict()

    def register(self, collector: SessionMetricsCollector) -> None:
        self._sessions[collector.session_id] = collector
        self._trim()

    def _trim(self) -> None:
        while len(self._sessions) > self._max_history:
            oldest_key = next(
                (k for k, v in self._sessions.items() if v.ended_at is not None),
                None,
            )
            if oldest_key is None:
                break
            self._sessions.pop(oldest_key, None)

    def collectors(self) -> list[SessionMetricsCollector]:
        return list(self._sessions.values())

    def active_count(self) -> int:
        return sum(1 for c in self._sessions.values() if c.ended_at is None)

    def total_count(self) -> int:
        return len(self._sessions)


def create_app(
    config: ServerConfig | None = None,
    *,
    webrtc_handler: SmallWebRTCRequestHandler | None = None,
    session_factory: Callable[[SmallWebRTCConnection, ServerConfig, str], SessionBundle] = build_session_bundle,
) -> FastAPI:
    """Create the FastAPI application hosting Lane 2 WebRTC signaling & health APIs."""
    cfg = config if config is not None else ServerConfig.from_env()
    os.environ.setdefault("PIPECAT_SCTP_MAX_CHUNK_SIZE", str(cfg.sctp_max_chunk_size))

    tracing_active = configure_tracing(cfg.enable_tracing)
    registry = SessionRegistry(max_history=cfg.max_session_history)
    handler = (
        webrtc_handler
        if webrtc_handler is not None
        else SmallWebRTCRequestHandler(
            ice_servers=cfg.pipecat_ice_servers(),
            connection_mode=ConnectionMode.MULTIPLE,
        )
    )

    runner: WorkerRunner | None = None
    runner_task: asyncio.Task[None] | None = None
    prebuilt_ui_mounted = False

    @asynccontextmanager
    async def lifespan(_app: FastAPI):
        nonlocal runner, runner_task
        runner = WorkerRunner(name="pax-pipecat-runner", handle_sigint=False, handle_sigterm=False)
        _app.state.runner = runner
        runner_task = asyncio.create_task(runner.run(auto_end=False), name="pax-pipecat-worker-runner")
        logger.info(
            "Started Pax Lane 2 Pipecat PoC server (pipecat=%s, model=%s, camera_fps=%d)",
            pipecat.__version__,
            cfg.gemini_model,
            cfg.camera_fps,
        )
        try:
            yield
        finally:
            for collector in registry.collectors():
                collector.mark_ended()
            try:
                await handler.close()
            except Exception as exc:
                logger.warning("Error closing SmallWebRTCRequestHandler: %s", exc)
            if runner is not None:
                try:
                    await runner.cancel("server shutdown")
                except Exception as exc:
                    logger.warning("Error cancelling WorkerRunner: %s", exc)
            if runner_task is not None and not runner_task.done():
                runner_task.cancel()
                try:
                    await runner_task
                except asyncio.CancelledError:
                    pass

    app = FastAPI(
        title="Pax Lane 2 — Pipecat Media & Session Server (PoC)",
        version=SERVER_VERSION,
        lifespan=lifespan,
    )

    async def _on_webrtc_connection(webrtc_connection: SmallWebRTCConnection) -> None:
        session_id = uuid.uuid4().hex[:12]
        bundle = session_factory(webrtc_connection, cfg, session_id)
        registry.register(bundle.metrics)

        @webrtc_connection.event_handler("closed")
        async def _on_closed(_conn: SmallWebRTCConnection) -> None:
            bundle.metrics.mark_ended()

        if runner is None:
            raise RuntimeError("WorkerRunner is not started")
        await runner.add_workers(bundle.worker)

    @app.get("/health")
    async def health() -> dict[str, Any]:
        return {
            "status": "ok",
            "lane": "lane2-pipecat",
            "server_version": SERVER_VERSION,
            "pipecat_version": pipecat.__version__,
            "webrtc_transport": "smallwebrtc",
            "prebuilt_ui_mounted": prebuilt_ui_mounted,
            "tracing_active": tracing_active,
            "active_sessions": registry.active_count(),
            "total_sessions": registry.total_count(),
            **cfg.safe_summary(),
        }

    @app.get("/api/v1/sessions")
    async def list_sessions() -> dict[str, Any]:
        return {
            "active_sessions": registry.active_count(),
            "total_sessions": registry.total_count(),
            "sessions": [c.summary() for c in registry.collectors()],
        }

    @app.get("/api/v1/metrics/summary")
    async def metrics_summary() -> dict[str, Any]:
        return aggregate_metrics(registry.collectors())

    @app.post("/api/offer")
    async def offer(payload: dict[str, Any]) -> dict[str, Any]:
        if not cfg.gemini_api_key:
            raise HTTPException(
                status_code=503,
                detail="GEMINI_API_KEY is not configured on pax-pipecat-server",
            )
        try:
            request = SmallWebRTCRequest.from_dict(payload)
        except Exception as exc:
            raise HTTPException(status_code=400, detail=f"Invalid WebRTC offer payload: {exc}") from exc

        answer = await handler.handle_web_request(
            request=request,
            webrtc_connection_callback=_on_webrtc_connection,
        )
        if answer is None:
            raise HTTPException(status_code=500, detail="WebRTC handler returned no SDP answer")
        return answer

    @app.patch("/api/offer")
    async def patch_offer(payload: PatchOfferPayload) -> dict[str, str]:
        patch_request = SmallWebRTCPatchRequest(
            pc_id=payload.pc_id,
            candidates=[
                IceCandidate(
                    candidate=c.candidate,
                    sdp_mid=c.sdp_mid,
                    sdp_mline_index=c.sdp_mline_index,
                )
                for c in payload.candidates
            ],
        )
        await handler.handle_patch_request(patch_request)
        return {"status": "ok"}

    if cfg.mount_prebuilt_ui:
        try:
            from pipecat_ai_prebuilt.frontend import PipecatPrebuiltUI

            app.mount("/client", PipecatPrebuiltUI, name="pipecat-prebuilt-ui")
            prebuilt_ui_mounted = True

            @app.get("/", include_in_schema=False)
            async def root_redirect() -> RedirectResponse:
                return RedirectResponse(url="/client/")
        except ImportError:
            logger.info("pipecat-ai-prebuilt not installed; skipping /client mount.")

    app.state.config = cfg
    app.state.registry = registry
    app.state.runner = runner
    app.state.webrtc_handler = handler
    return app
