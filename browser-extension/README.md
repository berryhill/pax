# Pax Browser Extension (PoC)

A zero-build Chrome Manifest V3 browser extension that connects directly to the **Pax Fleet Bridge** (`../bridge`, default port `8765`) so Pax voice sessions, fleet agents (`agy`, Hermes), and CLI tools have full control over the browser where the extension is installed.

## Architecture

```
┌───────────────────────────┐        WebSocket         ┌──────────────────────────────────┐
│  Chrome / Chromium MV3    │◄────────────────────────►│  Pax Fleet Bridge (port 8765)    │
│  Pax Extension            │  ws://.../ws/extension   │  ../bridge (FastAPI)             │
│                           │  FLEET_BEARER_TOKEN      │                                  │
│  • Extension APIs         │  heartbeat + reconnect   │  • /ws/extension  (browser)      │
│    (tabs, windows,        │                          │  • /ws/controller (CLI/SDK)      │
│     scripting, cookies,   │                          │  • /api/v1/browser/* (REST)      │
│     history, bookmarks)   │                          │  • /mcp_server/sse  (MCP tools:  │
│  • chrome.debugger (CDP)  │                          │     browser_status,              │
│    (Runtime.evaluate,     │                          │     browser_inspect,             │
│     Input.*, Page.*,      │                          │     browser_command)             │
│     DOM.*, Network.*, …)  │                          └───────────────┬──────────────────┘
└───────────────────────────┘                                          ▼
                                                       Pax Android Voice / agy / Hermes / CLI
```

### Hybrid Control Model
- **Zero-banner Extension APIs & Scripting** (`tabs.*`, `windows.*`, `page.content`, `page.snapshot`, `dom.query`, `dom.click`, `dom.type`, `dom.scroll`, `dom.waitFor`, `cookies.*`, `history.*`, `bookmarks.*`, `downloads.*`) work without attaching Chrome's debugger banner.
- **Full Chrome DevTools Protocol via `chrome.debugger`** (`cdp.attach`, `cdp.detach`, `cdp.targets`, `cdp.send`, `page.eval`, `dom.press`, `dom.click` with `trusted: true`, `dom.type` with `trusted: true`, and full-page `tabs.screenshot`) unlocks complete browser automation including trusted hardware-level input events, CSP-bypassing JS evaluation, network/DOM inspection, and full-page screenshots.

## Quick Start (Connecting to Pax Fleet Bridge)

### 1. Run `pax-fleet-bridge`
Start the Pax Fleet Bridge on port `8765` (`../bridge/start.sh`).

### 2. Load the Unpacked Extension in Chrome
1. Open `chrome://extensions`
2. Enable **Developer mode** (top right)
3. Click **Load unpacked** and select `browser-extension/extension/`
4. Click the **Pax Bridge Control** toolbar icon:
   - Set **Pax Bridge WebSocket URL** to `ws://127.0.0.1:8765/ws/extension` (or `ws://<tailscale-ip>:8765/ws/extension` for a remote bridge)
   - Paste your `FLEET_BEARER_TOKEN` from `../bridge/.env`
   - Click **Save** and **Connect** — the badge turns green (`ON`)

### Updating Without Losing Credentials
- `extension/manifest.json` pins a deterministic public `"key"` so Chrome assigns the **same Extension ID** across unpacked folder paths and release zip updates (preventing Chrome from creating a blank storage bucket on version/directory changes).
- Bridge tokens, paired bridges, Gemini API key, and Ed25519 device identity automatically mirror to `chrome.storage.sync` (configurable in **Bridge → Credential Sync & Backup**) and auto-recover if `chrome.storage.local` is cleared on reinstall.
- For Chrome profiles without Google Sync (or moving across browsers), use **Export Backup / Restore Backup** in **Bridge → Credential Sync & Backup**.

### 3. Control Your Browser

**Via Pax Voice / MCP Tools** (`browser_status`, `browser_inspect`, `browser_command`, plus the bundled `browser-control` skill) automatically exposed on `/mcp_server/sse`.

**Via Interactive CLI / One-Shot Commands** (Node.js 22+, zero npm installs):
```bash
export FLEET_BEARER_TOKEN="<token from ../bridge/.env>"

# Interactive REPL
npm run cli

# One-shot commands
node bridge/cli.js clients
node bridge/cli.js call tabs.list
node bridge/cli.js call tabs.create '{"url":"https://example.com","active":true,"waitForLoad":true}'
node bridge/cli.js call page.eval '{"expression":"document.title"}'
node bridge/cli.js screenshot out.png --full
node bridge/cli.js demo https://example.com
node bridge/cli.js events
```

**Via Pax Fleet Bridge REST API (`curl`):**
```bash
curl -H "Authorization: Bearer $FLEET_BEARER_TOKEN" \
  http://127.0.0.1:8765/api/v1/browser/clients

curl -X POST http://127.0.0.1:8765/api/v1/browser/command \
  -H "Authorization: Bearer $FLEET_BEARER_TOKEN" \
  -H 'Content-Type: application/json' \
  -d '{"method":"tabs.list","params":{}}'
```

**Optional Standalone Mock Bridge (offline PoC testing without `../bridge`):**
```bash
npm run bridge:mock   # listens on ws://127.0.0.1:18792/ws/extension
```

## Running Tests

```bash
# Unit & standalone mock bridge integration tests
npm test

# End-to-end test with real Chrome + standalone mock bridge
npm run test:e2e

# End-to-end test with real Chrome + real Python Pax Fleet Bridge (WS + REST + MCP SSE)
npm run test:e2e:pax

# Everything
npm run test:all
```

## Project Layout

- `extension/` — Unpacked Chrome MV3 extension (zero build step)
  - `manifest.json` — MV3 manifest & permissions
  - `config.json` — Default bridge URL/token (overridden by popup settings in `chrome.storage.local`)
  - `background.js` — Service worker entry point & popup bridge
  - `lib/protocol.js` — Message types, envelopes, error codes
  - `lib/bridge-client.js` — WebSocket client with auto-reconnect, exponential backoff, 20s MV3 keepalive ping, and `chrome.alarms` watchdog
  - `lib/cdp-manager.js` — `chrome.debugger` attachment & CDP command lifecycle
  - `lib/command-router.js` — All browser control handlers (`browser.*`, `windows.*`, `tabs.*`, `page.*`, `dom.*`, `cdp.*`, `cookies.*`, `history.*`, `bookmarks.*`, `downloads.*`, `events.*`)
  - `lib/event-forwarder.js` — Streams tabs, windows, navigation, and CDP events to Pax Bridge
  - `popup/` — Dark-mode extension popup for config, live status, CDP detach controls, and activity log
- `bridge/` — Local mock Pax Bridge server, Node SDK (`PaxBridgeClient`), and CLI/REPL
- `docs/protocol.md` — Wire protocol specification
- `test/` — Unit, integration, and real-Chrome end-to-end tests
