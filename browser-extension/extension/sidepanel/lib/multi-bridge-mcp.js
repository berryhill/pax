/**
 * Simultaneous Multi-Bridge MCP Aggregator for Pax Chrome Side Panel.
 *
 * Mirrors Android's `MultiBridgeMcpManager.kt` (#60):
 * - Parallel connect across all enabled bridges; offline bridges degrade gracefully
 * - Tool deduplication + optional `bridge` parameter injection on bridge-targetable tools
 * - Fan-out read/discovery tools (`list_agents`, `list_sessions`, `list_rooms`,
 *   unscoped `check_status`, `browser_status`, `manage_skills(list|search)`,
 *   `check_bridge_updates`) with `bridge_id`/`bridge_name` attribution and
 *   collision-safe `qualified_handle` (`<bridgeName>:<handle>`)
 * - Deterministic targeted routing for `dispatch_task`, `cancel_task`, `cancel_job`,
 *   room tools, and browser tools via live routing tables or explicit `bridge` param
 * - Merged `serverInstructions` briefing & attributed `notifications/fleet_update`
 */

import { McpSseClient, sanitizeMcpToolsForGemini } from './mcp-client.js';

export const BRIDGE_TARGETABLE_TOOLS = new Set([
  'dispatch_task',
  'list_agents',
  'list_sessions',
  'check_status',
  'cancel_task',
  'cancel_job',
  'manage_skills',
  'create_room',
  'list_rooms',
  'get_room_turns',
  'send_room_turn',
  'interrupt_room',
  'end_room',
  'browser_command',
  'browser_inspect',
  'browser_status',
  'get_bridge_config',
  'update_bridge_config',
  'reset_bridge_config',
  'manage_fleet_agents',
  'check_bridge_updates',
  'update_bridge',
]);

function strArg(obj, key) {
  const val = obj?.[key];
  if (typeof val !== 'string') return null;
  const trimmed = val.trim();
  return trimmed ? trimmed : null;
}

function okResult(payload) {
  const text = typeof payload === 'string' ? payload : JSON.stringify(payload);
  let response = payload;
  if (typeof payload === 'string') {
    try {
      const parsed = JSON.parse(payload);
      response = parsed && typeof parsed === 'object' && !Array.isArray(parsed)
        ? parsed
        : { result: parsed };
    } catch {
      response = { result: payload };
    }
  }
  return { response, text, isError: false };
}

function errResult(message) {
  const response = { ok: false, error: message };
  return { response, text: JSON.stringify(response), isError: true };
}

function parseResultObject(result) {
  if (!result) return null;
  if (result.response && typeof result.response === 'object' && !Array.isArray(result.response)) {
    // If normalizeMcpToolResult wrapped a plain string as `{ result: "..." }`, check if it's JSON
    if (
      Object.keys(result.response).length === 1 &&
      typeof result.response.result === 'string'
    ) {
      try {
        const parsed = JSON.parse(result.response.result);
        if (parsed && typeof parsed === 'object' && !Array.isArray(parsed)) return parsed;
      } catch {
        return null;
      }
    }
    return result.response;
  }
  if (typeof result.text === 'string' && result.text.trim().startsWith('{')) {
    try {
      const parsed = JSON.parse(result.text);
      if (parsed && typeof parsed === 'object' && !Array.isArray(parsed)) return parsed;
    } catch {
      return null;
    }
  }
  return null;
}

function isNoBrowserExtensionError(result) {
  const text = String(result?.text || result?.response?.error || '').toLowerCase();
  return (
    text.includes('no_extension') ||
    text.includes('no browser extension') ||
    text.includes('extension is not connected')
  );
}

export function maybeInjectBridgeParam(tool) {
  if (!tool || !BRIDGE_TARGETABLE_TOOLS.has(tool.name)) return tool;
  const inputSchema =
    tool.inputSchema && typeof tool.inputSchema === 'object'
      ? tool.inputSchema
      : { type: 'object', properties: {} };
  const existingProps =
    inputSchema.properties && typeof inputSchema.properties === 'object'
      ? inputSchema.properties
      : {};
  if ('bridge' in existingProps) return tool;

  return {
    ...tool,
    inputSchema: {
      ...inputSchema,
      type: inputSchema.type || 'object',
      properties: {
        ...existingProps,
        bridge: {
          type: 'string',
          description:
            'Optional target machine name or bridge_id when multiple bridges are connected',
        },
      },
    },
  };
}

export function buildMcpDisconnectedPromptNote(aggState) {
  if (!aggState || aggState.connectedCount > 0) return '';
  if (aggState.totalEnabled === 0) {
    return (
      'Runtime bridge status: No Pax Fleet Bridge is configured in this extension. ' +
      'Only local Chrome browser tools (`browser_status`, `browser_inspect`, `browser_command`) are attached right now; ' +
      'Pax shared memory (`recall_memory`/`remember_fact`) and fleet tools (`dispatch_task`, rooms, skills) are unavailable until a bridge is added in the Bridge tab.'
    );
  }
  const firstErr = (aggState.bridges || []).find((b) => b.lastError)?.lastError || '';
  if (aggState.hasAuthError) {
    return (
      `Runtime bridge status: Pax Fleet Bridge authentication failed (${firstErr || 'HTTP 401 Unauthorized'}). ` +
      'Only local Chrome browser tools (`browser_status`, `browser_inspect`, `browser_command`) are attached right now — ' +
      'Pax memory (`recall_memory`/`remember_fact`) and fleet tools are NOT attached. ' +
      'If the user asks about prior Pax conversations, memory, or fleet agents, tell them directly that Pax Bridge is unauthorized and they need to add their Bridge Bearer token or pair via Ed25519 (`pax-bridge pair`) in the Side Panel Bridge tab.'
    );
  }
  return (
    `Runtime bridge status: Pax Fleet Bridge is currently offline${firstErr ? ` (${firstErr})` : ''}. ` +
    'Only local Chrome browser tools (`browser_status`, `browser_inspect`, `browser_command`) are attached right now — ' +
    'Pax memory (`recall_memory`/`remember_fact`) and fleet tools are temporarily unavailable until the bridge reconnects (check the Bridge tab).'
  );
}

