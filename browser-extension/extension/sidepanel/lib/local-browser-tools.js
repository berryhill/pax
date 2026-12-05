import { coerceMcpToolArguments, sanitizeMcpToolsForGemini } from './mcp-client.js';

const PITON_ACTION_SCHEMA_DESC =
  'Piton modeling action JSON object (mm). Supports {"type":"steps","steps":[...]}, {"type":"feature","profiles":[...],"command":{...}}, {"type":"editProfile","profile":{...}}, {"type":"editFeature","command":{...}}, {"type":"deleteFeature","featureId":"..."}, {"type":"plate",...}, {"type":"editExtrude",...}.';

/**
 * Local fallback MCP tool definitions matching pax-fleet-bridge's BROWSER_TOOLS
 * and PITON_TOOLS so the Chrome Side Panel ALWAYS has direct browser & Piton CAD
 * control even if Pax Fleet Bridge MCP SSE or Extension WS is temporarily offline.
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
      "Execute any full-control command directly on this Chrome browser. Supports tabs.* (list, active, create, navigate, reload, back, forward, focus, close, screenshot), windows.* (list, create, update, close), page.* (call, content, snapshot, eval), piton.resolveTab, dom.* (query, click, type, press, scroll, waitFor), cdp.* (attach, detach, targets, send), cookies.* (getAll, set, remove), history.search, bookmarks.*, downloads.*, and browser.methods.",
    inputSchema: {
      type: 'object',
      properties: {
        method: {
          type: 'string',
          description:
            "Extension command method (e.g. 'tabs.create', 'tabs.navigate', 'tabs.list', 'dom.click', 'dom.type', 'page.call', 'page.eval', 'tabs.screenshot').",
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
  {
    name: 'piton_inspect',
    description:
      'Inspect the active Piton CAD workspace/part via window.pitonBridge (zero debugger banner): returns route, project, active part, revision history, feature tree, resolved hole centers, cap/side face supports, manual draft status, and pending preview. Optionally captures a 3D viewport screenshot.',
    inputSchema: {
      type: 'object',
      properties: {
        tab_id: {
          type: 'integer',
          description: 'Optional Chrome tab ID hosting Piton.',
        },
        auto_open: {
          type: 'boolean',
          description:
            'If true (default) and no Piton tab is open while Chrome is the active focused window, open Piton in the active window.',
        },
        include_screenshot: {
          type: 'boolean',
          description: 'If true, also capture the 3D viewport image for visual inspection (default false).',
        },
        camera_preset: {
          type: 'string',
          enum: ['iso', 'front', 'top', 'fit', 'reset'],
          description: 'Optional camera preset before capturing a screenshot.',
        },
      },
    },
  },
  {
    name: 'piton_create_part',
    description:
      'Create a new Piton CAD Part (auto-creating or reusing a Project if needed) via window.pitonBridge with zero debugger banner. Optionally supply an initial modeling action to immediately stage a live 3D preview and capture a viewport screenshot.',
    inputSchema: {
      type: 'object',
      properties: {
        name: {
          type: 'string',
          description: 'Name for the new Part (e.g. "Mounting Plate").',
        },
        project_name: {
          type: 'string',
          description: 'Optional project name to reuse or create when starting from /projects.',
        },
        project_id: {
          type: 'string',
          description: 'Optional existing project UUID.',
        },
        action: {
          type: 'object',
          description: `Optional initial modeling action to preview immediately on the new Part. ${PITON_ACTION_SCHEMA_DESC}`,
        },
        include_screenshot: {
          type: 'boolean',
          description: 'When action is provided, capture an isometric 3D viewport screenshot (default true).',
        },
        tab_id: {
          type: 'integer',
          description: 'Optional Chrome tab ID hosting Piton.',
        },
        auto_open: {
          type: 'boolean',
          description: 'Auto-open Piton in the active focused Chrome window if no Piton tab exists (default true).',
        },
      },
      required: ['name'],
    },
  },
  {
    name: 'piton_preview',
    description:
      'Evaluate a typed Piton CAD modeling action (feature, editProfile, editFeature, deleteFeature, steps, plate, editExtrude) off-screen and stage a live uncommitted 3D preview in Piton with zero debugger banner. Returns exact bounding box, volume, triangle count, feature IDs, proposalKey, and a 3D viewport screenshot. Never silently commits.',
    inputSchema: {
      type: 'object',
      properties: {
        action: {
          type: 'object',
          description: PITON_ACTION_SCHEMA_DESC,
        },
        expected_revision_id: {
          type: 'string',
          description: 'Optional expected current revision pointer for optimistic concurrency check.',
        },
        include_screenshot: {
          type: 'boolean',
          description: 'Capture a 3D viewport screenshot after staging the preview (default true).',
        },
        camera_preset: {
          type: 'string',
          enum: ['iso', 'front', 'top', 'fit', 'reset'],
          description: 'Camera preset before capturing screenshot (default "iso").',
        },
        tab_id: {
          type: 'integer',
          description: 'Optional Chrome tab ID hosting Piton.',
        },
      },
      required: ['action'],
    },
  },
  {
    name: 'piton_commit',
    description:
      'Explicitly commit a previously previewed Piton CAD candidate into immutable SQLite/OPFS revision history using the exact proposal_key returned by piton_preview or piton_create_part.',
    inputSchema: {
      type: 'object',
      properties: {
        proposal_key: {
          type: 'string',
          description: 'Exact proposalKey returned by piton_preview or piton_create_part.',
        },
        tab_id: {
          type: 'integer',
          description: 'Optional Chrome tab ID hosting Piton.',
        },
      },
      required: ['proposal_key'],
    },
  },
  {
    name: 'piton_cancel',
    description:
      'Discard the current uncommitted Piton CAD preview and restore the committed revision without mutating history.',
    inputSchema: {
      type: 'object',
      properties: {
        proposal_key: {
          type: 'string',
          description: 'Optional proposalKey to verify before cancelling.',
        },
        tab_id: {
          type: 'integer',
          description: 'Optional Chrome tab ID hosting Piton.',
        },
      },
    },
  },
  {
    name: 'piton_camera',
    description:
      'Adjust the Piton 3D viewport camera (iso, front, top, fit, reset, roll) and optionally capture a viewport screenshot with zero Chrome debugger banner.',
    inputSchema: {
      type: 'object',
      properties: {
        preset: {
          type: 'string',
          enum: ['iso', 'front', 'top', 'fit', 'reset', 'roll'],
          description: 'Camera preset or action.',
        },
        capture: {
          type: 'boolean',
          description: 'Capture a JPEG viewport screenshot after moving the camera (default true).',
        },
        tab_id: {
          type: 'integer',
          description: 'Optional Chrome tab ID hosting Piton.',
        },
      },
      required: ['preset'],
    },
  },
]);

export const LOCAL_BROWSER_TOOL_NAMES = new Set(LOCAL_BROWSER_MCP_TOOLS.map((t) => t.name));

/**
 * Parse a `data:image/...;base64,...` dataUrl into `{ mimeType, data }`.
 */
