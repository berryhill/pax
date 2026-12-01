from __future__ import annotations

import asyncio
import json
import sys
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient

from fleet_bridge.config import BridgeConfig
from fleet_bridge.mcp_proxy import (
    McpProxyError,
    McpProxyManager,
    McpServerSpec,
    StdioMcpClient,
    normalize_voice_text,
    validate_fetch_url,
)
from fleet_bridge.server import create_app

BRIDGE_ROOT = Path(__file__).resolve().parents[1]

MOCK_MCP_SERVER_SCRIPT = """
import json
import os
import sys
import time

crash_marker = os.environ.get("MOCK_CRASH_MARKER", "")

for line in sys.stdin:
    line = line.strip()
    if not line:
        continue
    msg = json.loads(line)
    req_id = msg.get("id")
    method = msg.get("method")
    params = msg.get("params") or {}

    if method == "notifications/initialized":
        continue

    if method == "initialize":
        resp = {
            "jsonrpc": "2.0",
            "id": req_id,
            "result": {
                "protocolVersion": "2024-11-05",
                "capabilities": {"tools": {}},
                "serverInfo": {"name": "mock-ddg", "version": "1.0.0"},
            },
        }
    elif method == "tools/list":
        resp = {
            "jsonrpc": "2.0",
            "id": req_id,
            "result": {
                "tools": [
                    {"name": "search", "description": "Mock search"},
                    {"name": "fetchcontent", "description": "Mock fetch"},
                ]
            },
        }
    elif method == "tools/call":
        name = params.get("name")
        args = params.get("arguments") or {}
        if name == "search" and args.get("query") == "CRASH_ONCE" and crash_marker:
            if not os.path.exists(crash_marker):
                with open(crash_marker, "w", encoding="utf-8") as fh:
                    fh.write("crashed")
                sys.exit(1)
            text = "Recovered search result after crash"
        elif name == "search" and args.get("query") == "SLOW":
            time.sleep(5)
            text = "Too slow"
        elif name == "search" and args.get("query") == "LONG":
            text = "<b>Headline</b> " + ("word " * 1200)
        elif name == "search":
            text = f"Results for {args.get('query')}"
        elif name == "fetchcontent":
            text = f"Fetched page text for {args.get('url')}"
        else:
            text = "unknown"
        resp = {
            "jsonrpc": "2.0",
            "id": req_id,
            "result": {"content": [{"type": "text", "text": text}], "isError": False},
        }
    else:
        resp = {
            "jsonrpc": "2.0",
            "id": req_id,
            "error": {"code": -32601, "message": f"Unknown method {method}"},
        }

    sys.stdout.write(json.dumps(resp) + "\\n")
    sys.stdout.flush()
"""


def _write_mock_server(tmp_path: Path) -> Path:
    script = tmp_path / "mock_ddg_mcp.py"
    script.write_text(MOCK_MCP_SERVER_SCRIPT, encoding="utf-8")
    return script


@pytest.mark.asyncio
async def test_stdio_mcp_proxy_lifecycle_crash_recovery_timeout_and_truncation(tmp_path: Path):
    script = _write_mock_server(tmp_path)
    crash_marker = tmp_path / "crashed.flag"
    spec = McpServerSpec(
        name="ddg-search",
        command=sys.executable,
        args=(str(script),),
        enabled=True,
        timeout_sec=1.0,
        max_output_chars=300,
        env={"MOCK_CRASH_MARKER": str(crash_marker)},
    )
    client = StdioMcpClient(spec, tmp_path)
    try:
        tools = await client.list_tools()
        assert {t["name"] for t in tools} == {"search", "fetchcontent"}
        assert client.is_running

        # Normal call
        res = await client.call_tool("search", {"query": "termux voicerr"})
        assert res["is_error"] is False
        assert "Results for termux voicerr" in res["text"]

        # Crash recovery: first attempt exits with rc=1, client restarts and succeeds
        recovered = await client.call_tool("search", {"query": "CRASH_ONCE"})
        assert recovered["is_error"] is False
        assert "Recovered search result after crash" in recovered["text"]
        assert crash_marker.is_file()

        # Voice-safe output normalization & truncation
        long_res = await client.call_tool("search", {"query": "LONG"})
        assert "<b>" not in long_res["text"]
        assert len(long_res["text"]) <= 300
        assert long_res["text"].endswith("[truncated for voice]")

        # Timeout handling
        with pytest.raises(McpProxyError, match="timed out"):
            await client.call_tool("search", {"query": "SLOW"}, timeout_sec=0.35)
        assert not client.is_running
    finally:
        await client.close()


