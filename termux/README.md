# Running Pax on Termux (DEPRECATED)

> **DEPRECATED:** Termux-on-Android bridge hosting (`127.0.0.1:8765` on-phone hosting) is **deprecated** and no longer actively maintained or recommended.
>
> Pax now standardizes on **per-workstation / server `pax-fleet-bridge` instances** paired directly over **Ed25519 QR onboarding** with **simultaneous multi-bridge connectivity** over Tailscale/LAN. Follow the primary Quick Start in the [root README](../README.md) instead.
>
> Standard Linux/macOS loopback (`127.0.0.1:8765`) remains supported for local development and automated tests. The legacy scripts in this directory are kept only for reference and existing migrations and may drift behind current bridge dependencies (such as `cryptography` for Ed25519 QR pairing).

## Legacy Quick Install (Inside Termux — Unsupported)

Historically, Pax could run on-device at `http://127.0.0.1:8765` inside Termux:

```bash
pkg install -y git
git clone https://github.com/berryhill/pax.git ~/pax
bash ~/pax/termux/install.sh
```

What `termux/install.sh` does:
1. Installs Termux prebuilt packages (`python`, `python-pydantic-core`, `nodejs-lts`, `openssh`, `git`, `termux-services`, `termux-api`) — zero Rust/C source compilation on `aarch64`.
2. Creates `bridge/.venv` with `--system-site-packages` so Termux's prebuilt `pydantic_core` is reused.
3. Pre-installs pure-JS `ddg-mcp-search@1.1.0` locally inside `bridge/node_tools/` for instant voice web search without cold `npx` downloads.
4. Generates `bridge/.env` (`chmod 600`) bound to `127.0.0.1:8765` with mandatory Bearer token authentication and copies `bridge/fleet_context.termux.md` to `bridge/fleet_context.md`.
5. Registers a `termux-services` (`runit`) daemon at `$PREFIX/var/service/pax-bridge` with `termux-wake-lock` and a `Termux:Boot` autostart script (automatically stopping and migrating any legacy `voicerr-bridge` service while preserving existing memory data).

After first install of `termux-services`, close and reopen Termux once, then run:

```bash
bash ~/pax/termux/doctor.sh
```

## Android Background-Survival Checklist

To prevent Android Doze or the Phantom Process Killer from stopping the Termux Python/Node bridge mid-call or overnight:

1. **Unrestricted Battery Usage:**
   - Android Settings → Apps → **Termux** → App battery usage → **Unrestricted**.
   - Android Settings → Apps → **Pax** → App battery usage → **Unrestricted**.
2. **Wake-Lock Enabled:**
   - The `pax-bridge` `runit` service automatically calls `termux-wake-lock` on startup.
3. **Android 12+ Phantom Process Killer Mitigation:**
   - Enable **Developer Options** → toggle **Disable child process restrictions** ON, **or** run over USB ADB from a computer:
     ```bash
     adb shell "/system/bin/device_config set_sync_disabled_for_tests persistent"
     adb shell "/system/bin/device_config put activity_manager max_phantom_processes 2147483647"
     ```
4. **Manual Service Controls (Termux):**
   - Start: `sv up pax-bridge`
   - Stop: `sv down pax-bridge`
   - Status: `sv status pax-bridge`
   - Logs: `tail -f ~/.local/share/pax/logs/current` *(or `~/.local/share/voicerr/logs/current` on migrated installs)*

## Optional Remote SSH Fleet (Tailscale)

When you also want voice dispatch to a workstation or laptop (`remote_hermes`, `agy_workstation`), add to `bridge/.env`:

```bash
FLEET_REMOTE_SSH_HOST=user@workstation-tailscale-ip
FLEET_REMOTE_AGENT_NAME=remote_hermes
FLEET_REMOTE_AGY_NAME=agy_workstation
FLEET_REMOTE_AGY_BIN=~/.local/bin/agy
```

If Tailscale or the remote host is offline, on-device `web_search`, `web_fetch`, `manage_skills`, and voice memory continue working uninterrupted.
