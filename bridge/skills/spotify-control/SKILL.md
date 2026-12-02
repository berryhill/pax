---
name: spotify-control
description: Control Spotify playback across Linux, macOS, and Android devices using the Python spotipy Web API (Spotify Connect), headless go-librespot, Pax on-device media volume tools, or optional legacy Android Intent commands.
tags:
  - spotify
  - music
  - playback
  - media
  - audio
  - android
  - linux
  - macos
locality: local-bridge
default_active: false
required_local_tools: []
required_mcp: []
prompt_budget_tier: on-demand
---

# Spotify Control

Use this skill when the user asks to play, pause, skip, search, or adjust Spotify playback across Linux, macOS, or Android Spotify Connect devices.

## Bundled Helper
Run `scripts/spotify_ctl.py` inside this skill directory (supports `--backend auto|web|intent` and `--dry-run`):
- `python3 scripts/spotify_ctl.py play-query "Daft Punk Around the World"`
- `python3 scripts/spotify_ctl.py open-uri "spotify:playlist:<id>:play"`
- `python3 scripts/spotify_ctl.py toggle | play | pause | next | previous`
- `python3 scripts/spotify_ctl.py volume --percent 50` (or relative `volume --step -10`)
- `python3 scripts/spotify_ctl.py status`

## Backend Strategy (Choose the Best Available)

### 1. Python `spotipy` Web API / Spotify Connect (Recommended — Linux, macOS & Android)
For reliable transport, search, "what's playing", and Spotify Connect volume (`volume_scope: spotify_connect`) from any workstation bridge, install `spotipy` (Spotify Premium required) and set `SPOTIPY_CLIENT_ID`, `SPOTIPY_CLIENT_SECRET`, and `SPOTIPY_REDIRECT_URI` with scopes `user-read-playback-state user-modify-playback-state`.
- `--backend web volume` checks `device.supports_volume`, catches `VOLUME_CONTROL_DISALLOWED` cleanly, verifies readback (tolerating coarse BT step quantization), and will **not** silently mutate system volume unless `--fallback-system` is passed.

### 2. Headless Alternative (`go-librespot`)
For independent software volume bypassing OS media UI and Bluetooth Absolute Volume limits on Linux/macOS servers, `go-librespot` (Spotify Connect daemon, Premium required) exposes a local HTTP API.

### 3. Legacy Android Intent / Media Key Backend (Deprecated on-phone hosting)
`scripts/spotify_ctl.py --backend intent` also retains support for Android `am start` / `am broadcast` intents and wireless ADB media key events (`adb shell input keyevent 85|126|127|87|88`) when run in an Android shell environment. Note that Termux-on-Android bridge hosting is deprecated; prefer `--backend web` from a workstation bridge and Pax's native Android tools (`set_media_volume` / `get_media_volume`) for phone media volume.

## Volume Control Rules
1. **Spotify's own / Connect volume:** Use `--backend web volume --percent <0-100>` (or `--backend auto` with `spotipy`). If the device reports `supports_volume=false` / `VOLUME_CONTROL_DISALLOWED`, explain that Spotify Connect disallows independent volume on that device and offer system media volume or `go-librespot`.
2. **Active Pax call (`MODE_IN_COMMUNICATION` / BT SCO):** Prefer Pax's on-device `set_media_volume` / `get_media_volume` local tools first (targets `STREAM_MUSIC` only, verifies readback, reports BT SCO locks).
3. **Never claim volume changed if `verified` is `false`**: Always report the exact verified state rather than claiming success.

## Playbook & Voice Rules
1. **Prefer direct execution**: Run `scripts/spotify_ctl.py` with `--backend auto` (or `--backend web` on workstation bridges).
2. **Handle device blocks & volume locks honestly**: If Spotify Connect disallows volume control or `verified: false`, report the exact verified state clearly.
3. **Keep speech natural and secret-safe**: Confirm in 1–2 spoken sentences; never read URIs, commands, or `SPOTIPY_*` credentials aloud.
