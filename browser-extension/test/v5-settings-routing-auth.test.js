import test from 'node:test';
import assert from 'node:assert/strict';
import fs from 'node:fs';
import path from 'node:path';
import { fileURLToPath } from 'node:url';

import { ClientVadGate, computePcm16Rms } from '../extension/sidepanel/lib/client-vad-gate.js';
import {
  GEMINI_LIVE_CONSTRAINED_WS_ENDPOINT,
  GeminiLiveClient,
} from '../extension/sidepanel/lib/gemini-live-client.js';
import {
  deletePlatformAccount,
  fetchPlatformUsageSummary,
  unlockPlatformStage2,
  mintPlatformEphemeralToken,
  reportPlatformLiveUsage,
  resolveVoiceAuthMode,
  signInPlatformEmail,
  signUpPlatformEmail,
} from '../extension/sidepanel/lib/platform-auth-client.js';
import {
  cancelBridgeSession,
  dispatchBridgeJob,
  fetchBridgeAgents,
  fetchBridgeConfig,
  fetchBridgeSessionDetail,
  fetchBridgeSessions,
  mergeMultiBridgeSessions,
  normalizeBridgeSession,
  parseChatGptExportJson,
  patchBridgeConfig,
  resolveTextChatRoute,
  streamBridgeChat,
} from '../extension/sidepanel/lib/bridge-chat-client.js';

const __dirname = path.dirname(fileURLToPath(import.meta.url));
const SIDEPANEL_HTML_PATH = path.resolve(__dirname, '../extension/sidepanel/sidepanel.html');
const SIDEPANEL_CSS_PATH = path.resolve(__dirname, '../extension/sidepanel/sidepanel.css');

function makeTone(amplitude, samples = 320) {
  const arr = new Int16Array(samples);
  for (let i = 0; i < samples; i += 1) {
    arr[i] = i % 2 === 0 ? amplitude : -amplitude;
  }
  return arr;
}

class FakeWebSocket {
  static lastUrl = '';
  static instances = [];

  constructor(url) {
    this.url = url;
    this.readyState = 1;
    this.sent = [];
    this._listeners = new Map();
    FakeWebSocket.lastUrl = url;
    FakeWebSocket.instances.push(this);
    queueMicrotask(() => {
      this._emit('open', {});
      queueMicrotask(() => {
        this._emit('message', { data: JSON.stringify({ setupComplete: {} }) });
      });
    });
  }

  addEventListener(type, fn) {
    if (!this._listeners.has(type)) this._listeners.set(type, []);
    this._listeners.get(type).push(fn);
  }

  _emit(type, evt) {
    for (const fn of this._listeners.get(type) || []) {
      fn(evt);
    }
  }

  send(payload) {
    this.sent.push(JSON.parse(payload));
  }

  close(code = 1000, reason = '') {
    this.readyState = 3;
    this._emit('close', { code, reason });
  }
}

test('ClientVadGate forwards speech, emits audio_stream_end once after hangover, and suppresses silence', () => {
  const gate = new ClientVadGate({ enabled: true, rmsThreshold: 0.015, hangoverMs: 3500 });
  const silent = new Int16Array(320);
  const loud = makeTone(6000, 320);

  assert.equal(computePcm16Rms(silent), 0);
  assert.ok(computePcm16Rms(loud) > 0.1);

  // Initial silence is suppressed
  assert.equal(gate.process(silent, 0).action, 'suppress');

  // Speech opens gate
  assert.equal(gate.process(loud, 1000).action, 'send_audio');

  // Within hangover window, audio continues flowing
  assert.equal(gate.process(silent, 4000).action, 'send_audio');

  // Past hangover (1000 + 3500 = 4500), emits audio_stream_end ONCE
  assert.equal(gate.process(silent, 4600).action, 'send_audio_stream_end');
  assert.equal(gate.process(silent, 4700).action, 'suppress');
  assert.equal(gate.process(silent, 5000).action, 'suppress');

  // Speech resumes immediately
  assert.equal(gate.process(loud, 5500).action, 'send_audio');

  // Disabled gate always sends audio
  gate.setEnabled(false);
  assert.equal(gate.process(silent, 6000).action, 'send_audio');
});

