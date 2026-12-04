"""Self-hosted OAuth 2.1 + PKCE + RFC 9728 + RFC 8414 + DCR/CIMD for Pax Bridge MCP.

Allows external MCP clients (e.g. ChatGPT Developer Mode Custom Connectors) to
connect directly to a user's own ``pax-fleet-bridge`` over a user-managed HTTPS
tunnel (Tailscale Funnel, Cloudflare Tunnel, reverse proxy) with zero central
cloud identity provider.

Security invariants:
- Disabled by default; requires explicit opt-in and a canonical ``https://`` URL.
- OAuth bearer tokens authenticate ONLY ``/mcp`` — never bridge admin/REST/WS routes.
- ``/oauth/authorize`` is gated by a short-lived single-use operator approval code
  minted locally via ``pax-bridge oauth connect`` (never an open public consent form).
- PKCE ``S256`` is mandatory; RFC 8707 ``resource`` audience is bound and enforced.
- All approval codes, authorization codes, access tokens, and refresh tokens are
  stored exclusively as SHA-256 hashes in ``<data_dir>/oauth.sqlite3`` (``0o600``).
- CIMD fetches validate URLs through ``mcp_proxy.validate_fetch_url()`` (blocking
  loopback, private, link-local, and CGNAT ``100.64.0.0/10``) with redirects disabled.
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import html
import json
import re
import secrets
import sqlite3
import threading
import time
from collections import deque
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Awaitable, Callable, Iterable
from urllib.parse import urlencode, urlparse

import httpx

from .config import BridgeConfig
from .mcp_proxy import validate_fetch_url

OAUTH_SCOPES: tuple[str, ...] = ("pax:read", "pax:write", "pax:agents")
DEFAULT_OAUTH_SCOPES: tuple[str, ...] = ("pax:read",)

OAUTH_SCOPE_TOOLS: dict[str, frozenset[str]] = {
    "pax:read": frozenset(
        {
            "search",
            "fetch",
            "recall_memory",
            "search_chatgpt_history",
            "get_chatgpt_conversation",
            "list_sessions",
        }
    ),
    "pax:write": frozenset(
        {
            "remember_fact",
            "log_chatgpt_summary",
        }
    ),
    "pax:agents": frozenset(
        {
            "list_agents",
            "dispatch_task",
            "check_status",
        }
    ),
}

# Defense-in-depth hard deny list: never exposed over external OAuth connectors.
OAUTH_HARD_DENY_TOOLS: frozenset[str] = frozenset(
    {
        "update_bridge",
        "check_bridge_updates",
        "get_bridge_config",
        "update_bridge_config",
        "reset_bridge_config",
        "manage_fleet_agents",
        "manage_skills",
        "browser_status",
        "browser_inspect",
        "browser_command",
        "forget_memory",
        "room_manage",
        "room_send",
        "cancel_task",
    }
)

MAX_DCR_CLIENTS = 200
DCR_RATE_LIMIT_COUNT = 10
DCR_RATE_LIMIT_WINDOW_SEC = 60.0
AUTH_CODE_TTL_SEC = 120
DEFAULT_APPROVAL_TTL_SEC = 300
MAX_CIMD_BYTES = 32 * 1024
CIMD_TIMEOUT_SEC = 5.0
CIMD_CACHE_TTL_SEC = 300.0
CSRF_TTL_SEC = 600

_PKCE_VERIFIER_RE = re.compile(r"^[A-Za-z0-9._~-]{43,128}$")
_PKCE_CHALLENGE_RE = re.compile(r"^[A-Za-z0-9_-]{43,128}$")
_APPROVAL_ALPHABET = "ABCDEFGHJKLMNPQRSTUVWXYZ23456789"


class OAuthError(Exception):
    """Structured OAuth 2.1 protocol error."""

    def __init__(self, error: str, description: str, status_code: int = 400) -> None:
        super().__init__(description)
        self.error = error
        self.description = description
        self.status_code = status_code

    def to_dict(self) -> dict[str, str]:
        return {"error": self.error, "error_description": self.description}


@dataclass(frozen=True)
class OAuthClient:
    client_id: str
    client_name: str
    redirect_uris: tuple[str, ...]
    registration_source: str  # "dcr" | "cimd"


@dataclass(frozen=True)
class OAuthTokenPrincipal:
    token_id: str
    client_id: str
    client_name: str
    scopes: frozenset[str]
    resource: str


def _sha256_hex(raw: str) -> str:
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()


def _b64url(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode("ascii")


def allowed_tools_for_scopes(scopes: Iterable[str]) -> frozenset[str]:
    """Return the exact MCP tool names authorized for a set of OAuth scopes."""
    allowed: set[str] = set()
    for scope in scopes:
        allowed.update(OAUTH_SCOPE_TOOLS.get(scope, ()))
    return frozenset(allowed - OAUTH_HARD_DENY_TOOLS)


def parse_scope_list(raw: str | Iterable[str] | None, *, default: tuple[str, ...] = DEFAULT_OAUTH_SCOPES) -> tuple[str, ...]:
    """Parse space- or comma-separated scopes and keep only known Pax OAuth scopes."""
    if raw is None:
        return default
    if isinstance(raw, str):
        tokens = [t.strip().lower() for t in re.split(r"[\s,]+", raw) if t.strip()]
    else:
        tokens = [str(t).strip().lower() for t in raw if str(t).strip()]
    if not tokens:
        return default
    seen: list[str] = []
    for tok in tokens:
        if tok in OAUTH_SCOPES and tok not in seen:
            seen.append(tok)
    return tuple(seen) if seen else default


def resolve_oauth_public_url(cfg: BridgeConfig) -> str:
    """Resolve and strictly validate the canonical HTTPS base URL for OAuth metadata."""
    candidate = (cfg.oauth_public_url or "").strip()
    if not candidate and (cfg.public_url or "").strip().lower().startswith("https://"):
        candidate = cfg.public_url.strip()
    if not candidate:
        return ""
    parsed = urlparse(candidate)
    if parsed.scheme.lower() != "https" or not parsed.hostname:
        raise ValueError(
            "OAuth public URL must be a valid https:// origin (e.g. https://bridge.example.ts.net)."
        )
    if parsed.username or parsed.password or parsed.query or parsed.fragment:
        raise ValueError("OAuth public URL must not contain credentials, query params, or fragments.")
    clean_path = parsed.path.rstrip("/")
    netloc = parsed.netloc
    return f"https://{netloc}{clean_path}"


def validate_https_redirect_uri(uri: str) -> str:
    """Validate that an OAuth redirect_uri uses https:// with no fragment."""
    raw = str(uri or "").strip()
    parsed = urlparse(raw)
    if parsed.scheme.lower() != "https" or not parsed.hostname:
        raise OAuthError(
            "invalid_redirect_uri",
            f"Redirect URI must be a valid https:// URL: {raw!r}",
            400,
        )
    if parsed.fragment:
        raise OAuthError("invalid_redirect_uri", "Redirect URI must not contain a fragment.", 400)
    if parsed.username or parsed.password:
        raise OAuthError("invalid_redirect_uri", "Redirect URI must not contain credentials.", 400)
    return raw


