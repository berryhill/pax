import test from 'node:test';
import assert from 'node:assert/strict';

import {
  BridgeRegistry,
  LOCAL_PRIMARY_ID,
  PAIRED_BRIDGES_STORAGE_KEY,
  isInsecureRemoteUrl,
  isLoopbackUrl,
  probeBridgeHealth,
} from '../extension/sidepanel/lib/bridge-registry.js';
import {
  BRIDGE_TARGETABLE_TOOLS,
  MultiBridgeMcpManager,
} from '../extension/sidepanel/lib/multi-bridge-mcp.js';

function createMemoryStorage(initial = {}) {
  const store = new Map(Object.entries(initial));
  return {
    async get(key) {
      if (typeof key === 'string') return { [key]: store.get(key) };
      const out = {};
      for (const k of key) out[k] = store.get(k);
      return out;
    },
    async set(obj) {
      for (const [k, v] of Object.entries(obj)) store.set(k, v);
    },
    dump() {
      return Object.fromEntries(store.entries());
    },
  };
}

class FakeMcpClient {
  constructor(bridge, { online = true, tools = [], instructions = '', handlers = {}, onStatusChange, onFleetUpdate } = {}) {
    this.bridge = bridge;
    this.httpUrl = bridge.httpUrl;
    this.token = bridge.token || '';
    this.incognito = false;
    this.online = online;
    this.tools = tools;
    this.instructions = instructions;
    this.handlers = handlers;
    this.onStatusChange = onStatusChange;
    this.onFleetUpdate = onFleetUpdate;
    this.status = 'disconnected';
    this.lastError = null;
    this.serverInfo = { bridge_id: bridge.bridgeId, bridge_name: bridge.name };
    this.calls = [];
    this.closed = false;
  }

  get isConnected() {
    return this.status === 'connected';
  }

  getState() {
    return {
      status: this.status,
      lastError: this.lastError,
      httpUrl: this.httpUrl,
      bridgeId: this.bridge.bridgeId,
      toolCount: this.tools.length,
      serverName: this.bridge.name,
      instructionsLength: this.instructions.length,
    };
  }

  updateConfig({ httpUrl, token, incognito }) {
    if (httpUrl !== undefined) this.httpUrl = httpUrl;
    if (token !== undefined) this.token = token;
    if (incognito !== undefined) this.incognito = incognito;
    return true;
  }

  async connect() {
    if (!this.online) {
      this.status = 'error';
      this.lastError = 'Connection refused';
      this.onStatusChange?.(this.getState());
      return false;
    }
    this.status = 'connected';
    this.lastError = null;
    this.onStatusChange?.(this.getState());
    return true;
  }

  async callTool(name, args = {}) {
    this.calls.push({ name, args });
    if (typeof this.handlers[name] === 'function') {
      return this.handlers[name](args);
    }
    const response = { ok: true, tool: name, echo: args };
    return { response, text: JSON.stringify(response), isError: false };
  }

  emitFleetUpdate(update) {
    this.onFleetUpdate?.(update);
  }

  close() {
    this.closed = true;
    this.status = 'disconnected';
  }
}

