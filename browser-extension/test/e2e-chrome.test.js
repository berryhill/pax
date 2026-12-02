import test from 'node:test';
import assert from 'node:assert/strict';
import fs from 'node:fs/promises';
import os from 'node:os';
import path from 'node:path';
import http from 'node:http';
import { spawn } from 'node:child_process';
import { fileURLToPath } from 'node:url';
import { createBridgeServer } from '../bridge/server.js';
import { PaxBridgeClient } from '../bridge/client.js';

const __dirname = path.dirname(fileURLToPath(import.meta.url));
const EXTENSION_SRC = path.resolve(__dirname, '../extension');

function findChromeBinary() {
  const candidates = [
    process.env.CHROME_PATH,
    '/usr/bin/google-chrome',
    '/usr/bin/chromium',
    '/usr/bin/chromium-browser',
  ].filter(Boolean);
  return Promise.any(
    candidates.map(async (p) => {
      await fs.access(p);
      return p;
    })
  ).catch(() => null);
}

async function startFixtureSite() {
  const html = `<!doctype html>
<html>
  <head><meta charset="utf-8"><title>Pax PoC Test Page</title></head>
  <body style="font-family: sans-serif; padding: 24px;">
    <h1 id="heading">Pax Bridge Control PoC</h1>
    <input id="name-input" type="text" placeholder="Enter name" />
    <button id="greet-btn" type="button">Greet</button>
    <button id="trusted-btn" type="button">Trusted Click</button>
    <div id="output">waiting</div>
    <div id="trusted-output">unclicked</div>
    <script>
      document.getElementById('greet-btn').addEventListener('click', () => {
        const val = document.getElementById('name-input').value;
        document.getElementById('output').textContent = 'Hello, ' + val + '!';
      });
      document.getElementById('trusted-btn').addEventListener('click', (e) => {
        document.getElementById('trusted-output').textContent = e.isTrusted ? 'trusted-yes' : 'trusted-no';
      });
    </script>
  </body>
</html>`;

  const server = http.createServer((_req, res) => {
    res.writeHead(200, { 'Content-Type': 'text/html; charset=utf-8' });
    res.end(html);
  });
  await new Promise((resolve) => server.listen(0, '127.0.0.1', resolve));
  const { port } = server.address();
  return { server, url: `http://127.0.0.1:${port}/` };
}

