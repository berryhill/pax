/**
 * Bridge-First Streaming Local Text Chat & Machine Admin REST Client.
 *
 * Connects to `POST /api/v1/chat/stream` (SSE) for zero-cloud-COGS local text/coding
 * chat on paired workstations, plus tucked Machine Admin endpoints (`/api/v1/config`,
 * `/api/v1/update/*`, `/api/v1/memory/*`).
 */

import { parseSseEventBlock } from './mcp-client.js';

function invokeFetch(fetchImpl, url, init) {
  if (!fetchImpl || fetchImpl === globalThis.fetch) {
    return globalThis.fetch(url, init);
  }
  return fetchImpl(url, init);
}

async function buildBridgeHeaders({
  method,
  url,
  body = '',
  token = '',
  authSigner = null,
  incognito = false,
  extra = {},
}) {
  const headers = {
    'X-Pax-Client': 'chrome',
    ...extra,
  };
  if (incognito) {
    headers['X-Fleet-Incognito'] = '1';
  }
  if (typeof authSigner === 'function') {
    const signed = await authSigner({ method, url, body });
    Object.assign(headers, signed);
  } else if (token) {
    headers.Authorization = `Bearer ${token}`;
  }
  return headers;
}

/**
 * Determine the active text & coding execution route.
 * Prefers an online enabled paired bridge when `textRoutingMode !== 'cloud-only'`.
 */
export function resolveTextChatRoute({
  textRoutingMode = 'bridge-first',
  bridges = [],
  mcpAggregateState = null,
  hasCloudAuth = false,
} = {}) {
  const enabledBridges = (Array.isArray(bridges) ? bridges : []).filter(
    (b) => b && b.enabled && b.httpUrl
  );
  const liveById = new Map();
  for (const item of mcpAggregateState?.bridges || []) {
    liveById.set(item.id, item);
  }

  const onlineBridges = enabledBridges.filter((b) => liveById.get(b.id)?.status === 'connected');
  const preferredBridge =
    onlineBridges.find((b) => b.isPrimaryMemory) || onlineBridges[0] || null;

  if (textRoutingMode !== 'cloud-only' && preferredBridge) {
    const label = preferredBridge.name || preferredBridge.lastSeenBridgeName || 'Paired Bridge';
    return {
      route: 'bridge',
      bridge: preferredBridge,
      label: `Paired Bridge · Local (${label})`,
      badge: 'Local Bridge',
    };
  }

  if (hasCloudAuth) {
    const reason =
      textRoutingMode === 'cloud-only'
        ? 'Cloud Only'
        : enabledBridges.length === 0
          ? 'Standalone'
          : 'Bridge Offline';
    return {
      route: 'cloud',
      bridge: null,
      label: `Cloud Fallback (${reason})`,
      badge: 'Cloud',
    };
  }

  return {
    route: 'unconfigured',
    bridge: null,
    label:
      enabledBridges.length > 0
        ? 'Bridge Offline · No Cloud Key'
        : 'Pair a Bridge or Sign In / Add API Key',
    badge: 'Not Ready',
  };
}

/**
 * Stream a local text-chat turn from a paired Bridge (`POST /api/v1/chat/stream`).
 */
