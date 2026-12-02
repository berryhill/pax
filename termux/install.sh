#!/usr/bin/env bash
set -euo pipefail

# [DEPRECATED] Legacy Termux-on-Android bootstrap & runit daemon installer for Pax.
# Termux-on-Android bridge hosting is deprecated; use per-workstation/server
# pax-fleet-bridge + Ed25519 QR onboarding instead (see README.md).
# Usage:
#   bash termux/install.sh
# Env overrides:
#   PAX_DIR=~/pax          (legacy fallback: VOICERR_DIR)
#   PAX_REPO_URL=...       (legacy fallback: VOICERR_REPO_URL)
#   PAX_SKIP_CLIPBOARD=1   (legacy fallback: VOICERR_SKIP_CLIPBOARD)

cat >&2 <<'EOF'
[DEPRECATION WARNING] Termux-on-Android bridge hosting is DEPRECATED and no longer actively maintained.
  Migrate to per-workstation / server pax-fleet-bridge + Ed25519 QR onboarding (see README.md).
  Legacy Termux bootstrap scripts may drift behind current dependencies (e.g. python-cryptography).
EOF

PAX_DIR_EXPLICIT=0
if [ -n "${PAX_DIR:-}" ] || [ -n "${VOICERR_DIR:-}" ]; then
  PAX_DIR_EXPLICIT=1
fi
PAX_DIR="${PAX_DIR:-${VOICERR_DIR:-$HOME/pax}}"
PAX_REPO_URL="${PAX_REPO_URL:-${VOICERR_REPO_URL:-https://github.com/berryhill/pax.git}}"
PAX_SKIP_CLIPBOARD="${PAX_SKIP_CLIPBOARD:-${VOICERR_SKIP_CLIPBOARD:-0}}"

if [ -n "${FLEET_DATA_DIR:-}" ]; then
  DATA_DIR="$FLEET_DATA_DIR"
elif [ ! -d "$HOME/.local/share/pax" ] && [ -f "$HOME/.local/share/voicerr/memory.sqlite3" ]; then
  DATA_DIR="$HOME/.local/share/voicerr"
else
  DATA_DIR="$HOME/.local/share/pax"
fi

IS_TERMUX=0
if [ -n "${TERMUX_VERSION:-}" ] || [ "${PREFIX:-}" = "/data/data/com.termux/files/usr" ]; then
  IS_TERMUX=1
fi

echo "==> Pax Termux Installer"
if [ "$IS_TERMUX" -eq 1 ]; then
  echo "--> Installing Termux packages (pure-Python + prebuilt pydantic-core + Node LTS)..."
  pkg update -y
  pkg install -y python python-pydantic-core nodejs-lts openssh git termux-services termux-api
else
  echo "--> Non-Termux shell detected; skipping 'pkg install' (assumes python3, node, npm, git are installed)."
fi

# Clone or update repository (preserving existing ~/voicerr or current checkout if present)
if [ -d "$PAX_DIR/.git" ]; then
  echo "--> Updating existing repo at $PAX_DIR..."
  git -C "$PAX_DIR" pull --ff-only || echo "    (git pull skipped — local changes or offline)"
else
  SCRIPT_REPO="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
  if [ "$PAX_DIR_EXPLICIT" -eq 0 ] && [ -d "$SCRIPT_REPO/.git" ]; then
    echo "--> Using current checkout at $SCRIPT_REPO"
    PAX_DIR="$SCRIPT_REPO"
  elif [ "$PAX_DIR_EXPLICIT" -eq 0 ] && [ -d "$HOME/voicerr/.git" ]; then
    echo "--> Updating existing legacy checkout at $HOME/voicerr..."
    PAX_DIR="$HOME/voicerr"
    git -C "$PAX_DIR" pull --ff-only || echo "    (git pull skipped — local changes or offline)"
  else
    echo "--> Cloning Pax into $PAX_DIR..."
    git clone "$PAX_REPO_URL" "$PAX_DIR"
  fi
fi

BRIDGE_DIR="$PAX_DIR/bridge"
VENV_DIR="$BRIDGE_DIR/.venv"

echo "--> Creating Python venv with --system-site-packages (reuses Termux prebuilt pydantic_core)..."
if [ ! -d "$VENV_DIR" ]; then
  python3 -m venv --system-site-packages "$VENV_DIR"
fi
"$VENV_DIR/bin/pip" install --upgrade pip >/dev/null 2>&1 || true
"$VENV_DIR/bin/pip" install --no-build-isolation -e "$BRIDGE_DIR" 2>/dev/null \
  || "$VENV_DIR/bin/pip" install -e "$BRIDGE_DIR"

echo "--> Pre-installing pinned ddg-mcp-search@1.1.0 locally in bridge/node_tools/..."
NODE_TOOLS_DIR="$BRIDGE_DIR/node_tools"
if [ -f "$NODE_TOOLS_DIR/package.json" ]; then
  if [ -f "$NODE_TOOLS_DIR/package-lock.json" ]; then
    (cd "$NODE_TOOLS_DIR" && npm ci --omit=dev)
  else
    (cd "$NODE_TOOLS_DIR" && npm install --omit=dev --no-audit --no-fund)
  fi
fi

echo "--> Preparing secure data directory ($DATA_DIR)..."
umask 077
mkdir -p "$DATA_DIR" "$DATA_DIR/logs"
chmod 700 "$DATA_DIR" "$DATA_DIR/logs"

ENV_FILE="$BRIDGE_DIR/.env"
if [ ! -f "$ENV_FILE" ]; then
  TOKEN="$("$VENV_DIR/bin/python" -c 'import secrets; print(secrets.token_hex(24))')"
  cat > "$ENV_FILE" <<EOF
