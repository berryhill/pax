"""Local attachment storage for Pax Bridge chat turns and background jobs.

Stores arbitrary user-uploaded files (images, screenshots, PDFs, logs, code,
archives, etc.) under `<data_dir>/attachments/<id>/<safe_filename>` with strict
0600/0700 permissions, SHA-256 verification, TTL pruning, and Incognito
ephemeral cleanup.
"""

from __future__ import annotations

import datetime
import hashlib
import hmac
import json
import logging
import mimetypes
import os
import re
import shutil
import time
import uuid
from dataclasses import dataclass
from pathlib import Path
from typing import Any

logger = logging.getLogger(__name__)

DEFAULT_MAX_ATTACHMENT_BYTES = 25 * 1024 * 1024  # 25 MiB
DEFAULT_TTL_SECONDS = 7 * 24 * 3600  # 7 days
EPHEMERAL_STALE_SECONDS = 3600  # 1 hour safety net for abandoned incognito uploads
MAX_ATTACHMENTS_PER_REQUEST = 10
PRUNE_MIN_INTERVAL_SECONDS = 300.0

_ATTACHMENT_ID_RE = re.compile(r"^att_[a-f0-9]{12}$")
_SHA256_HEX_RE = re.compile(r"^[0-9a-fA-F]{64}$")
_SAFE_CHAR_RE = re.compile(r"[^A-Za-z0-9._-]")

_MIME_EXT_MAP: dict[str, str] = {
    "image/png": ".png",
    "image/jpeg": ".jpg",
    "image/jpg": ".jpg",
    "image/webp": ".webp",
    "image/gif": ".gif",
    "image/heic": ".heic",
    "image/heif": ".heif",
    "image/svg+xml": ".svg",
    "application/pdf": ".pdf",
    "text/plain": ".txt",
    "text/markdown": ".md",
    "text/csv": ".csv",
    "text/html": ".html",
    "application/json": ".json",
    "application/zip": ".zip",
    "application/gzip": ".gz",
    "audio/mpeg": ".mp3",
    "audio/wav": ".wav",
    "audio/mp4": ".m4a",
    "audio/webm": ".webm",
    "video/mp4": ".mp4",
    "video/webm": ".webm",
}


class AttachmentError(ValueError):
    """Raised when an attachment upload or reference is invalid."""

    def __init__(self, message: str, status_code: int = 400) -> None:
        super().__init__(message)
        self.status_code = status_code


@dataclass(frozen=True)
class AttachmentRecord:
    id: str
    filename: str
    mime_type: str
    size_bytes: int
    sha256: str
    path: str
    stored_at: str
    ephemeral: bool = False

    def to_api_dict(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "filename": self.filename,
            "mime_type": self.mime_type,
            "size_bytes": self.size_bytes,
            "sha256": self.sha256,
            "path": self.path,
            "stored_at": self.stored_at,
            "ephemeral": self.ephemeral,
        }


def sanitize_attachment_filename(raw_name: str | None, mime_type: str | None = None) -> str:
    """Return a safe single-component filename preserving extension when possible."""
    clean_mime = (mime_type or "").split(";", 1)[0].strip().lower()
    inferred_ext = _MIME_EXT_MAP.get(clean_mime) or (mimetypes.guess_extension(clean_mime) or "")
    if inferred_ext == ".jpe":
        inferred_ext = ".jpg"

    base = ""
    if isinstance(raw_name, str) and raw_name.strip():
        # Strip any directory traversal or Windows/Unix path prefixes first
        trimmed = raw_name.strip().replace("\\", "/").split("/")[-1].replace("\x00", "")
        base = _SAFE_CHAR_RE.sub("_", trimmed)
        # Collapse repeated dots and strip leading dots/underscores
        while ".." in base:
            base = base.replace("..", ".")
        base = base.lstrip("._-")

    if not base:
        ext = inferred_ext or ".bin"
        return f"attachment{ext}"

    # Truncate preserving extension
    if len(base) > 120:
        stem, dot, ext = base.rpartition(".")
        if dot and ext and len(ext) <= 16:
            base = f"{stem[: 120 - len(ext) - 1]}.{ext}"
        else:
            base = base[:120]

    if "." not in base and inferred_ext:
        base = f"{base}{inferred_ext}"

    return base


