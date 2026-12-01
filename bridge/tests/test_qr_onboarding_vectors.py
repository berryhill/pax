"""Cross-language golden test vector verification for Pax QR Onboarding Protocol v1."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from fleet_bridge.protocol import (
    EMPTY_BODY_SHA256,
    ErrorCode,
    PairingPayload,
    ProtocolError,
    b64url_decode,
    b64url_encode,
    body_sha256_hex,
    canonical_http_request,
    canonical_pair_request,
    canonical_pair_response,
    decode_pairing_uri,
    derive_bridge_id,
    derive_device_id,
    ed25519_keypair_from_seed,
    ed25519_sign,
    ed25519_verify,
    encode_pairing_payload_json,
    encode_pairing_uri,
    normalize_path_and_query,
    token_sha256_hex,
)

VECTORS_PATH = (
    Path(__file__).resolve().parents[2] / "docs" / "test-vectors" / "qr-onboarding-v1.json"
)


@pytest.fixture(scope="module")
def vectors() -> dict:
    assert VECTORS_PATH.exists(), f"Missing golden vectors file: {VECTORS_PATH}"
    return json.loads(VECTORS_PATH.read_text(encoding="utf-8"))


def test_keypair_and_id_derivation(vectors: dict) -> None:
    assert vectors["constants"]["empty_body_sha256_hex"] == EMPTY_BODY_SHA256

    for role in ("bridge", "device", "other"):
        entry = vectors["keys"][role]
        seed = bytes.fromhex(entry["seed_hex"])
        derived_seed, pub = ed25519_keypair_from_seed(seed)
        assert derived_seed == seed
        assert pub.hex() == entry["pubkey_hex"]
        assert b64url_encode(pub) == entry["pubkey_b64url"]
        assert b64url_decode(entry["pubkey_b64url"]) == pub
        if "bridge_id" in entry:
            assert derive_bridge_id(pub) == entry["bridge_id"]
        if "device_id" in entry:
            assert derive_device_id(pub) == entry["device_id"]


def test_qr_pairing_minimal_and_bootstrap_vectors(vectors: dict) -> None:
    qr = vectors["qr_pairing"]
    minimal = qr["minimal_no_gemini_key"]
    p = minimal["payload"]

    assert "bootstrap" not in p
    assert token_sha256_hex(p["token"]) == qr["token_sha256_hex"]

    payload_obj = PairingPayload(
        v=p["v"],
        bridge_id=p["bridge_id"],
        name=p["name"],
        url=p["url"],
        pubkey=p["pubkey"],
        token=p["token"],
        exp=p["exp"],
        bootstrap=None,
    )
    assert encode_pairing_payload_json(payload_obj) == minimal["compact_json"]
    assert encode_pairing_uri(payload_obj) == minimal["uri"]

    decoded_uri = decode_pairing_uri(minimal["uri"])
    assert decoded_uri == payload_obj
    assert decoded_uri.bootstrap is None

    # Raw compact JSON fallback also decodes cleanly
    decoded_raw = decode_pairing_uri(minimal["compact_json"])
    assert decoded_raw == payload_obj

    # Forward-compatibility: unknown top-level fields (e.g. future browser-extension hints) are ignored
    extended_dict = dict(p)
    extended_dict["future_capability"] = "browser_extension_ws"
    extended_decoded = decode_pairing_uri(json.dumps(extended_dict, separators=(",", ":")))
    assert extended_decoded == payload_obj

    # Optional initial-bootstrap variant
    boot = qr["optional_initial_bootstrap"]
    bp = boot["payload"]
    boot_obj = PairingPayload(
        v=bp["v"],
        bridge_id=bp["bridge_id"],
        name=bp["name"],
        url=bp["url"],
        pubkey=bp["pubkey"],
        token=bp["token"],
        exp=bp["exp"],
        bootstrap=bp["bootstrap"],
    )
    assert encode_pairing_payload_json(boot_obj) == boot["compact_json"]
    assert encode_pairing_uri(boot_obj) == boot["uri"]
    assert decode_pairing_uri(boot["uri"]) == boot_obj


def test_qr_pairing_negative_validation(vectors: dict) -> None:
    base = dict(vectors["qr_pairing"]["minimal_no_gemini_key"]["payload"])

    # Unsupported version
    bad_ver = dict(base, v=2)
    with pytest.raises(ProtocolError) as exc_info:
        decode_pairing_uri(json.dumps(bad_ver))
    assert exc_info.value.code == ErrorCode.UNSUPPORTED_VERSION

    # Mismatched bridge_id (MITM / spoofed fingerprint)
    bad_id = dict(base, bridge_id=vectors["keys"]["other"]["bridge_id"])
    with pytest.raises(ProtocolError) as exc_info:
        decode_pairing_uri(json.dumps(bad_id))
    assert exc_info.value.code == ErrorCode.BRIDGE_IDENTITY_MISMATCH

    # Trailing slash in URL
    bad_url = dict(base, url=base["url"] + "/")
    with pytest.raises(ProtocolError) as exc_info:
        decode_pairing_uri(json.dumps(bad_url))
    assert exc_info.value.code == ErrorCode.MALFORMED_PAYLOAD

    # Newline injection in name
    bad_name = dict(base, name="workstation\ninjected")
    with pytest.raises(ProtocolError) as exc_info:
        decode_pairing_uri(json.dumps(bad_name))
    assert exc_info.value.code == ErrorCode.MALFORMED_PAYLOAD


def test_pair_complete_handshake_vectors(vectors: dict) -> None:
    bridge_seed = bytes.fromhex(vectors["keys"]["bridge"]["seed_hex"])
    bridge_pub = bytes.fromhex(vectors["keys"]["bridge"]["pubkey_hex"])
    device_seed = bytes.fromhex(vectors["keys"]["device"]["seed_hex"])
    device_pub = bytes.fromhex(vectors["keys"]["device"]["pubkey_hex"])
    other_pub = bytes.fromhex(vectors["keys"]["other"]["pubkey_hex"])

    req = vectors["pair_complete_handshake"]["request"]
    req_canonical = canonical_pair_request(
        device_id=req["device_id"],
        device_name=req["device_name"],
        pubkey=req["pubkey"],
        token=req["token"],
        timestamp=req["timestamp"],
        nonce=req["nonce"],
    )
    assert req_canonical == req["canonical_string"]
    req_sig = ed25519_sign(device_seed, req_canonical.encode("utf-8"))
    assert req_sig == req["signature_b64url"]
    assert ed25519_verify(device_pub, req_canonical.encode("utf-8"), req_sig)
    assert not ed25519_verify(other_pub, req_canonical.encode("utf-8"), req_sig)
    assert not ed25519_verify(device_pub, (req_canonical + "x").encode("utf-8"), req_sig)

    resp = vectors["pair_complete_handshake"]["response"]
    resp_canonical = canonical_pair_response(
        bridge_id=resp["bridge_id"],
        device_id=resp["device_id"],
        paired_at=resp["paired_at"],
        bridge_name=resp["bridge_name"],
        bridge_version=resp["bridge_version"],
        runtimes=resp["runtimes"],
    )
    assert resp_canonical == resp["canonical_string"]
    resp_sig = ed25519_sign(bridge_seed, resp_canonical.encode("utf-8"))
    assert resp_sig == resp["signature_b64url"]
    assert ed25519_verify(bridge_pub, resp_canonical.encode("utf-8"), resp_sig)
    # MITM check: wrong bridge pubkey must fail confirmation verification
    assert not ed25519_verify(other_pub, resp_canonical.encode("utf-8"), resp_sig)


def test_http_and_mcp_request_signing_vectors(vectors: dict) -> None:
    device_seed = bytes.fromhex(vectors["keys"]["device"]["seed_hex"])
    device_pub = bytes.fromhex(vectors["keys"]["device"]["pubkey_hex"])
    other_pub = bytes.fromhex(vectors["keys"]["other"]["pubkey_hex"])

    for case in vectors["http_requests"]:
        path_and_query = normalize_path_and_query(case["path"], case["query"] or None)
        assert path_and_query == case["normalized_path_and_query"], case["id"]

        body_hash = body_sha256_hex(case["body_utf8"].encode("utf-8"))
        assert body_hash == case["body_sha256_hex"], case["id"]

        canonical = canonical_http_request(
            method=case["method"],
            path_and_query=path_and_query,
            device_id=case["headers"]["X-Pax-Device-Id"],
            timestamp=case["headers"]["X-Pax-Timestamp"],
            nonce=case["headers"]["X-Pax-Nonce"],
            body_sha256=body_hash,
        )
        assert canonical == case["canonical_string"], case["id"]

        sig = ed25519_sign(device_seed, canonical.encode("utf-8"))
        assert sig == case["signature_b64url"], case["id"]
        assert sig == case["headers"]["X-Pax-Signature"], case["id"]
        assert ed25519_verify(device_pub, canonical.encode("utf-8"), sig), case["id"]
        assert not ed25519_verify(other_pub, canonical.encode("utf-8"), sig), case["id"]

        # Tampered path must fail verification
        tampered = canonical_http_request(
            method=case["method"],
            path_and_query=path_and_query + "_tampered",
            device_id=case["headers"]["X-Pax-Device-Id"],
            timestamp=case["headers"]["X-Pax-Timestamp"],
            nonce=case["headers"]["X-Pax-Nonce"],
            body_sha256=body_hash,
        )
        assert not ed25519_verify(device_pub, tampered.encode("utf-8"), sig), case["id"]
