"""QR pairing session creation, terminal QR rendering, and POST /pair/complete handshake."""

from __future__ import annotations

import ipaddress
import json
import logging
import shutil
import socket
import subprocess
import time
from dataclasses import dataclass
from typing import Any, Sequence
from urllib.parse import urlparse

import segno

from .config import BridgeConfig
from .device_registry import DeviceRegistry
from .identity import BridgeIdentity
from .protocol import (
    DEFAULT_CLIENT_TYPE,
    DEFAULT_PAIRING_TTL_SECONDS,
    MAX_TIMESTAMP_SKEW_SECONDS,
    PROTOCOL_VERSION,
    ErrorCode,
    PairingPayload,
    ProtocolError,
    b64url_decode,
    canonical_pair_request,
    ed25519_verify,
    encode_pairing_uri,
)

ERROR_STATUS_MAP: dict[str, int] = {
    ErrorCode.UNSUPPORTED_VERSION: 400,
    ErrorCode.MALFORMED_PAYLOAD: 400,
    ErrorCode.AUTH_HEADERS_MISSING: 401,
    ErrorCode.PAIRING_TOKEN_UNKNOWN: 401,
    ErrorCode.PAIRING_TOKEN_EXPIRED: 410,
    ErrorCode.PAIRING_TOKEN_USED: 409,
    ErrorCode.UNKNOWN_DEVICE: 401,
    ErrorCode.DEVICE_REVOKED: 403,
    ErrorCode.CLOCK_SKEW: 401,
    ErrorCode.NONCE_REPLAYED: 401,
    ErrorCode.INVALID_SIGNATURE: 401,
}


def error_status_for_code(code: str) -> int:
    return ERROR_STATUS_MAP.get(code, 400)


def format_protocol_error(code: str, message: str) -> dict[str, Any]:
    return {"error": {"code": code, "message": message}}


def render_qr_terminal(data: str, *, border: int = 2, invert: bool = False) -> str:
    """Render a scannable Unicode half-block QR code suitable for 80x24+ terminals.

    With invert=False (default, for dark terminals), light modules/quiet-zone use
    solid foreground blocks ('█') and dark modules use background spaces (' ').
    With invert=True (for light terminals), dark modules use '█' and light use ' '.
    """
    qr = segno.make(data, error="l")
    # segno's matrix_iter(border=...) yields rows of 0 (light) and 1 (dark).
    rows = [list(row) for row in qr.matrix_iter(scale=1, border=border)]
    if len(rows) % 2 == 1:
        rows.append([0] * len(rows[0]))

    lines: list[str] = []
    for y in range(0, len(rows), 2):
        top_row = rows[y]
        bot_row = rows[y + 1]
        chars: list[str] = []
        for top_dark, bot_dark in zip(top_row, bot_row):
            if invert:
                top_fg = bool(top_dark)
                bot_fg = bool(bot_dark)
            else:
                top_fg = not bool(top_dark)
                bot_fg = not bool(bot_dark)

            if top_fg and bot_fg:
                chars.append("█")
            elif top_fg and not bot_fg:
                chars.append("▀")
            elif not top_fg and bot_fg:
                chars.append("▄")
            else:
                chars.append(" ")
        lines.append("".join(chars))
    return "\n".join(lines)


def resolve_bridge_name(cfg: BridgeConfig, override_name: str | None = None) -> str:
    """Resolve a valid single-line display name (1-64 chars) for this bridge."""
    raw = (override_name or cfg.bridge_name or socket.gethostname() or "pax-bridge").strip()
    cleaned = raw.replace("\r", "").replace("\n", "").strip()
    if not cleaned:
        cleaned = "pax-bridge"
    return cleaned[:64]


