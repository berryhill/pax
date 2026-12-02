"""Tests for Ed25519-authenticated media/glasses upload endpoint (#63)."""

from __future__ import annotations

import hashlib
import os
import secrets
import stat
import time
from pathlib import Path
from urllib.parse import urlencode

from fastapi.testclient import TestClient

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


def _pair_device(client: TestClient) -> tuple[bytes, str]:
    app = client.app
    session = create_pairing_session(
        identity=app.state.identity,
        registry=app.state.device_registry,
        bridge_name="media-bridge",
        bridge_url="https://bridge.example.ts.net:8765",
    )
    seed_raw = secrets.token_bytes(32)
    seed, pub = ed25519_keypair_from_seed(seed_raw)
    pub_b64 = b64url_encode(pub)
    dev_id = derive_device_id(pub)
    ts = int(time.time())
    nonce = b64url_encode(secrets.token_bytes(16))
    canonical = canonical_pair_request(
        device_id=dev_id,
        device_name="Pixel 9 Pro",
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
            "device_name": "Pixel 9 Pro",
            "pubkey": pub_b64,
            "token": session.payload.token,
            "timestamp": ts,
            "nonce": nonce,
            "signature": sig,
        },
    )
    assert resp.status_code == 200, resp.text
    return seed, dev_id


def _sign_request(
    *,
    seed: bytes,
    device_id: str,
    method: str,
    path_and_query: str,
    body: bytes,
) -> dict[str, str]:
    ts = int(time.time())
    nonce = b64url_encode(secrets.token_bytes(16))
    canonical = canonical_http_request(
        method=method.upper(),
        path_and_query=path_and_query,
        device_id=device_id,
        timestamp=ts,
        nonce=nonce,
        body_sha256=body_sha256_hex(body),
    )
    sig = ed25519_sign(seed, canonical.encode("utf-8"))
    return {
        HEADER_DEVICE_ID: device_id,
        HEADER_TIMESTAMP: str(ts),
        HEADER_NONCE: nonce,
        HEADER_SIGNATURE: sig,
    }


def _make_ed25519_only_app(tmp_path: Path):
    cfg = BridgeConfig(
        host="0.0.0.0",
        port=8765,
        bearer_token="",
        allow_legacy_bearer=False,
        bridge_name="media-bridge",
        data_dir=tmp_path / "data",
        enable_doer=False,
        enable_agy=False,
    )
    return create_app(cfg)


def test_media_upload_enforces_ed25519_auth(tmp_path: Path) -> None:
    app = _make_ed25519_only_app(tmp_path)
    sample_jpg = b"\xff\xd8\xff\xe0test-jpeg-bytes\xff\xd9"

    with TestClient(app) as client:
        seed, dev_id = _pair_device(client)

        # Missing auth -> 401
        unauth = client.post("/api/v1/media/upload?filename=cap1.jpg", content=sample_jpg)
        assert unauth.status_code == 401
        assert unauth.json()["error"]["code"] == ErrorCode.AUTH_HEADERS_MISSING

        # Tampered body after signing -> 401 INVALID_SIGNATURE
        path = "/api/v1/media/upload?filename=cap1.jpg"
        headers = _sign_request(seed=seed, device_id=dev_id, method="POST", path_and_query=path, body=sample_jpg)
        tampered = client.post(path, content=sample_jpg + b"tamper", headers=headers)
        assert tampered.status_code == 401
        assert tampered.json()["error"]["code"] == ErrorCode.INVALID_SIGNATURE

        # Revoked device -> 403 DEVICE_REVOKED
        app.state.device_registry.revoke_device(dev_id)
        headers2 = _sign_request(seed=seed, device_id=dev_id, method="POST", path_and_query=path, body=sample_jpg)
        revoked = client.post(path, content=sample_jpg, headers=headers2)
        assert revoked.status_code == 403
        assert revoked.json()["error"]["code"] == ErrorCode.DEVICE_REVOKED