test('E2E: Real Chrome loads Pax MV3 extension, connects to Pax Bridge, and executes full browser control', async (t) => {
  const chromeBin = await findChromeBinary();
  if (!chromeBin) {
    t.skip('No Chrome/Chromium binary found on system');
    return;
  }

  const tmpDir = await fs.mkdtemp(path.join(os.tmpdir(), 'pax-e2e-'));
  const extDir = path.join(tmpDir, 'extension');
  const profileDir = path.join(tmpDir, 'profile');
  await fs.cp(EXTENSION_SRC, extDir, { recursive: true });
  await fs.mkdir(profileDir, { recursive: true });

  const token = 'e2e-test-token';
  const bridge = createBridgeServer({ port: 0, token, logger: null });
  const bridgeInfo = await bridge.start();
  const fixture = await startFixtureSite();

  // Point the temporary unpacked extension directly at our ephemeral Pax Bridge
  await fs.writeFile(
    path.join(extDir, 'config.json'),
    JSON.stringify(
      {
        bridgeUrl: bridgeInfo.extensionWsUrl,
        token,
        autoConnect: true,
        streamEvents: true,
      },
      null,
      2
    )
  );

  const controller = new PaxBridgeClient({ url: bridgeInfo.controllerWsUrl, token });
  await controller.connect();

  const receivedEvents = [];
  controller.on('event', (evt) => receivedEvents.push(evt));

  const chromeArgs = [
    '--headless=new',
    '--no-sandbox',
    '--disable-gpu',
    '--disable-dev-shm-usage',
    '--no-first-run',
    '--no-default-browser-check',
    '--remote-debugging-port=0',
    '--enable-unsafe-extension-debugging',
    `--user-data-dir=${profileDir}`,
    'about:blank',
  ];

  const chromeProc = spawn(chromeBin, chromeArgs, { stdio: ['ignore', 'pipe', 'pipe'] });
  let chromeStderr = '';

  try {
    const devtoolsWsUrl = await new Promise((resolve, reject) => {
      const timer = setTimeout(() => {
        reject(new Error(`Timed out waiting for Chrome DevTools endpoint.\nStderr:\n${chromeStderr}`));
      }, 10000);
      chromeProc.stderr.on('data', (chunk) => {
        chromeStderr += chunk.toString('utf8');
        const match = chromeStderr.match(/DevTools listening on (ws:\/\/[^\s]+)/);
        if (match) {
          clearTimeout(timer);
          resolve(match[1]);
        }
      });
    });

    // Load the unpacked MV3 extension via Chrome 137+ Extensions.loadUnpacked, then disconnect
    const bootstrapWs = new WebSocket(devtoolsWsUrl);
    await new Promise((resolve, reject) => {
      bootstrapWs.addEventListener('open', resolve, { once: true });
      bootstrapWs.addEventListener('error', () => reject(new Error('Failed to open bootstrap WS')), { once: true });
    });
    bootstrapWs.send(
      JSON.stringify({ id: 1, method: 'Extensions.loadUnpacked', params: { path: extDir } })
    );
    const loadResp = await new Promise((resolve) => {
      bootstrapWs.addEventListener('message', (e) => resolve(JSON.parse(String(e.data))), { once: true });
    });
    assert.ok(loadResp.result?.id, `Extensions.loadUnpacked failed: ${JSON.stringify(loadResp)}`);
    bootstrapWs.close();
    // 1. Wait for the live extension inside Chrome to connect & handshake
    const client = await controller.waitForClient(15000).catch((err) => {
      throw new Error(`${err.message}\nChrome stderr:\n${chromeStderr.slice(-1500)}`);
    });
    assert.ok(client.clientId.startsWith('pax-ext-'));

    // 2. Query browser.info & browser.methods
    const manifest = JSON.parse(await fs.readFile(path.join(extDir, 'manifest.json'), 'utf8'));
    const info = await controller.send('browser.info');
    assert.equal(info.extensionVersion, manifest.version);
    assert.ok(info.methodCount >= 30);

    // 3. Open local fixture page and wait for complete load
    const tab = await controller.send('tabs.create', {
      url: fixture.url,
      active: true,
      waitForLoad: true,
    });
    assert.equal(tab.title, 'Pax PoC Test Page');
    assert.equal(tab.url, fixture.url);

    // 4. Inspect page content & interactive snapshot (zero debugger banner via chrome.scripting)
    const snapshot = await controller.send('page.snapshot', { tabId: tab.id });
    assert.equal(snapshot.title, 'Pax PoC Test Page');
    assert.ok(snapshot.elements.some((el) => el.selector === '#name-input'));
    assert.ok(snapshot.elements.some((el) => el.selector === '#greet-btn'));

    // 5. Type into input and click button using scripting mode
    await controller.send('dom.type', { tabId: tab.id, selector: '#name-input', text: 'Pax Agent' });
    await controller.send('dom.click', { tabId: tab.id, selector: '#greet-btn' });

    const output = await controller.send('dom.query', { tabId: tab.id, selector: '#output' });
    assert.equal(output.found, true);
    assert.equal(output.element.text, 'Hello, Pax Agent!');

    // 6. Trusted click via CDP Input.dispatchMouseEvent (verifies event.isTrusted === true!)
    const trustedRes = await controller.send('dom.click', {
      tabId: tab.id,
      selector: '#trusted-btn',
      trusted: true,
    });
    assert.equal(trustedRes.via, 'cdp');
    const trustedOut = await controller.send('dom.query', { tabId: tab.id, selector: '#trusted-output' });
    assert.equal(trustedOut.element.text, 'trusted-yes');

    // 7. Arbitrary JS evaluation via CDP Runtime.evaluate
    const evalRes = await controller.send('page.eval', {
      tabId: tab.id,
      expression: '({ sum: 21 + 21, h1: document.getElementById("heading").textContent })',
    });
    assert.deepEqual(evalRes.value, { sum: 42, h1: 'Pax Bridge Control PoC' });

    // 8. Raw Chrome DevTools Protocol passthrough
    const layout = await controller.send('cdp.send', {
      tabId: tab.id,
      cdpMethod: 'Page.getLayoutMetrics',
    });
    assert.ok(layout.result.cssLayoutViewport || layout.result.layoutViewport);

    // 9. Screenshot capture (validates real PNG signature returned over 64-bit WS framing)
    const shot = await controller.send('tabs.screenshot', { tabId: tab.id, format: 'png' });
    assert.ok(shot.dataUrl.startsWith('data:image/png;base64,'));
    const pngBytes = Buffer.from(shot.dataUrl.replace('data:image/png;base64,', ''), 'base64');
    assert.deepEqual(pngBytes.subarray(0, 4), Buffer.from([0x89, 0x50, 0x4e, 0x47])); // \x89PNG
    assert.ok(pngBytes.length > 500);

    // 10. Cookies read/write/delete
    await controller.send('cookies.set', {
      url: fixture.url,
      name: 'pax_session',
      value: 'poc-123',
    });
    const cookies = await controller.send('cookies.getAll', { url: fixture.url });
    assert.ok(cookies.some((c) => c.name === 'pax_session' && c.value === 'poc-123'));
    await controller.send('cookies.remove', { url: fixture.url, name: 'pax_session' });

    // 11. Detach debugger & close tab
    const detachRes = await controller.send('cdp.detach', { tabId: tab.id });
    assert.equal(detachRes.detached, true);
    await controller.send('tabs.close', { tabId: tab.id });

    // 12. Verify real-time browser events streamed over the bridge
    assert.ok(receivedEvents.some((e) => e.event === 'tabs.created'));
    assert.ok(receivedEvents.some((e) => e.event === 'tabs.updated'));
  } finally {
    controller.close();
    chromeProc.kill('SIGTERM');
    await new Promise((resolve) => {
      const timer = setTimeout(() => {
        chromeProc.kill('SIGKILL');
        resolve();
      }, 3000);
      chromeProc.once('exit', () => {
        clearTimeout(timer);
        resolve();
      });
    });
    await new Promise((resolve) => fixture.server.close(resolve));
    await bridge.stop();
    await fs.rm(tmpDir, { recursive: true, force: true });
  }
});
