"""Comprehensive tests for Ed25519 HTTP/MCP request auth, replay protection & transition mode (#37)."""

from __future__ import annotations

import asyncio
import json
import logging
import secrets
import socket
import time
from pathlib import Path

import httpx
import pytest
import uvicorn
from fastapi.testclient import TestClient

from fleet_bridge.auth import NonceReplayCache
from fleet_bridge.config import BridgeConfig
from fleet_bridge.pairing import create_pairing_session
from fleet_bridge.protocol import (
    HEADER_DEVICE_ID,
    HEADER_NONCE,
    HEADER_SIGNATURE,
    HEADER_TIMESTAMP,
    ErrorCode,
    b64url_encode,
    body_sha256_hex,
    canonical_http_request,
    canonical_pair_request,
    derive_device_id,
    ed25519_keypair_from_seed,
    ed25519_sign,
)
from fleet_bridge.server import create_app


def _make_device() -> tuple[bytes, str, str]:
    seed = secrets.token_bytes(32)
    raw_seed, pub = ed25519_keypair_from_seed(seed)
    return raw_seed, b64url_encode(pub), derive_device_id(pub)


def _pair_device(
    client: TestClient,
    *,
    device_name: str = "Pixel 9 Pro",
) -> tuple[bytes, str, str]:
    app = client.app
    session = create_pairing_session(
        identity=app.state.identity,
        registry=app.state.device_registry,
        bridge_name="test-bridge",
        bridge_url="https://bridge.example.ts.net:8765",
    )
    seed, pub_b64, dev_id = _make_device()
    ts = int(time.time())
    nonce = b64url_encode(secrets.token_bytes(16))
    canonical = canonical_pair_request(
        device_id=dev_id,
        device_name=device_name,
        pubkey=pub_b64,
        token=session.payload.token,
        timestamp=ts,
        nonce=nonce,
    )
    sig = ed25519_sign(seed, canonical.encode("utf-8"))
    resp = client.post(
        "/pair/complete",
        json={
            "v": 1,
            "device_id": dev_id,
            "device_name": device_name,
            "pubkey": pub_b64,
            "token": session.payload.token,
            "timestamp": ts,
            "nonce": nonce,
            "signature": sig,
        },
    )
    assert resp.status_code == 200, resp.text
    return seed, pub_b64, dev_id


def _sign_headers(
    *,
    seed: bytes,
    device_id: str,
    method: str,
    path_and_query: str,
    body: bytes = b"",
    timestamp: int | None = None,
    nonce: str | None = None,
) -> dict[str, str]:
    ts = int(time.time()) if timestamp is None else int(timestamp)
    n = nonce if nonce is not None else b64url_encode(secrets.token_bytes(16))
    canonical = canonical_http_request(
        method=method.upper(),
        path_and_query=path_and_query,
        device_id=device_id,
        timestamp=ts,
        nonce=n,
        body_sha256=body_sha256_hex(body),
    )
    sig = ed25519_sign(seed, canonical.encode("utf-8"))
    return {
        HEADER_DEVICE_ID: device_id,
        HEADER_TIMESTAMP: str(ts),
        HEADER_NONCE: n,
        HEADER_SIGNATURE: sig,
    }


def test_nonce_replay_cache_ttl_and_bounded_eviction() -> None:
    now = [1000.0]
    cache = NonceReplayCache(ttl_seconds=180.0, max_entries=3, clock=lambda: now[0])

    assert not cache.is_replayed("dev_1", "nonce-aaaaaaaaaaaaaaaa")
    assert cache.record("dev_1", "nonce-aaaaaaaaaaaaaaaa") is True
    assert cache.is_replayed("dev_1", "nonce-aaaaaaaaaaaaaaaa") is True
    # Duplicate record fails atomically
    assert cache.record("dev_1", "nonce-aaaaaaaaaaaaaaaa") is False
    # Different device with same nonce is allowed
    assert cache.record("dev_2", "nonce-aaaaaaaaaaaaaaaa") is True
    assert cache.size() == 2

    # Bounded eviction when max_entries reached
    assert cache.record("dev_1", "nonce-bbbbbbbbbbbbbbbb") is True
    assert cache.record("dev_1", "nonce-cccccccccccccccc") is True
    assert cache.size() == 3
    # Oldest entry (dev_1, nonce-aaa...) evicted
    assert cache.is_replayed("dev_1", "nonce-aaaaaaaaaaaaaaaa") is False

    # TTL expiration
    now[0] += 181.0
    assert cache.size() == 0
    assert cache.is_replayed("dev_1", "nonce-cccccccccccccccc") is False


