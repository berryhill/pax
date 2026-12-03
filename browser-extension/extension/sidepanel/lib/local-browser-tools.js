import { coerceMcpToolArguments, sanitizeMcpToolsForGemini } from './mcp-client.js';

/**
 * Local fallback MCP tool definitions matching pax-fleet-bridge's BROWSER_TOOLS
 * so the Chrome Side Panel ALWAYS has direct browser control (tabs, navigation,
 * DOM inspection/click/type, screenshots, etc.) even if Pax Fleet Bridge MCP SSE
 * or Extension WS is temporarily disconnected.
 */
export const LOCAL_BROWSER_MCP_TOOLS = Object.freeze([
  {
    name: 'browser_status',
    description:
      'List open tabs in this Chrome browser and report browser extension readiness.',
    inputSchema: {
      type: 'object',
      properties: {
        include_tabs: {
          type: 'boolean',
          description: 'If true (default), also fetch the open tabs list from the browser.',
        },
      },
    },
  },
  {
    name: 'browser_inspect',
    description:
      'Read the active (or specified) browser tab in one call: returns title, URL, visible text excerpt, and interactive DOM elements with selectors for clicking or typing.',
    inputSchema: {
      type: 'object',
      properties: {
        tab_id: {
          type: 'integer',
          description: 'Optional numeric Chrome tab ID; omit to inspect the active tab.',
        },
        max_elements: {
          type: 'integer',
          description: 'Optional max interactive DOM elements to include (default 60).',
        },
        max_text_chars: {
          type: 'integer',
          description: 'Optional max visible text characters to include (default 6000).',
        },
      },
    },
  },
  {
    name: 'browser_command',
    description:
      "Execute any full-control command directly on this Chrome browser. Supports tabs.* (list, active, create, navigate, reload, back, forward, focus, close, screenshot), windows.* (list, create, update, close), page.* (content, snapshot, eval), dom.* (query, click, type, press, scroll, waitFor), cdp.* (attach, detach, targets, send), cookies.* (getAll, set, remove), history.search, bookmarks.*, downloads.*, and browser.methods.",
    inputSchema: {
      type: 'object',
      properties: {
        method: {
          type: 'string',
          description:
            "Extension command method (e.g. 'tabs.create', 'tabs.navigate', 'tabs.list', 'dom.click', 'dom.type', 'page.eval', 'tabs.screenshot').",
        },
        params: {
          type: 'object',
          description:
            "Method parameters object (e.g. {'url': 'https://example.com', 'active': true}).",
        },
      },
      required: ['method'],
    },
  },
]);

export const LOCAL_BROWSER_TOOL_NAMES = new Set(LOCAL_BROWSER_MCP_TOOLS.map((t) => t.name));

/**
 * Merge MCP tools from pax-fleet-bridge with local browser control tools so
 * browser_status / browser_inspect / browser_command are ALWAYS available to Gemini.
 */
export function buildEffectiveGeminiTools(mcpRawTools = []) {
  const merged = Array.isArray(mcpRawTools) ? mcpRawTools.slice() : [];
  const existingNames = new Set(
    merged.map((t) => (t && typeof t.name === 'string' ? t.name.trim() : '')).filter(Boolean)
  );

  for (const localTool of LOCAL_BROWSER_MCP_TOOLS) {
    if (!existingNames.has(localTool.name)) {
      merged.push(localTool);
    }
  }

  return sanitizeMcpToolsForGemini(merged);
}

/**
 * Execute `browser_status`, `browser_inspect`, or `browser_command` directly
 * against the extension's background service worker `commandRouter`.
 */
export async function executeLocalBrowserTool(name, rawArgs = {}, sendBgAction) {
  const toolDef = LOCAL_BROWSER_MCP_TOOLS.find((t) => t.name === name);
  if (!toolDef) {
    throw new Error(`Unknown local browser tool: ${name}`);
  }
  const args = coerceMcpToolArguments(toolDef.inputSchema, rawArgs);

  const runCmd = async (method, params = {}) => {
    const res = await sendBgAction('executeLocalCommand', { method, params });
    if (res?.error) {
      throw new Error(res.error);
    }
    return res?.result;
  };

  if (name === 'browser_status') {
    const includeTabs = args.include_tabs !== false;
    const info = await runCmd('browser.info', {});
    const tabs = includeTabs ? await runCmd('tabs.list', {}) : undefined;
    const response = {
      connected: true,
      via: 'local_extension',
      extension: info,
      ...(tabs !== undefined ? { tabCount: tabs.length, tabs } : {}),
    };
    return { response, text: JSON.stringify(response), isError: false };
  }

  if (name === 'browser_inspect') {
    const tabParams = args.tab_id !== undefined ? { tabId: Number(args.tab_id) } : {};
    const tab = args.tab_id !== undefined
      ? await runCmd('tabs.get', tabParams)
      : await runCmd('tabs.active', {});
    const maxElements = Number(args.max_elements ?? 60);
    const maxTextChars = Number(args.max_text_chars ?? 6000);
    const [snapshot, content] = await Promise.all([
      runCmd('page.snapshot', { tabId: tab.id, maxElements }).catch(() => null),
      runCmd('page.content', { tabId: tab.id, maxChars: maxTextChars }).catch(() => null),
    ]);
    const response = {
      via: 'local_extension',
      tab,
      title: snapshot?.title || content?.title || tab.title,
      url: snapshot?.url || content?.url || tab.url,
      text: String(content?.text || '').slice(0, maxTextChars),
      elements: snapshot?.elements || [],
    };
    return { response, text: JSON.stringify(response), isError: false };
  }

  if (name === 'browser_command') {
    const method = String(args.method || '').trim();
    if (!method) {
      throw new Error("browser_command requires a non-empty 'method'");
    }
    const params =
      args.params && typeof args.params === 'object' && !Array.isArray(args.params)
        ? args.params
        : {};
    const result = await runCmd(method, params);
    const response = {
      ok: true,
      via: 'local_extension',
      method,
      result,
    };
    return { response, text: JSON.stringify(response), isError: false };
  }

  throw new Error(`Unsupported local browser tool: ${name}`);
}
