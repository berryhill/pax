---
name: browser-control
description: Control a connected Chrome browser via Pax Bridge MCP tools (browser_status, browser_inspect, browser_command) for tabs, navigation, DOM inspection, clicking, typing, screenshots, and Chrome DevTools Protocol automation.
tags:
  - browser
  - chrome
  - tabs
  - dom
  - cdp
  - automation
  - screenshot
  - web
  - voice
  - local-bridge
locality: local-bridge
default_active: false
required_local_tools: []
required_mcp: []
prompt_budget_tier: on-demand
---

# Live Browser Control (Pax Chrome Extension)

Control the user's live Chrome browser directly through the Pax Fleet Bridge MCP tools (`browser_status`, `browser_inspect`, `browser_command`):

1. **Verify Connection First**: Call `browser_status()` to check `connected` and list open tabs. If no browser is connected, briefly ask the user to connect the Pax Bridge extension in Chrome.
2. **Inspect Before Acting**: Call `browser_inspect(tab_id?)` before clicking or typing so you read the live page title, text excerpt, and real CSS selectors instead of guessing selectors.
3. **Prefer Banner-Free Commands First**:
   - **Tabs & Windows**: `tabs.list`, `tabs.active`, `tabs.create({url, active: true, waitForLoad: true})`, `tabs.navigate({tabId?, url, waitForLoad: true})`, `tabs.reload`, `tabs.back`, `tabs.forward`, `tabs.focus`, `tabs.close`, `windows.list`, `windows.create`.
   - **DOM Actions** (via `chrome.scripting`, no debugger banner): `dom.query`, `dom.click({selector})`, `dom.type({selector, text, clear?, pressEnter?})`, `dom.scroll`, `dom.waitFor`, `page.content`, `page.snapshot`.
   - **Browser Data**: `history.search`, `bookmarks.tree`, `bookmarks.search`, `downloads.list`, `cookies.getAll`.
4. **Escalate to CDP Only When Needed**:
   - Pass `trusted: true` to `dom.click` or `dom.type` if a site ignores synthetic events.
   - Use `dom.press({key, modifiers?})` for keyboard shortcuts, `page.eval({expression})` for JS evaluation, `tabs.screenshot({format: "png", fullPage?})` to save a screenshot on the bridge host, or `cdp.send({cdpMethod, cdpParams})` for raw Chrome DevTools Protocol calls.
   - **Clean up when done**: After using CDP on a tab, call `browser_command(method="cdp.detach", params={"tabId": tabId})` (or `{"all": true}`) so Chrome dismisses the debugger banner.
5. **Confirm Sensitive or Irreversible Actions**:
   - Always ask for explicit verbal confirmation before clicking checkout/purchase buttons, submitting account or financial forms, sending emails/messages/posts, deleting items, logging out, modifying cookies (`cookies.set`/`cookies.remove`), or triggering file downloads (`downloads.start`).
   - Never read passwords, tokens, session cookies, or private credentials aloud.
6. **Speak Concisely**: Summarize what is on screen or what you did in 2–4 plain spoken sentences; never read raw CSS selectors, URLs, tool names, or JSON aloud.
