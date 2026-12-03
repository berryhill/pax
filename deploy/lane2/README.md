# Pax Lane 2 — Vast.ai Fast Voice Box & Optional GB10 Deployment Runbook (WS9 / #90)

Reproducible evaluation profiles and operational scripts for Lane 2 (`Pipecat Multi-Model`), prioritizing **`Realtime-Venus Omni` first**, followed by **`MiniCPM-o 4.5`**.

- **Zero Lane 1 impact:** Stopping or destroying rented Vast.ai instances never affects Lane 1 (`Gemini Direct`) or existing `pax-fleet-bridge` / Hermes / `agy` infrastructure.
- **No permanent GPU capex assumed:** Validate VRAM, quantization, and soft real-time targets empirically on rented Vast.ai hardware (`~$0.18–$0.40/hr`) before any hardware purchase.
- **2 × RTX 5060 Ti 16 GB ≠ 32 GB unified memory:** Treat GPU 0 and GPU 1 as two strictly independent 16 GB VRAM pools (`sm_120`, requires host driver `>= 570.x`, `CUDA >= 12.8`, `PyTorch >= 2.7` `cu128`).

## Evaluation Profiles (`docker-compose.fast-voice-box.yml`)

| Profile | Priority | GPU 0 (16 GB Pool) | GPU 1 (16 GB Pool) |
|---|---|---|---|
| `config-b-venus-1gpu` | **1st (Venus 1-GPU)** | `Realtime-Venus Omni` (quantized) | Silent specialist (`Qwen3 8B` / `Qwen3-VL 8B`) |
| `config-d-venus-2gpu` | **1st Fallback (Venus 2-GPU)** | `Realtime-Venus Omni` Thinker | `Realtime-Venus Omni` Talker + Code2Wav |
| `config-a-minicpm-1gpu` | **2nd (MiniCPM 1-GPU)** | `MiniCPM-o 4.5` (INT4/AWQ) | Silent specialist (`Qwen3 8B` / `Qwen3-VL 8B`) |
| `config-d-minicpm-2gpu` | **2nd Alt (MiniCPM 2-GPU)** | `MiniCPM-o 4.5` Thinker | `MiniCPM-o 4.5` Talker + Code2Wav |
| `config-c-dual-s2s` | **Stretch Only** | `Realtime-Venus Omni` (quantized) | `MiniCPM-o 4.5` (quantized) — 1 active speaker/session |

## Quick Workflow (Exps 0–5)

1. **Exp 0 (Zero GPU spend — local baseline):**
   ```bash
   cd pipecat-server && uv run pax-pipecat-bench --mode local-sim --provider realtime_venus --turns 10
   ```
2. **Preflight & download checkpoints on Vast.ai (preserving Venus root `config.yaml`):**
   ```bash
   DOWNLOAD_VENUS=1 ./deploy/lane2/scripts/vastai-bootstrap.sh
   ```
3. **Launch Venus Config B (or fallback Config D):**
   ```bash
   docker compose -f deploy/lane2/docker-compose.fast-voice-box.yml --profile config-b-venus-1gpu up -d
   ```
4. **Verify deep readiness & per-GPU topology (never crashes active sessions):**
   ```bash
   curl -s http://127.0.0.1:8766/health/ready | jq .
   curl -s http://127.0.0.1:8766/api/v1/topology | jq .
   ```
5. **Flush durable turns to `pax-fleet-bridge` & teardown:**
   ```bash
   ./deploy/lane2/scripts/vastai-teardown.sh
   # Then DESTROY (not just stop) the Vast.ai instance to halt disk billing.
   ```

## Tailscale Networking on Vast.ai
- If `/dev/net/tun` is present, join Tailscale normally to reach your existing `pax-fleet-bridge` over Ed25519 MCP SSE and `/api/v1/context/turns`.
- If `/dev/net/tun` is absent (common in unprivileged Vast.ai containers), run `tailscaled --tun=userspace-networking --outbound-http-proxy-listen=localhost:1055` for TCP bridge MCP/memory traffic while keeping mobile WebRTC UDP on direct DTLS-SRTP + ephemeral Coturn TURN (`/api/v1/ice-config`).

## Owned Linux Host (CPU / Cloud Fallback)
Install the standalone user systemd service (`systemd/pax-pipecat-server.service`):
```bash
./systemd/install-pipecat-server.sh --enable
```