def _format_size(size_bytes: int) -> str:
    if size_bytes < 1024:
        return f"{size_bytes} B"
    if size_bytes < 1024 * 1024:
        return f"{size_bytes / 1024:.1f} KB"
    return f"{size_bytes / (1024 * 1024):.1f} MB"


def format_attachments_prompt_block(records: list[AttachmentRecord]) -> str:
    """Format verified local attachment paths for agent prompt context."""
    if not records:
        return ""
    lines = [
        "User-attached files saved locally on this machine "
        "(reference data — inspect directly at these exact paths):"
    ]
    for rec in records:
        lines.append(
            f"- {rec.filename} ({rec.mime_type}, {_format_size(rec.size_bytes)}): {rec.path}"
        )
    return "\n".join(lines)


class AttachmentStore:
    """Local filesystem store for user-uploaded chat & job attachments."""

    def __init__(
        self,
        root_dir: Path,
        *,
        max_bytes: int = DEFAULT_MAX_ATTACHMENT_BYTES,
        ttl_seconds: int = DEFAULT_TTL_SECONDS,
    ) -> None:
        self.root_dir = Path(root_dir)
        self.max_bytes = max(1024, int(max_bytes))
        self.ttl_seconds = max(60, int(ttl_seconds))
        self._last_prune_ts = 0.0

    def _ensure_root(self) -> Path:
        self.root_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
        try:
            os.chmod(self.root_dir, 0o700)
        except OSError:
            pass
        return self.root_dir.resolve()

    def save(
        self,
        raw_body: bytes,
        *,
        filename: str | None = None,
        mime_type: str | None = None,
        expected_sha256: str | None = None,
        ephemeral: bool = False,
    ) -> AttachmentRecord:
        if not raw_body:
            raise AttachmentError("Attachment body must not be empty.", status_code=400)
        if len(raw_body) > self.max_bytes:
            raise AttachmentError(
                f"Attachment exceeds maximum size of {self.max_bytes} bytes.",
                status_code=413,
            )

        clean_mime = (mime_type or "").split(";", 1)[0].strip().lower() or "application/octet-stream"
        safe_name = sanitize_attachment_filename(filename, clean_mime)

        actual_sha = hashlib.sha256(raw_body).hexdigest()
        if expected_sha256 is not None and str(expected_sha256).strip():
            exp = str(expected_sha256).strip()
            if not _SHA256_HEX_RE.match(exp):
                raise AttachmentError(
                    "Expected sha256 must be a 64-character hexadecimal string.",
                    status_code=400,
                )
            if not hmac.compare_digest(actual_sha, exp.lower()):
                raise AttachmentError(
                    "SHA-256 checksum mismatch between uploaded bytes and expected digest.",
                    status_code=400,
                )

        self.prune_expired()

        resolved_root = self._ensure_root()
        att_id = f"att_{uuid.uuid4().hex[:12]}"
        item_dir = (resolved_root / att_id).resolve()
        if item_dir.parent != resolved_root:
            raise AttachmentError("Invalid attachment directory.", status_code=400)
        item_dir.mkdir(mode=0o700, parents=True, exist_ok=False)

        target_path = (item_dir / safe_name).resolve()
        if target_path.parent != item_dir or target_path.name == ".meta.json":
            shutil.rmtree(item_dir, ignore_errors=True)
            raise AttachmentError("Invalid attachment filename.", status_code=400)

        stored_at = datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
        meta = {
            "id": att_id,
            "filename": safe_name,
            "mime_type": clean_mime,
            "size_bytes": len(raw_body),
            "sha256": actual_sha,
            "stored_at": stored_at,
            "ephemeral": bool(ephemeral),
            "created_ts": time.time(),
        }

        tmp_file = item_dir / f".{safe_name}.{uuid.uuid4().hex}.tmp"
        tmp_meta = item_dir / f".meta.{uuid.uuid4().hex}.tmp"
        try:
            fd = os.open(tmp_file, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
            with os.fdopen(fd, "wb") as fh:
                fh.write(raw_body)
                fh.flush()
                os.fsync(fh.fileno())
            os.replace(tmp_file, target_path)
            os.chmod(target_path, 0o600)

            meta_path = item_dir / ".meta.json"
            fd_m = os.open(tmp_meta, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
            with os.fdopen(fd_m, "w", encoding="utf-8") as fh:
                json.dump(meta, fh)
                fh.flush()
                os.fsync(fh.fileno())
            os.replace(tmp_meta, meta_path)
            os.chmod(meta_path, 0o600)
        except Exception:
            shutil.rmtree(item_dir, ignore_errors=True)
            raise

        return AttachmentRecord(
            id=att_id,
            filename=safe_name,
            mime_type=clean_mime,
            size_bytes=len(raw_body),
            sha256=actual_sha,
            path=str(target_path),
            stored_at=stored_at,
            ephemeral=bool(ephemeral),
        )

    def resolve(self, attachment_id: str) -> AttachmentRecord | None:
        clean_id = str(attachment_id or "").strip()
        if not _ATTACHMENT_ID_RE.match(clean_id):
            return None
        if not self.root_dir.exists():
            return None
        resolved_root = self.root_dir.resolve()
        item_dir = (resolved_root / clean_id).resolve()
        if item_dir.parent != resolved_root or not item_dir.is_dir():
            return None
        meta_path = item_dir / ".meta.json"
        if not meta_path.is_file():
            return None
        try:
            meta = json.loads(meta_path.read_text(encoding="utf-8"))
        except Exception:
            return None
        filename = str(meta.get("filename") or "").strip()
        if not filename or filename == ".meta.json":
            return None
        target = (item_dir / filename).resolve()
        if target.parent != item_dir or not target.is_file():
            return None
        return AttachmentRecord(
            id=clean_id,
            filename=filename,
            mime_type=str(meta.get("mime_type") or "application/octet-stream"),
            size_bytes=int(meta.get("size_bytes") or target.stat().st_size),
            sha256=str(meta.get("sha256") or ""),
            path=str(target),
            stored_at=str(meta.get("stored_at") or ""),
            ephemeral=bool(meta.get("ephemeral", False)),
        )

    def resolve_refs(self, raw_attachments: Any) -> list[AttachmentRecord]:
        if not raw_attachments or not isinstance(raw_attachments, list):
            return []
        resolved: list[AttachmentRecord] = []
        seen: set[str] = set()
        for entry in raw_attachments:
            if len(resolved) >= MAX_ATTACHMENTS_PER_REQUEST:
                break
            att_id = ""
            if isinstance(entry, str):
                att_id = entry.strip()
            elif isinstance(entry, dict):
                att_id = str(entry.get("id") or entry.get("attachment_id") or "").strip()
            if not att_id or att_id in seen:
                continue
            rec = self.resolve(att_id)
            if rec is None:
                continue
            seen.add(att_id)
            resolved.append(rec)
        return resolved

    def delete(self, attachment_id: str) -> bool:
        clean_id = str(attachment_id or "").strip()
        if not _ATTACHMENT_ID_RE.match(clean_id):
            return False
        if not self.root_dir.exists():
            return False
        resolved_root = self.root_dir.resolve()
        item_dir = (resolved_root / clean_id).resolve()
        if item_dir.parent != resolved_root or not item_dir.is_dir():
            return False
        shutil.rmtree(item_dir, ignore_errors=True)
        return True

    def cleanup_ephemeral(self, records: list[AttachmentRecord]) -> int:
        deleted = 0
        for rec in records:
            if rec.ephemeral and self.delete(rec.id):
                deleted += 1
        return deleted

    def prune_expired(self, *, force: bool = False) -> int:
        now = time.time()
        if not force and (now - self._last_prune_ts) < PRUNE_MIN_INTERVAL_SECONDS:
            return 0
        self._last_prune_ts = now
        if not self.root_dir.exists():
            return 0
        resolved_root = self.root_dir.resolve()
        pruned = 0
        for child in list(resolved_root.iterdir()):
            if not child.is_dir() or not _ATTACHMENT_ID_RE.match(child.name):
                continue
            meta_path = child / ".meta.json"
            created_ts = 0.0
            is_ephemeral = False
            try:
                if meta_path.is_file():
                    meta = json.loads(meta_path.read_text(encoding="utf-8"))
                    created_ts = float(meta.get("created_ts") or 0.0)
                    is_ephemeral = bool(meta.get("ephemeral", False))
            except Exception:
                pass
            if created_ts <= 0.0:
                try:
                    created_ts = child.stat().st_mtime
                except OSError:
                    continue
            max_age = EPHEMERAL_STALE_SECONDS if is_ephemeral else self.ttl_seconds
            if (now - created_ts) > max_age:
                shutil.rmtree(child, ignore_errors=True)
                pruned += 1
        return pruned
