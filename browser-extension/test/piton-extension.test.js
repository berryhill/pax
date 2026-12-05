import test from 'node:test';
import assert from 'node:assert/strict';
import fs from 'node:fs';
import path from 'node:path';
import { fileURLToPath } from 'node:url';
import { createCommandRouter } from '../extension/lib/command-router.js';
import {
  LOCAL_BROWSER_MCP_TOOLS,
  LOCAL_BROWSER_TOOL_NAMES,
  buildEffectiveGeminiTools,
  executeLocalBrowserTool,
} from '../extension/sidepanel/lib/local-browser-tools.js';
import { normalizeMcpToolResult } from '../extension/sidepanel/lib/mcp-client.js';
import { runTurnBasedChat } from '../extension/sidepanel/lib/gemini-text-client.js';
import { GeminiLiveClient } from '../extension/sidepanel/lib/gemini-live-client.js';

const __dirname = path.dirname(fileURLToPath(import.meta.url));
const manifest = JSON.parse(
  fs.readFileSync(path.join(__dirname, '..', 'extension', 'manifest.json'), 'utf8')
);

function withMockChrome(chromeMock, fn) {
  const prevChrome = globalThis.chrome;
  const prevWindow = globalThis.window;
  globalThis.chrome = chromeMock;
  return Promise.resolve()
    .then(fn)
    .finally(() => {
      if (prevChrome === undefined) delete globalThis.chrome;
      else globalThis.chrome = prevChrome;
      if (prevWindow === undefined) delete globalThis.window;
      else globalThis.window = prevWindow;
    });
}

test('page.call executes MAIN-world dot path without debugger attach and rejects forbidden prototype paths', async () => {
  let cdpAttachCount = 0;
  let lastWorld = null;

  await withMockChrome(
    {
      runtime: { id: 'ext-1', getManifest: () => manifest },
      tabs: {
        query: async () => [{ id: 7, active: true, url: 'https://piton.local/projects' }],
      },
      scripting: {
        executeScript: async ({ world, func, args }) => {
          lastWorld = world;
          globalThis.window = {
            pitonBridge: {
              version: 'piton-browser-bridge/v1',
              async echo(a, b) {
                return { sum: a + b, version: this.version };
              },
            },
          };
          const result = await func(...args);
          return [{ result }];
        },
      },
    },
    async () => {
      const router = createCommandRouter({
        cdpManager: {
          listAttached: () => [],
          sendCommand: async () => {
            cdpAttachCount += 1;
            throw new Error('CDP should never be called by page.call');
          },
        },
        eventForwarder: { enabled: false, subscriptions: new Set() },
      });

      const okRes = await router.dispatch('page.call', {
        path: 'pitonBridge.echo',
        args: [12, 30],
      });
      assert.equal(lastWorld, 'MAIN');
      assert.equal(cdpAttachCount, 0);
      assert.deepEqual(okRes, {
        tabId: 7,
        path: 'pitonBridge.echo',
        value: { sum: 42, version: 'piton-browser-bridge/v1' },
      });

      await assert.rejects(
        () => router.dispatch('page.call', { path: 'pitonBridge.__proto__.toString' }),
        /forbidden/i
      );
      await assert.rejects(
        () => router.dispatch('page.call', { path: 'pitonBridge.constructor' }),
        /forbidden/i
      );
      await assert.rejects(
        () => router.dispatch('page.call', { path: 'eval("1+1")' }),
        /identifier-only/i
      );
      await assert.rejects(
        () => router.dispatch('page.call', { path: 'pitonBridge.missingFn' }),
        /not a function/i
      );
    }
  );
});