export function getMcpBannerInfo(aggState) {
  if (!aggState || aggState.totalEnabled === 0 || aggState.connectedCount > 0) return null;
  if (aggState.status === 'connecting') return null;
  if (aggState.hasAuthError) {
    return {
      level: 'warn',
      text: 'Pax Bridge unauthorized — paste FLEET_BEARER_TOKEN or pair via Ed25519 in Bridge to enable memory & fleet tools.',
      actionLabel: 'Open Bridge',
    };
  }
  if (aggState.status === 'error') {
    const firstErr = (aggState.bridges || []).find((b) => b.lastError)?.lastError;
    return {
      level: 'warn',
      text: firstErr
        ? `Pax Bridge offline (${firstErr}) — only local browser tools are attached.`
        : 'Pax Bridge offline — only local browser tools are attached.',
      actionLabel: 'Open Bridge',
    };
  }
  return null;
}

export class MultiBridgeMcpManager {
  constructor({
    clientFactory = null,
    authSignerProvider = null,
    fetchImpl = null,
    incognito = false,
    onStateChange = null,
    onFleetUpdate = null,
    onBridgeMetadata = null,
  } = {}) {
    this.clientFactory = clientFactory;
    this.authSignerProvider = authSignerProvider;
    this.fetchImpl = fetchImpl;
    this.incognito = Boolean(incognito);
    this.onStateChange = onStateChange;
    this.onFleetUpdate = onFleetUpdate;
    this.onBridgeMetadata = onBridgeMetadata;

    /** @type {Map<string, { bridge: object, client: McpSseClient }>} */
    this.slots = new Map();

    // Live routing tables (mirroring Android MultiBridgeMcpManager.kt)
    this.agentOwners = new Map(); // lower(agent/alias) -> Set<bridgeKey>
    this.sessionOwners = new Map(); // job_id or "<lowerBridgeName>:<lowerHandle>" -> bridgeKey
    this.handleOwners = new Map(); // lower(handle) -> Set<bridgeKey>
    this.roomOwners = new Map(); // room_id -> bridgeKey
    this.toolOwners = new Map(); // toolName -> Set<bridgeKey>
    this.browserClientOwners = new Map(); // clientId -> bridgeKey
    this.bridgesWithBrowsers = new Set(); // bridgeKey

    this.tools = [];
    this.geminiTools = [];
  }

  get isConnected() {
    return this._connectedSlots().length > 0;
  }

  isBridgeConnected(id) {
    return Boolean(this.slots.get(id)?.client?.isConnected);
  }

  getBridgeSessionId(id) {
    return this.slots.get(id)?.client?.sessionId || null;
  }

  get instructions() {
    return this.mergedServerInstructions();
  }

  _slotKey(slot) {
    return slot.bridge.bridgeId || slot.bridge.id;
  }

  _displayName(slot) {
    return (
      slot.bridge.name ||
      slot.client.serverInfo?.bridge_name ||
      slot.bridge.lastSeenBridgeName ||
      slot.bridge.bridgeId ||
      slot.bridge.id
    );
  }

  _connectedSlots() {
    const list = [];
    for (const slot of this.slots.values()) {
      if (slot.client.isConnected) {
        list.push(slot);
      }
    }
    return list;
  }

  _rebuildAggregatedTools() {
    const seen = new Map();
    this.toolOwners.clear();

    for (const slot of this._connectedSlots()) {
      const key = this._slotKey(slot);
      const clientTools = Array.isArray(slot.client.tools) ? slot.client.tools : [];
      for (const tool of clientTools) {
        if (!tool || !tool.name) continue;
        if (!this.toolOwners.has(tool.name)) {
          this.toolOwners.set(tool.name, new Set());
        }
        this.toolOwners.get(tool.name).add(key);
        if (!seen.has(tool.name)) {
          seen.set(tool.name, maybeInjectBridgeParam(tool));
        }
      }
    }

    this.tools = Array.from(seen.values());
    this.geminiTools = sanitizeMcpToolsForGemini(this.tools);
  }

  _emitState() {
    this._rebuildAggregatedTools();
    if (typeof this.onStateChange === 'function') {
      try {
        this.onStateChange(this.getAggregateState());
      } catch {
        // Isolate callback errors
      }
    }
  }

  getAggregateState() {
    const bridges = [];
    let connectedCount = 0;
    let connectingCount = 0;
    let offlineCount = 0;

    for (const slot of this.slots.values()) {
      const st = slot.client.getState();
      const status = slot.client.isConnected
        ? 'connected'
        : st.status === 'connecting'
        ? 'connecting'
        : 'offline';
      if (status === 'connected') connectedCount += 1;
      else if (status === 'connecting') connectingCount += 1;
      else offlineCount += 1;

      bridges.push({
        id: slot.bridge.id,
        bridgeId: this._slotKey(slot),
        name: this._displayName(slot),
        httpUrl: slot.bridge.httpUrl,
        authMode: slot.bridge.authMode || 'bearer',
        status,
        rawStatus: st.status,
        lastError: st.lastError || null,
        authError: Boolean(st.authError),
        toolCount: Array.isArray(slot.client.tools) ? slot.client.tools.length : 0,
      });
    }

    const totalEnabled = this.slots.size;
    let aggregateStatus = 'disconnected';
    if (totalEnabled === 0) {
      aggregateStatus = 'disconnected';
    } else if (connectedCount === totalEnabled) {
      aggregateStatus = 'connected';
    } else if (connectedCount > 0) {
      aggregateStatus = 'partial';
    } else if (connectingCount > 0) {
      aggregateStatus = 'connecting';
    } else {
      aggregateStatus = 'error';
    }

    return {
      status: aggregateStatus,
      connectedCount,
      connectingCount,
      offlineCount,
      totalEnabled,
      hasAuthError: bridges.some((b) => b.authError && b.status !== 'connected'),
      toolCount: this.tools.length,
      bridges,
    };
  }

