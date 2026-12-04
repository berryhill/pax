"""Tests for Issue #141 (WS2): Streamable HTTP /mcp, self-hosted OAuth 2.1/PKCE/DCR/CIMD & security hardening."""
from __future__ import annotations

import base64
import hashlib
import json
import re
import socket
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, urlencode, urlparse

import pytest
from fastapi.testclient import TestClient

from fleet_bridge import cli
from fleet_bridge.config import BridgeConfig
from fleet_bridge.oauth import OAuthStore
from fleet_bridge.runtime_config import ConfigValidationError, RuntimeConfigStore
from fleet_bridge.server import create_app


def _pkce_pair(verifier: str = "pax-test-pkce-verifier-0123456789abcdefghijklmnopqrstuvwxyz") -> tuple[str, str]:
    challenge = (
        base64.urlsafe_b64encode(hashlib.sha256(verifier.encode("ascii")).digest())
        .rstrip(b"=")
        .decode("ascii")
    )
    return verifier, challenge


def _extract_csrf(html_body: str) -> str:
    m = re.search(r'name="csrf_token"\s+value="([^"]+)"', html_body)
    assert m is not None, "Expected csrf_token hidden input in consent HTML"
    return m.group(1)


def _oauth_bridge_config(tmp_path: Path, **overrides: Any) -> BridgeConfig:
    defaults: dict[str, Any] = {
        "host": "127.0.0.1",
        "port": 8765,
        "bearer_token": "bridge-legacy-secret",
        "allow_legacy_bearer": True,
        "workdir": str(tmp_path),
        "data_dir": tmp_path,
        "discover_local_profiles": False,
        "enable_doer": False,
        "enable_agy": False,
        "oauth_enabled": True,
        "oauth_public_url": "https://bridge.example.ts.net",
    }
    defaults.update(overrides)
    return BridgeConfig(**defaults)


def _complete_oauth_flow(
    client: TestClient,
    store: OAuthStore,
    *,
    scopes: list[str],
    redirect_uri: str = "https://chatgpt.com/connector_platform_oauth_redirect",
) -> dict[str, Any]:
    reg = client.post(
        "/oauth/register",
        json={"client_name": "ChatGPT", "redirect_uris": [redirect_uri]},
    )
    assert reg.status_code == 201
    client_id = reg.json()["client_id"]

    verifier, challenge = _pkce_pair()
    approval = store.mint_approval_code(scopes=scopes, label="chatgpt", ttl_sec=300)

    auth_params = {
        "response_type": "code",
        "client_id": client_id,
        "redirect_uri": redirect_uri,
        "code_challenge": challenge,
        "code_challenge_method": "S256",
        "scope": " ".join(scopes),
        "state": "st-12345",
        "resource": "https://bridge.example.ts.net/mcp",
    }
    consent_get = client.get("/oauth/authorize", params=auth_params)
    assert consent_get.status_code == 200
    assert consent_get.headers.get("x-frame-options") == "DENY"
    csrf = _extract_csrf(consent_get.text)

    form_pairs: list[tuple[str, str]] = [
        *[(k, v) for k, v in auth_params.items() if k != "scope"],
        ("csrf_token", csrf),
        ("approval_code", approval["approval_code"]),
        ("decision", "approve"),
        *[("scope", s) for s in scopes],
    ]
    consent_post = client.post(
        "/oauth/authorize",
        content=urlencode(form_pairs),
        headers={"Content-Type": "application/x-www-form-urlencoded"},
        follow_redirects=False,
    )
    assert consent_post.status_code == 302
    loc = consent_post.headers["location"]
    parsed_loc = urlparse(loc)
    qs = parse_qs(parsed_loc.query)
    assert qs["state"] == ["st-12345"]
    auth_code = qs["code"][0]

    tok = client.post(
        "/oauth/token",
        data={
            "grant_type": "authorization_code",
            "code": auth_code,
            "client_id": client_id,
            "redirect_uri": redirect_uri,
            "code_verifier": verifier,
            "resource": "https://bridge.example.ts.net/mcp",
        },
    )
    assert tok.status_code == 200
    return {"client_id": client_id, "redirect_uri": redirect_uri, "verifier": verifier, **tok.json()}


