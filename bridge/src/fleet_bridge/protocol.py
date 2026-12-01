"""Canonical protocol contract for Pax Secure QR Onboarding & Ed25519 Mutual Auth (v1).

Specification: docs/qr-onboarding-protocol.md
Golden test vectors: docs/test-vectors/qr-onboarding-v1.json
"""

from __future__ import annotations

import base64
import hashlib
import json
import re
from dataclasses import dataclass
from typing import Any, Sequence
from urllib.parse import parse_qs, urlparse

from cryptography.exceptions import InvalidSignature
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric.ed25519 import (
    Ed25519PrivateKey,
    Ed25519PublicKey,
)

PROTOCOL_VERSION = 1

HEADER_DEVICE_ID = "X-Pax-Device-Id"
HEADER_TIMESTAMP = "X-Pax-Timestamp"
HEADER_NONCE = "X-Pax-Nonce"
HEADER_SIGNATURE = "X-Pax-Signature"

MAX_TIMESTAMP_SKEW_SECONDS = 60
NONCE_REPLAY_TTL_SECONDS = 180
DEFAULT_PAIRING_TTL_SECONDS = 300

EMPTY_BODY_SHA256 = "e3b0c44298fc1c149afbf4c8996fb92427ae41e4649b934ca495991b7852b855"

PAIR_URI_SCHEME = "pax"
PAIR_URI_HOST = "pair"
PAIR_URI_PREFIX = "pax://pair?d="

DOMAIN_PAIR_REQUEST = "pax-pair-request-v1"
DOMAIN_PAIR_RESPONSE = "pax-pair-response-v1"
DOMAIN_HTTP_REQUEST = "pax-http-v1"

DEFAULT_CLIENT_TYPE = "android"

_DEVICE_ID_RE = re.compile(r"^[A-Za-z0-9._-]{4,64}$")
_NONCE_RE = re.compile(r"^[A-Za-z0-9._-]{16,64}$")
_B64URL_RE = re.compile(r"^[A-Za-z0-9_-]+$")


class ErrorCode:
    UNSUPPORTED_VERSION = "UNSUPPORTED_VERSION"
    MALFORMED_PAYLOAD = "MALFORMED_PAYLOAD"
    AUTH_HEADERS_MISSING = "AUTH_HEADERS_MISSING"
    PAIRING_TOKEN_UNKNOWN = "PAIRING_TOKEN_UNKNOWN"
    PAIRING_TOKEN_EXPIRED = "PAIRING_TOKEN_EXPIRED"
    PAIRING_TOKEN_USED = "PAIRING_TOKEN_USED"
    UNKNOWN_DEVICE = "UNKNOWN_DEVICE"
    DEVICE_REVOKED = "DEVICE_REVOKED"
    CLOCK_SKEW = "CLOCK_SKEW"
    NONCE_REPLAYED = "NONCE_REPLAYED"
    INVALID_SIGNATURE = "INVALID_SIGNATURE"
    BRIDGE_IDENTITY_MISMATCH = "BRIDGE_IDENTITY_MISMATCH"


class ProtocolError(ValueError):
    """Structured protocol validation error with a canonical ErrorCode."""

    def __init__(self, code: str, message: str) -> None:
        super().__init__(message)
        self.code = code
        self.message = message


def b64url_encode(data: bytes) -> str:
    """Encode raw bytes using unpadded RFC 4648 §5 Base64url."""
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode("ascii")


def b64url_decode(encoded: str) -> bytes:
    """Decode an unpadded RFC 4648 §5 Base64url string."""
    if not isinstance(encoded, str) or not encoded or "=" in encoded:
        raise ProtocolError(ErrorCode.MALFORMED_PAYLOAD, "Expected non-empty unpadded base64url string.")
    if not _B64URL_RE.match(encoded):
        raise ProtocolError(ErrorCode.MALFORMED_PAYLOAD, "Invalid characters in base64url string.")
    rem = len(encoded) % 4
    if rem == 1:
        raise ProtocolError(ErrorCode.MALFORMED_PAYLOAD, "Invalid base64url length.")
    padded = encoded + ("=" * ((4 - rem) % 4))
    try:
        return base64.urlsafe_b64decode(padded.encode("ascii"))
    except Exception as exc:
        raise ProtocolError(ErrorCode.MALFORMED_PAYLOAD, f"Invalid base64url encoding: {exc}") from exc


def sha256_hex(data: bytes) -> str:
    """Return the lowercase 64-char hex SHA-256 digest of data."""
    return hashlib.sha256(data).hexdigest()