  _createClient(bridge) {
    const authSigner =
      bridge.authMode === 'ed25519' && typeof this.authSignerProvider === 'function'
        ? this.authSignerProvider(bridge)
        : null;

    const callbacks = {
      onStatusChange: (mcpState) => {
        const slot = this.slots.get(bridge.id);
        if (slot && mcpState.status === 'connected' && slot.client.serverInfo) {
          const srvId = slot.client.serverInfo.bridge_id;
          const srvName = slot.client.serverInfo.bridge_name || slot.client.serverInfo.name;
          if (srvId && slot.bridge.bridgeId === slot.bridge.id) {
            slot.bridge.bridgeId = srvId;
          }
          if (srvName) {
            slot.bridge.lastSeenBridgeName = srvName;
            if (!slot.bridge.name || slot.bridge.name === 'Local Bridge') {
              slot.bridge.name = srvName;
            }
          }
          if (typeof this.onBridgeMetadata === 'function' && (srvId || srvName)) {
            try {
              this.onBridgeMetadata(bridge.id, { bridgeId: srvId, bridgeName: srvName });
            } catch {
              // Isolate listener errors
            }
          }
        }
        this._emitState();
      },
      onFleetUpdate: (update) => {
        const slot = this.slots.get(bridge.id);
        const bridgeId = slot ? this._slotKey(slot) : bridge.bridgeId || bridge.id;
        const bridgeName = slot ? this._displayName(slot) : bridge.name || bridgeId;
        const attributed = {
          ...update,
          bridgeId: update.bridgeId || bridgeId,
          bridgeName: update.bridgeName || bridgeName,
        };
        if (
          attributed.voiceText &&
          !attributed.voiceText.includes(bridgeName) &&
          this.slots.size > 1
        ) {
          attributed.voiceText = `[Fleet update | ${bridgeName} | ${attributed.agent}${
            attributed.handle ? ` ${attributed.handle}` : ''
          } (${attributed.status})]: ${attributed.summary}`;
        }
        if (typeof this.onFleetUpdate === 'function') {
          try {
            this.onFleetUpdate(attributed);
          } catch {
            // Isolate listener errors
          }
        }
      },
    };

    if (typeof this.clientFactory === 'function') {
      return this.clientFactory(bridge, {
        incognito: this.incognito,
        authSigner,
        fetchImpl: this.fetchImpl,
        ...callbacks,
      });
    }

    return new McpSseClient({
      httpUrl: bridge.httpUrl,
      token: bridge.authMode === 'bearer' ? bridge.token || '' : '',
      authSigner,
      bridgeId: bridge.bridgeId || bridge.id,
      bridgeName: bridge.name || bridge.lastSeenBridgeName || '',
      incognito: this.incognito,
      fetchImpl: this.fetchImpl,
      ...callbacks,
    });
  }

  _pruneRoutingForBridgeKey(bridgeKey) {
    for (const set of this.agentOwners.values()) set.delete(bridgeKey);
    for (const set of this.handleOwners.values()) set.delete(bridgeKey);
    for (const set of this.toolOwners.values()) set.delete(bridgeKey);
    for (const [k, v] of this.sessionOwners.entries()) {
      if (v === bridgeKey) this.sessionOwners.delete(k);
    }
    for (const [k, v] of this.roomOwners.entries()) {
      if (v === bridgeKey) this.roomOwners.delete(k);
    }
    for (const [k, v] of this.browserClientOwners.entries()) {
      if (v === bridgeKey) this.browserClientOwners.delete(k);
    }
    this.bridgesWithBrowsers.delete(bridgeKey);
  }

  detachBridge(id) {
    const slot = this.slots.get(id);
    if (!slot) return;
    const key = this._slotKey(slot);
    this.slots.delete(id);
    try {
      slot.client.close();
    } catch {
      // Ignore close errors
    }
    this._pruneRoutingForBridgeKey(key);
    this._emitState();
  }

  /**
   * Synchronize active MCP connections to match `enabledBridges`.
   * Connects all new/changed bridges in parallel without letting an offline bridge block others.
   */
  async syncBridges(enabledBridges = [], { incognito, forceReconnect = false } = {}) {
    if (incognito !== undefined) {
      this.incognito = Boolean(incognito);
    }

    const desiredById = new Map();
    for (const b of enabledBridges) {
      if (b && b.enabled !== false && b.httpUrl) {
        desiredById.set(b.id, { ...b });
      }
    }

    // Detach removed or disabled bridges
    for (const existingId of Array.from(this.slots.keys())) {
      if (!desiredById.has(existingId)) {
        this.detachBridge(existingId);
      }
    }

    // Attach new bridges or update changed configs
    const connectPromises = [];
    for (const [id, bridge] of desiredById.entries()) {
      const existing = this.slots.get(id);
      if (existing) {
        const configChanged =
          existing.bridge.httpUrl !== bridge.httpUrl ||
          existing.bridge.authMode !== bridge.authMode ||
          existing.bridge.token !== bridge.token ||
          existing.bridge.bridgePubkey !== bridge.bridgePubkey ||
          existing.client.incognito !== this.incognito;

        existing.bridge = { ...existing.bridge, ...bridge };
        if (configChanged) {
          const nextSigner =
            bridge.authMode === 'ed25519' && typeof this.authSignerProvider === 'function'
              ? this.authSignerProvider(bridge)
              : null;
          existing.client.updateConfig({
            httpUrl: bridge.httpUrl,
            token: bridge.authMode === 'bearer' ? bridge.token || '' : '',
            authSigner: nextSigner,
            incognito: this.incognito,
            bridgeId: bridge.bridgeId || bridge.id,
            bridgeName: bridge.name || bridge.lastSeenBridgeName || '',
          });
        }
        const shouldConnect =
          forceReconnect ||
          configChanged ||
          existing.client.status === 'disconnected' ||
          (existing.client.status === 'error' && !existing.client.authError);
        if (shouldConnect) {
          connectPromises.push(existing.client.connect().catch(() => false));
        }
      } else {
        const client = this._createClient(bridge);
        this.slots.set(id, { bridge, client });
        connectPromises.push(client.connect().catch(() => false));
      }
    }

    if (connectPromises.length > 0) {
      await Promise.allSettled(connectPromises);
    }

    this._emitState();

    // Best-effort warm-up of agent routing table when >1 bridges are connected
    const connected = this._connectedSlots();
    if (connected.length > 1) {
      await this._fanOutListAgents(connected, {}).catch(() => {});
    }

    return this.getAggregateState();
  }

  async reconnectBridge(id) {
    const slot = this.slots.get(id);
    if (!slot) return false;
    const ok = await slot.client.connect().catch(() => false);
    this._emitState();
    return ok;
  }

  async reconnectAll() {
    const tasks = [];
    for (const slot of this.slots.values()) {
      tasks.push(slot.client.connect().catch(() => false));
    }
    await Promise.allSettled(tasks);
    this._emitState();
    return this.getAggregateState();
  }