test('GeminiLiveClient supports constrained ephemeral WSS tokens and sendAudioStreamEnd()', async () => {
  FakeWebSocket.instances = [];
  const client = new GeminiLiveClient({ WebSocketImpl: FakeWebSocket });
  await client.connect({
    ephemeralToken: 'auth_tokens/eph-123',
    model: 'gemini-4-live',
    voiceName: 'Puck',
  });

  assert.equal(
    FakeWebSocket.lastUrl,
    `${GEMINI_LIVE_CONSTRAINED_WS_ENDPOINT}?access_token=auth_tokens%2Feph-123`
  );
  assert.equal(client.sendAudioStreamEnd(), true);

  const ws = FakeWebSocket.instances[0];
  assert.deepEqual(ws.sent[ws.sent.length - 1], {
    realtimeInput: { audioStreamEnd: true },
  });
  client.close();
});

test('platform-auth-client signs in, fetches usage, mints ephemeral tokens, reports usage, and deletes account', async () => {
  const calls = [];
  const mockFetch = async (url, init) => {
    calls.push({ url, method: init.method, headers: init.headers, body: init.body });
    if (url.endsWith('/api/auth/sign-in/email')) {
      return new Response(
        JSON.stringify({ user: { id: 'u1', email: 'test@example.com', name: 'Test' } }),
        { status: 200, headers: { 'set-auth-token': 'tok-abc' } }
      );
    }
    if (url.endsWith('/api/auth/sign-up/email')) {
      return new Response(
        JSON.stringify({ token: 'tok-new', user: { id: 'u2', email: 'new@example.com', name: 'New' } }),
        { status: 200 }
      );
    }
    if (url.endsWith('/api/v1/usage/summary')) {
      return new Response(
        JSON.stringify({
          tier: 'pro',
          tierName: 'Pax Pro',
          multiplierLabel: '1x',
          primaryWindow: { percentUsed: 38, resetAt: '2026-12-31T00:00:00.000Z' },
        }),
        { status: 200 }
      );
    }
    if (url.endsWith('/api/v1/live/ephemeral-token')) {
      return new Response(
        JSON.stringify({
          sessionId: 'live_1',
          token: 'auth_tokens/live-1',
          wsUrl: `${GEMINI_LIVE_CONSTRAINED_WS_ENDPOINT}?access_token=auth_tokens%2Flive-1`,
          model: 'gemini-4-live',
        }),
        { status: 200 }
      );
    }
    if (url.endsWith('/api/v1/live/usage')) {
      return new Response(JSON.stringify({ recorded: true }), { status: 200 });
    }
    if (url.endsWith('/api/v1/onboarding/unlock-stage2')) {
      return new Response(
        JSON.stringify({
          unlockedNow: true,
          usage: {
            tier: 'free',
            tierName: 'Pax Free',
            multiplierLabel: 'Starter',
            freeStage2Unlocked: true,
            primaryWindow: { percentUsed: 0, resetAt: '2026-12-31T00:00:00.000Z' },
          },
        }),
        { status: 200 }
      );
    }
    if (url.endsWith('/api/v1/me') && init.method === 'DELETE') {
      return new Response(JSON.stringify({ deleted: true }), { status: 200 });
    }
    return new Response('{}', { status: 404 });
  };

  const session = await signInPlatformEmail({
    baseUrl: 'https://platform.example.com/',
    email: 'test@example.com',
    password: 'password123',
    fetchImpl: mockFetch,
  });
  assert.equal(session.token, 'tok-abc');
  assert.equal(session.baseUrl, 'https://platform.example.com');

  const signup = await signUpPlatformEmail({
    baseUrl: 'https://platform.example.com',
    name: 'New',
    email: 'new@example.com',
    password: 'password123',
    fetchImpl: mockFetch,
  });
  assert.equal(signup.token, 'tok-new');

  const usage = await fetchPlatformUsageSummary({
    baseUrl: session.baseUrl,
    token: session.token,
    fetchImpl: mockFetch,
  });
  assert.equal(usage.primaryWindow.percentUsed, 38);

  const minted = await mintPlatformEphemeralToken({
    baseUrl: session.baseUrl,
    token: session.token,
    fetchImpl: mockFetch,
  });
  assert.equal(minted.model, 'gemini-4-live');
  assert.ok(minted.wsUrl.includes('BidiGenerateContentConstrained'));

  const rep = await reportPlatformLiveUsage({
    baseUrl: session.baseUrl,
    token: session.token,
    eventId: 'evt-1',
    sessionId: minted.sessionId,
    model: minted.model,
    audioInputSeconds: 12,
    audioOutputSeconds: 8,
    fetchImpl: mockFetch,
  });
  assert.equal(rep.ok, true);

  const unlocked = await unlockPlatformStage2({
    baseUrl: session.baseUrl,
    token: session.token,
    fetchImpl: mockFetch,
  });
  assert.equal(unlocked.unlockedNow, true);
  assert.equal(unlocked.usage.freeStage2Unlocked, true);

  const del = await deletePlatformAccount({
    baseUrl: session.baseUrl,
    token: session.token,
    fetchImpl: mockFetch,
  });
  assert.equal(del.deleted, true);

  // Dual auth mode resolver preserves BYOK for open-source standalone users
  assert.equal(
    resolveVoiceAuthMode({ authMode: 'byok', geminiApiKey: 'AIza-test' }),
    'byok'
  );
  assert.equal(
    resolveVoiceAuthMode({
      authMode: 'managed',
      platformSession: { baseUrl: 'https://platform.example.com', token: 'tok' },
    }),
    'managed'
  );
  assert.equal(resolveVoiceAuthMode({ authMode: 'byok', geminiApiKey: '' }), 'unconfigured');
});

