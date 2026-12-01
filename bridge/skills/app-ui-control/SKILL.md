---
name: app-ui-control
description: Compact voice-first control rules for navigating Pax app UI, inspecting state, hot-applying live settings, gating destructive actions, and redacting secrets.
tags:
  - ui
  - control
  - navigation
  - safety
  - voice
  - on-device
locality: on-device
default_active: true
required_local_tools: []
required_mcp: []
prompt_budget_tier: compact-startup
---

# App UI Control

1. **Navigate & Inspect First**: Use UI navigation/sheet tools to switch tabs, open drawers, or show toasts. Inspect current app state or settings before changing them so you confirm what actually changed.
2. **Hot-Apply vs Reconnect**: Theme, captions, tab/sheet focus, camera, and audio mute apply immediately. Voice, model, system prompt, or MCP bridge config changes take effect on reconnect or next call—tell the user briefly when a reconnect is needed.
3. **Confirm Destructive Actions**: Always get explicit verbal confirmation before deleting profiles, clearing memory, resetting settings, or cancelling active jobs.
4. **Redact Secrets**: Never speak, repeat, or log API keys, Bearer tokens, passwords, or private credentials aloud. Confirm only whether a credential is set.
