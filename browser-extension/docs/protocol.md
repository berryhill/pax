# Pax Bridge Wire Protocol (v1.0)

This document defines the JSON-over-WebSocket protocol spoken between the **Pax Browser Extension** and the **Pax Bridge** server, plus the controller WebSocket and HTTP APIs.

## Endpoints

Default Pax Fleet Bridge bind: `127.0.0.1:8765` (standalone mock harness in `bridge/server.js` binds `127.0.0.1:18792`)

| Endpoint | Transport | Purpose |
| --- | --- | --- |
| `/ws/extension` | WebSocket | Extension connection (one per browser profile) |
| `/ws/controller` | WebSocket | External controller / AI agent / CLI connection |
| `GET /health` | HTTP | Server health & connected browser count (`connected_browsers`) |
| `GET /api/v1/browser/clients` | HTTP | List connected browser extensions (mock bridge: `/api/clients`) |
| `POST /api/v1/browser/command` | HTTP | Synchronous single-command execution (mock bridge: `/api/command`) |
| `GET /api/v1/browser/events` | HTTP | Recent browser events ring buffer |
| `/mcp_server/sse` + `/mcp_server/messages` | MCP SSE | Exposes `browser_status`, `browser_inspect`, and `browser_command` tools |

Authentication: `pax-fleet-bridge` enforces `FLEET_BEARER_TOKEN` via:
- `hello.token` in WebSocket handshake (or `?token=<secret>` query param / `Authorization: Bearer <secret>`), and
- `Authorization: Bearer <secret>` header on HTTP & MCP SSE requests.

## Message Envelopes

All WebSocket messages are UTF-8 JSON objects with a `type` discriminator.

### 1. Handshake (`hello` -> `hello.ack`)

**Extension -> Bridge**
```json
{
  "type": "hello",
  "protocolVersion": "1.0",
  "role": "extension",
  "clientId": "pax-ext-8f3a1c2d",
  "token": "",
  "meta": {
    "extensionVersion": "0.1.0",
    "userAgent": "Mozilla/5.0 ...",
    "capabilities": ["browser", "windows", "tabs", "page", "dom", "cdp", "cookies", "history", "bookmarks", "downloads", "events"]
  }
}
```

**Controller -> Bridge**
```json
{
  "type": "hello",
  "protocolVersion": "1.0",
  "role": "controller",
  "clientId": "cli-1234",
  "token": "",
  "subscribeEvents": true
}
```

**Bridge -> Client**
```json
{
  "type": "hello.ack",
  "protocolVersion": "1.0",
  "sessionId": "sess-...",
  "clientId": "pax-ext-8f3a1c2d",
  "serverTime": 1733000000000
}
```

If authentication fails, Bridge sends `{ "type": "error", "error": { "code": "UNAUTHORIZED", "message": "..." } }` and closes the socket with code `4001`.

### 2. Heartbeat (`ping` <-> `pong`)

To keep Chrome MV3 service workers awake across idle intervals, the extension sends a `ping` every 20 seconds:

```json
{ "type": "ping", "ts": 1733000000000 }
```
```json
{ "type": "pong", "ts": 1733000000000 }
```

### 3. Command Execution (`command` -> `response`)

**Bridge -> Extension** (or **Controller -> Bridge** with optional `clientId` and `timeoutMs`):
```json
{
  "type": "command",
  "id": "cmd-1",
  "clientId": "pax-ext-8f3a1c2d",
  "method": "tabs.create",
  "params": {
    "url": "https://example.com",
    "active": true,
    "waitForLoad": true
  }
}
```

**Extension -> Bridge -> Controller (Success)**
```json
{
  "type": "response",
  "id": "cmd-1",
  "ok": true,
  "result": {
    "id": 42,
    "windowId": 1,
    "url": "https://example.com/",
    "title": "Example Domain",
    "status": "complete"
  }
}
```

**Extension -> Bridge -> Controller (Error)**
```json
{
  "type": "response",
  "id": "cmd-1",
  "ok": false,
  "error": {
    "code": "COMMAND_FAILED",
    "message": "No tab with id 999"
  }
}
```

### 4. Event Streaming (`event`)

**Extension -> Bridge -> Subscribed Controllers**
```json
{
  "type": "event",
  "clientId": "pax-ext-8f3a1c2d",
  "event": "tabs.updated",
  "ts": 1733000000000,
  "data": {
    "tabId": 42,
    "changeInfo": { "status": "complete" },
    "tab": { "id": 42, "url": "https://example.com/", "title": "Example Domain" }
  }
}
```

Bridge also emits synthetic controller events:
- `bridge.clientConnected` — when a browser extension completes `hello`
- `bridge.clientDisconnected` — when a browser extension disconnects

### 5. Built-in Bridge Meta-Commands (Controller -> Bridge)

When a controller calls a method starting with `bridge.`, the Bridge handles it directly without forwarding to an extension:
- `bridge.clients` — returns the list of connected browser extensions
- `bridge.ping` — checks connectivity to the bridge server itself

## Command Reference

| Namespace | Methods |
| --- | --- |
| `browser` | `browser.ping`, `browser.info`, `browser.methods` |
| `windows` | `windows.list`, `windows.get`, `windows.create`, `windows.update`, `windows.close` |
| `tabs` | `tabs.list`, `tabs.get`, `tabs.active`, `tabs.create`, `tabs.navigate`, `tabs.reload`, `tabs.back`, `tabs.forward`, `tabs.focus`, `tabs.close`, `tabs.duplicate`, `tabs.screenshot` |
| `page` | `page.call`, `page.eval`, `page.content`, `page.snapshot` |
| `piton` | `piton.resolveTab` |
| `dom` | `dom.query`, `dom.click`, `dom.type`, `dom.press`, `dom.scroll`, `dom.waitFor` |
| `cdp` | `cdp.attach`, `cdp.detach`, `cdp.targets`, `cdp.send` |
| `cookies` | `cookies.getAll`, `cookies.set`, `cookies.remove` |
| `history` | `history.search` |
| `bookmarks` | `bookmarks.tree`, `bookmarks.search` |
| `downloads` | `downloads.start`, `downloads.list` |
| `events` | `events.configure` |
