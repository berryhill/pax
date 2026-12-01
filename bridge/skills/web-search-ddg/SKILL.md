---
name: web-search-ddg
description: Practical invocation guide for the on-device DuckDuckGo MCP tools (web_search and web_fetch), query refinement, SafeSearch/region options, and rate-limit fallbacks.
tags:
  - duckduckgo
  - ddg-search
  - web-search
  - mcp
  - termux
---

# DuckDuckGo Search MCP (`web_search` & `web_fetch`)

The Voicerr bridge proxies the pure-JavaScript `ddg-mcp-search` server over stdio and exposes two direct, low-latency tools:

- **`web_search(query, max_results?, region?, safesearch?)`**: Runs a DuckDuckGo web search directly on-device.
- **`web_fetch(url)`**: Fetches and extracts readable text from a public `http://` or `https://` URL.

## Best Practices
1. **Keep queries crisp and specific:**
   - Use 3–8 targeted keywords (e.g., `"Android 15 phantom process killer adb command"` rather than a full conversational paragraph).
   - Use `max_results` between 3 and 5 for fast spoken turnaround.
2. **Use `region` and `safesearch` only when helpful:**
   - Pass `region` (such as `us-en`, `uk-en`, `es-es`, or `wt-wt`) when the user asks for local news, pricing, or regional availability.
   - Pass `safesearch` (`strict`, `moderate`, `off`) if explicitly requested.
3. **Follow up with `web_fetch` on public URLs only:**
   - `web_fetch` enforces an SSRF blocklist and rejects loopback (`127.0.0.1`), RFC1918 private LAN IPs, link-local metadata addresses, and Tailscale CGNAT (`100.64.0.0/10`) targets.
   - Only pass public documentation, news, or reference URLs returned by `web_search` or explicitly named by the user.
4. **Handle throttling or empty results gracefully:**
   - If DuckDuckGo returns an empty result or rate-limit error, retry once with simpler keywords.
   - If it still fails or requires JavaScript rendering, explain the issue briefly and offer to dispatch to a remote agent (`remote_hermes` / `hermes`) if reachable.
