"""Secret redaction utilities for Lane 2 session state, bridge sync, and logs."""

from __future__ import annotations

import logging
import re
from typing import Any

_PEM_RE = re.compile(
    r"-----BEGIN [^-]*PRIVATE KEY-----.*?(?:-----END [^-]*PRIVATE KEY-----|$)",
    flags=re.S,
)
_JWT_RE = re.compile(r"\beyJ[A-Za-z0-9_-]{8,}\.[A-Za-z0-9_-]{8,}\.[A-Za-z0-9_-]{8,}\b")
_SECRET_ASSIGN_RE = re.compile(
    r"(?i)(?:bearer\s+|(?:api[_-]?key|access[_-]?token|refresh[_-]?token|auth[_-]?token|token|password|passwd|secret|private[_-]?key)\s*[\x22\x27:=\s]+)[^\s,;\x22\x27}]+"
    r"|(?:sk-(?:proj-|live-|test-)?|ghp_|gho_|github_pat_|AIza|hf_|xox[baprs]-)[\w-]{8,}"
    r"|(?<=://)[^/\s@]+:[^/\s@]+@",
)

_SENSITIVE_KEY_TOKENS = (
    "api_key",
    "apikey",
    "token",
    "secret",
    "password",
    "passwd",
    "authorization",
    "private_key",
    "private_seed",
    "credential",
)


def redact_text(text: str, *, max_chars: int = 16384) -> str:
    """Strip PEM keys, bearer tokens, API keys, JWTs, and URL credentials."""
    if not text:
        return ""
    cleaned = _PEM_RE.sub("[redacted]", text)
    cleaned = _JWT_RE.sub("[redacted]", cleaned)
    cleaned = _SECRET_ASSIGN_RE.sub("[redacted]", cleaned)
    if max_chars > 0 and len(cleaned) > max_chars:
        return cleaned[:max_chars]
    return cleaned


def _is_sensitive_key(key: str) -> bool:
    lowered = key.lower().replace("-", "_")
    return any(tok in lowered for tok in _SENSITIVE_KEY_TOKENS)


def redact_value(value: Any) -> Any:
    """Recursively redact secrets inside structured dicts/lists/strings."""
    if isinstance(value, str):
        return redact_text(value)
    if isinstance(value, dict):
        out: dict[str, Any] = {}
        for k, v in value.items():
            key_str = str(k)
            if _is_sensitive_key(key_str) and v is not None:
                out[key_str] = "[redacted]"
            else:
                out[key_str] = redact_value(v)
        return out
    if isinstance(value, list):
        return [redact_value(item) for item in value]
    if isinstance(value, tuple):
        return [redact_value(item) for item in value]
    return value


def redact_mapping(data: dict[str, Any] | None) -> dict[str, Any]:
    """Return a secret-redacted deep copy of a metadata dictionary."""
    if not data:
        return {}
    result = redact_value(data)
    return result if isinstance(result, dict) else {}


class SecretRedactingLogFilter(logging.Filter):
    """Logging filter that scrubs secrets from formatted log records."""

    def filter(self, record: logging.LogRecord) -> bool:
        try:
            rendered = record.getMessage()
            redacted = redact_text(rendered)
            if redacted != rendered:
                record.msg = redacted
                record.args = ()
        except Exception:
            pass
        return True
