#!/usr/bin/env bash
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
cd "$SCRIPT_DIR"

IS_TERMUX=0
if [ -n "${TERMUX_VERSION:-}" ] || [ "${PREFIX:-}" = "/data/data/com.termux/files/usr" ]; then
  IS_TERMUX=1
fi

DEFAULT_HOST="0.0.0.0"
DEFAULT_ENABLE_AGY="1"
PAX_DATA_DIR="${HOME}/.local/share/pax"
LEGACY_DATA_DIR="${HOME}/.local/share/voicerr"
if [ -n "${FLEET_DATA_DIR:-}" ]; then
  DEFAULT_DATA_DIR="${FLEET_DATA_DIR}"
elif [ ! -d "$PAX_DATA_DIR" ] && [ -f "${LEGACY_DATA_DIR}/memory.sqlite3" ]; then
  DEFAULT_DATA_DIR="$LEGACY_DATA_DIR"
else
  DEFAULT_DATA_DIR="$PAX_DATA_DIR"
fi
if [ "$IS_TERMUX" -eq 1 ]; then
  echo "[DEPRECATION WARNING] Termux-on-Android bridge hosting is deprecated and no longer actively maintained. Migrate to a per-workstation / server pax-fleet-bridge + Ed25519 QR onboarding (see README.md)." >&2
  DEFAULT_HOST="127.0.0.1"
  if ! command -v agy >/dev/null 2>&1; then
    DEFAULT_ENABLE_AGY="0"
  fi
fi

mkdir -p "$DEFAULT_DATA_DIR"
chmod 700 "$DEFAULT_DATA_DIR"

if [ ! -f .env ]; then
  TOKEN="$(python3 -c 'import secrets; print(secrets.token_hex(24))')"
  umask 077
  WORKSPACE_DIR="$(cd "$SCRIPT_DIR/.." && pwd)"
  cat > .env <<EOF
FLEET_BRIDGE_HOST=${DEFAULT_HOST}
FLEET_BRIDGE_PORT=8765
FLEET_BEARER_TOKEN=${TOKEN}
FLEET_DATA_DIR=${DEFAULT_DATA_DIR}
FLEET_MEMORY_CHARS=3200
FLEET_WORKDIR=${WORKSPACE_DIR}
FLEET_ENABLE_AGY=${DEFAULT_ENABLE_AGY}
HERMES_VOICE_SESSION=voice-router
HERMES_DOER_SESSION=voice-doer
HERMES_ROTATE_DAILY=1
HERMES_RUN_BUDGET_SEC=240
AGY_TIMEOUT_SEC=240
AGY_EFFORT=low
AGY_SKIP_PERMISSIONS=0
AGY_AGENT=
EOF
  chmod 600 .env
  echo "Created bridge/.env with a generated Bearer token (chmod 600)."
fi

if [ "$IS_TERMUX" -eq 1 ] && [ ! -f fleet_context.md ] && [ -f fleet_context.termux.md ]; then
  cp fleet_context.termux.md fleet_context.md
  echo "Initialized bridge/fleet_context.md from fleet_context.termux.md."
fi

HOST="$(grep -E '^FLEET_BRIDGE_HOST=' .env | tail -1 | cut -d= -f2 || echo "$DEFAULT_HOST")"
HOST="${HOST:-$DEFAULT_HOST}"
PORT="$(grep -E '^FLEET_BRIDGE_PORT=' .env | tail -1 | cut -d= -f2 || echo 8765)"
PORT="${PORT:-8765}"

echo "Starting Pax Fleet MCP SSE Bridge on ${HOST}:${PORT}"
if [ "$IS_TERMUX" -eq 1 ]; then
  echo "Legacy Termux loopback URL (deprecated): http://127.0.0.1:${PORT}"
else
  TS_IP="$(tailscale ip -4 2>/dev/null | head -1 || true)"
  if [ -n "$TS_IP" ]; then
    echo "Tailscale URL for Pixel app: http://${TS_IP}:${PORT}"
  fi
fi
echo "Token file: ${SCRIPT_DIR}/.env (not printed for safety)"

if [ -x "${SCRIPT_DIR}/.venv/bin/fleet-bridge" ]; then
  exec "${SCRIPT_DIR}/.venv/bin/fleet-bridge"
elif command -v uv >/dev/null 2>&1; then
  exec uv run fleet-bridge
else
  exec python3 -m fleet_bridge.cli
fi
