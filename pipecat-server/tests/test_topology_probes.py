"""Tests for WS9 (#90): /health/ready, /api/v1/topology probes, graceful degradation & deploy manifests."""

from __future__ import annotations

import subprocess
from pathlib import Path

import httpx
import pytest
import yaml
from fastapi.testclient import TestClient

from pax_pipecat.config import ServerConfig, VllmOmniEndpointConfig
from pax_pipecat.delegation import SpecialistDelegationCoordinator, SpecialistEndpointConfig
from pax_pipecat.execution.plane import MultiBridgeExecutionPlane
from pax_pipecat.providers import build_default_registry
from pax_pipecat.server import create_app
from pax_pipecat.topology import TopologyProbeEngine

REPO_ROOT = Path(__file__).resolve().parents[2]


def test_health_ready_returns_503_when_no_primary_provider_configured() -> None:
    app = create_app(ServerConfig(mount_prebuilt_ui=False))
    with TestClient(app) as client:
        res = client.get("/health/ready")
        assert res.status_code == 503
        body = res.json()
        assert body["ready"] is False
        assert body["status"] == "not_ready"
        assert body["lane1_impact"] == "none"


def test_topology_probe_reports_healthy_venus_and_graceful_gpu1_degradation() -> None:
    cfg = ServerConfig(
        default_provider="realtime_venus",
        gemini_api_key="cloud-fallback-key",
        realtime_venus=VllmOmniEndpointConfig(
            base_url="http://127.0.0.1:8091",
            model="inclusionAI/Realtime-Venus-Omni",
            gpu_device="0",
            quantization="fp8",
        ),
        specialists=[
            SpecialistEndpointConfig(
                name="gpu1_qwen",
                kind="qwen3_8b",
                deployment_tier="fast_voice_gpu1",
                base_url="http://127.0.0.1:8001",
                model="Qwen/Qwen3-8B",
                api_key="secret-should-never-appear",
            ),
            SpecialistEndpointConfig(
                name="gb10_heavy",
                kind="qwen3_omni",
                deployment_tier="gb10_big_brain",
                base_url="http://gb10.tailnet.internal:8000",
                model="Qwen/Qwen3-Omni-30B-A3B-Instruct",
            ),
        ],
        mount_prebuilt_ui=False,
    )

    def _mock_probe(request: httpx.Request) -> httpx.Response:
        if request.url.port == 8091 and request.url.path == "/health":
            return httpx.Response(200, json={"status": "ok"})
        if request.url.port == 8001:
            return httpx.Response(503, text="GPU 1 OOM")
        raise httpx.ConnectError("GB10 offline")

    providers = build_default_registry(cfg)
    bridges = MultiBridgeExecutionPlane([])
    delegations = SpecialistDelegationCoordinator(cfg.specialists)
    transport = httpx.MockTransport(_mock_probe)
    http_client = httpx.AsyncClient(transport=transport)
    probe = TopologyProbeEngine(
        cfg,
        providers=providers,
        bridges=bridges,
        delegations=delegations,
        http_client=http_client,
    )
    app = create_app(
        cfg,
        provider_registry=providers,
        execution_plane=bridges,
        delegation_coordinator=delegations,
        topology_probe=probe,
    )

    with TestClient(app) as client:
        ready_res = client.get("/health/ready")
        assert ready_res.status_code == 200
        data = ready_res.json()
        assert data["ready"] is True
        assert data["degraded"] is True
        assert data["status"] == "degraded"
        assert "realtime_venus" in data["healthy_primary_providers"]
        assert "gemini_live" in data["healthy_primary_providers"]
        assert set(data["unhealthy_specialists"]) == {"gpu1_qwen", "gb10_heavy"}
        # Secrets must never leak in topology payload
        assert "secret-should-never-appear" not in ready_res.text
        assert "cloud-fallback-key" not in ready_res.text

        topo_res = client.get("/api/v1/topology")
        assert topo_res.status_code == 200
        assert topo_res.json()["default_provider"] == "realtime_venus"


def test_vastai_deployment_manifests_yaml_and_shell_syntax() -> None:
    fast_box = REPO_ROOT / "deploy/lane2/docker-compose.fast-voice-box.yml"
    gb10_box = REPO_ROOT / "deploy/lane2/docker-compose.gb10-big-brain.yml"
    venus_2gpu = REPO_ROOT / "deploy/lane2/vllm_omni/realtime_venus_omni_2gpu.yaml"
    unit_file = REPO_ROOT / "systemd/pax-pipecat-server.service"

    for p in (fast_box, gb10_box, venus_2gpu, unit_file):
        assert p.is_file(), f"Missing expected WS9 file: {p}"

    parsed_fast = yaml.safe_load(fast_box.read_text(encoding="utf-8"))
    services = parsed_fast["services"]
    assert {"pipecat-server", "venus-omni-gpu0", "venus-omni-2gpu", "minicpm-o-1gpu", "minicpm-o-2gpu", "gpu1-specialist"} <= set(services.keys())

    parsed_gb10 = yaml.safe_load(gb10_box.read_text(encoding="utf-8"))
    assert "gb10-specialist" in parsed_gb10["services"]

    parsed_2gpu = yaml.safe_load(venus_2gpu.read_text(encoding="utf-8"))
    assert parsed_2gpu["model_stage_name"] == "realtime_venus_omni"
    assert len(parsed_2gpu["stage_args"]) == 3

    for script in (
        REPO_ROOT / "deploy/lane2/scripts/vastai-bootstrap.sh",
        REPO_ROOT / "deploy/lane2/scripts/vastai-teardown.sh",
        REPO_ROOT / "pipecat-server/start.sh",
        REPO_ROOT / "systemd/install-pipecat-server.sh",
    ):
        assert script.is_file()
        proc = subprocess.run(["bash", "-n", str(script)], capture_output=True, text=True, check=False)
        assert proc.returncode == 0, f"bash -n failed for {script}: {proc.stderr}"