def test_oauth_disabled_by_default_returns_404(tmp_path: Path):
    cfg = _oauth_bridge_config(tmp_path, oauth_enabled=False, oauth_public_url="")
    app = create_app(cfg)
    with TestClient(app) as client:
        assert client.get("/.well-known/oauth-protected-resource").status_code == 404
        assert client.get("/.well-known/oauth-authorization-server").status_code == 404
        assert client.post("/oauth/register", json={"redirect_uris": ["https://chatgpt.com/cb"]}).status_code == 404


def test_full_oauth_pkce_dcr_metadata_refresh_and_revoke_flow(tmp_path: Path):
    cfg = _oauth_bridge_config(tmp_path)
    app = create_app(cfg)

    with TestClient(app) as client:
        # Unauthenticated /mcp returns 401 with RFC 9728 WWW-Authenticate + route-scoped CORS
        unauth = client.post("/mcp", json={"jsonrpc": "2.0", "id": 1, "method": "ping"})
        assert unauth.status_code == 401
        www_auth = unauth.headers.get("www-authenticate", "")
        assert 'resource_metadata="https://bridge.example.ts.net/.well-known/oauth-protected-resource/mcp"' in www_auth
        assert unauth.headers.get("access-control-allow-origin") == "*"
        assert "Mcp-Session-Id" in unauth.headers.get("access-control-expose-headers", "")

        # Private REST routes do NOT get wildcard CORS
        rest_unauth = client.get("/api/v1/memory")
        assert rest_unauth.status_code == 401
        assert "access-control-allow-origin" not in rest_unauth.headers

        # Metadata endpoints ignore spoofed Host / X-Forwarded-Host headers
        prm = client.get(
            "/.well-known/oauth-protected-resource/mcp",
            headers={"Host": "evil.attacker.test", "X-Forwarded-Host": "evil.attacker.test"},
        )
        assert prm.status_code == 200
        assert prm.json()["resource"] == "https://bridge.example.ts.net/mcp"
        assert prm.json()["authorization_servers"] == ["https://bridge.example.ts.net"]

        asm = client.get("/.well-known/oauth-authorization-server")
        assert asm.status_code == 200
        asm_json = asm.json()
        assert asm_json["issuer"] == "https://bridge.example.ts.net"
        assert asm_json["code_challenge_methods_supported"] == ["S256"]
        assert asm_json["registration_endpoint"] == "https://bridge.example.ts.net/oauth/register"
        assert asm_json["client_id_metadata_document_supported"] is True

        # DCR rejects non-HTTPS redirect URIs
        bad_dcr = client.post(
            "/oauth/register",
            json={"client_name": "Bad", "redirect_uris": ["http://chatgpt.com/cb"]},
        )
        assert bad_dcr.status_code == 400

        # Complete full OAuth 2.1 handshake
        grant = _complete_oauth_flow(client, app.state.oauth_store, scopes=["pax:read"])
        access_token = grant["access_token"]
        refresh_token = grant["refresh_token"]
        assert access_token.startswith("pax_oat_")
        assert refresh_token.startswith("pax_ort_")
        assert grant["scope"] == "pax:read"

        # Ping over /mcp succeeds with access token and returns Mcp-Session-Id
        ping_res = client.post(
            "/mcp",
            json={"jsonrpc": "2.0", "id": 1, "method": "ping"},
            headers={"Authorization": f"Bearer {access_token}"},
        )
        assert ping_res.status_code == 200
        assert ping_res.json() == {"jsonrpc": "2.0", "id": 1, "result": {}}
        sid = ping_res.headers.get("mcp-session-id")
        assert sid

        # Refresh token rotates access & refresh tokens and revokes the old access token
        refreshed = client.post(
            "/oauth/token",
            data={
                "grant_type": "refresh_token",
                "refresh_token": refresh_token,
                "client_id": grant["client_id"],
                "resource": "https://bridge.example.ts.net/mcp",
            },
        )
        assert refreshed.status_code == 200
        new_access = refreshed.json()["access_token"]
        assert new_access != access_token

        # Old access token is now rejected
        assert (
            client.post(
                "/mcp",
                json={"jsonrpc": "2.0", "id": 2, "method": "ping"},
                headers={"Authorization": f"Bearer {access_token}"},
            ).status_code
            == 401
        )
        # New access token works
        assert (
            client.post(
                "/mcp",
                json={"jsonrpc": "2.0", "id": 3, "method": "ping"},
                headers={"Authorization": f"Bearer {new_access}", "Mcp-Session-Id": sid},
            ).status_code
            == 200
        )

        # Revoke immediately invalidates token
        rev = client.post("/oauth/revoke", data={"token": new_access})
        assert rev.status_code == 200 and rev.json()["revoked"] is True
        assert (
            client.post(
                "/mcp",
                json={"jsonrpc": "2.0", "id": 4, "method": "ping"},
                headers={"Authorization": f"Bearer {new_access}"},
            ).status_code
            == 401
        )


