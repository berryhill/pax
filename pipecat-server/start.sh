#!/usr/bin/env bash
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
cd "$SCRIPT_DIR"

HOST="$(grep -E '^PAX_PIPECAT_HOST=' .env 2>/dev/null | tail -1 | cut -d= -f2 || echo "0.0.0.0")"
PORT="$(grep -E '^PAX_PIPECAT_PORT=' .env 2>/dev/null | tail -1 | cut -d= -f2 || echo "8766")"

echo "Starting Pax Lane 2 Pipecat Server on ${HOST:-0.0.0.0}:${PORT:-8766}"
if [ -x "${SCRIPT_DIR}/.venv/bin/pax-pipecat" ]; then
  exec "${SCRIPT_DIR}/.venv/bin/pax-pipecat"
elif command -v uv >/dev/null 2>&1; then
  exec uv run pax-pipecat
else
  exec python3 -m pax_pipecat.cli
fi
