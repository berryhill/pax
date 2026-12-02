"""Tests for bridge Ed25519 identity, SQLite device registry, POST /pair/complete, and pairing CLI (#36)."""

from __future__ import annotations

import json
import os
import secrets
import sqlite3
import stat
import threading
import time
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from fleet_bridge.cli import main as cli_main
from fleet_bridge.config import BridgeConfig
from fleet_bridge.device_registry import DeviceRegistry
from fleet_bridge.identity import load_or_create_bridge_identity
from fleet_bridge.pairing import create_pairing_session, render_qr_terminal
from fleet_bridge.protocol import (
    ErrorCode,
    ProtocolError,
    b64url_encode,
    canonical_pair_request,
    canonical_pair_response,
    decode_pairing_uri,
    derive_bridge_id,
    derive_device_id,
    ed25519_keypair_from_seed,
    ed25519_sign,
    ed25519_verify,
)
from fleet_bridge.server import create_app


def _make_device_keypair() -> tuple[bytes, bytes, str, str]:
    seed = secrets.token_bytes(32)
    raw_seed, pub = ed25519_keypair_from_seed(seed)
    pub_b64 = b64url_encode(pub)
    dev_id = derive_device_id(pub)
    return raw_seed, pub, pub_b64, dev_id


def _build_signed_pair_request(
    *,
    token: str,
    device_name: str = "Pixel 9 Pro",
    timestamp: int | None = None,
    client_type: str | None = None,
    seed: bytes | None = None,
) -> tuple[dict, bytes, str]:
    if seed is None:
        raw_seed, _, pub_b64, dev_id = _make_device_keypair()
    else:
        raw_seed, pub = ed25519_keypair_from_seed(seed)
        pub_b64 = b64url_encode(pub)
        dev_id = derive_device_id(pub)

    ts = int(time.time()) if timestamp is None else int(timestamp)
    nonce = b64url_encode(secrets.token_bytes(16))
    canonical = canonical_pair_request(
        device_id=dev_id,
        device_name=device_name,
        pubkey=pub_b64,
        token=token,
        timestamp=ts,
        nonce=nonce,
    )
    sig = ed25519_sign(raw_seed, canonical.encode("utf-8"))
    body: dict = {
        "v": 1,
        "device_id": dev_id,
        "device_name": device_name,
        "pubkey": pub_b64,
        "token": token,
        "timestamp": ts,
        "nonce": nonce,
        "signature": sig,
    }
    if client_type is not None:
        body["client_type"] = client_type
    return body, raw_seed, dev_id


def test_bridge_identity_persists_with_0600_permissions(tmp_path: Path) -> None:
    data_dir = tmp_path / "pax-data"
    id1 = load_or_create_bridge_identity(data_dir)

    assert id1.key_path.is_file()
    assert stat.S_IMODE(os.stat(data_dir).st_mode) == 0o700
    assert stat.S_IMODE(os.stat(id1.key_path).st_mode) == 0o600
    assert id1.bridge_id == derive_bridge_id(id1.pubkey)
    assert id1.bridge_id.startswith("brg_")
    assert len(id1.bridge_id) == 20
    assert len(id1.pubkey) == 32
    assert id1.seed.hex() not in repr(id1)

    # Reload returns identical identity.
    id2 = load_or_create_bridge_identity(data_dir)
    assert id2.bridge_id == id1.bridge_id
    assert id2.pubkey == id1.pubkey
    assert id2.seed == id1.seed


def test_device_registry_wal_mode_and_token_hashing(tmp_path: Path) -> None:
    registry = DeviceRegistry(tmp_path)
    try:
        mode = sqlite3.connect(registry.db_path).execute("PRAGMA journal_mode").fetchone()[0]
        assert str(mode).lower() == "wal"
        assert stat.S_IMODE(os.stat(registry.db_path).st_mode) == 0o600

        minted = registry.mint_pairing_token(ttl_seconds=300, now=1_700_000_000)
        assert len(minted.token) == 32
        assert minted.expires_at == 1_700_000_300

        # Plaintext token must never appear in SQLite.
        conn = sqlite3.connect(registry.db_path)
        rows = conn.execute("SELECT token_hash FROM pairing_tokens").fetchall()
        conn.close()
        assert rows == [(minted.token_hash,)]
        assert minted.token != minted.token_hash
    finally:
        registry.close()


