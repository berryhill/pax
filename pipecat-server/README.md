# Pax Lane 2 — Pipecat Media & Session Server (PoC)

Standalone **Lane 2 (`Pipecat Multi-Model`)** proof-of-concept server introduced under Epic [#79](https://github.com/berryhill/pax/issues/79) / Workstream 2 ([#82](https://github.com/berryhill/pax/issues/82)).

- **Strictly isolated from Lane 1 (`Gemini Direct`) and `bridge/` (`pax-fleet-bridge`)**: `bridge/` retains zero Pipecat or WebRTC dependencies, and Lane 1 Android sessions continue connecting directly to Gemini Live unchanged.
- **Reconciled Deployment Topology:** Designed to colocate with local inference runtimes on a single rented Vast.ai `2 × RTX 5060 Ti 16 GB` Linux instance (or run CPU/cloud-only fallback on owned Linux/macOS hosts) while connecting securely to distributed `pax-fleet-bridge` machines over Tailscale/Ed25519 (see [Dual-Lane Architecture & Infrastructure Strategy](../docs/architecture/dual-lane-architecture.md)).
- **Linux / macOS server runtime only** (Termux-on-Android hosting is deprecated per [#78](https://github.com/berryhill/pax/issues/78)).
- Built on canonical **`pipecat-ai >= 1.17.0`** primitives:
  - `PipelineWorker` + `WorkerRunner(auto_end=False)`
  - `SmallWebRTCTransport` (`audio_in`, `audio_out`, `video_in` camera `>= 1 FPS`, Tailscale 1280 MTU SCTP clamp `1100`)
  - `GeminiLiveLLMService` (reference native S2S provider via non-deprecated `Settings`)
  - `UserBotLatencyObserver`, `ServiceMetricsObserver`, `TurnTrackingObserver`, optional OpenTelemetry tracing, and JSONL metrics export

## Quick Start

```bash
cd pipecat-server
cp .env.example .env
# Edit .env and set GEMINI_API_KEY=<your-google-ai-studio-key>
uv sync
uv run pax-pipecat
```

Default port is **`8766`** (avoiding collision with `pax-fleet-bridge` on `8765`).

### Live Endpoints
- `GET /health` — Service health, Pipecat version, registered providers, configured model/voice, camera FPS, ICE summary, active session count (all secrets redacted).
- `GET /health/ready` & `GET /api/v1/topology` — Deep non-blocking readiness and distributed topology probes across `Realtime-Venus Omni`, `MiniCPM-o 4.5`, `Gemini Live`, GPU 1 / GB10 / cloud specialists, local GPUs, and remote `pax-fleet-bridge` endpoints (graceful degradation; HTTP 503 only when zero primary providers are ready).
- `GET /api/v1/providers` — Capability discovery across all registered primary native S2S providers (`Realtime-Venus Omni` 1st, `MiniCPM-o 4.5` 2nd, `Gemini Live`).
- `GET /api/v1/bridges` — Connected `pax-fleet-bridge` execution plane status, tool count, and auth mode (redacted).
- `GET /api/v1/specialists` & `GET /api/v1/routing/telemetry` — Configured asynchronous specialists (cloud APIs, existing Hermes/`agy` bridge agents, optional Fast Voice Box GPU 1 / GB10 nodes), `RoutingPolicy` status, and structured routing telemetry.
- `POST/GET /api/v1/sessions/{session_id}/delegations` & `POST /api/v1/delegations/{task_id}/cancel` — Submit, inspect, and explicitly cancel asynchronous specialist tasks independently of user speech barge-in.
- `GET/POST/DELETE /api/v1/state/sessions*`, `GET /api/v1/state/search`, `POST /api/v1/state/sessions/{id}/recover`, `POST /api/v1/state/sync`, & `POST /api/v1/state/purge` — Recoverable SQLite + FTS5 session state with strict user/session isolation, incognito zero-persistence mode, secret redaction, TTL retention, and durable Ed25519 sync back to `pax-fleet-bridge` `/api/v1/context/turns` & `/api/v1/memory`.
- `GET/POST /api/v1/ice-config` — Returns STUN/TURN ICE servers (including optional ephemeral Coturn HMAC-SHA1 TURN credentials) and a short-lived signaling bearer token; authenticates Pax v1 Ed25519 `X-Pax-*` headers when enabled.
- `POST /api/offer` & `PATCH /api/offer` — `SmallWebRTCTransport` SDP offer/answer (with optional `request_data` session-start provider/model/voice/FPS selection) and trickle ICE endpoints.
- `GET /api/v1/sessions` — Active & recent session summaries with capabilities, latency, turns, and error telemetry.
- `POST /api/v1/sessions/{session_id}/context` — Inject asynchronous context into an active session (`interruptible=False`, capability-gated).
- `POST /api/v1/sessions/{session_id}/image` — Submit single-still images (e.g. Meta Ray-Ban glasses captures via `UserImageRawFrame`) or `>=1 FPS` camera frames (`InputImageRawFrame`) into an active session.
- `POST /api/v1/sessions/{session_id}/interrupt` — Cancel active spoken output only (`InterruptionFrame`, leaving background tasks running).
- `GET /api/v1/metrics/summary` — Aggregate P50/P95/P99 user-bot latency, service TTFB/TTFA, turn, and interruption statistics.
- `GET /client/` — Optional `pipecat-ai-prebuilt` browser WebRTC test UI for immediate audio + webcam validation.

## Testing

```bash
cd pipecat-server
uv run pytest tests
```

Verify Lane 1 isolation remains intact:
```bash
./scripts/check-lane1-isolation.sh --diff-base origin/main
```
