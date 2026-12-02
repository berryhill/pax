import test from 'node:test';
import assert from 'node:assert/strict';
import fs from 'node:fs';
import path from 'node:path';
import { fileURLToPath } from 'node:url';
import { createCommandRouter } from '../extension/lib/command-router.js';
import { createBridgeServer } from '../bridge/server.js';
import { PaxBridgeClient } from '../bridge/client.js';
import { PROTOCOL_VERSION, MSG_TYPES } from '../extension/lib/protocol.js';

const __dirname = path.dirname(fileURLToPath(import.meta.url));
const manifest = JSON.parse(
  fs.readFileSync(path.join(__dirname, '..', 'extension', 'manifest.json'), 'utf8')
);

test('command-router exposes browser.reload and triggers chrome.runtime.reload after 150ms', async () => {
  let reloadCalls = 0;
  let reloadAt = 0;
  const startedAt = Date.now();

  const prevChrome = globalThis.chrome;
  globalThis.chrome = {
    runtime: {
      id: 'test-ext-id',
      getManifest: () => manifest,
      reload: () => {
        reloadCalls += 1;
        reloadAt = Date.now();
      },
    },
  };

  try {
    const router = createCommandRouter({
      cdpManager: { listAttached: () => [] },
      eventForwarder: { enabled: false, subscriptions: new Set() },
    });

    const methods = router.getMethods();
    assert.ok(methods.includes('browser.reload'), 'browser.reload should be listed in router methods');

    const result = await router.dispatch('browser.reload', {});
    assert.deepEqual(result, {
      reloading: true,
      extensionVersion: manifest.version,
    });
    assert.equal(reloadCalls, 0, 'reload should be deferred so the WS response can flush');

    await new Promise((resolve) => setTimeout(resolve, 220));
    assert.equal(reloadCalls, 1, 'chrome.runtime.reload() should be called once');
    assert.ok(reloadAt - startedAt >= 120, 'reload timer should delay ~150ms');
  } finally {
    if (prevChrome === undefined) {
      delete globalThis.chrome;
    } else {
      globalThis.chrome = prevChrome;
    }
  }
});

test('bridge routes browser.reload to connected extension command router', async () => {
  let reloaded = false;
  const prevChrome = globalThis.chrome;
  globalThis.chrome = {
    runtime: {
      id: 'test-ext-id',
      getManifest: () => manifest,
      reload: () => {
        reloaded = true;
      },
    },
  };

  const router = createCommandRouter({
    cdpManager: { listAttached: () => [] },
    eventForwarder: { enabled: false, subscriptions: new Set() },
  });

  const bridge = createBridgeServer({ port: 0, logger: null });
  const info = await bridge.start();
  const controller = new PaxBridgeClient({ url: info.controllerWsUrl });
  await controller.connect();

  const extWs = await new Promise((resolve, reject) => {
    const ws = new WebSocket(info.extensionWsUrl);
    ws.addEventListener('open', () => {
      ws.send(
        JSON.stringify({
          type: MSG_TYPES.HELLO,
          protocolVersion: PROTOCOL_VERSION,
          role: 'extension',
          clientId: 'ext-reload-test',
          token: '',
          meta: { extensionVersion: manifest.version },
        })
      );
    });
    ws.addEventListener('message', async (evt) => {
      const msg = JSON.parse(String(evt.data));
      if (msg.type === MSG_TYPES.HELLO_ACK) {
        resolve(ws);
        return;
      }
      if (msg.type === MSG_TYPES.COMMAND) {
        try {
          const result = await router.dispatch(msg.method, msg.params || {});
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

  try {
    const resp = await controller.send('browser.reload', {}, { clientId: 'ext-reload-test' });
    assert.deepEqual(resp, {
      reloading: true,
      extensionVersion: manifest.version,
    });
    await new Promise((resolve) => setTimeout(resolve, 220));
    assert.equal(reloaded, true);
  } finally {
    extWs.close(1000, 'done');
    controller.close();
    await bridge.stop();
    if (prevChrome === undefined) {
      delete globalThis.chrome;
    } else {
      globalThis.chrome = prevChrome;
    }
  }
});