  /**
   * Combine `serverInstructions` from all connected bridges.
   * Single-bridge passthrough when 1 bridge is connected; sectioned briefing when >1.
   */
  mergedServerInstructions() {
    const connected = this._connectedSlots();
    if (connected.length === 0) return '';
    if (connected.length === 1) {
      return String(connected[0].client.instructions || '').trim();
    }

    const lines = [
      `## Multi-Bridge Fleet Mode (${connected.length} bridges connected simultaneously)`,
      `You are connected directly to multiple machines at once: ${connected
        .map((s) => `${this._displayName(s)} (bridge_id=${this._slotKey(s)})`)
        .join(', ')}.`,
      '- Tools like `list_agents`, `list_sessions`, `check_status`, `list_rooms`, `browser_status`, `check_bridge_updates`, and `manage_skills(list|search)` automatically fan out across all connected bridges.',
      '- When dispatching a task or targeting an agent/browser on a specific machine (or if the same agent name exists on multiple machines), pass the optional `bridge` parameter (machine name or bridge_id).',
      '',
    ];

    for (const slot of connected) {
      const inst = String(slot.client.instructions || '').trim();
      if (inst) {
        lines.push(`=== Bridge: ${this._displayName(slot)} (${this._slotKey(slot)}) ===`);
        lines.push(inst);
        lines.push('');
      }
    }

    return lines.join('\n').trim();
  }

  async callTool(name, args = {}, options = {}) {
    const connected = this._connectedSlots();
    if (connected.length === 0) {
      return errResult(
        'No fleet bridges are currently connected. Check your Paired Bridges in the Bridge tab.'
      );
    }

    const safeArgs = args && typeof args === 'object' && !Array.isArray(args) ? args : {};
    const explicitBridgeQuery = strArg(safeArgs, 'bridge');
    const forwardedArgs = { ...safeArgs };
    delete forwardedArgs.bridge;

    // Intercept multi-bridge update fan-out / bridge="all"
    if (
      name === 'check_bridge_updates' &&
      (!explicitBridgeQuery || explicitBridgeQuery.toLowerCase() === 'all')
    ) {
      return this._fanOutCheckBridgeUpdates(connected, forwardedArgs, options);
    }
    if (name === 'update_bridge' && explicitBridgeQuery?.toLowerCase() === 'all') {
      return this._updateAllOutdatedBridges(connected, forwardedArgs, options);
    }

    // Explicit bridge targeting
    if (explicitBridgeQuery) {
      const target = this._resolveSlotByQuery(connected, explicitBridgeQuery);
      if (!target) {
        const available = connected
          .map((s) => `${this._displayName(s)} (${this._slotKey(s)})`)
          .join(', ');
        return errResult(
          `Bridge '${explicitBridgeQuery}' is not connected. Connected bridges: ${available}`
        );
      }
      const res = await this._executeOnSlot(target, name, forwardedArgs, options);
      this._recordRoutingMetadata(name, target, res);
      return res;
    }

    switch (name) {
      case 'list_agents':
        return this._fanOutListAgents(connected, forwardedArgs, options);
      case 'list_sessions':
        return this._fanOutListSessions(connected, forwardedArgs, options);
      case 'list_rooms':
        return this._fanOutListRooms(connected, forwardedArgs, options);
      case 'check_status':
        return this._routeOrFanOutCheckStatus(connected, forwardedArgs, options);
      case 'manage_skills':
        return this._routeOrFanOutManageSkills(connected, forwardedArgs, options);
      case 'dispatch_task':
        return this._routeDispatchTask(connected, forwardedArgs, options);
      case 'cancel_task':
      case 'cancel_job':
        return this._routeBySessionOrJobId(connected, name, forwardedArgs, options);
      case 'create_room': {
        const target = this._resolveRoomCreateTarget(connected, forwardedArgs);
        if (!target) {
          return errResult(
            "Ambiguous room participants across multiple bridges; specify the 'bridge' parameter."
          );
        }
        const res = await this._executeOnSlot(target, name, forwardedArgs, options);
        this._recordRoutingMetadata(name, target, res);
        return res;
      }
      case 'send_room_turn':
      case 'interrupt_room':
      case 'end_room':
      case 'get_room_turns':
        return this._routeByRoomId(connected, name, forwardedArgs, options);
      case 'browser_status':
        return this._fanOutBrowserStatus(connected, forwardedArgs, options);
      case 'browser_inspect':
      case 'browser_command':
        return this._routeBrowserTool(connected, name, forwardedArgs, options);
      case 'update_bridge':
        return this._routeUpdateBridge(connected, forwardedArgs, options);
      default:
        return this._routeGenericTool(connected, name, forwardedArgs, options);
    }
  }

  // ==================== Fan-Out Read Tools ====================

  async _fanOutListAgents(connected, args, options = {}) {
    const perBridge = await Promise.all(
      connected.map(async (slot) => {
        try {
          const res = await slot.client.callTool('list_agents', args, options);
          return { slot, res, err: null };
        } catch (err) {
          return { slot, res: null, err };
        }
      })
    );

    const mergedAgents = [];
    const errors = [];

    for (const { slot, res, err } of perBridge) {
      if (err || !res || res.isError) {
        errors.push(`${this._displayName(slot)}: ${err?.message || res?.text || 'error'}`);
        continue;
      }
      const parsed = parseResultObject(res);
      const agentsArr = Array.isArray(parsed?.agents) ? parsed.agents : [];
      const key = this._slotKey(slot);

      for (const agentObj of agentsArr) {
        if (!agentObj || typeof agentObj !== 'object') continue;
        const agentName = strArg(agentObj, 'name');
        if (agentName) {
          const lower = agentName.toLowerCase();
          if (!this.agentOwners.has(lower)) this.agentOwners.set(lower, new Set());
          this.agentOwners.get(lower).add(key);
        }
        if (Array.isArray(agentObj.aliases)) {
          for (const alias of agentObj.aliases) {
            if (typeof alias === 'string' && alias.trim()) {
              const lowerAlias = alias.trim().toLowerCase();
              if (!this.agentOwners.has(lowerAlias)) this.agentOwners.set(lowerAlias, new Set());
              this.agentOwners.get(lowerAlias).add(key);
            }
          }
        }
        mergedAgents.push(this._attachBridgeAttribution(agentObj, slot));
      }
    }

    const payload = {
      bridge_count: connected.length,
      agents: mergedAgents,
      ...(errors.length > 0 ? { bridge_errors: errors } : {}),
    };
    return okResult(payload);
  }