def test_ed25519_auth_rest_endpoints_and_error_cases(tmp_path: Path) -> None:
    cfg = BridgeConfig(
        host="0.0.0.0",
        port=8765,
        bearer_token="",
        allow_legacy_bearer=False,
        data_dir=tmp_path,
        enable_agy=False,
    )
    app = create_app(cfg)

    with TestClient(app) as client:
        # 1. Missing headers fail closed with 401 AUTH_HEADERS_MISSING
        unauth = client.get("/api/v1/devices")
        assert unauth.status_code == 401
        assert unauth.json()["error"]["code"] == ErrorCode.AUTH_HEADERS_MISSING

        # 2. Pair a device via POST /pair/complete
        seed, _, dev_id = _pair_device(client)

        # 3. Signed GET with no query string succeeds
        headers = _sign_headers(seed=seed, device_id=dev_id, method="GET", path_and_query="/api/v1/devices")
        ok = client.get("/api/v1/devices", headers=headers)
        assert ok.status_code == 200
        assert any(d["device_id"] == dev_id for d in ok.json()["devices"])

        # 4. Replaying exact same signed request fails with 401 NONCE_REPLAYED
        replay = client.get("/api/v1/devices", headers=headers)
        assert replay.status_code == 401
        assert replay.json()["error"]["code"] == ErrorCode.NONCE_REPLAYED

        # 5. Signed GET with query string succeeds; tampered query string fails with INVALID_SIGNATURE
        q_headers = _sign_headers(
            seed=seed,
            device_id=dev_id,
            method="GET",
            path_and_query="/api/v1/devices?include_revoked=false",
        )
        assert client.get("/api/v1/devices?include_revoked=false", headers=q_headers).status_code == 200

        tampered_q_headers = _sign_headers(
            seed=seed,
            device_id=dev_id,
            method="GET",
            path_and_query="/api/v1/devices?include_revoked=false",
        )
        tampered_q = client.get("/api/v1/devices?include_revoked=true", headers=tampered_q_headers)
        assert tampered_q.status_code == 401
        assert tampered_q.json()["error"]["code"] == ErrorCode.INVALID_SIGNATURE

        # 6. Signed POST with UTF-8 JSON body succeeds; tampered body fails with INVALID_SIGNATURE
        raw_body = json.dumps({"turns": [{"role": "user", "text": "héllo 🚀"}]}, ensure_ascii=False).encode("utf-8")
        post_headers = _sign_headers(
            seed=seed,
            device_id=dev_id,
            method="POST",
            path_and_query="/api/v1/context/turns",
            body=raw_body,
        )
        post_headers["Content-Type"] = "application/json"
        post_resp = client.post("/api/v1/context/turns", content=raw_body, headers=post_headers)
        assert post_resp.status_code in (200, 204)

        bad_body_headers = _sign_headers(
            seed=seed,
            device_id=dev_id,
            method="POST",
            path_and_query="/api/v1/context/turns",
            body=b'{"turns":[]}',
        )
        bad_body_headers["Content-Type"] = "application/json"
        bad_body = client.post("/api/v1/context/turns", content=b'{"turns":[{"role":"user","text":"evil"}]}', headers=bad_body_headers)
        assert bad_body.status_code == 401
        assert bad_body.json()["error"]["code"] == ErrorCode.INVALID_SIGNATURE

        # 7. Invalid signature MUST NOT pollute the replay cache
        reusable_nonce = b64url_encode(secrets.token_bytes(16))
        wrong_seed, _, _ = _make_device()
        bad_sig_headers = _sign_headers(
            seed=wrong_seed,
            device_id=dev_id,
            method="GET",
            path_and_query="/api/v1/agents",
            nonce=reusable_nonce,
        )
        bad_sig_resp = client.get("/api/v1/agents", headers=bad_sig_headers)
        assert bad_sig_resp.status_code == 401
        assert bad_sig_resp.json()["error"]["code"] == ErrorCode.INVALID_SIGNATURE

        # Same nonce with valid signature now succeeds!
        good_sig_headers = _sign_headers(
            seed=seed,
            device_id=dev_id,
            method="GET",
            path_and_query="/api/v1/agents",
            nonce=reusable_nonce,
        )
        assert client.get("/api/v1/agents", headers=good_sig_headers).status_code == 200

        # 8. Out-of-window timestamp fails with 401 CLOCK_SKEW
        old_ts_headers = _sign_headers(
            seed=seed,
            device_id=dev_id,
            method="GET",
            path_and_query="/api/v1/agents",
            timestamp=int(time.time()) - 120,
        )
        old_resp = client.get("/api/v1/agents", headers=old_ts_headers)
        assert old_resp.status_code == 401
        assert old_resp.json()["error"]["code"] == ErrorCode.CLOCK_SKEW

        # 9. Malformed timestamp / nonce fail with 400 MALFORMED_PAYLOAD
        bad_ts_headers = dict(good_sig_headers)
        bad_ts_headers[HEADER_TIMESTAMP] = "not-an-int"
        assert client.get("/api/v1/agents", headers=bad_ts_headers).status_code == 400

        bad_nonce_headers = {
            HEADER_DEVICE_ID: dev_id,
            HEADER_TIMESTAMP: str(int(time.time())),
            HEADER_NONCE: "short",
            HEADER_SIGNATURE: "A" * 86,
        }
        bad_nonce_resp = client.get("/api/v1/agents", headers=bad_nonce_headers)
        assert bad_nonce_resp.status_code == 400
        assert bad_nonce_resp.json()["error"]["code"] == ErrorCode.MALFORMED_PAYLOAD

        # 10. Unknown device fails with 401 UNKNOWN_DEVICE
        u_seed, _, u_dev_id = _make_device()
        u_headers = _sign_headers(seed=u_seed, device_id=u_dev_id, method="GET", path_and_query="/api/v1/agents")
        u_resp = client.get("/api/v1/agents", headers=u_headers)
        assert u_resp.status_code == 401
        assert u_resp.json()["error"]["code"] == ErrorCode.UNKNOWN_DEVICE

        # 11. Revoked device is immediately rejected with 403 DEVICE_REVOKED
        revoke_headers = _sign_headers(
            seed=seed,
            device_id=dev_id,
            method="POST",
            path_and_query=f"/api/v1/devices/{dev_id}/revoke",
        )
        assert client.post(f"/api/v1/devices/{dev_id}/revoke", headers=revoke_headers).status_code == 200

        after_revoke_headers = _sign_headers(
            seed=seed,
            device_id=dev_id,
            method="GET",
            path_and_query="/api/v1/agents",
        )
        revoked_resp = client.get("/api/v1/agents", headers=after_revoke_headers)
        assert revoked_resp.status_code == 403
        assert revoked_resp.json()["error"]["code"] == ErrorCode.DEVICE_REVOKED


