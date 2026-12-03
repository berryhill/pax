import test from 'node:test';
import assert from 'node:assert/strict';
import http from 'node:http';
import {
  McpSseClient,
  coerceMcpToolArguments,
  deriveBridgeHttpUrl,
  parseSseEventBlock,
  sanitizeMcpToolsForGemini,
  sanitizeSchemaNode,
  syncContextTurns,
} from '../extension/sidepanel/lib/mcp-client.js';
import {
  buildEffectiveGeminiTools,
  executeLocalBrowserTool,
} from '../extension/sidepanel/lib/local-browser-tools.js';

test('deriveBridgeHttpUrl converts ws/wss URLs, strips /ws/extension, and honors override', () => {
  assert.equal(
    deriveBridgeHttpUrl('ws://127.0.0.1:8765/ws/extension'),
    'http://127.0.0.1:8765'
  );
  assert.equal(
    deriveBridgeHttpUrl('wss://bridge.example.test:8443/sub/ws/extension/'),
    'https://bridge.example.test:8443/sub'
  );
  assert.equal(
    deriveBridgeHttpUrl('ws://127.0.0.1:8765/ws/extension', 'https://override.example.test/api/'),
    'https://override.example.test/api'
  );
  assert.equal(deriveBridgeHttpUrl(''), '');
  assert.equal(deriveBridgeHttpUrl('ftp://invalid.example.test'), '');
});

test('parseSseEventBlock parses endpoint, multi-line data, and ignores heartbeats', () => {
  assert.equal(parseSseEventBlock(': heartbeat'), null);
  assert.equal(parseSseEventBlock(''), null);

  assert.deepEqual(
    parseSseEventBlock('event: endpoint\ndata: /mcp_server/messages?session_id=abc123'),
    {
      event: 'endpoint',
      data: '/mcp_server/messages?session_id=abc123',
    }
  );

  assert.deepEqual(
    parseSseEventBlock('event: message\r\ndata: {"a":1}\r\ndata: {"b":2}'),
    {
      event: 'message',
      data: '{"a":1}\n{"b":2}',
    }
  );
});

test('sanitizeMcpToolsForGemini strips unsupported keys, resolves $ref/anyOf, and fixes empty objects', () => {
  const mcpTools = [
    {
      name: 'complex_tool',
      description: 'Tests schema sanitization',
      inputSchema: {
        $schema: 'https://json-schema.org/draft/2020-12/schema',
        type: 'object',
        title: 'ComplexArgs',
        additionalProperties: false,
        $defs: {
          Target: {
            type: 'object',
            title: 'TargetObj',
            additionalProperties: false,
            properties: {
              id: { type: 'integer', default: 1, minimum: 0, maximum: 99 },
            },
            required: ['id', 'nonexistent_key'],
          },
          CycleA: { $ref: '#/$defs/CycleB' },
          CycleB: { $ref: '#/$defs/CycleA' },
        },
        properties: {
          target: { $ref: '#/$defs/Target', description: 'Resolved target' },
          nullableTag: {
            description: 'Optional tag',
            anyOf: [{ type: 'null' }, { type: 'string', enum: ['fast', 'deep'] }],
          },
          bareArray: { type: 'array', minItems: 1 },
          freeFormParams: {
            type: 'object',
            description: 'Arbitrary params',
            properties: {},
            additionalProperties: true,
          },
          cyclicField: { $ref: '#/$defs/CycleA', description: 'Guard cycle' },
        },
        required: ['target', 'ghost_required'],
      },
    },
    {
      name: 'zero_arg_tool',
      description: '',
      inputSchema: {
        type: 'object',
        properties: {},
      },
    },
  ];

  const geminiTools = sanitizeMcpToolsForGemini(mcpTools);
  assert.equal(geminiTools.length, 1);
  const decls = geminiTools[0].functionDeclarations;
  assert.equal(decls.length, 2);

  const complex = decls[0];
  assert.equal(complex.name, 'complex_tool');
  assert.equal(complex.parameters.type, 'object');
  assert.deepEqual(complex.parameters.required, ['target']);
  assert.equal(complex.parameters.$schema, undefined);
  assert.equal(complex.parameters.additionalProperties, undefined);
  assert.equal(complex.parameters.title, undefined);

  // Resolved $ref with outer description and cleaned nested required/default/title
  assert.deepEqual(complex.parameters.properties.target, {
    type: 'object',
    description: 'Resolved target',
    properties: {
      id: { type: 'integer', minimum: 0, maximum: 99 },
    },
    required: ['id'],
  });

  // Collapsed anyOf picking first non-null branch
  assert.deepEqual(complex.parameters.properties.nullableTag, {
    type: 'string',
    description: 'Optional tag',
    enum: ['fast', 'deep'],
  });

  // Array without items defaults to string items
  assert.deepEqual(complex.parameters.properties.bareArray, {
    type: 'array',
    items: { type: 'string' },
  });

  // Empty/free-form object converts to JSON string so Gemini generateContent never rejects with 400
  assert.deepEqual(complex.parameters.properties.freeFormParams, {
    type: 'string',
    description: 'Arbitrary params (Pass as a JSON object string.)',
  });
  assert.equal('properties' in complex.parameters.properties.freeFormParams, false);

  // Coerce JSON-stringified object args back to plain objects for MCP tools/call
  assert.deepEqual(
    coerceMcpToolArguments(mcpTools[0].inputSchema, {
      freeFormParams: '{"url":"https://example.com","active":true}',
      nullableTag: 'fast',
    }),
    {
      freeFormParams: { url: 'https://example.com', active: true },
      nullableTag: 'fast',
    }
  );

  // Cyclic $ref safely falls back to string without stack overflow
  assert.deepEqual(complex.parameters.properties.cyclicField, {
    type: 'string',
    description: 'Guard cycle',
  });

  // Zero-arg tool omits empty parameters block and fills default description
  const zeroArg = decls[1];
  assert.equal(zeroArg.name, 'zero_arg_tool');
  assert.equal(zeroArg.description, 'No description provided');
  assert.equal(zeroArg.parameters, undefined);

  // Array nullable type normalization
  assert.deepEqual(sanitizeSchemaNode({ type: ['null', 'boolean'], default: false }), {
    type: 'boolean',
  });
});

