"""FastAPI + SmallWebRTCRequestHandler server for Pax Lane 2."""

from __future__ import annotations

import asyncio
import base64
import logging
import os
import uuid
from collections import OrderedDict
from contextlib import asynccontextmanager
from typing import Any, Callable

import pipecat
from fastapi import FastAPI, HTTPException, Request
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
from pax_pipecat.auth import (
    AuthError,
    PaxAuthVerifier,
    SignalingTokenManager,
    mint_coturn_ice_servers,
)
from pax_pipecat.config import ServerConfig
from pax_pipecat.execution.plane import MultiBridgeExecutionPlane
from pax_pipecat.observability import (
    SessionMetricsCollector,
    aggregate_metrics,
    configure_tracing,
)
from pax_pipecat.pipeline import SessionBundle, build_session_bundle
from pax_pipecat.providers import (
    Lane2SessionController,
    PrimaryS2SProvider,
    ProviderLifecycleError,
    ProviderNotConfiguredError,
    ProviderNotFoundError,
    ProviderRegistry,
    SessionProviderSpec,
    UnsupportedCapabilityError,
    build_default_registry,
    validate_session_request,
)

logger = logging.getLogger(__name__)


class PatchCandidatePayload(BaseModel):
    candidate: str
    sdp_mid: str
    sdp_mline_index: int


class PatchOfferPayload(BaseModel):
    pc_id: str
    candidates: list[PatchCandidatePayload] = Field(default_factory=list)


class ContextInjectionPayload(BaseModel):
    text: str = Field(min_length=1, max_length=16000)
    role: str = Field(default="developer")
    run_llm: bool = True
    provenance: dict[str, Any] | None = None


class ImageInjectionPayload(BaseModel):
    image_base64: str = Field(min_length=8, max_length=6_000_000)
    mime_type: str = Field(default="image/jpeg")
    caption: str | None = Field(default=None, max_length=4000)
    run_llm: bool = True
    mode: str = Field(default="still")
    source: str | None = None
    capture_id: str | None = None


class SessionRegistry:
    """Bounded in-memory registry of active and recent Lane 2 session controllers."""

    def __init__(self, max_history: int = 50) -> None:
        self._max_history = max_history
        self._controllers: OrderedDict[str, Lane2SessionController] = OrderedDict()
        self._pc_id_map: dict[str, str] = {}

    def register(self, controller: Lane2SessionController, *, pc_id: str | None = None) -> None:
        self._controllers[controller.session_id] = controller
        if pc_id:
            self._pc_id_map[pc_id] = controller.session_id
        self._trim()

    def get(self, session_id: str) -> Lane2SessionController | None:
        direct = self._controllers.get(session_id)
        if direct is not None:
            return direct
        mapped = self._pc_id_map.get(session_id)
        return self._controllers.get(mapped) if mapped else None

    def _trim(self) -> None:
        while len(self._controllers) > self._max_history:
            oldest_key = next(
                (k for k, v in self._controllers.items() if v.metrics.ended_at is not None),
                None,
            )
            if oldest_key is None:
                break
            self._controllers.pop(oldest_key, None)
            self._pc_id_map = {k: v for k, v in self._pc_id_map.items() if v != oldest_key}

    def controllers(self) -> list[Lane2SessionController]:
        return list(self._controllers.values())

    def collectors(self) -> list[SessionMetricsCollector]:
        return [ctrl.metrics for ctrl in self._controllers.values()]

    def active_count(self) -> int:
        return sum(1 for ctrl in self._controllers.values() if ctrl.metrics.ended_at is None)

    def total_count(self) -> int:
        return len(self._controllers)


def _extract_session_spec(payload: dict[str, Any]) -> SessionProviderSpec:
    """Extract optional session-start provider selection from WebRTC offer payload."""
    source = payload.get("request_data") or payload.get("requestData") or {}
    if not isinstance(source, dict):
        source = {}
    return SessionProviderSpec(
        provider_id=source.get("provider_id") or source.get("provider"),
        model=source.get("model"),
        voice=source.get("voice"),
        language=source.get("language"),
        system_instruction=source.get("system_instruction"),
        enable_video=source.get("enable_video"),
        camera_fps=source.get("camera_fps"),
        enable_tools=source.get("enable_tools"),
        reference_voice_path=source.get("reference_voice_path"),
    )


