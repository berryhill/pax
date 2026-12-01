# Pax — Pixel Gemini Live Voice Agent for Hermes & `agy`

*(Formerly Voicerr.)* Fork of [`mrsheepuk/ha-live`](https://github.com/mrsheepuk/ha-live) (MIT) paired with a lightweight Python FastAPI **Fleet MCP SSE Bridge** so you can talk with **Pax** on Android over native Gemini Live speech-to-speech with on-device skills, vectorized transcript recall, live multi-agent rooms, and async background dispatch to **Hermes** and **`agy`** with spontaneous spoken completion push-back.

## Layout
- `bridge/` — Pure-Python-compatible FastAPI + uvicorn MCP SSE server (`pax-fleet-bridge`) exposing `web_search` and `web_fetch` (via upstream stdio DuckDuckGo MCP `ddg-mcp-search@1.1.0` with SSRF guardrails), `manage_skills` (bundled portable `SKILL.md` suite including `browser-control`), `list_agents`, `dispatch_task`, `check_status`, `cancel_task`, live group rooms (`room_manage`, `room_send`), voice memory, WebSocket browser control hub (`/ws/extension`, `/ws/controller`, `/api/v1/browser/*`, and `browser_status`/`browser_inspect`/`browser_command` MCP tools), live `notifications/fleet_update` SSE push-back, and dynamic `fleet_context.md` instructions.
- `browser-extension/` — Zero-build Chrome MV3 extension + CLI/SDK (`browser-extension/extension/` loaded unpacked in Chrome) that connects over WebSocket to `pax-fleet-bridge` for full hybrid browser automation (tabs, windows, DOM scripting, screenshots, and `chrome.debugger` CDP). See [browser-extension/README.md](browser-extension/README.md).
- `termux/` — Idempotent Termux-on-Android bootstrap (`install.sh`), health diagnostics (`doctor.sh`), Hermes MCP setup (`configure-hermes-mcp.sh`), and background-survival guide (`termux/README.md`).
- `android/` — Forked `ha-live` Android client (`nowake` product flavor, displayed as **Pax**):
  - Android KeyStore `EncryptedSharedPreferences` for Gemini API key + Fleet Bearer token (`allowBackup="false"`), with one-tap **Local Termux (`http://127.0.0.1:8765`)** and **Remote Host** endpoint profiles.
  - On-device vectorized SQLite phone transcript recall (`search_phone_transcripts`, `list_phone_conversations`, `get_phone_transcript`).
  - Non-blocking async MCP tool execution + plain-text MCP response fallback.
  - Turn-aware `sendTextWhenIdle()` queue for SSE push-back so updates never cut off active speech.
  - Hardware `AcousticEchoCanceler` + `NoiseSuppressor` and tuned Gemini Live VAD (`START_SENSITIVITY_LOW`, `END_SENSITIVITY_LOW`, `silence_duration_ms=1000`, `TURN_INCLUDES_ONLY_ACTIVITY`).
  - Dynamic MCP `InitializeResult.instructions` injected into the session prompt on startup.

## Quick Start

### Option A: Termux On-Device Default (Recommended)
Run the Pax bridge directly on your Android phone at `http://127.0.0.1:8765` with zero dependency on a laptop being awake:
```bash
# Inside Termux on Android
pkg install -y git
git clone https://github.com/berryhill/pax.git ~/pax
bash ~/pax/termux/install.sh
bash ~/pax/termux/doctor.sh
```
See [termux/README.md](termux/README.md) for Android background-survival settings (Unrestricted battery mode for Termux & Pax, `termux-wake-lock`, and Android 12+ Phantom Process Killer mitigation).

### Option B: Linux / Workstation Fleet MCP SSE Bridge
```bash
cd bridge
cp fleet_context.example.md fleet_context.md   # optional: customize your agent roster/context
./start.sh
```
On first run, `start.sh` generates `bridge/.env` (`chmod 600`, gitignored) with a random `FLEET_BEARER_TOKEN` and listens on `0.0.0.0:8765` (or `127.0.0.1:8765` on Termux).
Check health: `curl http://127.0.0.1:8765/health`

> **Upgrading from a legacy `voicerr` Linux systemd unit:** stop and disable the old unit first (`systemctl --user disable --now voicerr-fleet-bridge.service`) before enabling a renamed `pax-fleet-bridge.service` so port `8765` does not collide. Existing data in `~/.local/share/voicerr` is preserved automatically when `FLEET_DATA_DIR` is unset.

### Option C: Hermes Dispatch Pump (`hermes-dispatch-pump`)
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

### 3. Configure on Your Pixel
Open **Pax** on your Pixel (or run `./fill-pixel-onboarding.sh http://127.0.0.1:8765` over USB ADB), tap **Local Termux (On-Device)** or **Remote Host**, and enter:
- **Gemini API Key** (from Google AI Studio)
- **Fleet MCP Bridge URL** (`http://127.0.0.1:8765` for Termux, or `http://<tailscale-ip>:8765` for a remote host)
- **Bearer Token** (`FLEET_BEARER_TOKEN` in `bridge/.env`)

### 4. Optional: Connect Chrome Browser Control Extension
Load `browser-extension/extension/` unpacked in `chrome://extensions`, open the **Pax Bridge Control** popup, set `ws://127.0.0.1:8765/ws/extension` (or your Tailscale host) + `FLEET_BEARER_TOKEN`, and click **Save** -> **Connect**. See [browser-extension/README.md](browser-extension/README.md) for CLI and protocol details.

## Pax v3 Status (Epic #11)
- **Implemented & Closed:** Core 5-tab UI shell, top bar, theming, and connection status ribbon ([#12](https://github.com/berryhill/pax/issues/12)); compact live talk dock, animated 3-state orb visualizer, and barge-in ([#13](https://github.com/berryhill/pax/issues/13)).
- **Outstanding (Open Issues #14–#20):** Floating PiP & camera source picker polish ([#14](https://github.com/berryhill/pax/issues/14)), History search/filters & card-fidelity Transcript Reader ([#15](https://github.com/berryhill/pax/issues/15)), Fleet jobs/rooms UI & bridge `/api/v1/jobs` routes ([#16](https://github.com/berryhill/pax/issues/16)), embedded Profiles/Settings & Skills Inspector UI ([#17](https://github.com/berryhill/pax/issues/17)), Always-On Memory sheet & redacted/filtered Debug Logs ([#18](https://github.com/berryhill/pax/issues/18)), modular local voice UI control tools & remaining `UiCommand` handlers ([#19](https://github.com/berryhill/pax/issues/19)), and bridge `/api/v1/skills` routes plus final Pixel E2E verification ([#20](https://github.com/berryhill/pax/issues/20)).
- See [docs/pax-v3-epic-11-status.md](docs/pax-v3-epic-11-status.md) for the full audit breakdown of what is implemented versus outstanding for each issue.

## Attribution
The Android client in `android/` is forked from [mrsheepuk/ha-live](https://github.com/mrsheepuk/ha-live) under the MIT License (see `android/LICENSE`).