def test_media_upload_sha256_verification_atomic_write_and_caption(tmp_path: Path) -> None:
    app = _make_ed25519_only_app(tmp_path)
    sample_jpg = b"\xff\xd8\xff\xe0rayban-photo-payload\xff\xd9"
    good_sha = hashlib.sha256(sample_jpg).hexdigest()
    wrong_sha = "0" * 64

    with TestClient(app) as client:
        seed, dev_id = _pair_device(client)

        # Mismatched expected SHA-256 -> 400 and nothing written
        bad_query = urlencode({"id": "glasses_bad1", "filename": "glasses_bad1.jpg", "sha256": wrong_sha})
        bad_path = f"/api/v1/media/upload?{bad_query}"
        bad_headers = _sign_request(
            seed=seed,
            device_id=dev_id,
            method="POST",
            path_and_query=bad_path,
            body=sample_jpg,
        )
        bad_resp = client.post(bad_path, content=sample_jpg, headers=bad_headers)
        assert bad_resp.status_code == 400
        assert "sha-256" in bad_resp.json()["detail"].lower()
        assert not (tmp_path / "data" / "captures" / "glasses_bad1.jpg").exists()

        # Malformed SHA-256 -> 400
        malformed_path = "/api/v1/media/upload?filename=glasses_bad2.jpg&sha256=not-a-hex-digest"
        malformed_headers = _sign_request(
            seed=seed,
            device_id=dev_id,
            method="POST",
            path_and_query=malformed_path,
            body=sample_jpg,
        )
        assert client.post(malformed_path, content=sample_jpg, headers=malformed_headers).status_code == 400

        # Valid upload with SHA-256 and caption -> 201, atomic write, 0700 dir / 0600 files
        ok_query = urlencode(
            {
                "id": "glasses_abc123",
                "filename": "glasses_abc123.jpg",
                "sha256": good_sha,
                "caption": "Check this whiteboard diagram",
            }
        )
        ok_path = f"/api/v1/media/upload?{ok_query}"
        ok_headers = {
            **_sign_request(
                seed=seed,
                device_id=dev_id,
                method="POST",
                path_and_query=ok_path,
                body=sample_jpg,
            ),
            "Content-Type": "image/jpeg",
        }
        ok_resp = client.post(ok_path, content=sample_jpg, headers=ok_headers)
        assert ok_resp.status_code == 201, ok_resp.text
        body = ok_resp.json()
        assert body["id"] == "glasses_abc123"
        assert body["filename"] == "glasses_abc123.jpg"
        assert body["caption_filename"] == "glasses_abc123.txt"
        assert body["sha256"] == good_sha
        assert body["size_bytes"] == len(sample_jpg)
        assert body["stored_at"].endswith("Z")

        captures_dir = tmp_path / "data" / "captures"
        assert stat.S_IMODE(os.stat(captures_dir).st_mode) == 0o700
        stored_img = captures_dir / "glasses_abc123.jpg"
        stored_txt = captures_dir / "glasses_abc123.txt"
        assert stored_img.read_bytes() == sample_jpg
        assert stored_txt.read_text(encoding="utf-8") == "Check this whiteboard diagram"
        assert stat.S_IMODE(os.stat(stored_img).st_mode) == 0o600
        assert stat.S_IMODE(os.stat(stored_txt).st_mode) == 0o600
        # No leftover .tmp files
        assert not [p for p in captures_dir.iterdir() if p.name.endswith(".tmp")]


def test_media_upload_rejects_invalid_filenames_and_path_traversal(tmp_path: Path) -> None:
    app = _make_ed25519_only_app(tmp_path)
    sample_jpg = b"\xff\xd8\xff\xe0bytes\xff\xd9"

    with TestClient(app) as client:
        seed, dev_id = _pair_device(client)

        for bad_name in (
            "../escape.jpg",
            "..\\escape.jpg",
            "/etc/passwd",
            "nested/photo.jpg",
            ".hidden.jpg",
            "foo..bar.jpg",
            "bad name with spaces.jpg",
        ):
            q = urlencode({"filename": bad_name})
            path = f"/api/v1/media/upload?{q}"
            headers = _sign_request(
                seed=seed,
                device_id=dev_id,
                method="POST",
                path_and_query=path,
                body=sample_jpg,
            )
            resp = client.post(path, content=sample_jpg, headers=headers)
            assert resp.status_code == 400, f"Expected 400 for {bad_name!r}, got {resp.status_code}"

        # Empty body rejected
        empty_path = "/api/v1/media/upload?filename=empty.jpg"
        empty_headers = _sign_request(
            seed=seed,
            device_id=dev_id,
            method="POST",
            path_and_query=empty_path,
            body=b"",
        )
        assert client.post(empty_path, content=b"", headers=empty_headers).status_code == 400

        # Alias route /api/v1/glasses/captures works identically
        alias_path = "/api/v1/glasses/captures?id=cap_alias1&filename=cap_alias1.jpg"
        alias_headers = _sign_request(
            seed=seed,
            device_id=dev_id,
            method="POST",
            path_and_query=alias_path,
            body=sample_jpg,
        )
        alias_resp = client.post(alias_path, content=sample_jpg, headers=alias_headers)
        assert alias_resp.status_code == 201
        assert (tmp_path / "data" / "captures" / "cap_alias1.jpg").read_bytes() == sample_jpg
