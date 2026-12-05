const MAX_SCHEMA_DEPTH = 16;
const DEFAULT_RPC_TIMEOUT_MS = 45000;
const MAX_RECONNECT_DELAY_MS = 15000;

function invokeFetch(fetchImpl, url, init) {
  if (!fetchImpl || fetchImpl === globalThis.fetch) {
    return globalThis.fetch(url, init);
  }
  return fetchImpl(url, init);
}

/**
 * Derive HTTP(S) base URL for Pax Fleet Bridge from a WebSocket bridgeUrl
 * (or return an explicit HTTP URL override when configured).
 */
export function deriveBridgeHttpUrl(bridgeUrl, httpUrlOverride = '') {
  const override = String(httpUrlOverride || '').trim();
  if (override) {
    let parsed;
    try {
      parsed = new URL(override);
    } catch {
      return '';
    }
    if (parsed.protocol !== 'http:' && parsed.protocol !== 'https:') {
      return '';
    }
    return parsed.toString().replace(/\/+$/, '');
  }

  const raw = String(bridgeUrl || '').trim();
  if (!raw) return '';

  let normalized = raw;
  if (normalized.startsWith('ws://')) {
    normalized = `http://${normalized.slice(5)}`;
  } else if (normalized.startsWith('wss://')) {
    normalized = `https://${normalized.slice(6)}`;
  }

  let parsed;
  try {
    parsed = new URL(normalized);
  } catch {
    return '';
  }

  if (parsed.protocol !== 'http:' && parsed.protocol !== 'https:') {
    return '';
  }

  parsed.search = '';
  parsed.hash = '';
  parsed.pathname = parsed.pathname.replace(/\/ws\/extension\/?$/i, '').replace(/\/+$/, '');

  return parsed.toString().replace(/\/+$/, '');
}

/**
 * Parse a single SSE event block separated by blank lines.
 * Returns null for heartbeat/comment-only blocks or empty blocks.
 */
export function parseSseEventBlock(block) {
  if (!block) return null;
  const lines = String(block).replace(/\r\n/g, '\n').replace(/\r/g, '\n').split('\n');
  let event = 'message';
  const dataLines = [];
  let id = null;

  for (const line of lines) {
    if (!line || line.startsWith(':')) continue;
    const colonIdx = line.indexOf(':');
    const field = colonIdx === -1 ? line : line.slice(0, colonIdx);
    let value = colonIdx === -1 ? '' : line.slice(colonIdx + 1);
    if (value.startsWith(' ')) value = value.slice(1);

    if (field === 'event') {
      event = value.trim() || 'message';
    } else if (field === 'data') {
      dataLines.push(value);
    } else if (field === 'id') {
      id = value;
    }
  }

  if (dataLines.length === 0) return null;
  return {
    event,
    data: dataLines.join('\n'),
    ...(id !== null ? { id } : {}),
  };
}

function withOuterDescription(node, outerDescription) {
  if (!node || typeof node !== 'object') return node;
  if (!node.description && outerDescription) {
    return { ...node, description: outerDescription };
  }
  return node;
}

function normalizeNumber(value) {
  if (typeof value !== 'number' || !Number.isFinite(value)) return undefined;
  return Number.isInteger(value) ? value : value;
}

function resolveSchemaType(rawType) {
  if (typeof rawType === 'string' && rawType.trim()) {
    const lower = rawType.trim().toLowerCase();
    if (lower === 'null') return null;
    return lower;
  }
  if (Array.isArray(rawType)) {
    const concrete = rawType
      .map((t) => (typeof t === 'string' ? t.trim().toLowerCase() : ''))
      .find((t) => t && t !== 'null');
    return concrete || null;
  }
  return null;
}

/**
 * Sanitize an arbitrary JSON Schema node into Gemini's supported OpenAPI subset.
 * Mirrors Android's GeminiLiveMCPToolTransformer.kt so Gemini Live and generateContent
 * never reject MCP schemas with 400 / WS 1007.
 */