test('piton.resolveTab prefers existing Piton tab and only auto-opens when Chrome window is focused', async () => {
  let createdTabs = [];
  let windowFocused = false;
  let tabsByWindow = [
    { id: 10, windowId: 1, active: true, url: 'https://example.com/' },
    { id: 11, windowId: 1, active: false, url: 'https://silas-workstation.taild7c550.ts.net:8445/projects' },
  ];
  const pitonTabIds = new Set([11]);

  await withMockChrome(
    {
      runtime: { id: 'ext-1', getManifest: () => manifest },
      windows: {
        getLastFocused: async () => ({
          id: 1,
          focused: windowFocused,
          type: 'normal',
          state: 'normal',
          tabs: tabsByWindow,
        }),
      },
      tabs: {
        query: async () => tabsByWindow,
        get: async (id) => tabsByWindow.find((t) => t.id === id) || { id, status: 'complete', url: 'https://silas-workstation.taild7c550.ts.net:8445/projects' },
        create: async (opts) => {
          const t = { id: 99, windowId: opts.windowId, active: true, status: 'complete', url: opts.url, title: 'Piton' };
          createdTabs.push(t);
          tabsByWindow = [...tabsByWindow, t];
          pitonTabIds.add(99);
          return t;
        },
        onUpdated: { addListener: () => {}, removeListener: () => {} },
        onRemoved: { addListener: () => {}, removeListener: () => {} },
      },
      scripting: {
        executeScript: async ({ target, func, args }) => {
          globalThis.window = pitonTabIds.has(target.tabId)
            ? { pitonBridge: { version: 'piton-browser-bridge/v1', inspect: () => ({ ok: true }) } }
            : {};
          return [{ result: await func(...(args || [])) }];
        },
      },
    },
    async () => {
      const router = createCommandRouter({
        cdpManager: { listAttached: () => [] },
        eventForwarder: { enabled: false, subscriptions: new Set() },
      });

      // 1. Existing background Piton tab found even when Chrome is unfocused
      const existing = await router.dispatch('piton.resolveTab', {});
      assert.equal(existing.found, true);
      assert.equal(existing.tabId, 11);
      assert.equal(existing.opened, false);
      assert.equal(createdTabs.length, 0);

      // 2. No Piton tab + unfocused Chrome -> must NOT auto-open
      pitonTabIds.clear();
      tabsByWindow = [{ id: 10, windowId: 1, active: true, url: 'https://example.com/' }];
      windowFocused = false;
      const unfocused = await router.dispatch('piton.resolveTab', {});
      assert.equal(unfocused.found, false);
      assert.equal(unfocused.code, 'no_piton_tab');
      assert.equal(createdTabs.length, 0);

      // 3. No Piton tab + focused Chrome -> auto-opens in active window
      windowFocused = true;
      const opened = await router.dispatch('piton.resolveTab', {});
      assert.equal(opened.found, true);
      assert.equal(opened.tabId, 99);
      assert.equal(opened.opened, true);
      assert.equal(createdTabs.length, 1);
      assert.equal(createdTabs[0].windowId, 1);
    }
  );
});

test('local piton_* tools strip screenshot base64 into images[] and normalizeMcpToolResult extracts MCP image blocks', async () => {
  assert.ok(LOCAL_BROWSER_TOOL_NAMES.has('piton_inspect'));
  assert.ok(LOCAL_BROWSER_TOOL_NAMES.has('piton_preview'));
  assert.ok(LOCAL_BROWSER_TOOL_NAMES.has('piton_commit'));
  const geminiTools = buildEffectiveGeminiTools([]);
  assert.equal(geminiTools[0].functionDeclarations.length, LOCAL_BROWSER_MCP_TOOLS.length);

  const fakeJpeg = 'iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJAAAADUlEQVR42mP8z8BQDwAEhQGAhKmMIQAAAABJRU5ErkJggg==';
  const calls = [];
  const sendBgAction = async (_action, { method, params }) => {
    calls.push({ method, params });
    if (method === 'piton.resolveTab') {
      return { result: { found: true, tabId: 42, opened: false, bridgeVersion: 'piton-browser-bridge/v1' } };
    }
    if (method === 'page.call' && params.path === 'pitonBridge.preview') {
      return {
        result: {
          tabId: 42,
          value: {
            ok: true,
            data: { proposalKey: 'prop-123', bounds: { min: [0, 0, 0], max: [80, 40, 6] }, volumeMm3: 18964.4 },
          },
        },
      };
    }
    if (method === 'page.call' && params.path === 'pitonBridge.captureViewport') {
      return {
        result: {
          tabId: 42,
          value: {
            ok: true,
            data: {
              mode: '3d',
              captured: true,
              mimeType: 'image/jpeg',
              width: 800,
              height: 600,
              dataUrl: `data:image/jpeg;base64,${fakeJpeg}`,
            },
          },
        },
      };
    }
    throw new Error(`Unexpected call: ${method}`);
  };

  const previewRes = await executeLocalBrowserTool(
    'piton_preview',
    { action: JSON.stringify({ type: 'plate', width: 80, height: 40, thickness: 6 }) },
    sendBgAction
  );
  assert.equal(previewRes.isError, false);
  assert.equal(previewRes.response.screenshot.imageAttached, true);
  assert.equal(previewRes.response.screenshot.dataUrl, undefined);
  assert.ok(!previewRes.text.includes(fakeJpeg), 'base64 must not bloat tool JSON text');
  assert.deepEqual(previewRes.images, [{ mimeType: 'image/jpeg', data: fakeJpeg }]);

  // Also test MCP image block extraction
  const mcpNormalized = normalizeMcpToolResult({
    isError: false,
    content: [
      { type: 'text', text: JSON.stringify({ ok: true, proposalKey: 'prop-123' }) },
      { type: 'image', mimeType: 'image/jpeg', data: fakeJpeg },
    ],
  });
  assert.equal(mcpNormalized.response.proposalKey, 'prop-123');
  assert.deepEqual(mcpNormalized.images, [{ mimeType: 'image/jpeg', data: fakeJpeg }]);
});