def test_oauth_rejects_bad_pkce_bad_approval_bad_resource_and_code_replay(tmp_path: Path):
    cfg = _oauth_bridge_config(tmp_path)
    app = create_app(cfg)

    with TestClient(app) as client:
        redirect_uri = "https://chatgpt.com/oauth/callback"
        client_id = client.post(
            "/oauth/register",
            json={"client_name": "ChatGPT", "redirect_uris": [redirect_uri]},
        ).json()["client_id"]
        verifier, challenge = _pkce_pair()

        # Plain PKCE rejected
        assert (
            client.get(
                "/oauth/authorize",
                params={
                    "response_type": "code",
                    "client_id": client_id,
                    "redirect_uri": redirect_uri,
                    "code_challenge": challenge,
                    "code_challenge_method": "plain",
                },
            ).status_code
            == 400
        )

        # Wrong resource audience rejected
        assert (
            client.get(
                "/oauth/authorize",
                params={
                    "response_type": "code",
                    "client_id": client_id,
                    "redirect_uri": redirect_uri,
                    "code_challenge": challenge,
                    "code_challenge_method": "S256",
                    "resource": "https://other.example/mcp",
                },
            ).status_code
            == 400
        )

        # Valid authorize GET
        auth_params = {
            "response_type": "code",
            "client_id": client_id,
            "redirect_uri": redirect_uri,
            "code_challenge": challenge,
            "code_challenge_method": "S256",
            "state": "s1",
            "resource": "https://bridge.example.ts.net/mcp",
        }
        csrf = _extract_csrf(client.get("/oauth/authorize", params=auth_params).text)

        # Wrong approval code rejected (403)
        bad_post = client.post(
            "/oauth/authorize",
            data={**auth_params, "csrf_token": csrf, "approval_code": "PAX-WRONG-CODE-0000", "decision": "approve"},
            follow_redirects=False,
        )
        assert bad_post.status_code == 403

        # Valid approval code succeeds once, fails on second use
        approval = app.state.oauth_store.mint_approval_code(scopes=["pax:read"], ttl_sec=300)
        ok_post = client.post(
            "/oauth/authorize",
            data={**auth_params, "csrf_token": csrf, "approval_code": approval["approval_code"], "decision": "approve"},
            follow_redirects=False,
        )
        assert ok_post.status_code == 302
        auth_code = parse_qs(urlparse(ok_post.headers["location"]).query)["code"][0]

        replay_approval = client.post(
            "/oauth/authorize",
            data={**auth_params, "csrf_token": csrf, "approval_code": approval["approval_code"], "decision": "approve"},
            follow_redirects=False,
        )
        assert replay_approval.status_code == 403

        # Wrong PKCE verifier rejected (400)
        wrong_pkce = client.post(
            "/oauth/token",
            data={
                "grant_type": "authorization_code",
                "code": auth_code,
                "client_id": client_id,
                "redirect_uri": redirect_uri,
                "code_verifier": "wrong-verifier-0123456789abcdefghijklmnopqrstuvwxyz",
                "resource": "https://bridge.example.ts.net/mcp",
            },
        )
        assert wrong_pkce.status_code == 400

        # Valid PKCE succeeds, then code replay fails
        ok_tok = client.post(
            "/oauth/token",
            data={
                "grant_type": "authorization_code",
                "code": auth_code,
                "client_id": client_id,
                "redirect_uri": redirect_uri,
                "code_verifier": verifier,
                "resource": "https://bridge.example.ts.net/mcp",
            },
        )
        assert ok_tok.status_code == 200
        replay_code = client.post(
            "/oauth/token",
            data={
                "grant_type": "authorization_code",
                "code": auth_code,
                "client_id": client_id,
                "redirect_uri": redirect_uri,
                "code_verifier": verifier,
                "resource": "https://bridge.example.ts.net/mcp",
            },
        )
        assert replay_code.status_code == 400