const COMMON_TOOLS = [
  { name: 'list_agents', description: 'List agents', inputSchema: { type: 'object', properties: {} } },
  { name: 'list_sessions', description: 'List sessions', inputSchema: { type: 'object', properties: {} } },
  { name: 'check_status', description: 'Check status', inputSchema: { type: 'object', properties: { job_id: { type: 'string' } } } },
  { name: 'dispatch_task', description: 'Dispatch task', inputSchema: { type: 'object', properties: { agent: { type: 'string' }, prompt: { type: 'string' } } } },
  { name: 'cancel_task', description: 'Cancel task', inputSchema: { type: 'object', properties: { job_id: { type: 'string' } } } },
  { name: 'cancel_job', description: 'Cancel job', inputSchema: { type: 'object', properties: { job_id: { type: 'string' } } } },
  { name: 'list_rooms', description: 'List rooms', inputSchema: { type: 'object', properties: {} } },
  { name: 'send_room_turn', description: 'Send room turn', inputSchema: { type: 'object', properties: { room_id: { type: 'string' } } } },
  { name: 'browser_status', description: 'Browser status', inputSchema: { type: 'object', properties: {} } },
  { name: 'browser_command', description: 'Browser command', inputSchema: { type: 'object', properties: { method: { type: 'string' } } } },
  { name: 'manage_skills', description: 'Manage skills', inputSchema: { type: 'object', properties: { action: { type: 'string' } } } },
  { name: 'check_bridge_updates', description: 'Check updates', inputSchema: { type: 'object', properties: {} } },
  { name: 'update_bridge', description: 'Update bridge', inputSchema: { type: 'object', properties: {} } },
  { name: 'web_search', description: 'Web search', inputSchema: { type: 'object', properties: { query: { type: 'string' } } } },
];

test('BridgeRegistry migrates legacy paxBridgeSettings once and manages CRUD + primary memory', async () => {
  const storage = createMemoryStorage();
  const registry = new BridgeRegistry({ storage });

  const migrated = await registry.load({
    legacyBridgeSettings: {
      bridgeUrl: 'ws://127.0.0.1:8765/ws/extension',
      httpUrl: '',
      token: 'local-secret',
    },
  });

  assert.equal(migrated.length, 1);
  assert.equal(migrated[0].id, LOCAL_PRIMARY_ID);
  assert.equal(migrated[0].httpUrl, 'http://127.0.0.1:8765');
  assert.equal(migrated[0].token, 'local-secret');
  assert.equal(migrated[0].isLocalPrimary, true);
  assert.equal(migrated[0].isPrimaryMemory, true);

  // Add a remote bridge
  const remote = await registry.upsertBridge({
    bridgeId: 'brg_remote01',
    name: 'Studio Rig',
    httpUrl: 'https://studio.tailnet.ts.net:8765/',
    authMode: 'ed25519',
    bridgePubkey: 'abc123pubkey',
    enabled: true,
  });
  assert.equal(remote.httpUrl, 'https://studio.tailnet.ts.net:8765');
  assert.equal(registry.getBridges().length, 2);
  assert.equal(registry.getPrimaryMemoryBridge().id, LOCAL_PRIMARY_ID);

  // Switch primary memory to remote
  await registry.setPrimaryMemory(remote.id);
  assert.equal(registry.getPrimaryMemoryBridge().id, remote.id);

  // Disabling primary memory promotes remaining enabled bridge
  await registry.setEnabled(remote.id, false);
  assert.equal(registry.getPrimaryMemoryBridge().id, LOCAL_PRIMARY_ID);
  assert.equal(registry.getEnabledBridges().length, 1);

  // Syncing local WS settings updates local primary only
  await registry.syncLocalPrimaryFromBridgeSettings({
    bridgeUrl: 'ws://127.0.0.1:9999/ws/extension',
    token: 'new-local-token',
  });
  assert.equal(registry.getBridgeById(LOCAL_PRIMARY_ID).httpUrl, 'http://127.0.0.1:9999');
  assert.equal(registry.getBridgeById(LOCAL_PRIMARY_ID).token, 'new-local-token');
  assert.equal(registry.getBridgeById(remote.id).httpUrl, 'https://studio.tailnet.ts.net:8765');

  // Persisted to storage key
  assert.equal(storage.dump()[PAIRED_BRIDGES_STORAGE_KEY].length, 2);

  // URL security helpers
  assert.equal(isLoopbackUrl('http://127.0.0.1:8765'), true);
  assert.equal(isLoopbackUrl('http://localhost:8765'), true);
  assert.equal(isInsecureRemoteUrl('http://127.0.0.1:8765'), false);
  assert.equal(isInsecureRemoteUrl('https://studio.tailnet.ts.net:8765'), false);
  assert.equal(isInsecureRemoteUrl('http://studio.tailnet.ts.net:8765'), true);

  // probeBridgeHealth parses /health metadata
  const probe = await probeBridgeHealth('https://studio.tailnet.ts.net:8765', {
    token: 'tok',
    fetchImpl: async () =>
      new Response(
        JSON.stringify({ bridge_id: 'brg_remote01', bridge_name: 'Studio Rig', agents: ['agy'] }),
        { status: 200 }
      ),
  });
  assert.equal(probe.ok, true);
  assert.equal(probe.bridgeId, 'brg_remote01');
  assert.equal(probe.bridgeName, 'Studio Rig');
});