@pytest.mark.asyncio
async def test_ed25519_auth_mcp_sse_and_messages(tmp_path: Path) -> None:
    cfg = BridgeConfig(
        host="0.0.0.0",
        port=8765,
        bearer_token="",
        allow_legacy_bearer=False,
        data_dir=tmp_path,
        enable_agy=False,
    )
    app = create_app(cfg)

    # Pair a device synchronously before starting live ephemeral uvicorn server
    with TestClient(app) as sync_client:
        seed, _, dev_id = _pair_device(sync_client)

    app2 = create_app(cfg)
    sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    sock.bind(("127.0.0.1", 0))
    sock.listen(16)
    port = sock.getsockname()[1]
    srv = uvicorn.Server(uvicorn.Config(app2, host="127.0.0.1", port=port, log_level="error"))
    run = asyncio.create_task(srv.serve(sockets=[sock]))
    try:
        async with asyncio.timeout(10):
            while not srv.started:
                await asyncio.sleep(0.01)

        async with httpx.AsyncClient(base_url=f"http://127.0.0.1:{port}", timeout=5) as client:
            # Unauthenticated SSE fails closed
            unauth_sse = await client.get("/mcp_server/sse")
            assert unauth_sse.status_code == 401
            assert unauth_sse.json()["error"]["code"] == ErrorCode.AUTH_HEADERS_MISSING

            # Signed GET /mcp_server/sse succeeds and emits endpoint event
            sse_headers = _sign_headers(
                seed=seed,
                device_id=dev_id,
                method="GET",
                path_and_query="/mcp_server/sse",
            )
            async with client.stream("GET", "/mcp_server/sse", headers=sse_headers) as resp:
                assert resp.status_code == 200
                lines = resp.aiter_lines()
                assert await anext(lines) == "event: endpoint"
                endpoint_path = (await anext(lines)).removeprefix("data: ").strip()
                assert endpoint_path.startswith("/mcp_server/messages?session_id=")

                # Signed POST /mcp_server/messages?session_id=... succeeds
                rpc_body = json.dumps(
                    {"jsonrpc": "2.0", "id": 1, "method": "tools/list", "params": {}}
                ).encode("utf-8")
                msg_headers = _sign_headers(
                    seed=seed,
                    device_id=dev_id,
                    method="POST",
                    path_and_query=endpoint_path,
                    body=rpc_body,
                )
                msg_headers["Content-Type"] = "application/json"
                msg_resp = await client.post(endpoint_path, content=rpc_body, headers=msg_headers)
                assert msg_resp.status_code == 202

                # Replaying the exact same signed MCP message fails with 401 NONCE_REPLAYED
                replay_resp = await client.post(endpoint_path, content=rpc_body, headers=msg_headers)
                assert replay_resp.status_code == 401
                assert replay_resp.json()["error"]["code"] == ErrorCode.NONCE_REPLAYED

                # Tampered JSON-RPC body fails with 401 INVALID_SIGNATURE
                tampered_rpc = json.dumps(
                    {"jsonrpc": "2.0", "id": 2, "method": "tools/list", "params": {"evil": True}}
                ).encode("utf-8")
                tampered_body_headers = _sign_headers(
                    seed=seed,
                    device_id=dev_id,
                    method="POST",
                    path_and_query=endpoint_path,
                    body=rpc_body,
                )
                tampered_body_headers["Content-Type"] = "application/json"
                tampered_body_resp = await client.post(
                    endpoint_path, content=tampered_rpc, headers=tampered_body_headers
                )
                assert tampered_body_resp.status_code == 401
                assert tampered_body_resp.json()["error"]["code"] == ErrorCode.INVALID_SIGNATURE

                # Tampered session_id query string fails with 401 INVALID_SIGNATURE
                tampered_q_headers = _sign_headers(
                    seed=seed,
                    device_id=dev_id,
                    method="POST",
                    path_and_query=endpoint_path,
                    body=rpc_body,
                )
                tampered_q_headers["Content-Type"] = "application/json"
                tampered_q_resp = await client.post(
                    "/mcp_server/messages?session_id=forged-session-id",
                    content=rpc_body,
                    headers=tampered_q_headers,
                )
                assert tampered_q_resp.status_code == 401
                assert tampered_q_resp.json()["error"]["code"] == ErrorCode.INVALID_SIGNATURE

                # Revoking device immediately rejects subsequent MCP JSON-RPC POSTs and SSE reconnects
                revoke_headers = _sign_headers(
                    seed=seed,
                    device_id=dev_id,
                    method="POST",
                    path_and_query=f"/api/v1/devices/{dev_id}/revoke",
                )
                revoke_resp = await client.post(
                    f"/api/v1/devices/{dev_id}/revoke", headers=revoke_headers
                )
                assert revoke_resp.status_code == 200

                post_revoke_msg_headers = _sign_headers(
                    seed=seed,
                    device_id=dev_id,
                    method="POST",
                    path_and_query=endpoint_path,
                    body=rpc_body,
                )
                post_revoke_msg_headers["Content-Type"] = "application/json"
                post_revoke_msg = await client.post(
                    endpoint_path, content=rpc_body, headers=post_revoke_msg_headers
                )
                assert post_revoke_msg.status_code == 403
                assert post_revoke_msg.json()["error"]["code"] == ErrorCode.DEVICE_REVOKED

            post_revoke_sse_headers = _sign_headers(
                seed=seed,
                device_id=dev_id,
                method="GET",
                path_and_query="/mcp_server/sse",
            )
            post_revoke_sse = await client.get("/mcp_server/sse", headers=post_revoke_sse_headers)
            assert post_revoke_sse.status_code == 403
            assert post_revoke_sse.json()["error"]["code"] == ErrorCode.DEVICE_REVOKED
    finally:
        srv.should_exit = True
        await run
        sock.close()


