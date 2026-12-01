from __future__ import annotations

from pathlib import Path

from fastapi.testclient import TestClient

from fleet_bridge.config import BridgeConfig
from fleet_bridge.server import create_app


def _make_client(tmp_path: Path, token: str = "fleet-rest-token") -> tuple[TestClient, dict[str, str]]:
    cfg = BridgeConfig(
        host="127.0.0.1",
        port=8765,
        bearer_token=token,
        data_dir=tmp_path,
        mcp_servers_file=tmp_path / "no-mcp.json",
    )
    app = create_app(cfg)
    return TestClient(app), {"Authorization": f"Bearer {token}"}


def test_fleet_rest_endpoints_require_bearer_auth_and_list_agents_and_jobs(tmp_path):
    client, headers = _make_client(tmp_path)

    # Fail-closed auth checks
    assert client.get("/api/v1/agents").status_code == 401
    assert client.get("/api/v1/jobs").status_code == 401
    assert client.post("/api/v1/jobs", json={"agent": "hermes", "prompt": "hi"}).status_code == 401
    assert client.get("/api/v1/jobs/nonexistent").status_code == 401
    assert client.post("/api/v1/rooms/r1/turns", json={"text": "hello"}).status_code == 401

    # Agents roster endpoint returns structured list
    resp_agents = client.get("/api/v1/agents", headers=headers)
    assert resp_agents.status_code == 200
    body_agents = resp_agents.json()
    assert isinstance(body_agents["agents"], list)
    assert body_agents["count"] == len(body_agents["agents"])

    # Empty jobs list and 404 on unknown job ID
    resp_jobs = client.get("/api/v1/jobs", headers=headers)
    assert resp_jobs.status_code == 200
    assert resp_jobs.json()["jobs"] == []
    assert client.get("/api/v1/jobs/missing-id", headers=headers).status_code == 404

    # Empty prompt validation on POST /api/v1/jobs
    assert client.post("/api/v1/jobs", headers=headers, json={"agent": "hermes", "prompt": "   "}).status_code == 422

    # Missing room returns 404 on POST /api/v1/rooms/{id}/turns
    assert client.post("/api/v1/rooms/no-room/turns", headers=headers, json={"text": "hi"}).status_code == 404
    assert client.post("/api/v1/rooms/no-room/turns", headers=headers, json={"text": ""}).status_code == 422