test('resolveTextChatRoute prefers online paired bridge first and falls back to cloud cleanly', () => {
  const bridge = { id: 'brg1', name: 'Workstation', httpUrl: 'https://w.example:8765', enabled: true, isPrimaryMemory: true };

  const localRoute = resolveTextChatRoute({
    textRoutingMode: 'bridge-first',
    bridges: [bridge],
    mcpAggregateState: { bridges: [{ id: 'brg1', status: 'connected' }] },
    hasCloudAuth: true,
  });
  assert.equal(localRoute.route, 'bridge');
  assert.equal(localRoute.bridge.id, 'brg1');
  assert.match(localRoute.label, /Paired Bridge/);

  const offlineFallback = resolveTextChatRoute({
    textRoutingMode: 'bridge-first',
    bridges: [bridge],
    mcpAggregateState: { bridges: [{ id: 'brg1', status: 'disconnected' }] },
    hasCloudAuth: true,
  });
  assert.equal(offlineFallback.route, 'cloud');
  assert.match(offlineFallback.label, /Bridge Offline/);

  const standaloneCloud = resolveTextChatRoute({
    textRoutingMode: 'bridge-first',
    bridges: [],
    mcpAggregateState: { bridges: [] },
    hasCloudAuth: true,
  });
  assert.equal(standaloneCloud.route, 'cloud');
  assert.match(standaloneCloud.label, /Standalone/);

  const cloudOnly = resolveTextChatRoute({
    textRoutingMode: 'cloud-only',
    bridges: [bridge],
    mcpAggregateState: { bridges: [{ id: 'brg1', status: 'connected' }] },
    hasCloudAuth: true,
  });
  assert.equal(cloudOnly.route, 'cloud');
});