  async _fanOutListSessions(connected, args, options = {}) {
    const perBridge = await Promise.all(
      connected.map(async (slot) => {
        try {
          const res = await slot.client.callTool('list_sessions', args, options);
          return { slot, res, err: null };
        } catch (err) {
          return { slot, res: null, err };
        }
      })
    );

    const rawEntries = [];
    const handleCounts = new Map();
    const errors = [];

    for (const { slot, res, err } of perBridge) {
      if (err || !res || res.isError) {
        errors.push(`${this._displayName(slot)}: ${err?.message || res?.text || 'error'}`);
        continue;
      }
      const parsed = parseResultObject(res);
      const arr = Array.isArray(parsed?.sessions)
        ? parsed.sessions
        : Array.isArray(parsed?.jobs)
        ? parsed.jobs
        : [];
      const key = this._slotKey(slot);

      for (const obj of arr) {
        if (!obj || typeof obj !== 'object') continue;
        rawEntries.push({ slot, obj });
        const jobId = strArg(obj, 'job_id') || strArg(obj, 'id');
        if (jobId) {
          this.sessionOwners.set(jobId, key);
        }
        const handle = strArg(obj, 'handle');
        if (handle) {
          const lowerHandle = handle.toLowerCase();
          handleCounts.set(lowerHandle, (handleCounts.get(lowerHandle) || 0) + 1);
          if (!this.handleOwners.has(lowerHandle)) this.handleOwners.set(lowerHandle, new Set());
          this.handleOwners.get(lowerHandle).add(key);
          this.sessionOwners.set(`${this._displayName(slot).toLowerCase()}:${lowerHandle}`, key);
        }
      }
    }

    const mergedSessions = rawEntries.map(({ slot, obj }) => {
      const handle = strArg(obj, 'handle');
      const collided = Boolean(handle && (handleCounts.get(handle.toLowerCase()) || 0) > 1);
      return {
        ...obj,
        bridge_id: this._slotKey(slot),
        bridge_name: this._displayName(slot),
        ...(collided ? { qualified_handle: `${this._displayName(slot)}:${handle}` } : {}),
      };
    });

    const payload = {
      bridge_count: connected.length,
      sessions: mergedSessions,
      ...(errors.length > 0 ? { bridge_errors: errors } : {}),
    };
    return okResult(payload);
  }

  async _fanOutListRooms(connected, args, options = {}) {
    const perBridge = await Promise.all(
      connected.map(async (slot) => {
        try {
          const res = await slot.client.callTool('list_rooms', args, options);
          return { slot, res, err: null };
        } catch (err) {
          return { slot, res: null, err };
        }
      })
    );

    const mergedRooms = [];
    const errors = [];

    for (const { slot, res, err } of perBridge) {
      if (err || !res || res.isError) {
        errors.push(`${this._displayName(slot)}: ${err?.message || res?.text || 'error'}`);
        continue;
      }
      const parsed = parseResultObject(res);
      const arr = Array.isArray(parsed?.rooms) ? parsed.rooms : [];
      const key = this._slotKey(slot);

      for (const obj of arr) {
        if (!obj || typeof obj !== 'object') continue;
        const roomId = strArg(obj, 'room_id') || strArg(obj, 'id');
        if (roomId) {
          this.roomOwners.set(roomId, key);
        }
        mergedRooms.push(this._attachBridgeAttribution(obj, slot));
      }
    }

    const payload = {
      bridge_count: connected.length,
      rooms: mergedRooms,
      ...(errors.length > 0 ? { bridge_errors: errors } : {}),
    };
    return okResult(payload);
  }

  async _routeOrFanOutCheckStatus(connected, args, options = {}) {
    const jobOrHandle = strArg(args, 'job_id') || strArg(args, 'handle') || strArg(args, 'session_id');
    if (jobOrHandle) {
      const resolved = this._resolveSlotByJobOrHandle(connected, jobOrHandle);
      if (resolved) {
        const cleanArgs = this._stripQualifiedHandlePrefix(args, resolved);
        const res = await this._executeOnSlot(resolved, 'check_status', cleanArgs, options);
        this._recordRoutingMetadata('check_status', resolved, res);
        return res;
      }
    }

    const perBridge = await Promise.all(
      connected.map(async (slot) => {
        try {
          const res = await slot.client.callTool('check_status', args, options);
          return { slot, res, err: null };
        } catch (err) {
          return { slot, res: null, err };
        }
      })
    );

    if (jobOrHandle) {
      const hit = perBridge.find(
        ({ res }) => res && !res.isError && !/not found/i.test(res.text || '')
      );
      if (hit) {
        this._recordRoutingMetadata('check_status', hit.slot, hit.res);
        return this._decorateResultWithBridge(hit.res, hit.slot);
      }
    }

    const bridges = perBridge.map(({ slot, res, err }) => {
      const parsed = res ? parseResultObject(res) : null;
      if (parsed) {
        return {
          ...parsed,
          bridge_id: this._slotKey(slot),
          bridge_name: this._displayName(slot),
        };
      }
      if (res) {
        return {
          bridge_id: this._slotKey(slot),
          bridge_name: this._displayName(slot),
          text: res.text || '',
        };
      }
      return {
        bridge_id: this._slotKey(slot),
        bridge_name: this._displayName(slot),
        error: err?.message || 'offline',
      };
    });

    return okResult({ bridge_count: connected.length, bridges });
  }

  async _routeOrFanOutManageSkills(connected, args, options = {}) {
    const action = (strArg(args, 'action') || 'list').toLowerCase();
    if (action === 'list' || action === 'search') {
      const perBridge = await Promise.all(
        connected.map(async (slot) => {
          try {
            const res = await slot.client.callTool('manage_skills', args, options);
            return { slot, res, err: null };
          } catch (err) {
            return { slot, res: null, err };
          }
        })
      );

      const mergedSkills = [];
      for (const { slot, res } of perBridge) {
        if (!res || res.isError) continue;
        const parsed = parseResultObject(res);
        const arr = Array.isArray(parsed?.skills)
          ? parsed.skills
          : Array.isArray(parsed?.items)
          ? parsed.items
          : [];
        for (const obj of arr) {
          if (!obj || typeof obj !== 'object') continue;
          mergedSkills.push(this._attachBridgeAttribution(obj, slot));
        }
      }

      return okResult({ bridge_count: connected.length, skills: mergedSkills });
    }

    for (const slot of connected) {
      try {
        const res = await slot.client.callTool('manage_skills', args, options);
        if (res && !res.isError) {
          return this._decorateResultWithBridge(res, slot);
        }
      } catch {
        // Try next bridge
      }
    }
    return this._executeOnSlot(connected[0], 'manage_skills', args, options);
  }

