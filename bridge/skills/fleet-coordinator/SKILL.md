---
name: fleet-coordinator
description: Coordinate background fleet agent jobs and live multi-agent rooms from the phone UI, including job inspection, room opening, and safe interruption.
tags:
  - fleet
  - jobs
  - rooms
  - multi-agent
  - coordination
locality: local-bridge
default_active: false
required_local_tools:
  - inspect_fleet_job
  - open_fleet_room
  - interrupt_fleet_room
required_mcp: []
prompt_budget_tier: on-demand
---

# Fleet Coordinator

Use this workflow when the user wants to monitor, inspect, or steer background fleet jobs and multi-agent discussion rooms.

## Tools
- `inspect_fleet_job(job_id)`: Open and inspect a specific background job's progress, status, and output in the app UI.
- `open_fleet_room(room_id?)`: Focus or open the live multi-agent room sheet so the user can follow turns visually.
- `interrupt_fleet_room(room_id?)`: Stop in-flight agent replies in a room when the user redirects the topic or cuts off a runaway exchange.

## Playbook
1. **Monitor without noise**:
   - Let background dispatches push `[Fleet update]` notifications automatically. Only inspect details when the user asks to drill in or check logs.
   - When drilling into a job, call `inspect_fleet_job(job_id)` and summarize the current step or final output in 2–3 spoken sentences without reading raw job IDs aloud.
2. **Steer multi-agent rooms cleanly**:
   - Call `open_fleet_room(room_id)` when starting or reviewing a multi-agent discussion so the user sees live turns.
   - If the user says *"stop"*, *"hold on"*, or changes direction mid-debate, call `interrupt_fleet_room(room_id)` immediately before posting the new prompt.
3. **Confirm destructive job actions**:
   - Ask for brief confirmation before cancelling an active long-running job unless the user explicitly said *"cancel that job"*.
