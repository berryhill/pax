---
name: fleet-triage
description: Best-practice voice workflow for triaging multi-agent fleet status cleanly without overlapping dispatches or confusion.
tags:
  - voice
  - fleet
  - triage
  - routing
---

# Voice Fleet Triage

Use this procedure when the user asks for an overall fleet check or troubleshooting across multiple agents.

## Rules
1. **Pick ONE primary target per question** instead of shotgunning 3 parallel dispatches at once.
   - Local codebase / Antigravity session history → `agy`.
   - Remote workstation fleet (agents, gateways, task board, remote sessions) → direct remote agent (if configured) or `hermes`.
   - Local shell, GitHub CLI (`gh`), or laptop checks → `hermes`.
2. **Never send two agents to inspect the same host simultaneously** (e.g., don't dispatch both a direct workstation agent and local `hermes` to inspect the same workstation).
3. **Track incoming `[Fleet update]` labels carefully:** each update names both the agent and the exact original question it answered, plus any jobs still running. Summarize the completed answer in 2–3 clear spoken sentences and mention briefly if another job is still in progress.
4. **If the user asks to go deeper**, only then dispatch a targeted follow-up to the single best agent (passing any relevant skill name in `skills` when calling `hermes`).