  async _fanOutCheckBridgeUpdates(connected, args, options = {}) {
    const perBridge = await Promise.all(
      connected.map(async (slot) => {
        try {
          const res = await slot.client.callTool('check_bridge_updates', args, options);
          return { slot, res, err: null };
        } catch (err) {
          return { slot, res: null, err };
        }
      })
    );

    const bridges = [];
    const errors = [];
    let outdatedCount = 0;

    for (const { slot, res, err } of perBridge) {
      if (err || !res || res.isError) {
        const msg = err?.message || res?.text || 'error';
        errors.push(`${this._displayName(slot)}: ${msg}`);
        bridges.push({
          bridge_id: this._slotKey(slot),
          bridge_name: this._displayName(slot),
          error: msg,
        });
        continue;
      }
      const parsed = parseResultObject(res);
      if (parsed) {
        if (parsed.update_available === true) outdatedCount += 1;
        bridges.push(this._attachBridgeAttribution(parsed, slot));
      } else {
        bridges.push({
          bridge_id: this._slotKey(slot),
          bridge_name: this._displayName(slot),
          text: res.text || '',
        });
      }
    }

    return okResult({
      bridge_count: connected.length,
      outdated_count: outdatedCount,
      any_update_available: outdatedCount > 0,
      bridges,
      ...(errors.length > 0 ? { bridge_errors: errors } : {}),
    });
  }

  async _routeUpdateBridge(connected, args, options = {}) {
    if (connected.length === 1) {
      return this._executeOnSlot(connected[0], 'update_bridge', args, options);
    }
    const names = connected.map((s) => this._displayName(s)).join(', ');
    return errResult(
      `Multiple bridges are connected (${names}). Specify the 'bridge' parameter with a machine name, bridge_id, or 'all' to update all outdated bridges sequentially.`
    );
  }

  async _updateAllOutdatedBridges(connected, args, options = {}) {
    const explicitTarget = strArg(args, 'target');
    const confirmed = args.confirmed === true;

    const checks = await Promise.all(
      connected.map(async (slot) => {
        try {
          const res = await slot.client.callTool('check_bridge_updates', { refresh: true }, options);
          return { slot, res, err: null };
        } catch (err) {
          return { slot, res: null, err };
        }
      })
    );

    const outdated = [];
    const skipped = [];
    const checkErrors = [];

    for (const { slot, res, err } of checks) {
      if (err || !res || res.isError) {
        checkErrors.push(`${this._displayName(slot)}: ${err?.message || res?.text || 'error'}`);
        continue;
      }
      const parsed = parseResultObject(res);
      const needsUpdate =
        Boolean(explicitTarget) ||
        parsed?.update_available === true ||
        parsed?.extensions_stale === true;
      if (needsUpdate) {
        outdated.push({ slot, parsed });
      } else {
        skipped.push({
          bridge_id: this._slotKey(slot),
          bridge_name: this._displayName(slot),
          status: 'up_to_date',
          ...(parsed?.current_version ? { current_version: parsed.current_version } : {}),
          ...(parsed?.current_sha ? { current_sha: parsed.current_sha } : {}),
        });
      }
    }

    if (outdated.length === 0) {
      return okResult({
        bridge_count: connected.length,
        updated_count: 0,
        status: 'up_to_date',
        skipped,
        ...(checkErrors.length > 0 ? { bridge_errors: checkErrors } : {}),
      });
    }

    if (!confirmed) {
      return okResult({
        applied: false,
        confirmation_required: true,
        target_bridges: outdated.map(({ slot, parsed }) => ({
          bridge_id: this._slotKey(slot),
          bridge_name: this._displayName(slot),
          ...(parsed?.current_version ? { current_version: parsed.current_version } : {}),
          ...(parsed?.latest_version ? { latest_version: parsed.latest_version } : {}),
        })),
        skipped,
        message: `Updating ${outdated.length} bridge(s) (${outdated
          .map(({ slot }) => this._displayName(slot))
          .join(', ')}) requires explicit confirmation (confirmed=true).`,
      });
    }

    const results = [];
    let updatedCount = 0;
    for (const { slot } of outdated) {
      const res = await this._executeOnSlot(slot, 'update_bridge', args, options);
      const parsed = parseResultObject(res);
      if (parsed) {
        if (parsed.applied === true) updatedCount += 1;
        results.push(
          parsed.bridge_id ? parsed : this._attachBridgeAttribution(parsed, slot)
        );
      } else {
        results.push({
          bridge_id: this._slotKey(slot),
          bridge_name: this._displayName(slot),
          is_error: Boolean(res.isError),
          text: res.text || '',
        });
      }
    }

    return okResult({
      bridge_count: connected.length,
      updated_count: updatedCount,
      results,
      skipped,
      ...(checkErrors.length > 0 ? { bridge_errors: checkErrors } : {}),
    });
  }

  // ==================== Browser Fan-Out & Routing ====================

  async _fanOutBrowserStatus(connected, args, options = {}) {
    if (connected.length === 1) {
      const res = await this._executeOnSlot(connected[0], 'browser_status', args, options);
      this._recordBrowserStatusFromResult(connected[0], res);
      return res;
    }

    const requestedClientId = strArg(args, 'client_id') || strArg(args, 'clientId');
    if (requestedClientId) {
      const ownerKey = this.browserClientOwners.get(requestedClientId);
      const target = connected.find((s) => this._slotKey(s) === ownerKey);
      if (target) {
        const res = await this._executeOnSlot(target, 'browser_status', args, options);
        this._recordBrowserStatusFromResult(target, res);
        return res;
      }
    }

    const perBridge = await Promise.all(
      connected.map(async (slot) => {
        try {
          const res = await slot.client.callTool('browser_status', args, options);
          return { slot, res, err: null };
        } catch (err) {
          return { slot, res: null, err };
        }
      })
    );

    const mergedClients = [];
    const mergedTabs = [];
    let hasTabs = false;
    const errors = [];

    for (const { slot, res, err } of perBridge) {
      if (err || !res || res.isError) {
        errors.push(`${this._displayName(slot)}: ${err?.message || res?.text || 'error'}`);
        continue;
      }
      this._recordBrowserStatusFromResult(slot, res);
      const parsed = parseResultObject(res);
      if (!parsed) continue;

      if (Array.isArray(parsed.clients)) {
        for (const c of parsed.clients) {
          if (c && typeof c === 'object') {
            mergedClients.push(this._attachBridgeAttribution(c, slot));
          }
        }
      }
      const tabsArr = Array.isArray(parsed.tabs)
        ? parsed.tabs
        : Array.isArray(parsed.tabs?.tabs)
        ? parsed.tabs.tabs
        : null;
      if (tabsArr) {
        hasTabs = true;
        for (const t of tabsArr) {
          if (t && typeof t === 'object') {
            mergedTabs.push(this._attachBridgeAttribution(t, slot));
          }
        }
      }
    }

    return okResult({
      connected: mergedClients.length > 0,
      bridge_count: connected.length,
      clients: mergedClients,
      ...(hasTabs ? { tabs: mergedTabs } : {}),
      ...(errors.length > 0 ? { bridge_errors: errors } : {}),
    });
  }

