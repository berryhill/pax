"""Per-request Ed25519 signature verification, replay protection, and legacy bearer transition."""

from __future__ import annotations

import asyncio
import hmac
import logging
import re
import threading
import time
from collections import OrderedDict
from typing import Any, Callable

from fastapi import Request

from .config import BridgeConfig
from .device_registry import DeviceRegistry, PairedDevice
from .protocol import (
    HEADER_DEVICE_ID,
    HEADER_NONCE,
    HEADER_SIGNATURE,
    HEADER_TIMESTAMP,
    MAX_TIMESTAMP_SKEW_SECONDS,
    NONCE_REPLAY_TTL_SECONDS,
    ErrorCode,
    ProtocolError,
    b64url_decode,
    body_sha256_hex,
    canonical_http_request,
    ed25519_verify,
    normalize_path_and_query,
    validate_device_id,
    validate_nonce,
)

logger = logging.getLogger(__name__)

_INTEGER_RE = re.compile(r"^-?\d+$")
DEFAULT_NONCE_CACHE_MAX_ENTRIES = 10_000
DEFAULT_LAST_SEEN_THROTTLE_SEC = 60
DEFAULT_LEGACY_WARN_INTERVAL_SEC = 300.0


def is_loopback_host(host: str | None) -> bool:
    if not host:
        return False
    normalized = host.strip().lower()
    return normalized in ("127.0.0.1", "::1", "localhost")


def extract_path_and_query(request: Request) -> str:
    """Extract raw percent-encoded path + raw query string from ASGI scope per protocol §5.2."""
    scope = request.scope
    raw_path = scope.get("raw_path")
    query_bytes = scope.get("query_string") or b""

    if isinstance(raw_path, (bytes, bytearray)) and raw_path:
        try:
            path = raw_path.decode("utf-8")
        except UnicodeDecodeError:
            path = raw_path.decode("latin-1")
        if "?" in path and not query_bytes:
            path, embedded_query = path.split("?", 1)
            return normalize_path_and_query(path, embedded_query or None)
    else:
        path = str(scope.get("path") or "/")

    if isinstance(query_bytes, (bytes, bytearray)):
        query = query_bytes.decode("ascii") if query_bytes else ""
    else:
        query = str(query_bytes)

    return normalize_path_and_query(path, query or None)


