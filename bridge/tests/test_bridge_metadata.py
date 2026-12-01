"""Tests for Phase 4 multi-bridge metadata in /health, MCP initialize, and SSE notifications (#60)."""

from __future__ import annotations

import asyncio
from pathlib import Path

from fastapi.testclient import TestClient

from fleet_bridge.config import BridgeConfig
from fleet_bridge.jobs import JobManager
from fleet_bridge.mcp_proxy import McpProxyManager
from fleet_bridge.memory import Memory
from fleet_bridge.server import _handle_rpc_request, create_app
from fleet_bridge.skills import SkillRegistry


def test_health_includes_bridge_id_and_name(tmp_path: Path) -> None:
    cfg = BridgeConfig(
        host="127.0.0.1",
        port=8765,
        bridge_name="Workstation Alpha",
        data_dir=tmp_path,
        skill_dirs=(("test", tmp_path / "skills"),),
    )
    app = create_app(cfg)
    with TestClient(app) as client:
        resp = client.get("/health")
        assert resp.status_code == 200
        body = resp.json()
        assert body["bridge_id"].startswith("brg_")
        assert body["bridge_name"] == "Workstation Alpha"


def test_mcp_initialize_includes_bridge_id_and_name_in_server_info(tmp_path: Path) -> None:
    async def _run() -> dict:
        memory = Memory(tmp_path / "mem.db")
        skills = SkillRegistry((("test", tmp_path / "skills"),))
        mcp_proxy = McpProxyManager({}, tmp_path)

        async def _noop_notify(_msg: dict) -> None:
            return None

        jobs = JobManager({}, _noop_notify, 10)
        return await _handle_rpc_request(
            msg_id=1,
            method="initialize",
            params={},
            jobs=jobs,
            skills=skills,
            mcp_proxy=mcp_proxy,
            session_id="sess-1",
            memory=memory,
            namespace="test",
            private=True,
            origins={},
            bridge_id="brg_0123456789abcdef",
            bridge_name="Studio Mac",
        )

    payload = asyncio.run(_run())
    server_info = payload["result"]["serverInfo"]
    assert server_info["name"] == "pax-fleet-bridge"
    assert server_info["bridge_id"] == "brg_0123456789abcdef"
    assert server_info["bridge_name"] == "Studio Mac"