  async _discoverBrowserOwners(connected, options = {}) {
    await Promise.all(
      connected.map(async (slot) => {
        try {
          const res = await slot.client.callTool(
            'browser_status',
            { include_tabs: false },
            options
          );
          if (res && !res.isError) {
            this._recordBrowserStatusFromResult(slot, res);
          }
        } catch {
          // Non-fatal probe failure
        }
      })
    );
  }

  _recordBrowserStatusFromResult(slot, result) {
    if (!result || result.isError) return;
    const parsed = parseResultObject(result);
    if (!parsed) return;
    const key = this._slotKey(slot);
    const foundIds = [];

    if (Array.isArray(parsed.clients)) {
      for (const c of parsed.clients) {
        const cid = strArg(c, 'clientId') || strArg(c, 'client_id');
        if (cid) {
          this.browserClientOwners.set(cid, key);
          foundIds.push(cid);
        }
      }
    }

    if (parsed.connected === true || foundIds.length > 0) {
      this.bridgesWithBrowsers.add(key);
    } else {
      this.bridgesWithBrowsers.delete(key);
      for (const [cid, owner] of this.browserClientOwners.entries()) {
        if (owner === key) this.browserClientOwners.delete(cid);
      }
    }
  }

  async _routeBrowserTool(connected, name, args, options = {}) {
    if (connected.length === 1) {
      return this._executeOnSlot(connected[0], name, args, options);
    }

    const requestedClientId = strArg(args, 'client_id') || strArg(args, 'clientId');
    if (requestedClientId) {
      const ownerKey = this.browserClientOwners.get(requestedClientId);
      const target = connected.find((s) => this._slotKey(s) === ownerKey);
      if (target) {
        return this._executeOnSlot(target, name, args, options);
      }
    }

    let activeBrowserSlots = connected.filter((s) =>
      this.bridgesWithBrowsers.has(this._slotKey(s))
    );
    let discoveredNow = false;
    if (activeBrowserSlots.length === 0) {
      await this._discoverBrowserOwners(connected, options);
      discoveredNow = true;
      if (requestedClientId) {
        const ownerKey = this.browserClientOwners.get(requestedClientId);
        const target = connected.find((s) => this._slotKey(s) === ownerKey);
        if (target) {
          return this._executeOnSlot(target, name, args, options);
        }
      }
      activeBrowserSlots = connected.filter((s) =>
        this.bridgesWithBrowsers.has(this._slotKey(s))
      );
    }

    if (activeBrowserSlots.length === 1) {
      const target = activeBrowserSlots[0];
      const res = await this._executeOnSlot(target, name, args, options);
      if (res.isError && !discoveredNow && isNoBrowserExtensionError(res)) {
        this.bridgesWithBrowsers.delete(this._slotKey(target));
        await this._discoverBrowserOwners(connected, options);
        const refreshed = connected.filter((s) =>
          this.bridgesWithBrowsers.has(this._slotKey(s))
        );
        if (refreshed.length === 1 && this._slotKey(refreshed[0]) !== this._slotKey(target)) {
          return this._executeOnSlot(refreshed[0], name, args, options);
        }
      }
      return res;
    }

    if (activeBrowserSlots.length > 1) {
      const names = activeBrowserSlots.map((s) => this._displayName(s)).join(', ');
      return errResult(
        `Multiple connected bridges have active browser extensions (${names}). Re-call ${name} with the 'bridge' parameter set to the target machine name.`
      );
    }

    const checked = connected.map((s) => this._displayName(s)).join(', ');
    return errResult(
      `No browser extension is currently connected on any connected bridge (${checked}).`
    );
  }

  // ==================== Targeted Routing ====================

  async _routeDispatchTask(connected, args, options = {}) {
    if (connected.length === 1) {
      const res = await this._executeOnSlot(connected[0], 'dispatch_task', args, options);
      this._recordRoutingMetadata('dispatch_task', connected[0], res);
      return res;
    }

    const sessionRef = strArg(args, 'session_id') || strArg(args, 'job_id') || strArg(args, 'handle');
    if (sessionRef) {
      const owner = this._resolveSlotByJobOrHandle(connected, sessionRef);
      if (owner) {
        const cleanArgs = this._stripQualifiedHandlePrefix(args, owner);
        const res = await this._executeOnSlot(owner, 'dispatch_task', cleanArgs, options);
        this._recordRoutingMetadata('dispatch_task', owner, res);
        return res;
      }
    }

    const agent = strArg(args, 'agent')?.toLowerCase();
    if (agent) {
      if (this.agentOwners.size === 0) {
        await this._fanOutListAgents(connected, {}, options).catch(() => {});
      }
      const connectedKeys = new Set(connected.map((s) => this._slotKey(s)));
      const matchingKeys = Array.from(this.agentOwners.get(agent) || []).filter((k) =>
        connectedKeys.has(k)
      );
      if (matchingKeys.length === 1) {
        const target = connected.find((s) => this._slotKey(s) === matchingKeys[0]);
        const res = await this._executeOnSlot(target, 'dispatch_task', args, options);
        this._recordRoutingMetadata('dispatch_task', target, res);
        return res;
      }
      if (matchingKeys.length > 1) {
        const names = matchingKeys
          .map((k) => connected.find((s) => this._slotKey(s) === k))
          .filter(Boolean)
          .map((s) => this._displayName(s))
          .join(', ');
        return errResult(
          `Agent '${agent}' is available on multiple connected bridges (${names}). Re-call dispatch_task with the 'bridge' parameter set to the target machine name.`
        );
      }
    }

    const fallback = connected[0];
    const res = await this._executeOnSlot(fallback, 'dispatch_task', args, options);
    this._recordRoutingMetadata('dispatch_task', fallback, res);
    return res;
  }

  async _routeBySessionOrJobId(connected, name, args, options = {}) {
    const ref = strArg(args, 'job_id') || strArg(args, 'handle') || strArg(args, 'session_id');
    if (ref) {
      const target = this._resolveSlotByJobOrHandle(connected, ref);
      if (target) {
        return this._executeOnSlot(
          target,
          name,
          this._stripQualifiedHandlePrefix(args, target),
          options
        );
      }
    }
    return this._executeOnSlot(connected[0], name, args, options);
  }

