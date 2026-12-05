# Granola Pax Skill Setup & Configuration

Pax supports reading, searching, and asking questions about **Granola** meeting notes through the bundled `granola` skill (`bridge/skills/granola/SKILL.md`) using a two-tier model:

- **Tier A (Zero-Config Chrome Browser Control):** Works immediately with any shared or signed-in `notes.granola.ai` link in Chrome via Pax's existing `browser_status`, `browser_inspect`, and `browser_command` tools.
- **Tier B (Optional Official Granola MCP & REST API):** Enables workspace-wide meeting search and full verbatim transcripts without an open Chrome tab.

---

## Tier A — Zero-Config Chrome Browser Control (`notes.granola.ai`)

No Granola credentials, API keys, or MCP changes are required.

### Prerequisites
1. Run `pax-fleet-bridge` as usual.
2. Connect the Pax Bridge Chrome extension (`browser-extension/`) in Chrome.
3. Open a Granola note (`https://notes.granola.ai/...`) or share the link with Pax in voice/chat.

### What Tier A Can Do
- Read the meeting title, attendees, summarized notes, decisions, and action items from the live `notes.granola.ai` DOM.
- Read inline hover transcript snippets exposed on the page.
- Submit follow-up questions to **Granola Chat** ("Ask Granola") on the page and summarize Granola's response concisely.

### Web / Shared-Link Caveat
- Shared `notes.granola.ai` links typically expose summarized notes and hover transcript snippets rather than the full verbatim transcript. For full word-for-word transcripts across your workspace history, use the signed-in Granola app or enable **Tier B** below.

---

## Tier B — Official Granola MCP & API Integration (Optional)

Tier B is **disabled by default** so zero-config Pax installations stay fast and error-free. Enable either Option 1 (Official OAuth MCP) or Option 2 (REST API key) depending on your Granola plan and workflow.

### Option 1: Official Granola Remote OAuth MCP (`https://mcp.granola.ai/mcp`)

Granola provides an official hosted Streamable HTTP MCP server using browser-based OAuth (Dynamic Client Registration):

- **Endpoint:** `https://mcp.granola.ai/mcp`
- **Plan caveat:** Searching and listing meeting notes works with Granola MCP; full transcript tools (`get_note_transcript` / `get_meeting_transcript`) require a **paid Granola plan**.

#### Enabling in Pax Bridge (`bridge/mcp_servers.json`)
`bridge/mcp_servers.json` ships with a pre-wired, disabled `granola` entry using `mcp-remote`:

```json
{
  "mcpServers": {
    "granola": {
      "command": "npx",
      "args": ["-y", "mcp-remote", "https://mcp.granola.ai/mcp"],
      "enabled": false,
      "timeoutSec": 30
    }
  }
}
```

To enable it locally without committing personal overrides:
1. Copy `bridge/mcp_servers.json` to a local gitignored path (for example `~/.config/pax/mcp_servers.json`) and set `"enabled": true` on `"granola"`.
2. Point `FLEET_MCP_SERVERS_FILE=~/.config/pax/mcp_servers.json` in your gitignored `bridge/.env`.
3. Restart the bridge (`systemctl --user restart pax-fleet-bridge.service`). On first tool call, `mcp-remote` opens a browser OAuth flow to authorize your Granola account.

You can also connect the same endpoint directly in MCP-native clients (for example Claude Code: `claude mcp add granola --transport http https://mcp.granola.ai/mcp`).

### Option 2: Granola REST API Key (Business / Enterprise Plans)

If you prefer token-based API queries over browser OAuth (available on Granola Business/Enterprise plans):

1. Open the Granola desktop app and go to **Settings → Connectors → API keys**.
2. Click **Create new key**, choose the minimum required read scopes, and copy the key.
3. Add it to your **gitignored** `bridge/.env`:

```env
GRANOLA_API_KEY=grn_your_api_key_here
GRANOLA_API_BASE_URL=https://public-api.granola.ai/v1
```

Requests authenticate with `Authorization: Bearer $GRANOLA_API_KEY` against `https://public-api.granola.ai/v1`.

---

## Security & Privacy Notes

- Never commit `bridge/.env`, personal OAuth tokens, session cookies, or `GRANOLA_API_KEY` to git.
- Pax's `granola` skill follows `browser-control` guardrails: it inspects the page before acting, detaches CDP if escalated, asks for confirmation before editing/sharing/deleting notes, and never reads tokens or credentials aloud.
