"""Authoritative recoverable SQLite + FTS5 session repository for Lane 2.

Explicitly separates:
1. Provider-independent committed conversation turns (strict user_id + session_id isolation,
   monotonic sequence numbers, FTS5 search, durable bridge sync tracking).
2. Visual/environmental summaries (configurable retention, no raw frames stored, incognito-gated).
3. Background specialist & tool execution records with provenance (integrated with WS7).
4. Opaque provider-internal audio/KV state — explicitly NON-TRANSFERABLE and never persisted;
   crash/restart recovery replays committed history into a fresh provider session.
"""

from __future__ import annotations

import json
import os
import sqlite3
import threading
import time
import uuid
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from pax_pipecat.delegation.models import DelegationTaskRecord
from pax_pipecat.state.redaction import redact_mapping, redact_text

DEFAULT_USER_ID = "default"
VALID_ROLES = frozenset({"user", "assistant", "developer", "system"})


class SessionAccessError(PermissionError):
    """Raised when a caller attempts to access a session owned by another user."""


@dataclass
class SessionRecoveryBundle:
    """Provider-independent committed history reconstructed for session recovery."""

    session_id: str
    user_id: str
    source: str  # "local_sqlite" | "bridge_memory" | "merged" | "empty"
    turns: list[dict[str, Any]] = field(default_factory=list)
    visual_summaries: list[dict[str, Any]] = field(default_factory=list)
    delegations: list[dict[str, Any]] = field(default_factory=list)
    last_seq: int = 0

    def to_llm_messages(self, *, max_turns: int = 40) -> list[dict[str, str]]:
        """Build provider-independent LLMContext messages suitable for any S2S provider."""
        messages: list[dict[str, str]] = []
        recent_turns = self.turns[-max_turns:] if max_turns > 0 else self.turns
        for item in recent_turns:
            role = item.get("role", "user")
            if role not in {"user", "assistant", "developer", "system"}:
                role = "user"
            text = str(item.get("text") or "").strip()
            if text:
                messages.append({"role": role, "content": text})

        extra_notes: list[str] = []
        for vis in self.visual_summaries[-5:]:
            summary = str(vis.get("summary") or "").strip()
            if summary:
                extra_notes.append(f"- Visual context ({vis.get('source') or 'camera'}): {summary}")
        for task in self.delegations[-5:]:
            status = task.get("status", "unknown")
            spec = task.get("executed_specialist") or task.get("requested_specialist") or "specialist"
            snippet = str(task.get("result_text") or task.get("error") or "").strip()
            if snippet:
                extra_notes.append(f"- Specialist [{spec} | {status}]: {snippet[:300]}")

        if extra_notes:
            messages.append(
                {
                    "role": "developer",
                    "content": "[Recovered session context]\n" + "\n".join(extra_notes),
                }
            )
        return messages

    def to_system_briefing(self, *, max_turns: int = 12) -> str:
        """Render a compact text briefing suitable for prepending to a fresh provider prompt."""
        lines: list[str] = []
        recent_turns = self.turns[-max_turns:] if max_turns > 0 else self.turns
        if recent_turns:
            lines.append(f"Prior committed turns from session {self.session_id} (source={self.source}):")
            for item in recent_turns:
                role = str(item.get("role") or "user").capitalize()
                lines.append(f"- [{role}] {item.get('text', '')}")
        if self.visual_summaries:
            lines.append("Recent visual summaries:")
            for vis in self.visual_summaries[-3:]:
                lines.append(f"- {vis.get('summary', '')}")
        if self.delegations:
            lines.append("Recent background specialist results:")
            for task in self.delegations[-3:]:
                spec = task.get("executed_specialist") or task.get("requested_specialist") or "specialist"
                snippet = str(task.get("result_text") or task.get("error") or task.get("status") or "")
                lines.append(f"- ({spec}) {snippet[:240]}")
        return "\n".join(lines).strip()

    def public_summary(self) -> dict[str, Any]:
        return {
            "session_id": self.session_id,
            "user_id": self.user_id,
            "source": self.source,
            "turn_count": len(self.turns),
            "last_seq": self.last_seq,
            "visual_summary_count": len(self.visual_summaries),
            "delegation_count": len(self.delegations),
            "turns": self.turns,
            "visual_summaries": self.visual_summaries,
            "delegations": self.delegations,
            "messages": self.to_llm_messages(),
        }