@pytest.mark.asyncio
async def test_cimd_blocks_ssrf_and_accepts_valid_public_client(tmp_path: Path):
    def fake_resolver(host: str, port: int):
        if host == "mcp.openai.example":
            return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("93.184.216.34", port))]
        if host == "cgnat.internal.example":
            return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("100.64.10.2", port))]
        return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("127.0.0.1", port))]

    async def fake_fetcher(url: str) -> tuple[int, bytes]:
        doc = {
            "client_id": url,
            "client_name": "ChatGPT CIMD",
            "redirect_uris": ["https://chatgpt.com/connector/oauth"],
        }
        return 200, json.dumps(doc).encode("utf-8")

    store = OAuthStore(
        tmp_path,
        signing_secret=b"0" * 32,
        cimd_fetcher=fake_fetcher,
        url_resolver=fake_resolver,
    )
    try:
        # Private / loopback / CGNAT URLs are strictly blocked
        for blocked in (
            "https://127.0.0.1/client.json",
            "https://10.0.0.5/client.json",
            "https://100.64.0.1/client.json",
            "https://cgnat.internal.example/client.json",
        ):
            with pytest.raises(Exception) as exc:
                await store.resolve_client(blocked, allow_cimd=True)
            assert "Blocked" in str(exc.value)

        # Valid public CIMD URL resolves and caches cleanly
        resolved = await store.resolve_client(
            "https://mcp.openai.example/oauth/client.json",
            allow_cimd=True,
        )
        assert resolved.client_name == "ChatGPT CIMD"
        assert resolved.registration_source == "cimd"
        assert resolved.redirect_uris == ("https://chatgpt.com/connector/oauth",)
    finally:
        store.close()