test('streamBridgeChat parses SSE meta/tool/delta/done, respects incognito, and signals fallback on 503', async () => {
  let capturedHeaders = null;
  const sseBody = [
    'event: meta',
    'data: {"chat_id":"c1","agent":"hermes","thread_id":"t1","conversation_id":"conv-9","bridge_name":"Studio"}',
    '',
    'event: tool',
    'data: {"chat_id":"c1","agent":"hermes","step":"Reading repository"}',
    '',
    'event: delta',
    'data: {"chat_id":"c1","text":"Hello "}',
    '',
    'event: delta',
    'data: {"chat_id":"c1","text":"world!"}',
    '',
    'event: done',
    'data: {"chat_id":"c1","agent":"hermes","thread_id":"t1","conversation_id":"conv-9","text":"Hello world!"}',
    '',
  ].join('\n');

  const deltas = [];
  const tools = [];
  const res = await streamBridgeChat({
    httpUrl: 'https://bridge.example:8765',
    authSigner: async () => ({ 'X-Pax-Device-Id': 'dev_1', 'X-Pax-Signature': 'sig_1' }),
    message: 'Run local check',
    threadId: 't1',
    incognito: true,
    onTool: (t) => tools.push(t.step),
    onDelta: (piece) => deltas.push(piece),
    fetchImpl: async (_url, init) => {
      capturedHeaders = init.headers;
      return new Response(sseBody, {
        status: 200,
        headers: { 'Content-Type': 'text/event-stream' },
      });
    },
  });

  assert.equal(res.ok, true);
  assert.equal(res.text, 'Hello world!');
  assert.equal(res.conversationId, 'conv-9');
  assert.deepEqual(tools, ['Reading repository']);
  assert.deepEqual(deltas, ['Hello ', 'world!']);
  assert.equal(capturedHeaders['X-Fleet-Incognito'], '1');
  assert.equal(capturedHeaders['X-Pax-Device-Id'], 'dev_1');

  // 503 unavailable local runtime recommends seamless cloud fallback
  const fallbackRes = await streamBridgeChat({
    httpUrl: 'https://bridge.example:8765',
    message: 'Hi',
    fetchImpl: async () =>
      new Response(JSON.stringify({ detail: 'No local runtime available' }), { status: 503 }),
  });
  assert.equal(fallbackRes.ok, false);
  assert.equal(fallbackRes.fallbackRecommended, true);
});

test('Machine Admin config helpers and ChatGPT conversations.json parser work cleanly', async () => {
  const bridge = { httpUrl: 'https://bridge.example:8765', authMode: 'bearer', token: 'tok' };
  const cfg = await fetchBridgeConfig(bridge, {
    fetchImpl: async () =>
      new Response(JSON.stringify({ config: { memory_chars: { value: 3200, tier: 1 } } }), {
        status: 200,
      }),
  });
  assert.equal(cfg.config.memory_chars.value, 3200);

  const patched = await patchBridgeConfig(
    bridge,
    { memory_chars: 4000 },
    {
      confirmed: true,
      fetchImpl: async (_url, init) => {
        const body = JSON.parse(init.body);
        return new Response(JSON.stringify({ applied: true, confirmed: body.confirmed }), {
          status: 200,
        });
      },
    }
  );
  assert.equal(patched.applied, true);
  assert.equal(patched.confirmed, true);

  const threads = parseChatGptExportJson(
    JSON.stringify([
      {
        id: 'conv-abc',
        title: 'Debugging Rust',
        current_node: 'n2',
        mapping: {
          n1: {
            parent: null,
            message: { author: { role: 'user' }, content: { parts: ['Why borrow error?'] } },
          },
          n2: {
            parent: 'n1',
            message: { author: { role: 'assistant' }, content: { parts: ['Move happens here.'] } },
          },
        },
      },
    ])
  );
  assert.equal(threads.length, 1);
  assert.equal(threads[0].id, 'conv-abc');
  assert.equal(threads[0].messages.length, 2);
  assert.equal(threads[0].messages[0].role, 'user');
  assert.equal(threads[0].messages[1].text, 'Move happens here.');
});

