"""Dedicated non-expiring SQLite FTS5 archive for user-owned ChatGPT conversations.

Stored separately from ``memory.sqlite3`` (``<data_dir>/chatgpt_archive.sqlite3``) so
multi-year ChatGPT history is never wiped by ``Memory.sweep()`` TTL pruning, never has
historical timestamps clamped by ``Memory.put()``, never floods voice/Chrome session
briefings, and cannot be collaterally wiped by ``forget_memory``.
"""

from __future__ import annotations

import datetime
import json
import re
import sqlite3
import threading
import time
import zipfile
from pathlib import Path
from typing import Any

MAX_MESSAGE_CHARS = 128_000
MAX_EXPORT_JSON_BYTES = 512 * 1024 * 1024  # 512 MiB zip-bomb safety ceiling
MAX_BATCH_CONVERSATIONS = 50
MAX_TURNS_PER_CONVERSATION = 5_000

_VALID_ROLES = frozenset({"user", "assistant", "system", "tool"})
_VALID_ORIGINS = frozenset({"export", "chrome", "mobile", "api", "chatgpt"})

_PEM_RE = re.compile(
    r"-----BEGIN [^-]*PRIVATE KEY-----.*?(?:-----END [^-]*PRIVATE KEY-----|$)",
    re.S,
)
_PROVIDER_TOKEN_RE = re.compile(
    r"(?:sk-[A-Za-z0-9_-]{16,}|gh[pousr]_[A-Za-z0-9]{16,}|AIza[A-Za-z0-9_-]{20,}|xox[baprs]-[A-Za-z0-9-]{12,})"
)
_URL_CREDS_RE = re.compile(r"(?<=://)[^/\s@]+:[^/\s@]+@")
_BEARER_TOKEN_RE = re.compile(r"(?i)\bbearer\s+[A-Za-z0-9._~+/=-]{16,}")
_KV_SECRET_RE = re.compile(
    r"(?i)(\b(?:api[_-]?key|access[_-]?token|refresh[_-]?token|secret[_-]?key|client[_-]?secret|password)\s*[:=]\s*)(?:[\x22\x27`])?[^\s,;`\x22\x27]{12,}(?:[\x22\x27`])?"
)
_FTS_TOKEN_RE = re.compile(r"[^\W_]+", re.UNICODE)


def redact_archive_text(text: str) -> str:
    """Apply conservative secret redaction without mangling normal technical prose."""
    cleaned = _PEM_RE.sub("[redacted]", text)
    cleaned = _URL_CREDS_RE.sub("[redacted]@", cleaned)
    cleaned = _PROVIDER_TOKEN_RE.sub("[redacted]", cleaned)
    cleaned = _BEARER_TOKEN_RE.sub("Bearer [redacted]", cleaned)
    cleaned = _KV_SECRET_RE.sub(r"\1[redacted]", cleaned)
    if len(cleaned) > MAX_MESSAGE_CHARS:
        cleaned = cleaned[: MAX_MESSAGE_CHARS - 16].rstrip() + "\n...[truncated]"
    return cleaned


def parse_timestamp_filter(value: float | int | str | None) -> float | None:
    """Parse a Unix timestamp or ISO-8601 date/datetime string into epoch seconds."""
    if value is None:
        return None
    if isinstance(value, (int, float)):
        return float(value)
    raw = str(value).strip()
    if not raw:
        return None
    try:
        return float(raw)
    except ValueError:
        pass
    try:
        if len(raw) == 10 and raw[4] == "-" and raw[7] == "-":
            dt = datetime.datetime.strptime(raw, "%Y-%m-%d").replace(
                tzinfo=datetime.timezone.utc
            )
            return dt.timestamp()
        dt = datetime.datetime.fromisoformat(raw.replace("Z", "+00:00"))
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=datetime.timezone.utc)
        return dt.timestamp()
    except ValueError as exc:
        raise ValueError(f"Invalid timestamp/date filter: {value!r}") from exc