test('MultiBridgeMcpManager connects in parallel, tolerates partial failure, deduplicates tools, and injects bridge param', async () => {
  const b1 = { id: 'b1', bridgeId: 'brg_alpha', name: 'Alpha', httpUrl: 'http://127.0.0.1:8765', enabled: true };
  const b2 = { id: 'b2', bridgeId: 'brg_beta', name: 'Beta', httpUrl: 'https://beta.ts.net:8765', enabled: true };

  const clients = new Map();
  const mgr = new MultiBridgeMcpManager({
    clientFactory: (bridge, opts) => {
      const c = new FakeMcpClient(bridge, {
        online: bridge.id === 'b1',
        tools: COMMON_TOOLS,
        instructions: `Instructions for ${bridge.name}`,
        ...opts,
      });
      clients.set(bridge.id, c);
      return c;
    },
  });

  const state = await mgr.syncBridges([b1, b2]);
  assert.equal(state.status, 'partial');
  assert.equal(state.connectedCount, 1);
  assert.equal(state.totalEnabled, 2);
  assert.equal(state.offlineCount, 1);
  assert.equal(mgr.isConnected, true);

  // Single connected bridge passthrough for instructions
  assert.equal(mgr.mergedServerInstructions(), 'Instructions for Alpha');

  // Tool deduplication + `bridge` param injection on targetable tools (incl. cancel_task & cancel_job)
  const dispatchTool = mgr.tools.find((t) => t.name === 'dispatch_task');
  assert.ok(dispatchTool.inputSchema.properties.bridge);
  assert.ok(mgr.tools.find((t) => t.name === 'cancel_task').inputSchema.properties.bridge);
  assert.ok(mgr.tools.find((t) => t.name === 'cancel_job').inputSchema.properties.bridge);

  // Non-targetable tool should NOT have `bridge` injected
  const webSearchTool = mgr.tools.find((t) => t.name === 'web_search');
  assert.equal(BRIDGE_TARGETABLE_TOOLS.has('web_search'), false);
  assert.equal(webSearchTool.inputSchema.properties.bridge, undefined);

  // Sanitized Gemini tools generated
  assert.equal(mgr.geminiTools.length, 1);
  assert.equal(mgr.geminiTools[0].functionDeclarations.length, COMMON_TOOLS.length);

  mgr.close();
});

