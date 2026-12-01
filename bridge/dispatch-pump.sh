#!/usr/bin/env bash
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
cd "$SCRIPT_DIR"

if [ -x "${SCRIPT_DIR}/.venv/bin/hermes-dispatch-pump" ]; then
  exec "${SCRIPT_DIR}/.venv/bin/hermes-dispatch-pump" "$@"
elif command -v uv >/dev/null 2>&1; then
  exec uv run hermes-dispatch-pump "$@"
else
  exec python3 -m fleet_bridge.dispatch_pump "$@"
fi