def body_sha256_hex(body: bytes | None) -> str:
    """Return lowercase hex SHA-256 digest of raw HTTP body (empty-body hash if None/empty)."""
    if not body:
        return EMPTY_BODY_SHA256
    return sha256_hex(body)


def token_sha256_hex(token: str) -> str:
    """Return lowercase hex SHA-256 digest of a UTF-8 pairing token."""
    return sha256_hex(token.encode("utf-8"))


def derive_bridge_id(pubkey_bytes: bytes) -> str:
    """Derive deterministic bridge_id ('brg_' + 16 lowercase hex chars) from 32-byte Ed25519 pubkey."""
    if len(pubkey_bytes) != 32:
        raise ProtocolError(ErrorCode.MALFORMED_PAYLOAD, "Ed25519 public key must be exactly 32 bytes.")
    return f"brg_{sha256_hex(pubkey_bytes)[:16]}"


def derive_device_id(pubkey_bytes: bytes) -> str:
    """Derive recommended device_id ('dev_' + 16 lowercase hex chars) from 32-byte Ed25519 pubkey."""
    if len(pubkey_bytes) != 32:
        raise ProtocolError(ErrorCode.MALFORMED_PAYLOAD, "Ed25519 public key must be exactly 32 bytes.")
    return f"dev_{sha256_hex(pubkey_bytes)[:16]}"


def ed25519_keypair_from_seed(seed_bytes: bytes) -> tuple[bytes, bytes]:
    """Derive (32-byte seed, 32-byte public key) from a 32-byte Ed25519 private seed."""
    if len(seed_bytes) != 32:
        raise ProtocolError(ErrorCode.MALFORMED_PAYLOAD, "Ed25519 private seed must be exactly 32 bytes.")
    priv = Ed25519PrivateKey.from_private_bytes(seed_bytes)
    pub_bytes = priv.public_key().public_bytes(
        encoding=serialization.Encoding.Raw,
        format=serialization.PublicFormat.Raw,
    )
    return seed_bytes, pub_bytes


def ed25519_sign(seed_bytes: bytes, message: bytes) -> str:
    """Sign message bytes with a 32-byte Ed25519 private seed; return unpadded base64url signature."""
    if len(seed_bytes) != 32:
        raise ProtocolError(ErrorCode.MALFORMED_PAYLOAD, "Ed25519 private seed must be exactly 32 bytes.")
    priv = Ed25519PrivateKey.from_private_bytes(seed_bytes)
    return b64url_encode(priv.sign(message))


def ed25519_verify(pubkey_bytes: bytes, message: bytes, signature_b64url: str) -> bool:
    """Verify an unpadded base64url Ed25519 signature over message bytes."""
    if len(pubkey_bytes) != 32:
        return False
    try:
        sig_bytes = b64url_decode(signature_b64url)
    except ProtocolError:
        return False
    if len(sig_bytes) != 64:
        return False
    try:
        pub = Ed25519PublicKey.from_public_bytes(pubkey_bytes)
        pub.verify(sig_bytes, message)
        return True
    except (InvalidSignature, ValueError):
        return False


def _validate_single_line(value: str, field_name: str, max_len: int | None = None) -> str:
    if not isinstance(value, str) or not value:
        raise ProtocolError(ErrorCode.MALFORMED_PAYLOAD, f"{field_name} must be a non-empty string.")
    if "\n" in value or "\r" in value:
        raise ProtocolError(ErrorCode.MALFORMED_PAYLOAD, f"{field_name} must not contain CR or LF.")
    if max_len is not None and len(value) > max_len:
        raise ProtocolError(ErrorCode.MALFORMED_PAYLOAD, f"{field_name} exceeds maximum length of {max_len}.")
    return value


def validate_device_id(device_id: str) -> str:
    if not isinstance(device_id, str) or not _DEVICE_ID_RE.match(device_id):
        raise ProtocolError(
            ErrorCode.MALFORMED_PAYLOAD,
            "device_id must be 4-64 ASCII characters matching [A-Za-z0-9._-].",
        )
    return device_id


def validate_nonce(nonce: str) -> str:
    if not isinstance(nonce, str) or not _NONCE_RE.match(nonce):
        raise ProtocolError(
            ErrorCode.MALFORMED_PAYLOAD,
            "nonce must be 16-64 ASCII characters matching [A-Za-z0-9._-].",
        )
    return nonce