def test_last_seen_at_throttled_non_blocking(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    cfg = BridgeConfig(
        host="0.0.0.0",
        port=8765,
        bearer_token="",
        allow_legacy_bearer=False,
        data_dir=tmp_path,
        enable_agy=False,
    )
    app = create_app(cfg)

    with TestClient(app) as client:
        seed, _, dev_id = _pair_device(client)
        touch_calls: list[tuple[str, int | None]] = []
        orig_touch = app.state.device_registry.touch_last_seen

        def tracked_touch(device_id: str, *, now: int | None = None, min_interval_sec: int = 60) -> bool:
            touch_calls.append((device_id, now))
            return orig_touch(device_id, now=now, min_interval_sec=min_interval_sec)

        monkeypatch.setattr(app.state.device_registry, "touch_last_seen", tracked_touch)

        # Fire 5 authenticated requests back-to-back within the 60s throttle window
        for _ in range(5):
            hdrs = _sign_headers(seed=seed, device_id=dev_id, method="GET", path_and_query="/api/v1/agents")
            assert client.get("/api/v1/agents", headers=hdrs).status_code == 200

    # Lifespan exit awaits pending background tasks; throttler should only have triggered once
    assert len(touch_calls) == 1
    assert touch_calls[0][0] == dev_id


def test_legacy_bearer_transition_mode_and_loopback(
    tmp_path: Path, caplog: pytest.LogCaptureFixture, monkeypatch: pytest.MonkeyPatch
) -> None:
    # 1. Opt-in legacy bearer enabled: works with deprecation warning, partial X-Pax-* still fails closed
    cfg_legacy = BridgeConfig(
        host="0.0.0.0",
        port=8765,
        bearer_token="legacy-secret",
        allow_legacy_bearer=True,
        data_dir=tmp_path / "legacy-on",
        enable_agy=False,
    )
    app_legacy = create_app(cfg_legacy)
    with caplog.at_level(logging.WARNING, logger="fleet_bridge.auth"):
        with TestClient(app_legacy) as client:
            ok = client.get("/api/v1/agents", headers={"Authorization": "Bearer legacy-secret"})
            assert ok.status_code == 200
            assert any("deprecated legacy FLEET_BEARER_TOKEN" in rec.message for rec in caplog.records)

            # Partial X-Pax-* header with valid Bearer MUST NOT silently fall back to Bearer
            partial = client.get(
                "/api/v1/agents",
                headers={
                    "Authorization": "Bearer legacy-secret",
                    HEADER_DEVICE_ID: "dev_partial",
                },
            )
            assert partial.status_code == 401
            assert partial.json()["error"]["code"] == ErrorCode.AUTH_HEADERS_MISSING

            # /health exposes auth mode flags
            health = client.get("/health").json()
            assert health["ed25519_auth_enabled"] is True
            assert health["legacy_bearer_enabled"] is True

    # 2. Legacy bearer explicitly disabled: fails closed even when bearer_token is set
    cfg_strict = BridgeConfig(
        host="0.0.0.0",
        port=8765,
        bearer_token="legacy-secret",
        allow_legacy_bearer=False,
        data_dir=tmp_path / "legacy-off",
        enable_agy=False,
    )
    app_strict = create_app(cfg_strict)
    with TestClient(app_strict) as client:
        denied = client.get("/api/v1/agents", headers={"Authorization": "Bearer legacy-secret"})
        assert denied.status_code == 401
        assert denied.json()["error"]["code"] == ErrorCode.AUTH_HEADERS_MISSING

        # Ed25519 still works cleanly in strict mode
        seed, _, dev_id = _pair_device(client)
        hdrs = _sign_headers(seed=seed, device_id=dev_id, method="GET", path_and_query="/api/v1/agents")
        assert client.get("/api/v1/agents", headers=hdrs).status_code == 200

        health = client.get("/health").json()
        assert health["ed25519_auth_enabled"] is True
        assert health["legacy_bearer_enabled"] is False

    # 3. BridgeConfig.from_env() honors FLEET_ALLOW_LEGACY_BEARER (isolated from any local bridge/.env)
    monkeypatch.setenv("FLEET_BEARER_TOKEN", "some-token")
    monkeypatch.setenv("FLEET_ALLOW_LEGACY_BEARER", "0")
    assert BridgeConfig.from_env(load_dotenv=False).allow_legacy_bearer is False

    monkeypatch.setenv("FLEET_ALLOW_LEGACY_BEARER", "1")
    assert BridgeConfig.from_env(load_dotenv=False).allow_legacy_bearer is True

    monkeypatch.delenv("FLEET_ALLOW_LEGACY_BEARER", raising=False)
    assert BridgeConfig.from_env(load_dotenv=False).allow_legacy_bearer is True

    monkeypatch.delenv("FLEET_BEARER_TOKEN", raising=False)
    assert BridgeConfig.from_env(load_dotenv=False).allow_legacy_bearer is False


def test_from_env_load_dotenv_isolation(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """BridgeConfig.from_env(load_dotenv=False) must ignore any local .env file on disk."""
    dotenv_file = tmp_path / ".env"
    dotenv_file.write_text(
        "FLEET_BEARER_TOKEN=local-dotenv-secret\nFLEET_ALLOW_LEGACY_BEARER=1\n",
        encoding="utf-8",
    )
    monkeypatch.chdir(tmp_path)
    monkeypatch.delenv("FLEET_BEARER_TOKEN", raising=False)
    monkeypatch.delenv("FLEET_ALLOW_LEGACY_BEARER", raising=False)

    isolated = BridgeConfig.from_env(load_dotenv=False)
    assert isolated.bearer_token == ""
    assert isolated.allow_legacy_bearer is False


def test_ed25519_tampered_path_method_headers_future_skew_and_rest_endpoints(
    tmp_path: Path,
) -> None:
    cfg = BridgeConfig(
        host="0.0.0.0",
        port=8765,
        bearer_token="",
        allow_legacy_bearer=False,
        data_dir=tmp_path,
        enable_agy=False,
    )
    app = create_app(cfg)

    with TestClient(app) as client:
        seed_a, _, dev_a = _pair_device(client, device_name="Pixel A")
        seed_b, _, dev_b = _pair_device(client, device_name="Pixel B")

        # 1. Enforced across additional REST endpoints (/api/v1/config, /api/v1/jobs, /api/v1/skills)
        for endpoint in ("/api/v1/config", "/api/v1/jobs", "/api/v1/skills"):
            unauth = client.get(endpoint)
            assert unauth.status_code == 401
            assert unauth.json()["error"]["code"] == ErrorCode.AUTH_HEADERS_MISSING

            signed_hdrs = _sign_headers(
                seed=seed_a,
                device_id=dev_a,
                method="GET",
                path_and_query=endpoint,
            )
            ok = client.get(endpoint, headers=signed_hdrs)
            assert ok.status_code == 200, f"{endpoint}: {ok.text}"

        # 2. Tampered path (signed for /api/v1/agents, replayed to /api/v1/devices) -> INVALID_SIGNATURE
        path_hdrs = _sign_headers(
            seed=seed_a,
            device_id=dev_a,
            method="GET",
            path_and_query="/api/v1/agents",
        )
        tampered_path = client.get("/api/v1/devices", headers=path_hdrs)
        assert tampered_path.status_code == 401
        assert tampered_path.json()["error"]["code"] == ErrorCode.INVALID_SIGNATURE

        # 3. Tampered HTTP method (signed as GET, sent as POST) -> INVALID_SIGNATURE
        body = b'{"turns":[]}'
        method_hdrs = _sign_headers(
            seed=seed_a,
            device_id=dev_a,
            method="GET",
            path_and_query="/api/v1/context/turns",
            body=body,
        )
        method_hdrs["Content-Type"] = "application/json"
        tampered_method = client.post("/api/v1/context/turns", content=body, headers=method_hdrs)
        assert tampered_method.status_code == 401
        assert tampered_method.json()["error"]["code"] == ErrorCode.INVALID_SIGNATURE

        # 4. Tampered auth headers (timestamp, nonce, device_id) -> INVALID_SIGNATURE
        base_hdrs = _sign_headers(
            seed=seed_a,
            device_id=dev_a,
            method="GET",
            path_and_query="/api/v1/agents",
        )

        tampered_ts = dict(base_hdrs)
        tampered_ts[HEADER_TIMESTAMP] = str(int(base_hdrs[HEADER_TIMESTAMP]) + 1)
        resp_ts = client.get("/api/v1/agents", headers=tampered_ts)
        assert resp_ts.status_code == 401
        assert resp_ts.json()["error"]["code"] == ErrorCode.INVALID_SIGNATURE

        tampered_nonce = dict(base_hdrs)
        tampered_nonce[HEADER_NONCE] = b64url_encode(secrets.token_bytes(16))
        resp_nonce = client.get("/api/v1/agents", headers=tampered_nonce)
        assert resp_nonce.status_code == 401
        assert resp_nonce.json()["error"]["code"] == ErrorCode.INVALID_SIGNATURE

        swapped_dev = dict(base_hdrs)
        swapped_dev[HEADER_DEVICE_ID] = dev_b
        resp_dev = client.get("/api/v1/agents", headers=swapped_dev)
        assert resp_dev.status_code == 401
        assert resp_dev.json()["error"]["code"] == ErrorCode.INVALID_SIGNATURE

        # 5. Future out-of-window timestamp (+120s) -> CLOCK_SKEW
        future_hdrs = _sign_headers(
            seed=seed_a,
            device_id=dev_a,
            method="GET",
            path_and_query="/api/v1/agents",
            timestamp=int(time.time()) + 120,
        )
        future_resp = client.get("/api/v1/agents", headers=future_hdrs)
        assert future_resp.status_code == 401
        assert future_resp.json()["error"]["code"] == ErrorCode.CLOCK_SKEW

        # 6. Revoking device A immediately blocks device A while device B stays active
        revoke_a_hdrs = _sign_headers(
            seed=seed_b,
            device_id=dev_b,
            method="POST",
            path_and_query=f"/api/v1/devices/{dev_a}/revoke",
        )
        assert client.post(f"/api/v1/devices/{dev_a}/revoke", headers=revoke_a_hdrs).status_code == 200

        a_after = _sign_headers(seed=seed_a, device_id=dev_a, method="GET", path_and_query="/api/v1/agents")
        a_resp = client.get("/api/v1/agents", headers=a_after)
        assert a_resp.status_code == 403
        assert a_resp.json()["error"]["code"] == ErrorCode.DEVICE_REVOKED

        b_after = _sign_headers(seed=seed_b, device_id=dev_b, method="GET", path_and_query="/api/v1/agents")
        assert client.get("/api/v1/agents", headers=b_after).status_code == 200