@pytest.mark.parametrize(
    "blocked_url",
    [
        "http://127.0.0.1:8765/health",
        "http://localhost:8765/",
        "http://[::1]:8765/",
        "http://169.254.169.254/latest/meta-data/",
        "http://10.0.0.1/admin",
        "http://172.16.0.5/internal",
        "http://192.168.1.1/",
        "http://100.64.0.1/tailscale-node",
        "file:///etc/passwd",
        "ftp://example.com/file.txt",
    ],
)
def test_ssrf_blocks_private_loopback_metadata_and_cgnat_urls(blocked_url: str):
    with pytest.raises(ValueError):
        validate_fetch_url(blocked_url)


def test_ssrf_blocks_dns_resolving_to_private_ip_and_allows_public_https():
    def private_resolver(_host: str, _port: int) -> list[Any]:
        return [(2, 1, 6, "", ("100.64.12.34", 443))]

    with pytest.raises(ValueError, match="Blocked non-public address"):
        validate_fetch_url("https://internal.example.test/secret", resolver=private_resolver)

    def public_resolver(_host: str, _port: int) -> list[Any]:
        return [(2, 1, 6, "", ("93.184.216.34", 443))]

    allowed = validate_fetch_url("https://example.com/docs", resolver=public_resolver)
    assert allowed == "https://example.com/docs"


def test_normalize_voice_text_strips_html_and_caps_length():
    raw = "<div>Hello   <b>world</b></div>\n\n\n\n" + ("sentence " * 80)
    out = normalize_voice_text(raw, max_chars=240)
    assert "<div>" not in out
    assert "<b>" not in out
    assert len(out) <= 240
    assert out.endswith("[truncated for voice]")


def test_termux_config_defaults_loopback_and_disables_agy(monkeypatch):
    monkeypatch.setattr("fleet_bridge.config._load_dotenv_if_present", lambda: None)
    monkeypatch.setenv("TERMUX_VERSION", "0.118.1")
    monkeypatch.delenv("FLEET_BRIDGE_HOST", raising=False)
    monkeypatch.delenv("FLEET_ENABLE_AGY", raising=False)
    monkeypatch.setenv("AGY_BIN", "/nonexistent/agy")

    cfg = BridgeConfig.from_env()
    assert cfg.termux_mode is True
    assert cfg.host == "127.0.0.1"
    assert cfg.enable_agy is False


