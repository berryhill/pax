---
name: fleet-triage
description: Termux-first voice workflow for routing between on-device tools (web_search, web_fetch, manage_skills) and remote SSH fleet agents cleanly without overlapping dispatches.
tags:
  - voice
  - fleet
  - triage
  - routing
  - termux
---

# Voice Fleet Triage (Termux-First)

Use this procedure to decide whether to handle a request directly on-device or dispatch to a remote fleet agent.

## Rules
1. **Default to on-device tools first:**
   - Web lookup, current events, documentation, or quick fact checks → `web_search` and `web_fetch` directly (no agent dispatch needed).
   - Workflow procedures or operational instructions → `manage_skills(action="search" | "load")`.
   - Local Termux host questions → load `termux-host` skill before escalating.
2. **Escalate over SSH only when needed:**
   - Only dispatch to remote hosts (named remote specialist profiles, `remote_hermes`, `agy_workstation`, or laptop agents) when the user explicitly asks about remote repos, specialist agents, desktop-only tooling (`agy`), or workstation services.
   - If a remote host is asleep or Tailscale is offline, report that cleanly and offer what can be done locally on-device.
3. **Pick ONE primary target per question** instead of shotgunning multiple parallel dispatches at once:
   - Local or remote codebase / Antigravity coding & GitHub tasks → `agy` or `agy_workstation`.
   - Direct 1:1 message to a named remote specialist profile (e.g., `wren` / `wren-ashford`) → dispatch directly to that specialist agent (never bounce through `remote_hermes` / gateway).
   - Gateway or workstation-wide orchestration (Kanban task board, Slack gateway, dispatch pump, cross-agent status/coordination) → `remote_hermes` (or `hermes` if local).
4. **Never send two agents to inspect the same host simultaneously.**
5. **Track incoming `[Fleet update]` labels carefully:** each update names both the agent and the exact original question it answered, plus any jobs still running. Summarize the completed answer in 2–3 clear spoken sentences and mention briefly if another job is still in progress.
6. **If the user asks to go deeper**, only then dispatch a targeted follow-up to the single best agent (passing any relevant skill name in `skills`).