class NonceReplayCache:
    """Bounded, thread-safe in-memory TTL replay cache keyed by (device_id, nonce)."""

    def __init__(
        self,
        *,
        ttl_seconds: float = NONCE_REPLAY_TTL_SECONDS,
        max_entries: int = DEFAULT_NONCE_CACHE_MAX_ENTRIES,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        if ttl_seconds <= 0:
            raise ValueError("ttl_seconds must be positive")
        if max_entries <= 0:
            raise ValueError("max_entries must be positive")
        self.ttl_seconds = float(ttl_seconds)
        self.max_entries = int(max_entries)
        self._clock = clock
        self._lock = threading.Lock()
        self._entries: OrderedDict[tuple[str, str], float] = OrderedDict()

    def _prune_expired_locked(self, now: float) -> None:
        while self._entries:
            oldest_key, expires_at = next(iter(self._entries.items()))
            if expires_at <= now:
                self._entries.pop(oldest_key, None)
            else:
                break

    def is_replayed(self, device_id: str, nonce: str) -> bool:
        """Return True if (device_id, nonce) is currently active in the replay window."""
        now = self._clock()
        key = (device_id, nonce)
        with self._lock:
            self._prune_expired_locked(now)
            expires_at = self._entries.get(key)
            if expires_at is None:
                return False
            if expires_at <= now:
                self._entries.pop(key, None)
                return False
            return True

    def record(self, device_id: str, nonce: str) -> bool:
        """Atomically record (device_id, nonce). Returns False if already active (replay)."""
        now = self._clock()
        key = (device_id, nonce)
        with self._lock:
            self._prune_expired_locked(now)
            existing = self._entries.get(key)
            if existing is not None and existing > now:
                return False
            if existing is not None:
                self._entries.pop(key, None)
            while len(self._entries) >= self.max_entries:
                self._entries.popitem(last=False)
            self._entries[key] = now + self.ttl_seconds
            return True

    def size(self) -> int:
        now = self._clock()
        with self._lock:
            self._prune_expired_locked(now)
            return len(self._entries)


class BridgeAuthVerifier:
    """Enforces Ed25519 request signatures, replay protection, and optional legacy bearer fallback."""

    def __init__(
        self,
        *,
        cfg: BridgeConfig,
        registry: DeviceRegistry,
        nonce_cache: NonceReplayCache | None = None,
        last_seen_throttle_sec: int = DEFAULT_LAST_SEEN_THROTTLE_SEC,
        time_fn: Callable[[], float] = time.time,
        monotonic_fn: Callable[[], float] = time.monotonic,
        legacy_warn_interval_sec: float = DEFAULT_LEGACY_WARN_INTERVAL_SEC,
    ) -> None:
        self.cfg = cfg
        self.registry = registry
        self.nonce_cache = nonce_cache or NonceReplayCache(clock=monotonic_fn)
        self.last_seen_throttle_sec = max(0, int(last_seen_throttle_sec))
        self._time_fn = time_fn
        self._monotonic_fn = monotonic_fn
        self._legacy_warn_interval_sec = max(0.0, float(legacy_warn_interval_sec))

        self._state_lock = threading.Lock()
        self._last_seen_sent: dict[str, int] = {}
        self._last_legacy_warn_mono: float = -1e9
        self._pending_tasks: set[asyncio.Task[Any]] = set()
        self._closed = False

    def _maybe_warn_legacy_bearer(self) -> None:
        now_mono = self._monotonic_fn()
        should_warn = False
        with self._state_lock:
            if now_mono - self._last_legacy_warn_mono >= self._legacy_warn_interval_sec:
                self._last_legacy_warn_mono = now_mono
                should_warn = True
        if should_warn:
            logger.warning(
                "Authenticated request using deprecated legacy FLEET_BEARER_TOKEN fallback. "
                "Pair clients via `pax-bridge pair` and set FLEET_ALLOW_LEGACY_BEARER=0 to disable static tokens."
            )

    def _schedule_touch_last_seen(self, device_id: str, server_now: int) -> None:
        with self._state_lock:
            if self._closed:
                return
            last_sent = self._last_seen_sent.get(device_id)
            if last_sent is not None and (server_now - last_sent) < self.last_seen_throttle_sec:
                return
            self._last_seen_sent[device_id] = server_now

        async def _touch() -> None:
            try:
                await asyncio.to_thread(
                    self.registry.touch_last_seen,
                    device_id,
                    now=server_now,
                    min_interval_sec=self.last_seen_throttle_sec,
                )
            except Exception as exc:
                logger.debug("Non-blocking last_seen_at update failed for %s: %s", device_id, exc)

        try:
            loop = asyncio.get_running_loop()
            task = loop.create_task(_touch())
            self._pending_tasks.add(task)
            task.add_done_callback(self._pending_tasks.discard)
        except RuntimeError:
            # No running event loop (e.g. direct sync call); skip without blocking.
            pass

    async def shutdown(self) -> None:
        """Wait for any in-flight non-blocking last_seen_at updates before closing SQLite."""
        with self._state_lock:
            self._closed = True
        if self._pending_tasks:
            await asyncio.gather(*list(self._pending_tasks), return_exceptions=True)

    async def verify(self, request: Request) -> PairedDevice | None:
        """Verify an incoming HTTP/MCP request per protocol §5.3.

        Returns the authenticated PairedDevice on Ed25519 auth, or None when allowed via
        opt-in legacy bearer transition or local loopback dev mode.
        Raises ProtocolError with canonical ErrorCode on authentication failure.
        """
        device_id = (request.headers.get(HEADER_DEVICE_ID) or "").strip()
        timestamp_raw = (request.headers.get(HEADER_TIMESTAMP) or "").strip()
        nonce = (request.headers.get(HEADER_NONCE) or "").strip()
        signature = (request.headers.get(HEADER_SIGNATURE) or "").strip()

        has_any_pax = any((device_id, timestamp_raw, nonce, signature))
        if not has_any_pax:
            # 1a. Optional legacy bearer transition fallback (only when explicitly enabled).
            if self.cfg.allow_legacy_bearer and self.cfg.bearer_token:
                scheme, _, token = request.headers.get("authorization", "").partition(" ")
                if (
                    scheme.lower() == "bearer"
                    and token
                    and hmac.compare_digest(token.encode("utf-8"), self.cfg.bearer_token.encode("utf-8"))
                ):
                    self._maybe_warn_legacy_bearer()
                    return None
                raise ProtocolError(
                    ErrorCode.AUTH_HEADERS_MISSING,
                    "Missing X-Pax-* authentication headers.",
                )

            # 1b. Local loopback dev/test mode when no static bearer token is configured.
            # Fail closed whenever reverse-proxy forwarding headers are present (e.g. Tailscale
            # Funnel / cloudflared / nginx arriving from 127.0.0.1) or OAuth public mode is enabled.
            peer_host = request.client.host if request.client else None
            has_forwarding_headers = any(
                (request.headers.get(h) or "").strip()
                for h in (
                    "x-forwarded-for",
                    "x-forwarded-proto",
                    "x-forwarded-host",
                    "forwarded",
                    "x-real-ip",
                    "cf-connecting-ip",
                )
            )
            if (
                not self.cfg.bearer_token
                and not self.cfg.oauth_enabled
                and not has_forwarding_headers
                and is_loopback_host(self.cfg.host)
                and is_loopback_host(peer_host)
            ):
                return None

            raise ProtocolError(
                ErrorCode.AUTH_HEADERS_MISSING,
                "Missing X-Pax-* authentication headers.",
            )

        # 1c. Partial X-Pax-* headers are always rejected (never fall back to bearer/loopback).
        if not (device_id and timestamp_raw and nonce and signature):
            raise ProtocolError(
                ErrorCode.AUTH_HEADERS_MISSING,
                "All X-Pax-* authentication headers are required.",
            )

        # 2. Parse X-Pax-Timestamp and enforce ±60s skew window.
        if not _INTEGER_RE.match(timestamp_raw):
            raise ProtocolError(
                ErrorCode.MALFORMED_PAYLOAD,
                "X-Pax-Timestamp must be a base-10 integer.",
            )
        timestamp = int(timestamp_raw)
        server_now = int(self._time_fn())
        if abs(server_now - timestamp) > MAX_TIMESTAMP_SKEW_SECONDS:
            raise ProtocolError(
                ErrorCode.CLOCK_SKEW,
                f"Timestamp skew exceeds ±{MAX_TIMESTAMP_SKEW_SECONDS} seconds.",
            )

        # 3. Validate nonce and device_id formats.
        validate_nonce(nonce)
        validate_device_id(device_id)

        # 4. Look up device_id in SQLite paired_devices; reject unknown or revoked devices.
        device = self.registry.get_device(device_id)
        if device is None:
            raise ProtocolError(
                ErrorCode.UNKNOWN_DEVICE,
                f"Device '{device_id}' is not registered on this bridge.",
            )
        if device.is_revoked:
            raise ProtocolError(
                ErrorCode.DEVICE_REVOKED,
                f"Device '{device_id}' has been revoked.",
            )

        # 5. Check replay cache before signature verification.
        if self.nonce_cache.is_replayed(device_id, nonce):
            raise ProtocolError(
                ErrorCode.NONCE_REPLAYED,
                "Request nonce has already been used.",
            )

        # 6. Compute canonical payload (method, raw path+query, headers, body SHA-256) and verify Ed25519 signature.
        raw_body = await request.body()
        body_hash = body_sha256_hex(raw_body)
        path_and_query = extract_path_and_query(request)
        canonical = canonical_http_request(
            method=request.method,
            path_and_query=path_and_query,
            device_id=device_id,
            timestamp=timestamp,
            nonce=nonce,
            body_sha256=body_hash,
        )
        pubkey_bytes = b64url_decode(device.public_key)
        if not ed25519_verify(pubkey_bytes, canonical.encode("utf-8"), signature):
            raise ProtocolError(
                ErrorCode.INVALID_SIGNATURE,
                "Ed25519 request signature verification failed.",
            )

        # 7. Insert (device_id, nonce) into replay cache ONLY after signature verification succeeds.
        if not self.nonce_cache.record(device_id, nonce):
            raise ProtocolError(
                ErrorCode.NONCE_REPLAYED,
                "Request nonce has already been used.",
            )

        # 8. Schedule non-blocking throttled last_seen_at update.
        self._schedule_touch_last_seen(device_id, server_now)
        return device
