---
name: device-ops-termux
description: Diagnose Android/Termux bridge connectivity, inspect non-secret app settings, run bridge health checks, and review debug logs with strict secret redaction.
tags:
  - termux
  - diagnostics
  - ops
  - bridge
  - logs
locality: local-bridge
default_active: false
required_local_tools:
  - get_settings
  - test_bridge_connection
  - get_debug_logs
required_mcp: []
prompt_budget_tier: on-demand
---

# Device Ops & Termux Diagnostics

Use this workflow when the user reports bridge connection failures, tool timeouts, Termux service issues, or asks to check app settings and debug logs.

## Tools
- `get_settings()`: Read current non-secret app and bridge configuration (URL, mode, voice, toggles).
- `test_bridge_connection()`: Probe the configured bridge `/health` and authenticated endpoints and report latency/errors.
- `get_debug_logs(limit?)`: Fetch recent redacted client/bridge diagnostic log lines.

## Playbook
1. **Verify config and connectivity first**:
   - Call `get_settings()` and `test_bridge_connection()` to see whether the bridge is targeting Termux loopback (`127.0.0.1:8765`) or a remote Tailscale host, and whether auth or network reachability is failing.
2. **Inspect recent logs on failure**:
   - Call `get_debug_logs()` to pinpoint HTTP 401 auth mismatches, SSE disconnects, or upstream MCP errors.
3. **Give concrete recovery steps**:
   - If Termux loopback is unreachable, guide the user to check Termux (`sv status pax-bridge` / `sv up pax-bridge` or `~/pax/termux/doctor.sh`) and ensure Android Battery optimization is set to **Unrestricted**.
   - If HTTP 401 occurs, instruct the user to verify their Bearer token matches `FLEET_BEARER_TOKEN` in app settings.
4. **Never leak secrets**:
   - Never read API keys, Bearer tokens, or raw auth headers aloud from settings or logs.
