---
name: deep-research
description: Voice-optimized multi-step web research workflow using on-device DuckDuckGo search and page fetching before escalating to remote agents.
tags:
  - research
  - web
  - search
  - voice
  - termux
---

# Deep Research (Voice & Termux-First)

Use this procedure whenever the user asks a factual, technical, documentation, or comparative research question that benefits from live web verification.

## Workflow
1. **Start on-device with focused `web_search` queries:**
   - Formulate a concise, high-signal query (include exact product names, versions, or dates when relevant).
   - Limit initial results (`max_results: 5`) to keep latency low.
2. **Verify primary sources with `web_fetch`:**
   - Do not rely solely on search snippets for technical specifications, numbers, or breaking news.
   - Call `web_fetch` on the top 1–2 authoritative public pages (official docs, release notes, primary reporting) to confirm details.
3. **Cross-check when needed:**
   - If the first search is ambiguous or incomplete, run one targeted follow-up `web_search` with refined terms rather than guessing.
4. **Synthesize concisely for voice:**
   - Deliver the answer in 2–4 clear, natural spoken sentences with the key conclusion first.
   - Attribute sources naturally by publication or documentation name (never read raw URLs aloud).
   - If a detail could not be confirmed or a fetch failed, state that plainly.
5. **Escalate only when genuinely required:**
   - Dispatch to `remote_hermes` or `hermes` only when the task requires interactive browser rendering, PDF parsing, authenticated APIs, or deep multi-file codebase/fleet investigation.