export async function streamBridgeChat({
  httpUrl,
  token = '',
  authSigner = null,
  message,
  agent = undefined,
  threadId = '',
  conversationId = undefined,
  context = '',
  history = [],
  incognito = false,
  signal = undefined,
  onMeta = null,
  onTool = null,
  onDelta = null,
  fetchImpl = null,
}) {
  const base = String(httpUrl || '').replace(/\/+$/, '');
  if (!base) {
    return { ok: false, fallbackRecommended: true, error: 'Bridge URL not configured' };
  }

  const url = `${base}/api/v1/chat/stream`;
  const payload = {
    message: String(message || '').trim(),
    ...(agent ? { agent } : {}),
    ...(threadId ? { thread_id: threadId } : {}),
    ...(conversationId ? { conversation_id: conversationId } : {}),
    ...(context ? { context } : {}),
    ...(Array.isArray(history) && history.length > 0 ? { history } : {}),
    source: 'chrome',
  };
  const body = JSON.stringify(payload);
  const headers = await buildBridgeHeaders({
    method: 'POST',
    url,
    body,
    token,
    authSigner,
    incognito,
    extra: {
      'Content-Type': 'application/json',
      Accept: 'text/event-stream',
    },
  });

  let res;
  try {
    res = await invokeFetch(fetchImpl, url, {
      method: 'POST',
      headers,
      body,
      signal,
    });
  } catch (err) {
    if (err?.name === 'AbortError') throw err;
    return {
      ok: false,
      fallbackRecommended: true,
      error: err?.message || String(err),
    };
  }

  if (!res.ok) {
    const errBody = await res.text().catch(() => '');
    let detail = `HTTP ${res.status}`;
    try {
      const parsed = JSON.parse(errBody);
      detail = parsed?.detail || parsed?.error?.message || parsed?.error || detail;
    } catch {
      if (errBody.trim()) detail = errBody.trim().slice(0, 200);
    }
    // 404 (older bridge without /api/v1/chat/stream) or 503 (no local runtime) should fall back cleanly
    const fallbackRecommended = res.status === 404 || res.status === 502 || res.status === 503;
    return {
      ok: false,
      status: res.status,
      fallbackRecommended,
      error: String(detail),
    };
  }

  let accumulated = '';
  let finalPayload = null;
  let streamError = null;
  let latestMeta = {};

  const handleBlock = (rawBlock) => {
    const parsed = parseSseEventBlock(rawBlock);
    if (!parsed) return;
    let data = {};
    try {
      data = JSON.parse(parsed.data);
    } catch {
      data = { text: parsed.data };
    }

    if (parsed.event === 'meta') {
      latestMeta = { ...latestMeta, ...data };
      if (typeof onMeta === 'function') onMeta(latestMeta);
    } else if (parsed.event === 'tool') {
      if (typeof onTool === 'function') onTool(data);
    } else if (parsed.event === 'delta') {
      const piece = typeof data?.text === 'string' ? data.text : '';
      if (piece) {
        accumulated += piece;
        if (typeof onDelta === 'function') onDelta(piece, accumulated);
      }
    } else if (parsed.event === 'done') {
      finalPayload = data;
      if (typeof data?.text === 'string' && !accumulated) {
        accumulated = data.text;
      }
    } else if (parsed.event === 'error') {
      streamError = data;
    }
  };

  if (res.body && typeof res.body.getReader === 'function') {
    const reader = res.body.getReader();
    const decoder = new TextDecoder();
    let buffer = '';
    try {
      while (true) {
        const { done, value } = await reader.read();
        if (done) break;
        buffer += decoder.decode(value, { stream: true }).replace(/\r\n/g, '\n');
        let sepIdx;
        while ((sepIdx = buffer.indexOf('\n\n')) !== -1) {
          const block = buffer.slice(0, sepIdx);
          buffer = buffer.slice(sepIdx + 2);
          handleBlock(block);
        }
      }
      buffer += decoder.decode().replace(/\r\n/g, '\n');
      if (buffer.trim()) {
        handleBlock(buffer);
      }
    } catch (err) {
      if (err?.name === 'AbortError') throw err;
      return {
        ok: false,
        fallbackRecommended: false,
        error: err?.message || String(err),
      };
    }
  } else {
    const fullText = (await res.text()).replace(/\r\n/g, '\n');
    for (const block of fullText.split('\n\n')) {
      handleBlock(block);
    }
  }

  if (streamError) {
    return {
      ok: false,
      fallbackRecommended: false,
      code: streamError.code || 'runtime_error',
      error: streamError.message || 'Local runtime error',
    };
  }

  return {
    ok: true,
    text: finalPayload?.text ?? accumulated,
    summary: finalPayload?.summary || '',
    agent: finalPayload?.agent || latestMeta.agent || 'local',
    threadId: finalPayload?.thread_id || latestMeta.thread_id || threadId,
    conversationId: finalPayload?.conversation_id || latestMeta.conversation_id || conversationId || null,
    elapsedSeconds: finalPayload?.elapsed_seconds ?? null,
    bridgeName: latestMeta.bridge_name || '',
  };
}

// ---------------------------------------------------------------------------
// Machine Admin REST helpers (/api/v1/config, /api/v1/update/*, /api/v1/memory/*)
// ---------------------------------------------------------------------------
async function bridgeJsonRequest(
  bridge,
  { method = 'GET', path, body = undefined, authSigner = null, fetchImpl = null }
) {
  const base = String(bridge?.httpUrl || '').replace(/\/+$/, '');
  if (!base) throw new Error('Bridge URL not configured');
  const url = `${base}${path}`;
  const serialized = body !== undefined ? JSON.stringify(body) : '';
  const headers = await buildBridgeHeaders({
    method,
    url,
    body: serialized,
    token: bridge?.authMode === 'bearer' ? bridge.token || '' : '',
    authSigner: bridge?.authMode === 'ed25519' ? authSigner : null,
    extra: {
      Accept: 'application/json',
      ...(body !== undefined ? { 'Content-Type': 'application/json' } : {}),
    },
  });
  const res = await invokeFetch(fetchImpl, url, {
    method,
    headers,
    ...(body !== undefined ? { body: serialized } : {}),
  });
  const text = await res.text();
  let data = {};
  try {
    data = text ? JSON.parse(text) : {};
  } catch {
    data = { raw: text };
  }
  if (!res.ok) {
    throw new Error(data?.detail || data?.error?.message || data?.error || `HTTP ${res.status}`);
  }
  return data;
}

