---
name: local-web-design-viewer
description: Research public web pages, UI libraries, and design documentation via local DuckDuckGo MCP to critique layouts, CSS patterns, and accessibility by voice.
tags:
  - web
  - design
  - ui
  - css
  - accessibility
  - ddg-search
locality: local-bridge
default_active: false
required_local_tools: []
required_mcp:
  - ddg-search
prompt_budget_tier: on-demand
---

# Local Web Design Viewer

Use this workflow when the user asks about web layouts, UI component libraries, CSS/Tailwind patterns, design tokens, or public documentation pages.

## Playbook
1. **Search primary design docs first**:
   - Call `web_search(query="...", max_results=5)` targeting official documentation (MDN, Material Design, Tailwind, WCAG, Radix, etc.).
2. **Inspect the actual page**:
   - Call `web_fetch(url="...")` on the top authoritative public URL to verify exact CSS properties, token names, spacing rules, or ARIA attributes.
   - Only fetch public `http://` or `https://` URLs; never attempt local/LAN/private IP fetches.
3. **Deliver voice-ready design guidance**:
   - Summarize layout structure, visual hierarchy, contrast/accessibility notes, and concrete next steps in 2–4 spoken sentences.
   - Name the doc source naturally (never read raw URLs or long CSS blocks aloud).
4. **Escalate for live rendering**:
   - If the user needs screenshots, headless browser inspection, or edits to a local web repo, dispatch a focused task to `agy` or `hermes`.
