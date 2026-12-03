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
from fastapi.responses import JSONResponse, RedirectResponse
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
from pax_pipecat.delegation import (
    DelegationPriority,
    DelegationQuotaError,
    DelegationRequest,
    DelegationStatus,
    DelegationTaskRecord,
    SpecialistDelegationCoordinator,
    SpecialistNotFoundError,
)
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
from pax_pipecat.state import (
    DEFAULT_USER_ID,
    BridgeMemorySyncClient,
    Lane2SessionStateRepository,
    SecretRedactingLogFilter,
    SessionAccessError,
    SessionRecoveryBundle,
)
from pax_pipecat.topology import TopologyProbeEngine

logger = logging.getLogger(__name__)
logging.getLogger("pax_pipecat").addFilter(SecretRedactingLogFilter())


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


class DelegationCreatePayload(BaseModel):
    specialist: str | None = Field(default=None, max_length=64)
    prompt: str = Field(min_length=1, max_length=32000)
    task_category: str = Field(default="general", max_length=64)
    priority: DelegationPriority = DelegationPriority.NORMAL
    timeout_sec: float | None = Field(default=None, ge=0.1, le=600.0)
    max_retries: int | None = Field(default=None, ge=0, le=5)
    image_base64: str | None = None
    context_summary: str | None = Field(default=None, max_length=16000)
    metadata: dict[str, Any] = Field(default_factory=dict)


class TurnCommitPayload(BaseModel):
    role: str = Field(default="user")
    text: str = Field(min_length=1, max_length=16000)
    source: str = Field(default="api", max_length=64)
    provenance: dict[str, Any] | None = None
    incognito: bool | None = None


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
        resume_session_id=source.get("resume_session_id") or source.get("session_id"),
        user_id=source.get("user_id"),
        incognito=source.get("incognito"),
    )