test('sidepanel.html preserves recent features and exposes unified v5.2 settings blocks', () => {
  const html = fs.readFileSync(SIDEPANEL_HTML_PATH, 'utf8');

  // Preserved recent features
  assert.match(html, /id="pickElementBtn"/);
  assert.match(html, /id="pickedElementsBar"/);
  assert.match(html, /id="syncChatGptBtn"/);
  assert.match(html, /id="credentialSyncEnabled"/);
  assert.match(html, /id="exportBackupBtn"/);
  assert.match(html, /id="restoreBackupBtn"/);
  assert.match(html, /id="attachedList"/);

  // Unified v5.2 blocks
  assert.match(html, /id="authModeManagedBtn"/);
  assert.match(html, /id="authModeByokBtn"/);
  assert.match(html, /id="platformUsageRingFill"/);
  assert.match(html, /id="standaloneBanner"/);
  assert.match(html, /id="machineAdminPanel"/);
  assert.match(html, /id="textRoutingModeSelect"/);
  assert.match(html, /id="previewVoiceBtn"/);
  assert.match(html, /id="clientVadEnabled"/);
  assert.match(html, /id="incognitoMode"/);
  assert.match(html, /id="pairedBridgeMemorySection"/);
  assert.match(html, /id="deviceEd25519Value"/);
  assert.match(html, /id="themeSelect"/);
  assert.match(html, /id="exportDiagnosticsBtn"/);

  // Active Sessions strip, Activity tab, and Incognito header pill (#155)
  assert.match(html, /id="incognitoHeaderBadge"/);
  assert.match(html, /id="tabActivityBtn"/);
  assert.match(html, /id="activityTabBadge"/);
  assert.match(html, /id="sessionsTopBar"/);
  assert.match(html, /id="topBridgesList"/);
  assert.match(html, /id="topSessionsSection"/);
  assert.match(html, /id="topSessionsList"/);
  assert.match(html, /id="activityTab"/);
  assert.match(html, /id="dispatchJobForm"/);
  assert.match(html, /id="activitySessionsList"/);
  assert.match(html, /id="sessionDetailPanel"/);
});

