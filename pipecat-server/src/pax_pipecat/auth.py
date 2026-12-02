"""Ed25519 request verification, short-lived signaling tokens, and Coturn TURN credential minting."""

from __future__ import annotations

import base64
import hashlib
import hmac
import json
import secrets
import time
from collections import OrderedDict
from pathlib import Path
from typing import Any, Mapping

from cryptography.exceptions import InvalidSignature
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PublicKey

from pax_pipecat.execution.auth import (
    HEADER_DEVICE_ID,
    HEADER_NONCE,
    HEADER_SIGNATURE,
    HEADER_TIMESTAMP,
    b64url_decode,
    b64url_encode,
    body_sha256_hex,
    canonical_http_request,
    normalize_path_and_query,
)


class AuthError(Exception):
    """Raised when Ed25519 or signaling-token authentication fails."""

    def __init__(self, message: str, *, code: str = "UNAUTHORIZED") -> None:
        super().__init__(message)
        self.code = code


def load_allowed_devices(
    *,
    inline_json: str | None = None,
    paired_devices_path: str | Path | None = None,
) -> dict[str, str]:
    """Load allowed Ed25519 device_id -> raw pubkey (b64url) mappings from JSON or bridge file."""
    allowed: dict[str, str] = {}

    def _ingest(parsed: Any) -> None:
        if isinstance(parsed, dict):
            if "devices" in parsed and isinstance(parsed["devices"], (dict, list)):
                _ingest(parsed["devices"])
                return
            for key, value in parsed.items():
                if isinstance(value, str) and value.strip():
                    allowed[str(key).strip()] = value.strip()
                elif isinstance(value, dict):
                    if value.get("revoked") is True:
                        continue
                    pub = (
                        value.get("public_key")
                        or value.get("pubkey")
                        or value.get("ed25519_pubkey")
                        or value.get("device_pubkey")
                    )
                    dev_id = str(value.get("device_id") or key).strip()
                    if isinstance(pub, str) and pub.strip() and dev_id:
                        allowed[dev_id] = pub.strip()
        elif isinstance(parsed, list):
            for entry in parsed:
                if not isinstance(entry, dict) or entry.get("revoked") is True:
                    continue
                dev_id = str(entry.get("device_id") or "").strip()
                pub = (
                    entry.get("public_key")
                    or entry.get("pubkey")
                    or entry.get("ed25519_pubkey")
                    or entry.get("device_pubkey")
                )
                if dev_id and isinstance(pub, str) and pub.strip():
                    allowed[dev_id] = pub.strip()

    if paired_devices_path:
        path = Path(paired_devices_path).expanduser()
        if path.is_file():
            _ingest(json.loads(path.read_text(encoding="utf-8")))

    if inline_json and inline_json.strip():
        _ingest(json.loads(inline_json))

    return allowed


class PaxAuthVerifier:
    """Verifies Pax v1 Ed25519 signed HTTP requests (X-Pax-* headers) with replay protection."""

    def __init__(
        self,
        allowed_devices: Mapping[str, str],
        *,
        skew_seconds: int = 300,
        max_nonces: int = 4096,
    ) -> None:
        self._keys: dict[str, Ed25519PublicKey] = {}
        for device_id, pub_b64 in allowed_devices.items():
            raw = b64url_decode(pub_b64.strip())
            if len(raw) != 32:
                raise ValueError(f"Invalid Ed25519 public key length for device '{device_id}'")
            self._keys[device_id] = Ed25519PublicKey.from_public_bytes(raw)
        self._skew_seconds = skew_seconds
        self._max_nonces = max_nonces
        self._seen_nonces: OrderedDict[tuple[str, str], float] = OrderedDict()

    @property
    def device_count(self) -> int:
        return len(self._keys)

    def has_pax_headers(self, headers: Mapping[str, str]) -> bool:
        lower = {k.lower(): v for k, v in headers.items()}
        return any(
            h.lower() in lower
            for h in (HEADER_DEVICE_ID, HEADER_TIMESTAMP, HEADER_NONCE, HEADER_SIGNATURE)
        )

    def verify_request(
        self,
        *,
        method: str,
        url_or_path: str,
        body: bytes | None,
        headers: Mapping[str, str],
        now: float | None = None,
    ) -> str:
        """Verify X-Pax-* Ed25519 signature headers and return the authenticated device_id."""
        lower = {k.lower(): v.strip() for k, v in headers.items()}
        device_id = lower.get(HEADER_DEVICE_ID.lower(), "")
        ts_raw = lower.get(HEADER_TIMESTAMP.lower(), "")
        nonce = lower.get(HEADER_NONCE.lower(), "")
        sig_b64 = lower.get(HEADER_SIGNATURE.lower(), "")

        if not (device_id and ts_raw and nonce and sig_b64):
            raise AuthError("Missing required X-Pax-* authentication headers", code="MISSING_HEADERS")

        pubkey = self._keys.get(device_id)
        if pubkey is None:
            raise AuthError(f"Device '{device_id}' is not authorized", code="UNKNOWN_DEVICE")

        try:
            timestamp = int(ts_raw)
        except ValueError as exc:
            raise AuthError("Invalid X-Pax-Timestamp header", code="INVALID_TIMESTAMP") from exc

        current_ts = time.time() if now is None else float(now)
        if abs(current_ts - timestamp) > self._skew_seconds:
            raise AuthError("Request timestamp outside allowed clock skew window", code="TIMESTAMP_SKEW")

        self._evict_expired_nonces(current_ts)
        nonce_key = (device_id, nonce)
        if nonce_key in self._seen_nonces:
            raise AuthError("Replayed request nonce detected", code="REPLAY_NONCE")

        canonical = canonical_http_request(
            method=method,
            path_and_query=normalize_path_and_query(url_or_path),
            device_id=device_id,
            timestamp=timestamp,
            nonce=nonce,
            body_sha256=body_sha256_hex(body),
        )

        try:
            sig_bytes = b64url_decode(sig_b64)
            pubkey.verify(sig_bytes, canonical.encode("utf-8"))
        except (ValueError, InvalidSignature) as exc:
            raise AuthError("Invalid Ed25519 request signature", code="INVALID_SIGNATURE") from exc

        self._seen_nonces[nonce_key] = current_ts + self._skew_seconds
        while len(self._seen_nonces) > self._max_nonces:
            self._seen_nonces.popitem(last=False)
        return device_id

    def _evict_expired_nonces(self, current_ts: float) -> None:
        expired = [key for key, exp in self._seen_nonces.items() if exp <= current_ts]
        for key in expired:
            self._seen_nonces.pop(key, None)