class Lane2SessionStateRepository:
    """Thread-safe SQLite + FTS5 repository for recoverable Lane 2 session state."""

    def __init__(
        self,
        db_path: str | Path | None = None,
        *,
        ttl_days: int = 30,
        default_incognito: bool = False,
        retain_visual_summaries: bool = True,
        retain_raw_frames: bool = False,
    ) -> None:
        self._db_path_str = str(db_path) if db_path is not None else ":memory:"
        self.ttl_days = max(0, int(ttl_days))
        self.default_incognito = bool(default_incognito)
        self.retain_visual_summaries = bool(retain_visual_summaries)
        self.retain_raw_frames = bool(retain_raw_frames)
        self._lock = threading.RLock()
        self._incognito_sessions: set[str] = set()
        self._session_owners: dict[str, str] = {}

        if self._db_path_str != ":memory:":
            path = Path(self._db_path_str)
            path.parent.mkdir(parents=True, exist_ok=True)
            if not path.exists():
                fd = os.open(path, os.O_CREAT | os.O_RDWR, 0o600)
                os.close(fd)
            else:
                try:
                    os.chmod(path, 0o600)
                except OSError:
                    pass

        self._conn = sqlite3.connect(self._db_path_str, check_same_thread=False)
        self._conn.row_factory = sqlite3.Row
        self._fts_enabled = False
        self._init_schema()

    def _init_schema(self) -> None:
        with self._lock:
            self._conn.executescript(
                """
                PRAGMA journal_mode=WAL;
                PRAGMA foreign_keys=ON;
                PRAGMA secure_delete=ON;

                CREATE TABLE IF NOT EXISTS sessions (
                    session_id TEXT PRIMARY KEY,
                    user_id TEXT NOT NULL,
                    provider_id TEXT NOT NULL DEFAULT '',
                    model TEXT NOT NULL DEFAULT '',
                    voice TEXT NOT NULL DEFAULT '',
                    status TEXT NOT NULL DEFAULT 'active',
                    created_at REAL NOT NULL,
                    updated_at REAL NOT NULL,
                    ended_at REAL,
                    expires_at REAL,
                    metadata_json TEXT NOT NULL DEFAULT '{}'
                );
                CREATE INDEX IF NOT EXISTS idx_sessions_user_updated
                    ON sessions(user_id, updated_at DESC);

                CREATE TABLE IF NOT EXISTS turns (
                    id TEXT PRIMARY KEY,
                    session_id TEXT NOT NULL REFERENCES sessions(session_id) ON DELETE CASCADE,
                    user_id TEXT NOT NULL,
                    seq INTEGER NOT NULL,
                    role TEXT NOT NULL,
                    text TEXT NOT NULL,
                    source TEXT NOT NULL DEFAULT 'speech',
                    created_at REAL NOT NULL,
                    expires_at REAL,
                    provenance_json TEXT NOT NULL DEFAULT '{}',
                    synced_to_bridge INTEGER NOT NULL DEFAULT 0,
                    UNIQUE(session_id, seq)
                );
                CREATE INDEX IF NOT EXISTS idx_turns_session_seq
                    ON turns(session_id, seq ASC);
                CREATE INDEX IF NOT EXISTS idx_turns_user_created
                    ON turns(user_id, created_at DESC);
                CREATE INDEX IF NOT EXISTS idx_turns_unsynced
                    ON turns(synced_to_bridge, session_id, seq ASC);

                CREATE TABLE IF NOT EXISTS visual_summaries (
                    id TEXT PRIMARY KEY,
                    session_id TEXT NOT NULL REFERENCES sessions(session_id) ON DELETE CASCADE,
                    user_id TEXT NOT NULL,
                    summary TEXT NOT NULL,
                    source TEXT NOT NULL DEFAULT 'camera',
                    capture_id TEXT,
                    mode TEXT NOT NULL DEFAULT 'still',
                    width INTEGER,
                    height INTEGER,
                    created_at REAL NOT NULL,
                    expires_at REAL
                );
                CREATE INDEX IF NOT EXISTS idx_visual_session_created
                    ON visual_summaries(session_id, created_at ASC);

                CREATE TABLE IF NOT EXISTS delegation_records (
                    task_id TEXT PRIMARY KEY,
                    session_id TEXT NOT NULL REFERENCES sessions(session_id) ON DELETE CASCADE,
                    user_id TEXT NOT NULL,
                    requested_specialist TEXT NOT NULL DEFAULT '',
                    executed_specialist TEXT NOT NULL DEFAULT '',
                    status TEXT NOT NULL,
                    prompt TEXT NOT NULL DEFAULT '',
                    result_text TEXT NOT NULL DEFAULT '',
                    error TEXT NOT NULL DEFAULT '',
                    provenance_json TEXT NOT NULL DEFAULT '{}',
                    created_at REAL NOT NULL,
                    updated_at REAL NOT NULL,
                    expires_at REAL
                );
                CREATE INDEX IF NOT EXISTS idx_delegations_session_updated
                    ON delegation_records(session_id, updated_at ASC);
                """
            )
            try:
                self._conn.executescript(
                    """
                    CREATE VIRTUAL TABLE IF NOT EXISTS turns_fts USING fts5(
                        text,
                        session_id UNINDEXED,
                        user_id UNINDEXED,
                        role UNINDEXED,
                        content='turns',
                        content_rowid='rowid'
                    );
                    CREATE TRIGGER IF NOT EXISTS turns_ai AFTER INSERT ON turns BEGIN
                        INSERT INTO turns_fts(rowid, text, session_id, user_id, role)
                        VALUES (new.rowid, new.text, new.session_id, new.user_id, new.role);
                    END;
                    CREATE TRIGGER IF NOT EXISTS turns_ad AFTER DELETE ON turns BEGIN
                        INSERT INTO turns_fts(turns_fts, rowid, text, session_id, user_id, role)
                        VALUES ('delete', old.rowid, old.text, old.session_id, old.user_id, old.role);
                    END;
                    CREATE TRIGGER IF NOT EXISTS turns_au AFTER UPDATE ON turns BEGIN
                        INSERT INTO turns_fts(turns_fts, rowid, text, session_id, user_id, role)
                        VALUES ('delete', old.rowid, old.text, old.session_id, old.user_id, old.role);
                        INSERT INTO turns_fts(rowid, text, session_id, user_id, role)
                        VALUES (new.rowid, new.text, new.session_id, new.user_id, new.role);
                    END;
                    """
                )
                self._fts_enabled = True
            except sqlite3.OperationalError:
                self._fts_enabled = False
            self._conn.commit()

    def close(self) -> None:
        with self._lock:
            self._conn.close()

    def _compute_expires(self, now: float) -> float | None:
        if self.ttl_days <= 0:
            return None
        return now + (self.ttl_days * 86400.0)

    def is_incognito(self, session_id: str) -> bool:
        with self._lock:
            return session_id in self._incognito_sessions

    def owner_of(self, session_id: str) -> str | None:
        with self._lock:
            cached = self._session_owners.get(session_id)
            if cached is not None:
                return cached
            row = self._conn.execute(
                "SELECT user_id FROM sessions WHERE session_id = ?",
                (session_id,),
            ).fetchone()
            if row is None:
                return None
            owner = str(row["user_id"])
            self._session_owners[session_id] = owner
            return owner

    def _verify_owner_locked(self, session_id: str, user_id: str) -> str | None:
        row = self._conn.execute(
            "SELECT user_id FROM sessions WHERE session_id = ?",
            (session_id,),
        ).fetchone()
        if row is None:
            return None
        owner = str(row["user_id"])
        if owner != user_id:
            raise SessionAccessError(
                f"Session '{session_id}' belongs to a different user and cannot be accessed"
            )
        return owner

    def create_or_resume_session(
        self,
        session_id: str,
        *,
        user_id: str = DEFAULT_USER_ID,
        provider_id: str = "",
        model: str = "",
        voice: str = "",
        incognito: bool | None = None,
        metadata: dict[str, Any] | None = None,
        now: float | None = None,
    ) -> dict[str, Any]:
        """Register or resume a Lane 2 session; incognito sessions write zero rows."""
        effective_user = (user_id or DEFAULT_USER_ID).strip() or DEFAULT_USER_ID
        effective_incognito = self.default_incognito if incognito is None else bool(incognito)
        ts = float(now if now is not None else time.time())

        with self._lock:
            if effective_incognito:
                self._incognito_sessions.add(session_id)
                self._session_owners[session_id] = effective_user
                return {
                    "session_id": session_id,
                    "user_id": effective_user,
                    "provider_id": provider_id,
                    "model": model,
                    "voice": voice,
                    "incognito": True,
                    "persisted": False,
                }

            self._incognito_sessions.discard(session_id)
            existing_owner = self._verify_owner_locked(session_id, effective_user)
            safe_meta = redact_mapping(metadata)
            expires = self._compute_expires(ts)

            if existing_owner is None:
                self._conn.execute(
                    """
                    INSERT INTO sessions(
                        session_id, user_id, provider_id, model, voice, status,
                        created_at, updated_at, ended_at, expires_at, metadata_json
                    ) VALUES (?, ?, ?, ?, ?, 'active', ?, ?, NULL, ?, ?)
                    """,
                    (
                        session_id,
                        effective_user,
                        provider_id,
                        model,
                        voice,
                        ts,
                        ts,
                        expires,
                        json.dumps(safe_meta, sort_keys=True),
                    ),
                )
            else:
                self._conn.execute(
                    """
                    UPDATE sessions
                    SET provider_id = CASE WHEN ? != '' THEN ? ELSE provider_id END,
                        model = CASE WHEN ? != '' THEN ? ELSE model END,
                        voice = CASE WHEN ? != '' THEN ? ELSE voice END,
                        status = 'active',
                        updated_at = ?,
                        ended_at = NULL,
                        expires_at = ?
                    WHERE session_id = ? AND user_id = ?
                    """,
                    (
                        provider_id,
                        provider_id,
                        model,
                        model,
                        voice,
                        voice,
                        ts,
                        expires,
                        session_id,
                        effective_user,
                    ),
                )
            self._conn.commit()
            self._session_owners[session_id] = effective_user
            return {
                "session_id": session_id,
                "user_id": effective_user,
                "provider_id": provider_id,
                "model": model,
                "voice": voice,
                "incognito": False,
                "persisted": True,
            }

    def mark_session_ended(self, session_id: str, *, now: float | None = None) -> None:
        ts = float(now if now is not None else time.time())
        with self._lock:
            if session_id in self._incognito_sessions:
                return
            self._conn.execute(
                "UPDATE sessions SET status = 'ended', ended_at = ?, updated_at = ? WHERE session_id = ?",
                (ts, ts, session_id),
            )
            self._conn.commit()

    def append_turn(
        self,
        session_id: str,
        *,
        role: str,
        text: str,
        user_id: str | None = None,
        source: str = "speech",
        provenance: dict[str, Any] | None = None,
        turn_id: str | None = None,
        created_at: float | None = None,
        synced_to_bridge: bool = False,
    ) -> dict[str, Any] | None:
        """Commit one redacted turn with monotonic per-session sequence numbering."""
        cleaned_text = redact_text(text.strip())
        if not cleaned_text:
            return None
        norm_role = role.strip().lower()
        if norm_role not in VALID_ROLES:
            norm_role = "user"
        ts = float(created_at if created_at is not None else time.time())

        with self._lock:
            if session_id in self._incognito_sessions:
                return None

            resolved_user = (
                user_id.strip()
                if user_id and user_id.strip()
                else (self.owner_of(session_id) or DEFAULT_USER_ID)
            )
            existing_owner = self._verify_owner_locked(session_id, resolved_user)
            if existing_owner is None:
                if self.default_incognito:
                    self._incognito_sessions.add(session_id)
                    self._session_owners[session_id] = resolved_user
                    return None
                self.create_or_resume_session(
                    session_id,
                    user_id=resolved_user,
                    incognito=False,
                    now=ts,
                )

            if turn_id:
                existing = self._conn.execute(
                    "SELECT id, session_id, user_id, seq, role, text, source, created_at, provenance_json, synced_to_bridge FROM turns WHERE id = ?",
                    (turn_id,),
                ).fetchone()
                if existing is not None:
                    return self._row_to_turn(existing)

            seq_row = self._conn.execute(
                "SELECT COALESCE(MAX(seq), 0) AS max_seq FROM turns WHERE session_id = ?",
                (session_id,),
            ).fetchone()
            next_seq = int(seq_row["max_seq"]) + 1
            resolved_id = turn_id or f"{session_id}:{next_seq}:{uuid.uuid4().hex[:6]}"
            safe_prov = redact_mapping(provenance)
            expires = self._compute_expires(ts)

            self._conn.execute(
                """
                INSERT INTO turns(
                    id, session_id, user_id, seq, role, text, source,
                    created_at, expires_at, provenance_json, synced_to_bridge
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    resolved_id,
                    session_id,
                    resolved_user,
                    next_seq,
                    norm_role,
                    cleaned_text,
                    source,
                    ts,
                    expires,
                    json.dumps(safe_prov, sort_keys=True),
                    1 if synced_to_bridge else 0,
                ),
            )
            self._conn.execute(
                "UPDATE sessions SET updated_at = ? WHERE session_id = ?",
                (ts, session_id),
            )
            self._conn.commit()
            return {
                "id": resolved_id,
                "session_id": session_id,
                "user_id": resolved_user,
                "seq": next_seq,
                "role": norm_role,
                "text": cleaned_text,
                "source": source,
                "created_at": ts,
                "provenance": safe_prov,
                "synced_to_bridge": bool(synced_to_bridge),
            }

    def record_visual_summary(
        self,
        session_id: str,
        *,
        summary: str,
        user_id: str | None = None,
        source: str = "camera",
        capture_id: str | None = None,
        mode: str = "still",
        width: int | None = None,
        height: int | None = None,
        created_at: float | None = None,
    ) -> dict[str, Any] | None:
        """Store a redacted visual/environmental summary (never raw image bytes)."""
        if not self.retain_visual_summaries:
            return None
        cleaned = redact_text(summary.strip(), max_chars=4096)
        if not cleaned:
            return None
        ts = float(created_at if created_at is not None else time.time())

        with self._lock:
            if session_id in self._incognito_sessions:
                return None
            resolved_user = (
                user_id.strip()
                if user_id and user_id.strip()
                else (self.owner_of(session_id) or DEFAULT_USER_ID)
            )
            existing_owner = self._verify_owner_locked(session_id, resolved_user)
            if existing_owner is None:
                if self.default_incognito:
                    return None
                self.create_or_resume_session(session_id, user_id=resolved_user, incognito=False, now=ts)

            rec_id = f"vis_{uuid.uuid4().hex[:12]}"
            expires = self._compute_expires(ts)
            self._conn.execute(
                """
                INSERT INTO visual_summaries(
                    id, session_id, user_id, summary, source, capture_id,
                    mode, width, height, created_at, expires_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    rec_id,
                    session_id,
                    resolved_user,
                    cleaned,
                    source or "camera",
                    capture_id,
                    mode,
                    width,
                    height,
                    ts,
                    expires,
                ),
            )
            self._conn.execute(
                "UPDATE sessions SET updated_at = ? WHERE session_id = ?",
                (ts, session_id),
            )
            self._conn.commit()
            return {
                "id": rec_id,
                "session_id": session_id,
                "user_id": resolved_user,
                "summary": cleaned,
                "source": source or "camera",
                "capture_id": capture_id,
                "mode": mode,
                "width": width,
                "height": height,
                "created_at": ts,
            }

    def upsert_delegation_record(
        self,
        record: DelegationTaskRecord,
        *,
        user_id: str | None = None,
    ) -> dict[str, Any] | None:
        """Persist or update a WS7 background specialist delegation record with provenance."""
        session_id = record.session_id
        with self._lock:
            if session_id in self._incognito_sessions:
                return None
            resolved_user = (
                user_id.strip()
                if user_id and user_id.strip()
                else (self.owner_of(session_id) or DEFAULT_USER_ID)
            )
            existing_owner = self._verify_owner_locked(session_id, resolved_user)
            if existing_owner is None:
                if self.default_incognito:
                    return None
                self.create_or_resume_session(
                    session_id,
                    user_id=resolved_user,
                    incognito=False,
                    now=record.created_at,
                )

            ts = record.finished_at or record.started_at or record.created_at or time.time()
            expires = self._compute_expires(record.created_at or ts)
            safe_prompt = redact_text(record.prompt or "")
            safe_result = redact_text(record.result_text or "")
            safe_error = redact_text(record.error or "")
            safe_prov = redact_mapping(record.provenance)

            self._conn.execute(
                """
                INSERT INTO delegation_records(
                    task_id, session_id, user_id, requested_specialist, executed_specialist,
                    status, prompt, result_text, error, provenance_json,
                    created_at, updated_at, expires_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(task_id) DO UPDATE SET
                    executed_specialist = excluded.executed_specialist,
                    status = excluded.status,
                    result_text = excluded.result_text,
                    error = excluded.error,
                    provenance_json = excluded.provenance_json,
                    updated_at = excluded.updated_at,
                    expires_at = excluded.expires_at
                """,
                (
                    record.task_id,
                    session_id,
                    resolved_user,
                    record.specialist,
                    record.executed_specialist,
                    record.status.value,
                    safe_prompt,
                    safe_result,
                    safe_error,
                    json.dumps(safe_prov, sort_keys=True),
                    record.created_at,
                    ts,
                    expires,
                ),
            )
            self._conn.commit()
            return {
                "task_id": record.task_id,
                "session_id": session_id,
                "user_id": resolved_user,
                "requested_specialist": record.specialist,
                "executed_specialist": record.executed_specialist,
                "status": record.status.value,
                "prompt": safe_prompt,
                "result_text": safe_result,
                "error": safe_error,
                "provenance": safe_prov,
                "created_at": record.created_at,
                "updated_at": ts,
            }

    def list_sessions(self, *, user_id: str = DEFAULT_USER_ID, limit: int = 50) -> list[dict[str, Any]]:
        effective_user = (user_id or DEFAULT_USER_ID).strip() or DEFAULT_USER_ID
        with self._lock:
            rows = self._conn.execute(
                """
                SELECT s.*,
                       (SELECT COUNT(*) FROM turns t WHERE t.session_id = s.session_id) AS turn_count,
                       (SELECT COUNT(*) FROM visual_summaries v WHERE v.session_id = s.session_id) AS visual_count,
                       (SELECT COUNT(*) FROM delegation_records d WHERE d.session_id = s.session_id) AS delegation_count
                FROM sessions s
                WHERE s.user_id = ?
                ORDER BY s.updated_at DESC
                LIMIT ?
                """,
                (effective_user, max(1, min(limit, 500))),
            ).fetchall()
            return [
                {
                    "session_id": str(r["session_id"]),
                    "user_id": str(r["user_id"]),
                    "provider_id": str(r["provider_id"]),
                    "model": str(r["model"]),
                    "voice": str(r["voice"]),
                    "status": str(r["status"]),
                    "created_at": float(r["created_at"]),
                    "updated_at": float(r["updated_at"]),
                    "ended_at": float(r["ended_at"]) if r["ended_at"] is not None else None,
                    "turn_count": int(r["turn_count"]),
                    "visual_summary_count": int(r["visual_count"]),
                    "delegation_count": int(r["delegation_count"]),
                    "metadata": json.loads(r["metadata_json"] or "{}"),
                }
                for r in rows
            ]

    def get_session(self, session_id: str, *, user_id: str = DEFAULT_USER_ID) -> dict[str, Any] | None:
        effective_user = (user_id or DEFAULT_USER_ID).strip() or DEFAULT_USER_ID
        with self._lock:
            row = self._conn.execute(
                "SELECT * FROM sessions WHERE session_id = ? AND user_id = ?",
                (session_id, effective_user),
            ).fetchone()
            if row is None:
                return None
            turns = self.get_turns(session_id, user_id=effective_user)
            visuals = self.get_visual_summaries(session_id, user_id=effective_user)
            delegations = self.get_delegations(session_id, user_id=effective_user)
            return {
                "session_id": str(row["session_id"]),
                "user_id": str(row["user_id"]),
                "provider_id": str(row["provider_id"]),
                "model": str(row["model"]),
                "voice": str(row["voice"]),
                "status": str(row["status"]),
                "created_at": float(row["created_at"]),
                "updated_at": float(row["updated_at"]),
                "ended_at": float(row["ended_at"]) if row["ended_at"] is not None else None,
                "metadata": json.loads(row["metadata_json"] or "{}"),
                "turns": turns,
                "visual_summaries": visuals,
                "delegations": delegations,
            }

    def get_turns(
        self,
        session_id: str,
        *,
        user_id: str = DEFAULT_USER_ID,
        after_seq: int = 0,
        limit: int = 500,
    ) -> list[dict[str, Any]]:
        effective_user = (user_id or DEFAULT_USER_ID).strip() or DEFAULT_USER_ID
        with self._lock:
            rows = self._conn.execute(
                """
                SELECT id, session_id, user_id, seq, role, text, source,
                       created_at, provenance_json, synced_to_bridge
                FROM turns
                WHERE session_id = ? AND user_id = ? AND seq > ?
                ORDER BY seq ASC
                LIMIT ?
                """,
                (session_id, effective_user, int(after_seq), max(1, limit)),
            ).fetchall()
            return [self._row_to_turn(r) for r in rows]

    def get_visual_summaries(
        self,
        session_id: str,
        *,
        user_id: str = DEFAULT_USER_ID,
        limit: int = 100,
    ) -> list[dict[str, Any]]:
        effective_user = (user_id or DEFAULT_USER_ID).strip() or DEFAULT_USER_ID
        with self._lock:
            rows = self._conn.execute(
                """
                SELECT id, session_id, user_id, summary, source, capture_id,
                       mode, width, height, created_at
                FROM visual_summaries
                WHERE session_id = ? AND user_id = ?
                ORDER BY created_at ASC
                LIMIT ?
                """,
                (session_id, effective_user, max(1, limit)),
            ).fetchall()
            return [
                {
                    "id": str(r["id"]),
                    "session_id": str(r["session_id"]),
                    "user_id": str(r["user_id"]),
                    "summary": str(r["summary"]),
                    "source": str(r["source"]),
                    "capture_id": r["capture_id"],
                    "mode": str(r["mode"]),
                    "width": r["width"],
                    "height": r["height"],
                    "created_at": float(r["created_at"]),
                }
                for r in rows
            ]

    def get_delegations(
        self,
        session_id: str,
        *,
        user_id: str = DEFAULT_USER_ID,
        limit: int = 100,
    ) -> list[dict[str, Any]]:
        effective_user = (user_id or DEFAULT_USER_ID).strip() or DEFAULT_USER_ID
        with self._lock:
            rows = self._conn.execute(
                """
                SELECT task_id, session_id, user_id, requested_specialist, executed_specialist,
                       status, prompt, result_text, error, provenance_json, created_at, updated_at
                FROM delegation_records
                WHERE session_id = ? AND user_id = ?
                ORDER BY created_at ASC
                LIMIT ?
                """,
                (session_id, effective_user, max(1, limit)),
            ).fetchall()
            return [
                {
                    "task_id": str(r["task_id"]),
                    "session_id": str(r["session_id"]),
                    "user_id": str(r["user_id"]),
                    "requested_specialist": str(r["requested_specialist"]),
                    "executed_specialist": str(r["executed_specialist"]),
                    "status": str(r["status"]),
                    "prompt": str(r["prompt"]),
                    "result_text": str(r["result_text"]),
                    "error": str(r["error"]),
                    "provenance": json.loads(r["provenance_json"] or "{}"),
                    "created_at": float(r["created_at"]),
                    "updated_at": float(r["updated_at"]),
                }
                for r in rows
            ]

    def search_turns(
        self,
        query: str,
        *,
        user_id: str = DEFAULT_USER_ID,
        session_id: str | None = None,
        limit: int = 25,
    ) -> list[dict[str, Any]]:
        """Full-text search across committed turns, strictly scoped to user_id."""
        effective_user = (user_id or DEFAULT_USER_ID).strip() or DEFAULT_USER_ID
        q = query.strip()
        if not q:
            return []
        capped = max(1, min(limit, 200))

        with self._lock:
            if self._fts_enabled:
                tokens = [tok.replace('"', "") for tok in q.split() if tok.replace('"', "")]
                fts_expr = " ".join(f'"{tok}"' for tok in tokens)
                if fts_expr:
                    try:
                        if session_id:
                            rows = self._conn.execute(
                                """
                                SELECT t.id, t.session_id, t.user_id, t.seq, t.role, t.text,
                                       t.source, t.created_at, t.provenance_json, t.synced_to_bridge
                                FROM turns_fts f
                                JOIN turns t ON t.rowid = f.rowid
                                WHERE turns_fts MATCH ? AND t.user_id = ? AND t.session_id = ?
                                ORDER BY bm25(turns_fts), t.created_at DESC
                                LIMIT ?
                                """,
                                (fts_expr, effective_user, session_id, capped),
                            ).fetchall()
                        else:
                            rows = self._conn.execute(
                                """
                                SELECT t.id, t.session_id, t.user_id, t.seq, t.role, t.text,
                                       t.source, t.created_at, t.provenance_json, t.synced_to_bridge
                                FROM turns_fts f
                                JOIN turns t ON t.rowid = f.rowid
                                WHERE turns_fts MATCH ? AND t.user_id = ?
                                ORDER BY bm25(turns_fts), t.created_at DESC
                                LIMIT ?
                                """,
                                (fts_expr, effective_user, capped),
                            ).fetchall()
                        return [self._row_to_turn(r) for r in rows]
                    except sqlite3.OperationalError:
                        pass

            like = f"%{q}%"
            if session_id:
                rows = self._conn.execute(
                    """
                    SELECT id, session_id, user_id, seq, role, text, source,
                           created_at, provenance_json, synced_to_bridge
                    FROM turns
                    WHERE user_id = ? AND session_id = ? AND text LIKE ?
                    ORDER BY created_at DESC
                    LIMIT ?
                    """,
                    (effective_user, session_id, like, capped),
                ).fetchall()
            else:
                rows = self._conn.execute(
                    """
                    SELECT id, session_id, user_id, seq, role, text, source,
                           created_at, provenance_json, synced_to_bridge
                    FROM turns
                    WHERE user_id = ? AND text LIKE ?
                    ORDER BY created_at DESC
                    LIMIT ?
                    """,
                    (effective_user, like, capped),
                ).fetchall()
            return [self._row_to_turn(r) for r in rows]

    def get_unsynced_turns(
        self,
        *,
        session_id: str | None = None,
        limit: int = 200,
    ) -> list[dict[str, Any]]:
        with self._lock:
            if session_id:
                rows = self._conn.execute(
                    """
                    SELECT id, session_id, user_id, seq, role, text, source,
                           created_at, provenance_json, synced_to_bridge
                    FROM turns
                    WHERE synced_to_bridge = 0 AND session_id = ?
                    ORDER BY seq ASC
                    LIMIT ?
                    """,
                    (session_id, max(1, limit)),
                ).fetchall()
            else:
                rows = self._conn.execute(
                    """
                    SELECT id, session_id, user_id, seq, role, text, source,
                           created_at, provenance_json, synced_to_bridge
                    FROM turns
                    WHERE synced_to_bridge = 0
                    ORDER BY created_at ASC, seq ASC
                    LIMIT ?
                    """,
                    (max(1, limit),),
                ).fetchall()
            return [self._row_to_turn(r) for r in rows]

    def mark_turns_synced(self, turn_ids: list[str]) -> int:
        if not turn_ids:
            return 0
        with self._lock:
            placeholders = ",".join("?" for _ in turn_ids)
            cur = self._conn.execute(
                f"UPDATE turns SET synced_to_bridge = 1 WHERE id IN ({placeholders})",
                tuple(turn_ids),
            )
            self._conn.commit()
            return cur.rowcount

    def build_recovery_bundle(
        self,
        session_id: str,
        *,
        user_id: str = DEFAULT_USER_ID,
        bridge_turns: list[dict[str, Any]] | None = None,
        persist_imported: bool = True,
    ) -> SessionRecoveryBundle:
        """Reconstruct committed provider-independent state from local SQLite + optional bridge turns."""
        effective_user = (user_id or DEFAULT_USER_ID).strip() or DEFAULT_USER_ID
        with self._lock:
            existing_owner = self._verify_owner_locked(session_id, effective_user)
            local_turns = (
                self.get_turns(session_id, user_id=effective_user)
                if existing_owner is not None
                else []
            )
            visuals = (
                self.get_visual_summaries(session_id, user_id=effective_user)
                if existing_owner is not None
                else []
            )
            delegations = (
                self.get_delegations(session_id, user_id=effective_user)
                if existing_owner is not None
                else []
            )

            imported_count = 0
            if bridge_turns:
                seen_ids = {t["id"] for t in local_turns}
                seen_sigs = {(t["role"], t["text"]) for t in local_turns}
                for item in bridge_turns:
                    text = redact_text(str(item.get("text") or "").strip())
                    if not text:
                        continue
                    role = str(item.get("role") or "user").strip().lower()
                    if role not in VALID_ROLES:
                        role = "user"
                    ext_id = str(item.get("id") or "").strip() or None
                    if (ext_id and ext_id in seen_ids) or (role, text) in seen_sigs:
                        continue
                    created = item.get("created_at") or item.get("ts") or time.time()
                    if persist_imported and session_id not in self._incognito_sessions:
                        committed = self.append_turn(
                            session_id,
                            role=role,
                            text=text,
                            user_id=effective_user,
                            source="bridge_recovery",
                            provenance={"recovered_from": "pax_fleet_bridge"},
                            turn_id=ext_id,
                            created_at=float(created),
                            synced_to_bridge=True,
                        )
                        if committed is not None:
                            local_turns.append(committed)
                            seen_ids.add(committed["id"])
                            seen_sigs.add((role, text))
                            imported_count += 1
                    else:
                        seq = (local_turns[-1]["seq"] + 1) if local_turns else 1
                        local_turns.append(
                            {
                                "id": ext_id or f"{session_id}:{seq}",
                                "session_id": session_id,
                                "user_id": effective_user,
                                "seq": seq,
                                "role": role,
                                "text": text,
                                "source": "bridge_recovery",
                                "created_at": float(created),
                                "provenance": {"recovered_from": "pax_fleet_bridge"},
                                "synced_to_bridge": True,
                            }
                        )
                        seen_sigs.add((role, text))
                        imported_count += 1

            had_local = existing_owner is not None and (
                len(local_turns) > imported_count or bool(visuals) or bool(delegations)
            )
            if had_local and imported_count > 0:
                source = "merged"
            elif had_local:
                source = "local_sqlite"
            elif imported_count > 0:
                source = "bridge_memory"
            else:
                source = "empty"

            last_seq = max((int(t["seq"]) for t in local_turns), default=0)
            return SessionRecoveryBundle(
                session_id=session_id,
                user_id=effective_user,
                source=source,
                turns=local_turns,
                visual_summaries=visuals,
                delegations=delegations,
                last_seq=last_seq,
            )

    def forget_session(self, session_id: str, *, user_id: str = DEFAULT_USER_ID) -> bool:
        effective_user = (user_id or DEFAULT_USER_ID).strip() or DEFAULT_USER_ID
        with self._lock:
            self._incognito_sessions.discard(session_id)
            existing_owner = self._verify_owner_locked(session_id, effective_user)
            if existing_owner is None:
                return False
            cur = self._conn.execute(
                "DELETE FROM sessions WHERE session_id = ? AND user_id = ?",
                (session_id, effective_user),
            )
            self._conn.commit()
            self._session_owners.pop(session_id, None)
            return cur.rowcount > 0

    def purge_expired(self, *, now: float | None = None) -> dict[str, int]:
        ts = float(now if now is not None else time.time())
        with self._lock:
            turns_del = self._conn.execute(
                "DELETE FROM turns WHERE expires_at IS NOT NULL AND expires_at <= ?",
                (ts,),
            ).rowcount
            vis_del = self._conn.execute(
                "DELETE FROM visual_summaries WHERE expires_at IS NOT NULL AND expires_at <= ?",
                (ts,),
            ).rowcount
            del_del = self._conn.execute(
                "DELETE FROM delegation_records WHERE expires_at IS NOT NULL AND expires_at <= ?",
                (ts,),
            ).rowcount
            sess_del = self._conn.execute(
                "DELETE FROM sessions WHERE expires_at IS NOT NULL AND expires_at <= ?",
                (ts,),
            ).rowcount
            self._conn.commit()
            return {
                "turns_deleted": turns_del,
                "visual_summaries_deleted": vis_del,
                "delegation_records_deleted": del_del,
                "sessions_deleted": sess_del,
            }

    def status_summary(self) -> dict[str, Any]:
        with self._lock:
            sessions_cnt = int(self._conn.execute("SELECT COUNT(*) FROM sessions").fetchone()[0])
            turns_cnt = int(self._conn.execute("SELECT COUNT(*) FROM turns").fetchone()[0])
            unsynced_cnt = int(
                self._conn.execute("SELECT COUNT(*) FROM turns WHERE synced_to_bridge = 0").fetchone()[0]
            )
            visuals_cnt = int(
                self._conn.execute("SELECT COUNT(*) FROM visual_summaries").fetchone()[0]
            )
            delegations_cnt = int(
                self._conn.execute("SELECT COUNT(*) FROM delegation_records").fetchone()[0]
            )
            return {
                "storage": "memory" if self._db_path_str == ":memory:" else "sqlite",
                "fts5_enabled": self._fts_enabled,
                "ttl_days": self.ttl_days,
                "default_incognito": self.default_incognito,
                "retain_visual_summaries": self.retain_visual_summaries,
                "retain_raw_frames": self.retain_raw_frames,
                "incognito_sessions_active": len(self._incognito_sessions),
                "sessions_stored": sessions_cnt,
                "turns_stored": turns_cnt,
                "unsynced_turns": unsynced_cnt,
                "visual_summaries_stored": visuals_cnt,
                "delegation_records_stored": delegations_cnt,
            }

    @staticmethod
    def _row_to_turn(row: sqlite3.Row) -> dict[str, Any]:
        return {
            "id": str(row["id"]),
            "session_id": str(row["session_id"]),
            "user_id": str(row["user_id"]),
            "seq": int(row["seq"]),
            "role": str(row["role"]),
            "text": str(row["text"]),
            "source": str(row["source"]),
            "created_at": float(row["created_at"]),
            "provenance": json.loads(row["provenance_json"] or "{}"),
            "synced_to_bridge": bool(row["synced_to_bridge"]),
        }
