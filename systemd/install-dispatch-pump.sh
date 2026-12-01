#!/usr/bin/env bash
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
REPO_ROOT="$(cd "${SCRIPT_DIR}/.." && pwd)"
BRIDGE_DIR="${REPO_ROOT}/bridge"
UNIT_DIR="${XDG_CONFIG_HOME:-${HOME}/.config}/systemd/user"
UNIT_PATH="${UNIT_DIR}/hermes-dispatch-pump.service"
ENABLE_SERVICE=0

for arg in "$@"; do
  case "$arg" in
    --enable)
      ENABLE_SERVICE=1
      ;;
    -h|--help)
      echo "Usage: $0 [--enable]"
      echo "Renders and installs hermes-dispatch-pump.service into ${UNIT_DIR}."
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

if [ ! -f "${BRIDGE_DIR}/hermes-dispatch-pump.yaml" ] && [ -f "${BRIDGE_DIR}/hermes-dispatch-pump.example.yaml" ]; then
  cp "${BRIDGE_DIR}/hermes-dispatch-pump.example.yaml" "${BRIDGE_DIR}/hermes-dispatch-pump.yaml"
  echo "Initialized ${BRIDGE_DIR}/hermes-dispatch-pump.yaml from example."
fi

"${BRIDGE_DIR}/dispatch-pump.sh" --print-systemd > "$UNIT_PATH"
chmod 644 "$UNIT_PATH"
echo "Installed ${UNIT_PATH}"

if command -v systemctl >/dev/null 2>&1; then
  systemctl --user daemon-reload
  if [ "$ENABLE_SERVICE" -eq 1 ]; then
    systemctl --user enable --now hermes-dispatch-pump.service
    systemctl --user show hermes-dispatch-pump.service \
      -p ActiveState -p SubState -p UnitFileState -p MainPID
  else
    echo "Run 'systemctl --user enable --now hermes-dispatch-pump.service' when ready to start it."
  fi
fi