class SignalingTokenManager:
    """Issues and verifies short-lived HMAC-SHA256 bearer tokens for WebRTC signaling."""

    PREFIX = "pax_sig_v1."

    def __init__(self, secret: str | None = None) -> None:
        if secret and secret.strip():
            self._secret = secret.strip().encode("utf-8")
        else:
            self._secret = secrets.token_bytes(32)

    def issue(
        self,
        *,
        device_id: str,
        ttl_seconds: int = 300,
        now: float | None = None,
    ) -> tuple[str, int]:
        current = int(time.time() if now is None else now)
        exp = current + max(30, int(ttl_seconds))
        payload = json.dumps(
            {"sub": device_id, "exp": exp, "jti": secrets.token_hex(8)},
            separators=(",", ":"),
            sort_keys=True,
        ).encode("utf-8")
        payload_b64 = b64url_encode(payload)
        mac = hmac.new(self._secret, payload_b64.encode("ascii"), hashlib.sha256).digest()
        token = f"{self.PREFIX}{payload_b64}.{b64url_encode(mac)}"
        return token, exp

    def verify(self, token: str, *, now: float | None = None) -> str:
        raw = token.strip()
        if not raw.startswith(self.PREFIX):
            raise AuthError("Invalid signaling token format", code="INVALID_TOKEN")
        body = raw[len(self.PREFIX) :]
        parts = body.split(".")
        if len(parts) != 2:
            raise AuthError("Malformed signaling token", code="INVALID_TOKEN")
        payload_b64, mac_b64 = parts
        expected = hmac.new(self._secret, payload_b64.encode("ascii"), hashlib.sha256).digest()
        try:
            provided = b64url_decode(mac_b64)
        except ValueError as exc:
            raise AuthError("Malformed signaling token MAC", code="INVALID_TOKEN") from exc
        if not hmac.compare_digest(expected, provided):
            raise AuthError("Signaling token verification failed", code="INVALID_TOKEN")

        try:
            claims = json.loads(b64url_decode(payload_b64).decode("utf-8"))
        except Exception as exc:
            raise AuthError("Corrupt signaling token payload", code="INVALID_TOKEN") from exc

        exp = int(claims.get("exp") or 0)
        sub = str(claims.get("sub") or "").strip()
        current = int(time.time() if now is None else now)
        if not sub or exp < current:
            raise AuthError("Signaling token expired", code="TOKEN_EXPIRED")
        return sub


def mint_coturn_ice_servers(
    turn_urls: list[str],
    turn_secret: str,
    *,
    device_id: str = "pax-client",
    ttl_seconds: int = 600,
    now: float | None = None,
) -> list[dict[str, Any]]:
    """Mint Coturn REST API (use-auth-secret) ephemeral HMAC-SHA1 TURN credentials."""
    cleaned_urls = [u.strip() for u in turn_urls if u and u.strip()]
    secret = turn_secret.strip()
    if not cleaned_urls or not secret:
        return []

    expiry = int(time.time() if now is None else now) + max(60, int(ttl_seconds))
    safe_subject = "".join(ch for ch in (device_id or "pax-client") if ch.isalnum() or ch in "-_.")[:48] or "pax-client"
    username = f"{expiry}:{safe_subject}"
    digest = hmac.new(secret.encode("utf-8"), username.encode("utf-8"), hashlib.sha1).digest()
    credential = base64.b64encode(digest).decode("ascii")
    return [
        {
            "urls": url,
            "username": username,
            "credential": credential,
        }
        for url in cleaned_urls
    ]