export function sanitizeSchemaNode(node, defs = {}, depth = 0) {
  if (!node || typeof node !== 'object' || Array.isArray(node)) {
    return { type: 'string' };
  }

  const description =
    typeof node.description === 'string' && node.description.trim()
      ? node.description.trim()
      : undefined;

  if (depth > MAX_SCHEMA_DEPTH) {
    return {
      type: 'string',
      ...(description ? { description } : {}),
    };
  }

  // Resolve $ref against $defs / definitions
  if (typeof node.$ref === 'string' && node.$ref.trim()) {
    const refName = node.$ref.replace(/^#\/(\$defs|definitions)\//, '');
    const resolved = defs[refName];
    if (!resolved) {
      return {
        type: 'string',
        ...(description ? { description } : {}),
      };
    }
    return sanitizeSchemaNode(withOuterDescription(resolved, description), defs, depth + 1);
  }

  // Collapse anyOf / oneOf unions to the first non-null branch
  const unionList = Array.isArray(node.anyOf)
    ? node.anyOf
    : Array.isArray(node.oneOf)
    ? node.oneOf
    : null;
  if (unionList && unionList.length > 0) {
    const preferred =
      unionList.find((branch) => branch && resolveSchemaType(branch.type) !== null) || unionList[0];
    return sanitizeSchemaNode(withOuterDescription(preferred, description), defs, depth + 1);
  }

  const resolvedType = resolveSchemaType(node.type);

  // Array type (Gemini requires an items schema)
  if (resolvedType === 'array') {
    const itemsSchema =
      node.items && typeof node.items === 'object' && !Array.isArray(node.items)
        ? sanitizeSchemaNode(node.items, defs, depth + 1)
        : { type: 'string' };
    return {
      type: 'array',
      ...(description ? { description } : {}),
      items: itemsSchema,
    };
  }

  // Nested object type
  if (resolvedType === 'object') {
    const rawProps =
      node.properties && typeof node.properties === 'object' && !Array.isArray(node.properties)
        ? node.properties
        : null;
    const propEntries = rawProps ? Object.entries(rawProps) : [];
    if (propEntries.length > 0) {
      const sanitizedProps = {};
      for (const [key, propSchema] of propEntries) {
        sanitizedProps[key] = sanitizeSchemaNode(propSchema, defs, depth + 1);
      }
      const required = Array.isArray(node.required)
        ? node.required.filter((reqKey) => typeof reqKey === 'string' && reqKey in sanitizedProps)
        : [];
      return {
        type: 'object',
        ...(description ? { description } : {}),
        properties: sanitizedProps,
        ...(required.length > 0 ? { required } : {}),
      };
    }

    // Empty/free-form object: Gemini generateContent strictly rejects `type: "object"`
    // with missing/empty `properties`, so represent it as a JSON object string and
    // parse it back to an object in coerceMcpToolArguments() before tools/call.
    const jsonHint = 'Pass as a JSON object string.';
    const combinedDesc = description
      ? /json/i.test(description)
        ? description
        : `${description} (${jsonHint})`
      : jsonHint;
    return {
      type: 'string',
      description: combinedDesc,
    };
  }

  // Simple scalar types (or typeless enum-only nodes -> default to string)
  const out = {
    type: resolvedType || 'string',
  };
  if (description) {
    out.description = description;
  }
  if (Array.isArray(node.enum) && node.enum.length > 0) {
    out.enum = node.enum.map((v) => String(v));
    if (!resolvedType) {
      out.type = 'string';
    }
  }
  const min = normalizeNumber(node.minimum);
  if (min !== undefined) out.minimum = min;
  const max = normalizeNumber(node.maximum);
  if (max !== undefined) out.maximum = max;

  return out;
}

/**
 * Transform one MCP tool definition into a sanitized Gemini FunctionDeclaration.
 */
export function sanitizeMcpToolToFunctionDeclaration(mcpTool) {
  const name = String(mcpTool?.name || '').trim();
  const description =
    typeof mcpTool?.description === 'string' && mcpTool.description.trim()
      ? mcpTool.description.trim()
      : 'No description provided';

  const inputSchema =
    mcpTool?.inputSchema && typeof mcpTool.inputSchema === 'object'
      ? mcpTool.inputSchema
      : {};
  const defs = {
    ...(inputSchema.definitions && typeof inputSchema.definitions === 'object'
      ? inputSchema.definitions
      : {}),
    ...(inputSchema.$defs && typeof inputSchema.$defs === 'object' ? inputSchema.$defs : {}),
  };

  const rawProps =
    inputSchema.properties &&
    typeof inputSchema.properties === 'object' &&
    !Array.isArray(inputSchema.properties)
      ? inputSchema.properties
      : {};

  const sanitizedProperties = {};
  for (const [key, propSchema] of Object.entries(rawProps)) {
    sanitizedProperties[key] = sanitizeSchemaNode(propSchema, defs, 0);
  }

  const propKeys = Object.keys(sanitizedProperties);
  const decl = {
    name,
    description,
  };

  if (propKeys.length > 0) {
    const required = Array.isArray(inputSchema.required)
      ? inputSchema.required.filter((reqKey) => typeof reqKey === 'string' && reqKey in sanitizedProperties)
      : [];
    decl.parameters = {
      type: 'object',
      properties: sanitizedProperties,
      ...(required.length > 0 ? { required } : {}),
    };
  }

  return decl;
}

/**
 * Transform an array of MCP tool definitions into Gemini `tools` format:
 * `[{ functionDeclarations: [...] }]` (or `[]` if no valid tools).
 */
export function sanitizeMcpToolsForGemini(mcpTools = []) {
  if (!Array.isArray(mcpTools) || mcpTools.length === 0) return [];
  const declarations = mcpTools
    .filter((tool) => tool && typeof tool.name === 'string' && tool.name.trim())
    .map(sanitizeMcpToolToFunctionDeclaration);
  if (declarations.length === 0) return [];
  return [{ functionDeclarations: declarations }];
}

/**
 * Coerce JSON-stringified arguments back into plain objects when the original
 * MCP inputSchema declares a property as `type: "object"` (e.g. `browser_command.params`).
 */
export function coerceMcpToolArguments(inputSchema, args) {
  if (!args || typeof args !== 'object' || Array.isArray(args)) {
    return {};
  }
  const props =
    inputSchema && typeof inputSchema === 'object' && inputSchema.properties && typeof inputSchema.properties === 'object'
      ? inputSchema.properties
      : null;
  if (!props) return { ...args };

  const coerced = { ...args };
  for (const [key, value] of Object.entries(coerced)) {
    const schema = props[key];
    if (!schema || typeof schema !== 'object') continue;
    const expectedType = resolveSchemaType(schema.type);
    if (expectedType === 'object' && typeof value === 'string') {
      const trimmed = value.trim();
      if (!trimmed) {
        coerced[key] = {};
        continue;
      }
      try {
        const parsed = JSON.parse(trimmed);
        if (parsed && typeof parsed === 'object' && !Array.isArray(parsed)) {
          coerced[key] = parsed;
        }
      } catch {
        // Leave original value if not valid JSON
      }
    }
  }
  return coerced;
}

/**
 * Normalize an MCP `tools/call` result into a structured object suitable for Gemini functionResponse.
 */
export function normalizeMcpToolResult(rpcResult) {
  const isError = Boolean(rpcResult?.isError);
  const content = Array.isArray(rpcResult?.content) ? rpcResult.content : [];
  const textParts = content
    .filter((item) => item && item.type === 'text' && typeof item.text === 'string')
    .map((item) => item.text);
  const images = content
    .filter(
      (item) =>
        item &&
        item.type === 'image' &&
        typeof item.data === 'string' &&
        item.data.length > 0 &&
        typeof item.mimeType === 'string' &&
        item.mimeType.startsWith('image/')
    )
    .map((item) => ({ mimeType: item.mimeType, data: item.data }));
  const combinedText = textParts.join('\n').trim();

  if (combinedText) {
    try {
      const parsed = JSON.parse(combinedText);
      if (parsed && typeof parsed === 'object' && !Array.isArray(parsed)) {
        return {
          response: isError ? { error: parsed.error || combinedText, ...parsed } : parsed,
          text: combinedText,
          ...(images.length > 0 ? { images } : {}),
          isError,
        };
      }
      return {
        response: isError ? { error: combinedText, result: parsed } : { result: parsed },
        text: combinedText,
        ...(images.length > 0 ? { images } : {}),
        isError,
      };
    } catch {
      return {
        response: isError ? { error: combinedText } : { result: combinedText },
        text: combinedText,
        ...(images.length > 0 ? { images } : {}),
        isError,
      };
    }
  }

  return {
    response: isError ? { error: 'Tool returned an empty error' } : { result: rpcResult ?? {} },
    text: JSON.stringify(rpcResult ?? {}),
    ...(images.length > 0 ? { images } : {}),
    isError,
  };
}

/**
 * Build a human-friendly display summary for a `notifications/fleet_update` payload.
 */
export function formatFleetUpdateNotification(
  params = {},
  { bridgeId = null, bridgeName = null, includeBridgeInVoiceText = false } = {}
) {
  const agent = params.agent ? String(params.agent) : 'agent';
  const status = params.status ? String(params.status) : 'update';
  const handle = params.handle ? ` ${params.handle}` : '';
  const summary = params.summary ? String(params.summary) : JSON.stringify(params);
  const effectiveBridgeId = params.bridge_id || bridgeId || null;
  const effectiveBridgeName = params.bridge_name || bridgeName || null;
  const bridgePrefix =
    (includeBridgeInVoiceText || Boolean(params.bridge_name)) && effectiveBridgeName
      ? `${effectiveBridgeName} | `
      : '';
  return {
    jobId: params.job_id || null,
    handle: params.handle || null,
    agent,
    status,
    bridgeId: effectiveBridgeId,
    bridgeName: effectiveBridgeName,
    title: params.title || null,
    branch: params.branch || null,
    links: Array.isArray(params.links) ? params.links : [],
    summary,
    voiceText: `[Fleet update | ${bridgePrefix}${agent}${handle} (${status})]: ${summary}`,
  };
}

/**
 * Sync browser text/voice turns to Pax Bridge shared memory (`POST /api/v1/context/turns`).
 * Fails non-fatally when disabled, unconfigured, or offline.
 */
export async function syncContextTurns({
  httpUrl,
  token = '',
  authSigner = null,
  sessionId = 'browser-sidepanel',
  source = 'chrome',
  turns = [],
  enabled = true,
  fetchImpl = globalThis.fetch,
}) {
  if (!enabled) return { ok: false, skipped: 'disabled' };
  const base = String(httpUrl || '').replace(/\/+$/, '');
  if (!base) return { ok: false, skipped: 'no_url' };

  const normalizedTurns = (Array.isArray(turns) ? turns : [])
    .filter((t) => t && typeof t.text === 'string' && t.text.trim())
    .map((t) => ({
      ...(t.id ? { id: String(t.id) } : {}),
      role: t.role === 'user' ? 'user' : 'assistant',
      text: t.text.trim(),
      ...(typeof t.ts === 'number'
        ? { ts: t.ts > 1e12 ? t.ts / 1000 : t.ts }
        : {}),
    }));

  if (normalizedTurns.length === 0) return { ok: false, skipped: 'empty' };

  const cleanSource = String(source || 'chrome').trim() || 'chrome';
  const url = `${base}/api/v1/context/turns`;
  const bodyStr = JSON.stringify({
    session_id: sessionId,
    source: cleanSource,
    turns: normalizedTurns,
  });

  const headers = {
    'Content-Type': 'application/json',
    'X-Pax-Client': cleanSource,
  };
  if (typeof authSigner === 'function') {
    const signed = await authSigner({ method: 'POST', url, body: bodyStr });
    Object.assign(headers, signed);
  } else if (token) {
    headers.Authorization = `Bearer ${token}`;
  }

  try {
    const res = await invokeFetch(fetchImpl, url, {
      method: 'POST',
      headers,
      body: bodyStr,
    });
    if (!res.ok) {
      return { ok: false, status: res.status, error: `HTTP ${res.status}` };
    }
    const body = res.status === 204 ? {} : await res.json().catch(() => ({}));
    return { ok: true, status: res.status, ...body };
  } catch (err) {
    return { ok: false, error: err?.message || String(err) };
  }
}

/**
 * Push a normalized ChatGPT thread to Pax Bridge's chunked archive ingestion endpoint
 * (`POST /api/v1/imports/chatgpt/batch`).
 */
export async function syncChatGptThread({
  httpUrl,
  token = '',
  authSigner = null,
  conversation,
  fetchImpl = globalThis.fetch,
}) {
  const base = String(httpUrl || '').replace(/\/+$/, '');
  if (!base) return { ok: false, error: 'No paired Pax Bridge URL configured.' };
  if (!conversation || !conversation.conversation_id || !Array.isArray(conversation.turns) || conversation.turns.length === 0) {
    return { ok: false, error: 'Conversation payload is empty.' };
  }

  const url = `${base}/api/v1/imports/chatgpt/batch`;
  const bodyStr = JSON.stringify({
    origin: 'chrome',
    conversations: [conversation],
  });

  const headers = {
    'Content-Type': 'application/json',
    'X-Pax-Client': 'chrome',
  };
  if (typeof authSigner === 'function') {
    const signed = await authSigner({ method: 'POST', url, body: bodyStr });
    Object.assign(headers, signed);
  } else if (token) {
    headers.Authorization = `Bearer ${token}`;
  }

  try {
    const res = await invokeFetch(fetchImpl, url, {
      method: 'POST',
      headers,
      body: bodyStr,
    });
    const body = await res.json().catch(() => ({}));
    if (!res.ok) {
      return {
        ok: false,
        status: res.status,
        error: body?.detail || body?.error?.message || `HTTP ${res.status}`,
      };
    }
    return { ok: true, status: res.status, ...body };
  } catch (err) {
    return { ok: false, error: err?.message || String(err) };
  }
}

/**
 * Browser-side MCP SSE client for Pax Fleet Bridge (`/mcp_server/sse` + `/mcp_server/messages`).
 */
export class McpSseClient {
  constructor({
    httpUrl = '',
    token = '',
    authSigner = null,
    bridgeId = '',
    bridgeName = '',
    incognito = false,
    autoReconnect = true,
    clientSource = 'chrome',
    clientInfo = { name: 'pax-chrome-sidepanel', version: '0.5.3' },
    fetchImpl = null,
    onStatusChange = null,
    onFleetUpdate = null,
    onNotification = null,
  } = {}) {
    this.httpUrl = String(httpUrl || '').replace(/\/+$/, '');
    this.token = String(token || '');
    this.authSigner = typeof authSigner === 'function' ? authSigner : null;
    this.bridgeId = String(bridgeId || '');
    this.bridgeName = String(bridgeName || '');
    this.incognito = Boolean(incognito);
    this.autoReconnect = Boolean(autoReconnect);
    this.clientSource = String(clientSource || 'chrome').trim() || 'chrome';
    this.clientInfo = clientInfo;
    this.fetchImpl = fetchImpl;

    this.onStatusChange = onStatusChange;
    this.onFleetUpdate = onFleetUpdate;
    this.onNotification = onNotification;

    this.status = 'disconnected'; // 'disconnected' | 'connecting' | 'connected' | 'error'
    this.lastError = null;
    this.authError = false;
    this.endpointPath = null;
    this.sessionId = null;
    this.instructions = '';
    this.serverInfo = null;
    this.tools = [];
    this.geminiTools = [];

    this._abortController = null;
    this._closed = false;
    this._reconnectTimer = null;
    this._reconnectAttempt = 0;
    this._rpcSeq = 0;
    this._pendingRpc = new Map();
    this._connectPromise = null;
  }

  get isConnected() {
    return this.status === 'connected' && Boolean(this.endpointPath);
  }

  getState() {
    return {
      status: this.status,
      lastError: this.lastError,
      authError: this.authError,
      httpUrl: this.httpUrl,
      bridgeId: this.serverInfo?.bridge_id || this.bridgeId || '',
      toolCount: this.tools.length,
      serverName: this.serverInfo?.bridge_name || this.serverInfo?.name || this.bridgeName || '',
      instructionsLength: this.instructions.length,
    };
  }

  _emitStatus(status, error = null) {
    this.status = status;
    this.lastError = error;
    if (typeof this.onStatusChange === 'function') {
      try {
        this.onStatusChange(this.getState());
      } catch {
        // Isolate callback errors
      }
    }
  }

  async _buildAuthHeaders({ method, url, body = '', extra = {} }) {
    const headers = { ...extra };
    if (typeof this.authSigner === 'function') {
      const signed = await this.authSigner({ method, url, body });
      Object.assign(headers, signed);
    } else if (this.token) {
      headers.Authorization = `Bearer ${this.token}`;
    }
    if (this.clientSource) {
      headers['X-Pax-Client'] = this.clientSource;
    }
    if (this.incognito) {
      headers['x-fleet-incognito'] = '1';
    }
    return headers;
  }

  updateConfig({ httpUrl, token, authSigner, incognito, bridgeId, bridgeName }) {
    const nextUrl = httpUrl !== undefined ? String(httpUrl || '').replace(/\/+$/, '') : this.httpUrl;
    const nextToken = token !== undefined ? String(token || '') : this.token;
    const nextSigner =
      authSigner !== undefined ? (typeof authSigner === 'function' ? authSigner : null) : this.authSigner;
    const nextIncognito = incognito !== undefined ? Boolean(incognito) : this.incognito;

    const changed =
      nextUrl !== this.httpUrl ||
      nextToken !== this.token ||
      nextSigner !== this.authSigner ||
      nextIncognito !== this.incognito;
    this.httpUrl = nextUrl;
    this.token = nextToken;
    this.authSigner = nextSigner;
    this.incognito = nextIncognito;
    if (bridgeId !== undefined) this.bridgeId = String(bridgeId || '');
    if (bridgeName !== undefined) this.bridgeName = String(bridgeName || '');
    if (changed) {
      this.authError = false;
    }
    return changed;
  }

  async connect() {
    if (this._connectPromise) return this._connectPromise;
    this._closed = false;
    this._clearReconnectTimer();

    if (!this.httpUrl) {
      this._emitStatus('disconnected', 'No Bridge HTTP URL configured');
      return false;
    }

    this._connectPromise = this._connectInternal().finally(() => {
      this._connectPromise = null;
    });
    return this._connectPromise;
  }

  async _connectInternal() {
    this._abortActiveStream();
    this.endpointPath = null;
    this.sessionId = null;
    this.authError = false;
    this._emitStatus('connecting', null);

    const ac = new AbortController();
    this._abortController = ac;

    let res;
    try {
      const sseUrl = `${this.httpUrl}/mcp_server/sse`;
      const headers = await this._buildAuthHeaders({
        method: 'GET',
        url: sseUrl,
        body: '',
        extra: { Accept: 'text/event-stream' },
      });
      res = await invokeFetch(this.fetchImpl, sseUrl, {
        method: 'GET',
        headers,
        signal: ac.signal,
      });
    } catch (err) {
      if (this._closed) return false;
      const msg = err?.message || String(err);
      this._emitStatus('error', `MCP SSE connect failed: ${msg}`);
      this._scheduleReconnect();
      return false;
    }

    if (!res.ok) {
      const isAuthFailure = res.status === 401 || res.status === 403;
      this.authError = isAuthFailure;
      const errMsg = isAuthFailure
        ? this.authSigner
          ? 'MCP unauthorized: re-pair device via Ed25519 in Bridge tab'
          : 'MCP unauthorized: add Bridge Bearer token or pair via Ed25519'
        : `MCP SSE HTTP ${res.status}`;
      this._emitStatus('error', errMsg);
      if (!isAuthFailure) {
        this._scheduleReconnect();
      }
      return false;
    }

    if (!res.body || typeof res.body.getReader !== 'function') {
      this._emitStatus('error', 'MCP SSE stream body unavailable');
      return false;
    }

    let resolveEndpoint;
    let rejectEndpoint;
    const endpointPromise = new Promise((resolve, reject) => {
      resolveEndpoint = resolve;
      rejectEndpoint = reject;
    });
    const endpointTimer = setTimeout(() => {
      rejectEndpoint(new Error('Timed out waiting for MCP SSE endpoint event'));
    }, 10000);

    // Start background stream reader
    this._readSseStream(res.body, ac, (endpoint) => {
      clearTimeout(endpointTimer);
      resolveEndpoint(endpoint);
    }, (err) => {
      clearTimeout(endpointTimer);
      rejectEndpoint(err);
    });

    try {
      this.endpointPath = await endpointPromise;
      try {
        const parsedEp = new URL(this.endpointPath, 'http://pax.local');
        this.sessionId = parsedEp.searchParams.get('session_id') || null;
      } catch {
        this.sessionId = null;
      }

      const initResult = await this.rpc('initialize', {
        protocolVersion: '2024-11-05',
        capabilities: {},
        clientInfo: this.clientInfo,
      });
      this.instructions = String(initResult?.instructions || '').trim();
      this.serverInfo = initResult?.serverInfo || null;

      // Send MCP notifications/initialized (best-effort)
      await this.notify('notifications/initialized', {}).catch(() => {});

      const toolsResult = await this.rpc('tools/list', {});
      this.tools = Array.isArray(toolsResult?.tools) ? toolsResult.tools : [];
      this.geminiTools = sanitizeMcpToolsForGemini(this.tools);

      this._reconnectAttempt = 0;
      this._emitStatus('connected', null);
      return true;
    } catch (err) {
      clearTimeout(endpointTimer);
      if (this._closed) return false;
      const msg = err?.message || String(err);
      this._abortActiveStream();
      this._emitStatus('error', msg);
      this._scheduleReconnect();
      return false;
    }
  }

  async _readSseStream(body, ac, onEndpoint, onEarlyFail) {
    const reader = body.getReader();
    const decoder = new TextDecoder();
    let buffer = '';
    let gotEndpoint = false;

    try {
      while (true) {
        const { value, done } = await reader.read();
        if (done) break;
        buffer += decoder.decode(value, { stream: true });
        buffer = buffer.replace(/\r\n/g, '\n');

        let sep;
        while ((sep = buffer.indexOf('\n\n')) !== -1) {
          const block = buffer.slice(0, sep);
          buffer = buffer.slice(sep + 2);
          const parsed = parseSseEventBlock(block);
          if (!parsed) continue;

          if (parsed.event === 'endpoint' && !gotEndpoint) {
            gotEndpoint = true;
            onEndpoint(parsed.data.trim());
          } else if (parsed.event === 'message') {
            this._handleSseMessage(parsed.data);
          }
        }
      }
    } catch (err) {
      if (!gotEndpoint) {
        onEarlyFail(err);
      }
    } finally {
      try {
        reader.releaseLock();
      } catch {
        // Ignore release errors
      }
      if (!gotEndpoint) {
        onEarlyFail(new Error('MCP SSE stream closed before endpoint event'));
      }
      if (this._abortController === ac) {
        this._abortController = null;
        this.endpointPath = null;
        this.sessionId = null;
        this._rejectAllPending(new Error('MCP SSE connection closed'));
        if (!this._closed) {
          this._emitStatus('disconnected', 'MCP stream closed; reconnecting...');
          this._scheduleReconnect();
        }
      }
    }
  }

  _handleSseMessage(dataStr) {
    let msg;
    try {
      msg = JSON.parse(dataStr);
    } catch {
      return;
    }

    // JSON-RPC response to a pending request
    if (msg && msg.id !== undefined && msg.id !== null && this._pendingRpc.has(msg.id)) {
      const pending = this._pendingRpc.get(msg.id);
      this._pendingRpc.delete(msg.id);
      clearTimeout(pending.timer);
      if (msg.error) {
        pending.reject(new Error(msg.error.message || `MCP RPC error ${msg.error.code}`));
      } else {
        pending.resolve(msg.result);
      }
      return;
    }

    // Server-initiated notification
    if (msg && typeof msg.method === 'string') {
      if (msg.method === 'notifications/fleet_update') {
        const formatted = formatFleetUpdateNotification(msg.params || {}, {
          bridgeId: this.serverInfo?.bridge_id || this.bridgeId || null,
          bridgeName: this.serverInfo?.bridge_name || this.bridgeName || null,
        });
        if (typeof this.onFleetUpdate === 'function') {
          try {
            this.onFleetUpdate(formatted);
          } catch {
            // Isolate listener errors
          }
        }
      }
      if (typeof this.onNotification === 'function') {
        try {
          this.onNotification(msg);
        } catch {
          // Isolate listener errors
        }
      }
    }
  }

  _resolveMessageUrl() {
    if (!this.endpointPath) {
      throw new Error('MCP client is not connected');
    }
    if (this.endpointPath.startsWith('http://') || this.endpointPath.startsWith('https://')) {
      return this.endpointPath;
    }
    const path = this.endpointPath.startsWith('/') ? this.endpointPath : `/${this.endpointPath}`;
    return `${this.httpUrl}${path}`;
  }

  async notify(method, params = {}) {
    const url = this._resolveMessageUrl();
    const body = JSON.stringify({ jsonrpc: '2.0', method, params });
    const headers = await this._buildAuthHeaders({
      method: 'POST',
      url,
      body,
      extra: { 'Content-Type': 'application/json' },
    });
    const res = await invokeFetch(this.fetchImpl, url, {
      method: 'POST',
      headers,
      body,
    });
    if (!res.ok) {
      throw new Error(`MCP notification '${method}' failed with HTTP ${res.status}`);
    }
  }

  async rpc(method, params = {}, { timeoutMs = DEFAULT_RPC_TIMEOUT_MS } = {}) {
    const url = this._resolveMessageUrl();
    const id = ++this._rpcSeq;

    const responsePromise = new Promise((resolve, reject) => {
      const timer = setTimeout(() => {
        this._pendingRpc.delete(id);
        reject(new Error(`MCP RPC '${method}' timed out after ${timeoutMs}ms`));
      }, timeoutMs);
      this._pendingRpc.set(id, { resolve, reject, timer });
    });

    let postRes;
    try {
      const body = JSON.stringify({ jsonrpc: '2.0', id, method, params });
      const headers = await this._buildAuthHeaders({
        method: 'POST',
        url,
        body,
        extra: { 'Content-Type': 'application/json' },
      });
      postRes = await invokeFetch(this.fetchImpl, url, {
        method: 'POST',
        headers,
        body,
      });
    } catch (err) {
      const pending = this._pendingRpc.get(id);
      if (pending) {
        clearTimeout(pending.timer);
        this._pendingRpc.delete(id);
      }
      throw err;
    }

    if (!postRes.ok) {
      const pending = this._pendingRpc.get(id);
      if (pending) {
        clearTimeout(pending.timer);
        this._pendingRpc.delete(id);
      }
      throw new Error(`MCP POST '${method}' failed with HTTP ${postRes.status}`);
    }

    return await responsePromise;
  }

  async callTool(name, args = {}, { timeoutMs = DEFAULT_RPC_TIMEOUT_MS } = {}) {
    if (!this.isConnected) {
      const ok = await this.connect();
      if (!ok) {
        throw new Error(this.lastError || 'Pax Bridge MCP is not connected');
      }
    }
    const toolDef = this.tools.find((t) => t && t.name === name);
    const coercedArgs = coerceMcpToolArguments(toolDef?.inputSchema, args);
    const rpcResult = await this.rpc(
      'tools/call',
      {
        name,
        arguments: coercedArgs,
      },
      { timeoutMs }
    );
    return normalizeMcpToolResult(rpcResult);
  }

  _rejectAllPending(err) {
    for (const [, pending] of this._pendingRpc) {
      clearTimeout(pending.timer);
      pending.reject(err);
    }
    this._pendingRpc.clear();
  }

  _abortActiveStream() {
    if (this._abortController) {
      const ac = this._abortController;
      this._abortController = null;
      try {
        ac.abort();
      } catch {
        // Ignore abort errors
      }
    }
    this._rejectAllPending(new Error('MCP stream aborted'));
  }

  _clearReconnectTimer() {
    if (this._reconnectTimer !== null) {
      clearTimeout(this._reconnectTimer);
      this._reconnectTimer = null;
    }
  }

  _scheduleReconnect() {
    if (!this.autoReconnect || this._closed || !this.httpUrl) return;
    this._clearReconnectTimer();
    const delay = Math.min(1000 * Math.pow(2, this._reconnectAttempt), MAX_RECONNECT_DELAY_MS);
    this._reconnectAttempt += 1;
    this._reconnectTimer = setTimeout(() => {
      this._reconnectTimer = null;
      if (!this._closed) {
        this.connect();
      }
    }, delay);
  }

  close() {
    this._closed = true;
    this.authError = false;
    this._clearReconnectTimer();
    this._abortActiveStream();
    this.endpointPath = null;
    this.sessionId = null;
    this._emitStatus('disconnected', null);
  }
}