FLEET_BRIDGE_HOST=127.0.0.1
FLEET_BRIDGE_PORT=8765
FLEET_BEARER_TOKEN=${TOKEN}
FLEET_DATA_DIR=${DATA_DIR}
FLEET_MEMORY_CHARS=3200
FLEET_WORKDIR=${PAX_DIR}
FLEET_ENABLE_AGY=0
HERMES_VOICE_SESSION=voice-router
HERMES_DOER_SESSION=voice-doer
HERMES_ROTATE_DAILY=1
HERMES_RUN_BUDGET_SEC=240
AGY_TIMEOUT_SEC=240
AGY_EFFORT=low
AGY_SKIP_PERMISSIONS=0
EOF
  chmod 600 "$ENV_FILE"
  echo "    Created $ENV_FILE (chmod 600)."
else
  chmod 600 "$ENV_FILE"
  echo "    Preserving existing $ENV_FILE."
fi

if [ ! -f "$BRIDGE_DIR/fleet_context.md" ] && [ -f "$BRIDGE_DIR/fleet_context.termux.md" ]; then
  cp "$BRIDGE_DIR/fleet_context.termux.md" "$BRIDGE_DIR/fleet_context.md"
  echo "    Copied fleet_context.termux.md -> bridge/fleet_context.md."
fi

# Configure Termux runit service & Termux:Boot script
if [ "$IS_TERMUX" -eq 1 ] && [ -n "${PREFIX:-}" ]; then
  # Migrate cleanly off legacy 'voicerr-bridge' service so port 8765 never collides
  LEGACY_SV_DIR="$PREFIX/var/service/voicerr-bridge"
  if [ -d "$LEGACY_SV_DIR" ]; then
    echo "--> Migrating legacy runit service 'voicerr-bridge' -> 'pax-bridge'..."
    if command -v sv >/dev/null 2>&1; then
      sv down voicerr-bridge || true
    fi
    if command -v sv-disable >/dev/null 2>&1; then
      sv-disable voicerr-bridge || true
    fi
    rm -rf "$LEGACY_SV_DIR"
  fi
  rm -f "$HOME/.termux/boot/start-voicerr-bridge.sh"

  SV_DIR="$PREFIX/var/service/pax-bridge"
  LOG_DIR="$SV_DIR/log"
  mkdir -p "$SV_DIR" "$LOG_DIR"

  cat > "$SV_DIR/run" <<EOF
#!/data/data/com.termux/files/usr/bin/sh
exec 2>&1
if command -v termux-wake-lock >/dev/null 2>&1; then
  termux-wake-lock || true
fi
cd "$BRIDGE_DIR"
export HOME="$HOME"
export PATH="$VENV_DIR/bin:\$PATH"
exec "$VENV_DIR/bin/pax-bridge"
EOF
  chmod +x "$SV_DIR/run"

  cat > "$LOG_DIR/run" <<EOF
#!/data/data/com.termux/files/usr/bin/sh
exec svlogd -tt "$DATA_DIR/logs"
EOF
  chmod +x "$LOG_DIR/run"

  if command -v sv-enable >/dev/null 2>&1; then
    sv-enable pax-bridge || true
  fi
  if command -v sv >/dev/null 2>&1; then
    sv up pax-bridge || true
  fi

  BOOT_DIR="$HOME/.termux/boot"
  mkdir -p "$BOOT_DIR"
  cat > "$BOOT_DIR/start-pax-bridge.sh" <<'EOF'
#!/data/data/com.termux/files/usr/bin/sh
if command -v termux-wake-lock >/dev/null 2>&1; then
  termux-wake-lock || true
fi
if [ -x "$PREFIX/bin/sv" ]; then
  sv up pax-bridge || true
fi
EOF
  chmod +x "$BOOT_DIR/start-pax-bridge.sh"
  echo "--> Registered runit service 'pax-bridge' and Termux:Boot autostart script."
fi

# Configure Hermes MCP parity if hermes is installed
if command -v hermes >/dev/null 2>&1 && [ -x "$PAX_DIR/termux/configure-hermes-mcp.sh" ]; then
  echo "--> Detected Hermes CLI; configuring ddg-search MCP server..."
  bash "$PAX_DIR/termux/configure-hermes-mcp.sh" || true
fi

# Optional clipboard copy of Bearer token for zero-typo Pixel onboarding
if [ "${PAX_SKIP_CLIPBOARD:-0}" != "1" ] && command -v termux-clipboard-set >/dev/null 2>&1; then
  TOKEN_VAL="$(grep -E '^FLEET_BEARER_TOKEN=' "$ENV_FILE" | tail -1 | cut -d= -f2- || true)"
  if [ -n "$TOKEN_VAL" ]; then
    if [ -t 0 ]; then
      printf "Copy Bearer token to Android clipboard for Pax onboarding? [Y/n] "
      read -r ans || ans="y"
      case "${ans:-y}" in
        y|Y|yes|YES)
          printf '%s' "$TOKEN_VAL" | termux-clipboard-set
          echo "    Bearer token copied to clipboard."
          ;;
      esac
    fi
  fi
fi

echo ""
echo "==> Done! Next steps:"
echo "  1. If this is your first time installing termux-services, restart Termux once so runsvdir starts."
echo "  2. Run: bash $PAX_DIR/termux/doctor.sh"
echo "  3. In Pax on Android, use Manual Setup (Advanced) to enter http://127.0.0.1:8765 and your Bearer token, or migrate to QR onboarding with a workstation bridge."