def detect_tailscale_bridge_url(port: int, *, timeout_sec: float = 3.0) -> str | None:
    """Auto-detect a reachable Tailscale IPv4 or MagicDNS URL when tailscale is active."""
    tailscale_bin = shutil.which("tailscale")
    if not tailscale_bin:
        return None

    try:
        proc = subprocess.run(
            [tailscale_bin, "status", "--json"],
            capture_output=True,
            text=True,
            timeout=timeout_sec,
            check=False,
        )
        if proc.returncode == 0 and proc.stdout.strip():
            payload = json.loads(proc.stdout)
            if isinstance(payload, dict):
                backend_state = str(payload.get("BackendState") or "").strip()
                if backend_state and backend_state != "Running":
                    return None
                self_node = payload.get("Self")
                if isinstance(self_node, dict):
                    raw_ips = self_node.get("TailscaleIPs") or []
                    if isinstance(raw_ips, list):
                        for candidate in raw_ips:
                            try:
                                ipv4 = ipaddress.IPv4Address(str(candidate).strip())
                                return f"http://{ipv4}:{port}"
                            except ValueError:
                                continue
                    dns_name = str(self_node.get("DNSName") or "").strip().rstrip(".")
                    if dns_name:
                        return f"http://{dns_name}:{port}"
    except Exception:
        pass

    try:
        proc_ip = subprocess.run(
            [tailscale_bin, "ip", "-4"],
            capture_output=True,
            text=True,
            timeout=timeout_sec,
            check=False,
        )
        if proc_ip.returncode == 0 and proc_ip.stdout.strip():
            first_line = proc_ip.stdout.strip().splitlines()[0].strip()
            ipv4 = ipaddress.IPv4Address(first_line)
            return f"http://{ipv4}:{port}"
    except Exception:
        pass

    return None


def resolve_bridge_url(cfg: BridgeConfig, override_url: str | None = None) -> str:
    """Resolve and validate the bridge base URL for QR pairing payloads.

    Preference order:
    1. Explicit ``override_url`` (e.g. ``--url``)
    2. ``cfg.public_url`` (``FLEET_PUBLIC_URL``)
    3. Explicit non-wildcard ``cfg.host`` (e.g. ``127.0.0.1`` or LAN IP)
    4. Auto-detected Tailscale IPv4 / MagicDNS URL when ``cfg.host`` is wildcard (``0.0.0.0`` / ``::``)
    5. ``socket.gethostname()`` fallback
    """
    raw = (override_url or cfg.public_url or "").strip()
    if not raw:
        host = cfg.host.strip()
        if host in ("", "0.0.0.0", "::"):
            detected_ts = detect_tailscale_bridge_url(cfg.port)
            if detected_ts:
                raw = detected_ts
            else:
                host = socket.gethostname() or "127.0.0.1"
                raw = f"http://{host}:{cfg.port}"
        else:
            raw = f"http://{host}:{cfg.port}"

    url = raw.rstrip("/")
    parsed = urlparse(url)
    if parsed.scheme not in ("http", "https") or not parsed.netloc:
        raise ProtocolError(
            ErrorCode.MALFORMED_PAYLOAD,
            f"Invalid bridge URL {raw!r}: must be http:// or https:// with a host.",
        )
    if parsed.query or parsed.fragment:
        raise ProtocolError(
            ErrorCode.MALFORMED_PAYLOAD,
            f"Invalid bridge URL {raw!r}: must not contain query or fragment.",
        )
    return url


def resolve_enabled_runtimes(cfg: BridgeConfig) -> list[str]:
    """Return the sorted list of enabled runtimes advertised during pairing."""
    runtimes = ["hermes"]
    if cfg.enable_agy:
        runtimes.append("agy")
    return sorted(set(runtimes))


@dataclass(frozen=True)
class PairingSession:
    payload: PairingPayload
    uri: str
    qr_text: str


