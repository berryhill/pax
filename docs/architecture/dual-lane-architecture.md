# Pax Dual-Lane Architecture, Lane 1 Protection Contract & Reconciled Infrastructure Strategy

- **Status:** Accepted & Reconciled (Epic [#79](https://github.com/berryhill/pax/issues/79), Workstream 1 [#81](https://github.com/berryhill/pax/issues/81))
- **Completed Milestones:** [#81](https://github.com/berryhill/pax/issues/81) (`WS1`, PR #92), [#82](https://github.com/berryhill/pax/issues/82) (`WS2`, PR #94), [#83](https://github.com/berryhill/pax/issues/83) (`WS3`, PR #97), [#84](https://github.com/berryhill/pax/issues/84) (`WS4`, PR #95), [#87](https://github.com/berryhill/pax/issues/87) (`WS6`, PR #96)
- **Related Issues:** [#60](https://github.com/berryhill/pax/issues/60), [#63](https://github.com/berryhill/pax/issues/63), [#71](https://github.com/berryhill/pax/issues/71), [#73](https://github.com/berryhill/pax/issues/73), [#76](https://github.com/berryhill/pax/issues/76), [#78](https://github.com/berryhill/pax/issues/78), [#79](https://github.com/berryhill/pax/issues/79)

> **Governing Infrastructure Principle:** Preserve the architectural ambition while minimizing the infrastructure required to validate it. Scale hardware only when demonstrated demand or measured technical requirements justify it.

## 1. Context & Strategic Decision

Pax supports **two independent, concurrently maintained conversational lanes** rather than migrating or replacing its existing production Gemini Live architecture:

1. **Lane 1 — Gemini Direct (Protected Production & Commercial Baseline):**
   - Existing direct Android-to-Gemini Live WebSocket client (`BidiGenerateContent`) paired with one or more lightweight `pax-fleet-bridge` MCP SSE servers.
   - Permanently preserved with **no planned migration or deprecation** and **zero dependency** on Pipecat, Vast.ai, or local GPU infrastructure.
   - Forms the independent foundation for Pax's initial **commercial release** (Gemini Direct + separately tracked limited managed inference / BYOK + optional workstation QR pairing), completely decoupled from experimental Lane 2 work.
2. **Lane 2 — Pipecat Multi-Model (Experimental Architecture Lane, Feature-Flagged):**
   - Linux server-mediated **Pipecat (`pipecat-ai >= 1.17.0`)** media and session plane with WebRTC mobile media transport, interchangeable **primary native speech-to-speech (S2S)** models (local or cloud), **asynchronous specialist delegation**, and **recoverable server-side session state**.
   - Reuses Pax's existing distributed `pax-fleet-bridge` execution infrastructure (MCP tools, Hermes, `agy`, Browser Hub, Ed25519 pairing, durable memory) rather than duplicating it.

### Non-Negotiable Architectural Constraints
- **Primary Native S2S Ownership (Lane 2):** Exactly **one** primary native S2S model owns user-facing speech, audio understanding, turn timing, and conversational continuity per active session. Specialists operate silently behind the interface and never emit user-facing audio directly.
- **No Centralized TTS or Real-Time Voice Conversion in Initial Lane 2:** Voice consistency is maintained within a session by the single primary S2S owner.
- **Model-Agnostic & Configurable Allocation:** Primary S2S providers, specialist models, and GPU device assignments (`GPU 0` / `GPU 1`) are configurable rather than hardcoded. Cloud providers remain interchangeable alternatives for both primary S2S and specialist reasoning.
- **Commercial Launch Independence:** Lane 2 and all experimental local inference stay behind feature flags. Stopping or losing the rented Vast.ai GPU host has **zero impact** on Lane 1.
- **Linux / macOS Server Hosting Only:** Termux-on-Android bridge hosting is officially deprecated ([#78](https://github.com/berryhill/pax/issues/78)).
- **Android Thin Client for Lane 2:** Android handles mic/camera capture, playback, hardware AEC, Bluetooth routing, Meta Ray-Ban glasses stills, UI, discovery/auth, and session controls without needing knowledge of GPU layout or specialist topology.

## 2. Reconciled System & Deployment Topology

All dedicated GPU inference initially runs on a **single rented Vast.ai Linux instance (`2 × NVIDIA RTX 5060 Ti 16 GB`, 32 GB aggregate as two independent 16 GB memory pools — no permanent GPU hardware purchases planned)**. Pipecat media orchestration, session coordination, and local inference runtimes are **colocated on Vast.ai** to minimize audio/video-to-inference latency, while `pax-fleet-bridge`, Hermes, `agy`, browser automation, and durable memory remain distributed across our **existing machines** (e.g., System76 Meerkat / workstations) connected via **Tailscale / Ed25519**.

```mermaid
flowchart TB
    subgraph Android["Pax Android Client (Dual-Lane, Feature-Flagged)"]
        Selector["Lane Selector (Default: Lane 1 · Lane 2 behind Feature Flag)"]
        subgraph L1["Lane 1: Gemini Direct (Protected — Zero Vast.ai Dependency)"]
            L1Sess["DirectConversationService / GeminiLiveSession"]
            L1Mcp["MultiBridgeMcpManager (Direct Ed25519 MCP SSE)"]
        end
        subgraph L2C["Lane 2: Isolated Thin Client (services/pipecat/)"]
            L2RTC["SmallWebRTC Client (Audio + >=1 FPS Video + Glasses Stills)"]
        end
    end

    subgraph Cloud["Cloud Providers (Interchangeable S2S & Specialists)"]
        GemDirect["Gemini Live Cloud (Lane 1 Direct + Lane 2 Reference/Fallback)"]
        CloudSpec["Cloud Reasoning Specialists (Gemini / OpenAI / Anthropic)"]
    end

    subgraph Vast["Rented Vast.ai Linux Instance (2 x RTX 5060 Ti 16 GB — Independent Pools)"]
        subgraph L2Server["Colocated Pipecat Media & Session Plane (pipecat-server/)"]
            Sig["Ed25519 Signaling + Ephemeral TURN (/api/v1/ice-config)"]
            Pipe["Pipecat 1.17 PipelineWorker + SmallWebRTCTransport"]
            Deleg["Async Specialist Delegation Coordinator"]
            State["Lane 2 Session State + Durable Bridge Sync"]
        end
        subgraph GPU0["GPU 0 — 16 GB Independent Pool (Configurable)"]
            S2S["Primary Native S2S Runtime (e.g., MiniCPM-o 4.5 OR Realtime-Venus)"]
        end
        subgraph GPU1["GPU 1 — 16 GB Independent Pool (Configurable)"]
            SpecGPU["Optional Silent Specialist / Bench (e.g., Qwen3 8B / Qwen3-VL 8B)"]
        end
        Cache["Persistent Model Cache (/workspace/hf-cache)"]
    end

    subgraph Existing["Existing Machines (e.g., System76 Meerkat / Workstations)"]
        Bridge["bridge/ — pax-fleet-bridge (FastAPI MCP SSE + Ed25519 + Durable Memory)"]
        Agents["Hermes / agy / Chrome Browser Hub / Web Retrieval / Skills"]
    end

    Selector --> L1Sess
    Selector --> L2RTC
    L1Sess <-->|"Direct WSS (Unchanged)"| GemDirect
    L1Mcp <-->|"Ed25519 MCP SSE (Unchanged)"| Bridge
    L2RTC <-->|"DTLS-SRTP WebRTC (Direct/TURN) + Ed25519 Signaling"| Sig
    Sig <--> Pipe
    Pipe <--> Deleg
    Pipe <--> State
    Pipe <-->|"Loopback (Lowest Latency)"| S2S
    Pipe -.->|"Cloud Fallback / Reference"| GemDirect
    Deleg <-->|"Loopback (Optional)"| SpecGPU
    Deleg <-->|"HTTPS API"| CloudSpec
    Deleg <-->|"Tailscale / Ed25519 MCP SSE"| Bridge
    State <-->|"Tailscale / Ed25519 Durable Sync"| Bridge
    Bridge <--> Agents
    S2S --- Cache
    SpecGPU --- Cache
```

## 3. Infrastructure, Model Feasibility & Cost Matrix

### 3.1 Target GPU Hardware Constraints (`2 × RTX 5060 Ti 16 GB` on Vast.ai)
- **Hardware specs (`[UPSTREAM-VERIFIED]`):** NVIDIA Blackwell `GB206` (`sm_120`), 16 GB GDDR7 per card, 128-bit bus (`448 GB/s`), 4,608 CUDA cores, 144 5th-gen Tensor cores (native FP8/FP4), 180W TDP, PCIe 5.0 (no NVLink).
- **Two independent 16 GB pools:** Do **not** assume aggregate 32 GB VRAM behaves as a unified pool. Each service targets an explicit GPU (`CUDA_VISIBLE_DEVICES=0` or `1`) with explicit VRAM (`--gpu-memory-utilization`) and concurrency caps; cross-GPU stage splitting (`GPU 0` + `GPU 1`) is evaluated only where upstream recipes support it and single-16 GB quantization is insufficient.
- **Blackwell `sm_120` stack requirement:** Requires host driver supporting **CUDA `>= 12.8` (`driver >= 570.x`)**, **PyTorch `>= 2.7` (`cu128`)**, and `sm_120`-compiled `vLLM` / `vLLM-Omni` & quantization kernels. Legacy CUDA `<= 12.6` wheels fail immediately on `sm_120`.

### 3.2 Candidate Model Allocation & 16 GB Pool Feasibility

All local models below are **candidates to validate**, not mandatory dependencies or verified deployments:

| Candidate Model | Target Pool | Requirement Status | Est. VRAM (`vLLM` / `vLLM-Omni`) | Feasibility & Risks on `2 × 16 GB` |
|---|---|---|---|---|
| **Gemini Live** (`gemini-3.1-flash-live-preview` / `3.8-live`) | Cloud API (0 GB) | **Required Reference & Fallback** | `0 GB` local `[VERIFIED]` | Live today (`WS2`/`WS3`/`WS4`); seamless fallback when Vast.ai is stopped. |
| **Cloud Reasoning APIs** + **Hermes / `agy`** | Cloud + Existing Machines | **Required (Delegation Validation)** | `0 GB` local `[VERIFIED]` | Unblocks WS7 asynchronous specialist delegation immediately with zero GPU dependency. |
| **MiniCPM-o 4.5** (9B, Apache 2.0) | **GPU 0 (16 GB)** *(or 2-GPU split)* | **Candidate Local Primary S2S** | **INT4/AWQ: `~11–12 GB`**; BF16: `~19+ GB` `[UPSTREAM-VERIFIED]` | **Strongest single-16 GB fit in INT4/AWQ** (~3.5–4.5 GB headroom for KV cache + Talker/Code2Wav). BF16 requires `minicpmo_4_5_2gpu.yaml` across GPU 0 + GPU 1. Live duplex tool-calling accuracy `[UNRESOLVED]`. |
| **Realtime-Venus Omni** (9B, Apache 2.0) | **GPU 0 (16 GB)** *(or 2-GPU split)* | **Candidate Local Primary S2S** | BF16: `~18–20 GB` weights (`~32–40 GB` operational); **FP8: `~9–10 GB` weights** `[UPSTREAM-VERIFIED / UNRESOLVED]` | **Single-16 GB risk:** BF16 **will NOT fit** on GPU 0 alone. Single-16 GB fit requires verified FP8/INT4 quantization across Thinker + audio/Code2Wav on `sm_120` (`[UNRESOLVED]`); fallback is 2-GPU stage split (GPU 0 Thinker + GPU 1 Talker/Code2Wav, specialists on Cloud/Meerkat). |
| **Qwen3 8B** | **GPU 1 (16 GB)** | **Optional Silent Reasoning Specialist** | INT4: `~8–10 GB`; FP8: `~11–14 GB` `[UPSTREAM-VERIFIED]` | Fits comfortably inside GPU 1's 16 GB pool. |
| **Qwen3-VL 8B** | **GPU 1 (16 GB)** | **Optional Silent Vision Specialist** | INT4/AWQ: `~12–16 GB` total (5–6 GB weights + ViT/KV); FP8: `~16–24 GB` rec.; BF16: `~17–18 GB` weights `[UPSTREAM-VERIFIED]` | INT4/AWQ fits GPU 1 (`16 GB`) with capped `--max-model-len` & `--limit-mm-per-prompt`; BF16 OOMs; FP8 is tight under multi-image bursts (`[UNRESOLVED]`). |
| **Qwen3-Omni 30B-A3B** (MoE) | Separate Bench Only | **Optional (Non-Blocking)** | BF16: `~68–72 GB`; FP8: `~35–40 GB`; INT4: `~22–24 GB` `[UPSTREAM-VERIFIED]` | **Cannot fit in a single 16 GB GPU** (all 30.5B MoE weights must load). Even INT4 spans both GPUs, leaving zero room for a primary S2S model. Strictly optional. |

### 3.3 Infrastructure Tiers & Cost Summary

| Tier | Infrastructure | Compute / API Cost (`[UPSTREAM-VERIFIED]` / `[ESTIMATE]`) | Storage / Networking Notes | Permanent GPU Capex |
|---|---|---|---|---|
| **Tier 1: Minimum Viable & Commercial Baseline** | Existing machines (Meerkat/workstations) + Cloud S2S (Gemini Live) + Cloud specialists | Gemini Live `$3/1M` audio in (`~$0.005/min`), `$12/1M` audio out (`~$0.018/min`) → `~$25–$60/mo` (~1 hr/day active voice) + Cloud specialists `~$5–$30/mo` `[ESTIMATE]` | 50–100 GB local NVMe; zero Vast.ai dependency | **`$0`** |
| **Tier 2: Target Validation & Dev (`Vast.ai 2 × RTX 5060 Ti 16 GB`)** | 1× rented Vast.ai Linux instance (`2 × 16 GB` GPUs, 8–16 vCPUs, 32–64 GB RAM, 100–200 GB NVMe) colocating `pipecat-server/` + inference ↔ Tailscale/Ed25519 ↔ existing bridges | **`~$0.18–$0.40/hr`** (`$0.09–$0.20/GPU-hr` market range):<br>• 20–40 hr benchmark sprint: **`~$6–$16`** compute<br>• Part-time dev (~4 hrs/day, 120 hrs/mo): **`~$22–$48/mo`** compute<br>• Plus cloud specialist/fallback usage: `~$10–$40/mo` `[ESTIMATE]` | **Vast.ai billing caveat:** disk (`~$0.10–$0.15/GB-mo`, e.g., `~$15–$25/mo` for 150 GB) bills continuously while stopped until destroyed. Sync durable session state back to existing machines. | **`$0`** *(no purchases planned)* |
| **Tier 3: Optional Future Scaling (Demand-Gated)** | Larger rented GPUs (L40S 48 GB / A100 80 GB) or HA multi-node deployment | `$0.60–$2.50/GPU-hr` on-demand `[UPSTREAM-VERIFIED]` | Deferred until demonstrated user demand or measured need | Deferred |

### 3.4 Operational Notes for Vast.ai Containers
- **Tailscale TUN vs. Userspace Networking:** Standard Vast.ai Docker containers often restrict `/dev/net/tun` and `CAP_NET_ADMIN`, requiring `tailscaled --tun=userspace-networking` (TCP SOCKS5/HTTP proxy — no kernel UDP `tailscale0`). Control traffic (Vast.ai Pipecat → existing bridges) works cleanly over Tailscale + Ed25519 in either mode; mobile WebRTC UDP media uses either kernel Tailscale (on TUN/VM-capable hosts) or direct DTLS-SRTP UDP + ephemeral Coturn TURN over Vast.ai mapped ports with Ed25519 signaling auth.
- **Independent Service Lifecycles & Graceful Degradation:** Run `pipecat-server/`, `inference-gpu0`, and `inference-gpu1` as independently managed processes with explicit VRAM/concurrency caps so GPU 1 OOM or teardown never interrupts GPU 0 or Pipecat, and stopping the Vast.ai host leaves Lane 1 100% operational.

## 4. Repository & Service Boundaries

| Directory / Package | Lane Ownership | Dependency Policy |
|---|---|---|
| `android/app/.../services/geminidirect/` | **Lane 1 (Protected)** | **Must never import or reference Pipecat or Lane 2.** Direct OkHttp WSS to Gemini Live only. |
| `android/app/.../services/pipecat/` *(shipped WS3 #83)* | **Lane 2 (Isolated)** | Optional thin WebRTC client behind an explicit Lane Selector / feature flag; never required for Lane 1 startup, build, or commercial launch. |
| `bridge/` (`pax-fleet-bridge`) | **Shared Execution Plane (Existing Machines)** | **Must never depend on `pipecat-ai`, WebRTC, or GPU inference libraries.** Remains lightweight FastAPI/uvicorn control, MCP SSE, Ed25519 auth, agent dispatch, browser hub, and durable memory. |
| `pipecat-server/` *(shipped WS2 #82, WS4 #84, WS6 #87, WS3 auth/TURN)* | **Lane 2 Only (Colocated on Vast.ai or Local CPU Fallback)** | Independent Python package (`pyproject.toml`, `uv.lock`) owning Pipecat `>=1.17.0`, WebRTC transport, provider adapters, delegation coordinator, observability, and recoverable session state. |
| `browser-extension/` | **Shared Execution Plane** | Unchanged; connects to `pax-fleet-bridge` `/ws/extension`. |
| `systemd/` | **Deployment Templates** | Independent units for `pax-fleet-bridge`, `hermes-dispatch-pump`, and (WS9) `pax-pipecat-server`. |

## 5. Protected Lane 1 Inventory & Protection Rules

Protected **Lane 1 (`Gemini Direct`)** components:
- `android/app/app/src/main/java/uk/co/mrsheep/halive/services/geminidirect/*`
- Lane 1 session wiring in `LiveSessionService.kt`, `SessionPreparer.kt`, `MultiBridgeMcpManager.kt`, `McpClientManager.kt`, `GeminiConfig.kt`, and `PhoneTranscriptStore.kt`.
- Existing `bridge/src/fleet_bridge/` HTTP/REST/MCP SSE contracts consumed by Lane 1 Android clients.

### Mandatory Protection Rules
1. **No media routing changes:** Lane 1 never routes audio/video through Pipecat.
2. **Zero Vast.ai / Lane 2 dependency:** Lane 1 builds, tests, starts, and operates cleanly when Vast.ai is stopped, destroyed, or unconfigured.
3. **Commercial launch separation:** Managed limited-inference onboarding for commercial users is tracked separately outside Epic #79 and must not unnecessarily alter `services/geminidirect/*`.
4. **Additive Android integration only:** Shared Android shells expose Lane 2 behind a Lane Selector / feature flag defaulting to Lane 1.
5. **Backward-compatible bridge evolution:** Any new `pax-fleet-bridge` endpoint/sync capability remains 100% backward compatible with existing Lane 1 Android clients.

## 6. Reconciled Implementation Sequence

1. **Validate existing Lane 2 Pipecat stack with Gemini Live** (`#82`, `#83`, `#84`, `#87` merged).
2. **Validate asynchronous specialist delegation via cloud APIs + existing Hermes/`agy`** (`#88` / `WS7` — zero GPU prerequisite).
3. **Implement recoverable Lane 2 session state + durable sync to existing bridges** (`#89` / `WS8`).
4. **Build reproducible benchmark harness early** (`#91` / `WS10` Phase A — baseline Gemini Live + cloud costs before renting Vast.ai).
5. **Validate Blackwell `sm_120` stack & Realtime-Venus Omni on rented Vast.ai `2 × RTX 5060 Ti 16 GB`** (`#85` / `WS5a`).
6. **Independently validate MiniCPM-o 4.5 on rented Vast.ai `2 × RTX 5060 Ti 16 GB`** (`#86` / `WS5b`).
7. **Evaluate optional GPU 1 lightweight silent specialists (`Qwen3 8B`, `Qwen3-VL 8B`)** where GPU 0 leaves GPU 1 free.
8. **Finalize Vast.ai colocated deployment manifests, Tailscale networking, health probes & dual-lane/commercial release gates** (`#90` / `WS9` & `#91` / `WS10` Phases B–C).

## 7. Automated Isolation & Regression Gates

Use `scripts/check-lane1-isolation.sh` locally and in CI (template at `docs/architecture/lane1-isolation.workflow.example.yml`):

```bash
# Static isolation checks (zero Pipecat coupling in bridge/ or Android Lane 1)
./scripts/check-lane1-isolation.sh

# Verify a PR diff does not touch protected Lane 1 files
./scripts/check-lane1-isolation.sh --diff-base origin/main

# Run full independent Lane 1 regression suites (bridge + Android)
./scripts/check-lane1-isolation.sh --run-tests
```

Both Lane 1 (`bridge/` + `android/`) and Lane 2 (`pipecat-server/`) must remain independently testable and releasable at every commit on `main`.
