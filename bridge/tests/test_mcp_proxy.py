from __future__ import annotations

import asyncio
import json
import logging
import sys
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient

from fleet_bridge.config import (
    TERMUX_DEPRECATION_WARNING,
    TERMUX_PREFIX,
    BridgeConfig,
)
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


def test_termux_config_defaults_loopback_and_emits_deprecation_warning(monkeypatch, caplog):
    monkeypatch.setattr("fleet_bridge.config._load_dotenv_if_present", lambda: None)
    monkeypatch.setenv("TERMUX_VERSION", "0.118.1")
    monkeypatch.delenv("PREFIX", raising=False)
    monkeypatch.delenv("FLEET_BRIDGE_HOST", raising=False)
    monkeypatch.delenv("FLEET_ENABLE_AGY", raising=False)
    monkeypatch.setenv("AGY_BIN", "/nonexistent/agy")

    with caplog.at_level(logging.WARNING, logger="fleet_bridge.config"):
        cfg = BridgeConfig.from_env()
    assert cfg.termux_mode is True
    assert cfg.host == "127.0.0.1"
    assert cfg.enable_agy is False
    assert any(TERMUX_DEPRECATION_WARNING in rec.message for rec in caplog.records)


@pytest.mark.asyncio
async def test_termux_prefix_and_server_startup_emit_deprecation_warning(
    tmp_path: Path, monkeypatch, caplog
):
    import httpx

    monkeypatch.setattr("fleet_bridge.config._load_dotenv_if_present", lambda: None)
    monkeypatch.delenv("TERMUX_VERSION", raising=False)
    monkeypatch.setenv("PREFIX", TERMUX_PREFIX)

    with caplog.at_level(logging.WARNING, logger="fleet_bridge.config"):
        cfg_prefix = BridgeConfig.from_env()
    assert cfg_prefix.termux_mode is True
    assert any("deprecated" in rec.message.lower() for rec in caplog.records)

    # Clear Termux env vars and verify server lifespan warns when termux_mode=True
    monkeypatch.delenv("PREFIX", raising=False)
    caplog.clear()
    termux_cfg = BridgeConfig(
        host="127.0.0.1",
        port=8765,
        bearer_token="",
        workdir=str(tmp_path),
        hermes_bin="/nonexistent/hermes",
        agy_bin="/nonexistent/agy",
        enable_doer=False,
        enable_agy=False,
        termux_mode=True,
        skill_dirs=(("voice", BRIDGE_ROOT / "skills"),),
        mcp_servers_file=tmp_path / "no-mcp.json",
        data_dir=tmp_path / "termux-data",
    )
    termux_app = create_app(termux_cfg)
    with caplog.at_level(logging.WARNING, logger="fleet_bridge.server"):
        async with termux_app.router.lifespan_context(termux_app):
            transport = httpx.ASGITransport(app=termux_app)
            async with httpx.AsyncClient(
                transport=transport, base_url="http://127.0.0.1:8765"
            ) as client:
                health = await client.get("/health")
                assert health.status_code == 200
                assert health.json()["termux_mode"] is True
    assert any(TERMUX_DEPRECATION_WARNING in rec.message for rec in caplog.records)

    # Standard Linux/macOS loopback emits NO Termux deprecation warning and works without bearer token
    caplog.clear()
    loopback_cfg = BridgeConfig(
        host="127.0.0.1",
        port=8765,
        bearer_token="",
        workdir=str(tmp_path),
        hermes_bin="/nonexistent/hermes",
        agy_bin="/nonexistent/agy",
        enable_doer=False,
        enable_agy=False,
        termux_mode=False,
        skill_dirs=(("voice", BRIDGE_ROOT / "skills"),),
        mcp_servers_file=tmp_path / "no-mcp.json",
        data_dir=tmp_path / "loopback-data",
    )
    loopback_app = create_app(loopback_cfg)
    with caplog.at_level(logging.WARNING):
        async with loopback_app.router.lifespan_context(loopback_app):
            transport = httpx.ASGITransport(app=loopback_app)
            async with httpx.AsyncClient(
                transport=transport, base_url="http://127.0.0.1:8765"
            ) as client:
                health = await client.get("/health")
                assert health.status_code == 200
                assert health.json()["termux_mode"] is False
                settings_resp = await client.get("/api/v1/memory/settings")
                assert settings_resp.status_code == 200
    assert not any("termux" in rec.message.lower() for rec in caplog.records)