test('McpSseClient performs SSE handshake, Bearer auth, tools/call, fleet_update, and turn sync', async () => {
  const expectedToken = 'test-bridge-secret';
  const receivedAuthHeaders = [];
  const receivedClientHeaders = [];
  const receivedRpcMethods = [];
  let receivedTurnsBody = null;
  let sseRes = null;

  const server = http.createServer((req, res) => {
    receivedAuthHeaders.push(req.headers.authorization || '');
    receivedClientHeaders.push(req.headers['x-pax-client'] || '');
    if (req.headers.authorization !== `Bearer ${expectedToken}`) {
      res.writeHead(401, { 'Content-Type': 'application/json' });
      res.end(JSON.stringify({ detail: 'Unauthorized' }));
      return;
    }

    const url = new URL(req.url, 'http://127.0.0.1');

    if (req.method === 'GET' && url.pathname === '/mcp_server/sse') {
      sseRes = res;
      res.writeHead(200, {
        'Content-Type': 'text/event-stream',
        'Cache-Control': 'no-cache',
        Connection: 'keep-alive',
      });
      res.write('event: endpoint\ndata: /mcp_server/messages?session_id=sess-42\n\n');
      return;
    }

    if (req.method === 'POST' && url.pathname === '/mcp_server/messages') {
      let body = '';
      req.on('data', (c) => (body += c));
      req.on('end', () => {
        const msg = JSON.parse(body);
        receivedRpcMethods.push(msg.method);
        res.writeHead(202);
        res.end();

        if (!sseRes || msg.id === undefined) return;

        let reply;
        if (msg.method === 'initialize') {
          reply = {
            jsonrpc: '2.0',
            id: msg.id,
            result: {
              protocolVersion: '2024-11-05',
              serverInfo: { name: 'pax-fleet-bridge', bridge_name: 'test-bridge' },
              instructions: 'Use browser_inspect for active tab inspection.',
            },
          };
        } else if (msg.method === 'tools/list') {
          reply = {
            jsonrpc: '2.0',
            id: msg.id,
            result: {
              tools: [
                {
                  name: 'browser_status',
                  description: 'Check connected browsers',
                  inputSchema: {
                    type: 'object',
                    additionalProperties: false,
                    properties: {
                      include_tabs: { type: 'boolean', default: true },
                    },
                  },
                },
                {
                  name: 'browser_command',
                  description: 'Run browser command',
                  inputSchema: {
                    type: 'object',
                    properties: {
                      method: { type: 'string' },
                      params: { type: 'object', description: 'Method parameters' },
                    },
                    required: ['method'],
                  },
                },
              ],
            },
          };
        } else if (msg.method === 'tools/call') {
          reply = {
            jsonrpc: '2.0',
            id: msg.id,
            result: {
              isError: false,
              content: [
                {
                  type: 'text',
                  text: JSON.stringify({ connected: 1, argsEcho: msg.params.arguments }),
                },
              ],
            },
          };
        }

        if (reply) {
          sseRes.write(`event: message\ndata: ${JSON.stringify(reply)}\n\n`);
        }
      });
      return;
    }

    if (req.method === 'POST' && url.pathname === '/api/v1/context/turns') {
      let body = '';
      req.on('data', (c) => (body += c));
      req.on('end', () => {
        receivedTurnsBody = JSON.parse(body);
        res.writeHead(200, { 'Content-Type': 'application/json' });
        res.end(JSON.stringify({ stored: receivedTurnsBody.turns.length }));
      });
      return;
    }

    res.writeHead(404);
    res.end();
  });

  await new Promise((resolve) => server.listen(0, '127.0.0.1', resolve));
  const baseUrl = `http://127.0.0.1:${server.address().port}`;

  const fleetUpdates = [];
  const client = new McpSseClient({
    httpUrl: baseUrl,
    token: expectedToken,
    autoReconnect: false,
    onFleetUpdate: (u) => fleetUpdates.push(u),
  });

  try {
    const ok = await client.connect();
    assert.equal(ok, true);
    assert.equal(client.isConnected, true);
    assert.equal(client.sessionId, 'sess-42');
    assert.equal(client.instructions, 'Use browser_inspect for active tab inspection.');
    assert.equal(client.tools.length, 2);
    assert.equal(client.geminiTools[0].functionDeclarations[0].name, 'browser_status');
    assert.equal(
      client.geminiTools[0].functionDeclarations[1].parameters.properties.params.type,
      'string'
    );
    assert.deepEqual(receivedRpcMethods, ['initialize', 'notifications/initialized', 'tools/list']);

    // Execute tools/call with both normal args and JSON-stringified free-form object coercion
    const callRes = await client.callTool('browser_status', { include_tabs: true });
    assert.equal(callRes.isError, false);
    assert.deepEqual(callRes.response, { connected: 1, argsEcho: { include_tabs: true } });

    const cmdRes = await client.callTool('browser_command', {
      method: 'tabs.create',
      params: '{"url":"https://example.com"}',
    });
    assert.equal(cmdRes.isError, false);
    assert.deepEqual(cmdRes.response, {
      connected: 1,
      argsEcho: { method: 'tabs.create', params: { url: 'https://example.com' } },
    });

    // Server pushes spontaneous notifications/fleet_update
    sseRes.write(
      `event: message\ndata: ${JSON.stringify({
        jsonrpc: '2.0',
        method: 'notifications/fleet_update',
        params: {
          job_id: 'job-99',
          handle: '#3',
          agent: 'agy',
          status: 'completed',
          summary: 'PR merged cleanly.',
        },
      })}\n\n`
    );

    await new Promise((resolve) => setTimeout(resolve, 40));
    assert.equal(fleetUpdates.length, 1);
    assert.equal(fleetUpdates[0].agent, 'agy');
    assert.equal(fleetUpdates[0].handle, '#3');
    assert.equal(fleetUpdates[0].summary, 'PR merged cleanly.');
    assert.match(fleetUpdates[0].voiceText, /\[Fleet update \| agy #3 \(completed\)\]/);

    // Sync turns to /api/v1/context/turns
    const syncRes = await syncContextTurns({
      httpUrl: baseUrl,
      token: expectedToken,
      sessionId: client.sessionId,
      source: 'chrome',
      turns: [
        { id: 't1', role: 'user', text: 'Check the PR', ts: 1700000000000 },
        { id: 't2', role: 'assistant', text: 'Checking now.', ts: 1700000001000 },
      ],
      enabled: true,
    });
    assert.equal(syncRes.ok, true);
    assert.equal(syncRes.stored, 2);
    assert.equal(receivedTurnsBody.session_id, 'sess-42');
    assert.equal(receivedTurnsBody.source, 'chrome');
    assert.equal(receivedTurnsBody.turns.length, 2);
    assert.equal(receivedTurnsBody.turns[0].ts, 1700000000);

    // Disabled sync skips cleanly without throwing
    const skipped = await syncContextTurns({
      httpUrl: baseUrl,
      token: expectedToken,
      turns: [{ role: 'user', text: 'Private' }],
      enabled: false,
    });
    assert.equal(skipped.ok, false);
    assert.equal(skipped.skipped, 'disabled');

    // Every request carried Bearer auth + X-Pax-Client: chrome
    assert.ok(receivedAuthHeaders.every((h) => h === `Bearer ${expectedToken}`));
    assert.ok(receivedClientHeaders.every((h) => h === 'chrome'));
  } finally {
    client.close();
    assert.equal(client.sessionId, null);
    if (sseRes) sseRes.end();
    await new Promise((resolve) => server.close(resolve));
  }
});

test('McpSseClient binds default globalThis.fetch to globalThis (prevents Chrome Illegal invocation)', async () => {
  const originalFetch = globalThis.fetch;
  let checkedReceiver = false;

  globalThis.fetch = async function strictBrowserFetch() {
    if (this !== globalThis) {
      throw new TypeError("Failed to execute 'fetch' on 'Window': Illegal invocation");
    }
    checkedReceiver = true;
    return { ok: false, status: 401 };
  };

  const client = new McpSseClient({
    httpUrl: 'http://127.0.0.1:18999',
    token: 't',
    autoReconnect: false,
  });

  try {
    const ok = await client.connect();
    assert.equal(ok, false);
    assert.equal(checkedReceiver, true);
    assert.equal(client.authError, true);
    assert.equal(client.getState().authError, true);
    assert.match(client.lastError, /MCP unauthorized/i);

    // Updating token clears authError so next connect attempt proceeds cleanly
    const changed = client.updateConfig({ token: 'fixed-token' });
    assert.equal(changed, true);
    assert.equal(client.authError, false);
  } finally {
    client.close();
    globalThis.fetch = originalFetch;
  }
});

test('buildEffectiveGeminiTools guarantees browser control tools even when MCP has 0 tools and executes locally', async () => {
  // Even with zero MCP tools (bridge offline), browser_status/browser_inspect/browser_command are present
  const fallbackTools = buildEffectiveGeminiTools([]);
  const names = fallbackTools[0].functionDeclarations.map((d) => d.name);
  assert.ok(names.includes('browser_status'));
  assert.ok(names.includes('browser_inspect'));
  assert.ok(names.includes('browser_command'));

  // Does not duplicate when MCP already exposes browser_command
  const merged = buildEffectiveGeminiTools([
    { name: 'dispatch_task', description: 'Dispatch', inputSchema: { type: 'object', properties: { prompt: { type: 'string' } } } },
    { name: 'browser_command', description: 'MCP browser cmd', inputSchema: { type: 'object', properties: { method: { type: 'string' } } } },
  ]);
  const mergedNames = merged[0].functionDeclarations.map((d) => d.name);
  assert.equal(mergedNames.filter((n) => n === 'browser_command').length, 1);
  assert.ok(mergedNames.includes('dispatch_task'));

  // executeLocalBrowserTool coerces JSON-string params and routes to background executeLocalCommand
  const calls = [];
  const res = await executeLocalBrowserTool(
    'browser_command',
    { method: 'tabs.create', params: '{"url":"https://example.com","active":true}' },
    async (action, payload) => {
      calls.push({ action, payload });
      return { result: { id: 99, url: 'https://example.com' } };
    }
  );
  assert.equal(res.isError, false);
  assert.equal(calls.length, 1);
  assert.equal(calls[0].action, 'executeLocalCommand');
  assert.deepEqual(calls[0].payload, {
    method: 'tabs.create',
    params: { url: 'https://example.com', active: true },
  });
});
