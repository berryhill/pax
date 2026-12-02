# Pax Dual-Lane Architecture, Lane 1 Protection Contract & Reconciled Infrastructure Strategy

- **Status:** Accepted & Reconciled — Realtime-Venus Omni First (Epic [#79](https://github.com/berryhill/pax/issues/79), Workstream 1 [#81](https://github.com/berryhill/pax/issues/81))
- **Completed Milestones:** [#81](https://github.com/berryhill/pax/issues/81) (`WS1`, PR #92), [#82](https://github.com/berryhill/pax/issues/82) (`WS2`, PR #94), [#83](https://github.com/berryhill/pax/issues/83) (`WS3`, PR #97), [#84](https://github.com/berryhill/pax/issues/84) (`WS4`, PR #95), [#87](https://github.com/berryhill/pax/issues/87) (`WS6`, PR #96), [#88](https://github.com/berryhill/pax/issues/88) (`WS7`, PR #104)
- **Related Issues:** [#60](https://github.com/berryhill/pax/issues/60), [#63](https://github.com/berryhill/pax/issues/63), [#71](https://github.com/berryhill/pax/issues/71), [#73](https://github.com/berryhill/pax/issues/73), [#76](https://github.com/berryhill/pax/issues/76), [#78](https://github.com/berryhill/pax/issues/78), [#79](https://github.com/berryhill/pax/issues/79)

> **Governing Principle:** Preserve the architectural ambition while minimizing the infrastructure required to validate it. Clearly separate **confirmed functionality**, **proposed integrations & engineering targets**, **experimental hardware/model capabilities requiring empirical validation**, and **long-term R&D objectives**.

## 1. Context & Strategic Decision

Pax supports **two independent, concurrently maintained conversational lanes** rather than migrating or replacing its existing production Gemini Live architecture:

1. **Lane 1 — Gemini Direct (Protected Production & Commercial Baseline):**
   - Existing direct Android-to-Gemini Live WebSocket client (`BidiGenerateContent`) paired with distributed `pax-fleet-bridge` MCP SSE servers.
   - Permanently preserved as the default commercial launch experience (Gemini Direct + separately tracked limited managed inference / BYOK + optional QR pairing), completely independent of **Pipecat**, **Realtime-Venus Omni**, **MiniCPM-o 4.5**, **Laya**, **rented GPU infrastructure**, **experimental model routing**, and **experimental voice alignment**.
2. **Lane 2 — Pipecat Multi-Model (Experimental Architecture Lane, Feature-Flagged):**
   - Linux server-mediated **Pipecat (`pipecat-ai >= 1.17.0`)** media and session plane with WebRTC mobile transport, establishing **`Realtime-Venus Omni` as the first native speech-to-speech (S2S) provider** followed by **`MiniCPM-o 4.5`** as the second manually selectable native S2S provider (alongside cloud `Gemini Live`), **explicit pre-session manual primary model selection**, **non-blocking asynchronous delegation directly to existing Pax Bridge / Hermes / `agy` / MCP infrastructure**, **recoverable session state**, and clean seams for future **unified Pax voice identity** and **Laya intelligent routing (Lane 2 only)**.

### Core Architectural Boundary: Conversational Interface, Not a Competing Agent Framework (`[CONFIRMED / VERIFIED]`)

> **Pax is a real-time multimodal conversational interface to our existing intelligence and agent infrastructure.** It is **not** intended to become another OpenClaw, Hermes, or general-purpose autonomous agent framework.

- **Android Remains a Thin Client:** Never introduce an autonomous agent runtime, local agent execution framework, planning engine, or redundant orchestration infrastructure on the phone.
- **Reuse Existing Agent Infrastructure — Never Duplicate Venus's Agent Harness:** Bridge `Realtime-Venus Omni`'s native `<delegate>` / `vllm-omni` `delegate` tool directly into Pax's shipped `SpecialistDelegationCoordinator` (`#88`) and `MultiBridgeExecutionPlane` (`#87`) → existing `pax-fleet-bridge`, Hermes, `agy`, Chrome Browser Hub, and MCP tools. Never recreate `Realtime-Venus-Harness`'s standalone planner or duplicate Hermes/`agy` autonomous execution.
- **Narrow Future Laya Scope (Lane 2 Only):** Future **Laya** responsibilities within Pax remain focused on **lightweight model selection and intelligent delegation** inside Lane 2 — never duplicating Hermes/`agy` planning/execution, never controlling Lane 1 vs. Lane 2 selection, and never becoming a Lane 1 dependency.

### Core Architectural Constraints
- **Model Integration Priority (`[PROPOSED]`):** Prioritize **`Realtime-Venus Omni` first** (`#85`, due to native full-duplex audio-visual perception, semantic interruption, ambient speech awareness, and native `<delegate>` async delegation), followed by **`MiniCPM-o 4.5` second** (`#86`) behind the same shared `vLLM-Omni` duplex adapter and WS4 provider-independent interfaces so Venus never becomes a permanent architectural lock-in.
- **Manual Pre-Session Primary Model Selection (`[PROPOSED]`):** Expose an explicit primary S2S model selector in Android Lane 2 experimental settings (populated from `GET /api/v1/providers`). Exactly **one** primary S2S model is active per session and exclusively owns user-facing audio generation; changing model requires starting a new session; neither local S2S model must be co-loaded with the other. Automatic primary switching and mid-session switching are explicitly deferred.
- **Native Voice Initially (Unified Voice Identity = Long-Term R&D):** Initially each model uses its own native voice (consistent within its active session) with **no mandatory external TTS, voice conversion, or speech fine-tuning**.
- **Linux / macOS Server Hosting Only:** Termux-on-Android bridge hosting is officially deprecated ([#78](https://github.com/berryhill/pax/issues/78)).

### Soft Real-Time Performance Objectives (`[PROPOSED]` — Empirically Unvalidated Targets)

Treat Pax's conversational media and control infrastructure as a **soft real-time distributed system**. These proposed engineering targets apply strictly to **Pax's conversational infrastructure** — NOT Hermes's autonomous reasoning or background task execution — and are **targets requiring empirical validation, not guaranteed model capabilities**:

| Metric | Initial Target `[PROPOSED]` | Stretch Target `[LONG-TERM R&D]` | Scope |
|---|---|---|---|
| **Internal control event propagation** | **P95 ≤ 10 ms** | — | Internal Pipecat/server control-plane event dispatch |
| **Added server orchestration overhead** | **P95 ≤ 20 ms** | — | Server-side Pipecat routing/framing excluding network RTT & inference |
| **User speech onset → assistant silence** | **P95 ≤ 200 ms** | **≤ 100 ms** | Measured separately for immediate local/transport flush vs. model semantic confirmation |
| **End of user turn → audible response** | **P50 ≤ 600 ms**, **P95 ≤ 1,000 ms** | **250–500 ms** | End-to-end WebRTC turnaround, compared head-to-head against Lane 1 Gemini Direct |
| **Continuous visual perception** | **≥ 1 FPS** | — | Sustained WebRTC camera stream + glasses stills without audio stutter |
| **Background agent execution coupling** | **Zero synchronous dependency** | — | Live speech & barge-in never block on Hermes/`agy`/specialist tasks |

## 2. Reconciled System & Deployment Topology (Venus-First Lane 2)

Dedicated GPU inference initially targets a rented **Vast.ai Fast Voice Box (`2 × NVIDIA RTX 5060 Ti 16 GB`, two independent 16 GB VRAM pools — NEVER assumed to be 32 GB unified memory; zero permanent GPU purchases prior to empirical validation)** colocating `pipecat-server/` + isolated `vLLM-Omni` inference, with an optional on-demand **Vast.ai GB10 Big Brain Box (`128 GB unified`)** and **Cloud reasoning APIs** for heavy asynchronous specialists, while existing machines keep `pax-fleet-bridge`, Hermes, `agy`, Browser Hub, and durable memory over Tailscale / Ed25519.

```mermaid
flowchart TB
    subgraph Android["Pax Android Client (Dual-Lane, Thin Client — Zero Local Agent Runtime)"]
        LaneSel["Lane Selector (Default: Lane 1 · Commercial Baseline)"]
        subgraph L1["Lane 1: Gemini Direct (Protected — Independent of Pipecat, Laya, Vast.ai)"]
            L1Sess["DirectConversationService / GeminiLiveSession"]
            L1Mcp["MultiBridgeMcpManager (Direct Ed25519 MCP SSE)"]
        end
        subgraph L2C["Lane 2: Isolated Thin Client (services/pipecat/)"]
            ModelSel["Manual Pre-Session Primary Model Selector (Realtime-Venus Omni / MiniCPM-o 4.5 / Gemini Live)"]
            L2RTC["SmallWebRTC Client (16k/24k Audio + >=1 FPS Video + Glasses Stills)"]
        end
    end

    subgraph Cloud["Cloud Providers (Reference Baseline & Fallback)"]
        GemDirect["Gemini Live Cloud (Lane 1 Direct + Lane 2 Reference/Fallback)"]
        CloudSpec["Cloud Reasoning Specialists (Gemini / OpenAI / Anthropic)"]
    end

    subgraph FastVoiceBox["Rented Vast.ai #1 — Fast Voice Box (x86_64 · 2 x RTX 5060 Ti 16 GB Independent Pools, sm_120)"]
        subgraph L2Server["Colocated Pipecat Media & Control Plane (pipecat-server/)"]
            Sig["Ed25519 Signaling + Ephemeral TURN (/api/v1/ice-config)"]
            Pipe["Pipecat 1.17 PipelineWorker + SmallWebRTCTransport"]
            Adapter["Shared vLLM-Omni Duplex Adapter (/v1/realtime?duplex=1 + playback.ack + delegate bridge)"]
            Router["RoutingPolicy Seam (Deterministic Now · Future Laya Plugin — Lane 2 Only)"]
            Deleg["Async Specialist Delegation Coordinator"]
            State["Recoverable Session State + Real-Time Latency & Routing Telemetry"]
        end
        subgraph GPU0["GPU 0 — 16 GB Independent VRAM Pool (Eval Layout)"]
            G0["Priority 1: Realtime-Venus Omni (Quantized 1-GPU OR 2-GPU Thinker) · Priority 2: MiniCPM-o 4.5"]
        end
        subgraph GPU1["GPU 1 — 16 GB Independent VRAM Pool (Eval Layout)"]
            G1["Venus/MiniCPM 2-GPU Talker+Code2Wav OR Silent Specialist (Qwen3 8B / Qwen3-VL 8B) OR Alt S2S"]
        end
        Cache["Persistent Model Cache (/workspace/hf-cache)"]
    end

    subgraph BigBrainBox["Optional Rented Vast.ai #2 — GB10 Big Brain Box (aarch64 · 128 GB Unified, On-Demand)"]
        GB10Spec["Heavy Async Specialists (Optional Qwen3-Omni 30B-A3B / 70B+ Reasoning)"]
    end

    subgraph Existing["Existing Machines (pax-fleet-bridge + Established Agent Infrastructure)"]
        Bridge["bridge/ — pax-fleet-bridge (FastAPI MCP SSE + Ed25519 + Durable Memory)"]
        Agents["Hermes / agy / Chrome Browser Hub / Web Retrieval / Skills"]
    end

    LaneSel --> L1Sess
    LaneSel --> ModelSel
    ModelSel --> L2RTC
    L1Sess <-->|"Direct WSS (Unchanged)"| GemDirect
    L1Mcp <-->|"Ed25519 MCP SSE (Unchanged)"| Bridge
    L2RTC <-->|"DTLS-SRTP WebRTC (Direct/TURN) + Ed25519 Signaling"| Sig
    Sig <--> Pipe
    Pipe <--> Adapter
    Adapter <-->|"ws://127.0.0.1/v1/realtime?duplex=1"| G0
    G0 -.->|"Optional 2-GPU Stage Split"| G1
    Pipe -.->|"Cloud S2S Fallback / Reference"| GemDirect
    Adapter <-->|"delegate tool / <delegate> → Async Handoff + Result Injection"| Deleg
    Router <--> Deleg
    Pipe <--> State
    Deleg <-->|"Loopback (Optional)"| G1
    Deleg -.->|"Optional On-Demand HTTPS"| GB10Spec
    Deleg <-->|"HTTPS API"| CloudSpec
    Deleg <-->|"Tailscale / Ed25519 MCP SSE"| Bridge
    State <-->|"Tailscale / Ed25519 Durable Sync"| Bridge
    Bridge <--> Agents
    G0 --- Cache
    G1 --- Cache
```

## 3. Verified Upstream Capabilities, GPU Evaluation Layouts & Cost Matrix

### 3.1 Verified Upstream Model Capabilities (`Realtime-Venus Omni` First, `MiniCPM-o 4.5` Second)

| Capability | Realtime-Venus Omni (`inclusionAI/Realtime-Venus`, 9B, Apache 2.0) | MiniCPM-o 4.5 (`openbmb/MiniCPM-o-4_5`, 9B, Apache 2.0) | Status |
|---|---|---|---|
| **Backbone** | `MiniCPM-o 4.5 / Omni-Flow` lineage: `Qwen3-8B` Thinker + `SigLIP2` + `Whisper-Medium` + streaming flow-matching S3 Talker + `Code2Wav` + training-free long-video memory | `Qwen3-8B` Thinker + `SigLIP2` + `Whisper` + `MiniCPMTTS` / CosyVoice2-lineage Talker + `Code2Wav` | `[CONFIRMED / UPSTREAM]` |
| **Full-Duplex & Semantic Interruption** | Shared causal timeline separating backchannels, ambient/other-directed speech, and genuine semantic interruptions/corrections; proactive audio-visual triggers | Native full-duplex (`Omni-Flow`), proactive speech | `[CONFIRMED / UPSTREAM]` — live barge-in latency `[EXPERIMENTAL / VALIDATE]` |
| **Serving (`vLLM-Omni`)** | Native `RealtimeVenusOmniConfig` + `vllm_omni/deploy/realtime_venus_omni.yaml` (1-GPU default), `/v1/realtime?duplex=1` (16k/24k PCM16, `listen_only`, `ack_only`, `playback.ack`), validates sibling root `config.yaml` | `minicpmo_4_5.yaml` (1-GPU), `minicpmo_4_5_2gpu.yaml` (GPU 0 Thinker ~90%, GPU 1 Talker ~55% + Code2Wav ~35%), `minicpmo_4_5_duplex.yaml` | `[CONFIRMED / UPSTREAM]` — Venus 2-GPU YAML & `sm_120` `[EXPERIMENTAL / VALIDATE]` |
| **Async Delegation & Context Injection** | Emits `<delegate>...</delegate>`; `vllm-omni` provides duplex `delegate` tool calling (`session.update` + `conversation.item.create` / tool outputs); native `Realtime-Venus-Harness` uses `DelegateBackend` (Pax reuses Bridge/Hermes instead of Venus's planner) | Qwen3-8B structured tool calling + `session.update` context injection in `vllm-omni` | `[CONFIRMED / UPSTREAM]` protocol — live mid-utterance injection `[EXPERIMENTAL / VALIDATE]` |
| **VRAM & Quantization** | Official weights ship in **BF16 (`~18–20 GB` weights; `24 GB+` recommended unquantized)**; `vllm-omni` supports component-level `quantization_config` on Thinker (FP8/NVFP4/INT4) while keeping encoders/Talker/Code2Wav FP16/BF16 — **no official pre-quantized 16 GB checkpoint** | **INT4/AWQ (`~11–12 GB`)** fits 16 GB; **BF16 (`~19+ GB`)** requires 2-GPU stage split | `[CONFIRMED / UPSTREAM]` — Venus quantization quality & 16 GB fit `[EXPERIMENTAL / VALIDATE]` |

### 3.2 Fast Voice Box (`2 × RTX 5060 Ti 16 GB`) Evaluation Matrix `[EXPERIMENTAL / VALIDATE]`
*(Two independent 16 GB VRAM pools on Blackwell `sm_120`, 448 GB/s each; requires Vast.ai host driver `>= 570.x`, `CUDA >= 12.8`, `PyTorch >= 2.7` `cu128`.)*

| Eval Config | Order | GPU 0 (16 GB Pool) | GPU 1 (16 GB Pool) | Background Intelligence |
|---|---|---|---|---|
| **Config B** | **1st (Venus 1-GPU)** | **Realtime-Venus Omni** (quantized Thinker + FP16/BF16 encoders/Talker/Code2Wav) | Silent specialist (`Qwen3 8B` / `Qwen3-VL 8B`) | GPU 1 + Existing Hermes/`agy`/Bridge + Cloud (+ optional GB10) |
| **Config D (Venus)** | **1st Fallback (Venus 2-GPU)** | **Realtime-Venus Omni — Thinker** (custom 2-GPU YAML; test BF16 vs. FP8) | **Realtime-Venus Omni — Talker + Code2Wav** | Existing Hermes/`agy`/Bridge + Cloud (+ optional GB10) |
| **Config A** | **2nd (MiniCPM 1-GPU)** | **MiniCPM-o 4.5** (INT4/AWQ, ~11–12 GB) | Silent specialist (`Qwen3 8B` / `Qwen3-VL 8B`) | GPU 1 + Existing Hermes/`agy`/Bridge + Cloud (+ optional GB10) |
| **Config D (MiniCPM)** | **2nd Alt (MiniCPM 2-GPU)** | **MiniCPM-o 4.5 — Thinker** (`minicpmo_4_5_2gpu.yaml`) | **MiniCPM-o 4.5 — Talker + Code2Wav** | Existing Hermes/`agy`/Bridge + Cloud (+ optional GB10) |
| **Config C** | **Stretch Only** | **Realtime-Venus Omni** (quantized) | **MiniCPM-o 4.5** (quantized) *(1 active speaker/session)* | Existing Hermes/`agy`/Bridge + Cloud (+ optional GB10) |

### 3.3 Infrastructure & Estimated Cost Summary (`$0` Permanent GPU Capex Planned)

| Component | Hardware / Stack | Estimated Cost | Operational Notes |
|---|---|---|---|
| **Commercial Baseline & Pre-GPU Validation** | Existing machines + Cloud APIs | Gemini Live `~$25–$60/mo` (~1 hr/day voice) + Cloud specialists `~$5–$30/mo` | `$0` GPU capex; zero Vast.ai dependency |
| **Vast.ai #1 — Fast Voice Box** | `x86_64`, `2 × RTX 5060 Ti 16 GB` (`sm_120`), 8–16 vCPUs, 32–64 GB RAM, 100–200 GB NVMe | **`~$0.18–$0.40/hr`** + disk `~$0.10–$0.15/GB-mo` | **Destroy (not just stop)** when idle; keep `vllm-omni` container/venv isolated from `pipecat-server/` |
| **Vast.ai #2 — Optional GB10 Big Brain Box** | `aarch64`, `1 × GB10` (`sm_121`, **128 GB unified**, `273 GB/s`), `CUDA 13+` | **`~$0.27–$0.38/hr`** on Vast.ai | On-demand heavy async specialists; fluctuating supply — always maintain Cloud fallback |

## 4. Repository & Service Boundaries

| Directory / Package | Lane Ownership | Dependency Policy |
|---|---|---|
| `android/app/.../services/geminidirect/` | **Lane 1 (Protected)** | **Must never import or reference Pipecat, Realtime-Venus, MiniCPM-o, Laya, or Lane 2.** Direct OkHttp WSS to Gemini Live only. |
| `android/app/.../services/pipecat/` *(WS3 #83)* | **Lane 2 (Isolated)** | Thin WebRTC client behind Lane Selector / feature flag + manual pre-session primary model selector; zero phone-side agent runtime. |
| `bridge/` (`pax-fleet-bridge`) | **Shared Execution Plane (Existing Machines)** | **Must never depend on `pipecat-ai`, WebRTC, Laya, or GPU inference libraries.** |
| `pipecat-server/` *(WS2, WS4, WS6, WS7, WS8, WS10)* | **Lane 2 Only** | Independent Python 3.12 package owning Pipecat `>=1.17.0`, WebRTC transport, shared `vLLM-Omni` duplex adapter, delegation + `RoutingPolicy` seam, recoverable state, probes, and benchmarks. |
| `deploy/lane2/` & `systemd/` | **Deployment Templates** | Parameterized Vast.ai Fast Voice Box (Configs A–D), optional GB10, and owned-host systemd units. |

## 5. Protected Lane 1 Inventory & Protection Rules

Protected **Lane 1 (`Gemini Direct`)** components:
- `android/app/app/src/main/java/uk/co/mrsheep/halive/services/geminidirect/*`
- Lane 1 session wiring in `LiveSessionService.kt`, `SessionPreparer.kt`, `MultiBridgeMcpManager.kt`, `McpClientManager.kt`, `GeminiConfig.kt`, and `PhoneTranscriptStore.kt`.
- Existing `bridge/src/fleet_bridge/` HTTP/REST/MCP SSE contracts consumed by Lane 1 Android clients.

### Mandatory Protection Rules
1. Lane 1 never routes audio/video through Pipecat.
2. Lane 1 remains **100% independent** of Pipecat, Realtime-Venus Omni, MiniCPM-o 4.5, **Laya**, rented GPU infrastructure, experimental model routing, and experimental voice alignment.
3. Commercial launch (Lane 1 + separately tracked limited managed inference / BYOK + QR pairing) remains independently testable and releasable with Lane 2 feature-flagged off.
4. Any `pax-fleet-bridge` sync/integration remains 100% backward compatible with existing Lane 1 Android clients.

## 6. Reordered Implementation Sequence (Realtime-Venus Omni First)

1. Deploy and benchmark **`Realtime-Venus Omni`** independently on Vast.ai `2 × RTX 5060 Ti 16 GB` (`#85` Phase 1).
2. Integrate **`Realtime-Venus Omni`** into `pipecat-server/` via a shared `vLLM-Omni` duplex adapter (`#85` Phase 2).
3. Connect the experimental Pax Android thin client through WebRTC with a manual pre-session primary model selector (`#83` + `#85`).
4. Wire Venus native delegation directly into existing Pax Bridge / Hermes / `agy` (`#87`, `#88`) + recoverable session state (`#89`).
5. Benchmark the complete full-duplex conversational control flow against soft real-time targets (`#91`).
6. Compare performance and conversational quality head-to-head against unmodified Lane 1 **`Gemini Direct`** (`#91`).
7. Integrate **`MiniCPM-o 4.5`** as the second manually selectable native S2S provider (`#86`) and run 3-way comparisons, alongside reproducible deployment manifests & health probes (`#90`).

*(Future non-blocking R&D: unified Pax voice identity, Lane-2-only Laya intelligent routing, and Laya/speech fine-tuning.)*

## 7. Automated Isolation & Regression Gates

```bash
./scripts/check-lane1-isolation.sh
./scripts/check-lane1-isolation.sh --diff-base origin/main
./scripts/check-lane1-isolation.sh --run-tests
```

Both Lane 1 (`bridge/` + `android/`) and Lane 2 (`pipecat-server/`) must remain independently testable and releasable at every commit on `main`.