test('Bridge sessions helpers normalize, merge across bridges, fetch, inspect, dispatch, cancel, and forward incognito', async () => {
  const bridgeA = {
    id: 'brg-a',
    name: 'Studio',
    httpUrl: 'https://studio.example:8765',
    authMode: 'bearer',
    token: 'tok-a',
  };
  const bridgeB = {
    id: 'brg-b',
    name: 'Laptop',
    httpUrl: 'https://laptop.example:8765',
    authMode: 'bearer',
    token: 'tok-b',
  };

  const normalized = normalizeBridgeSession(
    {
      job_id: 'job_42',
      handle: 'hermes-1',
      agent: 'hermes',
      title: 'Fix auth bug',
      task_preview: 'Audit login flow',
      status: 'running',
      elapsed_seconds: 18,
      current_step: 'Running pytest',
    },
    bridgeA
  );
  assert.equal(normalized.jobId, 'job_42');
  assert.equal(normalized.handle, 'hermes-1');
  assert.equal(normalized.title, 'Fix auth bug');
  assert.equal(normalized.bridgeId, 'brg-a');
  assert.equal(normalized.bridgeName, 'Studio');
  assert.equal(normalized.currentStep, 'Running pytest');

  const merged = mergeMultiBridgeSessions([
    {
      bridge: bridgeA,
      sessions: [
        { job_id: 'done-1', agent: 'hermes', status: 'completed', elapsed_seconds: 40 },
        { job_id: 'run-2', agent: 'agy', status: 'running', elapsed_seconds: 5 },
      ],
    },
    {
      bridge: bridgeB,
      sessions: [
        { job_id: 'run-1', agent: 'codex', status: 'running', elapsed_seconds: 12 },
      ],
    },
  ]);
  assert.equal(merged.runningCount, 2);
  assert.equal(merged.sessions.length, 3);
  assert.equal(merged.sessions[0].status, 'running');
  assert.equal(merged.sessions[1].status, 'running');
  assert.equal(merged.sessions[2].jobId, 'done-1');

  const seen = [];
  const mockFetch = async (url, init = {}) => {
    seen.push({ url, method: init.method || 'GET', headers: init.headers || {}, body: init.body });
    if (url.endsWith('/api/v1/sessions?limit=25')) {
      return new Response(
        JSON.stringify({
          sessions: [{ job_id: 'j1', handle: 'hermes-1', agent: 'hermes', status: 'running', elapsed_seconds: 9 }],
          active_count: 1,
        }),
        { status: 200 }
      );
    }
    if (url.endsWith('/api/v1/sessions/hermes-1')) {
      return new Response(
        JSON.stringify({
          session: {
            job_id: 'j1',
            handle: 'hermes-1',
            agent: 'hermes',
            status: 'running',
            raw_output: 'Running unit tests...',
          },
        }),
        { status: 200 }
      );
    }
    if (url.endsWith('/api/v1/sessions/hermes-1/cancel')) {
      return new Response(JSON.stringify({ cancelled: true }), { status: 200 });
    }
    if (url.endsWith('/api/v1/jobs')) {
      return new Response(
        JSON.stringify({
          session: { job_id: 'j2', handle: 'agy-1', agent: 'agy', status: 'running', task_preview: 'Build app' },
        }),
        { status: 202 }
      );
    }
    if (url.endsWith('/api/v1/agents')) {
      return new Response(
        JSON.stringify({ agents: [{ name: 'hermes' }, { name: 'agy' }], count: 2 }),
        { status: 200 }
      );
    }
    return new Response('{}', { status: 404 });
  };

  const list = await fetchBridgeSessions(bridgeA, { limit: 25, incognito: true, fetchImpl: mockFetch });
  assert.equal(list.activeCount, 1);
  assert.equal(list.sessions[0].handle, 'hermes-1');
  assert.equal(seen[0].headers['X-Fleet-Incognito'], '1');

  const detail = await fetchBridgeSessionDetail(bridgeA, 'hermes-1', { fetchImpl: mockFetch });
  assert.equal(detail.rawOutput, 'Running unit tests...');

  const cancelled = await cancelBridgeSession(bridgeA, 'hermes-1', { fetchImpl: mockFetch });
  assert.equal(cancelled.cancelled, true);

  const dispatched = await dispatchBridgeJob(
    bridgeA,
    { agent: 'agy', prompt: 'Build app', workdir: '/tmp/app' },
    { incognito: true, fetchImpl: mockFetch }
  );
  assert.equal(dispatched.jobId, 'j2');
  assert.equal(seen[3].headers['X-Fleet-Incognito'], '1');
  assert.deepEqual(JSON.parse(seen[3].body), {
    agent: 'agy',
    prompt: 'Build app',
    workdir: '/tmp/app',
  });

  const agents = await fetchBridgeAgents(bridgeA, { fetchImpl: mockFetch });
  assert.deepEqual(
    agents.map((a) => a.name),
    ['hermes', 'agy']
  );
});

test('sidepanel.css enforces Calm Nocturnal Precision design tokens and fixes Light Mode selectors', () => {
  const css = fs.readFileSync(SIDEPANEL_CSS_PATH, 'utf8');

  // Canonical Pax v3 Calm Nocturnal Precision tokens
  assert.match(css, /--pax-bg:\s*#0b0f17/i);
  assert.match(css, /--pax-surface:\s*#131a26/i);
  assert.match(css, /--pax-accent:\s*#2dd4bf/i);
  assert.match(css, /--pax-thought:\s*#a78bfa/i);

  // Legacy royal blue accents removed
  assert.doesNotMatch(css, /#2563eb/i);
  assert.doesNotMatch(css, /#1d4ed8/i);

  // Fixed Light Mode assistant bubble selector (no stale .msg-assistant .msg-bubble)
  assert.match(css, /html\[data-theme="light"\]\s+\.bubble-assistant/);
  assert.doesNotMatch(css, /\.msg-assistant\s+\.msg-bubble/);
});
