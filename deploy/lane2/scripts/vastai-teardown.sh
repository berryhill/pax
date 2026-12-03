#!/usr/bin/env bash
# Graceful teardown for Pax Lane 2 on Vast.ai: flushes committed session turns back to pax-fleet-bridge
# and reminds operator to DESTROY (not just stop) the instance to halt disk billing.
set -euo pipefail

PIPECAT_URL="${PIPECAT_URL:-http://127.0.0.1:8766}"
COMPOSE_FILE="${COMPOSE_FILE:-deploy/lane2/docker-compose.fast-voice-box.yml}"

echo "=== [Pax Lane 2] Flushing durable session state to pax-fleet-bridge ==="
if command -v curl >/dev/null 2>&1; then
  curl -sf -X POST "${PIPECAT_URL}/api/v1/state/sync" || echo "[INFO] Server unreachable or sync skipped."
fi

if command -v docker >/dev/null 2>&1 && [ -f "$COMPOSE_FILE" ]; then
  echo "=== Stopping Lane 2 Docker Compose profiles ==="
  docker compose -f "$COMPOSE_FILE" \
    --profile config-b-venus-1gpu \
    --profile config-d-venus-2gpu \
    --profile config-a-minicpm-1gpu \
    --profile config-d-minicpm-2gpu \
    --profile config-c-dual-s2s \
    down --remove-orphans || true
fi

echo ""
echo "================================================================================"
echo "[BILLING REMINDER] DESTROY (do not merely stop) your Vast.ai instance when idle!"
echo "Stopped Vast.ai instances continue billing disk storage (~\$0.10-\$0.15/GB-mo)."
echo "Committed turns synced to pax-fleet-bridge remain durable; Lane 1 is unaffected."
echo "================================================================================"
