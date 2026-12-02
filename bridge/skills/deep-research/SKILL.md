---
name: deep-research
description: Voice-optimized multi-step web research workflow using direct bridge DuckDuckGo search and page fetching before escalating to dispatched agents.
tags:
  - research
  - web
  - search
  - voice
---

# Deep Research (Voice-First)

Use this procedure whenever the user asks a factual, technical, documentation, or comparative research question that benefits from live web verification.

## Workflow
1. **Start with focused bridge retrieval tools:**
   - For general web facts, docs, and news, call `web_search` with a concise, high-signal query (`max_results: 5`). The bridge automatically falls back if DuckDuckGo throttles.
   - For community discussions, hardware/software feedback, or subreddit news, call `reddit_search` or `reddit_browse` directly instead of `site:reddit.com` scraping.
2. **Verify primary sources with `web_fetch` or `reddit_fetch_post`:**
   - Do not rely solely on search snippets for technical specifications, numbers, or breaking news.
   - Call `web_fetch` on the top 1–2 authoritative public pages, or `reddit_fetch_post` on a relevant Reddit post ID/URL to read the full post and top comments.
3. **Cross-check when needed:**
   - If the first search is ambiguous or incomplete, run one targeted follow-up `web_search` with refined terms rather than guessing.
4. **Synthesize concisely for voice:**
   - Deliver the answer in 2–4 clear, natural spoken sentences with the key conclusion first.
   - Attribute sources naturally by publication or documentation name (never read raw URLs aloud).
   - If a detail could not be confirmed or a fetch failed, state that plainly.
5. **Escalate only when genuinely required:**
   - Dispatch to `hermes` (or `agy` on the appropriate paired bridge) only when the task requires interactive browser rendering, PDF parsing, authenticated APIs, or deep multi-file codebase/fleet investigation.
