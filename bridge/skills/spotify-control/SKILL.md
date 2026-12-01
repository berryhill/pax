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
  Note: `scripts/spotify_ctl.py volume --percent 50` queries `termux-volume` for the live `music` stream `max_volume` (e.g., 25 on Pixel Bluetooth vs 15 on speaker), targets `STREAM_MUSIC` without altering `call` volume, and verifies the post-change readback. During an active Pax voice call (`MODE_IN_COMMUNICATION` / Bluetooth SCO), prefer Pax's on-device `set_media_volume` tool; if Android/Bluetooth Absolute Volume keeps `STREAM_MUSIC` locked, report the verified failure accurately rather than claiming the volume changed.

### 2. Python `spotipy` Web API (Most Reliable on Android 14–15)
Android does not expose Linux D-Bus/MPRIS to Termux (`playerctl` and `dbus-python` cannot control the Android Spotify app). For reliable pause, skip, queue, volume, and "what's playing" queries without Android 14–15 background-intent limits, use `spotipy` (`pip install spotipy`, Spotify Premium required for playback control):
- Configure `SPOTIPY_CLIENT_ID`, `SPOTIPY_CLIENT_SECRET`, and `SPOTIPY_REDIRECT_URI` (e.g. `http://127.0.0.1:8888/callback`) in the Termux environment with scopes `user-read-playback-state user-modify-playback-state`.
- Use `open_browser=False` during initial OAuth in Termux so the user authorizes in their phone browser and pastes the callback URL once.

### 3. Headless Alternative
For fully scriptable local playback bypassing the Android Spotify UI, `go-librespot` (Spotify Connect daemon in Termux, Premium required) exposes a local HTTP API controllable with `curl`.

## Playbook & Voice Rules
1. **Prefer direct execution**: Run `scripts/spotify_ctl.py` with `--backend auto` (uses `spotipy` when configured, otherwise Android Intents / `termux-volume`).
2. **Handle Android 14–15 blocks gracefully**: If `am start` reports a background activity launch block, tell the user briefly to allow "Display over other apps" for Termux or open Spotify once; if `am broadcast` is ignored, recommend configuring `spotipy` or wireless ADB.
3. **Keep speech natural and secret-safe**: Confirm the action in 1–2 spoken sentences (e.g., *"Playing Daft Punk on Spotify"*). Never read URIs, shell commands, or `SPOTIPY_*` credentials aloud.