@pytest.mark.asyncio
async def test_standalone_termux_app_starts_without_hermes_or_agy(tmp_path: Path, monkeypatch):
    import httpx

    script = _write_mock_server(tmp_path)
    mcp_cfg_path = tmp_path / "mcp_servers.json"
    mcp_cfg_path.write_text(
        json.dumps(
            {
                "mcpServers": {
                    "ddg-search": {
                        "command": sys.executable,
                        "args": [str(script)],
                        "enabled": True,
                        "timeoutSec": 5,
                    }
                }
            }
        ),
        encoding="utf-8",
    )

    monkeypatch.setenv("FLEET_BEARER_TOKEN", "test-termux-token")
    monkeypatch.delenv("FLEET_BEARER_USER_ID", raising=False)
    monkeypatch.delenv("FLEET_DEV_SINGLE_USER_ID", raising=False)
    monkeypatch.delenv("FLEET_USER_TOKEN_HASHES", raising=False)

    cfg = BridgeConfig(
        host="127.0.0.1",
        port=8765,
        bearer_token="test-termux-token",
        workdir=str(tmp_path),
        hermes_bin="/nonexistent/hermes",
        agy_bin="/nonexistent/agy",
        enable_doer=False,
        enable_agy=False,
        termux_mode=True,
        skill_dirs=(("voice", BRIDGE_ROOT / "skills"),),
        mcp_servers_file=mcp_cfg_path,
        data_dir=tmp_path / "data",
    )

    app = create_app(cfg)
    transport = httpx.ASGITransport(app=app)
    async with app.router.lifespan_context(app):
        async with httpx.AsyncClient(transport=transport, base_url="http://127.0.0.1:8765") as client:
            # 1. Health reports ok, ddg-search ok, skills indexed >= 5, termux_mode True
            health = await client.get("/health")
            assert health.status_code == 200
            body = health.json()
            assert body["status"] == "ok"
            assert body["termux_mode"] is True
            assert body["skills_indexed"] >= 5
            assert body["mcp_servers"]["ddg-search"]["status"] == "ok"

            # 2. Unauthenticated request is rejected with 401
            unauth = await client.get("/api/v1/memory/settings")
            assert unauth.status_code == 401

            # 3. Authenticated request works
            auth_headers = {"Authorization": "Bearer test-termux-token"}
            authed = await client.get("/api/v1/memory/settings", headers=auth_headers)
            assert authed.status_code == 200

            # 4. Direct RPC tool checks via server handler (tools/list, web_search, web_fetch SSRF, manage_skills)
            from fleet_bridge.server import _handle_rpc_request

            scoped_jobs, origins, epoch = app.state.get_manager("sess-1", True)

            tools_resp = await _handle_rpc_request(
                1,
                "tools/list",
                {},
                scoped_jobs,
                app.state.skills,
                app.state.mcp_proxy,
                "sess-1",
                app.state.memory,
                "default",
                True,
                origins,
                epoch,
            )
            tool_names = {t["name"] for t in tools_resp["result"]["tools"]}
            assert {"web_search", "web_fetch", "manage_skills"}.issubset(tool_names)

            search_resp = await _handle_rpc_request(
                2,
                "tools/call",
                {"name": "web_search", "arguments": {"query": "voicerr termux"}},
                scoped_jobs,
                app.state.skills,
                app.state.mcp_proxy,
                "sess-1",
                app.state.memory,
                "default",
                True,
                origins,
                epoch,
            )
            assert search_resp["result"]["isError"] is False
            search_payload = json.loads(search_resp["result"]["content"][0]["text"])
            assert "Results for voicerr termux" in search_payload["results"]

            ssrf_resp = await _handle_rpc_request(
                3,
                "tools/call",
                {"name": "web_fetch", "arguments": {"url": "http://127.0.0.1:8765/health"}},
                scoped_jobs,
                app.state.skills,
                app.state.mcp_proxy,
                "sess-1",
                app.state.memory,
                "default",
                True,
                origins,
                epoch,
            )
            assert ssrf_resp["result"]["isError"] is True
            ssrf_payload = json.loads(ssrf_resp["result"]["content"][0]["text"])
            assert "Blocked" in ssrf_payload["error"]

            skill_resp = await _handle_rpc_request(
                4,
                "tools/call",
                {"name": "manage_skills", "arguments": {"action": "load", "name": "deep-research"}},
                scoped_jobs,
                app.state.skills,
                app.state.mcp_proxy,
                "sess-1",
                app.state.memory,
                "default",
                True,
                origins,
                epoch,
            )
            assert skill_resp["result"]["isError"] is False
            skill_payload = json.loads(skill_resp["result"]["content"][0]["text"])
            assert skill_payload["found"] is True
            assert skill_payload["name"] == "deep-research"
