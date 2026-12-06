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
  attachments = [],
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

  const cleanAttachments = Array.isArray(attachments)
    ? attachments
        .map((a) => (typeof a === 'string' ? { id: a.trim() } : a && a.id ? { id: String(a.id).trim() } : null))
        .filter((a) => a && a.id)
    : [];

  const url = `${base}/api/v1/chat/stream`;
  const payload = {
    message: String(message || '').trim(),
    ...(agent ? { agent } : {}),
    ...(threadId ? { thread_id: threadId } : {}),
    ...(conversationId ? { conversation_id: conversationId } : {}),
    ...(context ? { context } : {}),
    ...(Array.isArray(history) && history.length > 0 ? { history } : {}),
    ...(cleanAttachments.length > 0 ? { attachments: cleanAttachments } : {}),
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
  { method = 'GET', path, body = undefined, incognito = false, authSigner = null, fetchImpl = null }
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
    incognito: Boolean(incognito),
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

// ---------------------------------------------------------------------------
// Fleet Sessions & Jobs REST helpers (/api/v1/sessions, /api/v1/jobs, /api/v1/agents)
// ---------------------------------------------------------------------------

export function normalizeBridgeSession(raw, bridge = null) {
  if (!raw || typeof raw !== 'object') return null;
  const jobId = String(raw.job_id || raw.jobId || raw.id || '').trim();
  if (!jobId) return null;
  const status = String(raw.status || 'unknown').trim().toLowerCase();
  const title = String(raw.title || raw.task_preview || raw.prompt || '').trim();
  return {
    jobId,
    handle: String(raw.handle || '').trim(),
    agent: String(raw.agent || 'agent').trim(),
    title: title || jobId,
    status,
    elapsedSeconds:
      typeof raw.elapsed_seconds === 'number' && Number.isFinite(raw.elapsed_seconds)
        ? raw.elapsed_seconds
        : null,
    currentStep: String(raw.current_step || '').trim(),
    stepsCompleted:
      typeof raw.steps_completed === 'number' && Number.isFinite(raw.steps_completed)
        ? raw.steps_completed
        : 0,
    summary: String(raw.summary || '').trim(),
    rawOutput: typeof raw.raw_output === 'string' ? raw.raw_output : '',
    error: String(raw.error || '').trim(),
    workdir: String(raw.workdir || '').trim(),
    branch: String(raw.branch || '').trim(),
    links: Array.isArray(raw.links) ? raw.links.filter((l) => typeof l === 'string' && l.trim()) : [],
    bridgeId: bridge?.id || raw.bridgeId || raw.bridge_id || '',
    bridgeName:
      bridge?.name ||
      bridge?.lastSeenBridgeName ||
      raw.bridgeName ||
      raw.bridge_name ||
      'Bridge',
    isSynthetic: Boolean(raw.isSynthetic),
  };
}

export function mergeMultiBridgeSessions(perBridgeResults = []) {
  const seen = new Set();
  const merged = [];

  for (const entry of Array.isArray(perBridgeResults) ? perBridgeResults : []) {
    const bridge = entry?.bridge || null;
    const rawList = Array.isArray(entry?.sessions)
      ? entry.sessions
      : Array.isArray(entry?.jobs)
        ? entry.jobs
        : [];
    for (const raw of rawList) {
      const normalized = normalizeBridgeSession(raw, bridge);
      if (!normalized) continue;
      const dedupeKey = `${normalized.bridgeId || 'default'}:${normalized.jobId}`;
      if (seen.has(dedupeKey)) continue;
      seen.add(dedupeKey);
      merged.push(normalized);
    }
  }

  const statusRank = (status) => {
    if (status === 'running') return 0;
    if (status === 'queued' || status === 'pending') return 1;
    if (status === 'failed' || status === 'error') return 2;
    if (status === 'completed' || status === 'done') return 3;
    return 4;
  };

  merged.sort((a, b) => {
    const rankDiff = statusRank(a.status) - statusRank(b.status);
    if (rankDiff !== 0) return rankDiff;
    if (a.isSynthetic !== b.isSynthetic) return a.isSynthetic ? -1 : 1;
    return 0;
  });

  const runningCount = merged.filter((s) => s.status === 'running' || s.status === 'queued').length;
  return {
    sessions: merged,
    runningCount,
    totalCount: merged.length,
  };
}

export async function fetchBridgeSessions(
  bridge,
  { status = '', agent = '', limit = 20, incognito = false, authSigner = null, fetchImpl = null } = {}
) {
  const params = new URLSearchParams();
  params.set('limit', String(Math.max(1, Math.min(50, Number(limit) || 20))));
  if (status) params.set('status', String(status));
  if (agent) params.set('agent', String(agent));
  const data = await bridgeJsonRequest(bridge, {
    method: 'GET',
    path: `/api/v1/sessions?${params.toString()}`,
    incognito,
    authSigner,
    fetchImpl,
  });
  const list = Array.isArray(data?.sessions)
    ? data.sessions
    : Array.isArray(data?.jobs)
      ? data.jobs
      : [];
  return {
    sessions: list.map((item) => normalizeBridgeSession(item, bridge)).filter(Boolean),
    activeCount: Number(data?.active_count || 0),
    undeliveredCount: Number(data?.undelivered_count || 0),
  };
}

export async function fetchBridgeSessionDetail(
  bridge,
  ref,
  { incognito = false, authSigner = null, fetchImpl = null } = {}
) {
  const cleanRef = String(ref || '').trim();
  if (!cleanRef) throw new Error('Session reference is required');
  const data = await bridgeJsonRequest(bridge, {
    method: 'GET',
    path: `/api/v1/sessions/${encodeURIComponent(cleanRef)}`,
    incognito,
    authSigner,
    fetchImpl,
  });
  const raw = data?.session || data?.job || data;
  return normalizeBridgeSession(raw, bridge);
}

export async function cancelBridgeSession(
  bridge,
  ref,
  { incognito = false, authSigner = null, fetchImpl = null } = {}
) {
  const cleanRef = String(ref || '').trim();
  if (!cleanRef) throw new Error('Session reference is required');
  return bridgeJsonRequest(bridge, {
    method: 'POST',
    path: `/api/v1/sessions/${encodeURIComponent(cleanRef)}/cancel`,
    body: {},
    incognito,
    authSigner,
    fetchImpl,
  });
}

export async function dispatchBridgeJob(
  bridge,
  { agent = 'hermes', prompt = '', workdir = '', skills = null, attachments = [] },
  { incognito = false, authSigner = null, fetchImpl = null } = {}
) {
  const cleanAttachments = Array.isArray(attachments)
    ? attachments
        .map((a) => (typeof a === 'string' ? { id: a.trim() } : a && a.id ? { id: String(a.id).trim() } : null))
        .filter((a) => a && a.id)
    : [];
  const cleanPrompt = String(prompt || '').trim();
  if (!cleanPrompt && cleanAttachments.length === 0) {
    throw new Error('Prompt or attachment is required');
  }
  const payload = {
    agent: String(agent || 'hermes').trim() || 'hermes',
    prompt: cleanPrompt,
    ...(workdir && String(workdir).trim() ? { workdir: String(workdir).trim() } : {}),
    ...(Array.isArray(skills) && skills.length > 0 ? { skills } : {}),
    ...(cleanAttachments.length > 0 ? { attachments: cleanAttachments } : {}),
  };
  const data = await bridgeJsonRequest(bridge, {
    method: 'POST',
    path: '/api/v1/jobs',
    body: payload,
    incognito,
    authSigner,
    fetchImpl,
  });
  const raw = data?.session || data?.job || data;
  return normalizeBridgeSession(raw, bridge);
}

/**
 * Upload an arbitrary binary/text/image attachment to a paired Bridge (`POST /api/v1/attachments`).
 * Signs the raw bytes with Ed25519 (or Bearer) and includes SHA-256 verification when WebCrypto is available.
 */
export async function uploadBridgeAttachment(
  bridge,
  { bytes, filename = 'attachment.bin', mimeType = 'application/octet-stream', ephemeral = false },
  { incognito = false, authSigner = null, fetchImpl = null } = {}
) {
  const base = String(bridge?.httpUrl || '').replace(/\/+$/, '');
  if (!base) throw new Error('Bridge URL not configured');
  const rawBytes = bytes instanceof Uint8Array ? bytes : new Uint8Array(bytes || 0);
  if (rawBytes.byteLength === 0) throw new Error('Attachment body is empty');

  const query = new URLSearchParams();
  if (ephemeral || incognito) query.set('ephemeral', 'true');
  const qs = query.toString();
  const url = `${base}/api/v1/attachments${qs ? `?${qs}` : ''}`;

  let sha256Hex = '';
  if (globalThis.crypto?.subtle?.digest) {
    try {
      const digest = await globalThis.crypto.subtle.digest('SHA-256', rawBytes);
      sha256Hex = Array.from(new Uint8Array(digest))
        .map((b) => b.toString(16).padStart(2, '0'))
        .join('');
    } catch {
      sha256Hex = '';
    }
  }

  const headers = await buildBridgeHeaders({
    method: 'POST',
    url,
    body: rawBytes,
    token: bridge?.authMode === 'bearer' ? bridge.token || '' : '',
    authSigner: bridge?.authMode === 'ed25519' ? authSigner : null,
    incognito: Boolean(incognito),
    extra: {
      'Content-Type': String(mimeType || 'application/octet-stream').split(';')[0].trim() || 'application/octet-stream',
      'X-Pax-Filename': encodeURIComponent(String(filename || 'attachment.bin')),
      ...(sha256Hex ? { 'X-Pax-Sha256': sha256Hex } : {}),
      Accept: 'application/json',
    },
  });

  const res = await invokeFetch(fetchImpl, url, {
    method: 'POST',
    headers,
    body: rawBytes,
  });
  const text = await res.text();
  let data = {};
  try {
    data = text ? JSON.parse(text) : {};
  } catch {
    data = { raw: text };
  }
  if (!res.ok) {
    const err = new Error(data?.detail || data?.error || `Attachment upload failed (HTTP ${res.status})`);
    err.status = res.status;
    throw err;
  }
  return data;
}

export function deleteBridgeAttachment(bridge, attachmentId, opts = {}) {
  const cleanId = String(attachmentId || '').trim();
  if (!cleanId) throw new Error('Attachment ID is required');
  return bridgeJsonRequest(bridge, {
    method: 'DELETE',
    path: `/api/v1/attachments/${encodeURIComponent(cleanId)}`,
    ...opts,
  });
}

export async function fetchBridgeAgents(
  bridge,
  { incognito = false, authSigner = null, fetchImpl = null } = {}
) {
  const data = await bridgeJsonRequest(bridge, {
    method: 'GET',
    path: '/api/v1/agents',
    incognito,
    authSigner,
    fetchImpl,
  });
  return Array.isArray(data?.agents) ? data.agents : [];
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
