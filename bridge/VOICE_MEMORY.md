# Voice memory

Pax is a personal single-operator bridge with **always-on, bridge-scoped conversation context**. No separate per-user credentials are required.

## Transport authentication

- When `FLEET_BEARER_TOKEN` is set, every `/mcp_server/*`, `/api/v1/memory*`, and `/api/v1/context/turns` request must present `Authorization: Bearer <token>` (compared in constant time).
- When `FLEET_BEARER_TOKEN` is unset, requests are permitted **only** when both `FLEET_BRIDGE_HOST` and the client peer address are loopback (`127.0.0.1`, `::1`, or `localhost`)—typical for standard local loopback development and automated tests. Non-loopback bindings (such as `0.0.0.0`) fail closed with HTTP `401` unless `FLEET_BEARER_TOKEN` is configured.
- Legacy per-user environment variables (`FLEET_USER_TOKEN_HASHES`, `FLEET_BEARER_USER_ID`, `FLEET_DEV_SINGLE_USER_ID`) are deprecated and no longer required; existing `.env` files containing `FLEET_BEARER_USER_ID` are ignored cleanly without error.
- Use an encrypted transport such as HTTPS or a private Tailscale link for remote access.

## Always-on context & storage

- All authenticated non-incognito sessions share the bridge-local context namespace (`FLEET_CONTEXT_NAMESPACE`, default `"default"`).
- Conversation memory is **enabled by default** on first boot (SQLite schema v2) and stored in `FLEET_DATA_DIR` (default `~/.local/share/pax`, with automatic fallback to existing `~/.local/share/voicerr`, permissions `0o700`) inside `memory.sqlite3` (`0o600`, `WAL`, `secure_delete=ON`).
- Records expire automatically after `FLEET_RETENTION_DAYS` (default `30` days, swept hourly) and are redacted via `clean()` before persistence to strip bearer tokens, API keys, private keys, and URL credentials.
- Context briefings are structured (saved facts plus chronologically ordered recent voice turns, dispatches, and agent summaries wrapped as reference data) and capped at `FLEET_MEMORY_CHARS` (default `3200`, configurable up to `16384`).
- On every non-incognito MCP `initialize`, the briefing is appended to `InitializeResult.instructions` so Gemini Live immediately knows prior conversation context.
- Hermes `voice-router` uses deterministic epoch-scoped session names (`voice-router-e{epoch}-YYYY-MM-DD` when `HERMES_ROTATE_DAILY=1`, or `voice-router-e{epoch}` when `HERMES_ROTATE_DAILY=0`). Full briefings are injected on bridge restart, midnight rollover, epoch rotation, busy-overflow to `hermes_worker`, and dispatches to stateless/remote agents; warm same-day `voice-router` turns receive only newly recorded deltas (`voice_turn`, `fact`, `agent_summary`).

## Spoken voice turn sync

- The Android client asynchronously posts finalized Gemini Live spoken turns (`user` and `assistant`) to `POST /api/v1/context/turns` (non-blocking, same-origin, idempotent by turn `id`).
- If `X-Fleet-Incognito: 1` is set or memory is paused, `POST /api/v1/context/turns` returns `204 No Content` and writes nothing.

## Privacy controls & API

- In Android Settings, open the overflow menu and choose **Voice memory** to **Pause memory** / **Resume memory**, toggle **Use incognito for new sessions**, or **Forget all saved memory**.
- Sessions with `X-Fleet-Incognito: 1` write zero database rows, receive no prior briefing, hide memory MCP tools (`remember_fact`, `recall_memory`, `forget_memory`), and invoke Hermes in one-shot `--source tool` mode.
- HTTP endpoints (all authenticated via bridge transport auth):
  - `GET /api/v1/memory/settings` and `PATCH /api/v1/memory/settings` (`{"memory_enabled": true|false}`)
  - `GET /api/v1/memory` (optional `q` query) and `GET /api/v1/memory/export`
  - `DELETE /api/v1/memory` (optional `id`, `session_id`, `since` Unix timestamp; omitting filters deletes all records and increments the Hermes session epoch)
  - `POST /api/v1/context/turns`

## Testing

Run `uv run pytest tests` from `bridge/`. The tests use disposable SQLite files, isolated local HTTP servers, and a synthetic Hermes executable.