def verify_pkce_s256(code_verifier: str, code_challenge: str) -> bool:
    """Verify RFC 7636 PKCE S256 verifier against stored challenge."""
    if not _PKCE_VERIFIER_RE.match(code_verifier or ""):
        return False
    if not _PKCE_CHALLENGE_RE.match(code_challenge or ""):
        return False
    computed = _b64url(hashlib.sha256(code_verifier.encode("ascii")).digest())
    return hmac.compare_digest(computed, code_challenge)


def normalize_approval_code(raw: str) -> str:
    """Normalize user-typed approval codes (case-insensitive, strip spaces/dashes)."""
    return re.sub(r"[\s-]+", "", (raw or "").strip().upper())


def _generate_approval_code() -> str:
    chars = "".join(secrets.choice(_APPROVAL_ALPHABET) for _ in range(12))
    return f"PAX-{chars[0:4]}-{chars[4:8]}-{chars[8:12]}"


def build_protected_resource_metadata(issuer: str) -> dict[str, Any]:
    """RFC 9728 Protected Resource Metadata document for ``/mcp``."""
    base = issuer.rstrip("/")
    return {
        "resource": f"{base}/mcp",
        "authorization_servers": [base],
        "scopes_supported": list(OAUTH_SCOPES),
        "bearer_methods_supported": ["header"],
    }


def build_authorization_server_metadata(
    issuer: str,
    *,
    allow_dcr: bool = True,
    allow_cimd: bool = True,
) -> dict[str, Any]:
    """RFC 8414 OAuth 2.1 Authorization Server Metadata document."""
    base = issuer.rstrip("/")
    doc: dict[str, Any] = {
        "issuer": base,
        "authorization_endpoint": f"{base}/oauth/authorize",
        "token_endpoint": f"{base}/oauth/token",
        "revocation_endpoint": f"{base}/oauth/revoke",
        "response_types_supported": ["code"],
        "grant_types_supported": ["authorization_code", "refresh_token"],
        "code_challenge_methods_supported": ["S256"],
        "token_endpoint_auth_methods_supported": ["none"],
        "scopes_supported": list(OAUTH_SCOPES),
        "client_id_metadata_document_supported": bool(allow_cimd),
    }
    if allow_dcr:
        doc["registration_endpoint"] = f"{base}/oauth/register"
    return doc


