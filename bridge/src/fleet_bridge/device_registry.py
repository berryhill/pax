"""SQLite WAL-mode registry for paired client devices and single-use pairing tokens."""

from __future__ import annotations

import os
import secrets
import sqlite3
import threading
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from .protocol import (
    DEFAULT_CLIENT_TYPE,
    DEFAULT_PAIRING_TTL_SECONDS,
    ErrorCode,
    ProtocolError,
    b64url_decode,
    b64url_encode,
    token_sha256_hex,
    validate_device_id,
)

DEFAULT_REGISTRY_FILENAME = "devices.sqlite3"
DEFAULT_PAIRING_TOKEN_BYTES = 24


@dataclass(frozen=True)
class PairedDevice:
    device_id: str
    name: str
    public_key: str
    client_type: str
    paired_at: int
    last_seen_at: int
    revoked_at: int | None = None

    @property
    def is_revoked(self) -> bool:
        return self.revoked_at is not None

    def to_dict(self) -> dict[str, Any]:
        return {
            "device_id": self.device_id,
            "name": self.name,
            "public_key": self.public_key,
            "client_type": self.client_type,
            "paired_at": self.paired_at,
            "last_seen_at": self.last_seen_at,
            "revoked_at": self.revoked_at,
            "revoked": self.is_revoked,
        }


@dataclass(frozen=True)
class MintedPairingToken:
    token: str
    token_hash: str
    created_at: int
    expires_at: int


def _validate_device_name(name: str) -> str:
    if not isinstance(name, str) or not name.strip():
        raise ProtocolError(ErrorCode.MALFORMED_PAYLOAD, "device name must be a non-empty string.")
    if "\n" in name or "\r" in name:
        raise ProtocolError(ErrorCode.MALFORMED_PAYLOAD, "device name must not contain CR or LF.")
    cleaned = name.strip()
    if len(cleaned) > 64:
        raise ProtocolError(ErrorCode.MALFORMED_PAYLOAD, "device name exceeds maximum length of 64.")
    return cleaned


def _validate_client_type(client_type: str | None) -> str:
    if client_type is None or client_type == "":
        return DEFAULT_CLIENT_TYPE
    if not isinstance(client_type, str) or "\n" in client_type or "\r" in client_type:
        raise ProtocolError(ErrorCode.MALFORMED_PAYLOAD, "client_type must be a valid single-line string.")
    cleaned = client_type.strip()
    if not cleaned or len(cleaned) > 32:
        raise ProtocolError(ErrorCode.MALFORMED_PAYLOAD, "client_type must be 1-32 characters.")
    return cleaned


def _row_to_device(row: sqlite3.Row) -> PairedDevice:
    return PairedDevice(
        device_id=row["device_id"],
        name=row["name"],
        public_key=row["public_key"],
        client_type=row["client_type"],
        paired_at=int(row["paired_at"]),
        last_seen_at=int(row["last_seen_at"]),
        revoked_at=int(row["revoked_at"]) if row["revoked_at"] is not None else None,
    )


