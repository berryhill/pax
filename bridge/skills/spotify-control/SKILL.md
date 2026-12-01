---
name: spotify-control
description: Control Spotify playback on the Android phone from Termux using Android Intents (am start/broadcast), Termux API volume controls, or optional Python spotipy Web API.
tags:
  - spotify
  - music
  - playback
  - media
  - audio
  - android
  - termux
  - intents
locality: local-bridge
default_active: false
required_local_tools: []
required_mcp: []
prompt_budget_tier: on-demand
---

# Spotify Control (Android / Termux)

Use this skill when the user asks to play, pause, skip, search, or adjust Spotify playback on their Android phone via the local Termux environment.

## Bundled Helper
Run `scripts/spotify_ctl.py` inside this skill directory (supports `--backend auto|intent|web` and `--dry-run`):
- `python3 scripts/spotify_ctl.py play-query "Daft Punk Around the World"`
- `python3 scripts/spotify_ctl.py open-uri "spotify:playlist:<id>:play"`
- `python3 scripts/spotify_ctl.py toggle | play | pause | next | previous`
- `python3 scripts/spotify_ctl.py volume --percent 50` (or raw index `volume 10` / relative `volume --step -1`)
- `python3 scripts/spotify_ctl.py status`

## Backend Strategy (Choose the Best Available)

### 1. Android Intents via Termux `am` (Zero Credentials, Local)
Requires `termux-am` (bundled with Termux). For background launches on Android 10–15, grant Termux the **Display over other apps** (`SYSTEM_ALERT_WINDOW`) permission.

- **Search and play a track, artist, or playlist:**
  ```bash
  am start -a android.media.action.MEDIA_PLAY_FROM_SEARCH \
    -p com.spotify.music \
    --es query "artist or song name" \
    --es android.intent.extra.focus "vnd.android.cursor.item/audio"
  ```
  If `-p com.spotify.music` fails on an alternate build, omit `-p` or fall back to `spotify:search:<urlencoded_query>`.
- **Open and play a direct Spotify URI or link (most reliable):**
  ```bash
  am start -a android.intent.action.VIEW -d "spotify:track:<id>"
  am start -a android.intent.action.VIEW -d "spotify:playlist:<id>:play"
  ```
- **Transport controls (play/pause, next, previous):**
  - Legacy Spotify widget broadcasts (works on older Android; often blocked on Android 14–15 if receivers are unexported or Spotify is force-stopped):
    ```bash
    am broadcast -a com.spotify.mobile.android.ui.widget.PLAY -p com.spotify.music
    am broadcast -a com.spotify.mobile.android.ui.widget.NEXT -p com.spotify.music
    am broadcast -a com.spotify.mobile.android.ui.widget.PREVIOUS -p com.spotify.music
    ```
  - Global Android media key events (requires local wireless ADB `adb connect 127.0.0.1:<port>` or root/Shizuku):
    - `85` = Play/Pause, `126` = Play, `127` = Pause, `87` = Next, `88` = Previous (`adb shell input keyevent 85`).
- **Media volume (no root, requires `termux-api`):**
  ```bash
  termux-volume music 8
  ```
  `scripts/spotify_ctl.py volume --percent 50` reads live `max_volume` (e.g., 25 on Pixel Bluetooth vs 15 on speaker), targets `STREAM_MUSIC` without altering `call` volume, and verifies readback (`volume_scope: android_media_stream`). Android has no non-root per-app volume API for Spotify.

### 2. Python `spotipy` Web API (Most Reliable on Android 14–15 & Connect Volume)
Android has no D-Bus/MPRIS for Termux. For reliable transport, "what's playing", and Spotify Connect volume (`volume_scope: spotify_connect`), install `spotipy` (Spotify Premium required) and set `SPOTIPY_CLIENT_ID`, `SPOTIPY_CLIENT_SECRET`, and `SPOTIPY_REDIRECT_URI` with scopes `user-read-playback-state user-modify-playback-state` (`open_browser=False` for initial Termux OAuth).
- `--backend web volume` checks `device.supports_volume`, catches `VOLUME_CONTROL_DISALLOWED` cleanly, verifies readback (tolerating coarse BT step quantization), and will **not** silently mutate headset/system volume unless `--fallback-system` is passed.

### 3. Headless Alternative
For independent software volume bypassing the Android Spotify UI and BT Absolute Volume limits, `go-librespot` (Termux Spotify Connect daemon, Premium required) exposes a local HTTP API.

## Volume Control Rules
1. **Spotify's own / in-app volume:** Use `--backend web volume --percent <0-100>` (or `--backend auto` with `spotipy`). If the device reports `supports_volume=false` / `VOLUME_CONTROL_DISALLOWED`, explain that Spotify Connect disallows independent volume on that device and offer system media volume or `go-librespot`.
2. **Active Pax call (`MODE_IN_COMMUNICATION` / BT SCO):** Prefer Pax's on-device `set_media_volume` / `get_media_volume` local tools first (targets `STREAM_MUSIC` only, verifies readback, reports BT SCO locks).
3. **System media volume via Termux:** Use `--backend intent volume --percent <0-100>` or `--step -1` (or `--fallback-system`). Never claim volume changed if `verified` is `false`.

## Playbook & Voice Rules
1. **Prefer direct execution**: Run `scripts/spotify_ctl.py` with `--backend auto`.
2. **Handle Android blocks & volume locks honestly**: On background-launch blocks, ask the user to grant "Display over other apps" to Termux; if `verified: false`, report the exact verified state rather than claiming success.
3. **Keep speech natural and secret-safe**: Confirm in 1–2 spoken sentences; never read URIs, commands, or `SPOTIPY_*` credentials aloud.
