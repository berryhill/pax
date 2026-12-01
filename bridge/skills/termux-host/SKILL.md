---
name: termux-host
description: Operational guide for running Voicerr's MCP bridge locally inside Termux on Android, including loopback auth, wake-lock, termux-api, and offline fallback behavior.
tags:
  - termux
  - android
  - local
  - loopback
  - operations
---

# Termux On-Device Host Guide

Voicerr is designed to run **Termux-first** directly on the Android device so voice sessions keep working even when laptops and remote servers are asleep or Tailscale is disconnected.

## Runtime Architecture
- **Loopback Bridge:** `voicerr-fleet-bridge` listens on `http://127.0.0.1:8765` inside Termux, supervised by `termux-services` (`runit`) under `voicerr-bridge`.
- **Mandatory Auth:** Even on `127.0.0.1`, Bearer token authentication remains enforced so other Android apps cannot invoke MCP tools.
- **On-Device Capabilities:**
  - Direct `web_search` and `web_fetch` via pinned local `ddg-mcp-search@1.1.0` (Node.js, zero native addons).
  - Local `manage_skills` discovery and loading across `bridge/skills`, `~/.agents/skills`, and `~/.hermes/skills`.
  - Optional `termux-api` integration (clipboard via `termux-clipboard-set/get`, battery status via `termux-battery-status`, notifications, and shared storage under `~/storage`).

## Background Survival & Troubleshooting
- Keep Android Battery usage set to **Unrestricted** for both **Termux** and **Voicerr Live**.
- The `runit` service acquires `termux-wake-lock` to prevent Doze from suspending the bridge mid-call.
- On Android 12+, disable child process restrictions in Developer Options (or set `max_phantom_processes` via ADB) to prevent the Phantom Process Killer from stopping Python/Node workers.
- If Voicerr Live reports the Termux bridge is stopped, open Termux and run `sv up voicerr-bridge` or run `~/voicerr/termux/doctor.sh`.

## Graceful Offline Degradation
- When Tailscale or remote SSH hosts (`remote_hermes`, `agy_workstation`) are offline, continue serving `web_search`, `web_fetch`, `manage_skills`, and voice memory locally without erroring out.
- Only attempt remote SSH dispatch when the user explicitly asks about remote repos, desktop services, or workstation agents.
