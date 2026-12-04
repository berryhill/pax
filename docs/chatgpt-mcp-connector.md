# Connecting ChatGPT to Your Pax Bridge (Self-Hosted MCP + OAuth 2.1)

Connect **ChatGPT** (web, desktop, and mobile) directly to your own **`pax-fleet-bridge`** with zero central cloud servers storing or relaying your conversations.

## Overview

`pax-fleet-bridge` includes an opt-in **Streamable HTTP MCP** endpoint (`POST /mcp`) protected by a built-in **OAuth 2.1 + PKCE (`S256`) + RFC 9728 + DCR/CIMD** server:

- **Disabled by default** (`FLEET_OAUTH_ENABLED=0`).
- **Single-owner consent gate:** `/oauth/authorize` requires a short-lived, single-use approval code minted locally via `pax-bridge oauth connect`.
- **Least-privilege scopes:**
  - `pax:read` (default) — `search`, `fetch`, `recall_memory`, `search_chatgpt_history`, `get_chatgpt_conversation`, `list_sessions`
  - `pax:write` (opt-in) — adds `remember_fact` and `log_chatgpt_summary` (tagged `source="chatgpt"` so Pax on phone/glasses/Chrome sees recent ChatGPT activity in `Other channels`)
  - `pax:agents` (opt-in) — adds `list_agents`, `dispatch_task`, `check_status`
- **Hard-denied over external OAuth:** bridge updates, runtime config changes, browser control (`browser_*`), `forget_memory`, and all non-`/mcp` REST routes.

---

## 1. Enable OAuth 2.1 on Your Bridge

Add to `bridge/.env` (replace with your own HTTPS tunnel hostname):

```env
FLEET_OAUTH_ENABLED=1
FLEET_OAUTH_PUBLIC_URL=https://<your-host>.<your-tailnet>.ts.net
```

Restart your bridge service:

```bash
systemctl --user restart pax-fleet-bridge.service
```

---

## 2. Expose Your Bridge over HTTPS

ChatGPT connects from OpenAI's cloud over public HTTPS.

### Option A: Tailscale Funnel (fastest — automatic TLS)

```bash
tailscale funnel --bg 8765
```

*(Tip: Because `pax-fleet-bridge` fails closed on loopback auth whenever forwarding headers or `FLEET_OAUTH_ENABLED=1` are set, unauthenticated public requests to bridge REST routes are rejected with `401`. If you run a reverse proxy like Caddy or nginx in front of Funnel/Tunnel, you can further restrict public exposure to `/mcp`, `/.well-known/*`, and `/oauth/*` only.)*

### Option B: Cloudflare Tunnel

Point a Cloudflare Tunnel HTTPS hostname to `http://127.0.0.1:8765` and set `FLEET_OAUTH_PUBLIC_URL=https://<your-tunnel-hostname>`.

Verify discovery metadata resolves over HTTPS:

```bash
curl -sf "$FLEET_OAUTH_PUBLIC_URL/.well-known/oauth-protected-resource/mcp"
curl -sf "$FLEET_OAUTH_PUBLIC_URL/.well-known/oauth-authorization-server"
```

---

## 3. Mint a One-Time Approval Code

On your bridge host, mint a 5-minute single-use approval code with the scopes you want to grant:

```bash
cd bridge
uv run pax-bridge oauth connect --scopes pax:read,pax:write
```

---

## 4. Add Custom MCP Connector in ChatGPT

1. In ChatGPT, enable **Developer Mode** under **Settings → Connectors / Apps**.
2. Click **Add custom MCP server**.
3. Enter your bridge endpoint URL:
   ```text
   https://<your-host>.<your-tailnet>.ts.net/mcp
   ```
4. Select **OAuth** authentication and continue.
5. On your bridge's consent screen, paste the **Bridge Approval Code** (`PAX-XXXX-XXXX-XXXX`) from step 3, confirm the checked scopes, and click **Approve**.

---

## 5. Managing & Revoking Connections

```bash
# List active OAuth connector tokens
uv run pax-bridge oauth list --active-only

# Revoke a token or client immediately
uv run pax-bridge oauth revoke <token_id_or_client_id>
```

## Importing Past ChatGPT History Locally

To make past ChatGPT conversations searchable by both Pax and ChatGPT right away:

```bash
uv run pax-bridge import-chatgpt ~/Downloads/chatgpt-export.zip
```