def create_app(
    config: ServerConfig | None = None,
    *,
    provider_registry: ProviderRegistry | None = None,
    execution_plane: MultiBridgeExecutionPlane | None = None,
    webrtc_handler: SmallWebRTCRequestHandler | None = None,
    session_factory: Callable[..., SessionBundle] = build_session_bundle,
) -> FastAPI:
    """Create the FastAPI application hosting Lane 2 WebRTC signaling & provider APIs."""
    cfg = config if config is not None else ServerConfig.from_env()
    os.environ.setdefault("PIPECAT_SCTP_MAX_CHUNK_SIZE", str(cfg.sctp_max_chunk_size))

    tracing_active = configure_tracing(cfg.enable_tracing)
    providers = provider_registry if provider_registry is not None else build_default_registry(cfg)
    registry = SessionRegistry(max_history=cfg.max_session_history)
    auth_verifier = PaxAuthVerifier(cfg.allowed_devices)
    token_manager = SignalingTokenManager(cfg.signaling_token_secret or None)

    async def _authenticate_request(
        request: Request,
        *,
        allow_signaling_token: bool = True,
    ) -> str | None:
        """Authenticate using Pax v1 Ed25519 headers or short-lived signaling bearer token."""
        headers = request.headers
        auth_header = headers.get("authorization", "").strip()
        if allow_signaling_token and auth_header.lower().startswith("bearer "):
            token = auth_header[7:].strip()
            try:
                return token_manager.verify(token)
            except AuthError as exc:
                raise HTTPException(
                    status_code=401,
                    detail={"code": exc.code, "message": str(exc)},
                ) from exc

        has_pax = auth_verifier.has_pax_headers(headers)
        if has_pax and (cfg.require_auth or auth_verifier.device_count > 0):
            body = await request.body()
            path_and_query = request.url.path
            if request.url.query:
                path_and_query = f"{path_and_query}?{request.url.query}"
            try:
                return auth_verifier.verify_request(
                    method=request.method,
                    url_or_path=path_and_query,
                    body=body,
                    headers=headers,
                )
            except AuthError as exc:
                raise HTTPException(
                    status_code=401,
                    detail={"code": exc.code, "message": str(exc)},
                ) from exc

        if cfg.require_auth:
            raise HTTPException(
                status_code=401,
                detail={
                    "code": "AUTH_REQUIRED",
                    "message": "Authenticated Pax Ed25519 signature or signaling token required",
                },
            )
        return None
    bridges = (
        execution_plane
        if execution_plane is not None
        else MultiBridgeExecutionPlane(cfg.bridges)
    )

    async def _forward_bridge_push(text: str, provenance: dict[str, Any]) -> None:
        for ctrl in registry.controllers():
            if not ctrl.active or not ctrl.capabilities.supports_context_injection:
                continue
            try:
                await ctrl.inject_context(
                    text,
                    role="developer",
                    run_llm=True,
                    provenance=provenance,
                )
            except Exception as exc:
                logger.warning(
                    "Failed injecting bridge push into session '%s': %s",
                    ctrl.session_id,
                    exc,
                )

    bridges.set_event_sink(_forward_bridge_push)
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
        await bridges.start()
        logger.info(
            "Started Pax Lane 2 Pipecat server (pipecat=%s, default_provider=%s, bridges=%d/%d)",
            pipecat.__version__,
            providers.default_provider_id,
            len(bridges.connected_clients()),
            len(cfg.bridges),
        )
        try:
            yield
        finally:
            for collector in registry.collectors():
                collector.mark_ended()
            try:
                await bridges.close()
            except Exception as exc:
                logger.warning("Error closing MultiBridgeExecutionPlane: %s", exc)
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
        title="Pax Lane 2 — Pipecat Media & Session Server",
        version=SERVER_VERSION,
        lifespan=lifespan,
    )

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
            "providers": providers.list_providers(),
            "execution_plane": bridges.status_summary(),
            **cfg.safe_summary(),
        }

    @app.get("/api/v1/bridges")
    async def list_bridges() -> dict[str, Any]:
        return bridges.status_summary()

    @app.get("/api/v1/providers")
    async def list_providers() -> dict[str, Any]:
        return {
            "default_provider": providers.default_provider_id,
            "providers": providers.list_providers(),
        }

    @app.api_route("/api/v1/ice-config", methods=["GET", "POST"])
    async def ice_config(request: Request) -> dict[str, Any]:
        device_id = await _authenticate_request(request, allow_signaling_token=False)
        subject = device_id or "anonymous"
        servers: list[dict[str, Any]] = [
            item.model_dump(exclude_none=True) for item in cfg.ice_servers
        ]
        if cfg.turn_urls and cfg.turn_secret:
            servers.extend(
                mint_coturn_ice_servers(
                    cfg.turn_urls,
                    cfg.turn_secret,
                    device_id=subject,
                    ttl_seconds=cfg.turn_ttl_seconds,
                )
            )
        signaling_token, token_exp = token_manager.issue(
            device_id=subject,
            ttl_seconds=cfg.signaling_token_ttl_seconds,
        )
        return {
            "ice_servers": servers,
            "turn_ttl_seconds": cfg.turn_ttl_seconds,
            "auth_required": cfg.require_auth,
            "authenticated_device_id": device_id,
            "signaling_token": signaling_token,
            "signaling_token_expires_at": token_exp,
        }

    @app.get("/api/v1/sessions")
    async def list_sessions() -> dict[str, Any]:
        return {
            "active_sessions": registry.active_count(),
            "total_sessions": registry.total_count(),
            "sessions": [ctrl.summary() for ctrl in registry.controllers()],
        }

    @app.post("/api/v1/sessions/{session_id}/context")
    async def inject_session_context(
        session_id: str,
        payload: ContextInjectionPayload,
        request: Request,
    ) -> dict[str, Any]:
        await _authenticate_request(request)
        controller = registry.get(session_id)
        if controller is None:
            raise HTTPException(status_code=404, detail=f"Session '{session_id}' not found")
        try:
            return await controller.inject_context(
                payload.text,
                role=payload.role,
                run_llm=payload.run_llm,
                provenance=payload.provenance,
            )
        except UnsupportedCapabilityError as exc:
            raise HTTPException(status_code=400, detail={"code": exc.code, "message": str(exc), **exc.details}) from exc
        except ProviderLifecycleError as exc:
            raise HTTPException(status_code=409, detail={"code": exc.code, "message": str(exc), **exc.details}) from exc

    @app.post("/api/v1/sessions/{session_id}/image")
    async def inject_session_image(
        session_id: str,
        payload: ImageInjectionPayload,
        request: Request,
    ) -> dict[str, Any]:
        device_id = await _authenticate_request(request)
        controller = registry.get(session_id)
        if controller is None:
            raise HTTPException(status_code=404, detail=f"Session '{session_id}' not found")
        if payload.mode not in {"still", "stream"}:
            raise HTTPException(status_code=400, detail="mode must be 'still' or 'stream'")
        try:
            raw_bytes = base64.b64decode(payload.image_base64, validate=True)
        except Exception as exc:
            raise HTTPException(status_code=400, detail=f"Invalid base64 image payload: {exc}") from exc
        if len(raw_bytes) > 4 * 1024 * 1024:
            raise HTTPException(status_code=413, detail="Image payload exceeds 4 MiB limit")
        try:
            return await controller.inject_image(
                raw_bytes,
                caption=payload.caption,
                run_llm=payload.run_llm,
                mode=payload.mode,
                user_id=device_id or "",
            )
        except UnsupportedCapabilityError as exc:
            raise HTTPException(status_code=400, detail={"code": exc.code, "message": str(exc), **exc.details}) from exc
        except ProviderLifecycleError as exc:
            raise HTTPException(status_code=409, detail={"code": exc.code, "message": str(exc), **exc.details}) from exc
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

    @app.post("/api/v1/sessions/{session_id}/interrupt")
    async def interrupt_session_speech(session_id: str, request: Request) -> dict[str, Any]:
        await _authenticate_request(request)
        controller = registry.get(session_id)
        if controller is None:
            raise HTTPException(status_code=404, detail=f"Session '{session_id}' not found")
        try:
            return await controller.interrupt_speech()
        except ProviderLifecycleError as exc:
            raise HTTPException(status_code=409, detail={"code": exc.code, "message": str(exc), **exc.details}) from exc

    @app.get("/api/v1/metrics/summary")
    async def metrics_summary() -> dict[str, Any]:
        return aggregate_metrics(registry.collectors())

    @app.post("/api/offer")
    async def offer(payload: dict[str, Any], http_request: Request) -> dict[str, Any]:
        await _authenticate_request(http_request)
        try:
            spec = _extract_session_spec(payload)
            selected_provider: PrimaryS2SProvider = providers.resolve(spec.provider_id)
        except ProviderNotFoundError as exc:
            raise HTTPException(
                status_code=400,
                detail={"code": exc.code, "message": str(exc), **exc.details},
            ) from exc
        except Exception as exc:
            raise HTTPException(status_code=400, detail=f"Invalid provider options: {exc}") from exc

        if not selected_provider.is_configured():
            raise HTTPException(
                status_code=503,
                detail=f"Provider '{selected_provider.provider_id}' is not configured on pax-pipecat-server (check GEMINI_API_KEY / provider credentials)",
            )

        target_model = (spec.model or selected_provider.default_model()).strip()
        try:
            validate_session_request(
                selected_provider.capabilities(target_model),
                spec,
                default_camera_fps=cfg.camera_fps,
            )
        except UnsupportedCapabilityError as exc:
            raise HTTPException(
                status_code=400,
                detail={"code": exc.code, "message": str(exc), **exc.details},
            ) from exc

        try:
            request = SmallWebRTCRequest.from_dict(payload)
        except Exception as exc:
            raise HTTPException(status_code=400, detail=f"Invalid WebRTC offer payload: {exc}") from exc

        session_id = uuid.uuid4().hex[:12]

        async def _on_webrtc_connection(webrtc_connection: SmallWebRTCConnection) -> None:
            bundle = session_factory(
                webrtc_connection,
                cfg,
                session_id,
                provider=selected_provider,
                session_spec=spec,
                execution_plane=bridges,
            )
            registry.register(bundle.controller, pc_id=getattr(webrtc_connection, "pc_id", None))

            @webrtc_connection.event_handler("closed")
            async def _on_closed(_conn: SmallWebRTCConnection) -> None:
                bundle.metrics.mark_ended()

            if runner is None:
                raise RuntimeError("WorkerRunner is not started")
            await runner.add_workers(bundle.worker)

        try:
            answer = await handler.handle_web_request(
                request=request,
                webrtc_connection_callback=_on_webrtc_connection,
            )
        except ProviderNotConfiguredError as exc:
            raise HTTPException(status_code=503, detail=str(exc)) from exc

        if answer is None:
            raise HTTPException(status_code=500, detail="WebRTC handler returned no SDP answer")
        return {
            **answer,
            "session_id": session_id,
            "provider_id": selected_provider.provider_id,
            "model": target_model,
        }

    @app.patch("/api/offer")
    async def patch_offer(payload: PatchOfferPayload, http_request: Request) -> dict[str, str]:
        await _authenticate_request(http_request)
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
    app.state.providers = providers
    app.state.execution_plane = bridges
    app.state.registry = registry
    app.state.runner = runner
    app.state.webrtc_handler = handler
    return app