class DeviceRegistry:
    """Thread-safe, cross-process SQLite WAL store for paired devices and pairing tokens."""

    def __init__(self, data_dir: Path, filename: str = DEFAULT_REGISTRY_FILENAME) -> None:
        data_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
        os.chmod(data_dir, 0o700)
        self.db_path = data_dir / filename
        self.db_path.touch(mode=0o600, exist_ok=True)
        os.chmod(self.db_path, 0o600)

        self._lock = threading.Lock()
        # isolation_level=None enables explicit BEGIN IMMEDIATE / COMMIT / ROLLBACK control.
        self._db = sqlite3.connect(
            self.db_path,
            check_same_thread=False,
            isolation_level=None,
            timeout=5.0,
        )
        self._db.row_factory = sqlite3.Row
        self._init_schema()

    def _init_schema(self) -> None:
        with self._lock:
            self._db.executescript(
                """
                PRAGMA journal_mode=WAL;
                PRAGMA foreign_keys=ON;
                PRAGMA secure_delete=ON;
                PRAGMA busy_timeout=5000;

                CREATE TABLE IF NOT EXISTS paired_devices (
                    device_id TEXT PRIMARY KEY,
                    name TEXT NOT NULL,
                    public_key TEXT NOT NULL,
                    client_type TEXT NOT NULL DEFAULT 'android',
                    paired_at INTEGER NOT NULL,
                    last_seen_at INTEGER NOT NULL,
                    revoked_at INTEGER
                );
                CREATE INDEX IF NOT EXISTS idx_paired_devices_revoked
                    ON paired_devices(revoked_at);

                CREATE TABLE IF NOT EXISTS pairing_tokens (
                    token_hash TEXT PRIMARY KEY,
                    created_at INTEGER NOT NULL,
                    expires_at INTEGER NOT NULL,
                    used_at INTEGER,
                    used_by_device_id TEXT
                );
                CREATE INDEX IF NOT EXISTS idx_pairing_tokens_expires
                    ON pairing_tokens(expires_at);
                """
            )

    def close(self) -> None:
        with self._lock:
            self._db.close()

    def mint_pairing_token(
        self,
        *,
        ttl_seconds: int = DEFAULT_PAIRING_TTL_SECONDS,
        now: int | None = None,
    ) -> MintedPairingToken:
        """Mint a cryptographically random single-use pairing token and store its SHA-256 hash."""
        if ttl_seconds <= 0:
            raise ValueError("ttl_seconds must be positive")
        created_at = int(time.time()) if now is None else int(now)
        expires_at = created_at + int(ttl_seconds)
        token = b64url_encode(secrets.token_bytes(DEFAULT_PAIRING_TOKEN_BYTES))
        token_hash = token_sha256_hex(token)

        with self._lock:
            self._db.execute("BEGIN IMMEDIATE")
            try:
                self._db.execute(
                    """
                    INSERT INTO pairing_tokens (token_hash, created_at, expires_at, used_at, used_by_device_id)
                    VALUES (?, ?, ?, NULL, NULL)
                    """,
                    (token_hash, created_at, expires_at),
                )
                self._db.execute("COMMIT")
            except Exception:
                self._db.execute("ROLLBACK")
                raise

        return MintedPairingToken(
            token=token,
            token_hash=token_hash,
            created_at=created_at,
            expires_at=expires_at,
        )

    def consume_token_and_register_device(
        self,
        *,
        token: str,
        device_id: str,
        device_name: str,
        public_key: str,
        client_type: str = DEFAULT_CLIENT_TYPE,
        now: int | None = None,
    ) -> PairedDevice:
        """Atomically validate/consume a single-use pairing token and upsert the paired device."""
        validate_device_id(device_id)
        cleaned_name = _validate_device_name(device_name)
        cleaned_client_type = _validate_client_type(client_type)
        pubkey_bytes = b64url_decode(public_key)
        if len(pubkey_bytes) != 32:
            raise ProtocolError(ErrorCode.MALFORMED_PAYLOAD, "Device public key must decode to 32 bytes.")

        server_now = int(time.time()) if now is None else int(now)
        token_hash = token_sha256_hex(token)

        with self._lock:
            self._db.execute("BEGIN IMMEDIATE")
            try:
                row = self._db.execute(
                    """
                    SELECT token_hash, created_at, expires_at, used_at, used_by_device_id
                    FROM pairing_tokens
                    WHERE token_hash = ?
                    """,
                    (token_hash,),
                ).fetchone()

                if row is None:
                    self._db.execute("ROLLBACK")
                    raise ProtocolError(ErrorCode.PAIRING_TOKEN_UNKNOWN, "Pairing token is unknown.")

                if row["used_at"] is not None:
                    self._db.execute("ROLLBACK")
                    raise ProtocolError(ErrorCode.PAIRING_TOKEN_USED, "Pairing token has already been used.")

                if int(row["expires_at"]) < server_now:
                    self._db.execute("ROLLBACK")
                    raise ProtocolError(ErrorCode.PAIRING_TOKEN_EXPIRED, "Pairing token has expired.")

                cur = self._db.execute(
                    """
                    UPDATE pairing_tokens
                    SET used_at = ?, used_by_device_id = ?
                    WHERE token_hash = ? AND used_at IS NULL
                    """,
                    (server_now, device_id, token_hash),
                )
                if cur.rowcount != 1:
                    self._db.execute("ROLLBACK")
                    raise ProtocolError(ErrorCode.PAIRING_TOKEN_USED, "Pairing token has already been used.")

                self._db.execute(
                    """
                    INSERT INTO paired_devices (
                        device_id, name, public_key, client_type, paired_at, last_seen_at, revoked_at
                    )
                    VALUES (?, ?, ?, ?, ?, ?, NULL)
                    ON CONFLICT(device_id) DO UPDATE SET
                        name = excluded.name,
                        public_key = excluded.public_key,
                        client_type = excluded.client_type,
                        paired_at = excluded.paired_at,
                        last_seen_at = excluded.last_seen_at,
                        revoked_at = NULL
                    """,
                    (
                        device_id,
                        cleaned_name,
                        public_key,
                        cleaned_client_type,
                        server_now,
                        server_now,
                    ),
                )
                self._db.execute("COMMIT")
            except ProtocolError:
                raise
            except Exception:
                self._db.execute("ROLLBACK")
                raise

        return PairedDevice(
            device_id=device_id,
            name=cleaned_name,
            public_key=public_key,
            client_type=cleaned_client_type,
            paired_at=server_now,
            last_seen_at=server_now,
            revoked_at=None,
        )

    def get_device(self, device_id: str) -> PairedDevice | None:
        with self._lock:
            row = self._db.execute(
                """
                SELECT device_id, name, public_key, client_type, paired_at, last_seen_at, revoked_at
                FROM paired_devices
                WHERE device_id = ?
                """,
                (device_id,),
            ).fetchone()
        return _row_to_device(row) if row is not None else None

    def list_devices(self, *, include_revoked: bool = True) -> list[PairedDevice]:
        query = (
            "SELECT device_id, name, public_key, client_type, paired_at, last_seen_at, revoked_at "
            "FROM paired_devices"
        )
        if not include_revoked:
            query += " WHERE revoked_at IS NULL"
        query += " ORDER BY paired_at DESC, device_id ASC"
        with self._lock:
            rows = self._db.execute(query).fetchall()
        return [_row_to_device(r) for r in rows]

    def rename_device(self, device_id: str, new_name: str) -> PairedDevice | None:
        cleaned_name = _validate_device_name(new_name)
        with self._lock:
            self._db.execute("BEGIN IMMEDIATE")
            try:
                cur = self._db.execute(
                    "UPDATE paired_devices SET name = ? WHERE device_id = ?",
                    (cleaned_name, device_id),
                )
                if cur.rowcount == 0:
                    self._db.execute("ROLLBACK")
                    return None
                row = self._db.execute(
                    """
                    SELECT device_id, name, public_key, client_type, paired_at, last_seen_at, revoked_at
                    FROM paired_devices
                    WHERE device_id = ?
                    """,
                    (device_id,),
                ).fetchone()
                self._db.execute("COMMIT")
            except Exception:
                self._db.execute("ROLLBACK")
                raise
        return _row_to_device(row) if row is not None else None

    def revoke_device(self, device_id: str, *, now: int | None = None) -> PairedDevice | None:
        revoked_at = int(time.time()) if now is None else int(now)
        with self._lock:
            self._db.execute("BEGIN IMMEDIATE")
            try:
                cur = self._db.execute(
                    """
                    UPDATE paired_devices
                    SET revoked_at = COALESCE(revoked_at, ?)
                    WHERE device_id = ?
                    """,
                    (revoked_at, device_id),
                )
                if cur.rowcount == 0:
                    self._db.execute("ROLLBACK")
                    return None
                row = self._db.execute(
                    """
                    SELECT device_id, name, public_key, client_type, paired_at, last_seen_at, revoked_at
                    FROM paired_devices
                    WHERE device_id = ?
                    """,
                    (device_id,),
                ).fetchone()
                self._db.execute("COMMIT")
            except Exception:
                self._db.execute("ROLLBACK")
                raise
        return _row_to_device(row) if row is not None else None

    def touch_last_seen(
        self,
        device_id: str,
        *,
        now: int | None = None,
        min_interval_sec: int = 60,
    ) -> bool:
        """Throttled update of last_seen_at for active paired devices."""
        ts = int(time.time()) if now is None else int(now)
        cutoff = ts - max(0, int(min_interval_sec))
        with self._lock:
            self._db.execute("BEGIN IMMEDIATE")
            try:
                cur = self._db.execute(
                    """
                    UPDATE paired_devices
                    SET last_seen_at = ?
                    WHERE device_id = ? AND revoked_at IS NULL AND last_seen_at <= ?
                    """,
                    (ts, device_id, cutoff),
                )
                self._db.execute("COMMIT")
                return cur.rowcount > 0
            except Exception:
                self._db.execute("ROLLBACK")
                raise

    def prune_expired_tokens(self, *, older_than_sec: int = 86400, now: int | None = None) -> int:
        """Remove pairing tokens that expired more than older_than_sec ago."""
        cutoff = (int(time.time()) if now is None else int(now)) - max(0, int(older_than_sec))
        with self._lock:
            self._db.execute("BEGIN IMMEDIATE")
            try:
                cur = self._db.execute(
                    "DELETE FROM pairing_tokens WHERE expires_at < ?",
                    (cutoff,),
                )
                self._db.execute("COMMIT")
                return cur.rowcount
            except Exception:
                self._db.execute("ROLLBACK")
                raise