def normalize_path_and_query(path: str, query: str | None = None) -> str:
    """Normalize HTTP request path and optional raw query string per protocol section 5.2."""
    normalized_path = path if path else "/"
    if not normalized_path.startswith("/"):
        normalized_path = "/" + normalized_path
    if query:
        return f"{normalized_path}?{query}"
    return normalized_path


@dataclass(frozen=True)
class PairingPayload:
    v: int
    bridge_id: str
    name: str
    url: str
    pubkey: str
    token: str
    exp: int
    bootstrap: dict[str, Any] | None = None

    def to_dict(self) -> dict[str, Any]:
        data: dict[str, Any] = {
            "v": self.v,
            "bridge_id": self.bridge_id,
            "name": self.name,
            "url": self.url,
            "pubkey": self.pubkey,
            "token": self.token,
            "exp": self.exp,
        }
        if self.bootstrap is not None:
            data["bootstrap"] = self.bootstrap
        return data


def encode_pairing_payload_json(payload: PairingPayload) -> str:
    """Serialize a PairingPayload to compact UTF-8 JSON with no extraneous whitespace."""
    return json.dumps(payload.to_dict(), separators=(",", ":"), ensure_ascii=False)


def encode_pairing_uri(payload: PairingPayload) -> str:
    """Encode a PairingPayload as a compact pax://pair?d=<base64url> URI."""
    compact_json = encode_pairing_payload_json(payload).encode("utf-8")
    return f"{PAIR_URI_PREFIX}{b64url_encode(compact_json)}"


def decode_pairing_uri(raw: str) -> PairingPayload:
    """Decode and validate a pax://pair?d=... URI or raw compact JSON pairing payload."""
    if not isinstance(raw, str) or not raw.strip():
        raise ProtocolError(ErrorCode.MALFORMED_PAYLOAD, "Pairing payload is empty.")
    text = raw.strip()

    if text.startswith("{"):
        json_str = text
    else:
        parsed = urlparse(text)
        if parsed.scheme != PAIR_URI_SCHEME or parsed.netloc != PAIR_URI_HOST:
            raise ProtocolError(ErrorCode.MALFORMED_PAYLOAD, "Invalid pairing URI scheme or host.")
        params = parse_qs(parsed.query, keep_blank_values=False)
        d_values = params.get("d")
        if not d_values or len(d_values) != 1:
            raise ProtocolError(ErrorCode.MALFORMED_PAYLOAD, "Pairing URI missing 'd' parameter.")
        raw_bytes = b64url_decode(d_values[0])
        try:
            json_str = raw_bytes.decode("utf-8")
        except UnicodeDecodeError as exc:
            raise ProtocolError(ErrorCode.MALFORMED_PAYLOAD, f"Invalid UTF-8 in pairing payload: {exc}") from exc

    try:
        obj = json.loads(json_str)
    except json.JSONDecodeError as exc:
        raise ProtocolError(ErrorCode.MALFORMED_PAYLOAD, f"Invalid JSON in pairing payload: {exc}") from exc

    if not isinstance(obj, dict):
        raise ProtocolError(ErrorCode.MALFORMED_PAYLOAD, "Pairing payload must be a JSON object.")

    version = obj.get("v")
    if isinstance(version, bool) or not isinstance(version, int):
        raise ProtocolError(ErrorCode.MALFORMED_PAYLOAD, "Pairing payload 'v' must be an integer.")
    if version != PROTOCOL_VERSION:
        raise ProtocolError(ErrorCode.UNSUPPORTED_VERSION, f"Unsupported pairing protocol version: {version}.")

    bridge_id = _validate_single_line(obj.get("bridge_id", ""), "bridge_id", max_len=64)
    name = _validate_single_line(obj.get("name", ""), "name", max_len=64)
    url = _validate_single_line(obj.get("url", ""), "url", max_len=512)
    pubkey = _validate_single_line(obj.get("pubkey", ""), "pubkey", max_len=64)
    token = _validate_single_line(obj.get("token", ""), "token", max_len=128)
    exp = obj.get("exp")
    if isinstance(exp, bool) or not isinstance(exp, int) or exp <= 0:
        raise ProtocolError(ErrorCode.MALFORMED_PAYLOAD, "Pairing payload 'exp' must be a positive integer.")

    parsed_url = urlparse(url)
    if parsed_url.scheme not in ("http", "https") or not parsed_url.netloc:
        raise ProtocolError(ErrorCode.MALFORMED_PAYLOAD, "Pairing URL must be an http:// or https:// URL with a host.")
    if parsed_url.query or parsed_url.fragment:
        raise ProtocolError(ErrorCode.MALFORMED_PAYLOAD, "Pairing URL must not contain query or fragment.")
    if url.endswith("/"):
        raise ProtocolError(ErrorCode.MALFORMED_PAYLOAD, "Pairing URL must not end with a trailing slash.")

    pubkey_bytes = b64url_decode(pubkey)
    if len(pubkey_bytes) != 32:
        raise ProtocolError(ErrorCode.MALFORMED_PAYLOAD, "Bridge public key must decode to 32 bytes.")
    expected_bridge_id = derive_bridge_id(pubkey_bytes)
    if bridge_id != expected_bridge_id:
        raise ProtocolError(
            ErrorCode.BRIDGE_IDENTITY_MISMATCH,
            f"bridge_id '{bridge_id}' does not match derived pubkey fingerprint '{expected_bridge_id}'.",
        )

    bootstrap = obj.get("bootstrap")
    if bootstrap is not None and not isinstance(bootstrap, dict):
        raise ProtocolError(ErrorCode.MALFORMED_PAYLOAD, "Optional 'bootstrap' field must be a JSON object.")

    return PairingPayload(
        v=version,
        bridge_id=bridge_id,
        name=name,
        url=url,
        pubkey=pubkey,
        token=token,
        exp=exp,
        bootstrap=bootstrap,
    )