def render_consent_html(
    *,
    bridge_name: str,
    client_name: str,
    redirect_host: str,
    requested_scopes: tuple[str, ...],
    csrf_token: str,
    form_fields: dict[str, str],
    error_message: str = "",
) -> str:
    """Render a self-contained, strictly escaped operator consent page (zero scripts)."""
    scope_descriptions = {
        "pax:read": "Read Pax memory, saved facts, sessions, and ChatGPT archive (read-only)",
        "pax:write": "Save facts and ChatGPT conversation summaries back to Pax memory",
        "pax:agents": "List and dispatch tasks to configured local fleet agents",
    }
    scope_items = []
    for scope in OAUTH_SCOPES:
        checked = " checked" if scope in requested_scopes else ""
        desc = html.escape(scope_descriptions[scope])
        esc_scope = html.escape(scope)
        scope_items.append(
            f'<label class="scope"><input type="checkbox" name="scope" value="{esc_scope}"{checked}>'
            f'<span><strong>{esc_scope}</strong> — {desc}</span></label>'
        )

    hidden_inputs = "\n".join(
        f'<input type="hidden" name="{html.escape(k)}" value="{html.escape(v)}">'
        for k, v in form_fields.items()
    )
    err_html = (
        f'<div class="error">{html.escape(error_message)}</div>'
        if error_message
        else ""
    )

    return f"""<!doctype html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>Authorize {html.escape(client_name)} — Pax Bridge</title>
<style>
body{{margin:0;background:#09090b;color:#f4f4f5;font-family:system-ui,-apple-system,sans-serif;display:flex;min-height:100vh;align-items:center;justify-content:center;padding:20px}}
.card{{width:100%;max-width:460px;background:#18181b;border:1px solid #27272a;border-radius:16px;padding:24px;box-sizing:border-box}}
h1{{margin:0 0 8px;font-size:20px}}
p{{margin:0 0 14px;color:#a1a1aa;font-size:14px;line-height:1.45}}
code{{background:#27272a;padding:2px 6px;border-radius:6px;color:#e4e4e7;font-size:12px}}
.meta{{background:#09090b;border:1px solid #27272a;border-radius:10px;padding:12px;margin-bottom:16px;font-size:13px}}
.meta div{{margin:4px 0}}
.scopes{{display:flex;flex-direction:column;gap:10px;margin:14px 0 18px}}
.scope{{display:flex;gap:10px;align-items:flex-start;font-size:13px;line-height:1.4;cursor:pointer}}
.field label{{display:block;font-size:13px;font-weight:600;margin-bottom:6px}}
.field input{{width:100%;box-sizing:border-box;padding:10px 12px;border-radius:8px;border:1px solid #3f3f46;background:#09090b;color:#fff;font-size:15px;letter-spacing:0.06em;font-family:ui-monospace,monospace}}
.error{{background:#450a0a;border:1px solid #991b1b;color:#fecaca;border-radius:8px;padding:10px 12px;font-size:13px;margin-bottom:14px}}
.actions{{display:flex;gap:10px;margin-top:18px}}
button{{flex:1;padding:10px 14px;border-radius:8px;font-size:14px;font-weight:600;cursor:pointer;border:1px solid transparent}}
.approve{{background:#f4f4f5;color:#09090b}}
.deny{{background:transparent;color:#d4d4d8;border-color:#3f3f46}}
</style>
</head>
<body>
<div class="card">
  <h1>Connect to Pax Bridge</h1>
  <p><strong>{html.escape(client_name)}</strong> is requesting OAuth 2.1 MCP access to bridge <code>{html.escape(bridge_name)}</code>.</p>
  <div class="meta">
    <div><strong>Redirect target:</strong> <code>{html.escape(redirect_host)}</code></div>
    <div><strong>Admin/config/browser tools:</strong> Always blocked for external connectors</div>
  </div>
  {err_html}
  <form method="post" action="/oauth/authorize">
    {hidden_inputs}
    <input type="hidden" name="csrf_token" value="{html.escape(csrf_token)}">
    <div class="field">
      <label for="approval_code">Bridge Approval Code</label>
      <input id="approval_code" name="approval_code" type="text" required autocomplete="off" placeholder="PAX-XXXX-XXXX-XXXX">
      <p style="margin-top:6px;font-size:12px">Run <code>pax-bridge oauth connect</code> on your bridge host to mint a 5-minute single-use code.</p>
    </div>
    <div class="scopes">
      {"".join(scope_items)}
    </div>
    <div class="actions">
      <button type="submit" name="decision" value="deny" class="deny" formnovalidate>Deny</button>
      <button type="submit" name="decision" value="approve" class="approve">Approve</button>
    </div>
  </form>
</div>
</body>
</html>"""


