---
name: reddit-browse
description: Direct voice-first Reddit browsing, subreddit feeds, keyword search, and thread/comment reading via built-in bridge tools (reddit_browse, reddit_search, reddit_fetch_post).
tags:
  - reddit
  - community
  - news
  - search
  - voice
  - termux
locality: local-bridge
default_active: true
required_local_tools: []
required_mcp: []
prompt_budget_tier: compact-startup
---

# Direct Reddit Retrieval

Use the built-in Reddit tools directly instead of scraping Reddit through generic web search:

1. **Browse a Subreddit**: Call `reddit_browse(subreddit, sort='hot'|'new'|'top'|'rising', limit=5)` for current discussions or breaking news in a community (e.g., `LocalLLaMA`, `termux`, `worldnews`).
2. **Search Reddit**: Call `reddit_search(query, subreddit?, sort?, time_filter?, limit=5)` for specific topics, hardware feedback, or troubleshooting threads.
3. **Read a Thread & Comments**: Call `reddit_fetch_post(url_or_id, comment_limit=5)` using a post ID from search/browse or a public Reddit URL to verify details and top community takeaways.
4. **Speak Concisely**: Summarize key consensus, scores, and subreddit attribution naturally in 2–4 sentences; never read raw URLs or post IDs aloud.
