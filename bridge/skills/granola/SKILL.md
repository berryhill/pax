---
name: granola
description: Read, search, and ask questions about Granola meeting notes and transcripts using Tier A zero-config Chrome browser control (notes.granola.ai) or Tier B optional official Granola OAuth MCP and API integration.
tags:
  - granola
  - meetings
  - notes
  - transcripts
  - browser
  - chrome
  - mcp
  - voice
  - local-bridge
locality: local-bridge
default_active: false
required_local_tools: []
required_mcp: []
prompt_budget_tier: on-demand
---

# Granola Meeting Notes & Transcripts

Work with Granola meeting notes across two tiers. Choose **Tier A** by default for open or shared `notes.granola.ai` links (zero setup), and use **Tier B** when Granola MCP or API access is configured for workspace-wide search or full verbatim transcripts.

## Choosing Tier A vs. Tier B

- **Use Tier A (Chrome Browser Control)** when:
  - The user shares a `notes.granola.ai` link or already has a Granola note open in Chrome.
  - No Granola MCP server or API key is configured.
  - You want to read summarized notes, inspect hover transcript snippets, or ask a question in on-page **Granola Chat** ("Ask Granola").
- **Use Tier B (Official Granola MCP / REST API)** when:
  - The user asks to search across past meetings, browse meeting folders, or fetch full verbatim transcripts without an open Chrome tab.
  - The optional `granola` MCP server (`https://mcp.granola.ai/mcp`, OAuth) or `GRANOLA_API_KEY` (`https://public-api.granola.ai/v1`) is configured locally.
  - If the user asks for cross-meeting search or full transcripts while Tier B is not configured, explain briefly that Tier A works on open/shared `notes.granola.ai` tabs and point them to `docs/granola-skill.md` to enable Tier B.

## Tier A — Zero-Config Chrome Browser (`notes.granola.ai`)

Follow all `browser-control` safety rules (`browser_status`, `browser_inspect`, `browser_command`):

1. **Verify Browser Connection**: Call `browser_status()` to confirm Chrome is connected and check open tabs for `notes.granola.ai`.
   - If the user provided a `notes.granola.ai` URL that is not open yet, open it with `browser_command(method="tabs.create", params={"url": "<url>", "active": true, "waitForLoad": true})` (or `tabs.navigate` on an existing tab).
   - If Chrome is not connected, ask the user briefly to connect the Pax Bridge Chrome extension.
2. **Inspect Before Acting**: Call `browser_inspect(tab_id=...)` to read the live page title, note content, and real DOM selectors instead of guessing selectors.
3. **Read Notes & Hover Snippets (Banner-Free First)**:
   - Prefer `page.content`, `page.snapshot`, and `dom.query` (no Chrome debugger banner) to extract the meeting title, attendees, summarized notes, decisions, and action items.
   - **Web / shared-link caveat**: Shared `notes.granola.ai` links expose summarized notes and inline hover transcript snippets, whereas full verbatim transcripts are richer in the signed-in Granola app or via Tier B (paid plan). State this clearly if the user asks for word-for-word transcript quotes that are not visible on a shared link.
4. **Ask Granola Chat (Optional)**:
   - When the user asks a follow-up question about the open meeting, inspect the page to locate the **Ask Granola** / Granola Chat input selector.
   - Submit the question with `dom.type({selector, text, pressEnter: true})` (or click the submit button via `dom.click`), wait briefly for the response with `dom.waitFor` or `browser_inspect`, and read back Granola's answer concisely.
5. **CDP Cleanup & Safety**:
   - Escalate to `trusted: true` or CDP only if the page ignores synthetic DOM events; always call `browser_command(method="cdp.detach", params={"tabId": tabId})` when finished so Chrome dismisses the debugger banner.
   - Ask for explicit verbal confirmation before editing, sharing, exporting, or deleting any Granola note.
   - Never read OAuth tokens, session cookies, API keys, or private credentials aloud.

## Tier B — Official Granola MCP & API (Optional)

- **Official Remote OAuth MCP (`https://mcp.granola.ai/mcp`)**:
  - When enabled in `bridge/mcp_servers.json` (`granola` entry via `mcp-remote`) or attached to an MCP-capable agent (`hermes` / `agy`), use Granola's MCP tools (`list_notes` / `get_meetings`, `get_note`, `search_transcripts` / `query_granola_meetings`, `get_note_transcript` / `get_meeting_transcript`) to search history and pull full transcripts directly without a browser tab.
  - Note: Full transcript tools require a paid Granola plan.
- **Granola REST API (`https://public-api.granola.ai/v1`)**:
  - For Business/Enterprise workspaces using a personal API key (`Settings -> Connectors -> API keys`), read `GRANOLA_API_KEY` from the local gitignored `bridge/.env` (never hardcode or echo the key) and pass `Authorization: Bearer $GRANOLA_API_KEY`.

## Voice & Chat Response Style

- Summarize meeting takeaways, decisions, owners, and answers in 2–4 plain spoken sentences.
- Never read raw URLs, CSS selectors, JSON payloads, tool names, or tokens aloud.
