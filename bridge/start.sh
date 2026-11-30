#!/usr/bin/env bash
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
cd "$SCRIPT_DIR"

if [ ! -f .env ]; then
  TOKEN="$(python3 -c 'import secrets; print(secrets.token_hex(24))')"
  umask 077
  WORKSPACE_DIR="$(cd "$SCRIPT_DIR/.." && pwd)"
  cat > .env <<EOF
FLEET_BRIDGE_HOST=0.0.0.0
FLEET_BRIDGE_PORT=8765
FLEET_BEARER_TOKEN=${TOKEN}
FLEET_WORKDIR=${WORKSPACE_DIR}
HERMES_VOICE_SESSION=voice-router
HERMES_DOER_SESSION=voice-doer
HERMES_RUN_BUDGET_SEC=240
AGY_TIMEOUT_SEC=240
AGY_EFFORT=low
AGY_SKIP_PERMISSIONS=0
EOF
  echo "Created bridge/.env with a generated Bearer token (chmod 600)."
fi

TS_IP="$(tailscale ip -4 2>/dev/null | head -1 || true)"
PORT="$(grep -E '^FLEET_BRIDGE_PORT=' .env | tail -1 | cut -d= -f2 || echo 8765)"
PORT="${PORT:-8765}"

echo "Starting Voicerr Fleet MCP SSE Bridge on 0.0.0.0:${PORT}"
if [ -n "$TS_IP" ]; then
  echo "Tailscale URL for Pixel app: http://${TS_IP}:${PORT}"
fi
echo "Token file: ${SCRIPT_DIR}/.env (not printed for safety)"

exec uv run fleet-bridge