def _coerce_float(value: Any) -> float | None:
    if value is None or isinstance(value, bool):
        return None
    try:
        val = float(value)
        if val != val:  # NaN check
            return None
        return val
    except (TypeError, ValueError):
        return None


def _extract_part_text(part: Any) -> str:
    if isinstance(part, str):
        return part
    if not isinstance(part, dict):
        return ""
    ctype = str(part.get("content_type") or "").strip().lower()
    if isinstance(part.get("text"), str) and part["text"].strip():
        return part["text"]
    if ctype == "image_asset_pointer":
        return "[image]"
    if ctype in ("audio_asset_pointer", "real_time_user_audio_video_asset_pointer"):
        return "[audio]"
    if ctype.endswith("_asset_pointer") or "asset_pointer" in part:
        return "[attachment]"
    return ""


def _extract_message_text(msg: dict[str, Any], *, include_thoughts: bool = False) -> str:
    content = msg.get("content")
    if not isinstance(content, dict):
        return ""
    ctype = str(content.get("content_type") or "text").strip().lower()

    if ctype in ("user_editable_context", "model_editable_context"):
        return ""
    if ctype in ("thoughts", "reasoning_recap"):
        if not include_thoughts:
            return ""
        thoughts = content.get("thoughts")
        if isinstance(thoughts, list):
            chunks = [
                str(t.get("content") or t.get("summary") or "").strip()
                for t in thoughts
                if isinstance(t, dict)
            ]
            return "\n".join(c for c in chunks if c)
        text = content.get("content") or content.get("text")
        return str(text).strip() if isinstance(text, str) else ""

    segments: list[str] = []
    if ctype in ("code", "execution_output"):
        raw_text = content.get("text")
        if isinstance(raw_text, str) and raw_text.strip():
            segments.append(raw_text.strip())
    else:
        parts = content.get("parts")
        if isinstance(parts, list):
            for part in parts:
                chunk = _extract_part_text(part).strip()
                if chunk:
                    segments.append(chunk)
        elif isinstance(content.get("text"), str) and content["text"].strip():
            segments.append(content["text"].strip())

    if include_thoughts:
        meta = msg.get("metadata")
        if isinstance(meta, dict) and isinstance(meta.get("thoughts"), list):
            thought_chunks = [
                str(t.get("content") or "").strip()
                for t in meta["thoughts"]
                if isinstance(t, dict) and str(t.get("content") or "").strip()
            ]
            if thought_chunks:
                segments.insert(0, "[Thoughts]\n" + "\n".join(thought_chunks))

    return "\n\n".join(segments).strip()


def _select_fallback_leaf(mapping: dict[str, Any]) -> str | None:
    best_id: str | None = None
    best_score: tuple[int, float] = (-1, -1.0)
    for node_id, node in mapping.items():
        if not isinstance(node, dict):
            continue
        children = node.get("children")
        is_leaf = 1 if not children else 0
        msg = node.get("message")
        ts = _coerce_float(msg.get("create_time")) if isinstance(msg, dict) else None
        score = (is_leaf, ts if ts is not None else -1.0)
        if score > best_score:
            best_score = score
            best_id = str(node_id)
    return best_id


