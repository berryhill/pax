---
name: grounded-citations
description: Source-grounding and spoken attribution discipline so voice answers clearly distinguish verified tool results from memory.
tags:
  - citations
  - grounding
  - verification
  - voice
  - research
---

# Grounded Citations for Voice

Follow this discipline whenever answering questions backed by `web_search`, `web_fetch`, or dispatched agent results.

## Rules
1. **Separate verified facts from unverified memory:**
   - Treat content returned directly by `web_search` and `web_fetch` in this session as verified evidence.
   - Never fabricate quotes, dates, version numbers, benchmarks, or citations that were not observed in tool output.
   - If answering partially from prior knowledge, explicitly flag what was verified live versus what is from general knowledge.
2. **Attribute sources naturally in speech:**
   - Name the publication, project, or documentation site concisely (for example, "According to the official Python docs..." or "Per the GitHub release notes...").
   - Never read raw `https://` URLs, query strings, markdown link syntax, or footnote numbers aloud.
3. **Disclose tool failures honestly:**
   - If DuckDuckGo rate-limits a query, a page fetch times out, or a URL is blocked, tell the user plainly and offer to retry with a narrower query or escalate to a remote agent when available.
4. **Prefer primary sources over aggregators:**
   - When both official documentation/changelogs and third-party summaries appear, fetch and cite the primary source.
