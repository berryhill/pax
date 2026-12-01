# Voicerr — Pixel Gemini Live Voice Client for Hermes & `agy`

Fork of [`mrsheepuk/ha-live`](https://github.com/mrsheepuk/ha-live) (MIT) paired with a lightweight Python FastAPI **Fleet MCP SSE Bridge** so you can talk on Android with native Gemini Live speech-to-speech while dispatching async background tasks to **Hermes** and **`agy`** with spontaneous spoken completion push-back.

## Layout
- `bridge/` — Pure-Python-compatible FastAPI + uvicorn MCP SSE server exposing `web_search` and `web_fetch` (via upstream stdio DuckDuckGo MCP `ddg-mcp-search@1.1.0` with SSRF guardrails), `manage_skills` (bundled portable `SKILL.md` suite), `list_agents`, `dispatch_task`, `check_status`, `cancel_task`, voice memory, live `notifications/fleet_update` SSE push-back, and dynamic `fleet_context.md` instructions.
- `termux/` — Idempotent Termux-on-Android bootstrap (`install.sh`), health diagnostics (`doctor.sh`), Hermes MCP setup (`configure-hermes-mcp.sh`), and background-survival guide (`termux/README.md`).
- `android/` — Forked `ha-live` Android client (`nowake` product flavor):
  - Android KeyStore `EncryptedSharedPreferences` for Gemini API key + Fleet Bearer token (`allowBackup="false"`), with one-tap **Local Termux (`http://127.0.0.1:8765`)** and **Remote Host** endpoint profiles.
  - Non-blocking async MCP tool execution + plain-text MCP response fallback.
  - Turn-aware `sendTextWhenIdle()` queue for SSE push-back so updates never cut off active speech.
  - Hardware `AcousticEchoCanceler` + `NoiseSuppressor` and tuned Gemini Live VAD (`START_SENSITIVITY_LOW`, `END_SENSITIVITY_LOW`, `silence_duration_ms=1000`, `TURN_INCLUDES_ONLY_ACTIVITY`).
  - Dynamic MCP `InitializeResult.instructions` injected into the session prompt on startup.

## Quick Start

### Option A: Termux On-Device Default (Recommended)
Run the Voicerr bridge directly on your Android phone at `http://127.0.0.1:8765` with zero dependency on a laptop being awake:
```bash
# Inside Termux on Android
pkg install -y git
git clone https://github.com/javiermora/voicerr.git ~/voicerr
bash ~/voicerr/termux/install.sh
bash ~/voicerr/termux/doctor.sh
```
See [termux/README.md](termux/README.md) for Android background-survival settings (Unrestricted battery mode for Termux & Voicerr Live, `termux-wake-lock`, and Android 12+ Phantom Process Killer mitigation).

### Option B: Linux / Workstation Fleet MCP SSE Bridge
```bash
cd bridge
cp fleet_context.example.md fleet_context.md   # optional: customize your agent roster/context
./start.sh
```
On first run, `start.sh` generates `bridge/.env` (`chmod 600`, gitignored) with a random `FLEET_BEARER_TOKEN` and listens on `0.0.0.0:8765` (or `127.0.0.1:8765` on Termux).
Check health: `curl http://127.0.0.1:8765/health`

### 2. Build & Sideload the Android APK (`nowake` flavor)
```bash
cd android/app
./gradlew assembleNowakeDebug
adb install -r app/build/outputs/apk/nowake/debug/app-nowake-debug.apk
```
On Linux, run `sudo ./setup-adb-udev.sh` once if `adb` reports missing USB permissions for a Google Pixel.

### 3. Configure on Your Pixel
Open **Voicerr Live** on your Pixel (or run `./fill-pixel-onboarding.sh http://127.0.0.1:8765` over USB ADB), tap **Local Termux (On-Device)** or **Remote Host**, and enter:
- **Gemini API Key** (from Google AI Studio)
- **Fleet MCP Bridge URL** (`http://127.0.0.1:8765` for Termux, or `http://<tailscale-ip>:8765` for a remote host)
- **Bearer Token** (`FLEET_BEARER_TOKEN` in `bridge/.env`)

## Attribution
The Android client in `android/` is forked from [mrsheepuk/ha-live](https://github.com/mrsheepuk/ha-live) under the MIT License (see `android/LICENSE`).
