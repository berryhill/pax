---
name: fleet-triage
description: Voice workflow for routing cleanly between direct bridge tools (web_search, web_fetch, manage_skills) and directly paired multi-bridge agents without overlapping dispatches.
tags:
  - voice
  - fleet
  - triage
  - routing
---

# Voice Fleet Triage (Direct Multi-Bridge)

Use this procedure to decide whether to handle a request directly via bridge-local tools or dispatch directly to an agent on a paired bridge.

## Rules
1. **Default to direct bridge tools first:**
   - Web lookup, current events, documentation, or quick fact checks → `web_search`, `web_fetch`, `reddit_search`, `reddit_browse`, or `reddit_fetch_post` directly (no agent dispatch needed).
   - Workflow procedures or operational instructions → `manage_skills(action="search" | "load")`.
2. **Route directly to the owning paired bridge:**
   - Every paired machine runs its own `pax-fleet-bridge` and exposes only its own local agents (`agy`, `hermes`, `hermes_worker`, `hermes_doer`, and any local specialist profiles).
   - Pass the optional `bridge` parameter (machine name or `bridge_id`) whenever the user specifies a machine or when multiple connected bridges expose the same agent name.
   - If a target bridge is offline or asleep, report that cleanly and offer what can be done on currently connected bridges.
3. **Pick ONE primary target per question** instead of shotgunning multiple parallel dispatches at once:
   - Codebase, PR, or Antigravity coding & GitHub tasks → `agy` on the bridge hosting that repository.
   - Direct 1:1 message to a named specialist profile (e.g., `alice` / `alice-ops`) → dispatch directly to that specialist agent on its hosting bridge (never bounce through a default/gateway agent).
   - Host-wide orchestration, shell/system checks, or Hermes workflows → `hermes` on that host's bridge.
4. **Never send two agents to inspect the same host simultaneously.**
5. **Track incoming `[Fleet update]` labels carefully:** each update names the bridge, agent, and original task, plus any jobs still running. Summarize the completed answer in 2–3 clear spoken sentences and mention briefly if another job is still in progress.
6. **If the user asks to go deeper**, only then dispatch a targeted follow-up to the single best agent (passing any relevant skill name in `skills`).
