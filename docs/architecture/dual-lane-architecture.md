# Pax Dual-Lane Architecture, Lane 1 Protection Contract & Reconciled Infrastructure Strategy

- **Status:** Accepted & Reconciled (Epic [#79](https://github.com/berryhill/pax/issues/79), Workstream 1 [#81](https://github.com/berryhill/pax/issues/81))
- **Completed Milestones:** [#81](https://github.com/berryhill/pax/issues/81) (`WS1`, PR #92), [#82](https://github.com/berryhill/pax/issues/82) (`WS2`, PR #94), [#83](https://github.com/berryhill/pax/issues/83) (`WS3`, PR #97), [#84](https://github.com/berryhill/pax/issues/84) (`WS4`, PR #95), [#87](https://github.com/berryhill/pax/issues/87) (`WS6`, PR #96)
- **Related Issues:** [#60](https://github.com/berryhill/pax/issues/60), [#63](https://github.com/berryhill/pax/issues/63), [#71](https://github.com/berryhill/pax/issues/71), [#73](https://github.com/berryhill/pax/issues/73), [#76](https://github.com/berryhill/pax/issues/76), [#78](https://github.com/berryhill/pax/issues/78), [#79](https://github.com/berryhill/pax/issues/79)

> **Governing Principle:** Preserve the architectural ambition while minimizing the infrastructure required to validate it. Clearly separate **immediate implementation requirements**, **experimental capabilities requiring validation**, and **long-term R&D objectives**.

## 1. Context & Strategic Decision

Pax supports **two independent, concurrently maintained conversational lanes** rather than migrating or replacing its existing production Gemini Live architecture:

1. **Lane 1 — Gemini Direct (Protected Production & Commercial Baseline):**
   - Existing direct Android-to-Gemini Live WebSocket client (`BidiGenerateContent`) paired with distributed `pax-fleet-bridge` MCP SSE servers.
   - Permanently preserved as the default commercial launch experience (Gemini Direct + separately tracked limited managed inference / BYOK + optional QR pairing), completely independent of **Pipecat**, **MiniCPM-o 4.5**, **Realtime-Venus Omni**, **Laya**, **rented GPU infrastructure**, **experimental model routing**, and **experimental voice alignment**.
2. **Lane 2 — Pipecat Multi-Model (Experimental Architecture Lane, Feature-Flagged):**
   - Linux server-mediated **Pipecat (`pipecat-ai >= 1.17.0`)** media and session plane with WebRTC mobile transport, **dual native S2S provider integration (`MiniCPM-o 4.5` AND `Realtime-Venus Omni`, plus cloud `Gemini Live`)** selectable via an **explicit pre-session manual model selector**, **asynchronous specialist delegation**, **recoverable session state**, and clean seams for future **Laya intelligent orchestration (Lane 2 only)** and **unified Pax voice identity**.

### Core Architectural Boundary: Conversational Interface, Not a Competing Agent Framework (`[IMMEDIATE]`)

> **Pax is a real-time multimodal conversational interface to our existing intelligence and agent infrastructure.** It is **not** intended to become another OpenClaw, Hermes, or general-purpose autonomous agent framework.

- **Android Remains a Thin Client:** Never introduce an autonomous agent runtime, local agent execution framework, planning engine, or redundant orchestration infrastructure on the phone.
- **Lane 2 Focus:** Low-latency full-duplex audio/visual interaction, native S2S integration, manual pre-session model selection, interruption handling and conversational continuity, asynchronous delegation to existing backend intelligence and agent infrastructure, and natural integration of background results into the active conversation.
- **10 ms Control-Plane Latency Scope:** The proposed **`10 ms` control-plane latency objective** applies strictly to **Pax's internal real-time event propagation and conversational orchestration**, not Hermes task execution or deep specialist reasoning.
- **Narrow Future Laya Scope (Lane 2 Only):** Future **Laya** responsibilities within Pax remain focused on **lightweight model selection and intelligent delegation** — never duplicating autonomous planning/execution already provided by **Hermes** and **`agy`**, never controlling Lane 1 vs. Lane 2 selection, and never becoming a Lane 1 dependency.
- **Reuse, Never Duplicate:** Reuse existing `pax-fleet-bridge`, Hermes, `agy`, Chrome Browser Hub, and MCP tooling; do not build a competing agent framework.

### Core Architectural Constraints (`[IMMEDIATE]`)
- **Dual Native S2S Evaluation Target:** Explicitly integrate **both** `MiniCPM-o 4.5` and `Realtime-Venus Omni` independently behind shared WS4 provider interfaces so both can be benchmarked under comparable conditions (neither is chosen over the other yet, and neither must be co-loaded with the other).
- **Manual Pre-Session Primary Model Selection:** Expose an explicit primary S2S model selector in Android Lane 2 experimental settings (populated from `GET /api/v1/providers`). Exactly **one** primary S2S model is active per session and exclusively owns user-facing audio generation; changing model requires starting a new session. Automatic primary switching and mid-session switching are explicitly deferred.
- **Native Voice Initially (Unified Voice Identity = Long-Term R&D):** Do **not** assume `MiniCPM-o 4.5` and `Realtime-Venus Omni` produce identical voices by default. Initially each model uses its own native voice (consistent within its active session) with **no mandatory external TTS, voice conversion, or speech fine-tuning**.
- **Future Laya Seam (Lane 2 Only):** Keep provider resolution, specialist delegation, and structured performance/routing telemetry behind a deterministic `RoutingPolicy` seam so **Laya** can later plug in for **lightweight model selection and intelligent delegation** (never duplicating Hermes/`agy` planning/execution, never controlling Lane 1 vs. Lane 2 selection, and never becoming a Lane 1 dependency).
- **Linux / macOS Server Hosting Only:** Termux-on-Android bridge hosting is officially deprecated ([#78](https://github.com/berryhill/pax/issues/78)).
- **Android Thin Client for Lane 2:** Android handles mic/camera capture, playback, hardware AEC, Bluetooth routing, Meta Ray-Ban glasses stills, UI, discovery/auth, and session controls without needing knowledge of backend GPU layout or specialist topology.

## 2. Reconciled System & Deployment Topology

Dedicated GPU inference initially targets a rented **Vast.ai Fast Voice Box (`2 × NVIDIA RTX 5060 Ti 16 GB`, 32 GB aggregate as two independent 16 GB VRAM pools — no permanent GPU purchases planned)** colocating `pipecat-server/` + local S2S inference, with an optional on-demand **Vast.ai GB10 Big Brain Box (`128 GB unified`)** and **Cloud reasoning APIs** for heavy asynchronous specialists, while existing machines keep `pax-fleet-bridge`, Hermes, `agy`, Browser Hub, and durable memory over Tailscale / Ed25519.

```mermaid
flowchart TB
    subgraph Android["Pax Android Client (Dual-Lane, Feature-Flagged)"]
        LaneSel["Lane Selector (Default: Lane 1 · Commercial Baseline)"]
        subgraph L1["Lane 1: Gemini Direct (Protected — Independent of Pipecat, Laya, Vast.ai)"]
            L1Sess["DirectConversationService / GeminiLiveSession"]
            L1Mcp["MultiBridgeMcpManager (Direct Ed25519 MCP SSE)"]
        end
        subgraph L2C["Lane 2: Isolated Thin Client (services/pipecat/)"]
            ModelSel["Manual Pre-Session Primary Model Selector (Gemini / MiniCPM-o 4.5 / Realtime-Venus)"]
            L2RTC["SmallWebRTC Client (Audio + >=1 FPS Video + Glasses Stills)"]
        end
    end

    subgraph Cloud["Cloud Providers (Interchangeable S2S & Reasoning)"]
        GemDirect["Gemini Live Cloud (Lane 1 Direct + Lane 2 Reference/Fallback)"]
        CloudSpec["Cloud Reasoning Specialists (Gemini / OpenAI / Anthropic)"]
    end

    subgraph FastVoiceBox["Rented Vast.ai #1 — Fast Voice Box (x86_64 · 2 x RTX 5060 Ti 16 GB Independent Pools)"]
        subgraph L2Server["Colocated Pipecat Media & Session Plane (pipecat-server/)"]
            Sig["Ed25519 Signaling + Ephemeral TURN (/api/v1/ice-config)"]
            Pipe["Pipecat 1.17 PipelineWorker + SmallWebRTCTransport"]
            Router["RoutingPolicy Seam (Deterministic Config Now · Future Laya Plugin — Lane 2 Only)"]
            Deleg["Async Specialist Delegation Coordinator"]
            State["Recoverable Session State + Routing/Benchmark Telemetry"]
        end
        subgraph GPU0["GPU 0 — 16 GB Pool (Configurable Eval Layout)"]
            G0["Primary Native S2S (MiniCPM-o 4.5 OR Realtime-Venus Omni)"]
        end
        subgraph GPU1["GPU 1 — 16 GB Pool (Configurable Eval Layout)"]
            G1["Silent Specialist (Qwen3 8B / Qwen3-VL 8B) OR Alt S2S OR 2-GPU Stage Split"]
        end
        Cache["Persistent Model Cache (/workspace/hf-cache)"]
    end

    subgraph BigBrainBox["Optional Rented Vast.ai #2 — GB10 Big Brain Box (aarch64 · 128 GB Unified, On-Demand)"]
        GB10Spec["Heavy Async Specialists (Optional Qwen3-Omni 30B-A3B / 70B+ Reasoning)"]
    end

    subgraph Existing["Existing Machines (e.g., System76 Meerkat / Workstations)"]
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
    Pipe <--> Router
    Router <--> G0
    Router -.->|"Cloud S2S Fallback / Reference"| GemDirect
    Pipe <--> Deleg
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

### 3.1 Verified Upstream Model Capabilities (`MiniCPM-o 4.5` vs. `Realtime-Venus Omni`)
*(Verified against upstream model cards and `vllm-omni` recipes; unverified runtime properties explicitly marked `[UNRESOLVED]`.)*

| Capability | MiniCPM-o 4.5 (`openbmb/MiniCPM-o-4_5`, 9B, Apache 2.0) | Realtime-Venus Omni (`inclusionAI/Realtime-Venus`, 9B, Apache 2.0) | Status |
|---|---|---|---|
| **Backbone** | `Qwen3-8B` Thinker + `SigLIP2` + Whisper + `MiniCPMTTS`/CosyVoice2-lineage Talker + `Code2Wav` | Built on `MiniCPM-o 4.5` / `Omni-Flow` (`Qwen3-8B` + `SigLIP2` + S3 speech tokens + flow-matching decoder) | `[UPSTREAM-VERIFIED]` |
| **Full-Duplex** | Native full-duplex (`Omni-Flow`), `/v1/realtime?duplex=1` via `vllm-omni` | Native full-duplex 1s causal timeline, dual-loop semantic interrupt vs. backchannel, `/v1/realtime?duplex=1` | `[UPSTREAM-VERIFIED]` (live stability `[UNRESOLVED]`) |
| **Reference-Audio Voice Conditioning** | Documented via `audio_params.voice_cloning.reference_audio_path` | Zero-shot conditioning via S3 + flow-matching decoder | `[UPSTREAM-VERIFIED]` at model level; **cross-model similarity & live `vllm-omni` WS reliability `[UNRESOLVED]`** |
| **Mid-Session Context Injection & Tools** | Structured tool calling in Qwen3-8B text backbone; `session.update` documented in `vllm-omni` | Inline async `<delegate>` (`Realtime-Venus-Harness`) + dual-loop mid-dialogue context injection | `[UPSTREAM-VERIFIED]` conceptually; **live duplex tool accuracy & Pipecat mapping `[UNRESOLVED]`** |
| **VRAM & Quantization** | **INT4/AWQ: `~11–12 GB`** (fits 16 GB); **BF16: `~19+ GB`** (exceeds single 16 GB) | **BF16: `~18–20 GB` weights** (`~32–40 GB` operational); **FP8: `~9–10 GB` weights** | `[UPSTREAM-VERIFIED]` (Venus single-16 GB fit `[UNRESOLVED]`) |
| **2-GPU Partitioning** | `minicpmo_4_5_2gpu.yaml`: GPU 0 Thinker (~90%), GPU 1 Talker (~55%) + Code2Wav (~35%) | Supports `vllm-omni` multi-GPU stage/pipeline YAML configs | `[UPSTREAM-VERIFIED]` (16 GB BF16 Thinker fit `[UNRESOLVED]`) |

### 3.2 Fast Voice Box (`2 × RTX 5060 Ti 16 GB`) Evaluation Configurations
*(Evaluation configurations — **NOT** guaranteed hardware compatibility claims. Requires Vast.ai host driver `>= 570.x`, `CUDA >= 12.8`, `PyTorch >= 2.7` for Blackwell `sm_120`, 448 GB/s per card, two independent 16 GB pools.)*

| Eval Config | GPU 0 (16 GB Pool) | GPU 1 (16 GB Pool) | Background Intelligence | Feasibility Note |
|---|---|---|---|---|
| **Config A** | **MiniCPM-o 4.5** (INT4/AWQ, ~11–12 GB) | Silent specialist (`Qwen3 8B` FP8/INT4 or `Qwen3-VL 8B` INT4) | GPU 1 + Cloud APIs + Hermes/`agy` (+ optional GB10) | Strongest single-16 GB probability `[UPSTREAM-VERIFIED]` |
| **Config B** | **Realtime-Venus Omni** (FP8/INT4 quantized) | Silent specialist (`Qwen3 8B` / `Qwen3-VL 8B`) | GPU 1 + Cloud APIs + Hermes/`agy` (+ optional GB10) | Requires verifying `vllm-omni` FP8/INT4 + Code2Wav fit in 16 GB on `sm_120` `[UNRESOLVED]` |
| **Config C** | **MiniCPM-o 4.5** (quantized) | **Realtime-Venus Omni** (quantized) *(both loaded for instant A/B session switching — still 1 speaker/session)* | Cloud APIs + Hermes/`agy` (+ optional GB10) | Stretch evaluation only if both fit cleanly inside 16 GB each `[UNRESOLVED]` |
| **Config D** | **Single Primary S2S — Thinker** | **Same Primary S2S — Talker + Code2Wav** | Cloud APIs + Hermes/`agy` (+ optional GB10) | 2-GPU stage-split fallback when higher precision outweighs local GPU 1 specialist `[UPSTREAM-VERIFIED]` |

### 3.3 Infrastructure & Estimated Cost Summary (`$0` Permanent GPU Capex Planned)

| Component | Hardware / Stack | Estimated Cost (`[UPSTREAM-VERIFIED]` / `[ESTIMATE]`) | Operational Notes |
|---|---|---|---|
| **Commercial Baseline & Pre-GPU Validation** | Existing machines + Cloud APIs | Gemini Live `$3/1M` audio in (`~$0.005/min`), `$12/1M` audio out (`~$0.018/min`) → `~$25–$60/mo` (~1 hr/day voice) + Cloud specialists `~$5–$30/mo` `[ESTIMATE]` | `$0` GPU capex; zero Vast.ai dependency |
| **Vast.ai #1 — Fast Voice Box** | `x86_64`, `2 × RTX 5060 Ti 16 GB` (`sm_120`), 8–16 vCPUs, 32–64 GB RAM, 100–200 GB NVMe | **`~$0.18–$0.40/hr`** + disk `~$0.10–$0.15/GB-mo` (`~$15–$25/mo` for 150 GB) `[UPSTREAM-VERIFIED]` | **Destroy (not just stop)** when idle; Tailscale containers often require `--tun=userspace-networking` (TCP proxy for bridges; direct DTLS-SRTP + ephemeral TURN for WebRTC UDP) |
| **Vast.ai #2 — Optional GB10 Big Brain Box** | `aarch64`, `1 × GB10` (`sm_121`, **128 GB unified**, `273 GB/s`), `CUDA 13+` | **`~$0.27–$0.38/hr`** on Vast.ai `[UPSTREAM-VERIFIED]` | On-demand heavy async specialists (`Qwen3-Omni 30B-A3B` / 70B+); fluctuating supply — always maintain Cloud fallback |

## 4. Repository & Service Boundaries

| Directory / Package | Lane Ownership | Dependency Policy |
|---|---|---|
| `android/app/.../services/geminidirect/` | **Lane 1 (Protected)** | **Must never import or reference Pipecat, MiniCPM-o, Realtime-Venus, Laya, or Lane 2.** Direct OkHttp WSS to Gemini Live only. |
| `android/app/.../services/pipecat/` *(shipped WS3 #83)* | **Lane 2 (Isolated)** | Optional thin WebRTC client behind Lane Selector / feature flag + manual pre-session primary model selector; never required for Lane 1. |
| `bridge/` (`pax-fleet-bridge`) | **Shared Execution Plane (Existing Machines)** | **Must never depend on `pipecat-ai`, WebRTC, Laya, or GPU inference libraries.** |
| `pipecat-server/` *(shipped WS2 #82, WS4 #84, WS6 #87, WS3 auth/TURN)* | **Lane 2 Only** | Independent Python package owning Pipecat `>=1.17.0`, WebRTC transport, dual native S2S providers, delegation + `RoutingPolicy` seam, telemetry, and recoverable session state. |
| `browser-extension/` | **Shared Execution Plane** | Unchanged; connects to `pax-fleet-bridge` `/ws/extension`. |
| `systemd/` | **Deployment Templates** | Independent units for `pax-fleet-bridge`, `hermes-dispatch-pump`, and (WS9) `pax-pipecat-server`. |

## 5. Protected Lane 1 Inventory & Protection Rules

Protected **Lane 1 (`Gemini Direct`)** components:
- `android/app/app/src/main/java/uk/co/mrsheep/halive/services/geminidirect/*`
- Lane 1 session wiring in `LiveSessionService.kt`, `SessionPreparer.kt`, `MultiBridgeMcpManager.kt`, `McpClientManager.kt`, `GeminiConfig.kt`, and `PhoneTranscriptStore.kt`.
- Existing `bridge/src/fleet_bridge/` HTTP/REST/MCP SSE contracts consumed by Lane 1 Android clients.

### Mandatory Protection Rules
1. Lane 1 never routes audio/video through Pipecat.
2. Lane 1 remains **100% independent** of Pipecat, MiniCPM-o, Realtime-Venus Omni, **Laya**, rented GPU infrastructure, experimental model routing, and experimental voice alignment.
3. Commercial launch (Lane 1 + separately tracked limited managed inference / BYOK + QR pairing) remains independently testable and releasable with Lane 2 feature-flagged off.
4. Any new `pax-fleet-bridge` endpoint/sync capability remains 100% backward compatible with existing Lane 1 Android clients.

## 6. Updated Implementation Priorities & Future R&D Backlog

### Immediate & Validation Priorities (Items 1–6)
1. Establish independent Lane 2 Pipecat architecture (`#81`, `#82`, `#83`, `#84`, `#87` — **Done**).
2. Integrate **both** native S2S providers (`Realtime-Venus Omni` #85 AND `MiniCPM-o 4.5` #86) behind shared WS4 interfaces.
3. Implement explicit **manual pre-session primary model selection** in Android Lane 2 experimental settings (#86).
4. Validate native audio, video, interruption handling, asynchronous delegation with `RoutingPolicy` seam (#88), and recoverable session state + durable bridge sync (#89).
5. Benchmark both native S2S models under comparable Fast Voice Box configurations (#85, #86, #90, #91).
6. Collect structured model performance and routing telemetry (#91).

### Long-Term R&D Objectives (Items 7–9 — Not Initial Lane 2 Release Prerequisites)
7. **Unified Pax voice identity:** Shared reference-audio conditioning, consistent persona instructions, cross-model speaker similarity benchmarks, optional streaming VC (only if necessary), and authorized voice-dataset fine-tuning.
8. **Intelligent routing through Laya (Lane 2 only):** Plug Laya into Lane 2's `RoutingPolicy` seam for primary/specialist selection and local-vs-cloud cost/latency/availability optimization.
9. **Fine-tuning Laya & speech-generation components** on collected routing telemetry, benchmark outcomes, and authorized voice data where justified.

## 7. Automated Isolation & Regression Gates

```bash
./scripts/check-lane1-isolation.sh
./scripts/check-lane1-isolation.sh --diff-base origin/main
./scripts/check-lane1-isolation.sh --run-tests
```

Both Lane 1 (`bridge/` + `android/`) and Lane 2 (`pipecat-server/`) must remain independently testable and releasable at every commit on `main`.