def parse_chatgpt_conversation_dag(
    raw: dict[str, Any],
    *,
    include_thoughts: bool = False,
    origin: str = "export",
) -> dict[str, Any] | None:
    """Parse one OpenAI ``conversations.json`` entry by walking ``current_node`` -> ``parent``."""
    if not isinstance(raw, dict):
        return None
    conv_id = str(raw.get("id") or raw.get("conversation_id") or "").strip()
    mapping = raw.get("mapping")
    if not conv_id or not isinstance(mapping, dict) or not mapping:
        return None

    node_id = raw.get("current_node")
    if not isinstance(node_id, str) or node_id not in mapping:
        node_id = _select_fallback_leaf(mapping)

    chain: list[dict[str, Any]] = []
    visited: set[str] = set()
    while isinstance(node_id, str) and node_id and node_id not in visited:
        visited.add(node_id)
        node = mapping.get(node_id)
        if not isinstance(node, dict):
            break
        chain.append(node)
        parent = node.get("parent")
        node_id = parent if isinstance(parent, str) else None

    chain.reverse()

    turns: list[dict[str, Any]] = []
    for node in chain:
        msg = node.get("message")
        if not isinstance(msg, dict):
            continue
        meta = msg.get("metadata") if isinstance(msg.get("metadata"), dict) else {}
        if meta.get("is_visually_hidden_from_conversation"):
            continue
        author = msg.get("author") if isinstance(msg.get("author"), dict) else {}
        role = str(author.get("role") or "").strip().lower()
        if role not in ("user", "assistant"):
            continue
        text = _extract_message_text(msg, include_thoughts=include_thoughts)
        if not text:
            continue
        turns.append(
            {
                "turn_index": len(turns),
                "role": role,
                "content": text,
                "created_at": _coerce_float(msg.get("create_time")),
            }
        )
        if len(turns) >= MAX_TURNS_PER_CONVERSATION:
            break

    if not turns:
        return None

    title = str(raw.get("title") or "").strip()[:300] or "Untitled ChatGPT conversation"
    gizmo_raw = raw.get("gizmo_id")
    gizmo_id = str(gizmo_raw).strip()[:128] if isinstance(gizmo_raw, str) and gizmo_raw.strip() else None

    return {
        "conversation_id": conv_id[:128],
        "title": title,
        "gizmo_id": gizmo_id,
        "source_url": f"https://chatgpt.com/c/{conv_id[:128]}",
        "origin": origin,
        "created_at": _coerce_float(raw.get("create_time")),
        "updated_at": _coerce_float(raw.get("update_time")),
        "turns": turns,
    }


def parse_chatgpt_conversations_json(
    data: Any,
    *,
    include_thoughts: bool = False,
    origin: str = "export",
) -> list[dict[str, Any]]:
    """Parse an already-decoded ``conversations.json`` list (or single object)."""
    items = data if isinstance(data, list) else ([data] if isinstance(data, dict) else [])
    parsed: list[dict[str, Any]] = []
    for item in items:
        conv = parse_chatgpt_conversation_dag(
            item,
            include_thoughts=include_thoughts,
            origin=origin,
        )
        if conv is not None:
            parsed.append(conv)
    return parsed


def _read_bounded_bytes(stream: Any, max_bytes: int) -> bytes:
    chunks: list[bytes] = []
    total = 0
    while True:
        chunk = stream.read(1024 * 1024)
        if not chunk:
            break
        total += len(chunk)
        if total > max_bytes:
            raise ValueError(
                f"Export payload exceeds safety limit ({max_bytes // (1024 * 1024)} MiB)."
            )
        chunks.append(chunk)
    return b"".join(chunks)


def parse_chatgpt_export(
    path: Path | str,
    *,
    include_thoughts: bool = False,
    max_bytes: int = MAX_EXPORT_JSON_BYTES,
) -> list[dict[str, Any]]:
    """Load and parse an OpenAI ChatGPT export ``.zip`` or ``conversations.json`` file."""
    target = Path(path).expanduser()
    if not target.exists():
        raise FileNotFoundError(f"ChatGPT export file not found: {target}")
    if not target.is_file():
        raise ValueError(f"Expected a file path, got directory: {target}")

    if target.suffix.lower() == ".zip" or zipfile.is_zipfile(target):
        with zipfile.ZipFile(target, "r") as zf:
            candidates = [
                info
                for info in zf.infolist()
                if not info.is_dir() and Path(info.filename).name == "conversations.json"
            ]
            if not candidates:
                raise ValueError("ZIP archive does not contain a conversations.json entry.")
            # Prefer shallowest path (top-level conversations.json)
            candidates.sort(key=lambda info: info.filename.count("/"))
            entry = candidates[0]
            if entry.file_size > max_bytes:
                raise ValueError(
                    f"conversations.json ({entry.file_size} bytes) exceeds limit ({max_bytes} bytes)."
                )
            with zf.open(entry, "r") as fp:
                raw_bytes = _read_bounded_bytes(fp, max_bytes)
        data = json.loads(raw_bytes.decode("utf-8"))
    else:
        if target.stat().st_size > max_bytes:
            raise ValueError(
                f"{target.name} exceeds safety limit ({max_bytes // (1024 * 1024)} MiB)."
            )
        with target.open("rb") as fp:
            raw_bytes = _read_bounded_bytes(fp, max_bytes)
        data = json.loads(raw_bytes.decode("utf-8"))

    return parse_chatgpt_conversations_json(
        data,
        include_thoughts=include_thoughts,
        origin="export",
    )