def test_oauth_scope_enforcement_chatgpt_tools_and_initialize_isolation(tmp_path: Path):
    cfg = _oauth_bridge_config(tmp_path)
    app = create_app(cfg)

    with TestClient(app) as client:
        # Seed a fact, an archived ChatGPT thread, and an undelivered voice session
        app.state.memory.put("default", "voice-1", "fact", "Preferred coffee is cortado", source="phone")
        app.state.memory.upsert_session(
            "default",
            job_id="job-undelivered-1",
            handle="S1",
            agent="hermes",
            title="Check cluster status",
            prompt="Check cluster status",
            status="completed",
            summary="All nodes healthy",
            delivered=None,
        )
        app.state.chatgpt_archive.upsert_conversations(
            [
                {
                    "conversation_id": "cgpt-arch-1",
                    "title": "Tailscale Funnel Notes",
                    "turns": [
                        {"role": "user", "content": "How do I run Tailscale Funnel for Pax?"},
                        {"role": "assistant", "content": "Run tailscale funnel 8765 after enabling OAuth."},
                    ],
                }
            ],
            default_origin="export",
        )

        # 1. Read-only OAuth token (pax:read)
        read_grant = _complete_oauth_flow(client, app.state.oauth_store, scopes=["pax:read"])
        read_hdrs = {"Authorization": f"Bearer {read_grant['access_token']}"}

        # OAuth token MUST NOT authenticate non-/mcp REST routes
        assert client.get("/api/v1/memory", headers=read_hdrs).status_code == 401
        assert client.get("/api/v1/config", headers=read_hdrs).status_code == 401
        assert client.get("/api/v1/devices", headers=read_hdrs).status_code == 401

        # initialize over /mcp negotiates 2025-06-18 and does NOT mark undelivered sessions delivered
        init_res = client.post(
            "/mcp",
            json={
                "jsonrpc": "2.0",
                "id": 1,
                "method": "initialize",
                "params": {"protocolVersion": "2025-06-18", "clientInfo": {"name": "ChatGPT"}},
            },
            headers=read_hdrs,
        )
        assert init_res.status_code == 200
        init_data = init_res.json()["result"]
        assert init_data["protocolVersion"] == "2025-06-18"
        assert "open_url" not in init_data["instructions"]  # no Pixel voice prompt leakage
        undelivered = app.state.memory.list_sessions("default", status="undelivered")
        assert len(undelivered) == 1  # STILL undelivered for Pixel voice!

        # tools/list exposes ONLY pax:read tools, all with MCP annotations
        list_res = client.post(
            "/mcp",
            json={"jsonrpc": "2.0", "id": 2, "method": "tools/list"},
            headers=read_hdrs,
        ).json()
        tool_names = {t["name"] for t in list_res["result"]["tools"]}
        assert tool_names == {
            "search",
            "fetch",
            "recall_memory",
            "search_chatgpt_history",
            "get_chatgpt_conversation",
            "list_sessions",
        }
        for tool in list_res["result"]["tools"]:
            assert "annotations" in tool
            assert tool["annotations"]["readOnlyHint"] is True

        # search & fetch work across Pax memory and ChatGPT archive
        search_res = client.post(
            "/mcp",
            json={
                "jsonrpc": "2.0",
                "id": 3,
                "method": "tools/call",
                "params": {"name": "search", "arguments": {"query": "Tailscale Funnel"}},
            },
            headers=read_hdrs,
        ).json()
        search_payload = json.loads(search_res["result"]["content"][0]["text"])
        assert any(r["id"] == "chatgpt:cgpt-arch-1" for r in search_payload["results"])

        fetch_res = client.post(
            "/mcp",
            json={
                "jsonrpc": "2.0",
                "id": 4,
                "method": "tools/call",
                "params": {"name": "fetch", "arguments": {"id": "chatgpt:cgpt-arch-1"}},
            },
            headers=read_hdrs,
        ).json()
        fetch_payload = json.loads(fetch_res["result"]["content"][0]["text"])
        assert "tailscale funnel 8765" in fetch_payload["text"]

        # Unauthorized tools are strictly rejected on tools/call
        for blocked_tool in ("remember_fact", "log_chatgpt_summary", "dispatch_task", "update_bridge", "browser_command", "forget_memory"):
            blocked = client.post(
                "/mcp",
                json={
                    "jsonrpc": "2.0",
                    "id": 5,
                    "method": "tools/call",
                    "params": {"name": blocked_tool, "arguments": {}},
                },
                headers=read_hdrs,
            ).json()
            assert "error" in blocked
            assert blocked["error"]["code"] == -32003

        # 2. Read+Write OAuth token (pax:read, pax:write) writes tagged source="chatgpt"
        rw_grant = _complete_oauth_flow(client, app.state.oauth_store, scopes=["pax:read", "pax:write"])
        rw_hdrs = {"Authorization": f"Bearer {rw_grant['access_token']}"}
        log_res = client.post(
            "/mcp",
            json={
                "jsonrpc": "2.0",
                "id": 6,
                "method": "tools/call",
                "params": {
                    "name": "log_chatgpt_summary",
                    "arguments": {
                        "title": "Trip planning",
                        "summary": "Decided to fly out Friday evening and stay near downtown.",
                    },
                },
            },
            headers=rw_hdrs,
        ).json()
        assert log_res["result"]["isError"] is False
        # Phone briefing now sees chatgpt in Other channels!
        others = app.state.memory.other_channels_summary("default", "phone")
        assert any(ch["source"] == "chatgpt" for ch in others)
        # Admin tools remain hard-denied even with pax:write
        admin_attempt = client.post(
            "/mcp",
            json={"jsonrpc": "2.0", "id": 7, "method": "tools/call", "params": {"name": "update_bridge", "arguments": {}}},
            headers=rw_hdrs,
        ).json()
        assert admin_attempt["error"]["code"] == -32003


