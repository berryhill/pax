---
name: fleet-triage
description: Voice workflow for routing between direct bridge tools (web_search, web_fetch, manage_skills) and dispatched workstation/remote fleet agents cleanly without overlapping dispatches.
tags:
  - voice
  - fleet
  - triage
  - routing
---

# Voice Fleet Triage

Use this procedure to decide whether to handle a request directly via bridge-local tools or dispatch to a workstation or remote fleet agent.

## Rules
1. **Default to direct bridge tools first:**
   - Web lookup, current events, documentation, or quick fact checks → `web_search` and `web_fetch` directly (no agent dispatch needed).
   - Workflow procedures or operational instructions → `manage_skills(action="search" | "load")`.
2. **Dispatch to fleet agents when needed:**
   - Dispatch to local workstation agents (`agy`, `hermes`) or paired remote/specialist agents (`remote_hermes`, `agy_workstation`, or named remote specialist profiles) when the user asks about repositories, code edits, specialist agents, desktop tooling (`agy`), or workstation services.
   - If a paired workstation or remote host is asleep or unreachable, report that cleanly and offer what can be done on connected bridges or on-device.
3. **Pick ONE primary target per question** instead of shotgunning multiple parallel dispatches at once:
   - Local or remote codebase / Antigravity coding & GitHub tasks → `agy` or `agy_workstation`.
   - Direct 1:1 message to a named remote specialist profile (e.g., `alice` / `alice-ops`) → dispatch directly to that specialist agent (never bounce through `remote_hermes` / gateway).
   - Gateway or workstation-wide orchestration (Kanban task board, Slack gateway, dispatch pump, cross-agent status/coordination) → `remote_hermes` (or `hermes` if local).
4. **Never send two agents to inspect the same host simultaneously.**
5. **Track incoming `[Fleet update]` labels carefully:** each update names both the agent and the exact original question it answered, plus any jobs still running. Summarize the completed answer in 2–3 clear spoken sentences and mention briefly if another job is still in progress.
6. **If the user asks to go deeper**, only then dispatch a targeted follow-up to the single best agent (passing any relevant skill name in `skills`).
