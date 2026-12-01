# Pax v3 (Epic #11) Implementation Status

Audited against `main` (`b1deefd`) and GitHub Epic [#11](https://github.com/berryhill/pax/issues/11) (*Pax Mobile Design Revamp (v3 Foldy) & Full Voice-Driven UI Control*).

## Summary

| Issue | Scope | Status | Progress |
| :--- | :--- | :--- | :--- |
| [#12](https://github.com/berryhill/pax/issues/12) | Core UI Shell, Top Bar, Theming & 5-Tab Navigation | Closed | Implemented |
| [#13](https://github.com/berryhill/pax/issues/13) | Live Talk Dock, Animated 3-State Orb Visualizer & Barge-In | Closed | Implemented |
| [#14](https://github.com/berryhill/pax/issues/14) | Floating PiP Video Preview & Multimodal Camera Source Picker | Open | Partial |
| [#15](https://github.com/berryhill/pax/issues/15) | Live Transcripts with Inline Cards, Quick Messages & History Reader | Open | Partial |
| [#16](https://github.com/berryhill/pax/issues/16) | Fleet Jobs & Multi-Agent Rooms UI (Home Deck, Fleet Tab & Job Detail Sheet) | Open | Early / Foundation |
| [#17](https://github.com/berryhill/pax/issues/17) | Profiles, Settings & Skills Inspector/Pinning UI | Open | Early / Foundation |
| [#18](https://github.com/berryhill/pax/issues/18) | Always-On Memory (SQLite v2) & Debug Logs Sheets | Open | Partial |
| [#19](https://github.com/berryhill/pax/issues/19) | Application-Scoped Voice Command Bus & Modular Local UI Control Tools | Open | Early / Foundation |
| [#20](https://github.com/berryhill/pax/issues/20) | Phone-Harness Skill Runtime, Specialist Skill Catalog & E2E Verification | Open | Mostly Done |

---

## Implemented & Closed

### #12 — Core UI Shell, Top Bar, Theming & 5-Tab Navigation *(Closed)*
- **Implemented:**
  - Unified 5-tab navigation shell (`Voice`, `History`, `Fleet`, `Profiles`, `Settings`) in `MainActivity.kt`, `activity_main.xml`, and `menu_pax_bottom_nav.xml`, with programmatic tab navigation via `UiCommandBus`.
  - Top bar with `Pax.` brand mark, active profile pill switcher, wake-word quick toggle gated by `BuildConfig.HAS_WAKE_WORD`, debug logs trigger, and dark/light theme switcher with TalkBack content descriptions.
  - Connection status ribbon showing live bridge mode (`Termux Local` / remote host), `HEY PAX` wake badge, `DUMMY` tools badge, active voice badge, and active skill badge.
  - Runtime dark/light theme switching via `ThemeConfig` without dropping active `LiveSessionService` calls; `OnboardingActivity`, `OAuthCallbackActivity`, and widget auto-start preserved.
- **Follow-up tracked elsewhere:** Live numeric badge count on the `Fleet` tab is tracked in #16 alongside SSE job streaming.

### #13 — Live Talk Dock, Animated 3-State Orb Visualizer & Barge-In *(Closed)*
- **Implemented:**
  - Compact horizontal talk dock on the `Voice` tab with session kicker (`GEMINI LIVE · 16KHZ`), live call duration timer (`talkDockTimer`), `TALK`/`END` toggle, Video source picker trigger, and Barge-In button (`bargeInButton`).
  - Custom `PaxOrbView` rendering `DORMANT`, audio-reactive `ACTIVE`, and `EXECUTING` states bound to `MainViewModel` and `LiveSessionService`.
  - `TalkDockStateReducer` with unit tests (`TalkDockStateReducerTest.kt`, 5 tests); `LiveSessionService` foreground lifecycle, WakeLock, and session resumption preserved.
- **Minor polish tracked elsewhere:** Wiring `activeProfile.interruptable` into `TalkDockStateReducer.reduce()` and dynamically updating `activeSkillBadge` as skills change (#17 / #19).

---

## Outstanding Work (Issues #14–#20)

### #14 — Floating PiP Video Preview & Multimodal Camera Source Picker *(Open — Partial)*
- **Implemented:**
  - Floating non-overlapping `cameraPreviewCard` PiP overlay on the `Voice` tab with `● LIVE` badge, metadata label, and working front/rear `cameraFlipButton`.
  - `bottom_sheet_camera_source` picker for Camera Off, Device Front/Rear, and Home Assistant cameras, preserving pre-chat camera selection and model-driven `modelStartWatchingCamera` / `modelStopWatchingCamera`.
- **Outstanding:**
  - Replace hardcoded `pipMetaLabel` (`720p · 1fps`) with live `CameraConfig` resolution/FPS and make the PiP overlay draggable/dockable.
  - Implement `startHACameraSource()` for Fleet mode (currently stubbed with a toast).
  - Add active resolution/FPS summary and a Camera Settings link to the Video Source Picker sheet.
  - Handle `UiCommand.ToggleCamera`, `FlipCamera`, and `SelectVideoSource` in `MainActivity.handleUiCommand()`.

### #15 — Live Transcripts with Inline Cards, Quick Messages & History Reader *(Open — Partial)*
- **Implemented:**
  - `TranscriptionAdapter` supports all 5 card types: User speech, Model speech (with `skillBadge`), collapsible Thought cards, expandable Tool Call cards, and inline `VisionFrame` cards (`item_transcription_vision_frame.xml`).
  - Horizontal Quick Message chips and one-tap Archive button on `Voice`.
  - On-device SQLite transcript store (`PhoneTranscriptStore`), `LightVectorizer` hybrid search, and `TranscriptHistoryGrouping` (`TODAY` / `YESTERDAY` / `EARLIER` plus `All` / `Starred` / `Tool Calls` / `With Vision`) with unit tests (`TranscriptHistoryGroupingTest`, `LightVectorizerTest`).
- **Outstanding:**
  - Add the search bar (with clear button) and filter chips (`All`, `Starred`, `Tool Calls`, `With Vision`) to `MainActivity.renderHistoryTab()`.
  - Replace the plain-text `AlertDialog` in `showTranscriptDialog()` with a card-fidelity Transcript Reader supporting thought/tool/vision cards plus Star, Copy, Resume, and Follow-up actions.
  - Emit `TranscriptItem.VisionFrame` entries automatically from `LiveSessionService` during active camera streaming.

### #16 — Fleet Jobs & Multi-Agent Rooms UI *(Open — Early / Foundation)*
- **Implemented:**
  - Bridge multi-agent voice rooms API (`rooms.py`, `GET /api/v1/rooms`, `GET /api/v1/rooms/{id}/turns`, `POST /api/v1/rooms/{id}/interrupt`).
  - Bearer-authenticated `FleetBridgeClient.kt` client methods for jobs, agents, and rooms.
- **Outstanding:**
  - Add the `Voice` tab Active Sessions & Background Jobs strip and wire live `Fleet` bottom-nav badge counts to bridge SSE updates.
  - Replace the placeholder `MainActivity.renderFleetTab()` stub with the full `Fleet` tab UI (jobs list, `+ Dispatch`, per-job `Inspect` / `Push Update` / `Cancel` / `Read in Voice`, Multi-Agent Voice Room card, and Fleet Roster & Skills summary).
  - Build the Agent Session / Job Detail bottom sheet (progress bar, streamed monospace output logs, `Ask Pax Status` / `Push Update` / `Cancel`).
  - Expose the missing bridge REST endpoints in `bridge/src/fleet_bridge/server.py` (`/api/v1/jobs`, `/api/v1/jobs/{id}`, `/api/v1/jobs/{id}/cancel`, `/api/v1/agents`).

### #17 — Profiles, Settings & Skills Inspector/Pinning UI *(Open — Early / Foundation)*
- **Implemented:**
  - Lossless `pinnedSkills`, `disabledSkills`, and `skillActivationMode` fields in `Profile.kt` and `ProfileExportImport.kt`, preserving all legacy `Profile` fields and `ProfileSource.SHARED` metadata.
  - Bridge voice audio preview API (`/api/v1/voices`, `/api/v1/voices/{name}/preview`) and `FleetBridgeClient.fetchVoicePreviewBytes()`.
  - Basic `Profiles` and `Settings` tab stubs in `MainActivity`.
- **Outstanding:**
  - Migrate `Profiles` and `Settings` tabs off legacy `ProfileManagementActivity`, `ProfileEditorActivity`, and `SettingsActivity` into the v3 embedded screens/sheets.
  - Build the v3 Profile Editor bottom sheet with Voice Audio Preview playback (#8), dynamic MCP tool allowlist from `tools/list`, per-profile Skill Pinning controls, expandable `Advanced` section, and `Test Profile`.
  - Build the Skills Inspector & Manager UI showing locality badges, dependency health, and activation states.
  - Add the `Settings` active-call read-only lock banner (with `End Call` unlock) and `Termux Local` / `Tailscale Host` presets while preserving Home Assistant OAuth/sync/cache parity.
  - Add round-trip JSON export/import and HA sync unit tests covering `Profile` skill-binding fields.

### #18 — Always-On Memory (SQLite v2) & Debug Logs Sheets *(Open — Partial)*
- **Implemented:**
  - Bridge SQLite v2 memory REST endpoints (`/api/v1/memory/settings`, `/api/v1/memory`, `DELETE /api/v1/memory`) and `FleetBridgeClient` memory methods.
  - `SecretRedactor.kt` helper; `DebugLogsBottomSheet` accessible from top bar and Settings with `Copy All`; `Use Dummy Tools`, `Save Received Model Audio`, and crash log utilities preserved.
- **Outstanding:**
  - Build the Always-On Memory bottom sheet UI (replacing the 3-item `SettingsActivity.showVoiceMemory()` dialog) with 30-day TTL/redaction status indicators, stored items list, and confirmation-gated per-item `Forget`.
  - Add live level/text filtering to `DebugLogsBottomSheet` and pass displayed/copied logs through `SecretRedactor`.
  - Add automated unit tests verifying zero raw API keys, OAuth tokens, or Bearer tokens appear in debug log output.

### #19 — Application-Scoped Voice Command Bus & Modular Local UI Control Tools *(Open — Early / Foundation)*
- **Implemented:**
  - Application-scoped `UiCommandBus` (`AppUiSnapshot`, `PaxTab`, `PaxSheet`, `OrbState`, 22 `UiCommand` variants, `requiresSessionReconnect()`) owned by `HAGeminiApp`.
  - 7 `UiCommand` handlers wired in `MainActivity.handleUiCommand()` (`NavigateTab`, `ToggleTheme`, `OpenSheet` for debug/transcript, `OpenHistoryTranscript`, `ClearTranscript`, `ShowToast`, `SwitchProfile`).
- **Outstanding:**
  - Implement and register the 6 modular local UI control tool categories in `LiveSessionService.getLocalTools()` / `AppToolExecutor` (`main` currently registers only the original 4 local tools: `search_phone_transcripts`, `list_phone_conversations`, `get_phone_transcript`, `EndConversation`).
  - Wire the remaining 15 unhandled `UiCommand` variants in `MainActivity` (camera/PiP, barge-in, archive, quick message, restart, voice preview, profile test, star transcript, fleet/rooms, skills, close sheet).
  - Add Android unit tests covering `UiCommandBus`, local UI control tools, hot-apply vs. reconnect rules, secret redaction, and confirmation gating.

### #20 — Phone-Harness Skill Runtime, Specialist Skill Catalog & E2E Verification *(Open — Mostly Done)*
- **Implemented:**
  - `bridge/skills/manifest.yaml` and `bridge/src/fleet_bridge/skills.py` (`SkillMeta`, `list_skills_metadata()`, `get_skill_detail()`, `build_default_startup_prompt()`, `_compute_dependency_health()`) support `locality`, `default_active`, `required_local_tools`, `required_mcp`, `prompt_budget_tier`, and dependency health checks.
  - All 7 core phone-harness specialist skills (`app-ui-control`, `phone-vision-inspector`, `local-web-design-viewer`, `transcript-memory-analyst`, `fleet-coordinator`, `device-ops-termux`, `profile-architect`) are authored, registered, and validated within the shared #10/#11 startup prompt budget.
- **Outstanding:**
  - Expose authenticated `GET /api/v1/skills` and `GET /api/v1/skills/{name}` REST endpoints in `bridge/src/fleet_bridge/server.py` for Android `FleetBridgeClient`.
  - Expand `bridge/tests/test_skills_bundle.py` to test all 7 specialist skills, extended manifest metadata/dependency health, and the new skill REST routes.
  - Complete the live Pixel E2E walkthrough (Termux Local + Tailscale Host) and full Android voice-control verification once #14–#19 are finished.