test('MultiBridgeMcpManager fans out discovery tools, qualifies handle collisions, routes unambiguously, and detects agent ambiguity', async () => {
  const b1 = { id: 'b1', bridgeId: 'brg_local', name: 'HomeBox', httpUrl: 'http://127.0.0.1:8765', enabled: true };
  const b2 = { id: 'b2', bridgeId: 'brg_remote', name: 'StudioMac', httpUrl: 'https://studio.ts.net:8765', enabled: true };

  const clients = new Map();
  const fleetUpdates = [];

  const mgr = new MultiBridgeMcpManager({
    onFleetUpdate: (u) => fleetUpdates.push(u),
    clientFactory: (bridge, opts) => {
      const isLocal = bridge.id === 'b1';
      const handlers = {
        list_agents: () => ({
          response: {
            agents: isLocal
              ? [{ name: 'agy', aliases: ['antigravity'] }, { name: 'local-only' }]
              : [{ name: 'agy' }, { name: 'studio-gpu' }],
          },
          text: '',
          isError: false,
        }),
        list_sessions: () => ({
          response: {
            sessions: isLocal
              ? [{ job_id: 'job_local_1', handle: 'S1', agent: 'agy' }]
              : [{ job_id: 'job_remote_1', handle: 'S1', agent: 'agy' }, { job_id: 'job_remote_2', handle: 'S2', agent: 'studio-gpu' }],
          },
          text: '',
          isError: false,
        }),
        list_rooms: () => ({
          response: {
            rooms: isLocal ? [{ room_id: 'room_1', topic: 'Local' }] : [{ room_id: 'room_2', topic: 'Studio' }],
          },
          text: '',
          isError: false,
        }),
        check_status: (args) => ({
          response: args.job_id
            ? { job_id: args.job_id, status: 'running' }
            : { active_jobs: isLocal ? 1 : 2 },
          text: '',
          isError: false,
        }),
        browser_status: () => ({
          response: isLocal
            ? { connected: true, clients: [{ clientId: 'ext_home' }] }
            : { connected: false, clients: [] },
          text: '',
          isError: false,
        }),
        manage_skills: () => ({
          response: { skills: [{ name: isLocal ? 'skill-home' : 'skill-studio' }] },
          text: '',
          isError: false,
        }),
        check_bridge_updates: () => ({
          response: { update_available: !isLocal, current_version: '0.5.2' },
          text: '',
          isError: false,
        }),
        dispatch_task: (args) => ({
          response: { job_id: isLocal ? 'job_new_local' : 'job_new_remote', handle: 'S9', agent: args.agent },
          text: '',
          isError: false,
        }),
        cancel_task: (args) => ({
          response: { cancelled: true, ...args },
          text: '',
          isError: false,
        }),
        cancel_job: (args) => ({
          response: { cancelled: true, ...args },
          text: '',
          isError: false,
        }),
      };

      const c = new FakeMcpClient(bridge, {
        online: true,
        tools: COMMON_TOOLS,
        instructions: `Briefing for ${bridge.name}`,
        handlers,
        ...opts,
      });
      clients.set(bridge.id, c);
      return c;
    },
  });

  await mgr.syncBridges([b1, b2]);

  // 1. Merged multi-bridge instructions
  const mergedInst = mgr.mergedServerInstructions();
  assert.match(mergedInst, /Multi-Bridge Fleet Mode \(2 bridges connected simultaneously\)/);
  assert.match(mergedInst, /=== Bridge: HomeBox \(brg_local\) ===/);
  assert.match(mergedInst, /=== Bridge: StudioMac \(brg_remote\) ===/);

  // 2. list_agents fan-out with bridge attribution
  const agentsRes = await mgr.callTool('list_agents', {});
  assert.equal(agentsRes.isError, false);
  assert.equal(agentsRes.response.bridge_count, 2);
  assert.equal(agentsRes.response.agents.length, 4);
  assert.ok(agentsRes.response.agents.some((a) => a.name === 'studio-gpu' && a.bridge_name === 'StudioMac'));

  // 3. list_sessions fan-out + qualified_handle on collision ('S1')
  const sessRes = await mgr.callTool('list_sessions', {});
  const s1Entries = sessRes.response.sessions.filter((s) => s.handle === 'S1');
  assert.equal(s1Entries.length, 2);
  assert.equal(s1Entries.find((s) => s.bridge_name === 'HomeBox').qualified_handle, 'HomeBox:S1');
  assert.equal(s1Entries.find((s) => s.bridge_name === 'StudioMac').qualified_handle, 'StudioMac:S1');
  // Non-colliding handle 'S2' has no qualified_handle
  assert.equal(sessRes.response.sessions.find((s) => s.handle === 'S2').qualified_handle, undefined);

  // 4. dispatch_task: unambiguous agent routes automatically
  const gpuRes = await mgr.callTool('dispatch_task', { agent: 'studio-gpu', prompt: 'run benchmark' });
  assert.equal(gpuRes.isError, false);
  assert.equal(gpuRes.response.bridge_id, 'brg_remote');

  // 5. dispatch_task: ambiguous agent ('agy' on both bridges) returns clear disambiguation error
  const ambigRes = await mgr.callTool('dispatch_task', { agent: 'agy', prompt: 'hello' });
  assert.equal(ambigRes.isError, true);
  assert.match(ambigRes.response.error, /available on multiple connected bridges/i);
  assert.match(ambigRes.response.error, /HomeBox/);
  assert.match(ambigRes.response.error, /StudioMac/);

  // 6. dispatch_task: explicit `bridge` param resolves by substring/name/id and strips `bridge` before forwarding
  const explicitRes = await mgr.callTool('dispatch_task', {
    agent: 'agy',
    prompt: 'build',
    bridge: 'Studio',
  });
  assert.equal(explicitRes.isError, false);
  assert.equal(explicitRes.response.bridge_id, 'brg_remote');
  const lastRemoteCall = clients.get('b2').calls.at(-1);
  assert.equal(lastRemoteCall.name, 'dispatch_task');
  assert.equal('bridge' in lastRemoteCall.args, false);

  // 7. cancel_task & cancel_job route by qualified handle & strip `<bridgeName>:` prefix
  const cancelRes = await mgr.callTool('cancel_task', { handle: 'StudioMac:S1' });
  assert.equal(cancelRes.isError, false);
  assert.equal(cancelRes.response.bridge_id, 'brg_remote');
  assert.equal(cancelRes.response.handle, 'S1');

  const cancelJobRes = await mgr.callTool('cancel_job', { job_id: 'job_local_1' });
  assert.equal(cancelJobRes.isError, false);
  assert.equal(cancelJobRes.response.bridge_id, 'brg_local');

  // 8. list_rooms + send_room_turn routes to owning bridge
  const roomsRes = await mgr.callTool('list_rooms', {});
  assert.equal(roomsRes.response.rooms.length, 2);
  const roomTurnRes = await mgr.callTool('send_room_turn', { room_id: 'room_2', message: 'hi' });
  assert.equal(roomTurnRes.response.bridge_id, 'brg_remote');

  // 9. check_status unscoped fan-out + scoped routing
  const statusAll = await mgr.callTool('check_status', {});
  assert.equal(statusAll.response.bridges.length, 2);
  const statusOne = await mgr.callTool('check_status', { job_id: 'job_remote_2' });
  assert.equal(statusOne.response.bridge_id, 'brg_remote');

  // 10. browser_status fan-out + browser_command routes to single active browser bridge (HomeBox)
  const browserSt = await mgr.callTool('browser_status', {});
  assert.equal(browserSt.response.connected, true);
  assert.equal(browserSt.response.clients.length, 1);
  assert.equal(browserSt.response.clients[0].bridge_name, 'HomeBox');
  const browserCmd = await mgr.callTool('browser_command', { method: 'tabs.list' });
  assert.equal(browserCmd.response.bridge_id, 'brg_local');

  // 11. manage_skills(list) & check_bridge_updates fan-out
  const skillsRes = await mgr.callTool('manage_skills', { action: 'list' });
  assert.equal(skillsRes.response.skills.length, 2);
  const updRes = await mgr.callTool('check_bridge_updates', {});
  assert.equal(updRes.response.outdated_count, 1);
  assert.equal(updRes.response.any_update_available, true);

  // 12. Attributed notifications/fleet_update
  clients.get('b2').emitFleetUpdate({
    agent: 'agy',
    handle: 'S1',
    status: 'completed',
    summary: 'Finished build',
    voiceText: '[Fleet update | agy S1 (completed)]: Finished build',
  });
  assert.equal(fleetUpdates.length, 1);
  assert.equal(fleetUpdates[0].bridgeId, 'brg_remote');
  assert.equal(fleetUpdates[0].bridgeName, 'StudioMac');
  assert.match(fleetUpdates[0].voiceText, /StudioMac/);

  mgr.close();
});
