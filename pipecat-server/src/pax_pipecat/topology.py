"""Non-blocking deep readiness & distributed topology probes for Lane 2 (WS9 / #90)."""

from __future__ import annotations

import asyncio
import time
from typing import Any

import httpx

from pax_pipecat.benchmarks.runner import probe_local_gpus
from pax_pipecat.config import ServerConfig, VllmOmniEndpointConfig
from pax_pipecat.delegation.coordinator import SpecialistDelegationCoordinator
from pax_pipecat.execution.plane import MultiBridgeExecutionPlane
from pax_pipecat.providers.registry import ProviderRegistry


class TopologyProbeEngine:
    """Probes configured local/remote S2S providers, specialists (GPU 1 / GB10 / cloud), and bridges.

    All probes are strictly bounded by timeout and catch every network error so unhealthy
    optional GPU nodes or remote bridges degrade gracefully without crashing active sessions.
    """

    def __init__(
        self,
        config: ServerConfig,
        *,
        providers: ProviderRegistry,
        bridges: MultiBridgeExecutionPlane,
        delegations: SpecialistDelegationCoordinator,
        http_client: httpx.AsyncClient | None = None,
        timeout_sec: float = 2.5,
    ) -> None:
        self._cfg = config
        self._providers = providers
        self._bridges = bridges
        self._delegations = delegations
        self._external_http = http_client is not None
        self._timeout_sec = max(0.2, float(timeout_sec))
        self._http = http_client or httpx.AsyncClient(
            timeout=httpx.Timeout(self._timeout_sec),
            follow_redirects=False,
        )

    async def close(self) -> None:
        if not self._external_http:
            await self._http.aclose()

    async def _probe_http(
        self,
        base_url: str,
        paths: tuple[str, ...] = ("/health", "/v1/models"),
        *,
        api_key: str = "",
    ) -> dict[str, Any]:
        root = base_url.strip().rstrip("/")
        if not root:
            return {"reachable": False, "configured": False, "status": "unconfigured"}
        headers: dict[str, str] = {}
        if api_key:
            headers["Authorization"] = f"Bearer {api_key}"

        last_err: str | None = None
        for path in paths:
            url = f"{root}{path}"
            t0 = time.perf_counter()
            try:
                resp = await self._http.get(url, headers=headers)
                latency_ms = round((time.perf_counter() - t0) * 1000.0, 2)
                if resp.status_code < 400:
                    return {
                        "reachable": True,
                        "configured": True,
                        "status": "healthy",
                        "probe_path": path,
                        "http_status": resp.status_code,
                        "latency_ms": latency_ms,
                    }
                last_err = f"HTTP {resp.status_code} on {path}"
            except Exception as exc:
                last_err = f"{type(exc).__name__}: {exc}"
        return {
            "reachable": False,
            "configured": True,
            "status": "unhealthy",
            "error": last_err or "probe failed",
        }

    async def _probe_vllm_provider(
        self,
        provider_id: str,
        endpoint: VllmOmniEndpointConfig,
    ) -> dict[str, Any]:
        meta = endpoint.redacted()
        if not endpoint.is_configured:
            return {
                "provider_id": provider_id,
                **meta,
                "status": "unconfigured",
                "reachable": False,
            }
        probe = await self._probe_http(
            endpoint.base_url,
            paths=("/health", "/v1/models"),
            api_key=endpoint.api_key,
        )
        return {
            "provider_id": provider_id,
            **meta,
            **probe,
        }

    async def _probe_specialist(self, spec_cfg: Any) -> dict[str, Any]:
        meta = spec_cfg.redacted()
        if spec_cfg.kind == "bridge_agent":
            connected = bool(self._bridges.connected_clients())
            return {
                **meta,
                "reachable": connected,
                "status": "healthy" if connected else "degraded",
            }
        if spec_cfg.kind == "gemini":
            ok = bool(spec_cfg.api_key)
            return {
                **meta,
                "reachable": ok,
                "status": "configured" if ok else "unconfigured",
            }
        if spec_cfg.base_url:
            probe = await self._probe_http(
                spec_cfg.base_url,
                paths=("/health", "/v1/models"),
                api_key=spec_cfg.api_key,
            )
            return {**meta, **probe}
        return {**meta, "reachable": False, "status": "unconfigured"}

    async def inspect(self) -> dict[str, Any]:
        """Run non-blocking parallel readiness probes across primary S2S, specialists, GPUs & bridges."""
        s2s_tasks = [
            self._probe_vllm_provider("realtime_venus", self._cfg.realtime_venus),
            self._probe_vllm_provider("minicpm_o", self._cfg.minicpm_o),
        ]
        spec_tasks = [self._probe_specialist(s) for s in self._cfg.specialists]

        s2s_results, spec_results = await asyncio.gather(
            asyncio.gather(*s2s_tasks),
            asyncio.gather(*spec_tasks),
        )

        gemini_ready = bool(self._cfg.gemini_api_key)
        primary_providers: list[dict[str, Any]] = list(s2s_results) + [
            {
                "provider_id": "gemini_live",
                "configured": gemini_ready,
                "model": self._cfg.gemini_model,
                "status": "configured" if gemini_ready else "unconfigured",
                "reachable": gemini_ready,
            }
        ]

        healthy_primary = [p["provider_id"] for p in primary_providers if p.get("reachable")]
        unhealthy_primary = [
            p["provider_id"]
            for p in primary_providers
            if p.get("configured") and not p.get("reachable")
        ]
        unhealthy_specialists = [
            s["name"]
            for s in spec_results
            if s.get("status") in {"unhealthy", "degraded"}
        ]
        bridge_summary = self._bridges.status_summary()
        unhealthy_bridges = bridge_summary.get("total_bridges", 0) - bridge_summary.get(
            "connected_bridges", 0
        )

        ready = len(healthy_primary) > 0
        degraded = bool(unhealthy_primary or unhealthy_specialists or unhealthy_bridges > 0)
        if not ready:
            overall = "not_ready"
        elif degraded:
            overall = "degraded"
        else:
            overall = "ready"

        return {
            "status": overall,
            "ready": ready,
            "degraded": degraded,
            "default_provider": self._providers.default_provider_id,
            "healthy_primary_providers": healthy_primary,
            "unhealthy_primary_providers": unhealthy_primary,
            "unhealthy_specialists": unhealthy_specialists,
            "primary_s2s": primary_providers,
            "specialists": list(spec_results),
            "execution_plane": bridge_summary,
            "local_gpus": [g.model_dump() for g in probe_local_gpus()],
            "lane1_impact": "none",
        }
