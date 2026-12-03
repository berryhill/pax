#!/usr/bin/env bash
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
REPO_ROOT="$(cd "${SCRIPT_DIR}/.." && pwd)"
SERVER_DIR="${REPO_ROOT}/pipecat-server"
UNIT_DIR="${XDG_CONFIG_HOME:-${HOME}/.config}/systemd/user"
UNIT_PATH="${UNIT_DIR}/pax-pipecat-server.service"
ENABLE_SERVICE=0

for arg in "$@"; do
  case "$arg" in
    --enable)
      ENABLE_SERVICE=1
      ;;
    -h|--help)
      echo "Usage: $0 [--enable]"
      echo "Renders and installs pax-pipecat-server.service into ${UNIT_DIR}."
      echo "Pass --enable to also run systemctl --user enable --now."
      exit 0
      ;;
    *)
      echo "Unknown option: $arg" >&2
      exit 1
      ;;
  esac
done

mkdir -p "$UNIT_DIR"

cat > "$UNIT_PATH" <<EOF
[Unit]
Description=Pax Lane 2 Pipecat Media & Multi-Model Session Server
After=network-online.target

[Service]
Type=simple
WorkingDirectory=${SERVER_DIR}
Environment=PATH=${HOME}/.local/bin:/usr/local/bin:/usr/bin:/bin
ExecStart=${SERVER_DIR}/start.sh
Restart=always
RestartSec=3
TimeoutStopSec=10

[Install]
WantedBy=default.target
EOF

chmod 644 "$UNIT_PATH"
echo "Installed ${UNIT_PATH}"

if command -v systemctl >/dev/null 2>&1; then
  systemctl --user daemon-reload
  if [ "$ENABLE_SERVICE" -eq 1 ]; then
    systemctl --user enable --now pax-pipecat-server.service
    systemctl --user show pax-pipecat-server.service \
      -p ActiveState -p SubState -p UnitFileState -p MainPID
  else
    echo "Run 'systemctl --user enable --now pax-pipecat-server.service' when ready to start it."
  fi
fi
