"""Persistent Ed25519 cryptographic identity for the Pax Fleet MCP Bridge."""

from __future__ import annotations

import os
from dataclasses import dataclass
from pathlib import Path
from typing import Sequence

from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

from .protocol import (
    b64url_encode,
    canonical_pair_response,
    derive_bridge_id,
    ed25519_keypair_from_seed,
    ed25519_sign,
    ed25519_verify,
)

DEFAULT_IDENTITY_FILENAME = "bridge_identity.pem"


@dataclass(frozen=True)
class BridgeIdentity:
    """Persistent Ed25519 identity for a Pax bridge instance."""

    seed: bytes
    pubkey: bytes
    pubkey_b64url: str
    bridge_id: str
    key_path: Path

    def __repr__(self) -> str:
        return (
            f"BridgeIdentity(bridge_id={self.bridge_id!r}, "
            f"pubkey_b64url={self.pubkey_b64url!r}, key_path={str(self.key_path)!r})"
        )

    def sign(self, message: bytes) -> str:
        """Sign arbitrary bytes with the bridge's Ed25519 private key."""
        return ed25519_sign(self.seed, message)

    def verify(self, message: bytes, signature_b64url: str) -> bool:
        """Verify an unpadded base64url Ed25519 signature against this bridge's public key."""
        return ed25519_verify(self.pubkey, message, signature_b64url)

    def sign_pair_response(
        self,
        *,
        device_id: str,
        paired_at: int,
        bridge_name: str,
        bridge_version: str,
        runtimes: Sequence[str],
    ) -> str:
        """Sign the canonical POST /pair/complete confirmation response."""
        canonical = canonical_pair_response(
            bridge_id=self.bridge_id,
            device_id=device_id,
            paired_at=paired_at,
            bridge_name=bridge_name,
            bridge_version=bridge_version,
            runtimes=runtimes,
        )
        return self.sign(canonical.encode("utf-8"))


def _identity_from_seed(seed: bytes, key_path: Path) -> BridgeIdentity:
    raw_seed, pubkey = ed25519_keypair_from_seed(seed)
    return BridgeIdentity(
        seed=raw_seed,
        pubkey=pubkey,
        pubkey_b64url=b64url_encode(pubkey),
        bridge_id=derive_bridge_id(pubkey),
        key_path=key_path,
    )


def _read_seed_from_pem(key_path: Path) -> bytes:
    pem_bytes = key_path.read_bytes()
    priv = serialization.load_pem_private_key(pem_bytes, password=None)
    if not isinstance(priv, Ed25519PrivateKey):
        raise ValueError(f"Expected Ed25519 private key in {key_path}, got {type(priv).__name__}")
    return priv.private_bytes(
        encoding=serialization.Encoding.Raw,
        format=serialization.PrivateFormat.Raw,
        encryption_algorithm=serialization.NoEncryption(),
    )


def load_or_create_bridge_identity(
    data_dir: Path,
    filename: str = DEFAULT_IDENTITY_FILENAME,
) -> BridgeIdentity:
    """Load the persistent bridge Ed25519 identity or generate it atomically with 0600 permissions."""
    data_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
    os.chmod(data_dir, 0o700)
    key_path = data_dir / filename

    if not key_path.exists():
        priv = Ed25519PrivateKey.generate()
        pem_bytes = priv.private_bytes(
            encoding=serialization.Encoding.PEM,
            format=serialization.PrivateFormat.PKCS8,
            encryption_algorithm=serialization.NoEncryption(),
        )
        flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL
        try:
            fd = os.open(key_path, flags, 0o600)
        except FileExistsError:
            # Another process created the key concurrently; fall through to load it.
            pass
        else:
            try:
                os.write(fd, pem_bytes)
                os.fsync(fd)
            finally:
                os.close(fd)
            os.chmod(key_path, 0o600)

    os.chmod(key_path, 0o600)
    seed = _read_seed_from_pem(key_path)
    return _identity_from_seed(seed, key_path)