class OAuthStore:
    """SQLite-backed self-hosted OAuth 2.1 store for ``pax-fleet-bridge``."""

    def __init__(
        self,
        root: Path,
        *,
        signing_secret: bytes,
        access_ttl_sec: int = 3600,
        refresh_ttl_sec: int = 2592000,
        max_dcr_clients: int = MAX_DCR_CLIENTS,
        cimd_fetcher: Callable[[str], Awaitable[tuple[int, bytes]]] | None = None,
        url_resolver: Callable[[str, int], list[Any]] | None = None,
        time_fn: Callable[[], float] | None = None,
    ) -> None:
        root.mkdir(mode=0o700, parents=True, exist_ok=True)
        root.chmod(0o700)
        self.path = root / "oauth.sqlite3"
        self.path.touch(mode=0o600, exist_ok=True)
        self.path.chmod(0o600)
        self._signing_secret = bytes(signing_secret)
        self._access_ttl = max(300, int(access_ttl_sec))
        self._refresh_ttl = max(3600, int(refresh_ttl_sec))
        self._max_dcr_clients = max(1, int(max_dcr_clients))
        self._cimd_fetcher = cimd_fetcher
        self._url_resolver = url_resolver
        self._time_fn = time_fn or time.time
        self._lock = threading.RLock()
        self._dcr_hits: dict[str, deque[float]] = {}
        self._cimd_cache: dict[str, tuple[OAuthClient, float]] = {}

        self.db = sqlite3.connect(self.path, check_same_thread=False)
        self.db.row_factory = sqlite3.Row
        with self._lock:
            self.db.executescript(
                """
                PRAGMA journal_mode=WAL;
                PRAGMA foreign_keys=ON;
                PRAGMA secure_delete=ON;
                PRAGMA busy_timeout=5000;
                CREATE TABLE IF NOT EXISTS schema_migrations(
                    version INTEGER PRIMARY KEY
                );
                CREATE TABLE IF NOT EXISTS oauth_clients(
                    client_id TEXT PRIMARY KEY,
                    client_name TEXT NOT NULL,
                    redirect_uris_json TEXT NOT NULL,
                    registration_source TEXT NOT NULL,
                    created_at REAL NOT NULL,
                    last_used_at REAL
                );
                CREATE TABLE IF NOT EXISTS oauth_approval_codes(
                    code_hash TEXT PRIMARY KEY,
                    allowed_scopes_json TEXT NOT NULL,
                    label TEXT NOT NULL DEFAULT 'chatgpt',
                    created_at REAL NOT NULL,
                    expires_at REAL NOT NULL,
                    used_at REAL
                );
                CREATE TABLE IF NOT EXISTS oauth_auth_codes(
                    code_hash TEXT PRIMARY KEY,
                    client_id TEXT NOT NULL,
                    redirect_uri TEXT NOT NULL,
                    scopes_json TEXT NOT NULL,
                    code_challenge TEXT NOT NULL,
                    resource TEXT NOT NULL,
                    created_at REAL NOT NULL,
                    expires_at REAL NOT NULL,
                    used_at REAL
                );
                CREATE TABLE IF NOT EXISTS oauth_tokens(
                    token_id TEXT PRIMARY KEY,
                    access_token_hash TEXT UNIQUE NOT NULL,
                    refresh_token_hash TEXT UNIQUE NOT NULL,
                    client_id TEXT NOT NULL,
                    client_name TEXT NOT NULL,
                    scopes_json TEXT NOT NULL,
                    resource TEXT NOT NULL,
                    created_at REAL NOT NULL,
                    expires_at REAL NOT NULL,
                    refresh_expires_at REAL NOT NULL,
                    revoked_at REAL,
                    last_used_at REAL
                );
                CREATE INDEX IF NOT EXISTS idx_oauth_tokens_client
                    ON oauth_tokens(client_id, revoked_at);
                INSERT OR IGNORE INTO schema_migrations(version) VALUES (1);
                """
            )

    def close(self) -> None:
        with self._lock:
            self.db.close()

    def _now(self) -> float:
        return float(self._time_fn())

    def mint_approval_code(
        self,
        *,
        scopes: Iterable[str] = DEFAULT_OAUTH_SCOPES,
        label: str = "chatgpt",
        ttl_sec: int = DEFAULT_APPROVAL_TTL_SEC,
    ) -> dict[str, Any]:
        """Mint a short-lived single-use operator approval code for ``/oauth/authorize``."""
        clean_scopes = parse_scope_list(scopes, default=DEFAULT_OAUTH_SCOPES)
        ttl = max(30, min(3600, int(ttl_sec)))
        now = self._now()
        raw_code = _generate_approval_code()
        norm_hash = _sha256_hex(normalize_approval_code(raw_code))
        clean_label = str(label or "chatgpt").strip()[:64] or "chatgpt"

        with self._lock:
            with self.db:
                self.db.execute(
                    """INSERT INTO oauth_approval_codes(
                           code_hash, allowed_scopes_json, label, created_at, expires_at
                       ) VALUES(?,?,?,?,?)""",
                    (norm_hash, json.dumps(list(clean_scopes)), clean_label, now, now + ttl),
                )

        return {
            "approval_code": raw_code,
            "scopes": list(clean_scopes),
            "label": clean_label,
            "created_at": now,
            "expires_at": now + ttl,
            "ttl_sec": ttl,
        }

    def register_dcr_client(
        self,
        payload: dict[str, Any],
        *,
        client_ip: str = "unknown",
    ) -> OAuthClient:
        """RFC 7591 Dynamic Client Registration with strict HTTPS redirect validation and limits."""
        now = self._now()
        with self._lock:
            hits = self._dcr_hits.setdefault(client_ip or "unknown", deque())
            while hits and (now - hits[0]) > DCR_RATE_LIMIT_WINDOW_SEC:
                hits.popleft()
            if len(hits) >= DCR_RATE_LIMIT_COUNT:
                raise OAuthError(
                    "invalid_client_metadata",
                    "Dynamic client registration rate limit exceeded; retry shortly.",
                    429,
                )
            hits.append(now)

            raw_uris = payload.get("redirect_uris")
            if not isinstance(raw_uris, list) or not raw_uris or len(raw_uris) > 10:
                raise OAuthError(
                    "invalid_redirect_uri",
                    "redirect_uris must be a non-empty list (max 10 HTTPS URLs).",
                    400,
                )
            clean_uris = tuple(dict.fromkeys(validate_https_redirect_uri(u) for u in raw_uris))
            client_name = str(payload.get("client_name") or "").strip()[:100] or "External MCP Client"

            auth_method = str(payload.get("token_endpoint_auth_method") or "none").strip().lower()
            if auth_method not in ("none", "client_secret_post", "client_secret_basic"):
                raise OAuthError(
                    "invalid_client_metadata",
                    f"Unsupported token_endpoint_auth_method: {auth_method}",
                    400,
                )

            dcr_count = int(
                self.db.execute(
                    "SELECT COUNT(*) FROM oauth_clients WHERE registration_source='dcr'"
                ).fetchone()[0]
            )
            if dcr_count >= self._max_dcr_clients:
                raise OAuthError(
                    "invalid_client_metadata",
                    "Maximum dynamically registered clients reached on this bridge.",
                    429,
                )

            client_id = f"pax_client_{secrets.token_urlsafe(18)}"
            with self.db:
                self.db.execute(
                    """INSERT INTO oauth_clients(
                           client_id, client_name, redirect_uris_json, registration_source, created_at
                       ) VALUES(?,?,?,?,?)""",
                    (client_id, client_name, json.dumps(list(clean_uris)), "dcr", now),
                )

        return OAuthClient(
            client_id=client_id,
            client_name=client_name,
            redirect_uris=clean_uris,
            registration_source="dcr",
        )

    def get_registered_client(self, client_id: str) -> OAuthClient | None:
        cid = (client_id or "").strip()
        if not cid:
            return None
        with self._lock:
            row = self.db.execute(
                """SELECT client_id, client_name, redirect_uris_json, registration_source
                   FROM oauth_clients WHERE client_id=?""",
                (cid,),
            ).fetchone()
        if row is None:
            return None
        return OAuthClient(
            client_id=str(row["client_id"]),
            client_name=str(row["client_name"]),
            redirect_uris=tuple(json.loads(row["redirect_uris_json"])),
            registration_source=str(row["registration_source"]),
        )

    async def resolve_client(self, client_id: str, *, allow_cimd: bool = True) -> OAuthClient:
        """Resolve a DCR client from SQLite or fetch/validate a URL-based CIMD client."""
        cid = (client_id or "").strip()
        if not cid:
            raise OAuthError("invalid_client", "client_id is required.", 400)

        existing = self.get_registered_client(cid)
        if existing is not None:
            return existing

        if not (allow_cimd and cid.lower().startswith("https://")):
            raise OAuthError("invalid_client", "Unknown OAuth client_id.", 400)

        now = self._now()
        with self._lock:
            cached = self._cimd_cache.get(cid)
            if cached and cached[1] > now:
                return cached[0]

        parsed = urlparse(cid)
        if parsed.scheme.lower() != "https" or not parsed.path or parsed.path == "/":
            raise OAuthError(
                "invalid_client",
                "CIMD client_id must be an https:// URL with a metadata path.",
                400,
            )

        try:
            validate_fetch_url(cid, resolver=self._url_resolver)
        except ValueError as exc:
            raise OAuthError("invalid_client", f"Blocked CIMD metadata URL: {exc}", 400) from exc

        try:
            if self._cimd_fetcher is not None:
                status_code, body_bytes = await self._cimd_fetcher(cid)
                if len(body_bytes) > MAX_CIMD_BYTES:
                    raise OAuthError("invalid_client", "CIMD metadata document exceeds size limit.", 400)
            else:
                async with httpx.AsyncClient(
                    follow_redirects=False,
                    timeout=CIMD_TIMEOUT_SEC,
                ) as http:
                    async with http.stream(
                        "GET",
                        cid,
                        headers={"Accept": "application/json"},
                    ) as resp:
                        status_code = resp.status_code
                        chunks: list[bytes] = []
                        total = 0
                        async for chunk in resp.aiter_bytes():
                            total += len(chunk)
                            if total > MAX_CIMD_BYTES:
                                raise OAuthError(
                                    "invalid_client",
                                    "CIMD metadata document exceeds size limit.",
                                    400,
                                )
                            chunks.append(chunk)
                        body_bytes = b"".join(chunks)
        except OAuthError:
            raise
        except Exception as exc:
            raise OAuthError("invalid_client", f"Failed to fetch CIMD metadata: {exc}", 400) from exc

        if status_code != 200:
            raise OAuthError(
                "invalid_client",
                f"CIMD metadata endpoint returned HTTP {status_code}.",
                400,
            )

        try:
            doc = json.loads(body_bytes.decode("utf-8"))
        except Exception as exc:
            raise OAuthError("invalid_client", f"Invalid CIMD JSON: {exc}", 400) from exc

        if not isinstance(doc, dict) or doc.get("client_id") != cid:
            raise OAuthError(
                "invalid_client",
                "CIMD document client_id must exactly match requested client_id.",
                400,
            )
        raw_uris = doc.get("redirect_uris")
        if not isinstance(raw_uris, list) or not raw_uris or len(raw_uris) > 10:
            raise OAuthError("invalid_client", "CIMD document missing valid redirect_uris.", 400)
        clean_uris = tuple(dict.fromkeys(validate_https_redirect_uri(u) for u in raw_uris))
        client_name = str(doc.get("client_name") or parsed.hostname or "MCP Client").strip()[:100]

        client = OAuthClient(
            client_id=cid,
            client_name=client_name,
            redirect_uris=clean_uris,
            registration_source="cimd",
        )
        with self._lock:
            self._cimd_cache[cid] = (client, now + CIMD_CACHE_TTL_SEC)
            with self.db:
                self.db.execute(
                    """INSERT OR REPLACE INTO oauth_clients(
                           client_id, client_name, redirect_uris_json, registration_source, created_at, last_used_at
                       ) VALUES(?,?,?,?,?,?)""",
                    (cid, client_name, json.dumps(list(clean_uris)), "cimd", now, now),
                )
        return client

    def _csrf_sig(self, fields: dict[str, str], issued_at: int) -> str:
        canonical = json.dumps(
            {
                "iat": issued_at,
                "client_id": fields.get("client_id", ""),
                "redirect_uri": fields.get("redirect_uri", ""),
                "code_challenge": fields.get("code_challenge", ""),
                "state": fields.get("state", ""),
                "resource": fields.get("resource", ""),
            },
            sort_keys=True,
            separators=(",", ":"),
        ).encode("utf-8")
        return hmac.new(self._signing_secret, b"pax-oauth-csrf-v1:" + canonical, hashlib.sha256).hexdigest()

    def sign_consent_csrf(self, fields: dict[str, str]) -> str:
        iat = int(self._now())
        return f"{iat}.{self._csrf_sig(fields, iat)}"

    def verify_consent_csrf(self, token: str, fields: dict[str, str]) -> bool:
        raw = (token or "").strip()
        iat_str, sep, sig = raw.partition(".")
        if not sep or not iat_str.isdigit():
            return False
        iat = int(iat_str)
        now = int(self._now())
        if now - iat > CSRF_TTL_SEC or iat - now > 60:
            return False
        expected = self._csrf_sig(fields, iat)
        return hmac.compare_digest(sig, expected)

    def approve_and_issue_auth_code(
        self,
        *,
        approval_code: str,
        client_id: str,
        redirect_uri: str,
        requested_scopes: Iterable[str],
        code_challenge: str,
        resource: str,
    ) -> tuple[str, tuple[str, ...]]:
        """Atomically consume a CLI approval code and issue a 120s PKCE-bound auth code."""
        norm = normalize_approval_code(approval_code)
        if len(norm) < 8:
            raise OAuthError("access_denied", "Invalid or missing bridge approval code.", 403)
        if not _PKCE_CHALLENGE_RE.match(code_challenge or ""):
            raise OAuthError("invalid_request", "Valid PKCE S256 code_challenge is required.", 400)

        code_hash = _sha256_hex(norm)
        now = self._now()

        with self._lock:
            with self.db:
                row = self.db.execute(
                    """SELECT allowed_scopes_json, expires_at, used_at
                       FROM oauth_approval_codes WHERE code_hash=?""",
                    (code_hash,),
                ).fetchone()
                if row is None:
                    raise OAuthError("access_denied", "Unknown bridge approval code.", 403)
                if row["used_at"] is not None:
                    raise OAuthError("access_denied", "Bridge approval code has already been used.", 403)
                if float(row["expires_at"]) <= now:
                    raise OAuthError("access_denied", "Bridge approval code has expired.", 403)

                allowed = tuple(json.loads(row["allowed_scopes_json"]))
                requested = parse_scope_list(requested_scopes, default=allowed)
                granted = tuple(s for s in requested if s in allowed)
                if not granted:
                    granted = ("pax:read",) if "pax:read" in allowed else allowed[:1]

                cur = self.db.execute(
                    """UPDATE oauth_approval_codes
                       SET used_at=?
                       WHERE code_hash=? AND used_at IS NULL""",
                    (now, code_hash),
                )
                if cur.rowcount != 1:
                    raise OAuthError("access_denied", "Bridge approval code has already been used.", 403)

                raw_auth_code = f"pax_oac_{secrets.token_urlsafe(32)}"
                self.db.execute(
                    """INSERT INTO oauth_auth_codes(
                           code_hash, client_id, redirect_uri, scopes_json,
                           code_challenge, resource, created_at, expires_at
                       ) VALUES(?,?,?,?,?,?,?,?)""",
                    (
                        _sha256_hex(raw_auth_code),
                        client_id,
                        redirect_uri,
                        json.dumps(list(granted)),
                        code_challenge,
                        resource,
                        now,
                        now + AUTH_CODE_TTL_SEC,
                    ),
                )

        return raw_auth_code, granted

    def exchange_authorization_code(
        self,
        *,
        code: str,
        client_id: str,
        redirect_uri: str,
        code_verifier: str,
        expected_resource: str,
        requested_resource: str = "",
    ) -> dict[str, Any]:
        """Validate single-use auth code + PKCE S256 + resource and mint opaque tokens."""
        raw_code = (code or "").strip()
        if not raw_code:
            raise OAuthError("invalid_grant", "Authorization code is required.", 400)
        if requested_resource and requested_resource.rstrip("/") != expected_resource.rstrip("/"):
            raise OAuthError("invalid_target", "Requested resource does not match this MCP server.", 400)

        code_hash = _sha256_hex(raw_code)
        now = self._now()

        with self._lock:
            with self.db:
                row = self.db.execute(
                    """SELECT client_id, redirect_uri, scopes_json, code_challenge,
                              resource, expires_at, used_at
                       FROM oauth_auth_codes WHERE code_hash=?""",
                    (code_hash,),
                ).fetchone()
                if row is None or row["used_at"] is not None or float(row["expires_at"]) <= now:
                    raise OAuthError("invalid_grant", "Authorization code is invalid or expired.", 400)
                if str(row["client_id"]) != (client_id or "").strip():
                    raise OAuthError("invalid_grant", "client_id does not match authorization code.", 400)
                if str(row["redirect_uri"]) != (redirect_uri or "").strip():
                    raise OAuthError("invalid_grant", "redirect_uri does not match authorization code.", 400)
                if str(row["resource"]).rstrip("/") != expected_resource.rstrip("/"):
                    raise OAuthError("invalid_target", "Token resource audience mismatch.", 400)
                if not verify_pkce_s256(code_verifier, str(row["code_challenge"])):
                    raise OAuthError("invalid_grant", "PKCE S256 code_verifier verification failed.", 400)

                cur = self.db.execute(
                    "UPDATE oauth_auth_codes SET used_at=? WHERE code_hash=? AND used_at IS NULL",
                    (now, code_hash),
                )
                if cur.rowcount != 1:
                    raise OAuthError("invalid_grant", "Authorization code has already been used.", 400)

                client = self.get_registered_client(client_id)
                client_name = client.client_name if client else client_id[:64]
                scopes = tuple(json.loads(row["scopes_json"]))

                token_id = f"tok_{secrets.token_hex(8)}"
                access_token = f"pax_oat_{secrets.token_urlsafe(32)}"
                refresh_token = f"pax_ort_{secrets.token_urlsafe(32)}"

                self.db.execute(
                    """INSERT INTO oauth_tokens(
                           token_id, access_token_hash, refresh_token_hash,
                           client_id, client_name, scopes_json, resource,
                           created_at, expires_at, refresh_expires_at, last_used_at
                       ) VALUES(?,?,?,?,?,?,?,?,?,?,?)""",
                    (
                        token_id,
                        _sha256_hex(access_token),
                        _sha256_hex(refresh_token),
                        client_id,
                        client_name,
                        json.dumps(list(scopes)),
                        expected_resource,
                        now,
                        now + self._access_ttl,
                        now + self._refresh_ttl,
                        now,
                    ),
                )
                self.db.execute(
                    "UPDATE oauth_clients SET last_used_at=? WHERE client_id=?",
                    (now, client_id),
                )

        return {
            "access_token": access_token,
            "token_type": "Bearer",
            "expires_in": self._access_ttl,
            "refresh_token": refresh_token,
            "scope": " ".join(scopes),
        }

    def refresh_access_token(
        self,
        *,
        refresh_token: str,
        client_id: str,
        expected_resource: str,
        requested_resource: str = "",
    ) -> dict[str, Any]:
        """Rotate a refresh token and mint a fresh scoped access token."""
        raw_rt = (refresh_token or "").strip()
        if not raw_rt:
            raise OAuthError("invalid_grant", "refresh_token is required.", 400)
        if requested_resource and requested_resource.rstrip("/") != expected_resource.rstrip("/"):
            raise OAuthError("invalid_target", "Requested resource does not match this MCP server.", 400)

        rt_hash = _sha256_hex(raw_rt)
        now = self._now()

        with self._lock:
            with self.db:
                row = self.db.execute(
                    """SELECT token_id, client_id, client_name, scopes_json, resource,
                              refresh_expires_at, revoked_at
                       FROM oauth_tokens WHERE refresh_token_hash=?""",
                    (rt_hash,),
                ).fetchone()
                if row is None or row["revoked_at"] is not None or float(row["refresh_expires_at"]) <= now:
                    raise OAuthError("invalid_grant", "Refresh token is invalid, expired, or revoked.", 400)
                if client_id and str(row["client_id"]) != client_id.strip():
                    raise OAuthError("invalid_grant", "client_id does not match refresh token.", 400)
                if str(row["resource"]).rstrip("/") != expected_resource.rstrip("/"):
                    raise OAuthError("invalid_target", "Refresh token resource audience mismatch.", 400)

                # Rotate refresh token cleanly
                self.db.execute(
                    "UPDATE oauth_tokens SET revoked_at=? WHERE token_id=?",
                    (now, row["token_id"]),
                )
                new_token_id = f"tok_{secrets.token_hex(8)}"
                new_access = f"pax_oat_{secrets.token_urlsafe(32)}"
                new_refresh = f"pax_ort_{secrets.token_urlsafe(32)}"
                scopes = tuple(json.loads(row["scopes_json"]))

                self.db.execute(
                    """INSERT INTO oauth_tokens(
                           token_id, access_token_hash, refresh_token_hash,
                           client_id, client_name, scopes_json, resource,
                           created_at, expires_at, refresh_expires_at, last_used_at
                       ) VALUES(?,?,?,?,?,?,?,?,?,?,?)""",
                    (
                        new_token_id,
                        _sha256_hex(new_access),
                        _sha256_hex(new_refresh),
                        str(row["client_id"]),
                        str(row["client_name"]),
                        json.dumps(list(scopes)),
                        expected_resource,
                        now,
                        now + self._access_ttl,
                        now + self._refresh_ttl,
                        now,
                    ),
                )

        return {
            "access_token": new_access,
            "token_type": "Bearer",
            "expires_in": self._access_ttl,
            "refresh_token": new_refresh,
            "scope": " ".join(scopes),
        }

    def verify_access_token(
        self,
        raw_token: str,
        *,
        expected_resource: str,
    ) -> OAuthTokenPrincipal | None:
        """Verify an OAuth bearer access token strictly for ``/mcp``."""
        tok = (raw_token or "").strip()
        if not tok.startswith("pax_oat_"):
            return None
        tok_hash = _sha256_hex(tok)
        now = self._now()

        with self._lock:
            row = self.db.execute(
                """SELECT token_id, client_id, client_name, scopes_json, resource,
                          expires_at, revoked_at, last_used_at
                   FROM oauth_tokens WHERE access_token_hash=?""",
                (tok_hash,),
            ).fetchone()
            if row is None or row["revoked_at"] is not None or float(row["expires_at"]) <= now:
                return None
            if str(row["resource"]).rstrip("/") != expected_resource.rstrip("/"):
                return None

            last_used = float(row["last_used_at"] or 0.0)
            if now - last_used >= 60.0:
                with self.db:
                    self.db.execute(
                        "UPDATE oauth_tokens SET last_used_at=? WHERE token_id=?",
                        (now, row["token_id"]),
                    )

        return OAuthTokenPrincipal(
            token_id=str(row["token_id"]),
            client_id=str(row["client_id"]),
            client_name=str(row["client_name"]),
            scopes=frozenset(json.loads(row["scopes_json"])),
            resource=str(row["resource"]),
        )

    def revoke(self, identifier: str) -> int:
        """Revoke by raw access/refresh token, token_id, or client_id."""
        raw = (identifier or "").strip()
        if not raw:
            return 0
        now = self._now()
        hashed = _sha256_hex(raw)
        with self._lock:
            with self.db:
                cur = self.db.execute(
                    """UPDATE oauth_tokens
                       SET revoked_at=?
                       WHERE revoked_at IS NULL
                         AND (access_token_hash=? OR refresh_token_hash=? OR token_id=? OR client_id=?)""",
                    (now, hashed, hashed, raw, raw),
                )
                return int(cur.rowcount)

    def list_tokens(self, *, active_only: bool = False) -> list[dict[str, Any]]:
        now = self._now()
        with self._lock:
            if active_only:
                rows = self.db.execute(
                    """SELECT token_id, client_id, client_name, scopes_json, resource,
                              created_at, expires_at, refresh_expires_at, revoked_at, last_used_at
                       FROM oauth_tokens
                       WHERE revoked_at IS NULL AND refresh_expires_at > ?
                       ORDER BY created_at DESC""",
                    (now,),
                ).fetchall()
            else:
                rows = self.db.execute(
                    """SELECT token_id, client_id, client_name, scopes_json, resource,
                              created_at, expires_at, refresh_expires_at, revoked_at, last_used_at
                       FROM oauth_tokens
                       ORDER BY created_at DESC LIMIT 100"""
                ).fetchall()

        out: list[dict[str, Any]] = []
        for row in rows:
            revoked = row["revoked_at"] is not None
            expired = float(row["refresh_expires_at"]) <= now
            status = "revoked" if revoked else ("expired" if expired else "active")
            out.append(
                {
                    "token_id": str(row["token_id"]),
                    "client_id": str(row["client_id"]),
                    "client_name": str(row["client_name"]),
                    "scopes": json.loads(row["scopes_json"]),
                    "resource": str(row["resource"]),
                    "status": status,
                    "created_at": float(row["created_at"]),
                    "expires_at": float(row["expires_at"]),
                    "refresh_expires_at": float(row["refresh_expires_at"]),
                    "revoked_at": float(row["revoked_at"]) if revoked else None,
                    "last_used_at": float(row["last_used_at"]) if row["last_used_at"] is not None else None,
                }
            )
        return out

    def prune_expired(self) -> int:
        """Delete expired single-use codes and long-expired tokens."""
        now = self._now()
        with self._lock:
            with self.db:
                c1 = self.db.execute(
                    "DELETE FROM oauth_approval_codes WHERE expires_at <= ? OR (used_at IS NOT NULL AND used_at <= ?)",
                    (now, now - 3600),
                ).rowcount
                c2 = self.db.execute(
                    "DELETE FROM oauth_auth_codes WHERE expires_at <= ? OR (used_at IS NOT NULL AND used_at <= ?)",
                    (now, now - 3600),
                ).rowcount
                c3 = self.db.execute(
                    "DELETE FROM oauth_tokens WHERE refresh_expires_at <= ? OR (revoked_at IS NOT NULL AND revoked_at <= ?)",
                    (now - 86400, now - 86400 * 7),
                ).rowcount
        return int(c1 + c2 + c3)


def append_query_params(url: str, params: dict[str, str]) -> str:
    sep = "&" if "?" in url else "?"
    return f"{url}{sep}{urlencode(params)}"
