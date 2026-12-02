# Pax Dual-Lane Architecture & Lane 1 Protection Contract

- **Status:** Accepted (Epic [#79](https://github.com/berryhill/pax/issues/79), Workstream 1 [#81](https://github.com/berryhill/pax/issues/81))
- **Related Issues:** [#60](https://github.com/berryhill/pax/issues/60), [#63](https://github.com/berryhill/pax/issues/63), [#73](https://github.com/berryhill/pax/issues/73), [#78](https://github.com/berryhill/pax/issues/78), [#79](https://github.com/berryhill/pax/issues/79)

## 1. Context & Strategic Decision

Pax supports **two independent, concurrently maintained conversational lanes** rather than migrating or replacing its existing production Gemini Live architecture:

1. **Lane 1 — Gemini Direct (Protected Production Baseline):**
   - Existing direct Android-to-Gemini Live WebSocket client (`BidiGenerateContent`) paired with one or more lightweight `pax-fleet-bridge` MCP SSE servers.
   - Permanently preserved with **no planned migration or deprecation** and **zero dependency** on Pipecat, GPU workstations, or Lane 2 infrastructure.
2. **Lane 2 — Pipecat Multi-Model (New Server-Mediated Architecture):**
   - New Linux/macOS server-mediated **Pipecat (`pipecat-ai >= 1.17.0`)** media and session plane with WebRTC mobile media transport, interchangeable **primary native speech-to-speech (S2S)** models (cloud and self-hosted via `vLLM-Omni`), asynchronous specialist delegation, and authoritative server-side session state.
   - Reuses Pax's existing `pax-fleet-bridge` execution infrastructure (MCP tools, Hermes, `agy`, Browser Hub, Ed25519 pairing, memory) rather than duplicating it.

### Non-Negotiable Architectural Constraints
- **Primary Native S2S Ownership (Lane 2):** Exactly one primary native S2S model owns user-facing speech, audio understanding, turn timing, and conversational continuity per active session. Specialists operate behind the interface and never emit user-facing audio directly.
- **No Centralized TTS or Real-Time Voice Conversion in Initial Lane 2:** Voice consistency is maintained within a session by the primary S2S owner.
- **Linux / macOS Server Hosting Only:** Termux-on-Android bridge hosting is deprecated ([#78](https://github.com/berryhill/pax/issues/78)). Lane 2 server components target conventional Linux/macOS machines (laptops, dedicated GPU workstations, cloud servers) and may use compiled/native dependencies (`onnxruntime`, `aiortc`, OpenCV, CUDA/MLX).
- **Android Thin Client for Lane 2:** Android handles mic/camera capture, playback, hardware AEC, Bluetooth routing, Meta Ray-Ban glasses capture, UI, discovery/auth, and session controls without needing knowledge of backend inference or specialist topology.

## 2. Logical Topology

```mermaid
flowchart TB
    subgraph Android["Pax Android Client"]
        Selector["Explicit Lane Selector (Session Start)"]
        subgraph L1["Lane 1: Gemini Direct (Protected)"]
            L1Sess["DirectConversationService / GeminiLiveSession"]
            L1Mcp["MultiBridgeMcpManager (Direct MCP SSE)"]
        end
        subgraph L2C["Lane 2: Thin Client (Isolated Module)"]
            L2RTC["WebRTC Audio + Video + Data Client"]
        end
    end

    subgraph CloudL1["Google Cloud"]
        GemDirect["Gemini 3.1 Flash Live WSS"]
    end

    subgraph L2Server["Lane 2: pipecat-server/ (Linux / macOS)"]
        Sig["Authenticated WebRTC Signaling & Health API"]
        Pipe["Pipecat PipelineWorker + SmallWebRTCTransport"]
        S2S["Capability-Aware Primary Native S2S Provider"]
        Deleg["Async Specialist Delegation (LLMWithBackend / WorkerBus)"]
        State["Authoritative Lane 2 Session Store"]
    end

    subgraph Inf["Distributed Inference Nodes"]
        VLLM["vLLM-Omni (Realtime-Venus, MiniCPM-o 4.5, Qwen3-Omni)"]
        CloudInf["Cloud S2S & Reasoning APIs"]
    end

    subgraph Exec["Existing Pax Execution Plane (Shared, Backward-Compatible)"]
        Bridge["bridge/ — pax-fleet-bridge (FastAPI MCP SSE + Ed25519)"]
        Agents["Hermes / agy / Browser Hub / Web Retrieval / Memory"]
    end

    Selector --> L1Sess
    Selector --> L2RTC
    L1Sess <--> GemDirect
    L1Mcp <--> Bridge
    L2RTC <--> Sig
    L2RTC <--> Pipe
    Pipe <--> S2S
    S2S <--> Deleg
    Pipe <--> State
    S2S <--> VLLM
    S2S <--> CloudInf
    Deleg <--> VLLM
    Deleg <--> CloudInf
    Deleg <-->|"Pipecat MCPClient (SSE)"| Bridge
    Bridge <--> Agents
```

## 3. Repository & Service Boundaries

| Directory / Package | Lane Ownership | Dependency Policy |
|---|---|---|
| `android/app/.../services/geminidirect/` | **Lane 1 (Protected)** | **Must never import or reference Pipecat or Lane 2.** Direct OkHttp WSS to Gemini Live only. |
| `android/app/.../services/pipecat/` *(planned WS3)* | **Lane 2 (Isolated)** | Optional thin WebRTC client behind an explicit Lane Selector; never required for Lane 1 startup or build. |
| `bridge/` (`pax-fleet-bridge`) | **Shared Execution Plane (Lane 1 + Lane 2)** | **Must never depend on `pipecat-ai`, WebRTC, or GPU inference libraries.** Remains lightweight FastAPI/uvicorn control, MCP SSE, Ed25519 auth, agent dispatch, browser hub, and memory service. |
| `pipecat-server/` *(introduced in WS2 [#82](https://github.com/berryhill/pax/issues/82))* | **Lane 2 Only** | Independent Python package (`pyproject.toml`, `uv.lock`) owning Pipecat `>=1.17.0`, WebRTC transport, provider adapters, delegation workers, observability, and Lane 2 session state. |
| `browser-extension/` | **Shared Execution Plane** | Unchanged; connects to `pax-fleet-bridge` `/ws/extension`. |
| `systemd/` | **Deployment Templates** | Independent units for `pax-fleet-bridge`, `hermes-dispatch-pump`, and (WS9) `pax-pipecat-server`. |

## 4. Protected Lane 1 Inventory & Protection Rules

The following components constitute the protected **Lane 1 (`Gemini Direct`)** baseline:

- `android/app/app/src/main/java/uk/co/mrsheep/halive/services/geminidirect/*`:
  - `GeminiLiveClient.kt`, `GeminiLiveSession.kt`, `DirectConversationService.kt`
  - `AudioDecodeStage.kt`, `JitterBuffer.kt`, `AudioPlaybackThread.kt`, `ReceivedAudioRecorder.kt`
  - `GeminiLiveMCPToolTransformer.kt`, `protocol/*`
- Lane 1 session wiring in `LiveSessionService.kt`, `SessionPreparer.kt`, `MultiBridgeMcpManager.kt`, `McpClientManager.kt`, `GeminiConfig.kt`, and `PhoneTranscriptStore.kt`.
- Existing `bridge/src/fleet_bridge/` HTTP/REST/MCP SSE contracts consumed by Lane 1 Android clients.

### Mandatory Protection Rules
1. **No media routing changes:** Lane 1 never routes audio/video through Pipecat.
2. **No mandatory Lane 2 dependencies:** Lane 1 builds, tests, starts, and operates with zero `pipecat-server/`, Redis, Coturn, or GPU workstation configured.
3. **Additive Android integration only:** Shared Android shells (`MainActivity`, `MainViewModel`, `SettingsTabRenderer`, `ConversationServiceFactory`) may expose an isolated Lane Selector defaulting to Lane 1, without altering Lane 1 runtime behavior.
4. **Backward-compatible bridge evolution:** Any new `pax-fleet-bridge` capability added for Lane 2 (e.g., Ed25519 WebSocket auth, optional FTS5/vector memory search) must preserve full backward compatibility for existing Lane 1 Android clients.
5. **Independent Lane 1 instrumentation:** Optional Lane 1 observability improvements may be proposed separately, but must never be a prerequisite for Lane 2 or modify Lane 1's audio/video pipeline.

## 5. Component Responsibility Matrix

| Responsibility | Lane 1 Owner | Lane 2 Owner |
|---|---|---|
| Media Orchestration (audio/video framing, WebRTC, VAD/barge-in) | Android `GeminiLiveSession` | `pipecat-server/` (`PipelineWorker` + WebRTC) |
| Session Orchestration & History | Android `LiveSessionService` + Gemini `sessionResumption` | `pipecat-server/` (Authoritative server-side session store) |
| Model Inference | Google Gemini Live Cloud | Distributed inference endpoints (`vLLM-Omni`, `llama.cpp`/MLX, Cloud APIs) |
| Tools & Background Agents (MCP, Hermes, `agy`, Browser Hub, Rooms) | `pax-fleet-bridge` (direct from Android) | `pax-fleet-bridge` (consumed via Pipecat `MCPClient` + SSE events) |
| Long-Term Memory | Android `PhoneTranscriptStore` + `bridge/` `memory.sqlite3` | Lane 2 Session Store + backward-compatible `bridge/` memory APIs |
| Authentication & Pairing | Ed25519 (`devices.sqlite3` + `PaxRequestSigner`) | Reused Ed25519 device identity + backend-minted ephemeral TURN credentials |

## 6. Relationship to Existing Roadmap Issues

- **[#78](https://github.com/berryhill/pax/issues/78) (Closed):** Deprecated Termux-on-Android bridge hosting, clearing the path for Linux/macOS native dependencies in `pipecat-server/`.
- **[#60](https://github.com/berryhill/pax/issues/60) (Closed) & [#63](https://github.com/berryhill/pax/issues/63) (Open):** Direct simultaneous multi-bridge Ed25519 mesh & SSH relay removal; Lane 2 WS6 ([#87](https://github.com/berryhill/pax/issues/87)) consumes bridges directly over this same model.
- **[#73](https://github.com/berryhill/pax/issues/73) (Open):** Prior epic exploring direct-from-Android non-Gemini protocols. Lane 2 ([#79](https://github.com/berryhill/pax/issues/79)) supersedes the server-mediated multi-model, local `vLLM-Omni`, and asynchronous specialist delegation scope deferred by #73 without modifying Lane 1.

## 7. Automated Isolation & Regression Gates

Use `scripts/check-lane1-isolation.sh` locally and in CI (template provided at `docs/architecture/lane1-isolation.workflow.example.yml`):

```bash
# Static isolation checks (zero Pipecat coupling in bridge/ or Android Lane 1)
./scripts/check-lane1-isolation.sh

# Optional: verify a PR diff does not touch protected Lane 1 files unexpectedly
./scripts/check-lane1-isolation.sh --diff-base origin/main

# Optional: run full independent Lane 1 regression suites (bridge + Android)
./scripts/check-lane1-isolation.sh --run-tests
```

Both Lane 1 (`bridge/` + `android/`) and Lane 2 (`pipecat-server/`) must remain independently testable and releasable at every commit on `main`.