export function parseImageDataUrl(dataUrl) {
  if (typeof dataUrl !== 'string') return null;
  const match = dataUrl.match(/^data:(image\/[a-zA-Z0-9.+-]+);base64,(.+)$/);
  if (!match) return null;
  return { mimeType: match[1], data: match[2] };
}

/**
 * Strip raw base64/dataUrl blobs from screenshot objects while extracting
 * `{ mimeType, data }` frames for multimodal model injection.
 */
function stripScreenshotPayload(rawShot, imagesOut) {
  if (!rawShot || typeof rawShot !== 'object') return rawShot;
  const parsed =
    parseImageDataUrl(rawShot.dataUrl) ||
    (typeof rawShot.data === 'string' && rawShot.data.length > 64
      ? {
          mimeType: rawShot.mimeType || (rawShot.format === 'jpeg' ? 'image/jpeg' : 'image/png'),
          data: rawShot.data,
        }
      : null);
  const compact = { ...rawShot };
  delete compact.dataUrl;
  delete compact.data;
  if (parsed) {
    imagesOut.push(parsed);
    compact.imageAttached = true;
    compact.mimeType = parsed.mimeType;
  }
  return compact;
}

/**
 * Merge MCP tools from pax-fleet-bridge with local browser & Piton tools so
 * they are ALWAYS available to Gemini even when offline.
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
 * Execute local browser or Piton CAD tools directly against the extension's
 * background service worker `commandRouter`.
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

  const resolvePitonTab = async ({ tabId, autoOpen = true } = {}) => {
    const params = { autoOpen };
    if (tabId !== undefined && tabId !== null) params.tabId = Number(tabId);
    return await runCmd('piton.resolveTab', params);
  };

  const callPitonBridge = async (tabId, method, callArgs = []) => {
    const callRes = await runCmd('page.call', {
      tabId,
      path: `pitonBridge.${method}`,
      args: callArgs,
    });
    return callRes?.value;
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
    const tab =
      args.tab_id !== undefined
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
    let result = await runCmd(method, params);
    const images = [];
    if (method === 'tabs.screenshot' && result && typeof result === 'object') {
      result = stripScreenshotPayload(result, images);
    }
    const response = {
      ok: true,
      via: 'local_extension',
      method,
      result,
    };
    return {
      response,
      text: JSON.stringify(response),
      ...(images.length > 0 ? { images } : {}),
      isError: false,
    };
  }

  if (name === 'piton_inspect') {
    const resolved = await resolvePitonTab({
      tabId: args.tab_id,
      autoOpen: args.auto_open !== false,
    });
    if (!resolved?.found) {
      const response = { ok: false, via: 'local_extension', ...resolved };
      return { response, text: JSON.stringify(response), isError: true };
    }
    const inspected = await callPitonBridge(resolved.tabId, 'inspect', []);
    const images = [];
    let screenshot = undefined;
    if (args.include_screenshot === true && inspected?.ok) {
      const shotOpts = { format: 'jpeg', quality: 82 };
      if (args.camera_preset) shotOpts.preset = args.camera_preset;
      const cap = await callPitonBridge(resolved.tabId, 'captureViewport', [shotOpts]);
      if (cap?.ok && cap.data) {
        screenshot = stripScreenshotPayload(cap.data, images);
      }
    }
    const response = {
      via: 'local_extension',
      tabId: resolved.tabId,
      opened: Boolean(resolved.opened),
      ...(inspected && typeof inspected === 'object' ? inspected : { ok: false, error: 'Empty inspect response' }),
      ...(screenshot ? { screenshot } : {}),
    };
    return {
      response,
      text: JSON.stringify(response),
      ...(images.length > 0 ? { images } : {}),
      isError: !inspected?.ok,
    };
  }

  if (name === 'piton_create_part') {
    const partName = String(args.name || '').trim();
    if (!partName) {
      throw new Error('piton_create_part requires a non-empty name');
    }
    const resolved = await resolvePitonTab({
      tabId: args.tab_id,
      autoOpen: args.auto_open !== false,
    });
    if (!resolved?.found) {
      const response = { ok: false, via: 'local_extension', ...resolved };
      return { response, text: JSON.stringify(response), isError: true };
    }
    const createOpts = {};
    if (args.project_id) createOpts.projectId = String(args.project_id);
    if (args.project_name) createOpts.projectName = String(args.project_name);
    const created = await callPitonBridge(resolved.tabId, 'createPart', [partName, createOpts]);
    if (!created?.ok) {
      const response = { via: 'local_extension', tabId: resolved.tabId, opened: Boolean(resolved.opened), ...created };
      return { response, text: JSON.stringify(response), isError: true };
    }

    let preview = undefined;
    let screenshot = undefined;
    const images = [];
    if (args.action && typeof args.action === 'object') {
      preview = await callPitonBridge(resolved.tabId, 'preview', [args.action]);
      if (preview?.ok && args.include_screenshot !== false) {
        const cap = await callPitonBridge(resolved.tabId, 'captureViewport', [
          { preset: 'iso', format: 'jpeg', quality: 82 },
        ]);
        if (cap?.ok && cap.data) {
          screenshot = stripScreenshotPayload(cap.data, images);
        }
      }
    }

    const ok = preview ? Boolean(preview.ok) : true;
    const response = {
      ok,
      via: 'local_extension',
      tabId: resolved.tabId,
      opened: Boolean(resolved.opened),
      created: created.data,
      ...(preview ? { preview } : {}),
      ...(screenshot ? { screenshot } : {}),
    };
    return {
      response,
      text: JSON.stringify(response),
      ...(images.length > 0 ? { images } : {}),
      isError: !ok,
    };
  }

  if (name === 'piton_preview') {
    if (!args.action || typeof args.action !== 'object' || Array.isArray(args.action)) {
      throw new Error('piton_preview requires an action object');
    }
    const resolved = await resolvePitonTab({ tabId: args.tab_id, autoOpen: true });
    if (!resolved?.found) {
      const response = { ok: false, via: 'local_extension', ...resolved };
      return { response, text: JSON.stringify(response), isError: true };
    }
    const previewOpts = {};
    if (args.expected_revision_id !== undefined) {
      previewOpts.expectedRevisionId = args.expected_revision_id;
    }
    const preview = await callPitonBridge(resolved.tabId, 'preview', [args.action, previewOpts]);
    const images = [];
    let screenshot = undefined;
    if (preview?.ok && args.include_screenshot !== false) {
      const preset = args.camera_preset || 'iso';
      const cap = await callPitonBridge(resolved.tabId, 'captureViewport', [
        { preset, format: 'jpeg', quality: 82 },
      ]);
      if (cap?.ok && cap.data) {
        screenshot = stripScreenshotPayload(cap.data, images);
      }
    }
    const response = {
      via: 'local_extension',
      tabId: resolved.tabId,
      ...(preview && typeof preview === 'object' ? preview : { ok: false, error: 'Empty preview response' }),
      ...(screenshot ? { screenshot } : {}),
    };
    return {
      response,
      text: JSON.stringify(response),
      ...(images.length > 0 ? { images } : {}),
      isError: !preview?.ok,
    };
  }

  if (name === 'piton_commit') {
    const proposalKey = String(args.proposal_key || '').trim();
    if (!proposalKey) {
      throw new Error('piton_commit requires proposal_key');
    }
    const resolved = await resolvePitonTab({ tabId: args.tab_id, autoOpen: false });
    if (!resolved?.found) {
      const response = { ok: false, via: 'local_extension', ...resolved };
      return { response, text: JSON.stringify(response), isError: true };
    }
    const committed = await callPitonBridge(resolved.tabId, 'commit', [proposalKey]);
    const response = {
      via: 'local_extension',
      tabId: resolved.tabId,
      ...(committed && typeof committed === 'object' ? committed : { ok: false, error: 'Empty commit response' }),
    };
    return { response, text: JSON.stringify(response), isError: !committed?.ok };
  }

  if (name === 'piton_cancel') {
    const resolved = await resolvePitonTab({ tabId: args.tab_id, autoOpen: false });
    if (!resolved?.found) {
      const response = { ok: false, via: 'local_extension', ...resolved };
      return { response, text: JSON.stringify(response), isError: true };
    }
    const callArgs = args.proposal_key ? [String(args.proposal_key)] : [];
    const cancelled = await callPitonBridge(resolved.tabId, 'cancel', callArgs);
    const response = {
      via: 'local_extension',
      tabId: resolved.tabId,
      ...(cancelled && typeof cancelled === 'object' ? cancelled : { ok: false, error: 'Empty cancel response' }),
    };
    return { response, text: JSON.stringify(response), isError: !cancelled?.ok };
  }

  if (name === 'piton_camera') {
    const preset = String(args.preset || '').trim();
    if (!preset) {
      throw new Error('piton_camera requires preset');
    }
    const resolved = await resolvePitonTab({ tabId: args.tab_id, autoOpen: false });
    if (!resolved?.found) {
      const response = { ok: false, via: 'local_extension', ...resolved };
      return { response, text: JSON.stringify(response), isError: true };
    }
    const images = [];
    const capture = args.capture !== false;
    let cameraResult;
    let screenshot = undefined;
    if (capture && preset !== 'roll') {
      const cap = await callPitonBridge(resolved.tabId, 'captureViewport', [
        { preset, format: 'jpeg', quality: 82 },
      ]);
      cameraResult = { ok: Boolean(cap?.ok), data: { action: preset } };
      if (cap?.ok && cap.data) {
        screenshot = stripScreenshotPayload(cap.data, images);
      } else if (cap && !cap.ok) {
        cameraResult = cap;
      }
    } else {
      cameraResult = await callPitonBridge(resolved.tabId, 'setCamera', [preset]);
      if (capture && cameraResult?.ok) {
        const cap = await callPitonBridge(resolved.tabId, 'captureViewport', [
          { format: 'jpeg', quality: 82 },
        ]);
        if (cap?.ok && cap.data) {
          screenshot = stripScreenshotPayload(cap.data, images);
        }
      }
    }
    const response = {
      via: 'local_extension',
      tabId: resolved.tabId,
      ...(cameraResult && typeof cameraResult === 'object' ? cameraResult : { ok: false, error: 'Empty camera response' }),
      ...(screenshot ? { screenshot } : {}),
    };
    return {
      response,
      text: JSON.stringify(response),
      ...(images.length > 0 ? { images } : {}),
      isError: !cameraResult?.ok,
    };
  }

  throw new Error(`Unsupported local browser tool: ${name}`);
}
