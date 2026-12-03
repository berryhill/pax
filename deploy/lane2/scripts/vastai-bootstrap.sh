#!/usr/bin/env bash
# Preflight & bootstrap script for Pax Lane 2 on a rented Vast.ai Fast Voice Box (2x RTX 5060 Ti 16 GB, sm_120).
set -euo pipefail

HF_CACHE_DIR="${HF_CACHE_DIR:-/workspace/hf-cache}"
PAX_STATE_DIR="${PAX_STATE_DIR:-/workspace/pax-state}"
VENUS_DIR="${VENUS_MODEL_DIR:-/workspace/models/Realtime-Venus}"

echo "=== [Pax Lane 2] Vast.ai Fast Voice Box Preflight ==="
mkdir -p "$HF_CACHE_DIR" "$PAX_STATE_DIR" "$VENUS_DIR"
chmod 700 "$PAX_STATE_DIR"

if command -v nvidia-smi >/dev/null 2>&1; then
  echo "--- GPU Inventory (remember: 2x 16 GB are INDEPENDENT pools, NOT 32 GB unified) ---"
  nvidia-smi --query-gpu=index,name,driver_version,memory.total,memory.free --format=csv
  DRIVER_MAJOR="$(nvidia-smi --query-gpu=driver_version --format=csv,noheader | head -1 | cut -d. -f1)"
  if [ -n "$DRIVER_MAJOR" ] && [ "$DRIVER_MAJOR" -lt 570 ] 2>/dev/null; then
    echo "[WARNING] Driver ${DRIVER_MAJOR}.x detected; Blackwell sm_120 (RTX 5060 Ti) requires driver >= 570.x / CUDA >= 12.8." >&2
  fi
else
  echo "[INFO] nvidia-smi not found — CPU/cloud-only fallback mode."
fi

echo "--- Tailscale Networking Check ---"
if [ -c /dev/net/tun ]; then
  echo "Kernel /dev/net/tun available (native Tailscale kernel networking supported)."
else
  echo "Kernel /dev/net/tun NOT present (common on Vast.ai containers)."
  echo "Use: tailscaled --tun=userspace-networking --socks5-server=localhost:1055 --outbound-http-proxy-listen=localhost:1055"
  echo "Route TCP bridge MCP/memory traffic via Tailscale userspace proxy and mobile WebRTC UDP via direct DTLS-SRTP + ephemeral Coturn TURN."
fi

if [ "${DOWNLOAD_VENUS:-0}" = "1" ]; then
  echo "--- Downloading Realtime-Venus-Omni (preserving sibling root config.yaml required by vLLM-Omni) ---"
  export HF_HOME="$HF_CACHE_DIR"
  export HF_HUB_ENABLE_HF_TRANSFER=1
  python3 -m pip install -q 'huggingface_hub>=0.34' 'PyYAML>=6.0' hf_transfer
  hf download inclusionAI/Realtime-Venus download_models.py --local-dir "$VENUS_DIR"
  python3 "$VENUS_DIR/download_models.py" --model omni --local-dir "$VENUS_DIR"
  if [ ! -f "$VENUS_DIR/config.yaml" ]; then
    echo "[WARNING] Root $VENUS_DIR/config.yaml missing — vLLM-Omni validates it at startup." >&2
  fi
fi

echo "=== Preflight complete. Launch with: ==="
echo "  docker compose -f deploy/lane2/docker-compose.fast-voice-box.yml --profile config-b-venus-1gpu up -d"
echo "  (or --profile config-d-venus-2gpu for 2-GPU stage split)"
