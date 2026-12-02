"""Ed25519 v1 request signing compatible with pax-fleet-bridge (docs/qr-onboarding-protocol.md)."""

from __future__ import annotations

import base64
import hashlib
import secrets
import time
from pathlib import Path
from urllib.parse import urlsplit

from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

HEADER_DEVICE_ID = "X-Pax-Device-Id"
HEADER_TIMESTAMP = "X-Pax-Timestamp"
HEADER_NONCE = "X-Pax-Nonce"
HEADER_SIGNATURE = "X-Pax-Signature"

DOMAIN_HTTP_REQUEST = "pax-http-v1"
EMPTY_BODY_SHA256 = "e3b0c44298fc1c149afbf4c8996fb92427ae41e4649b934ca495991b7852b855"


def b64url_encode(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode("ascii")


def b64url_decode(encoded: str) -> bytes:
    rem = len(encoded) % 4
    padded = encoded + ("=" * ((4 - rem) % 4))
    return base64.urlsafe_b64decode(padded.encode("ascii"))


def body_sha256_hex(body: bytes | None) -> str:
    if not body:
        return EMPTY_BODY_SHA256
    return hashlib.sha256(body).hexdigest()


def canonical_http_request(
    *,
    method: str,
    path_and_query: str,
    device_id: str,
    timestamp: int | str,
    nonce: str,
    body_sha256: str,
) -> str:
    return "\n".join(
        [
            DOMAIN_HTTP_REQUEST,
            method.upper(),
            path_and_query,
            device_id,
            str(timestamp),
            nonce,
            body_sha256.lower(),
        ]
    )


def normalize_path_and_query(url_or_path: str) -> str:
    parts = urlsplit(url_or_path)
    path = parts.path or "/"
    if not path.startswith("/"):
        path = "/" + path
    return f"{path}?{parts.query}" if parts.query else path


class PaxEd25519Signer:
    """Signs HTTP requests for pax-fleet-bridge using Pax v1 Ed25519 mutual auth."""

    def __init__(self, device_id: str, private_key: Ed25519PrivateKey) -> None:
        self.device_id = device_id
        self._private_key = private_key

    @classmethod
    def from_seed_bytes(cls, device_id: str, seed: bytes) -> "PaxEd25519Signer":
        if len(seed) != 32:
            raise ValueError("Ed25519 seed must be exactly 32 bytes")
        return cls(device_id=device_id, private_key=Ed25519PrivateKey.from_private_bytes(seed))

    @classmethod
    def from_seed_b64url(cls, device_id: str, seed_b64url: str) -> "PaxEd25519Signer":
        return cls.from_seed_bytes(device_id, b64url_decode(seed_b64url.strip()))

    @classmethod
    def from_pem_file(cls, device_id: str, pem_path: str | Path) -> "PaxEd25519Signer":
        raw = Path(pem_path).read_bytes()
        key = serialization.load_pem_private_key(raw, password=None)
        if not isinstance(key, Ed25519PrivateKey):
            raise ValueError(f"Expected Ed25519 private key in {pem_path}")
        return cls(device_id=device_id, private_key=key)

    def public_key_b64url(self) -> str:
        pub = self._private_key.public_key().public_bytes(
            encoding=serialization.Encoding.Raw,
            format=serialization.PublicFormat.Raw,
        )
        return b64url_encode(pub)

    def sign_request(
        self,
        *,
        method: str,
        url_or_path: str,
        body: bytes | None = None,
        timestamp: int | None = None,
        nonce: str | None = None,
    ) -> dict[str, str]:
        ts = int(time.time()) if timestamp is None else int(timestamp)
        req_nonce = nonce if nonce is not None else secrets.token_hex(16)
        path_and_query = normalize_path_and_query(url_or_path)
        digest = body_sha256_hex(body)
        canonical = canonical_http_request(
            method=method,
            path_and_query=path_and_query,
            device_id=self.device_id,
            timestamp=ts,
            nonce=req_nonce,
            body_sha256=digest,
        )
        sig = b64url_encode(self._private_key.sign(canonical.encode("utf-8")))
        return {
            HEADER_DEVICE_ID: self.device_id,
            HEADER_TIMESTAMP: str(ts),
            HEADER_NONCE: req_nonce,
            HEADER_SIGNATURE: sig,
        }