def create_pairing_session(
    *,
    identity: BridgeIdentity,
    registry: DeviceRegistry,
    bridge_name: str,
    bridge_url: str,
    ttl_seconds: int = DEFAULT_PAIRING_TTL_SECONDS,
    bootstrap: dict[str, Any] | None = None,
    invert_qr: bool = False,
    now: int | None = None,
) -> PairingSession:
    """Mint a single-use pairing token, build the v1 payload/URI, and render a terminal QR code."""
    minted = registry.mint_pairing_token(ttl_seconds=ttl_seconds, now=now)
    payload = PairingPayload(
        v=PROTOCOL_VERSION,
        bridge_id=identity.bridge_id,
        name=bridge_name,
        url=bridge_url,
        pubkey=identity.pubkey_b64url,
        token=minted.token,
        exp=minted.expires_at,
        bootstrap=bootstrap,
    )
    uri = encode_pairing_uri(payload)
    qr_text = render_qr_terminal(uri, invert=invert_qr)
    return PairingSession(payload=payload, uri=uri, qr_text=qr_text)


def handle_pair_complete(
    *,
    body: Any,
    identity: BridgeIdentity,
    registry: DeviceRegistry,
    bridge_name: str,
    bridge_version: str,
    runtimes: Sequence[str],
    now: int | None = None,
) -> dict[str, Any]:
    """Validate POST /pair/complete, atomically consume the token, persist device, and sign response."""
    if not isinstance(body, dict):
        raise ProtocolError(ErrorCode.MALFORMED_PAYLOAD, "Registration payload must be a JSON object.")

    version = body.get("v")
    if isinstance(version, bool) or not isinstance(version, int):
        raise ProtocolError(ErrorCode.MALFORMED_PAYLOAD, "Field 'v' must be an integer.")
    if version != PROTOCOL_VERSION:
        raise ProtocolError(ErrorCode.UNSUPPORTED_VERSION, f"Unsupported protocol version: {version}.")

    device_id = body.get("device_id")
    device_name = body.get("device_name")
    pubkey = body.get("pubkey")
    token = body.get("token")
    timestamp = body.get("timestamp")
    nonce = body.get("nonce")
    signature = body.get("signature")
    client_type = body.get("client_type", DEFAULT_CLIENT_TYPE)

    if not isinstance(signature, str) or not signature:
        raise ProtocolError(ErrorCode.MALFORMED_PAYLOAD, "Field 'signature' must be a non-empty string.")

    # Validate canonical fields (raises MALFORMED_PAYLOAD on invalid format or CR/LF).
    canonical = canonical_pair_request(
        device_id=device_id,
        device_name=device_name,
        pubkey=pubkey,
        token=token,
        timestamp=timestamp,
        nonce=nonce,
    )

    pubkey_bytes = b64url_decode(pubkey)
    if len(pubkey_bytes) != 32:
        raise ProtocolError(ErrorCode.MALFORMED_PAYLOAD, "Device public key must decode to 32 bytes.")

    server_now = int(time.time()) if now is None else int(now)
    if abs(server_now - int(timestamp)) > MAX_TIMESTAMP_SKEW_SECONDS:
        raise ProtocolError(
            ErrorCode.CLOCK_SKEW,
            f"Timestamp skew exceeds ±{MAX_TIMESTAMP_SKEW_SECONDS} seconds.",
        )

    if not ed25519_verify(pubkey_bytes, canonical.encode("utf-8"), signature):
        raise ProtocolError(ErrorCode.INVALID_SIGNATURE, "Device Ed25519 signature verification failed.")

    device = registry.consume_token_and_register_device(
        token=token,
        device_id=device_id,
        device_name=device_name,
        public_key=pubkey,
        client_type=client_type,
        now=server_now,
    )

    sorted_runtimes = sorted(runtimes)
    response_sig = identity.sign_pair_response(
        device_id=device.device_id,
        paired_at=device.paired_at,
        bridge_name=bridge_name,
        bridge_version=bridge_version,
        runtimes=sorted_runtimes,
    )

    return {
        "v": PROTOCOL_VERSION,
        "bridge_id": identity.bridge_id,
        "device_id": device.device_id,
        "paired_at": device.paired_at,
        "bridge_name": bridge_name,
        "bridge_version": bridge_version,
        "runtimes": sorted_runtimes,
        "signature": response_sig,
    }