def create_app(
    config: ServerConfig | None = None,
    *,
    provider_registry: ProviderRegistry | None = None,
    execution_plane: MultiBridgeExecutionPlane | None = None,
    delegation_coordinator: SpecialistDelegationCoordinator | None = None,
    state_repository: Lane2SessionStateRepository | None = None,
    bridge_sync_client: BridgeMemorySyncClient | None = None,
    topology_probe: TopologyProbeEngine | None = None,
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
    delegations = (
        delegation_coordinator
        if delegation_coordinator is not None
        else SpecialistDelegationCoordinator(
            cfg.specialists,
            execution_plane=bridges,
            max_concurrent_tasks=cfg.max_concurrent_delegations,
            max_tasks_per_session=cfg.max_delegations_per_session,
            telemetry_path=cfg.routing_telemetry_path,
        )
    )

    async def _forward_specialist_result(record: DelegationTaskRecord) -> None:
        ctrl = registry.get(record.session_id)
        if ctrl is None or not ctrl.active or not ctrl.capabilities.supports_context_injection:
            return
        if record.status == DelegationStatus.SUCCEEDED:
            body = record.result_text or "(completed with empty output)"
        else:
            body = (
                f"Specialist '{record.executed_specialist}' ended with "
                f"status={record.status.value}: {record.error}"
            )
        try:
            await ctrl.inject_context(
                body,
                role="developer",
                run_llm=True,
                provenance=record.provenance,
            )
        except Exception as exc:
            logger.warning(
                "Failed injecting specialist result '%s' into session '%s': %s",
                record.task_id,
                record.session_id,
                exc,
            )

    async def _forward_specialist_frame(session_id: str, frame: Any) -> None:
        ctrl = registry.get(session_id)
        if ctrl is not None and ctrl.active:
            await ctrl.worker.queue_frame(frame)

    delegations.set_result_sink(_forward_specialist_result)
    delegations.set_frame_sink(_forward_specialist_frame)

    state_repo = (
        state_repository
        if state_repository is not None
        else Lane2SessionStateRepository(
            cfg.state_db_path,
            ttl_days=cfg.state_ttl_days,
            default_incognito=cfg.default_incognito,
            retain_visual_summaries=cfg.retain_visual_summaries,
        )
    )
    bridge_sync = (
        bridge_sync_client
        if bridge_sync_client is not None
        else BridgeMemorySyncClient(
            cfg.bridges,
            state_repo,
            enabled=cfg.bridge_sync_enabled,
        )
    )
    topology = (
        topology_probe
        if topology_probe is not None
        else TopologyProbeEngine(
            cfg,
            providers=providers,
            bridges=bridges,
            delegations=delegations,
        )
    )

    def _persist_delegation_record(record: DelegationTaskRecord) -> None:
        try:
            state_repo.upsert_delegation_record(record)
        except Exception as exc:
            logger.warning("Failed persisting delegation record '%s': %s", record.task_id, exc)

    delegations.add_observer(_persist_delegation_record)

    def _resolve_caller_user(request: Request, device_id: str | None, fallback: str | None = None) -> str:
        if device_id:
            return device_id
        hdr = request.headers.get("x-pax-user-id", "").strip()
        if hdr:
            return hdr
        if fallback and fallback.strip():
            return fallback.strip()
        return DEFAULT_USER_ID

    def _request_incognito(request: Request, explicit: bool | None = None) -> bool | None:
        if explicit is not None:
            return bool(explicit)
        hdr = request.headers.get("x-fleet-incognito", "").strip().lower()
        if hdr in {"1", "true", "yes"}:
            return True
        if hdr in {"0", "false", "no"}:
            return False
        return None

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
                await delegations.close()
            except Exception as exc:
                logger.warning("Error closing SpecialistDelegationCoordinator: %s", exc)
            try:
                await bridge_sync.sync_pending()
                await bridge_sync.close()
            except Exception as exc:
                logger.warning("Error closing BridgeMemorySyncClient: %s", exc)
            try:
                if topology_probe is None:
                    await topology.close()
            except Exception as exc:
                logger.warning("Error closing TopologyProbeEngine: %s", exc)
            try:
                if state_repository is None:
                    state_repo.close()
            except Exception as exc:
                logger.warning("Error closing Lane2SessionStateRepository: %s", exc)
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
            "delegation": delegations.status_summary(),
            "session_state": state_repo.status_summary(),
            "bridge_sync": bridge_sync.status_summary(),
            **cfg.safe_summary(),
        }

    @app.get("/health/ready")
    async def health_ready() -> JSONResponse:
        report = await topology.inspect()
        status_code = 200 if report.get("ready") else 503
        return JSONResponse(content=report, status_code=status_code)

    @app.get("/api/v1/topology")
    async def get_topology() -> dict[str, Any]:
        return await topology.inspect()

    @app.get("/api/v1/bridges")
    async def list_bridges() -> dict[str, Any]:
        return bridges.status_summary()

    @app.get("/api/v1/specialists")
    async def list_specialists() -> dict[str, Any]:
        return delegations.status_summary()

    @app.get("/api/v1/routing/telemetry")
    async def routing_telemetry(limit: int = 50) -> dict[str, Any]:
        return {
            "routing_policy": delegations.routing_policy.policy_name,
            "records": delegations.recent_telemetry(limit=limit),
        }

    @app.get("/api/v1/state/sessions")
    async def list_persisted_sessions(request: Request, limit: int = 50) -> dict[str, Any]:
        device_id = await _authenticate_request(request)
        user_id = _resolve_caller_user(request, device_id)
        return {
            "user_id": user_id,
            "sessions": state_repo.list_sessions(user_id=user_id, limit=limit),
            "summary": state_repo.status_summary(),
        }

    @app.get("/api/v1/state/sessions/{session_id}")
    async def get_persisted_session(session_id: str, request: Request) -> dict[str, Any]:
        device_id = await _authenticate_request(request)
        user_id = _resolve_caller_user(request, device_id)
        data = state_repo.get_session(session_id, user_id=user_id)
        if data is None:
            raise HTTPException(status_code=404, detail=f"Persisted session '{session_id}' not found")
        return data

    @app.post("/api/v1/state/sessions/{session_id}/turns")
    async def commit_session_turn(
        session_id: str,
        payload: TurnCommitPayload,
        request: Request,
    ) -> dict[str, Any]:
        device_id = await _authenticate_request(request)
        user_id = _resolve_caller_user(request, device_id)
        incognito = _request_incognito(request, payload.incognito)
        if incognito is True:
            state_repo.create_or_resume_session(session_id, user_id=user_id, incognito=True)
            return {"session_id": session_id, "persisted": False, "incognito": True}
        try:
            turn = state_repo.append_turn(
                session_id,
                role=payload.role,
                text=payload.text,
                user_id=user_id,
                source=payload.source,
                provenance=payload.provenance,
            )
        except SessionAccessError as exc:
            raise HTTPException(status_code=403, detail=str(exc)) from exc
        if turn is None:
            return {"session_id": session_id, "persisted": False, "incognito": state_repo.is_incognito(session_id)}
        bridge_sync.schedule_sync_session(session_id)
        return {"session_id": session_id, "persisted": True, "turn": turn}

    @app.get("/api/v1/state/search")
    async def search_persisted_turns(
        request: Request,
        q: str,
        session_id: str | None = None,
        limit: int = 25,
    ) -> dict[str, Any]:
        device_id = await _authenticate_request(request)
        user_id = _resolve_caller_user(request, device_id)
        results = state_repo.search_turns(q, user_id=user_id, session_id=session_id, limit=limit)
        return {"user_id": user_id, "query": q, "count": len(results), "results": results}

    @app.post("/api/v1/state/sessions/{session_id}/recover")
    async def recover_persisted_session(
        session_id: str,
        request: Request,
        include_bridge: bool = True,
    ) -> dict[str, Any]:
        device_id = await _authenticate_request(request)
        user_id = _resolve_caller_user(request, device_id)
        bridge_turns: list[dict[str, Any]] = []
        if include_bridge and bridge_sync.configured:
            bridge_turns = await bridge_sync.fetch_session_turns(session_id)
        try:
            bundle = state_repo.build_recovery_bundle(
                session_id,
                user_id=user_id,
                bridge_turns=bridge_turns,
            )
        except SessionAccessError as exc:
            raise HTTPException(status_code=403, detail=str(exc)) from exc
        return bundle.public_summary()

    @app.delete("/api/v1/state/sessions/{session_id}")
    async def forget_persisted_session(session_id: str, request: Request) -> dict[str, Any]:
        device_id = await _authenticate_request(request)
        user_id = _resolve_caller_user(request, device_id)
        try:
            deleted = state_repo.forget_session(session_id, user_id=user_id)
        except SessionAccessError as exc:
            raise HTTPException(status_code=403, detail=str(exc)) from exc
        return {"session_id": session_id, "forgotten": deleted}

    @app.post("/api/v1/state/purge")
    async def purge_expired_state(request: Request) -> dict[str, Any]:
        await _authenticate_request(request)
        return state_repo.purge_expired()

    @app.post("/api/v1/state/sync")
    async def sync_state_to_bridge(
        request: Request,
        session_id: str | None = None,
    ) -> dict[str, Any]:
        await _authenticate_request(request)
        return await bridge_sync.sync_pending(session_id=session_id)

    @app.post("/api/v1/sessions/{session_id}/delegations")
    async def create_session_delegation(
        session_id: str,
        payload: DelegationCreatePayload,
        request: Request,
    ) -> dict[str, Any]:
        await _authenticate_request(request)
        controller = registry.get(session_id)
        if controller is None:
            raise HTTPException(status_code=404, detail=f"Session '{session_id}' not found")
        try:
            record = await delegations.submit(
                DelegationRequest(
                    session_id=controller.session_id,
                    specialist=payload.specialist,
                    prompt=payload.prompt,
                    task_category=payload.task_category,
                    priority=payload.priority,
                    timeout_sec=payload.timeout_sec,
                    max_retries=payload.max_retries,
                    image_base64=payload.image_base64,
                    context_summary=payload.context_summary,
                    metadata=payload.metadata,
                )
            )
        except SpecialistNotFoundError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc
        except DelegationQuotaError as exc:
            raise HTTPException(status_code=429, detail=str(exc)) from exc
        return record.public_summary()

    @app.get("/api/v1/sessions/{session_id}/delegations")
    async def list_session_delegations(session_id: str, request: Request) -> dict[str, Any]:
        await _authenticate_request(request)
        controller = registry.get(session_id)
        resolved_id = controller.session_id if controller is not None else session_id
        records = delegations.list_session_tasks(resolved_id)
        return {
            "session_id": resolved_id,
            "tasks": [r.public_summary() for r in records],
        }

    @app.get("/api/v1/delegations/{task_id}")
    async def get_delegation(task_id: str, request: Request) -> dict[str, Any]:
        await _authenticate_request(request)
        record = delegations.get_task(task_id)
        if record is None:
            raise HTTPException(status_code=404, detail=f"Delegation task '{task_id}' not found")
        return record.public_summary()

    @app.post("/api/v1/delegations/{task_id}/cancel")
    async def cancel_delegation(task_id: str, request: Request) -> dict[str, Any]:
        await _authenticate_request(request)
        try:
            record = await delegations.cancel_task(task_id)
        except KeyError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc
        return record.public_summary()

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
            result = await controller.inject_context(
                payload.text,
                role=payload.role,
                run_llm=payload.run_llm,
                provenance=payload.provenance,
            )
            state_repo.append_turn(
                controller.session_id,
                role=payload.role,
                text=payload.text,
                source="context_injection",
                provenance=payload.provenance,
            )
            return result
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
            result = await controller.inject_image(
                raw_bytes,
                caption=payload.caption,
                run_llm=payload.run_llm,
                mode=payload.mode,
                user_id=device_id or "",
            )
            if payload.caption and payload.caption.strip():
                state_repo.record_visual_summary(
                    controller.session_id,
                    summary=payload.caption,
                    source=payload.source or ("glasses" if payload.mode == "still" else "camera"),
                    capture_id=payload.capture_id,
                    mode=payload.mode,
                    width=result.get("width"),
                    height=result.get("height"),
                )
            return result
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
        device_id = await _authenticate_request(http_request)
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

        caller_user_id = _resolve_caller_user(http_request, device_id, spec.user_id)
        effective_incognito = _request_incognito(http_request, spec.incognito)
        session_id = (spec.resume_session_id or "").strip() or uuid.uuid4().hex[:12]

        recovery_bundle: SessionRecoveryBundle | None = None
        if spec.resume_session_id and not (effective_incognito is True):
            bridge_turns = (
                await bridge_sync.fetch_session_turns(session_id)
                if bridge_sync.configured
                else []
            )
            try:
                recovery_bundle = state_repo.build_recovery_bundle(
                    session_id,
                    user_id=caller_user_id,
                    bridge_turns=bridge_turns,
                )
            except SessionAccessError as exc:
                raise HTTPException(status_code=403, detail=str(exc)) from exc

        try:
            state_repo.create_or_resume_session(
                session_id,
                user_id=caller_user_id,
                provider_id=selected_provider.provider_id,
                model=target_model,
                voice=(spec.voice or selected_provider.default_voice()).strip(),
                incognito=effective_incognito,
            )
        except SessionAccessError as exc:
            raise HTTPException(status_code=403, detail=str(exc)) from exc

        async def _on_webrtc_connection(webrtc_connection: SmallWebRTCConnection) -> None:
            factory_kwargs: dict[str, Any] = {
                "provider": selected_provider,
                "session_spec": spec,
                "execution_plane": bridges,
                "delegation_coordinator": delegations,
            }
            if session_factory is build_session_bundle:
                factory_kwargs["state_repository"] = state_repo
                factory_kwargs["bridge_sync"] = bridge_sync
                factory_kwargs["recovery_bundle"] = recovery_bundle
                factory_kwargs["user_id"] = caller_user_id
            bundle = session_factory(
                webrtc_connection,
                cfg,
                session_id,
                **factory_kwargs,
            )
            registry.register(bundle.controller, pc_id=getattr(webrtc_connection, "pc_id", None))

            @webrtc_connection.event_handler("closed")
            async def _on_closed(_conn: SmallWebRTCConnection) -> None:
                bundle.metrics.mark_ended()
                state_repo.mark_session_ended(session_id)
                bridge_sync.schedule_sync_session(session_id)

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
            "recovered_turns": len(recovery_bundle.turns) if recovery_bundle is not None else 0,
            "recovery_source": recovery_bundle.source if recovery_bundle is not None else "new",
            "incognito": state_repo.is_incognito(session_id),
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
    app.state.delegations = delegations
    app.state.state_repo = state_repo
    app.state.bridge_sync = bridge_sync
    app.state.topology = topology
    app.state.registry = registry
    app.state.runner = runner
    app.state.webrtc_handler = handler
    return app