def normalize_conversation_record(raw: dict[str, Any], *, default_origin: str = "api") -> dict[str, Any]:
    """Validate and normalize a pre-parsed conversation payload (batch API / Chrome sync)."""
    if not isinstance(raw, dict):
        raise ValueError("Conversation payload must be a JSON object.")

    conv_id = str(raw.get("conversation_id") or raw.get("id") or "").strip()
    if not conv_id:
        raise ValueError("conversation_id is required.")
    conv_id = re.sub(r"[^A-Za-z0-9._:-]+", "", conv_id)[:128]
    if not conv_id:
        raise ValueError("conversation_id contains no valid characters.")

    title = redact_archive_text(str(raw.get("title") or "").strip())[:300] or "Untitled ChatGPT conversation"

    gizmo_raw = raw.get("gizmo_id")
    gizmo_id = (
        str(gizmo_raw).strip()[:128]
        if isinstance(gizmo_raw, str) and gizmo_raw.strip()
        else None
    )

    url_raw = raw.get("source_url") or raw.get("url")
    source_url: str | None = None
    if isinstance(url_raw, str) and url_raw.strip().startswith(("https://", "http://")):
        source_url = url_raw.strip()[:512]
    elif conv_id:
        source_url = f"https://chatgpt.com/c/{conv_id}"

    origin_raw = str(raw.get("origin") or default_origin).strip().lower()
    origin = origin_raw if origin_raw in _VALID_ORIGINS else default_origin

    raw_turns = raw.get("turns")
    if not isinstance(raw_turns, list) or not raw_turns:
        raise ValueError(f"Conversation {conv_id!r} must include a non-empty turns list.")
    if len(raw_turns) > MAX_TURNS_PER_CONVERSATION:
        raise ValueError(
            f"Conversation {conv_id!r} exceeds maximum turns ({MAX_TURNS_PER_CONVERSATION})."
        )

    turns: list[dict[str, Any]] = []
    for idx, item in enumerate(raw_turns):
        if not isinstance(item, dict):
            continue
        role = str(item.get("role") or "").strip().lower()
        if role not in _VALID_ROLES:
            role = "user" if idx % 2 == 0 else "assistant"
        content = redact_archive_text(str(item.get("content") or item.get("text") or "").strip())
        if not content:
            continue
        t_idx = item.get("turn_index")
        turn_index = int(t_idx) if isinstance(t_idx, int) and t_idx >= 0 else len(turns)
        turns.append(
            {
                "turn_index": turn_index,
                "role": role,
                "content": content,
                "created_at": _coerce_float(item.get("created_at")),
            }
        )

    if not turns:
        raise ValueError(f"Conversation {conv_id!r} has no non-empty turns after normalization.")

    # Ensure strictly monotonic unique turn indices
    turns.sort(key=lambda t: t["turn_index"])
    for i, turn in enumerate(turns):
        turn["turn_index"] = i

    created_at = _coerce_float(raw.get("created_at"))
    updated_at = _coerce_float(raw.get("updated_at"))
    if created_at is None:
        turn_times = [t["created_at"] for t in turns if t["created_at"] is not None]
        created_at = min(turn_times) if turn_times else None
    if updated_at is None:
        turn_times = [t["created_at"] for t in turns if t["created_at"] is not None]
        updated_at = max(turn_times) if turn_times else created_at

    return {
        "conversation_id": conv_id,
        "title": title,
        "gizmo_id": gizmo_id,
        "source_url": source_url,
        "origin": origin,
        "created_at": created_at,
        "updated_at": updated_at,
        "turns": turns,
    }


