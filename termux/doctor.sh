#!/usr/bin/env bash
set -euo pipefail

# [DEPRECATED] Legacy health & readiness checker for Pax Termux-on-Android bridge.
# Termux-on-Android bridge hosting is deprecated; use per-workstation/server
# pax-fleet-bridge + Ed25519 QR onboarding instead (see README.md).
cat >&2 <<'EOF'
[DEPRECATION WARNING] Termux-on-Android bridge hosting is DEPRECATED and no longer actively maintained.
  Migrate to per-workstation / server pax-fleet-bridge + Ed25519 QR onboarding (see README.md).
EOF

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
PAX_DIR="$(cd "$SCRIPT_DIR/.." && pwd)"
BRIDGE_DIR="$PAX_DIR/bridge"
ENV_FILE="$BRIDGE_DIR/.env"

PASS=0
FAIL=0

ok()   { echo "[OK]   $1"; PASS=$((PASS + 1)); }
warn() { echo "[WARN] $1"; }
fail() { echo "[FAIL] $1"; FAIL=$((FAIL + 1)); }

HOST="127.0.0.1"
PORT="8765"
TOKEN=""
REMOTE_SSH=""

if [ -f "$ENV_FILE" ]; then
  HOST="$(grep -E '^FLEET_BRIDGE_HOST=' "$ENV_FILE" | tail -1 | cut -d= -f2- || echo 127.0.0.1)"
  PORT="$(grep -E '^FLEET_BRIDGE_PORT=' "$ENV_FILE" | tail -1 | cut -d= -f2- || echo 8765)"
  TOKEN="$(grep -E '^FLEET_BEARER_TOKEN=' "$ENV_FILE" | tail -1 | cut -d= -f2- || true)"
  REMOTE_SSH="$(grep -E '^FLEET_REMOTE_SSH_HOST=' "$ENV_FILE" | tail -1 | cut -d= -f2- || true)"
fi
[ "$HOST" = "0.0.0.0" ] && HOST="127.0.0.1"
BASE_URL="http://${HOST}:${PORT}"

echo "==> Pax Termux Doctor ($BASE_URL)"

# 1. Loopback /health
HEALTH_JSON="$(curl -fsS --max-time 5 "${BASE_URL}/health" 2>/dev/null || true)"
if [ -n "$HEALTH_JSON" ]; then
  STATUS="$(python3 -c 'import json,sys; d=json.loads(sys.argv[1]); print(d.get("status",""))' "$HEALTH_JSON" 2>/dev/null || true)"
  SKILLS_CNT="$(python3 -c 'import json,sys; d=json.loads(sys.argv[1]); print(d.get("skills_indexed",0))' "$HEALTH_JSON" 2>/dev/null || echo 0)"
  DDG_STATUS="$(python3 -c 'import json,sys; d=json.loads(sys.argv[1]); print((d.get("mcp_servers") or {}).get("ddg-search",{}).get("status","missing"))' "$HEALTH_JSON" 2>/dev/null || echo missing)"
  if [ "$STATUS" = "ok" ]; then
    ok "/health reachable (status=ok, skills_indexed=${SKILLS_CNT}, ddg-search=${DDG_STATUS})"
  else
    fail "/health returned unexpected status: ${STATUS:-empty}"
  fi
  if [ "${SKILLS_CNT:-0}" -ge 5 ]; then
    ok "SkillRegistry indexed ${SKILLS_CNT} skills"
  else
    fail "SkillRegistry indexed only ${SKILLS_CNT} skills (expected >= 5 bundled skills)"
  fi
  if [ "$DDG_STATUS" = "ok" ]; then
    ok "ddg-search MCP proxy reported status=ok"
  else
    fail "ddg-search MCP proxy status is '${DDG_STATUS}'"
  fi
else
  fail "Bridge unreachable at ${BASE_URL}/health (run: sv up pax-bridge)"
fi

# 2. Bearer auth check (401 without token, 200 with token)
UNAUTH_CODE="$(curl -s -o /dev/null -w '%{http_code}' --max-time 5 "${BASE_URL}/api/v1/memory/settings" || echo 000)"
if [ "$UNAUTH_CODE" = "401" ]; then
  ok "Unauthenticated request rejected with HTTP 401"
else
  fail "Expected HTTP 401 without Bearer token, got HTTP ${UNAUTH_CODE}"
fi

if [ -n "$TOKEN" ]; then
  AUTH_CODE="$(curl -s -o /dev/null -w '%{http_code}' --max-time 5 -H "Authorization: Bearer ${TOKEN}" "${BASE_URL}/api/v1/memory/settings" || echo 000)"
  if [ "$AUTH_CODE" = "200" ]; then
    ok "Authenticated request succeeded with HTTP 200"
  else
    fail "Authenticated request failed with HTTP ${AUTH_CODE}"
  fi
else
  warn "FLEET_BEARER_TOKEN not found in bridge/.env; skipping authenticated check"
fi

# 3. Direct ddg-mcp-search stdio handshake check
LOCAL_DDG="$BRIDGE_DIR/node_tools/node_modules/ddg-mcp-search/dist/index.js"
if [ -f "$LOCAL_DDG" ] && command -v node >/dev/null 2>&1; then
  HANDSHAKE="$(printf '{"jsonrpc":"2.0","id":1,"method":"initialize","params":{"protocolVersion":"2024-11-05","capabilities":{},"clientInfo":{"name":"pax-doctor","version":"1.0"}}}\n' \
    | timeout 8 node "$LOCAL_DDG" 2>/dev/null | head -n 1 || true)"
  if echo "$HANDSHAKE" | grep -q '"result"'; then
    ok "Local ddg-mcp-search stdio initialize handshake passed"
  else
    fail "Local ddg-mcp-search stdio handshake failed"
  fi
else
  warn "Local pinned ddg-mcp-search not found at $LOCAL_DDG (will fall back to npx)"
fi

# 4. Termux wake-lock / runit service check
if [ -n "${TERMUX_VERSION:-}" ] || [ "${PREFIX:-}" = "/data/data/com.termux/files/usr" ]; then
  if command -v sv >/dev/null 2>&1 && sv status pax-bridge 2>/dev/null | grep -q '^run:'; then
    ok "runit service pax-bridge is running"
  else
    warn "runit service pax-bridge is not running (run: sv up pax-bridge)"
  fi
  if command -v sv >/dev/null 2>&1 && sv status voicerr-bridge 2>/dev/null | grep -q '^run:'; then
    warn "legacy runit service voicerr-bridge is still running (re-run termux/install.sh to migrate to pax-bridge)"
  fi
  if command -v termux-wake-lock >/dev/null 2>&1; then
    ok "termux-wake-lock command is available"
  else
    warn "termux-wake-lock not installed (pkg install termux-api)"
  fi
fi

# 5. Optional Tailscale / remote SSH reachability
if [ -n "$REMOTE_SSH" ]; then
  if ssh -o BatchMode=yes -o ConnectTimeout=3 "$REMOTE_SSH" true 2>/dev/null; then
    ok "Optional remote SSH host '${REMOTE_SSH}' is reachable"
  else
    warn "Optional remote SSH host '${REMOTE_SSH}' is offline (on-device mode still works)"
  fi
fi

echo ""
echo "Summary: ${PASS} passed, ${FAIL} failed."
[ "$FAIL" -eq 0 ]
