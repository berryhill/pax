import test from 'node:test';
import assert from 'node:assert/strict';
import { createBridgeServer } from '../bridge/server.js';
import { PaxBridgeClient } from '../bridge/client.js';
import { PROTOCOL_VERSION, MSG_TYPES } from '../extension/lib/protocol.js';

function connectSimulatedExtension(url, { clientId = 'sim-ext-1', token = '', handlers = {} } = {}) {
  return new Promise((resolve, reject) => {
    const ws = new WebSocket(url);
    ws.addEventListener('open', () => {
      ws.send(
        JSON.stringify({
          type: MSG_TYPES.HELLO,
          protocolVersion: PROTOCOL_VERSION,
          role: 'extension',
          clientId,
          token,
          meta: { extensionVersion: '0.1.0-test', capabilities: ['tabs', 'cdp'] },
        })
      );
    });

    ws.addEventListener('message', async (evt) => {
      const msg = JSON.parse(String(evt.data));
      if (msg.type === MSG_TYPES.HELLO_ACK) {
        resolve({
          ws,
          clientId,
          emitEvent(event, data) {
            ws.send(JSON.stringify({ type: MSG_TYPES.EVENT, event, ts: Date.now(), data }));
          },
          close() {
            ws.close(1000, 'bye');
          },
        });
        return;
      }
      if (msg.type === MSG_TYPES.ERROR) {
        reject(Object.assign(new Error(msg.error.message), { code: msg.error.code }));
        return;
      }
      if (msg.type === MSG_TYPES.COMMAND) {
        const fn = handlers[msg.method];
        if (!fn) {
          ws.send(
            JSON.stringify({
              type: MSG_TYPES.RESPONSE,
              id: msg.id,
              ok: false,
              error: { code: 'UNKNOWN_METHOD', message: `No handler for ${msg.method}` },
            })
          );
          return;
        }
        try {
          const result = await fn(msg.params || {});
          ws.send(JSON.stringify({ type: MSG_TYPES.RESPONSE, id: msg.id, ok: true, result }));
        } catch (err) {
          ws.send(
            JSON.stringify({
              type: MSG_TYPES.RESPONSE,
              id: msg.id,
              ok: false,
              error: { code: err.code || 'COMMAND_FAILED', message: err.message },
            })
          );
        }
      }
    });

    ws.addEventListener('error', () => reject(new Error('WS error')));
  });
}

test('Bridge routes WS + HTTP commands, streams events, and supports multi-client targeting', async () => {
  const bridge = createBridgeServer({ port: 0, logger: null });
  const info = await bridge.start();

  const controller = new PaxBridgeClient({ url: info.controllerWsUrl });
  await controller.connect();

  const receivedEvents = [];
  controller.on('event', (evt) => receivedEvents.push(evt));

  const extA = await connectSimulatedExtension(info.extensionWsUrl, {
    clientId: 'browser-a',
    handlers: {
      'browser.ping': async () => ({ pong: true, from: 'browser-a' }),
      'tabs.create': async (params) => ({ id: 101, url: params.url }),
    },
  });

  const extB = await connectSimulatedExtension(info.extensionWsUrl, {
    clientId: 'browser-b',
    handlers: {
      'browser.ping': async () => ({ pong: true, from: 'browser-b' }),
    },
  });

  try {
    // 1. List clients via WS controller
    const clients = await controller.listClients();
    assert.equal(clients.length, 2);
    assert.deepEqual(
      clients.map((c) => c.clientId).sort(),
      ['browser-a', 'browser-b']
    );

    // 2. Target specific extensions over WS
    const pingA = await controller.send('browser.ping', {}, { clientId: 'browser-a' });
    const pingB = await controller.send('browser.ping', {}, { clientId: 'browser-b' });
    assert.equal(pingA.from, 'browser-a');
    assert.equal(pingB.from, 'browser-b');

    // 3. Call over HTTP /api/command
    const httpRes = await fetch(`${info.httpUrl}/api/command`, {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({
        clientId: 'browser-a',
        method: 'tabs.create',
        params: { url: 'https://example.com' },
      }),
    });
    assert.equal(httpRes.status, 200);
    const httpJson = await httpRes.json();
    assert.equal(httpJson.ok, true);
    assert.deepEqual(httpJson.result, { id: 101, url: 'https://example.com' });

    // 4. Event streaming from extension -> controller
    const eventPromise = new Promise((resolve) => controller.once('tabs.updated', resolve));
    extA.emitEvent('tabs.updated', { tabId: 101, status: 'complete' });
    const evt = await eventPromise;
    assert.equal(evt.clientId, 'browser-a');
    assert.equal(evt.data.tabId, 101);

    // 5. Health endpoint
    const healthRes = await fetch(`${info.httpUrl}/health`);
    const health = await healthRes.json();
    assert.equal(health.ok, true);
    assert.equal(health.connectedExtensions, 2);
  } finally {
    extA.close();
    extB.close();
    controller.close();
    await bridge.stop();
  }
});

test('Bridge enforces auth tokens on WebSocket and HTTP APIs', async () => {
  const bridge = createBridgeServer({ port: 0, token: 'super-secret', logger: null });
  const info = await bridge.start();

  try {
    // Reject wrong token on extension WS
    await assert.rejects(
      () => connectSimulatedExtension(info.extensionWsUrl, { clientId: 'bad', token: 'wrong' }),
      /Invalid or missing bridge token/
    );

    // Reject missing token on controller WS
    const badCtrl = new PaxBridgeClient({ url: info.controllerWsUrl, token: 'wrong' });
    await assert.rejects(() => badCtrl.connect(), /Invalid or missing bridge token/);

    // Reject missing Bearer header on HTTP API
    const unauth = await fetch(`${info.httpUrl}/api/clients`);
    assert.equal(unauth.status, 401);

    // Accept valid token on extension, controller, and HTTP API
    const goodExt = await connectSimulatedExtension(info.extensionWsUrl, {
      clientId: 'good-ext',
      token: 'super-secret',
      handlers: { 'browser.ping': async () => ({ ok: true }) },
    });
    const goodCtrl = new PaxBridgeClient({ url: info.controllerWsUrl, token: 'super-secret' });
    await goodCtrl.connect();

    const res = await goodCtrl.send('browser.ping');
    assert.deepEqual(res, { ok: true });

    const authHttp = await fetch(`${info.httpUrl}/api/clients`, {
      headers: { Authorization: 'Bearer super-secret' },
    });
    assert.equal(authHttp.status, 200);
    const body = await authHttp.json();
    assert.equal(body.clients.length, 1);

    goodExt.close();
    goodCtrl.close();
  } finally {
    await bridge.stop();
  }
});

test('Bridge rejects pending command when extension times out or disconnects', async () => {
  const bridge = createBridgeServer({ port: 0, logger: null });
  const info = await bridge.start();
  const controller = new PaxBridgeClient({ url: info.controllerWsUrl });
  await controller.connect();

  const ext = await connectSimulatedExtension(info.extensionWsUrl, {
    clientId: 'slow-ext',
    handlers: {
      'slow.hang': () => new Promise(() => {}), // never resolves
    },
  });

  try {
    await assert.rejects(
      () => controller.send('slow.hang', {}, { timeoutMs: 120 }),
      /timed out/
    );

    const inflight = controller.send('slow.hang', {}, { timeoutMs: 5000 });
    await new Promise((r) => setTimeout(r, 30));
    ext.close();
    await assert.rejects(() => inflight, /disconnected/i);
  } finally {
    controller.close();
    await bridge.stop();
  }
});
