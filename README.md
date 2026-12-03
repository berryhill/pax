# Pax — Pixel Gemini Live Voice Agent for Hermes & `agy`

*(Formerly Voicerr.)* Fork of [`mrsheepuk/ha-live`](https://github.com/mrsheepuk/ha-live) (MIT) paired with a lightweight Python FastAPI **Fleet MCP SSE Bridge** so you can talk with **Pax** on Android over native Gemini Live speech-to-speech with on-device skills, vectorized transcript recall, live multi-agent rooms, and async background dispatch to **Hermes** and **`agy`** with spontaneous spoken completion push-back.

## Layout
- `bridge/` — FastAPI + uvicorn MCP SSE server (`pax-fleet-bridge`) exposing `web_search` and `web_fetch` (via upstream stdio DuckDuckGo MCP `ddg-mcp-search@1.1.0` with SSRF guardrails), `manage_skills` (bundled portable `SKILL.md` suite including `browser-control`), `list_agents`, `dispatch_task`, `check_status`, `cancel_task`, live group rooms (`room_manage`, `room_send`), voice memory, WebSocket browser control hub (`/ws/extension`, `/ws/controller`, `/api/v1/browser/*`, and `browser_status`/`browser_inspect`/`browser_command` MCP tools), live `notifications/fleet_update` SSE push-back, and dynamic `fleet_context.md` instructions.
- `browser-extension/` — Zero-build Chrome MV3 extension + CLI/SDK (`browser-extension/extension/` loaded unpacked in Chrome) that connects over WebSocket to `pax-fleet-bridge` for full hybrid browser automation (tabs, windows, DOM scripting, screenshots, and `chrome.debugger` CDP). See [browser-extension/README.md](browser-extension/README.md).
- `termux/` — *(Deprecated)* Legacy Termux-on-Android bootstrap (`install.sh`), health diagnostics (`doctor.sh`), and migration notice (`termux/README.md`). Use per-workstation / server `pax-fleet-bridge` + QR onboarding instead.
- `android/` — Forked `ha-live` Android client (`nowake` product flavor, displayed as **Pax**):
  - Android KeyStore `EncryptedSharedPreferences` for Gemini API key + per-device Ed25519 keys (`allowBackup="false"`), with QR onboarding, simultaneous multi-bridge pairing, and optional custom/local loopback endpoints.
  - On-device vectorized SQLite phone transcript recall (`search_phone_transcripts`, `list_phone_conversations`, `get_phone_transcript`).
  - Non-blocking async MCP tool execution + plain-text MCP response fallback.
  - Turn-aware `sendTextWhenIdle()` queue for SSE push-back so updates never cut off active speech.
  - Hardware `AcousticEchoCanceler` + `NoiseSuppressor` and tuned Gemini Live VAD (`START_SENSITIVITY_LOW`, `END_SENSITIVITY_LOW`, `silence_duration_ms=1000`, `TURN_INCLUDES_ONLY_ACTIVITY`).
  - Dynamic MCP `InitializeResult.instructions` injected into the session prompt on startup.
- `docs/architecture/dual-lane-architecture.md` — Dual-Lane Architecture ADR & Lane 1 protection contract ([Epic #79](https://github.com/berryhill/pax/issues/79)): preserves **Lane 1 (`Gemini Direct`)** untouched while introducing **Lane 2 (`Pipecat Multi-Model`)** as an independent Linux/macOS server-mediated media plane (`pipecat-server/`).
- `pipecat-server/` — Standalone **Lane 2** Pipecat (`pipecat-ai >= 1.17.0`) PoC media & session server (`SmallWebRTCTransport` audio + `>=1 FPS` camera video, `GeminiLiveLLMService` reference provider, `PipelineWorker` + `WorkerRunner`, latency/usage observability, optional `/client` prebuilt browser UI). Completely isolated from `bridge/` and Lane 1. See [pipecat-server/README.md](pipecat-server/README.md).
- `design/` — Pax brand identity & design system: shared dark/light design tokens (`tokens/`), SVG logo & wordmark masters (`logos/`), exported PNG icons (`icons/`), Open Graph social preview card (`social/`), and hero artwork (`artwork/`). See [design/README.md](design/README.md).
- `website/` — Static Vite product website and developer quickstart built directly from `design/`. See [website/README.md](website/README.md).

## Quick Start

### 1. Run a Per-Workstation / Server Fleet MCP SSE Bridge (Linux / macOS)
Run an independent `pax-fleet-bridge` instance on each workstation or server you want to control — every host maintains its own Ed25519 identity (`~/.local/share/pax/bridge_ed25519.key`, mode `0600`) and SQLite paired-device registry (`~/.local/share/pax/devices.sqlite3`, WAL mode) with zero shared static secrets:
```bash
cd bridge
cp fleet_context.example.md fleet_context.md   # optional: customize your agent roster/context
./start.sh
```
Check health: `curl http://127.0.0.1:8765/health` (exposes `bridge_id`, `paired_devices`, `ed25519_auth_enabled`, and `legacy_bearer_enabled`).

> **Upgrading from a legacy `voicerr` Linux systemd unit:** stop and disable the old unit first (`systemctl --user disable --now voicerr-fleet-bridge.service`) before enabling a renamed `pax-fleet-bridge.service` so port `8765` does not collide. Existing data in `~/.local/share/voicerr` is preserved automatically when `FLEET_DATA_DIR` is unset.

> **Deprecated — Termux on Android:** Hosting `pax-fleet-bridge` inside Termux on Android is deprecated and no longer actively maintained. Migrate to per-workstation / server bridges paired directly over Ed25519 QR onboarding and simultaneous multi-bridge mode (below). Standard Linux/macOS loopback (`127.0.0.1:8765`) remains fully supported for local development and tests. See [termux/README.md](termux/README.md) for legacy details.

#### Optional: Hermes Dispatch Pump (`hermes-dispatch-pump`)
To run a configurable Hermes task dispatch pump directly from this repository (discovering Hermes profiles, invoking `dispatch.py` on a bounded cycle, and emitting allowlisted JSON-line summaries):
```bash
cp bridge/hermes-dispatch-pump.example.yaml bridge/hermes-dispatch-pump.yaml
./bridge/dispatch-pump.sh --check
./systemd/install-dispatch-pump.sh          # install systemd user unit (add --enable to start immediately)
```

### 2. Build & Sideload the Android APK (`nowake` flavor)
```bash
cd android/app
./gradlew assembleNowakeDebug
adb install -r app/build/outputs/apk/nowake/debug/app-nowake-debug.apk
```
On Linux, run `sudo ./setup-adb-udev.sh` once if `adb` reports missing USB permissions for a Google Pixel.

### 3. Secure QR Onboarding & Simultaneous Multi-Machine Pairing
Fresh Pax installs require **no pre-installed Gemini API key** and **no static bearer token copy-paste**:

1. **Generate a single-use pairing QR code on a workstation** (5-minute default TTL; never embeds a Gemini API key):
   ```bash
   cd bridge
   uv run pax-bridge pair --url https://workstation.example.ts.net:8765 --name workstation-1
   ```
   Use `--invert` on light-background terminals or copy the printed `pax://pair?d=...` fallback URI if camera scanning is unavailable.
2. **Scan the QR code in Pax on Android**:
   - The phone generates a persistent Ed25519 keypair in Android KeyStore `EncryptedSharedPreferences`, completes the mutual `POST /pair/complete` handshake (verifying the bridge's Ed25519 signature against the QR public key to prevent MITM), and automatically onboards both **AGY** and **Hermes** runtimes and their profiles in a single scan.
3. **Enter your Gemini API key once**:
   - On first-time setup, enter your Google AI Studio Gemini API key once in encrypted on-device storage. It is reused automatically across all paired machines.
4. **Join additional workstations (simultaneous multi-bridge mode)**:
   - On a second workstation, start its independent bridge and run `uv run pax-bridge pair --url https://workstation-2.example.ts.net:8765 --name workstation-2`.
   - In Pax (**Settings → Paired Machines → Add Machine**), scan the second QR code. Pax joins the new workstation immediately without re-entering the Gemini API key and connects to all enabled workstations simultaneously.

### 4. Managing Paired Devices & Migrating off Legacy `FLEET_BEARER_TOKEN`
Inspect, rename, or immediately revoke paired devices on any workstation:
```bash
cd bridge
uv run pax-bridge devices list                # add --active-only or --json
uv run pax-bridge devices rename <device_id> "Work Phone"
uv run pax-bridge devices revoke <device_id>  # rejected immediately on REST + MCP SSE
```

**Migrating an existing bridge from `FLEET_BEARER_TOKEN` to strict Ed25519 auth:**
1. Pair your Android device(s) via `uv run pax-bridge pair ...` while transition mode is active (when `FLEET_BEARER_TOKEN` is set in `bridge/.env`, legacy bearer requests log a deprecation warning so you can pair without downtime).
2. Confirm `paired_devices >= 1` via `curl http://127.0.0.1:8765/health` or `uv run pax-bridge devices list --active-only`.
3. Disable static bearer fallback in `bridge/.env` and restart the bridge:
   ```bash
   FLEET_ALLOW_LEGACY_BEARER=0
   ```
   (Optionally remove `FLEET_BEARER_TOKEN` once no legacy clients such as older extensions rely on it.) Standard local loopback (`127.0.0.1`) development continues to work seamlessly when no static bearer token is set. See [docs/qr-onboarding-protocol.md](docs/qr-onboarding-protocol.md) for the full v1 cryptographic protocol and migration checklist.

### 5. Optional: Connect Chrome Browser Control Extension
Load `browser-extension/extension/` unpacked in `chrome://extensions`, open the **Pax Bridge Control** popup, set `ws://127.0.0.1:8765/ws/extension` (or your Tailscale host) + token, and click **Save** -> **Connect**. See [browser-extension/README.md](browser-extension/README.md) for CLI and protocol details.

## Pax v3 Status (Epic #11)
- **Implemented & Closed:** Core 5-tab UI shell, top bar, theming, and connection status ribbon ([#12](https://github.com/berryhill/pax/issues/12)); compact live talk dock, animated 3-state orb visualizer, and barge-in ([#13](https://github.com/berryhill/pax/issues/13)).
- **Outstanding (Open Issues #14–#20):** Floating PiP & camera source picker polish ([#14](https://github.com/berryhill/pax/issues/14)), History search/filters & card-fidelity Transcript Reader ([#15](https://github.com/berryhill/pax/issues/15)), Fleet jobs/rooms UI & bridge `/api/v1/jobs` routes ([#16](https://github.com/berryhill/pax/issues/16)), embedded Profiles/Settings & Skills Inspector UI ([#17](https://github.com/berryhill/pax/issues/17)), Always-On Memory sheet & redacted/filtered Debug Logs ([#18](https://github.com/berryhill/pax/issues/18)), modular local voice UI control tools & remaining `UiCommand` handlers ([#19](https://github.com/berryhill/pax/issues/19)), and bridge `/api/v1/skills` routes plus final Pixel E2E verification ([#20](https://github.com/berryhill/pax/issues/20)).
- See [docs/pax-v3-epic-11-status.md](docs/pax-v3-epic-11-status.md) for the full audit breakdown of what is implemented versus outstanding for each issue.

## Attribution
The Android client in `android/` is forked from [mrsheepuk/ha-live](https://github.com/mrsheepuk/ha-live) under the MIT License (see `android/LICENSE`).
