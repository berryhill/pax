# Pax v3 (Epic #11) Implementation Status

Audited and updated against `origin/main` (`c4688a1`) for GitHub Epic [#11](https://github.com/berryhill/pax/issues/11) (*Pax Mobile Design Revamp (v3) & Full Voice-Driven UI Control*).

## Summary

| Issue | Scope | Status | PR / Commit |
| :--- | :--- | :--- | :--- |
| [#12](https://github.com/berryhill/pax/issues/12) | Core UI Shell, Top Bar, Theming & 5-Tab Navigation | Closed | `164db37`, `b1deefd` |
| [#13](https://github.com/berryhill/pax/issues/13) | Live Talk Dock, Animated 3-State Orb Visualizer & Barge-In | Closed | `164db37`, `b1deefd` |
| [#14](https://github.com/berryhill/pax/issues/14) | Floating PiP Video Preview & Multimodal Camera Source Picker | Closed | [PR #27](https://github.com/berryhill/pax/pull/27) (`95a06a1`) |
| [#15](https://github.com/berryhill/pax/issues/15) | Live Transcripts with Inline Cards, Quick Messages & History Reader | Closed | [PR #29](https://github.com/berryhill/pax/pull/29) (`a7e6f16`) |
| [#16](https://github.com/berryhill/pax/issues/16) | Fleet Jobs & Multi-Agent Rooms UI (Home Deck, Fleet Tab & Job Detail Sheet) | Closed | [PR #31](https://github.com/berryhill/pax/pull/31) (`0183448`) |
| [#17](https://github.com/berryhill/pax/issues/17) | Profiles, Settings & Skills Inspector/Pinning UI | Closed | [PR #32](https://github.com/berryhill/pax/pull/32) (`c4688a1`) |
| [#18](https://github.com/berryhill/pax/issues/18) | Always-On Memory (SQLite v2) & Debug Logs Sheets | Closed | [PR #28](https://github.com/berryhill/pax/pull/28) (`7157809`) |
| [#19](https://github.com/berryhill/pax/issues/19) | Application-Scoped Voice Command Bus & Modular Local UI Control Tools | Closed | [PR #30](https://github.com/berryhill/pax/pull/30) (`6e5136e`) |
| [#20](https://github.com/berryhill/pax/issues/20) | Phone-Harness Skill Runtime, Specialist Skill Catalog & E2E Verification | Open (Awaiting live Pixel walkthrough) | [PR #26](https://github.com/berryhill/pax/pull/26) (`09d7848`) |

## Shipped Highlights (`#14`–`#20`)

- **#14 (Camera PiP & Picker — PR #27):** Draggable & edge-docking PiP overlay, live resolution/FPS header (`CameraPipFormatter`), Video Source Picker summary + Camera Settings shortcut, Home Assistant camera support (`HACameraSource`), `UiCommand` camera handlers, and `CameraPipFormatterTest`.
- **#15 (Live Transcripts & History Reader — PR #29):** Live `VisionFrame` card emission and secret-redacted tool turn persistence in `LiveSessionService` / `PhoneTranscriptStore`, History tab live search + filter chips (`All`, `Starred`, `Tool Calls`, `With Vision`), card-fidelity `bottom_sheet_transcript_reader.xml` with Star/Copy/Resume/Follow-up (`TranscriptTurnMapper`), and `TranscriptTurnMapperTest`.
- **#16 (Fleet Jobs & Multi-Agent Rooms — PR #31):** Authenticated bridge REST routes (`GET /api/v1/agents`, `POST /api/v1/jobs`, `GET /api/v1/jobs/{ref}`, `POST /api/v1/rooms/{room_id}/turns`), Voice active-jobs strip + live Fleet tab badge, `FleetTabRenderer` (Jobs + `+ Dispatch`, Multi-Agent Room cards w/ turn feed, Interrupt & text turn input, Fleet Roster), `JobDetailBottomSheet`, `FleetUiFormatterTest`, and `test_fleet_rest_api.py`.
- **#17 (Profiles, Settings & Skills Inspector — PR #32):** Embedded v3 `ProfilesTabRenderer`, `ProfileEditorBottomSheet` (Voice Audio Preview, live `McpClientManager` tool allowlist, per-profile skill pinning, lossless Advanced fields, Test Profile), `SkillsInspectorBottomSheet`, embedded v3 `SettingsTabRenderer` (active-call lock banner + `End Call`, bridge presets, Wake Word, Camera, Quick Messages, HA parity), lossless `SharedProfile` skill fields, and `ProfileSchemaRoundTripTest`.
- **#18 (Always-On Memory & Debug Logs — PR #28):** Dedicated `MemoryBottomSheet` (bridge memory toggle, incognito toggle, 30-day TTL & redaction indicators, search, confirmation-gated per-item Forget, redacted JSON export, Forget All), upgraded `DebugLogsBottomSheet` (live search, status filter chips, `SecretRedactor` redaction of Gemini API keys, OAuth tokens & Bearer tokens), inline diagnostics toggles + Crash Logs dialog, and `DebugLogAndMemoryRedactionTest`.
- **#19 (Voice Command Bus & Modular Local UI Tools — PR #30):** 40 modular local UI control tools (`LocalUiControlToolProvider` + `AndroidAppControlRuntime`) registered in `LiveSessionService.getLocalTools()` covering all 6 functional categories, hot-apply vs. graceful reconnect matrix, strict `SecretRedactor` redaction, confirmation gating (`delete_profile`, `clear_transcript`, `forget_memory_item`, `switch_bridge_endpoint`, `restart_session`), full `MainActivity.handleUiCommand()` coverage, and `LocalUiControlToolsTest`.
- **#20 (Phone-Harness Skill Runtime & Catalog — PR #26):** Extended `manifest.yaml` & `SkillRegistry`, all 7 core phone-harness specialist skills within startup prompt budget, fail-closed Bearer-authenticated `GET /api/v1/skills` (`/skills`) and `GET /api/v1/skills/{skill_name}` (`/skills/{skill_name}`) with dependency health checks, and full automated test coverage.

## Remaining Before Closing `#20` and Epic `#11`
- Install the freshly verified `nowakeDebug` APK onto Pixel and complete the live on-device walkthrough across both **Termux Local** (`127.0.0.1:8765`) and **Tailscale Host** profiles (all 5 tabs, bottom sheets, TalkBack accessibility, and hands-free voice control).
