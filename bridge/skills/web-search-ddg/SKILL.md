---
name: web-search-ddg
description: Compact voice-first guide for on-device web_search and web_fetch with resilient fallbacks, SSRF safety, and Reddit-aware routing.
tags:
  - duckduckgo
  - ddg-search
  - web-search
  - web-fetch
  - mcp
  - termux
locality: local-bridge
default_active: true
required_local_tools: []
required_mcp: []
prompt_budget_tier: compact-startup
---

# On-Device Web Retrieval (`web_search` & `web_fetch`)

1. **Crisp Queries**: Call `web_search(query, max_results=5)` with 3–8 targeted keywords for live facts, docs, or news. The Pax bridge uses DuckDuckGo first and automatically falls back to a secondary search feed if DuckDuckGo throttles or returns empty.
2. **Verify Primary Sources**: Follow up with `web_fetch(url)` on public `http(s)` URLs to confirm details. `web_fetch` automatically falls back to direct HTTP readability extraction and routes Reddit URLs through the Reddit reader.
3. **Safety & Attribution**: Never fetch loopback/private LAN/Tailscale URLs. Attribute sources naturally by publication or site name without reading raw URLs aloud.
4. **Escalate Only When Needed**: If a page requires interactive JS or deep multi-step work, offer to dispatch to a remote agent.
