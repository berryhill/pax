# Pax Secure QR Onboarding & Ed25519 Mutual Authentication Protocol (v1)

**Status:** Canonical v1 Contract (Parent Epic: #34, Spec Issue: #35)  
**Golden Test Vectors:** [`docs/test-vectors/qr-onboarding-v1.json`](test-vectors/qr-onboarding-v1.json)

This specification defines the cryptographic primitives, compact QR pairing payload, mutual registration handshake (`POST /pair/complete`), canonical HTTP/MCP request signing format, replay protection semantics, and structured error codes shared between the Python Fleet MCP Bridge (`bridge`) and the Kotlin Android app (`android`).

---

## 1. Design Goals & Extensibility

1. **Zero shared static secrets:** Replace static `FLEET_BEARER_TOKEN` authentication with per-workstation and per-device Ed25519 identities and per-request cryptographic signatures.
2. **Terminal-friendly QR onboarding:** Pairing payloads are compact enough to render cleanly in standard 80×24+ terminals using Unicode half-block characters, with a single copyable `pax://pair?...` fallback URI.
3. **Initial bootstrap without a pre-installed Gemini API key:** Fresh mobile installs do not ship with a Gemini API key, and QR pairing payloads omit any Gemini API key by default. Pairing MUST always succeed without a Gemini API key present. The mobile app stores the user's Gemini API key once in encrypted storage and reuses it across all subsequent workstations joined via QR code.
4. **Default single-scan runtime & profile onboarding:** Upon pairing a workstation (first or subsequent), the bridge returns its available runtimes (defaulting to both `agy` and `hermes`) so the mobile app can automatically onboard all runtimes and profiles for that machine in a single scan.
5. **Client extensibility (future browser extension):** The pairing handshake and device registry include an optional `client_type` field (defaulting to `"android"`) and ignore unknown top-level JSON fields so future non-mobile clients (e.g., `"browser_extension"`, `"cli"`) can adopt the exact same cryptographic protocol without breaking v1.

---

## 2. Cryptographic Primitives & Encoding Conventions

| Primitive | Specification |
|---|---|
| **Signature algorithm** | Pure **Ed25519** (RFC 8032 `Ed25519`; NOT Ed25519ph or Ed25519ctx). Private seed = 32 raw bytes, public key = 32 raw bytes, signature = 64 raw bytes. |
| **Hash algorithm** | **SHA-256** (FIPS 180-4), formatted as 64 lowercase hexadecimal characters (`0-9a-f`). |
| **Empty-body SHA-256** | `e3b0c44298fc1c149afbf4c8996fb92427ae41e4649b934ca495991b7852b855` |
| **Binary encoding** | **Unpadded Base64url** (RFC 4648 §5: alphabet `A-Z`, `a-z`, `0-9`, `-`, `_`; **no `=` padding**). A 32-byte public key encodes to 43 chars; a 64-byte signature encodes to 86 chars. |
| **Canonical strings** | UTF-8 encoded, fields joined by a single Unix LF (`\n`, `0x0A`), **no trailing newline**. |
| **Timestamps** | UTC Unix epoch seconds as base-10 integers. |

### 2.1 Identifier Derivation

- **`bridge_id`** (mandatory deterministic derivation):
  ```text
  bridge_id = "brg_" + lowercase_hex(SHA256(raw_bridge_pubkey_32_bytes))[0:16]
  ```
  Length is always 20 ASCII characters (e.g., `brg_a1b2c3d4e5f60718`). Because `bridge_id` is derived directly from the bridge's Ed25519 public key, clients MUST verify `bridge_id == derive_bridge_id(pubkey)` before trusting any pairing payload.

- **`device_id`** (recommended deterministic derivation):
  ```text
  device_id = "dev_" + lowercase_hex(SHA256(raw_device_pubkey_32_bytes))[0:16]
  ```
  Bridges MUST accept any `device_id` matching `^[A-Za-z0-9._-]{4,64}$`. Android and other clients SHOULD use `derive_device_id(device_pubkey)` so the identifier is stable and collision-resistant.

- **Single-line field safety:** Canonical signing fields (`device_id`, `device_name`, `bridge_id`, `bridge_name`, `bridge_version`, `token`, `nonce`) MUST NOT contain `\n` (`0x0A`) or `\r` (`0x0D`) characters. Implementations MUST reject any input containing CR or LF in these fields.

---

## 3. Compact QR Code Pairing Payload Schema

### 3.1 Wire & URI Encoding

The QR code encodes a versioned `pax://` URI whose `d` query parameter contains the unpadded Base64url encoding of a compact UTF-8 JSON object (no extraneous whitespace, e.g., Python `separators=(",", ":")`):

```text
pax://pair?d=<base64url_nopad(compact_utf8_json)>
```

- `pax-bridge pair` prints both a Unicode half-block terminal QR code of this URI and the URI itself as a copyable manual paste fallback.
- For resilience, clients decoding a pasted pairing string MUST accept both `pax://pair?d=<...>` URIs and raw compact JSON objects starting with `{`.
- **Terminal size budget:** A typical v1 payload without optional bootstrap fields is ~220–260 bytes of compact JSON (~310–360 URI characters), fitting in QR Version 10–12 (57×57 to 65×65 modules at ECC Level L) — ~30–33 terminal rows using half-block rendering.

### 3.2 JSON Payload Fields (`v = 1`)

| Field | Type | Required | Description |
|---|---|---|---|
| `v` | integer | **Yes** | Protocol version. MUST be `1`. |
| `bridge_id` | string | **Yes** | Derived bridge identifier (`brg_<16hex>`). |
| `name` | string | **Yes** | Human-readable bridge display name (1–64 UTF-8 chars, no CR/LF). |
| `url` | string | **Yes** | Bridge base URL (`http://` or `https://`, no trailing slash, no query or fragment). |
| `pubkey` | string | **Yes** | Unpadded Base64url of the bridge's 32-byte Ed25519 public key (43 chars). |
| `token` | string | **Yes** | Cryptographically random, single-use pairing token (minimum 16 random bytes; recommended 24 random bytes encoded as 32-char unpadded Base64url). |
| `exp` | integer | **Yes** | UTC Unix epoch seconds when `token` expires (default: `created_at + 300`, i.e., 5-minute TTL). |
| `bootstrap` | object | No | **Omitted by default.** Optional initial-bootstrap object for first-time setup (e.g., `{"gemini_api_key": "..."}`). MUST be omitted for subsequent machines and whenever the user does not explicitly opt in. Pairing MUST always succeed when `bootstrap` is absent. |

**Forward compatibility:** Clients MUST ignore unknown top-level JSON fields in v1 payloads.

**Example compact JSON (default — no Gemini API key):**
```json
{"v":1,"bridge_id":"brg_...","name":"workstation-1","url":"https://workstation.example.ts.net:8765","pubkey":"<43-char-b64url>","token":"<32-char-b64url>","exp":1764600300}
```

### 3.3 Client Pre-Flight Validation

Before sending `POST /pair/complete`, the client MUST validate:
1. Payload decodes as valid UTF-8 JSON object with `v == 1`.
2. `url` uses `http` or `https`, has a non-empty host, and has no query string or fragment.
3. `pubkey` decodes to exactly 32 bytes.
4. `bridge_id == derive_bridge_id(pubkey_bytes)`.
5. `name` is non-empty (≤64 chars, no CR/LF) and `token` is non-empty (no CR/LF).
6. `exp > current_utc_seconds` (reject expired QR codes locally with a clear message).
7. If `bootstrap.gemini_api_key` is present and the app already has a stored Gemini API key, do NOT silently overwrite the existing key.

---

## 4. Mutual Registration Handshake (`POST /pair/complete`)

The handshake authenticates both parties:
- The **device** proves possession of the single-use QR `token` and its Ed25519 private key.
- The **bridge** proves possession of the Ed25519 private key corresponding to the `pubkey` scanned from the QR code (preventing MITM/impersonation).

`POST {url}/pair/complete` does **not** use `X-Pax-*` request-signing headers; authentication is carried in the JSON body.

### 4.1 Registration Request

**HTTP Request:** `POST {url}/pair/complete` (`Content-Type: application/json`)

```json
{
  "v": 1,
  "device_id": "dev_...",
  "device_name": "Pixel 9 Pro",
  "pubkey": "<43-char-b64url-device-pubkey>",
  "token": "<single-use-pairing-token>",
  "timestamp": 1764600000,
  "nonce": "<22-char-b64url-random-nonce>",
  "client_type": "android",
  "signature": "<86-char-b64url-device-ed25519-signature>"
}
```

| Field | Type | Required | Constraints |
|---|---|---|---|
| `v` | integer | **Yes** | MUST be `1`. |
| `device_id` | string | **Yes** | Matches `^[A-Za-z0-9._-]{4,64}$`. |
| `device_name` | string | **Yes** | 1–64 UTF-8 chars, no CR/LF. |
| `pubkey` | string | **Yes** | Unpadded Base64url of 32-byte Ed25519 device public key. |
| `token` | string | **Yes** | Single-use pairing token from the QR payload. |
| `timestamp` | integer | **Yes** | UTC Unix epoch seconds; must be within ±60s of bridge clock. |
| `nonce` | string | **Yes** | Matches `^[A-Za-z0-9._-]{16,64}$` (recommended: 16 random bytes unpadded Base64url). |
| `client_type` | string | No | Defaults to `"android"` if omitted. Reserved values: `"android"`, `"browser_extension"`, `"cli"`. |
| `signature` | string | **Yes** | Unpadded Base64url of 64-byte Ed25519 signature over the canonical registration request payload. |

#### Canonical Registration Request Payload

UTF-8 bytes of the following 7 lines joined by `\n` (no trailing newline):

```text
pax-pair-request-v1
{device_id}
{device_name}
{pubkey}
{token}
{timestamp}
{nonce}
```

### 4.2 Bridge Validation & Atomic Token Consumption

Upon receiving `POST /pair/complete`, the bridge MUST:
1. Validate JSON structure, `v == 1` (`UNSUPPORTED_VERSION`), and field formats (`MALFORMED_PAYLOAD`).
2. Enforce timestamp skew: `abs(server_now - timestamp) <= 60` (`CLOCK_SKEW`).
3. Reconstruct `canonical_pair_request(device_id, device_name, pubkey, token, timestamp, nonce)` and verify `signature` against `pubkey` (`INVALID_SIGNATURE`).
4. Hash the submitted token: `token_hash = SHA256(token.encode("utf-8")).hexdigest()`.
5. In a single atomic SQLite transaction (`BEGIN IMMEDIATE`):
   - Look up `token_hash` in `pairing_tokens`.
   - If missing → reject with `PAIRING_TOKEN_UNKNOWN` (HTTP 401).
   - If `used_at IS NOT NULL` → reject with `PAIRING_TOKEN_USED` (HTTP 409).
   - If `expires_at < server_now` → reject with `PAIRING_TOKEN_EXPIRED` (HTTP 410).
   - Atomically mark `used_at = server_now, used_by_device_id = device_id`.
   - Insert or update the device row in `paired_devices` (`device_id`, `name`, `public_key`, `client_type`, `paired_at = server_now`, `last_seen_at = server_now`, `revoked_at = NULL`).
6. Sign and return the confirmation response.

### 4.3 Registration Response (`200 OK`)

```json
{
  "v": 1,
  "bridge_id": "brg_...",
  "device_id": "dev_...",
  "paired_at": 1764600001,
  "bridge_name": "workstation-1",
  "bridge_version": "0.1.0",
  "runtimes": ["agy", "hermes"],
  "signature": "<86-char-b64url-bridge-ed25519-signature>"
}
```

| Field | Type | Required | Description |
|---|---|---|---|
| `v` | integer | **Yes** | Protocol version (`1`). |
| `bridge_id` | string | **Yes** | Bridge's derived identifier (`brg_<16hex>`). |
| `device_id` | string | **Yes** | Echoed `device_id` from the request. |
| `paired_at` | integer | **Yes** | UTC Unix epoch seconds recorded by the bridge. |
| `bridge_name` | string | **Yes** | Bridge display name (no CR/LF). |
| `bridge_version` | string | **Yes** | Bridge version string (no CR/LF). |
| `runtimes` | string[] | **Yes** | Available runtimes enabled on this bridge (e.g., `["agy", "hermes"]`). |
| `signature` | string | **Yes** | Unpadded Base64url of 64-byte Ed25519 signature computed with the bridge's private key. |

#### Canonical Registration Response Payload

UTF-8 bytes of the following 7 lines joined by `\n` (no trailing newline):

```text
pax-pair-response-v1
{bridge_id}
{device_id}
{paired_at}
{bridge_name}
{bridge_version}
{runtimes_csv}
```

Where `{runtimes_csv}` is `",".join(sorted(runtimes))` (ASCII lexicographical sort, e.g., `"agy,hermes"`, or `""` if empty).

### 4.4 Client Confirmation Verification

Before persisting the paired bridge locally, the client MUST:
1. Verify `response.v == 1`, `response.bridge_id == qr.bridge_id`, and `response.device_id == request.device_id`.
2. Reconstruct `canonical_pair_response(...)` and verify `response.signature` using the **QR-scanned `qr.pubkey`**.
3. If verification fails, abort pairing with `BRIDGE_IDENTITY_MISMATCH` and do **not** save the bridge.
4. On success, persist the bridge (`bridge_id`, `name`, `url`, `bridge_pubkey`, `paired_at`, `runtimes`) in encrypted storage and automatically enable all returned runtimes and their profiles.

---

## 5. Canonical HTTP & MCP Request Signing Format

All authenticated HTTP REST endpoints and MCP SSE/JSON-RPC endpoints (`GET /sse`, `POST /messages/?session_id=...`, `/api/*`, etc.) require Ed25519 request signatures.

### 5.1 Authentication Headers

| Header | Format | Description |
|---|---|---|
| `X-Pax-Device-Id` | `^[A-Za-z0-9._-]{4,64}$` | Registered `device_id`. |
| `X-Pax-Timestamp` | Base-10 integer string | UTC Unix epoch seconds when the request was signed. |
| `X-Pax-Nonce` | `^[A-Za-z0-9._-]{16,64}$` | Unique random per-request nonce (recommended: 16 random bytes unpadded Base64url = 22 chars). |
| `X-Pax-Signature` | 86-char unpadded Base64url | 64-byte Ed25519 signature over the canonical HTTP request payload. |

Header name lookup on the server is case-insensitive per HTTP/1.1 & HTTP/2; clients SHOULD send the exact casing shown above.

### 5.2 Canonical HTTP Request Payload

UTF-8 bytes of the following 7 lines joined by `\n` (no trailing newline):

```text
pax-http-v1
{METHOD}
{PATH_AND_QUERY}
{X-Pax-Device-Id}
{X-Pax-Timestamp}
{X-Pax-Nonce}
{BODY_SHA256_HEX}
```

#### Exact Normalization Rules

1. **`{METHOD}`:** Uppercase ASCII HTTP method (`GET`, `POST`, `PUT`, `PATCH`, `DELETE`, etc.).
2. **`{PATH_AND_QUERY}`:**
   - Start with the raw percent-encoded path of the HTTP request target.
   - If the path is empty, normalize to `"/"`.
   - **Preserve trailing slashes** verbatim (e.g., `/messages/` MUST remain `/messages/`).
   - Do **not** decode percent-escapes or reorder query parameters.
   - If a non-empty raw query string is present, append `"?" + raw_query_string` exactly as transmitted on the wire (e.g., `/messages/?session_id=abc123&mode=fast`).
   - If the query string is absent or empty, omit `"?"`.
   - Exclude URI fragments (`#...`).
   - *Implementation notes:*
     - **Kotlin / OkHttp:** `val path = request.url.encodedPath.ifEmpty { "/" }`; `val query = request.url.encodedQuery`; `if (!query.isNullOrEmpty()) "$path?$query" else path`.
     - **Python / FastAPI (Starlette ASGI):** Use raw ASGI `scope["raw_path"]` (fallback `scope["path"].encode("utf-8")`) decoded as ASCII/UTF-8, defaulting to `"/"` if empty, plus `"?" + scope["query_string"].decode("ascii")` when `scope["query_string"]` is non-empty.
3. **`{X-Pax-Device-Id}`**, **`{X-Pax-Timestamp}`**, **`{X-Pax-Nonce}`:** Exact trimmed header values.
4. **`{BODY_SHA256_HEX}`:** Lowercase 64-char hex SHA-256 digest of the exact raw request body bytes transmitted on the wire.
   - For `GET` (including MCP `GET /sse`), `HEAD`, or bodyless requests, hash empty bytes `b""` → `e3b0c44298fc1c149afbf4c8996fb92427ae41e4649b934ca495991b7852b855`.

### 5.3 Bridge Verification Order, Skew & Replay Protection

When authenticating an incoming HTTP/MCP request, the bridge MUST:
1. Extract `X-Pax-Device-Id`, `X-Pax-Timestamp`, `X-Pax-Nonce`, `X-Pax-Signature`. If any are missing → `AUTH_HEADERS_MISSING` (HTTP 401). (If configured in legacy transition mode and `Authorization: Bearer ...` is provided without `X-Pax-*` headers, fall back to legacy bearer verification with a deprecation warning.)
2. Parse `X-Pax-Timestamp` as an integer and enforce **±60 seconds** skew (`abs(server_now - timestamp) <= 60`) → `CLOCK_SKEW` (HTTP 401).
3. Validate `X-Pax-Nonce` matches `^[A-Za-z0-9._-]{16,64}$` → `MALFORMED_PAYLOAD` (HTTP 400).
4. Look up `device_id` in SQLite `paired_devices`:
   - If not found → `UNKNOWN_DEVICE` (HTTP 401).
   - If `revoked_at IS NOT NULL` → `DEVICE_REVOKED` (HTTP 403).
5. Check the bounded in-memory nonce replay cache for `(device_id, nonce)`. If present → `NONCE_REPLAYED` (HTTP 401).
6. Compute `BODY_SHA256_HEX` over the raw request body bytes, construct `canonical_http_request(...)`, and verify `X-Pax-Signature` against the stored `paired_devices.public_key` → `INVALID_SIGNATURE` (HTTP 401).
7. **Only after signature verification succeeds**, insert `(device_id, nonce)` into the replay cache with a TTL of **180 seconds** (≥ 2× the ±60s skew window) so unauthenticated requests cannot pollute the cache.
8. Update `paired_devices.last_seen_at` asynchronously/throttled (e.g., at most once per 60 seconds per device) to avoid SQLite write contention on hot paths.

---

## 6. Structured Error Responses

All pairing and authentication error responses use JSON with a stable machine-readable `code`:

```json
{
  "error": {
    "code": "PAIRING_TOKEN_EXPIRED",
    "message": "Pairing token has expired."
  }
}
```

| Error Code | HTTP Status | Meaning |
|---|---|---|
| `UNSUPPORTED_VERSION` | 400 | `v` is not `1`. |
| `MALFORMED_PAYLOAD` | 400 | Invalid JSON, missing required field, invalid base64url/key length, or CR/LF in single-line fields. |
| `AUTH_HEADERS_MISSING` | 401 | Required `X-Pax-*` authentication headers are missing. |
| `PAIRING_TOKEN_UNKNOWN` | 401 | Pairing token does not exist. |
| `PAIRING_TOKEN_EXPIRED` | 410 | Pairing token TTL has elapsed. |
| `PAIRING_TOKEN_USED` | 409 | Single-use pairing token was already consumed. |
| `UNKNOWN_DEVICE` | 401 | `X-Pax-Device-Id` is not registered on this bridge. |
| `DEVICE_REVOKED` | 403 | Device has been revoked on this bridge. |
| `CLOCK_SKEW` | 401 | Timestamp exceeds ±60 seconds from bridge UTC clock. |
| `NONCE_REPLAYED` | 401 | `(device_id, nonce)` was already used within the replay window. |
| `INVALID_SIGNATURE` | 401 | Ed25519 signature verification failed. |
| `BRIDGE_IDENTITY_MISMATCH` | *(client)* | Bridge `bridge_id` or confirmation signature did not match the QR-scanned public key. |

---

## 7. Cross-Language Golden Test Vectors

The canonical golden test vectors live in [`docs/test-vectors/qr-onboarding-v1.json`](test-vectors/qr-onboarding-v1.json) and are executed in both test suites:

- **Bridge (Python):** `bridge/tests/test_qr_onboarding_vectors.py` (`cd bridge && uv run pytest tests`)
- **Android (Kotlin, in `berryhill/pax-mobile`):** `android/app/app/src/test/java/uk/co/mrsheep/halive/QrOnboardingProtocolVectorsTest.kt` (`cd android/app && ./gradlew :app:testNowakeDebugUnitTest`)

The vectors cover:
1. Deterministic Ed25519 keypair derivation from 32-byte seeds (bridge & device) and `bridge_id` / `device_id` derivation.
2. Compact QR pairing payload encoding & decoding (`pax://pair?d=...`), both minimal (no Gemini API key) and optional `bootstrap` variant.
3. Mutual registration handshake (`POST /pair/complete`): canonical request payload + device Ed25519 signature, and canonical response payload + bridge Ed25519 confirmation signature.
4. Canonical HTTP & MCP request signing:
   - `GET /sse` (empty body hash)
   - `POST /messages/?session_id=sess-42` (JSON-RPC body with query string & trailing slash)
   - `GET /api/fleet/status?include_profiles=true&limit=10` (GET with query string)
   - `POST /api/fleet/dispatch` (JSON REST body with UTF-8 characters)
5. Negative verification cases (tampered signature, wrong public key, tampered body/path, mismatched `bridge_id`).

---

## 8. Operator Setup, Multi-Machine Pairing & Migration Guide

### 8.1 Per-Workstation Bridge Setup
Each workstation runs its own independent `pax-fleet-bridge` instance with its own persistent Ed25519 identity (`<data_dir>/bridge_ed25519.key`, mode `0600`) and SQLite registry (`<data_dir>/devices.sqlite3`, WAL mode, mode `0600`). Default `<data_dir>` is `~/.local/share/pax` (overridable via `FLEET_DATA_DIR`).

Optional environment variables in `bridge/.env` (mode `0600`, gitignored):
- `FLEET_BRIDGE_NAME` — human-readable machine name embedded in QR payloads (defaults to hostname).
- `FLEET_PUBLIC_URL` — externally reachable bridge base URL (e.g., `https://workstation.example.ts.net:8765` or `http://<tailscale-ip>:8765`).
- `FLEET_ALLOW_LEGACY_BEARER=0` — disable static `FLEET_BEARER_TOKEN` fallback and enforce Ed25519 signatures exclusively.

### 8.2 Terminal QR Pairing (`pax-bridge pair`)
Run on the target workstation:
```bash
cd bridge
uv run pax-bridge pair \
  --url https://workstation.example.ts.net:8765 \
  --name workstation-1 \
  --ttl 300
```
Useful flags:
- `--invert` — invert block colors for light-background terminals.
- `--no-qr` — print metadata and the copyable `pax://pair?d=...` fallback URI only.
- `--json` — emit machine-readable JSON (`bridge_id`, `bridge_name`, `url`, `pubkey`, `exp`, `uri`).

The QR payload contains a single-use token (only its SHA-256 hash is stored in SQLite) and omits any Gemini API key by default.

### 8.3 Simultaneous Multi-Machine Onboarding on Android
1. **Initial setup (no pre-installed Gemini key):** Open Pax, scan the first workstation's QR code (or paste its `pax://pair?d=...` URI). Pax completes the mutual Ed25519 handshake, verifies the bridge's signature against the QR public key, and automatically enables both `agy` and `hermes` runtimes and their profiles.
2. **One-time Gemini API key:** Enter your Gemini API key once when prompted; it is saved in Android KeyStore `EncryptedSharedPreferences` independently from paired bridges.
3. **Add additional workstations:** Open **Settings → Paired Machines → Add Machine** and scan each additional workstation's QR code. Pax pairs the new workstation without asking for the Gemini API key again and maintains simultaneous MCP connections to all enabled bridges (each machine can be renamed, toggled on/off, or removed independently).

### 8.4 Listing, Renaming & Revoking Paired Devices
Use the CLI on any workstation (or authenticated `/api/v1/devices` REST endpoints):
```bash
cd bridge
uv run pax-bridge devices list                  # all paired devices (active + revoked)
uv run pax-bridge devices list --active-only    # active devices only
uv run pax-bridge devices list --json           # JSON output
uv run pax-bridge devices rename <device_id> "Work Phone"
uv run pax-bridge devices revoke <device_id>    # immediate 403 DEVICE_REVOKED on REST & MCP SSE
```
Revocation takes effect immediately on all subsequent HTTP REST calls, MCP JSON-RPC posts, and MCP SSE connections without restarting the bridge.

### 8.5 Migrating from Legacy `FLEET_BEARER_TOKEN`
1. **Pair devices during transition mode:** With an existing `FLEET_BEARER_TOKEN` in `bridge/.env`, the bridge accepts both Ed25519-signed requests and legacy `Authorization: Bearer` requests (emitting a throttled deprecation warning). Partial `X-Pax-*` headers always fail closed and never fall back to Bearer.
2. **Verify active Ed25519 pairings:** Confirm paired devices appear in `uv run pax-bridge devices list --active-only` and `GET /health` reports `ed25519_auth_enabled: true` and `paired_devices >= 1`.
3. **Enforce strict Ed25519 mode:** Set `FLEET_ALLOW_LEGACY_BEARER=0` in `bridge/.env` (and optionally remove `FLEET_BEARER_TOKEN` once no legacy clients remain), then restart the bridge (`systemctl --user restart pax-fleet-bridge.service`).
4. **Confirm enforcement:** Verify `GET /health` reports `legacy_bearer_enabled: false` and unauthenticated/legacy Bearer requests return `401 AUTH_HEADERS_MISSING`. Standard local loopback (`127.0.0.1` with no `FLEET_BEARER_TOKEN`) remains supported for local workstation development and automated tests.