  async _routeByRoomId(connected, name, args, options = {}) {
    const roomId = strArg(args, 'room_id');
    if (roomId) {
      const ownerKey = this.roomOwners.get(roomId);
      const target = connected.find((s) => this._slotKey(s) === ownerKey);
      if (target) {
        return this._executeOnSlot(target, name, args, options);
      }
    }
    return this._executeOnSlot(connected[0], name, args, options);
  }

  _resolveRoomCreateTarget(connected, args) {
    if (connected.length === 1) return connected[0];
    const participants = Array.isArray(args.participants)
      ? args.participants
          .map((p) => (typeof p === 'string' ? p.trim().toLowerCase() : ''))
          .filter(Boolean)
      : [];
    if (participants.length > 0) {
      const connectedKeys = new Set(connected.map((s) => this._slotKey(s)));
      const candidateSets = participants
        .map((p) => {
          const owners = Array.from(this.agentOwners.get(p) || []).filter((k) =>
            connectedKeys.has(k)
          );
          return owners.length > 0 ? new Set(owners) : null;
        })
        .filter(Boolean);
      if (candidateSets.length > 0) {
        let intersection = new Set(candidateSets[0]);
        for (let i = 1; i < candidateSets.length; i += 1) {
          intersection = new Set([...intersection].filter((k) => candidateSets[i].has(k)));
        }
        if (intersection.size === 1) {
          const [onlyKey] = intersection;
          return connected.find((s) => this._slotKey(s) === onlyKey) || connected[0];
        }
        if (intersection.size > 1) {
          return null;
        }
      }
    }
    return connected[0];
  }

  async _routeGenericTool(connected, name, args, options = {}) {
    const connectedKeys = new Set(connected.map((s) => this._slotKey(s)));
    const owners = Array.from(this.toolOwners.get(name) || []).filter((k) =>
      connectedKeys.has(k)
    );
    const target =
      owners.length > 0
        ? connected.find((s) => this._slotKey(s) === owners[0]) || connected[0]
        : connected[0];
    const res = await this._executeOnSlot(target, name, args, options);
    this._recordRoutingMetadata(name, target, res);
    return res;
  }

  // ==================== Helpers ====================

  async _executeOnSlot(slot, toolName, args, options = {}) {
    try {
      const res = await slot.client.callTool(toolName, args, options);
      return this._decorateResultWithBridge(res, slot);
    } catch (err) {
      return errResult(
        `Bridge ${this._displayName(slot)} failed executing ${toolName}: ${err?.message || String(err)}`
      );
    }
  }

  _attachBridgeAttribution(obj, slot) {
    return {
      ...obj,
      bridge_id: this._slotKey(slot),
      bridge_name: this._displayName(slot),
    };
  }

  _decorateResultWithBridge(result, slot) {
    if (!result || result.isError) return result;
    const obj = parseResultObject(result);
    if (!obj) return result;
    if (obj.bridge_id) return result;
    const decorated = this._attachBridgeAttribution(obj, slot);
    return {
      ...result,
      response: decorated,
      text: JSON.stringify(decorated),
    };
  }

  _recordRoutingMetadata(_toolName, slot, result) {
    if (!result || result.isError) return;
    const obj = parseResultObject(result);
    if (!obj) return;
    const key = this._slotKey(slot);

    const jobId = strArg(obj, 'job_id') || strArg(obj, 'id');
    if (jobId) {
      this.sessionOwners.set(jobId, key);
    }
    const handle = strArg(obj, 'handle');
    if (handle) {
      const lower = handle.toLowerCase();
      if (!this.handleOwners.has(lower)) this.handleOwners.set(lower, new Set());
      this.handleOwners.get(lower).add(key);
      this.sessionOwners.set(`${this._displayName(slot).toLowerCase()}:${lower}`, key);
    }
    const roomId = strArg(obj, 'room_id');
    if (roomId) {
      this.roomOwners.set(roomId, key);
    }
  }

  _resolveSlotByQuery(connected, query) {
    const needle = String(query || '').trim().toLowerCase();
    if (!needle) return null;
    return (
      connected.find((s) => this._slotKey(s).toLowerCase() === needle) ||
      connected.find((s) => s.bridge.id.toLowerCase() === needle) ||
      connected.find((s) => this._displayName(s).toLowerCase() === needle) ||
      connected.find((s) => this._displayName(s).toLowerCase().includes(needle)) ||
      null
    );
  }

  _resolveSlotByJobOrHandle(connected, ref) {
    const cleaned = String(ref || '').trim();
    if (!cleaned) return null;

    const directOwner =
      this.sessionOwners.get(cleaned) || this.sessionOwners.get(cleaned.toLowerCase());
    if (directOwner) {
      const hit = connected.find((s) => this._slotKey(s) === directOwner);
      if (hit) return hit;
    }

    if (cleaned.includes(':')) {
      const prefix = cleaned.slice(0, cleaned.indexOf(':')).trim();
      const byPrefix = this._resolveSlotByQuery(connected, prefix);
      if (byPrefix) return byPrefix;
    }

    const connectedKeys = new Set(connected.map((s) => this._slotKey(s)));
    const owners = Array.from(this.handleOwners.get(cleaned.toLowerCase()) || []).filter((k) =>
      connectedKeys.has(k)
    );
    if (owners.length === 1) {
      return connected.find((s) => this._slotKey(s) === owners[0]) || null;
    }

    return null;
  }

  _stripQualifiedHandlePrefix(args, slot) {
    const prefix = `${this._displayName(slot)}:`;
    const prefixLower = prefix.toLowerCase();
    const out = { ...args };
    for (const key of ['job_id', 'handle', 'session_id']) {
      if (typeof out[key] === 'string' && out[key].toLowerCase().startsWith(prefixLower)) {
        out[key] = out[key].slice(prefix.length);
      }
    }
    return out;
  }

  close() {
    for (const slot of this.slots.values()) {
      try {
        slot.client.close();
      } catch {
        // Ignore close errors
      }
    }
    this.slots.clear();
    this.agentOwners.clear();
    this.sessionOwners.clear();
    this.handleOwners.clear();
    this.roomOwners.clear();
    this.toolOwners.clear();
    this.browserClientOwners.clear();
    this.bridgesWithBrowsers.clear();
    this.tools = [];
    this.geminiTools = [];
  }
}