export function fetchBridgeConfig(bridge, opts = {}) {
  return bridgeJsonRequest(bridge, { method: 'GET', path: '/api/v1/config', ...opts });
}

export function patchBridgeConfig(bridge, updates, { confirmed = false, ...opts } = {}) {
  return bridgeJsonRequest(bridge, {
    method: 'PATCH',
    path: '/api/v1/config',
    body: { updates, confirmed: Boolean(confirmed) },
    ...opts,
  });
}

export function resetBridgeConfig(bridge, keys = null, opts = {}) {
  return bridgeJsonRequest(bridge, {
    method: 'POST',
    path: '/api/v1/config/reset',
    body: keys ? { keys } : {},
    ...opts,
  });
}

export function fetchBridgeUpdateStatus(bridge, { refresh = true, ...opts } = {}) {
  return bridgeJsonRequest(bridge, {
    method: 'GET',
    path: `/api/v1/update/status?refresh=${refresh ? 'true' : 'false'}`,
    ...opts,
  });
}

export function applyBridgeUpdate(bridge, opts = {}) {
  return bridgeJsonRequest(bridge, {
    method: 'POST',
    path: '/api/v1/update/apply',
    body: {},
    ...opts,
  });
}

export function fetchBridgeMemorySettings(bridge, opts = {}) {
  return bridgeJsonRequest(bridge, { method: 'GET', path: '/api/v1/memory/settings', ...opts });
}

export function setBridgeMemoryEnabled(bridge, enabled, opts = {}) {
  return bridgeJsonRequest(bridge, {
    method: 'PATCH',
    path: '/api/v1/memory/settings',
    body: { enabled: Boolean(enabled) },
    ...opts,
  });
}

export function exportBridgeMemory(bridge, opts = {}) {
  return bridgeJsonRequest(bridge, { method: 'GET', path: '/api/v1/memory/export', ...opts });
}

export function clearBridgeMemory(bridge, opts = {}) {
  return bridgeJsonRequest(bridge, { method: 'DELETE', path: '/api/v1/memory', ...opts });
}

/**
 * Parse a ChatGPT `conversations.json` archive export into Bridge batch-import threads.
 */
export function parseChatGptExportJson(rawJsonText, { maxThreads = 200 } = {}) {
  let parsed;
  try {
    parsed = typeof rawJsonText === 'string' ? JSON.parse(rawJsonText) : rawJsonText;
  } catch (err) {
    throw new Error(`Invalid ChatGPT export JSON: ${err?.message || String(err)}`);
  }
  const items = Array.isArray(parsed)
    ? parsed
    : Array.isArray(parsed?.conversations)
      ? parsed.conversations
      : null;
  if (!items) {
    throw new Error('Expected a ChatGPT conversations.json array.');
  }

  const threads = [];
  for (const conv of items.slice(0, maxThreads)) {
    if (!conv || typeof conv !== 'object') continue;
    const convId = String(conv.id || conv.conversation_id || '').trim();
    if (!convId) continue;
    const title = String(conv.title || 'Untitled ChatGPT conversation').trim();
    const mapping = conv.mapping && typeof conv.mapping === 'object' ? conv.mapping : null;
    const messages = [];

    if (mapping) {
      // Walk active branch from current_node back to root when available
      const orderedNodes = [];
      let cursor = conv.current_node;
      const visited = new Set();
      while (cursor && mapping[cursor] && !visited.has(cursor)) {
        visited.add(cursor);
        orderedNodes.push(mapping[cursor]);
        cursor = mapping[cursor].parent;
      }
      orderedNodes.reverse();
      const sourceNodes = orderedNodes.length > 0 ? orderedNodes : Object.values(mapping);
      for (const node of sourceNodes) {
        const msg = node?.message;
        if (!msg) continue;
        const role = msg.author?.role;
        if (role !== 'user' && role !== 'assistant') continue;
        const parts = Array.isArray(msg.content?.parts) ? msg.content.parts : [];
        const text = parts
          .filter((p) => typeof p === 'string' && p.trim())
          .join('\n')
          .trim();
        if (!text) continue;
        messages.push({
          role,
          text: text.slice(0, 8000),
          ...(typeof msg.create_time === 'number' ? { ts: msg.create_time } : {}),
        });
      }
    } else if (Array.isArray(conv.messages)) {
      for (const m of conv.messages) {
        const role = m?.role === 'assistant' ? 'assistant' : m?.role === 'user' ? 'user' : null;
        const text = String(m?.text || m?.content || '').trim();
        if (role && text) {
          messages.push({ role, text: text.slice(0, 8000) });
        }
      }
    }

    if (messages.length > 0) {
      threads.push({
        id: convId,
        title,
        create_time: typeof conv.create_time === 'number' ? conv.create_time : undefined,
        update_time: typeof conv.update_time === 'number' ? conv.update_time : undefined,
        messages,
      });
    }
  }
  return threads;
}