def test_device_registry_token_expiry_reuse_and_atomic_concurrency(tmp_path: Path) -> None:
    registry = DeviceRegistry(tmp_path)
    try:
        # Unknown token
        _, _, pub_b64, dev_id = _make_device_keypair()
        with pytest.raises(ProtocolError) as exc_unknown:
            registry.consume_token_and_register_device(
                token="nonexistent-token-value-12345678",
                device_id=dev_id,
                device_name="Phone A",
                public_key=pub_b64,
                now=1_700_000_010,
            )
        assert exc_unknown.value.code == ErrorCode.PAIRING_TOKEN_UNKNOWN

        # Expired token
        expired = registry.mint_pairing_token(ttl_seconds=60, now=1_700_000_000)
        with pytest.raises(ProtocolError) as exc_expired:
            registry.consume_token_and_register_device(
                token=expired.token,
                device_id=dev_id,
                device_name="Phone A",
                public_key=pub_b64,
                now=1_700_000_061,
            )
        assert exc_expired.value.code == ErrorCode.PAIRING_TOKEN_EXPIRED

        # Atomic concurrent consumption: only 1 of 6 threads may win.
        shared = registry.mint_pairing_token(ttl_seconds=300, now=1_700_000_000)
        barrier = threading.Barrier(6)
        results: list[str] = []
        results_lock = threading.Lock()

        def worker(idx: int) -> None:
            _, _, p_b64, d_id = _make_device_keypair()
            barrier.wait()
            try:
                registry.consume_token_and_register_device(
                    token=shared.token,
                    device_id=d_id,
                    device_name=f"Device-{idx}",
                    public_key=p_b64,
                    now=1_700_000_010,
                )
                outcome = "ok"
            except ProtocolError as err:
                outcome = err.code
            with results_lock:
                results.append(outcome)

        threads = [threading.Thread(target=worker, args=(i,)) for i in range(6)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()

        assert results.count("ok") == 1
        assert results.count(ErrorCode.PAIRING_TOKEN_USED) == 5
    finally:
        registry.close()


def test_pair_complete_mutual_handshake_and_error_cases(tmp_path: Path) -> None:
    cfg = BridgeConfig(
        host="127.0.0.1",
        port=8765,
        bearer_token="test-secret",
        bridge_name="workstation-alpha",
        public_url="https://workstation.example.ts.net:8765",
        data_dir=tmp_path,
        enable_agy=True,
    )
    app = create_app(cfg)
    auth_headers = {"Authorization": "Bearer test-secret"}

    with TestClient(app) as client:
        identity = app.state.identity
        registry = app.state.device_registry

        # /health exposes bridge_id and paired_devices count
        health = client.get("/health").json()
        assert health["bridge_id"] == identity.bridge_id
        assert health["bridge_name"] == "workstation-alpha"
        assert health["paired_devices"] == 0

        # Mint a pairing session
        session = create_pairing_session(
            identity=identity,
            registry=registry,
            bridge_name="workstation-alpha",
            bridge_url="https://workstation.example.ts.net:8765",
        )
        decoded = decode_pairing_uri(session.uri)
        assert decoded.bridge_id == identity.bridge_id
        assert decoded.bootstrap is None

        # Invalid device signature must fail with 401 INVALID_SIGNATURE and NOT consume token.
        bad_sig_body, _, _ = _build_signed_pair_request(token=decoded.token)
        bad_sig_body["signature"] = b64url_encode(b"\x00" * 64)
        resp = client.post("/pair/complete", json=bad_sig_body)
        assert resp.status_code == 401
        assert resp.json()["error"]["code"] == ErrorCode.INVALID_SIGNATURE

        # Clock skew > 60s must fail with 401 CLOCK_SKEW and NOT consume token.
        skew_body, _, _ = _build_signed_pair_request(
            token=decoded.token,
            timestamp=int(time.time()) - 120,
        )
        resp = client.post("/pair/complete", json=skew_body)
        assert resp.status_code == 401
        assert resp.json()["error"]["code"] == ErrorCode.CLOCK_SKEW

        # Unsupported version -> 400 UNSUPPORTED_VERSION
        bad_ver, _, _ = _build_signed_pair_request(token=decoded.token)
        bad_ver["v"] = 2
        resp = client.post("/pair/complete", json=bad_ver)
        assert resp.status_code == 400
        assert resp.json()["error"]["code"] == ErrorCode.UNSUPPORTED_VERSION

        # Unknown pairing token -> 401 PAIRING_TOKEN_UNKNOWN
        unknown_body, _, _ = _build_signed_pair_request(token="unknown-token-value-1234567890ab")
        resp = client.post("/pair/complete", json=unknown_body)
        assert resp.status_code == 401
        assert resp.json()["error"]["code"] == ErrorCode.PAIRING_TOKEN_UNKNOWN

        # Expired pairing token -> 410 PAIRING_TOKEN_EXPIRED
        expired_session = create_pairing_session(
            identity=identity,
            registry=registry,
            bridge_name="workstation-alpha",
            bridge_url="https://workstation.example.ts.net:8765",
            ttl_seconds=60,
            now=int(time.time()) - 400,
        )
        expired_body, _, _ = _build_signed_pair_request(token=expired_session.payload.token)
        resp = client.post("/pair/complete", json=expired_body)
        assert resp.status_code == 410
        assert resp.json()["error"]["code"] == ErrorCode.PAIRING_TOKEN_EXPIRED

        # Valid mutual registration handshake -> 200 with bridge-signed confirmation
        good_body, _, dev_id_1 = _build_signed_pair_request(
            token=decoded.token,
            device_name="Pixel 9 Pro",
        )
        resp = client.post("/pair/complete", json=good_body)
        assert resp.status_code == 200
        conf = resp.json()
        assert conf["v"] == 1
        assert conf["bridge_id"] == identity.bridge_id
        assert conf["device_id"] == dev_id_1
        assert conf["bridge_name"] == "workstation-alpha"
        assert conf["runtimes"] == ["agy", "hermes"]

        # Verify bridge confirmation signature using the QR-scanned bridge pubkey
        canonical_resp = canonical_pair_response(
            bridge_id=conf["bridge_id"],
            device_id=conf["device_id"],
            paired_at=conf["paired_at"],
            bridge_name=conf["bridge_name"],
            bridge_version=conf["bridge_version"],
            runtimes=conf["runtimes"],
        )
        assert ed25519_verify(identity.pubkey, canonical_resp.encode("utf-8"), conf["signature"])

        # Reusing the same token must fail with 409 PAIRING_TOKEN_USED
        reuse_body, _, _ = _build_signed_pair_request(token=decoded.token)
        resp = client.post("/pair/complete", json=reuse_body)
        assert resp.status_code == 409
        assert resp.json()["error"]["code"] == ErrorCode.PAIRING_TOKEN_USED

        # Second device (e.g., browser_extension) can pair concurrently with a fresh token
        session2 = create_pairing_session(
            identity=identity,
            registry=registry,
            bridge_name="workstation-alpha",
            bridge_url="https://workstation.example.ts.net:8765",
        )
        body2, _, dev_id_2 = _build_signed_pair_request(
            token=session2.payload.token,
            device_name="Chrome Extension",
            client_type="browser_extension",
        )
        resp2 = client.post("/pair/complete", json=body2)
        assert resp2.status_code == 200

        # Management endpoints require auth
        assert client.get("/api/v1/devices").status_code == 401

        # List devices
        listed = client.get("/api/v1/devices", headers=auth_headers)
        assert listed.status_code == 200
        devices = listed.json()["devices"]
        assert len(devices) == 2
        by_id = {d["device_id"]: d for d in devices}
        assert by_id[dev_id_1]["client_type"] == "android"
        assert by_id[dev_id_2]["client_type"] == "browser_extension"

        # Rename device
        renamed = client.patch(
            f"/api/v1/devices/{dev_id_1}",
            headers=auth_headers,
            json={"name": "Work Phone"},
        )
        assert renamed.status_code == 200
        assert renamed.json()["device"]["name"] == "Work Phone"

        # Revoke device
        revoked = client.post(f"/api/v1/devices/{dev_id_2}/revoke", headers=auth_headers)
        assert revoked.status_code == 200
        assert revoked.json()["revoked"] is True
        assert revoked.json()["device"]["revoked_at"] is not None

        # Active-only listing excludes revoked device
        active_only = client.get(
            "/api/v1/devices?include_revoked=false",
            headers=auth_headers,
        ).json()["devices"]
        assert [d["device_id"] for d in active_only] == [dev_id_1]
        assert client.get("/health").json()["paired_devices"] == 1


def test_cli_pair_and_device_management_without_gemini_key(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    monkeypatch.setattr("fleet_bridge.config._load_dotenv_if_present", lambda: None)
    monkeypatch.setenv("FLEET_DATA_DIR", str(tmp_path))
    monkeypatch.delenv("GEMINI_API_KEY", raising=False)
    monkeypatch.delenv("GOOGLE_API_KEY", raising=False)
    monkeypatch.delenv("FLEET_BEARER_TOKEN", raising=False)

    # 1. `pax-bridge pair` renders Unicode QR + fallback URI without needing a Gemini API key
    cli_main(
        [
            "pair",
            "--url",
            "https://workstation.example.ts.net:8765",
            "--name",
            "dev-box",
            "--ttl",
            "300",
        ]
    )
    out = capsys.readouterr().out
    assert "Pax Bridge Pairing — dev-box (brg_" in out
    assert "pax://pair?d=" in out
    # Unicode half-block characters rendered
    assert any(ch in out for ch in ("█", "▀", "▄"))

    uri_line = [line.strip() for line in out.splitlines() if line.strip().startswith("pax://pair?d=")][0]
    payload = decode_pairing_uri(uri_line)
    assert payload.name == "dev-box"
    assert payload.url == "https://workstation.example.ts.net:8765"
    assert payload.bootstrap is None

    # Register a device using the CLI-minted token via the registry
    registry = DeviceRegistry(tmp_path)
    try:
        _, _, pub_b64, dev_id = _make_device_keypair()
        registry.consume_token_and_register_device(
            token=payload.token,
            device_id=dev_id,
            device_name="Pixel 9",
            public_key=pub_b64,
        )
    finally:
        registry.close()

    # 2. `pax-bridge devices list --json`
    cli_main(["devices", "list", "--json"])
    listed = json.loads(capsys.readouterr().out)
    assert len(listed["devices"]) == 1
    assert listed["devices"][0]["device_id"] == dev_id
    assert listed["devices"][0]["name"] == "Pixel 9"

    # 3. `pax-bridge devices rename`
    cli_main(["devices", "rename", dev_id, "Pixel 9 Pro"])
    assert "Renamed device" in capsys.readouterr().out

    # 4. `pax-bridge devices revoke`
    cli_main(["devices", "revoke", dev_id])
    assert "Revoked device" in capsys.readouterr().out

    # 5. `pax-bridge devices list --active-only --json` is now empty
    cli_main(["devices", "list", "--active-only", "--json"])
    active = json.loads(capsys.readouterr().out)
    assert active["devices"] == []


def test_render_qr_terminal_compact_and_inverted() -> None:
    qr_normal = render_qr_terminal("pax://pair?d=eyJ2IjoxfQ", invert=False)
    qr_inverted = render_qr_terminal("pax://pair?d=eyJ2IjoxfQ", invert=True)
    lines = qr_normal.splitlines()
    assert len(lines) >= 10
    assert len({len(line) for line in lines}) == 1
    assert qr_normal != qr_inverted