@pytest.mark.asyncio
async def test_standalone_loopback_app_starts_without_hermes_or_agy(tmp_path: Path, monkeypatch):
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

    monkeypatch.setenv("FLEET_BEARER_TOKEN", "test-loopback-token")
    monkeypatch.delenv("FLEET_BEARER_USER_ID", raising=False)
    monkeypatch.delenv("FLEET_DEV_SINGLE_USER_ID", raising=False)
    monkeypatch.delenv("FLEET_USER_TOKEN_HASHES", raising=False)

    cfg = BridgeConfig(
        host="127.0.0.1",
        port=8765,
        bearer_token="test-loopback-token",
        workdir=str(tmp_path),
        hermes_bin="/nonexistent/hermes",
        agy_bin="/nonexistent/agy",
        enable_doer=False,
        enable_agy=False,
        termux_mode=False,
        skill_dirs=(("voice", BRIDGE_ROOT / "skills"),),
        mcp_servers_file=mcp_cfg_path,
        data_dir=tmp_path / "data",
    )

    app = create_app(cfg)
    transport = httpx.ASGITransport(app=app)
    async with app.router.lifespan_context(app):
        async with httpx.AsyncClient(transport=transport, base_url="http://127.0.0.1:8765") as client:
            # 1. Health reports ok, ddg-search ok, skills indexed >= 5, termux_mode False
            health = await client.get("/health")
            assert health.status_code == 200
            body = health.json()
            assert body["status"] == "ok"
            assert body["termux_mode"] is False
            assert body["skills_indexed"] >= 5
            assert body["mcp_servers"]["ddg-search"]["status"] == "ok"

            # 2. Unauthenticated request is rejected with 401
            unauth = await client.get("/api/v1/memory/settings")
            assert unauth.status_code == 401

            # 3. Authenticated request works
            auth_headers = {"Authorization": "Bearer test-loopback-token"}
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
                {"name": "web_search", "arguments": {"query": "pax loopback"}},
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
            assert "Results for pax loopback" in search_payload["results"]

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

            # 5. Initialize preloads default compact-startup retrieval skills & exposes Reddit tools
            assert {"reddit_search", "reddit_browse", "reddit_fetch_post"}.issubset(tool_names)
            init_resp = await _handle_rpc_request(
                5,
                "initialize",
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
            instructions = init_resp["result"]["instructions"]
            assert "<active_skills>" in instructions
            assert "[skill: reddit-browse]" in instructions
            assert "[skill: web-search-ddg]" in instructions


@pytest.mark.asyncio
async def test_web_search_falls_back_when_ddg_returns_empty_placeholder(tmp_path: Path):
    import httpx
    from fleet_bridge.web_retrieval import DirectWebRetriever, RedditRetriever

    empty_ddg_script = tmp_path / "empty_ddg.py"
    empty_ddg_script.write_text(
        """
import json, sys
for line in sys.stdin:
    if not line.strip():
        continue
    msg = json.loads(line)
    m = msg.get("method")
    if m == "notifications/initialized":
        continue
    if m == "initialize":
        res = {"protocolVersion": "2024-11-05", "capabilities": {"tools": {}}, "serverInfo": {"name": "ddg", "version": "1"}}
    elif m == "tools/call":
        res = {"content": [{"type": "text", "text": "未找到结果。请尝试重新表述您的搜索。"}], "isError": False}
    else:
        res = {}
    sys.stdout.write(json.dumps({"jsonrpc": "2.0", "id": msg.get("id"), "result": res}) + "\\n")
    sys.stdout.flush()
""",
        encoding="utf-8",
    )

    rss_xml = """<?xml version="1.0" encoding="utf-8"?>
    <rss version="2.0"><channel>
      <item>
        <title>Python 3.13 Release Notes</title>
        <link>https://docs.python.org/3.13/whatsnew/3.13.html</link>
        <description>Official summary of new features in Python 3.13.</description>
        <source>Python Docs</source>
      </item>
    </channel></rss>"""

    def handler(request: httpx.Request) -> httpx.Response:
        assert "news.google.com/rss/search" in str(request.url)
        return httpx.Response(200, text=rss_xml, headers={"content-type": "application/xml"})

    transport = httpx.MockTransport(handler)
    web_ret = DirectWebRetriever(client_factory=lambda: httpx.AsyncClient(transport=transport))
    spec = McpServerSpec(name="ddg-search", command=sys.executable, args=(str(empty_ddg_script),))
    mgr = McpProxyManager({"ddg-search": spec}, tmp_path, web_retriever=web_ret, reddit_retriever=RedditRetriever(web_retriever=web_ret))
    try:
        payload, is_err = await mgr.web_search(query="python 3.13 release notes", max_results=3)
        assert is_err is False
        assert payload["provider"] == "google-news-rss-fallback"
        assert "Python 3.13 Release Notes" in payload["results"]
    finally:
        await mgr.shutdown()


@pytest.mark.asyncio
async def test_web_search_rejects_irrelevant_decoy_results_and_returns_error(tmp_path: Path):
    import httpx
    from fleet_bridge.web_retrieval import DirectWebRetriever, RedditRetriever

    def poisoned_ddgs(_query: str, _limit: int, _backend: str) -> list[dict[str, Any]]:
        return [
            {
                "title": "Outlook email forwarding setup",
                "href": "https://support.microsoft.com/outlook-forwarding",
                "body": "Learn how to forward Outlook emails to another inbox.",
            },
            {
                "title": "Manage your Gmail account",
                "href": "https://accounts.google.com/gmail",
                "body": "Sign in to manage your Google account settings.",
            },
        ]

    poisoned_rss = """<?xml version="1.0" encoding="utf-8"?>
    <rss version="2.0"><channel>
      <item>
        <title>BAC Credomatic Sucursal Electronica</title>
        <link>https://www.baccredomatic.com/es-cr</link>
        <description>Banca en linea y servicios financieros.</description>
      </item>
    </channel></rss>"""

    transport = httpx.MockTransport(
        lambda _req: httpx.Response(200, text=poisoned_rss, headers={"content-type": "application/xml"})
    )
    web_ret = DirectWebRetriever(
        client_factory=lambda: httpx.AsyncClient(transport=transport),
        ddgs_search_fn=poisoned_ddgs,
    )
    mgr = McpProxyManager({}, tmp_path, web_retriever=web_ret, reddit_retriever=RedditRetriever(web_retriever=web_ret))
    payload, is_err = await mgr.web_search(query="DigiLens Argo smart glasses specs and discussion", max_results=5)
    assert is_err is True
    assert "error" in payload


@pytest.mark.asyncio
async def test_reddit_search_relaxes_pullpush_keywords_and_enforces_reddit_domain(tmp_path: Path):
    import httpx
    from fleet_bridge.web_retrieval import DirectWebRetriever, RedditRetriever

    seen_pullpush_queries: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        url_str = str(request.url)
        if "www.reddit.com" in url_str:
            return httpx.Response(403, text="<html>Blocked</html>", headers={"content-type": "text/html"})
        if "api.pullpush.io/reddit/search/submission/" in url_str:
            q_val = request.url.params.get("q", "")
            seen_pullpush_queries.append(q_val)
            # Simulate PullPush returning empty for full multi-word query, but matching relaxed keywords
            if q_val.lower() == "digilens argo":
                return httpx.Response(
                    200,
                    json={
                        "data": [
                            {
                                "id": "108g8fz",
                                "subreddit": "AR_MR_XR",
                                "title": "DIGILENS ARGO rugged enterprise augmented reality glasses",
                                "author": "xr_dev",
                                "score": 87,
                                "num_comments": 19,
                                "selftext": "Standalone XR2 smart glasses with crystal waveguides.",
                            }
                        ]
                    },
                )
            return httpx.Response(200, json={"data": []})
        return httpx.Response(404)

    transport = httpx.MockTransport(handler)
    client_factory = lambda: httpx.AsyncClient(transport=transport)
    web_ret = DirectWebRetriever(client_factory=client_factory)
    reddit_ret = RedditRetriever(client_factory=client_factory, web_retriever=web_ret)
    mgr = McpProxyManager({}, tmp_path, web_retriever=web_ret, reddit_retriever=reddit_ret)

    res, is_err = await mgr.reddit_search(query="DigiLens Argo smart glasses specs and discussion", limit=5)
    assert is_err is False
    assert res["provider"] == "reddit-pullpush"
    assert "DIGILENS ARGO" in res["results"]
    assert "digilens argo" in [q.lower() for q in seen_pullpush_queries]

    # When PullPush returns nothing and web fallback returns non-reddit decoy URLs, reject them with err=True
    empty_transport = httpx.MockTransport(
        lambda req: httpx.Response(403)
        if "www.reddit.com" in str(req.url)
        else httpx.Response(200, json={"data": []})
    )
    bad_ddgs = lambda _q, _lim, _b: [
        {
            "title": "DigiLens Argo on non-Reddit site",
            "href": "https://www.baccredomatic.com/digilens-argo",
            "body": "DigiLens Argo mention on a non-reddit host.",
        }
    ]
    bad_web = DirectWebRetriever(
        client_factory=lambda: httpx.AsyncClient(transport=empty_transport),
        ddgs_search_fn=bad_ddgs,
    )
    bad_reddit = RedditRetriever(
        client_factory=lambda: httpx.AsyncClient(transport=empty_transport),
        web_retriever=bad_web,
    )
    bad_mgr = McpProxyManager({}, tmp_path, web_retriever=bad_web, reddit_retriever=bad_reddit)
    bad_res, bad_err = await bad_mgr.reddit_search(query="DigiLens Argo smart glasses", limit=5)
    assert bad_err is True
    assert "No matching Reddit posts" in bad_res["error"]

    # When web fallback returns genuine reddit.com results matching the query, accept them
    good_ddgs = lambda _q, _lim, _b: [
        {
            "title": "DIGILENS ARGO rugged enterprise AR glasses",
            "href": "https://www.reddit.com/r/AR_MR_XR/comments/108g8fz/digilens_argo/",
            "body": "Specs and developer discussion on DigiLens Argo smart glasses.",
        }
    ]
    good_web = DirectWebRetriever(
        client_factory=lambda: httpx.AsyncClient(transport=empty_transport),
        ddgs_search_fn=good_ddgs,
    )
    good_reddit = RedditRetriever(
        client_factory=lambda: httpx.AsyncClient(transport=empty_transport),
        web_retriever=good_web,
    )
    good_mgr = McpProxyManager({}, tmp_path, web_retriever=good_web, reddit_retriever=good_reddit)
    good_res, good_err = await good_mgr.reddit_search(query="DigiLens Argo smart glasses", limit=5)
    assert good_err is False
    assert good_res["provider"] == "reddit-ddgs-fallback"
    assert "DIGILENS ARGO" in good_res["results"]


@pytest.mark.asyncio
async def test_web_fetch_direct_http_fallback_and_redirect_ssrf_block(tmp_path: Path):
    import httpx
    from fleet_bridge.web_retrieval import DirectWebRetriever, RedditRetriever

    def public_resolver(_host: str, _port: int) -> list[Any]:
        return [(2, 1, 6, "", ("93.184.216.34", 443))]

    def handler(request: httpx.Request) -> httpx.Response:
        if "redirect-private" in str(request.url):
            return httpx.Response(302, headers={"location": "http://127.0.0.1:8765/health"})
        return httpx.Response(
            200,
            text="<html><head><title>Docs Page</title><style>.x{}</style></head>"
            "<body><nav>Menu</nav><main><p>" + ("Readable article content. " * 10) + "</p></main></body></html>",
            headers={"content-type": "text/html; charset=utf-8"},
        )

    transport = httpx.MockTransport(handler)
    web_ret = DirectWebRetriever(client_factory=lambda: httpx.AsyncClient(transport=transport))
    mgr = McpProxyManager({}, tmp_path, web_retriever=web_ret, reddit_retriever=RedditRetriever(web_retriever=web_ret))

    ok_payload, ok_err = await mgr.web_fetch(url="https://example.com/article", resolver=public_resolver)
    assert ok_err is False
    assert ok_payload["provider"] == "direct-http-fallback"
    assert "Docs Page" in ok_payload["content"]
    assert "Readable article content." in ok_payload["content"]
    assert "Menu" not in ok_payload["content"]

    blocked_payload, blocked_err = await mgr.web_fetch(
        url="https://example.com/redirect-private",
        resolver=public_resolver,
    )
    assert blocked_err is True
    assert "Blocked" in blocked_payload["error"]


@pytest.mark.asyncio
async def test_reddit_browse_search_and_fetch_post_with_fallback_and_web_fetch_routing(tmp_path: Path):
    import httpx
    from fleet_bridge.web_retrieval import DirectWebRetriever, RedditRetriever

    def public_resolver(_host: str, _port: int) -> list[Any]:
        return [(2, 1, 6, "", ("151.101.1.140", 443))]

    def handler(request: httpx.Request) -> httpx.Response:
        url_str = str(request.url)
        # Simulate Reddit CDN 403 block on unauthenticated www.reddit.com
        if "www.reddit.com" in url_str:
            return httpx.Response(403, text="<html>Blocked</html>", headers={"content-type": "text/html"})
        if "arctic-shift.photon-reddit.com/api/posts/search" in url_str:
            return httpx.Response(
                200,
                json={
                    "data": [
                        {
                            "id": "abc123",
                            "subreddit": "LocalLLaMA",
                            "title": "Running local models on Termux",
                            "author": "dev_user",
                            "score": 142,
                            "num_comments": 28,
                            "selftext": "Benchmark notes on Android 15.",
                        }
                    ]
                },
            )
        if "arctic-shift.photon-reddit.com/api/posts/ids" in url_str:
            return httpx.Response(
                200,
                json={
                    "data": [
                        {
                            "id": "abc123",
                            "subreddit": "LocalLLaMA",
                            "title": "Running local models on Termux",
                            "author": "dev_user",
                            "score": 142,
                            "num_comments": 28,
                            "selftext": "Benchmark notes on Android 15.",
                        }
                    ]
                },
            )
        if "arctic-shift.photon-reddit.com/api/comments/search" in url_str:
            return httpx.Response(
                200,
                json={
                    "data": [
                        {"author": "AutoModerator", "score": 1, "body": "Welcome!"},
                        {"author": "hw_guru", "score": 55, "body": "Q4 quantization works great on Pixel 9."},
                    ]
                },
            )
        return httpx.Response(404)

    transport = httpx.MockTransport(handler)
    client_factory = lambda: httpx.AsyncClient(transport=transport)
    web_ret = DirectWebRetriever(client_factory=client_factory)
    reddit_ret = RedditRetriever(client_factory=client_factory, web_retriever=web_ret)
    mgr = McpProxyManager({}, tmp_path, web_retriever=web_ret, reddit_retriever=reddit_ret)

    browse_res, browse_err = await mgr.reddit_browse(subreddit="r/LocalLLaMA", sort="hot", limit=3)
    assert browse_err is False
    assert browse_res["provider"] == "reddit-arctic-shift"
    assert "Running local models on Termux" in browse_res["results"]

    search_res, search_err = await mgr.reddit_search(query="Termux", subreddit="LocalLLaMA", limit=3)
    assert search_err is False
    assert "Running local models on Termux" in search_res["results"]

    post_res, post_err = await mgr.reddit_fetch_post(url_or_id="abc123", comment_limit=3, resolver=public_resolver)
    assert post_err is False
    assert "Q4 quantization works great on Pixel 9." in post_res["content"]
    assert "AutoModerator" not in post_res["content"]

    # web_fetch automatically routes Reddit thread URLs through RedditRetriever
    routed_res, routed_err = await mgr.web_fetch(
        url="https://www.reddit.com/r/LocalLLaMA/comments/abc123/running_local_models/",
        resolver=public_resolver,
    )
    assert routed_err is False
    assert routed_res["provider"] == "reddit-arctic-shift"
    assert "Q4 quantization works great on Pixel 9." in routed_res["content"]

    # SSRF still blocks local URLs passed to reddit_fetch_post
    ssrf_res, ssrf_err = await mgr.reddit_fetch_post(url_or_id="http://127.0.0.1:8765/r/test/comments/abc123")
    assert ssrf_err is True
    assert "Blocked" in ssrf_res["error"]


@pytest.mark.asyncio
async def test_default_mcp_servers_config_keeps_optional_granola_disabled():
    mgr = McpProxyManager.from_file(BRIDGE_ROOT / "mcp_servers.json", BRIDGE_ROOT)
    assert mgr.has_enabled_server("ddg-search") is True
    assert mgr.has_enabled_server("granola") is False

    health = mgr.health()
    assert health["granola"] == {
        "status": "disabled",
        "enabled": False,
        "running": False,
    }

    granola_client = mgr.get_client("granola")
    assert granola_client is not None
    assert "https://mcp.granola.ai/mcp" in granola_client.spec.args
    with pytest.raises(McpProxyError, match="disabled"):
        await granola_client.list_tools()
