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

test('E2E: Side Panel connects MCP SSE without Illegal invocation, defaults to gemini-4-hydrogen, and sends text chat with tool calls', async (t) => {
  const chromeBin = await findChromeBinary();
  if (!chromeBin) {
    t.skip('No Chrome/Chromium binary found on system');
    return;
  }

  const tmpDir = await fs.mkdtemp(path.join(os.tmpdir(), 'pax-sp-e2e-'));
  const extDir = path.join(tmpDir, 'extension');
  const profileDir = path.join(tmpDir, 'profile');
  await fs.cp(EXTENSION_SRC, extDir, { recursive: true });
  await fs.mkdir(profileDir, { recursive: true });

  const token = 'sp-e2e-token';
  let sseRes = null;
  let receivedToolCallArgs = null;
  let receivedTurnsPayload = null;

  // Lightweight HTTP MCP SSE + /api/v1/context/turns server matching pax-fleet-bridge
  const mcpServer = http.createServer((req, res) => {
    if (req.headers.authorization !== `Bearer ${token}`) {
      res.writeHead(401);
      res.end('Unauthorized');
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
      res.write('event: endpoint\ndata: /mcp_server/messages?session_id=sp-sess-1\n\n');
      return;
    }
    if (req.method === 'POST' && url.pathname === '/mcp_server/messages') {
      let body = '';
      req.on('data', (c) => (body += c));
      req.on('end', () => {
        const msg = JSON.parse(body);
        res.writeHead(202);
        res.end();
        if (!sseRes || msg.id === undefined) return;
        let reply = null;
        if (msg.method === 'initialize') {
          reply = {
            jsonrpc: '2.0',
            id: msg.id,
            result: {
              protocolVersion: '2024-11-05',
              serverInfo: { name: 'pax-fleet-bridge', bridge_name: 'e2e-bridge' },
              instructions: 'Use browser_command when asked.',
            },
          };
        } else if (msg.method === 'tools/list') {
          reply = {
            jsonrpc: '2.0',
            id: msg.id,
            result: {
              tools: [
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
          receivedToolCallArgs = msg.params.arguments;
          reply = {
            jsonrpc: '2.0',
            id: msg.id,
            result: {
              isError: false,
              content: [{ type: 'text', text: JSON.stringify({ opened: true }) }],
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
        receivedTurnsPayload = JSON.parse(body);
        res.writeHead(200, { 'Content-Type': 'application/json' });
        res.end(JSON.stringify({ stored: receivedTurnsPayload.turns.length }));
      });
      return;
    }
    res.writeHead(404);
    res.end();
  });

  await new Promise((resolve) => mcpServer.listen(0, '127.0.0.1', resolve));
  const mcpPort = mcpServer.address().port;

  await fs.writeFile(
    path.join(extDir, 'config.json'),
    JSON.stringify(
      {
        bridgeUrl: `ws://127.0.0.1:${mcpPort}/ws/extension`,
        token,
        autoConnect: false,
        streamEvents: false,
      },
      null,
      2
    )
  );

  const chromeProc = spawn(
    chromeBin,
    [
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
    ],
    { stdio: ['ignore', 'pipe', 'pipe'] }
  );

  let chromeStderr = '';
  let cdp = null;

  try {
    const devtoolsWsUrl = await new Promise((resolve, reject) => {
      const timer = setTimeout(() => reject(new Error(`Chrome timeout:\n${chromeStderr}`)), 10000);
      chromeProc.stderr.on('data', (chunk) => {
        chromeStderr += chunk.toString('utf8');
        const m = chromeStderr.match(/DevTools listening on (ws:\/\/[^\s]+)/);
        if (m) {
          clearTimeout(timer);
          resolve(m[1]);
        }
      });
    });

    cdp = new WebSocket(devtoolsWsUrl);
    await new Promise((resolve, reject) => {
      cdp.addEventListener('open', resolve, { once: true });
      cdp.addEventListener('error', () => reject(new Error('CDP WS error')), { once: true });
    });

    let seq = 0;
    const callCdp = (method, params = {}, sessionId = undefined) =>
      new Promise((resolve, reject) => {
        const id = ++seq;
        const onMsg = (e) => {
          const msg = JSON.parse(String(e.data));
          if (msg.id === id) {
            cdp.removeEventListener('message', onMsg);
            if (msg.error) reject(new Error(JSON.stringify(msg.error)));
            else resolve(msg.result);
          }
        };
        cdp.addEventListener('message', onMsg);
        cdp.send(JSON.stringify({ id, method, params, ...(sessionId ? { sessionId } : {}) }));
      });

    const loadResp = await callCdp('Extensions.loadUnpacked', { path: extDir });
    assert.ok(loadResp.id);

    const { targetId } = await callCdp('Target.createTarget', {
      url: `chrome-extension://${loadResp.id}/sidepanel/sidepanel.html`,
    });
    const { sessionId } = await callCdp('Target.attachToTarget', { targetId, flatten: true });
    await callCdp('Runtime.enable', {}, sessionId);

    // Intercept Gemini API calls via CDP Fetch domain so we test real browser fetch() end-to-end
    const geminiRequests = [];
    const runtimeExceptions = [];
    await callCdp(
      'Fetch.enable',
      { patterns: [{ urlPattern: 'https://generativelanguage.googleapis.com/*' }] },
      sessionId
    );

    cdp.addEventListener('message', (e) => {
      const msg = JSON.parse(String(e.data));
      if (msg.method === 'Runtime.exceptionThrown') {
        runtimeExceptions.push(msg.params);
      }
      if (msg.method === 'Fetch.requestPaused' && msg.sessionId === sessionId) {
        const { requestId, request } = msg.params;

        // Handle live ListModels dropdown fetch
        if (request.method === 'GET' && request.url.includes('/v1beta/models')) {
          const modelsPayload = {
            models: [
              { name: 'models/gemini-2.0-flash', supportedGenerationMethods: ['generateContent'] },
              { name: 'models/gemini-2.5-flash', supportedGenerationMethods: ['generateContent'] },
              { name: 'models/gemini-3.5-flash-lite', supportedGenerationMethods: ['generateContent'] },
              { name: 'models/gemini-3.8-flash', supportedGenerationMethods: ['generateContent'] },
              { name: 'models/gemini-4-hydrogen', supportedGenerationMethods: ['generateContent'] },
            ],
          };
          callCdp(
            'Fetch.fulfillRequest',
            {
              requestId,
              responseCode: 200,
              responseHeaders: [{ name: 'Content-Type', value: 'application/json' }],
              body: Buffer.from(JSON.stringify(modelsPayload)).toString('base64'),
            },
            sessionId
          ).catch(() => {});
          return;
        }

        const reqBody = request.postData ? JSON.parse(request.postData) : null;
        geminiRequests.push({ url: request.url, body: reqBody });

        const respPayload =
          geminiRequests.length === 1
            ? {
                candidates: [
                  {
                    content: {
                      role: 'model',
                      parts: [
                        {
                          functionCall: {
                            name: 'browser_command',
                            args: {
                              method: 'tabs.create',
                              params: '{"url":"https://example.com"}',
                            },
                          },
                        },
                      ],
                    },
                  },
                ],
              }
            : {
                candidates: [
                  {
                    content: {
                      role: 'model',
                      parts: [{ text: 'Opened example.com using Gemini 4 Hydrogen.' }],
                    },
                    finishReason: 'STOP',
                  },
                ],
              };

        callCdp(
          'Fetch.fulfillRequest',
          {
            requestId,
            responseCode: 200,
            responseHeaders: [{ name: 'Content-Type', value: 'application/json' }],
            body: Buffer.from(JSON.stringify(respPayload)).toString('base64'),
          },
          sessionId
        ).catch(() => {});
      }
    });

    // Wait for Side Panel bootstrap + MCP SSE connection in real Chrome
    let initialState = null;
    for (let i = 0; i < 30; i += 1) {
      await new Promise((r) => setTimeout(r, 150));
      const evalRes = await callCdp(
        'Runtime.evaluate',
        {
          expression: `({
            textModel: document.getElementById('textModelSelect')?.value,
            mcpStatus: document.getElementById('mcpStatusText')?.textContent,
            mcpPillLabel: document.getElementById('mcpPillLabel')?.textContent,
          })`,
          returnByValue: true,
        },
        sessionId
      );
      initialState = evalRes.result?.value;
      if (initialState?.mcpStatus?.startsWith('MCP Fleet: 1/1 connected')) break;
    }

    assert.equal(initialState.textModel, 'gemini-4-hydrogen');
    assert.match(initialState.mcpStatus, /MCP Fleet: 1\/1 connected • 1 tools/);
    assert.equal(initialState.mcpPillLabel, 'MCP 1');
    assert.equal(runtimeExceptions.length, 0);

    // Paste API key WITHOUT clicking Save (verifies auto-save on input/send!), type message, press Enter
    const sendEval = await callCdp(
      'Runtime.evaluate',
      {
        expression: `(async () => {
          const keyEl = document.getElementById('geminiApiKey');
          keyEl.value = 'e2e-fake-gemini-key';
          keyEl.dispatchEvent(new Event('input', { bubbles: true }));

          const chatEl = document.getElementById('chatInput');
          chatEl.value = 'Open example.com please';
          chatEl.dispatchEvent(new KeyboardEvent('keydown', { key: 'Enter', bubbles: true, cancelable: true }));

          for (let i = 0; i < 40; i++) {
            await new Promise((r) => setTimeout(r, 100));
            const text = document.getElementById('timeline')?.textContent || '';
            const sendDisabled = document.getElementById('sendBtn')?.disabled;
            if (text.includes('Opened example.com using Gemini 4 Hydrogen.') && !sendDisabled) {
              return {
                timelineText: text,
                bannerHidden: document.getElementById('chatBanner')?.classList.contains('hidden'),
                sendDisabled,
                dropdownOptions: Array.from(document.getElementById('textModelSelect')?.options || []).map((o) => o.value),
              };
            }
          }
          return {
            timelineText: document.getElementById('timeline')?.textContent || '',
            banner: document.getElementById('chatBanner')?.textContent || '',
            bannerHidden: document.getElementById('chatBanner')?.classList.contains('hidden'),
            sendDisabled: document.getElementById('sendBtn')?.disabled,
          };
        })()`,
        awaitPromise: true,
        returnByValue: true,
      },
      sessionId
    );

    const outcome = sendEval.result?.value;
    assert.match(outcome.timelineText, /Open example\.com please/);
    assert.match(outcome.timelineText, /browser_command/);
    assert.match(outcome.timelineText, /Opened example\.com using Gemini 4 Hydrogen\./);
    assert.equal(outcome.bannerHidden, true);
    assert.equal(outcome.sendDisabled, false);
    assert.equal(runtimeExceptions.length, 0);
    assert.ok(outcome.dropdownOptions.includes('gemini-4-hydrogen'));
    assert.ok(outcome.dropdownOptions.includes('gemini-3.8-flash'));
    assert.ok(outcome.dropdownOptions.includes('gemini-3.5-flash-lite'));
    assert.ok(outcome.dropdownOptions.includes('gemini-2.5-flash'));
    assert.equal(outcome.dropdownOptions.includes('gemini-2.0-flash'), false);

    // Confirm real Chrome sent requests to gemini-4-hydrogen with valid non-empty schemas
    assert.equal(geminiRequests.length, 2);
    assert.match(geminiRequests[0].url, /\/models\/gemini-4-hydrogen:generateContent\?key=e2e-fake-gemini-key$/);
    const paramsProp =
      geminiRequests[0].body.tools[0].functionDeclarations[0].parameters.properties.params;
    assert.equal(paramsProp.type, 'string');

    // Confirm MCP server received coerced object for browser_command.params + async turn sync
    assert.deepEqual(receivedToolCallArgs, {
      method: 'tabs.create',
      params: { url: 'https://example.com' },
    });
    for (let i = 0; i < 20 && !receivedTurnsPayload; i += 1) {
      await new Promise((r) => setTimeout(r, 50));
    }
    assert.ok(receivedTurnsPayload?.turns?.length >= 2);
  } finally {
    cdp?.close();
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
    if (sseRes) sseRes.end();
    await new Promise((resolve) => mcpServer.close(resolve));
    await fs.rm(tmpDir, { recursive: true, force: true, maxRetries: 5, retryDelay: 100 });
  }
});

test('E2E: Element Picker highlights DOM, steps parent with ArrowUp, swallows link clicks, extracts React clues + redacts passwords, and feeds Side Panel prompt', async (t) => {
  const chromeBin = await findChromeBinary();
  if (!chromeBin) {
    t.skip('No Chrome/Chromium binary found on system');
    return;
  }

  const tmpDir = await fs.mkdtemp(path.join(os.tmpdir(), 'pax-picker-e2e-'));
  const extDir = path.join(tmpDir, 'extension');
  const profileDir = path.join(tmpDir, 'profile');
  await fs.cp(EXTENSION_SRC, extDir, { recursive: true });
  await fs.mkdir(profileDir, { recursive: true });

  await fs.writeFile(
    path.join(extDir, 'config.json'),
    JSON.stringify({ bridgeUrl: '', token: '', autoConnect: false, streamEvents: false }, null, 2)
  );

  const fixtureHtml = `<!doctype html>
<html>
  <head><meta charset="utf-8"><title>Pricing Fixture</title></head>
  <body style="margin:0; padding:32px; font-family:sans-serif;">
    <main>
      <section id="pricing-card" data-testid="pro-card" style="padding:20px; border:1px solid #ccc; width:300px;">
        <h2>Pro Plan</h2>
        <p>Fast local agents for $29/mo.</p>
        <svg viewBox="0 0 24 24" width="24" height="24"><path d="M0 0 L24 24"></path></svg>
        <input id="pw-field" type="password" name="secret_pass" value="super-secret-123" />
        <a id="signup-link" href="#navigated" style="display:inline-block; padding:8px 14px;">Start Trial</a>
      </section>
      <footer id="site-footer" style="margin-top:40px; padding:12px;">Footer content here</footer>
    </main>
    <script>
      function PricingCard() {}
      function App() {}
      const fiber = {
        type: 'section',
        _debugSource: { fileName: 'src/components/PricingCard.tsx', lineNumber: 42, columnNumber: 5 },
        return: { type: PricingCard, return: { type: App, return: null } },
      };
      document.getElementById('pricing-card').__reactFiber$e2e = fiber;
      document.getElementById('signup-link').__reactFiber$e2e = { type: 'a', return: fiber };
    </script>
  </body>
</html>`;

  const fixtureServer = http.createServer((_req, res) => {
    res.writeHead(200, { 'Content-Type': 'text/html; charset=utf-8' });
    res.end(fixtureHtml);
  });
  await new Promise((resolve) => fixtureServer.listen(0, '127.0.0.1', resolve));
  const fixtureUrl = `http://127.0.0.1:${fixtureServer.address().port}/pricing`;

  const chromeProc = spawn(
    chromeBin,
    [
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
    ],
    { stdio: ['ignore', 'pipe', 'pipe'] }
  );

  let chromeStderr = '';
  let cdp = null;

  try {
    const devtoolsWsUrl = await new Promise((resolve, reject) => {
      const timer = setTimeout(() => reject(new Error(`Chrome timeout:\n${chromeStderr}`)), 10000);
      chromeProc.stderr.on('data', (chunk) => {
        chromeStderr += chunk.toString('utf8');
        const m = chromeStderr.match(/DevTools listening on (ws:\/\/[^\s]+)/);
        if (m) {
          clearTimeout(timer);
          resolve(m[1]);
        }
      });
    });

    cdp = new WebSocket(devtoolsWsUrl);
    await new Promise((resolve, reject) => {
      cdp.addEventListener('open', resolve, { once: true });
      cdp.addEventListener('error', () => reject(new Error('CDP WS error')), { once: true });
    });

    let seq = 0;
    const callCdp = (method, params = {}, sessionId = undefined) =>
      new Promise((resolve, reject) => {
        const id = ++seq;
        const onMsg = (e) => {
          const msg = JSON.parse(String(e.data));
          if (msg.id === id) {
            cdp.removeEventListener('message', onMsg);
            if (msg.error) reject(new Error(JSON.stringify(msg.error)));
            else resolve(msg.result);
          }
        };
        cdp.addEventListener('message', onMsg);
        cdp.send(JSON.stringify({ id, method, params, ...(sessionId ? { sessionId } : {}) }));
      });

    const loadResp = await callCdp('Extensions.loadUnpacked', { path: extDir });
    assert.ok(loadResp.id);

    const { targetId: pageTargetId } = await callCdp('Target.createTarget', { url: fixtureUrl });
    const { sessionId: pageSessionId } = await callCdp('Target.attachToTarget', {
      targetId: pageTargetId,
      flatten: true,
    });
    await callCdp('Runtime.enable', {}, pageSessionId);

    // Wait for fixture page DOM to finish loading
    for (let i = 0; i < 30; i += 1) {
      const check = await callCdp(
        'Runtime.evaluate',
        { expression: 'Boolean(document.getElementById("signup-link"))', returnByValue: true },
        pageSessionId
      );
      if (check.result?.value) break;
      await new Promise((r) => setTimeout(r, 100));
    }

    const { targetId: spTargetId } = await callCdp('Target.createTarget', {
      url: `chrome-extension://${loadResp.id}/sidepanel/sidepanel.html`,
    });
    const { sessionId: spSessionId } = await callCdp('Target.attachToTarget', {
      targetId: spTargetId,
      flatten: true,
    });
    await callCdp('Runtime.enable', {}, spSessionId);

    const geminiRequests = [];
    const runtimeExceptions = [];
    await callCdp(
      'Fetch.enable',
      { patterns: [{ urlPattern: 'https://generativelanguage.googleapis.com/*' }] },
      spSessionId
    );
    cdp.addEventListener('message', (e) => {
      const msg = JSON.parse(String(e.data));
      if (msg.method === 'Runtime.exceptionThrown') {
        runtimeExceptions.push(msg.params);
      }
      if (msg.method === 'Fetch.requestPaused' && msg.sessionId === spSessionId) {
        const { requestId, request } = msg.params;
        if (request.method === 'GET' && request.url.includes('/v1beta/models')) {
          callCdp(
            'Fetch.fulfillRequest',
            {
              requestId,
              responseCode: 200,
              responseHeaders: [{ name: 'Content-Type', value: 'application/json' }],
              body: Buffer.from(JSON.stringify({ models: [] })).toString('base64'),
            },
            spSessionId
          ).catch(() => {});
          return;
        }
        const reqBody = request.postData ? JSON.parse(request.postData) : null;
        geminiRequests.push({ url: request.url, body: reqBody });
        callCdp(
          'Fetch.fulfillRequest',
          {
            requestId,
            responseCode: 200,
            responseHeaders: [{ name: 'Content-Type', value: 'application/json' }],
            body: Buffer.from(
              JSON.stringify({
                candidates: [
                  {
                    content: {
                      role: 'model',
                      parts: [{ text: 'Ready to dispatch agent with PricingCard context.' }],
                    },
                    finishReason: 'STOP',
                  },
                ],
              })
            ).toString('base64'),
          },
          spSessionId
        ).catch(() => {});
      }
    });

    // Wait for sidepanel port bootstrap and start element picker on the fixture tab
    const startRes = await callCdp(
      'Runtime.evaluate',
      {
        expression: `(async () => {
          for (let i = 0; i < 30; i++) {
            const tabTxt = document.getElementById('activeTabLabel')?.textContent || '';
            if (tabTxt && tabTxt !== 'Detecting tab...') break;
            await new Promise((r) => setTimeout(r, 100));
          }
          const tabs = await chrome.tabs.query({});
          const fixtureTab = tabs.find((t) => (t.url || '').includes('/pricing'));
          const res = await chrome.runtime.sendMessage({ action: 'startElementPicker', tabId: fixtureTab.id });
          let pickLabel = document.getElementById('pickElementLabel')?.textContent;
          for (let i = 0; i < 20 && pickLabel !== 'Picking... (Esc)'; i++) {
            await new Promise((r) => setTimeout(r, 50));
            pickLabel = document.getElementById('pickElementLabel')?.textContent;
          }
          const state = await chrome.runtime.sendMessage({ action: 'getState' });
          return {
            res,
            fixtureTabId: fixtureTab.id,
            attachedCount: (state.attachedTabs || []).length,
            pickLabel,
          };
        })()`,
        awaitPromise: true,
        returnByValue: true,
      },
      spSessionId
    );

    assert.equal(startRes.result.value.res.ok, true);
    assert.equal(startRes.result.value.res.active, true);
    assert.equal(startRes.result.value.attachedCount, 0);
    assert.equal(startRes.result.value.pickLabel, 'Picking... (Esc)');

    // Hover #signup-link, step up to #pricing-card with ArrowUp, then click (must swallow link navigation!)
    const pickInteraction = await callCdp(
      'Runtime.evaluate',
      {
        expression: `(() => {
          const hostExistsBefore = Boolean(document.getElementById('__pax-element-picker-host'));
          const link = document.getElementById('signup-link');
          const r = link.getBoundingClientRect();
          const cx = Math.round(r.left + r.width / 2);
          const cy = Math.round(r.top + r.height / 2);
          window.dispatchEvent(new MouseEvent('mousemove', { clientX: cx, clientY: cy, bubbles: true }));
          window.dispatchEvent(new KeyboardEvent('keydown', { key: 'ArrowUp', bubbles: true, cancelable: true }));
          link.dispatchEvent(new MouseEvent('click', { clientX: cx, clientY: cy, bubbles: true, cancelable: true }));
          return {
            hostExistsBefore,
            hostExistsAfter: Boolean(document.getElementById('__pax-element-picker-host')),
            hashAfterClick: window.location.hash,
          };
        })()`,
        returnByValue: true,
      },
      pageSessionId
    );

    assert.equal(pickInteraction.result.value.hostExistsBefore, true);
    assert.equal(pickInteraction.result.value.hostExistsAfter, false);
    assert.equal(pickInteraction.result.value.hashAfterClick, '');

    // Wait for <PricingCard> chip in Side Panel, then test Shift+Click multi-pick + Esc cancel on #site-footer
    const chipRes = await callCdp(
      'Runtime.evaluate',
      {
        expression: `(async () => {
          for (let i = 0; i < 30; i++) {
            const chips = Array.from(document.querySelectorAll('.picked-chip-btn')).map((b) => b.textContent);
            if (chips.length > 0) {
              return {
                chips,
                pickLabel: document.getElementById('pickElementLabel')?.textContent,
              };
            }
            await new Promise((r) => setTimeout(r, 100));
          }
          return { chips: [], pickLabel: document.getElementById('pickElementLabel')?.textContent };
        })()`,
        awaitPromise: true,
        returnByValue: true,
      },
      spSessionId
    );

    assert.deepEqual(chipRes.result.value.chips, ['<PricingCard>']);
    assert.equal(chipRes.result.value.pickLabel, 'Pick element');

    // Re-arm picker, Shift+Click footer (stays active), then press Escape to cancel cleanly
    await callCdp(
      'Runtime.evaluate',
      {
        expression: `chrome.runtime.sendMessage({ action: 'startElementPicker', tabId: ${startRes.result.value.fixtureTabId} })`,
        awaitPromise: true,
        returnByValue: true,
      },
      spSessionId
    );

    const multiInteraction = await callCdp(
      'Runtime.evaluate',
      {
        expression: `(() => {
          const footer = document.getElementById('site-footer');
          const r = footer.getBoundingClientRect();
          const cx = Math.round(r.left + 10);
          const cy = Math.round(r.top + 10);
          window.dispatchEvent(new MouseEvent('mousemove', { clientX: cx, clientY: cy, bubbles: true }));
          footer.dispatchEvent(new MouseEvent('click', { clientX: cx, clientY: cy, shiftKey: true, bubbles: true, cancelable: true }));
          const stillActiveAfterShiftClick = Boolean(document.getElementById('__pax-element-picker-host'));
          window.dispatchEvent(new KeyboardEvent('keydown', { key: 'Escape', bubbles: true, cancelable: true }));
          const activeAfterEscape = Boolean(document.getElementById('__pax-element-picker-host'));
          return { stillActiveAfterShiftClick, activeAfterEscape };
        })()`,
        returnByValue: true,
      },
      pageSessionId
    );

    assert.equal(multiInteraction.result.value.stillActiveAfterShiftClick, true);
    assert.equal(multiInteraction.result.value.activeAfterEscape, false);

    // Wait for 2nd chip, then send a message and inspect the real Gemini systemInstruction payload
    const chatRes = await callCdp(
      'Runtime.evaluate',
      {
        expression: `(async () => {
          for (let i = 0; i < 30; i++) {
            const chips = Array.from(document.querySelectorAll('.picked-chip-btn')).map((b) => b.textContent);
            if (chips.length === 2) break;
            await new Promise((r) => setTimeout(r, 100));
          }
          const chips = Array.from(document.querySelectorAll('.picked-chip-btn')).map((b) => b.textContent);
          const keyEl = document.getElementById('geminiApiKey');
          keyEl.value = 'e2e-picker-key';
          keyEl.dispatchEvent(new Event('input', { bubbles: true }));

          const chatEl = document.getElementById('chatInput');
          chatEl.value = 'Dispatch an agent to update this pricing card';
          chatEl.dispatchEvent(new KeyboardEvent('keydown', { key: 'Enter', bubbles: true, cancelable: true }));

          for (let i = 0; i < 40; i++) {
            await new Promise((r) => setTimeout(r, 100));
            const text = document.getElementById('timeline')?.textContent || '';
            if (text.includes('Ready to dispatch agent with PricingCard context.')) {
              return { chips, done: true };
            }
          }
          return { chips, done: false };
        })()`,
        awaitPromise: true,
        returnByValue: true,
      },
      spSessionId
    );

    assert.deepEqual(chatRes.result.value.chips, ['<PricingCard>', 'footer#site-footer']);
    assert.equal(chatRes.result.value.done, true);
    assert.equal(runtimeExceptions.length, 0);
    assert.equal(geminiRequests.length, 1);

    const sysPrompt = geminiRequests[0].body?.systemInstruction?.parts?.[0]?.text || '';
    assert.match(sysPrompt, /## Selected Page Components \(user picked, read-only reference\)/);
    assert.match(sysPrompt, /\[react\] PricingCard \(stack: PricingCard > App\)/);
    assert.match(sysPrompt, /src\/components\/PricingCard\.tsx:42:5/);
    assert.match(sysPrompt, /Fast local agents for \$29\/mo\./);
    assert.match(sysPrompt, /Footer content here/);
    assert.match(sysPrompt, /\[REDACTED\]/);
    assert.doesNotMatch(sysPrompt, /super-secret-123/);
    assert.match(sysPrompt, /dispatch_task/);
  } finally {
    cdp?.close();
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
    await new Promise((resolve) => fixtureServer.close(resolve));
    await fs.rm(tmpDir, { recursive: true, force: true, maxRetries: 5, retryDelay: 100 });
  }
});

test('E2E: Pinned manifest key keeps stable Extension ID across distinct unpacked folders, auto-saves token on blur, and recovers credentials from Chrome Sync after local wipe', async (t) => {
  const chromeBin = await findChromeBinary();
  if (!chromeBin) {
    t.skip('No Chrome/Chromium binary found on system');
    return;
  }

  const tmpDir = await fs.mkdtemp(path.join(os.tmpdir(), 'pax-persist-e2e-'));
  const extDirV1 = path.join(tmpDir, 'pax-browser-extension-v0.5.3');
  const extDirV2 = path.join(tmpDir, 'pax-browser-extension-v0.5.4');
  const profileDir = path.join(tmpDir, 'profile');
  await fs.cp(EXTENSION_SRC, extDirV1, { recursive: true });
  await fs.cp(EXTENSION_SRC, extDirV2, { recursive: true });
  await fs.mkdir(profileDir, { recursive: true });

  for (const dir of [extDirV1, extDirV2]) {
    await fs.writeFile(
      path.join(dir, 'config.json'),
      JSON.stringify({ bridgeUrl: 'ws://127.0.0.1:8765/ws/extension', token: '', autoConnect: false, streamEvents: false }, null, 2)
    );
  }

  const launchAndAttach = async (extPath) => {
    const proc = spawn(
      chromeBin,
      [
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
      ],
      { stdio: ['ignore', 'pipe', 'pipe'] }
    );
    let stderr = '';
    const devtoolsWsUrl = await new Promise((resolve, reject) => {
      const timer = setTimeout(() => reject(new Error(`Chrome timeout:\n${stderr}`)), 10000);
      proc.stderr.on('data', (chunk) => {
        stderr += chunk.toString('utf8');
        const m = stderr.match(/DevTools listening on (ws:\/\/[^\s]+)/);
        if (m) {
          clearTimeout(timer);
          resolve(m[1]);
        }
      });
    });
    const cdp = new WebSocket(devtoolsWsUrl);
    await new Promise((resolve, reject) => {
      cdp.addEventListener('open', resolve, { once: true });
      cdp.addEventListener('error', () => reject(new Error('CDP WS error')), { once: true });
    });
    let seq = 0;
    const callCdp = (method, params = {}, sessionId = undefined) =>
      new Promise((resolve, reject) => {
        const id = ++seq;
        const onMsg = (e) => {
          const msg = JSON.parse(String(e.data));
          if (msg.id === id) {
            cdp.removeEventListener('message', onMsg);
            if (msg.error) reject(new Error(JSON.stringify(msg.error)));
            else resolve(msg.result);
          }
        };
        cdp.addEventListener('message', onMsg);
        cdp.send(JSON.stringify({ id, method, params, ...(sessionId ? { sessionId } : {}) }));
      });
    const loadResp = await callCdp('Extensions.loadUnpacked', { path: extPath });
    return { proc, cdp, callCdp, extensionId: loadResp.id };
  };

  const stopChrome = async (handle) => {
    if (!handle) return;
    handle.cdp?.close();
    handle.proc.kill('SIGTERM');
    await new Promise((resolve) => {
      const timer = setTimeout(() => {
        handle.proc.kill('SIGKILL');
        resolve();
      }, 3000);
      handle.proc.once('exit', () => {
        clearTimeout(timer);
        resolve();
      });
    });
  };

  let run1 = null;
  let run2 = null;
  try {
    // 1. Load v0.5.3 from first directory, save Gemini key + blur-save bridge token
    run1 = await launchAndAttach(extDirV1);
    assert.equal(run1.extensionId, 'npahpkpmnkdcgakjgolnncgboflmemgh');

    const { targetId: sp1 } = await run1.callCdp('Target.createTarget', {
      url: `chrome-extension://${run1.extensionId}/sidepanel/sidepanel.html`,
    });
    const { sessionId: sp1Session } = await run1.callCdp('Target.attachToTarget', {
      targetId: sp1,
      flatten: true,
    });
    await run1.callCdp('Runtime.enable', {}, sp1Session);

    const savedInRun1 = await run1.callCdp(
      'Runtime.evaluate',
      {
        expression: `(async () => {
          for (let i = 0; i < 40; i++) {
            const badge = document.getElementById('credentialSyncBadge')?.textContent || '';
            const tabTxt = document.getElementById('activeTabLabel')?.textContent || '';
            if (badge && badge !== 'Chrome Sync' && tabTxt && tabTxt !== 'Detecting tab...') break;
            await new Promise((r) => setTimeout(r, 100));
          }
          const geminiEl = document.getElementById('geminiApiKey');
          geminiEl.value = 'e2e-persisted-gemini-key';
          geminiEl.dispatchEvent(new Event('input', { bubbles: true }));

          // Paste bridge token and blur WITHOUT clicking Save (verifies blur auto-save)
          const tokenEl = document.getElementById('token');
          tokenEl.value = 'e2e-persisted-bridge-token';
          tokenEl.dispatchEvent(new Event('input', { bubbles: true }));
          tokenEl.dispatchEvent(new Event('blur', { bubbles: false }));

          let lastSync = null;
          for (let i = 0; i < 30; i++) {
            await new Promise((r) => setTimeout(r, 100));
            const syncStore = await chrome.storage.sync.get(['paxBridgeSettings', 'paxSidePanelSettings']);
            lastSync = syncStore;
            if (
              syncStore?.paxBridgeSettings?.token === 'e2e-persisted-bridge-token' &&
              syncStore?.paxSidePanelSettings?.geminiApiKey === 'e2e-persisted-gemini-key'
            ) {
              // Simulate chrome.storage.local wipe (e.g. reinstall) while storage.sync remains intact
              await chrome.storage.local.clear();
              const localAfterClear = await chrome.storage.local.get(['paxBridgeSettings', 'paxSidePanelSettings']);
              return {
                syncedToken: syncStore.paxBridgeSettings.token,
                syncedGeminiKey: syncStore.paxSidePanelSettings.geminiApiKey,
                localCleared: !localAfterClear.paxBridgeSettings && !localAfterClear.paxSidePanelSettings,
              };
            }
          }
          return { syncedToken: null, syncedGeminiKey: null, localCleared: false, lastSync };
        })()`,
        awaitPromise: true,
        returnByValue: true,
      },
      sp1Session
    );

    assert.equal(savedInRun1.result.value.syncedToken, 'e2e-persisted-bridge-token');
    assert.equal(savedInRun1.result.value.syncedGeminiKey, 'e2e-persisted-gemini-key');
    assert.equal(savedInRun1.result.value.localCleared, true);

    await stopChrome(run1);
    run1 = null;

    // 2. Load v0.5.4 from a DIFFERENT directory path into the same profile — must get SAME Extension ID and auto-recover credentials from storage.sync!
    run2 = await launchAndAttach(extDirV2);
    assert.equal(run2.extensionId, 'npahpkpmnkdcgakjgolnncgboflmemgh');

    const { targetId: sp2 } = await run2.callCdp('Target.createTarget', {
      url: `chrome-extension://${run2.extensionId}/sidepanel/sidepanel.html`,
    });
    const { sessionId: sp2Session } = await run2.callCdp('Target.attachToTarget', {
      targetId: sp2,
      flatten: true,
    });
    await run2.callCdp('Runtime.enable', {}, sp2Session);

    const recoveredInRun2 = await run2.callCdp(
      'Runtime.evaluate',
      {
        expression: `(async () => {
          for (let i = 0; i < 30; i++) {
            await new Promise((r) => setTimeout(r, 100));
            const tok = document.getElementById('token')?.value || '';
            const key = document.getElementById('geminiApiKey')?.value || '';
            if (tok === 'e2e-persisted-bridge-token' && key === 'e2e-persisted-gemini-key') {
              const localHydrated = await chrome.storage.local.get(['paxBridgeSettings', 'paxSidePanelSettings']);
              return {
                uiToken: tok,
                uiGeminiKey: key,
                localHydratedToken: localHydrated?.paxBridgeSettings?.token || '',
                localHydratedGeminiKey: localHydrated?.paxSidePanelSettings?.geminiApiKey || '',
              };
            }
          }
          return {
            uiToken: document.getElementById('token')?.value || '',
            uiGeminiKey: document.getElementById('geminiApiKey')?.value || '',
          };
        })()`,
        awaitPromise: true,
        returnByValue: true,
      },
      sp2Session
    );

    assert.equal(recoveredInRun2.result.value.uiToken, 'e2e-persisted-bridge-token');
    assert.equal(recoveredInRun2.result.value.uiGeminiKey, 'e2e-persisted-gemini-key');
    assert.equal(recoveredInRun2.result.value.localHydratedToken, 'e2e-persisted-bridge-token');
    assert.equal(recoveredInRun2.result.value.localHydratedGeminiKey, 'e2e-persisted-gemini-key');
  } finally {
    await stopChrome(run1);
    await stopChrome(run2);
    await fs.rm(tmpDir, { recursive: true, force: true, maxRetries: 5, retryDelay: 100 });
  }
});