def test_reverse_proxy_loopback_bypass_fails_closed(tmp_path: Path):
    # Loopback bridge with NO bearer_token (local dev mode)
    dev_cfg = _oauth_bridge_config(
        tmp_path,
        bearer_token="",
        allow_legacy_bearer=False,
        oauth_enabled=False,
        oauth_public_url="",
    )
    app = create_app(dev_cfg)
    with TestClient(app, client=("127.0.0.1", 50000)) as client:
        # Direct loopback without forwarding headers works in dev mode
        assert client.get("/api/v1/memory").status_code == 200
        # Any reverse-proxy forwarding header from 127.0.0.1 MUST fail closed (401)
        assert client.get("/api/v1/memory", headers={"X-Forwarded-For": "203.0.113.42"}).status_code == 401
        assert client.get("/api/v1/memory", headers={"X-Forwarded-Proto": "https"}).status_code == 401
        assert client.get("/api/v1/memory", headers={"Forwarded": "for=203.0.113.42"}).status_code == 401

    # When OAuth mode is enabled, loopback bypass is ALWAYS disabled even without headers
    oauth_cfg = _oauth_bridge_config(
        tmp_path,
        bearer_token="",
        allow_legacy_bearer=False,
        oauth_enabled=True,
        oauth_public_url="https://bridge.example.ts.net",
    )
    app2 = create_app(oauth_cfg)
    with TestClient(app2, client=("127.0.0.1", 50000)) as client2:
        assert client2.get("/api/v1/memory").status_code == 401


def test_oauth_keys_locked_in_tier_0_and_cli_oauth_commands(tmp_path: Path, monkeypatch, capsys):
    cfg = _oauth_bridge_config(tmp_path)
    store = RuntimeConfigStore(cfg, tmp_path)
    with pytest.raises(ConfigValidationError):
        store.apply_updates({"oauth_enabled": False})
    with pytest.raises(ConfigValidationError):
        store.apply_updates({"oauth_public_url": "https://evil.example"})

    monkeypatch.setenv("FLEET_DATA_DIR", str(tmp_path))
    monkeypatch.setenv("FLEET_OAUTH_ENABLED", "1")
    monkeypatch.setenv("FLEET_OAUTH_PUBLIC_URL", "https://bridge.example.ts.net")

    cli.main(["oauth", "connect", "--scopes", "pax:read,pax:write", "--json"])
    minted = json.loads(capsys.readouterr().out)
    assert minted["approval_code"].startswith("PAX-")
    assert minted["scopes"] == ["pax:read", "pax:write"]
    assert minted["mcp_url"] == "https://bridge.example.ts.net/mcp"

    cli.main(["oauth", "list", "--json"])
    listed = json.loads(capsys.readouterr().out)
    assert listed["tokens"] == []