def _build_fts_queries(raw_query: str) -> list[str]:
    tokens = [tok for tok in _FTS_TOKEN_RE.findall(raw_query.strip()) if tok]
    if not tokens:
        return []
    deduped: list[str] = []
    seen: set[str] = set()
    for tok in tokens:
        low = tok.lower()
        if low not in seen:
            seen.add(low)
            deduped.append(tok)
        if len(deduped) >= 8:
            break
    quoted = [f'"{tok}"' for tok in deduped]
    if len(quoted) == 1:
        return [quoted[0]]
    return [" AND ".join(quoted), " OR ".join(quoted)]


class ChatGptArchive:
    """Dedicated non-expiring SQLite FTS5 archive for ChatGPT conversations."""

    def __init__(self, root: Path):
        root.mkdir(mode=0o700, parents=True, exist_ok=True)
        root.chmod(0o700)
        self.path = root / "chatgpt_archive.sqlite3"
        self.path.touch(mode=0o600, exist_ok=True)
        self.path.chmod(0o600)
        self._lock = threading.RLock()
        self.db = sqlite3.connect(self.path, check_same_thread=False)
        self.db.row_factory = sqlite3.Row
        with self._lock:
            self.db.executescript(
                """
                PRAGMA journal_mode=WAL;
                PRAGMA foreign_keys=ON;
                PRAGMA busy_timeout=5000;
                CREATE TABLE IF NOT EXISTS schema_migrations(
                    version INTEGER PRIMARY KEY
                );
                CREATE TABLE IF NOT EXISTS chatgpt_conversations(
                    conversation_id TEXT PRIMARY KEY,
                    title TEXT NOT NULL,
                    gizmo_id TEXT,
                    source_url TEXT,
                    origin TEXT NOT NULL DEFAULT 'export',
                    created_at REAL,
                    updated_at REAL,
                    imported_at REAL NOT NULL,
                    message_count INTEGER NOT NULL DEFAULT 0
                );
                CREATE INDEX IF NOT EXISTS idx_chatgpt_conv_updated
                    ON chatgpt_conversations(updated_at DESC, imported_at DESC);
                CREATE INDEX IF NOT EXISTS idx_chatgpt_conv_gizmo
                    ON chatgpt_conversations(gizmo_id);
                CREATE TABLE IF NOT EXISTS chatgpt_messages(
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    conversation_id TEXT NOT NULL
                        REFERENCES chatgpt_conversations(conversation_id)
                        ON DELETE CASCADE,
                    turn_index INTEGER NOT NULL,
                    role TEXT NOT NULL,
                    content TEXT NOT NULL,
                    created_at REAL,
                    UNIQUE(conversation_id, turn_index)
                );
                CREATE INDEX IF NOT EXISTS idx_chatgpt_msg_conv
                    ON chatgpt_messages(conversation_id, turn_index ASC);
                CREATE VIRTUAL TABLE IF NOT EXISTS chatgpt_messages_fts USING fts5(
                    title,
                    content,
                    tokenize='unicode61 remove_diacritics 2'
                );
                INSERT OR IGNORE INTO schema_migrations(version) VALUES (1);
                """
            )

    def close(self) -> None:
        with self._lock:
            self.db.close()

    def upsert_conversations(
        self,
        conversations: list[dict[str, Any]],
        *,
        default_origin: str = "export",
        force: bool = False,
    ) -> dict[str, int]:
        """Idempotently upsert normalized conversations and maintain FTS5 rows."""
        normalized = [
            normalize_conversation_record(c, default_origin=default_origin)
            for c in conversations
        ]
        now = time.time()
        imported = 0
        updated = 0
        skipped = 0
        message_count = 0

        with self._lock:
            with self.db:
                for conv in normalized:
                    conv_id = conv["conversation_id"]
                    turns = conv["turns"]
                    existing = self.db.execute(
                        """SELECT title, updated_at, message_count, origin
                           FROM chatgpt_conversations WHERE conversation_id=?""",
                        (conv_id,),
                    ).fetchone()

                    if existing is not None and not force:
                        old_updated = existing["updated_at"]
                        new_updated = conv["updated_at"]
                        old_count = int(existing["message_count"] or 0)
                        old_title = str(existing["title"] or "")
                        is_newer_ts = (
                            new_updated is not None
                            and (old_updated is None or new_updated > float(old_updated) + 1e-6)
                        )
                        is_more_turns = len(turns) > old_count
                        is_chrome_refresh = (
                            conv["origin"] == "chrome"
                            and (len(turns) >= old_count or conv["title"] != old_title)
                        )
                        if not (is_newer_ts or is_more_turns or conv["title"] != old_title or is_chrome_refresh):
                            skipped += 1
                            continue

                    if existing is not None:
                        self.db.execute(
                            """DELETE FROM chatgpt_messages_fts
                               WHERE rowid IN (
                                   SELECT id FROM chatgpt_messages WHERE conversation_id=?
                               )""",
                            (conv_id,),
                        )
                        self.db.execute(
                            "DELETE FROM chatgpt_messages WHERE conversation_id=?",
                            (conv_id,),
                        )

                    self.db.execute(
                        """INSERT OR REPLACE INTO chatgpt_conversations(
                               conversation_id, title, gizmo_id, source_url, origin,
                               created_at, updated_at, imported_at, message_count
                           ) VALUES(?,?,?,?,?,?,?,?,?)""",
                        (
                            conv_id,
                            conv["title"],
                            conv["gizmo_id"],
                            conv["source_url"],
                            conv["origin"],
                            conv["created_at"],
                            conv["updated_at"],
                            now,
                            len(turns),
                        ),
                    )

                    title = conv["title"]
                    for turn in turns:
                        cur = self.db.execute(
                            """INSERT INTO chatgpt_messages(
                                   conversation_id, turn_index, role, content, created_at
                               ) VALUES(?,?,?,?,?)""",
                            (
                                conv_id,
                                turn["turn_index"],
                                turn["role"],
                                turn["content"],
                                turn["created_at"],
                            ),
                        )
                        rowid = cur.lastrowid
                        self.db.execute(
                            "INSERT INTO chatgpt_messages_fts(rowid, title, content) VALUES(?,?,?)",
                            (rowid, title, turn["content"]),
                        )

                    message_count += len(turns)
                    if existing is not None:
                        updated += 1
                    else:
                        imported += 1

        return {
            "imported": imported,
            "updated": updated,
            "skipped": skipped,
            "message_count": message_count,
        }

    def status(self) -> dict[str, Any]:
        with self._lock:
            conv_row = self.db.execute(
                """SELECT COUNT(*) AS cnt, MAX(imported_at) AS last_imp
                   FROM chatgpt_conversations"""
            ).fetchone()
            msg_row = self.db.execute("SELECT COUNT(*) AS cnt FROM chatgpt_messages").fetchone()
            origin_rows = self.db.execute(
                "SELECT origin, COUNT(*) AS cnt FROM chatgpt_conversations GROUP BY origin"
            ).fetchall()
        db_bytes = self.path.stat().st_size if self.path.exists() else 0
        return {
            "conversation_count": int(conv_row["cnt"]) if conv_row else 0,
            "message_count": int(msg_row["cnt"]) if msg_row else 0,
            "last_imported_at": float(conv_row["last_imp"]) if conv_row and conv_row["last_imp"] is not None else None,
            "db_bytes": db_bytes,
            "origins": {str(r["origin"]): int(r["cnt"]) for r in origin_rows},
        }

    def list_conversations(
        self,
        *,
        query: str = "",
        gizmo_id: str | None = None,
        limit: int = 25,
        offset: int = 0,
    ) -> dict[str, Any]:
        lim = max(1, min(100, int(limit)))
        off = max(0, int(offset))
        q = (query or "").strip()

        with self._lock:
            if q:
                hits = self.search(q, gizmo_id=gizmo_id, limit=min(100, lim + off))
                seen_ids: set[str] = set()
                convs: list[dict[str, Any]] = []
                for hit in hits:
                    cid = hit["conversation_id"]
                    if cid in seen_ids:
                        continue
                    seen_ids.add(cid)
                    convs.append(
                        {
                            "conversation_id": cid,
                            "title": hit["title"],
                            "gizmo_id": hit["gizmo_id"],
                            "source_url": hit["source_url"],
                            "origin": hit["origin"],
                            "created_at": hit["created_at"],
                            "updated_at": hit["updated_at"],
                            "message_count": hit["message_count"],
                            "snippet": hit["snippet"],
                        }
                    )
                page = convs[off : off + lim]
                return {
                    "conversations": page,
                    "total": len(convs),
                    "offset": off,
                    "limit": lim,
                }

            clauses: list[str] = []
            params: list[Any] = []
            if gizmo_id:
                clauses.append("gizmo_id=?")
                params.append(gizmo_id.strip())
            where = f"WHERE {' AND '.join(clauses)}" if clauses else ""
            total_row = self.db.execute(
                f"SELECT COUNT(*) AS cnt FROM chatgpt_conversations {where}",
                params,
            ).fetchone()
            rows = self.db.execute(
                f"""SELECT conversation_id, title, gizmo_id, source_url, origin,
                           created_at, updated_at, imported_at, message_count
                    FROM chatgpt_conversations
                    {where}
                    ORDER BY COALESCE(updated_at, created_at, imported_at) DESC
                    LIMIT ? OFFSET ?""",
                [*params, lim, off],
            ).fetchall()

        return {
            "conversations": [dict(r) for r in rows],
            "total": int(total_row["cnt"]) if total_row else 0,
            "offset": off,
            "limit": lim,
        }

    def search(
        self,
        query: str,
        *,
        title: str | None = None,
        gizmo_id: str | None = None,
        after: float | int | str | None = None,
        before: float | int | str | None = None,
        limit: int = 12,
        max_per_conversation: int = 2,
    ) -> list[dict[str, Any]]:
        """BM25-ranked FTS5 search over archived ChatGPT titles and messages."""
        lim = max(1, min(50, int(limit)))
        per_conv = max(1, min(10, int(max_per_conversation)))
        after_ts = parse_timestamp_filter(after)
        before_ts = parse_timestamp_filter(before)
        title_filter = (title or "").strip().lower()
        gizmo_filter = (gizmo_id or "").strip()

        fts_queries = _build_fts_queries(query or "")

        extra_clauses: list[str] = []
        extra_params: list[Any] = []
        if title_filter:
            extra_clauses.append("instr(lower(c.title), ?) > 0")
            extra_params.append(title_filter)
        if gizmo_filter:
            extra_clauses.append("c.gizmo_id = ?")
            extra_params.append(gizmo_filter)
        if after_ts is not None:
            extra_clauses.append("COALESCE(m.created_at, c.updated_at, c.created_at, c.imported_at) >= ?")
            extra_params.append(after_ts)
        if before_ts is not None:
            extra_clauses.append("COALESCE(m.created_at, c.updated_at, c.created_at, c.imported_at) <= ?")
            extra_params.append(before_ts)

        with self._lock:
            if not fts_queries:
                where = f"WHERE {' AND '.join(extra_clauses)}" if extra_clauses else ""
                rows = self.db.execute(
                    f"""SELECT c.conversation_id, c.title, c.gizmo_id, c.source_url,
                               c.origin, c.created_at, c.updated_at, c.message_count,
                               m.turn_index, m.role, m.created_at AS turn_created_at,
                               substr(m.content, 1, 240) AS snippet,
                               0.0 AS rank
                        FROM chatgpt_conversations c
                        JOIN chatgpt_messages m
                          ON m.conversation_id = c.conversation_id AND m.turn_index = 0
                        {where}
                        ORDER BY COALESCE(c.updated_at, c.created_at, c.imported_at) DESC
                        LIMIT ?""",
                    [*extra_params, lim],
                ).fetchall()
                return [dict(r) for r in rows]

            rows = []
            extra_sql = (" AND " + " AND ".join(extra_clauses)) if extra_clauses else ""
            fetch_limit = min(200, lim * 4)
            for fts_q in fts_queries:
                rows = self.db.execute(
                    f"""SELECT c.conversation_id, c.title, c.gizmo_id, c.source_url,
                               c.origin, c.created_at, c.updated_at, c.message_count,
                               m.turn_index, m.role, m.created_at AS turn_created_at,
                               snippet(chatgpt_messages_fts, 1, '«', '»', '...', 24) AS snippet,
                               bm25(chatgpt_messages_fts, 5.0, 1.0) AS rank
                        FROM chatgpt_messages_fts
                        JOIN chatgpt_messages m ON m.id = chatgpt_messages_fts.rowid
                        JOIN chatgpt_conversations c ON c.conversation_id = m.conversation_id
                        WHERE chatgpt_messages_fts MATCH ?{extra_sql}
                        ORDER BY rank ASC
                        LIMIT ?""",
                    [fts_q, *extra_params, fetch_limit],
                ).fetchall()
                if rows:
                    break

        results: list[dict[str, Any]] = []
        counts: dict[str, int] = {}
        for row in rows:
            cid = str(row["conversation_id"])
            if counts.get(cid, 0) >= per_conv:
                continue
            counts[cid] = counts.get(cid, 0) + 1
            results.append(dict(row))
            if len(results) >= lim:
                break
        return results

    def get_conversation(
        self,
        conversation_id: str,
        *,
        offset: int = 0,
        limit: int = 50,
    ) -> dict[str, Any] | None:
        cid = (conversation_id or "").strip()
        if not cid:
            return None
        lim = max(1, min(200, int(limit)))
        off = max(0, int(offset))

        with self._lock:
            conv = self.db.execute(
                """SELECT conversation_id, title, gizmo_id, source_url, origin,
                          created_at, updated_at, imported_at, message_count
                   FROM chatgpt_conversations WHERE conversation_id=?""",
                (cid,),
            ).fetchone()
            if conv is None:
                return None
            turns = self.db.execute(
                """SELECT turn_index, role, content, created_at
                   FROM chatgpt_messages
                   WHERE conversation_id=?
                   ORDER BY turn_index ASC
                   LIMIT ? OFFSET ?""",
                (cid, lim, off),
            ).fetchall()

        total = int(conv["message_count"] or 0)
        return {
            **dict(conv),
            "total_messages": total,
            "offset": off,
            "limit": lim,
            "has_more": (off + len(turns)) < total,
            "turns": [dict(t) for t in turns],
        }

    def delete_conversation(self, conversation_id: str) -> bool:
        cid = (conversation_id or "").strip()
        if not cid:
            return False
        with self._lock:
            with self.db:
                self.db.execute(
                    """DELETE FROM chatgpt_messages_fts
                       WHERE rowid IN (
                           SELECT id FROM chatgpt_messages WHERE conversation_id=?
                       )""",
                    (cid,),
                )
                cur = self.db.execute(
                    "DELETE FROM chatgpt_conversations WHERE conversation_id=?",
                    (cid,),
                )
                return cur.rowcount > 0

    def clear(self) -> dict[str, int]:
        with self._lock:
            with self.db:
                conv_cnt = int(
                    self.db.execute("SELECT COUNT(*) FROM chatgpt_conversations").fetchone()[0]
                )
                msg_cnt = int(
                    self.db.execute("SELECT COUNT(*) FROM chatgpt_messages").fetchone()[0]
                )
                self.db.execute("DELETE FROM chatgpt_messages_fts")
                self.db.execute("DELETE FROM chatgpt_messages")
                self.db.execute("DELETE FROM chatgpt_conversations")
        return {
            "deleted_conversations": conv_cnt,
            "deleted_messages": msg_cnt,
        }