test('gemini-text-client attaches tool images as inlineData parts alongside functionResponse', async () => {
  const requests = [];
  let turn = 0;
  const fakeJpeg = 'AAAA1234BBBB';

  const fetchImpl = async (_url, init) => {
    const body = JSON.parse(init.body);
    requests.push(body);
    turn += 1;
    if (turn === 1) {
      return new Response(
        JSON.stringify({
          candidates: [
            {
              content: {
                role: 'model',
                parts: [{ functionCall: { id: 'fc-1', name: 'piton_preview', args: { action: '{}' } } }],
              },
            },
          ],
        }),
        { status: 200, headers: { 'Content-Type': 'application/json' } }
      );
    }
    return new Response(
      JSON.stringify({
        candidates: [{ content: { role: 'model', parts: [{ text: 'Looks solid!' }] }, finishReason: 'STOP' }],
      }),
      { status: 200, headers: { 'Content-Type': 'application/json' } }
    );
  };

  const out = await runTurnBasedChat({
    apiKey: 'test-key',
    userMessage: 'Make a plate',
    history: [],
    fetchImpl,
    onToolCall: async () => ({
      response: { ok: true, proposalKey: 'p1' },
      images: [{ mimeType: 'image/jpeg', data: fakeJpeg }],
      isError: false,
    }),
  });

  assert.equal(out.text, 'Looks solid!');
  assert.equal(requests.length, 2);
  const toolTurn = requests[1].contents[requests[1].contents.length - 1];
  assert.equal(toolTurn.role, 'user');
  assert.equal(toolTurn.parts.length, 2);
  assert.equal(toolTurn.parts[0].functionResponse.name, 'piton_preview');
  assert.deepEqual(toolTurn.parts[1], {
    inlineData: { mimeType: 'image/jpeg', data: fakeJpeg },
  });
});

test('gemini-live-client streams tool images via realtimeInput.video before toolResponse', async () => {
  const sent = [];
  class MockWebSocket {
    static OPEN = 1;
    constructor() {
      this.readyState = 1;
      this._listeners = new Map();
      setTimeout(() => this._emit('open', {}), 0);
    }
    addEventListener(type, fn) {
      const list = this._listeners.get(type) || [];
      list.push(fn);
      this._listeners.set(type, list);
    }
    _emit(type, evt) {
      for (const fn of this._listeners.get(type) || []) fn(evt);
    }
    send(payload) {
      sent.push(JSON.parse(payload));
      const parsed = JSON.parse(payload);
      if (parsed.setup) {
        setTimeout(() => this._emit('message', { data: JSON.stringify({ setupComplete: {} }) }), 5);
      }
    }
    close() {
      this.readyState = 3;
      this._emit('close', { code: 1000, reason: '' });
    }
  }

  const client = new GeminiLiveClient({
    WebSocketImpl: MockWebSocket,
    onToolCall: async () => ({
      response: { ok: true, proposalKey: 'live-p1' },
      images: [{ mimeType: 'image/jpeg', data: 'LIVEJPEGDATA' }],
    }),
  });

  await client.connect({ apiKey: 'test-key' });
  client._handleServerMessage(
    JSON.stringify({
      toolCall: {
        functionCalls: [{ id: 'tc-1', name: 'piton_preview', args: { action: '{}' } }],
      },
    })
  );
  await new Promise((r) => setTimeout(r, 30));

  const videoMsg = sent.find((m) => m.realtimeInput?.video);
  const respMsg = sent.find((m) => m.toolResponse);
  assert.deepEqual(videoMsg, {
    realtimeInput: { video: { mimeType: 'image/jpeg', data: 'LIVEJPEGDATA' } },
  });
  assert.equal(respMsg.toolResponse.functionResponses[0].name, 'piton_preview');
  assert.ok(sent.indexOf(videoMsg) < sent.indexOf(respMsg));
  client.close();
});