def canonical_pair_request(
    *,
    device_id: str,
    device_name: str,
    pubkey: str,
    token: str,
    timestamp: int,
    nonce: str,
) -> str:
    """Build the canonical UTF-8 signing string for POST /pair/complete requests."""
    validate_device_id(device_id)
    _validate_single_line(device_name, "device_name", max_len=64)
    _validate_single_line(pubkey, "pubkey", max_len=64)
    _validate_single_line(token, "token", max_len=128)
    validate_nonce(nonce)
    if isinstance(timestamp, bool) or not isinstance(timestamp, int):
        raise ProtocolError(ErrorCode.MALFORMED_PAYLOAD, "timestamp must be an integer.")
    return "\n".join(
        [
            DOMAIN_PAIR_REQUEST,
            device_id,
            device_name,
            pubkey,
            token,
            str(timestamp),
            nonce,
        ]
    )


def canonical_pair_response(
    *,
    bridge_id: str,
    device_id: str,
    paired_at: int,
    bridge_name: str,
    bridge_version: str,
    runtimes: Sequence[str],
) -> str:
    """Build the canonical UTF-8 signing string for POST /pair/complete confirmation responses."""
    _validate_single_line(bridge_id, "bridge_id", max_len=64)
    validate_device_id(device_id)
    _validate_single_line(bridge_name, "bridge_name", max_len=64)
    _validate_single_line(bridge_version, "bridge_version", max_len=64)
    if isinstance(paired_at, bool) or not isinstance(paired_at, int):
        raise ProtocolError(ErrorCode.MALFORMED_PAYLOAD, "paired_at must be an integer.")
    cleaned_runtimes: list[str] = []
    for rt in runtimes:
        _validate_single_line(rt, "runtime", max_len=32)
        if "," in rt:
            raise ProtocolError(ErrorCode.MALFORMED_PAYLOAD, "runtime names must not contain commas.")
        cleaned_runtimes.append(rt)
    runtimes_csv = ",".join(sorted(cleaned_runtimes))
    return "\n".join(
        [
            DOMAIN_PAIR_RESPONSE,
            bridge_id,
            device_id,
            str(paired_at),
            bridge_name,
            bridge_version,
            runtimes_csv,
        ]
    )


def canonical_http_request(
    *,
    method: str,
    path_and_query: str,
    device_id: str,
    timestamp: int | str,
    nonce: str,
    body_sha256: str,
) -> str:
    """Build the canonical UTF-8 signing string for authenticated HTTP/MCP requests."""
    upper_method = _validate_single_line(method, "method", max_len=16).upper()
    _validate_single_line(path_and_query, "path_and_query", max_len=4096)
    validate_device_id(device_id)
    ts_str = _validate_single_line(str(timestamp), "timestamp", max_len=32)
    validate_nonce(nonce)
    _validate_single_line(body_sha256, "body_sha256", max_len=64)
    return "\n".join(
        [
            DOMAIN_HTTP_REQUEST,
            upper_method,
            path_and_query,
            device_id,
            ts_str,
            nonce,
            body_sha256.lower(),
        ]
    )
