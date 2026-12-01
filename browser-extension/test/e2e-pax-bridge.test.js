import test from 'node:test';
import assert from 'node:assert/strict';
import fs from 'node:fs/promises';
import net from 'node:net';
import os from 'node:os';
import path from 'node:path';
import http from 'node:http';
import { spawn } from 'node:child_process';
import { fileURLToPath } from 'node:url';
import { PaxBridgeClient } from '../bridge/client.js';

const __dirname = path.dirname(fileURLToPath(import.meta.url));
const EXTENSION_SRC = path.resolve(__dirname, '../extension');

async function findFreePort() {
  return await new Promise((resolve, reject) => {
    const srv = net.createServer();
    srv.unref();
    srv.on('error', reject);
    srv.listen(0, '127.0.0.1', () => {
      const { port } = srv.address();
      srv.close(() => resolve(port));
    });
  });
}

async function findChromeBinary() {
  const candidates = [
    process.env.CHROME_PATH,
    '/usr/bin/google-chrome',
    '/usr/bin/chromium',
    '/usr/bin/chromium-browser',
  ].filter(Boolean);
  for (const p of candidates) {
    try {
      await fs.access(p);
      return p;
    } catch {
      // continue
    }
  }
  return null;
}

async function findPaxFleetBridge() {
  const candidates = [
    process.env.PAX_FLEET_BRIDGE_DIR,
    path.resolve(__dirname, '../../bridge'),
  ].filter(Boolean);
  for (const dir of candidates) {
    try {
      await fs.access(path.join(dir, 'src/fleet_bridge/browser_hub.py'));
      const venvPython = path.join(dir, '.venv/bin/python');
      try {
        await fs.access(venvPython);
        return { dir, cmd: venvPython, args: ['-m', 'fleet_bridge.cli'] };
      } catch {
        return { dir, cmd: 'uv', args: ['run', 'python', '-m', 'fleet_bridge.cli'] };
      }
    } catch {
      // continue
    }
  }
  return null;
}

async function startFixtureSite() {
  const html = `<!doctype html>
<html>
  <head><meta charset="utf-8"><title>Pax Fleet E2E Page</title></head>
  <body>
    <h1 id="title">Connected to Pax Fleet Bridge</h1>
    <input id="box" type="text" placeholder="Type here" />
    <button id="go" type="button">Apply</button>
    <p id="res">initial</p>
    <script>
      document.getElementById('go').addEventListener('click', () => {
        document.getElementById('res').textContent = 'Set: ' + document.getElementById('box').value;
      });
    </script>
  </body>
</html>`;
  const server = http.createServer((_req, res) => {
    res.writeHead(200, { 'Content-Type': 'text/html; charset=utf-8' });
    res.end(html);
  });
  await new Promise((resolve) => server.listen(0, '127.0.0.1', resolve));
  return { server, url: `http://127.0.0.1:${server.address().port}/` };
}

async function waitForHealth(url, timeoutMs = 15000) {
  const deadline = Date.now() + timeoutMs;
  while (Date.now() < deadline) {
    try {
      const r = await fetch(`${url}/health`);
      if (r.ok) return await r.json();
    } catch {
      // retry
    }
    await new Promise((r) => setTimeout(r, 150));
  }
  throw new Error(`Timed out waiting for Pax Fleet Bridge at ${url}`);
}

async function openMcpSseSession(baseUrl, token) {
  const ac = new AbortController();
  const res = await fetch(`${baseUrl}/mcp_server/sse`, {
    headers: { Authorization: `Bearer ${token}` },
    signal: ac.signal,
  });
  assert.equal(res.status, 200);
  const reader = res.body.getReader();
  const decoder = new TextDecoder();
  let buf = '';
  let endpointPath = null;
  const pendingRpc = new Map();

  const endpointReady = new Promise((resolve, reject) => {
    const timer = setTimeout(() => reject(new Error('Timed out waiting for SSE endpoint event')), 5000);
    (async () => {
      try {
        while (true) {
          const { value, done } = await reader.read();
          if (done) break;
          buf += decoder.decode(value, { stream: true });
          let sep;
          while ((sep = buf.indexOf('\n\n')) !== -1) {
            const block = buf.slice(0, sep);
            buf = buf.slice(sep + 2);
            let eventType = 'message';
            const dataLines = [];
            for (const line of block.split('\n')) {
              if (line.startsWith('event:')) eventType = line.slice(6).trim();
              else if (line.startsWith('data:')) dataLines.push(line.slice(5).trim());
            }
            const dataStr = dataLines.join('\n');
            if (eventType === 'endpoint' && dataStr && !endpointPath) {
              endpointPath = dataStr;
              clearTimeout(timer);
              resolve(endpointPath);
            } else if (eventType === 'message' && dataStr) {
              const msg = JSON.parse(dataStr);
              if (msg.id !== undefined && pendingRpc.has(msg.id)) {
                const { resolve: resFn } = pendingRpc.get(msg.id);
                pendingRpc.delete(msg.id);
                resFn(msg);
              }
            }
          }
        }
      } catch {
        // stream aborted on close
      }
    })();
  });

  await endpointReady;
  let seq = 0;

  return {
    async call(method, params = {}) {
      const id = ++seq;
      const responsePromise = new Promise((resolve, reject) => {
        const timer = setTimeout(() => {
          pendingRpc.delete(id);
          reject(new Error(`MCP RPC '${method}' timed out`));
        }, 15000);
        pendingRpc.set(id, {
          resolve: (msg) => {
            clearTimeout(timer);
            resolve(msg);
          },
        });
      });

      const postRes = await fetch(`${baseUrl}${endpointPath}`, {
        method: 'POST',
        headers: {
          Authorization: `Bearer ${token}`,
          'Content-Type': 'application/json',
        },
        body: JSON.stringify({ jsonrpc: '2.0', id, method, params }),
      });
      assert.equal(postRes.status, 202);
      return await responsePromise;
    },
    close() {
      ac.abort();
    },
  };
}

test('E2E: Real Chrome extension connects to real Python Pax Fleet Bridge (WS + REST + MCP SSE)', async (t) => {
  const chromeBin = await findChromeBinary();
  if (!chromeBin) {
    t.skip('No Chrome/Chromium binary found');
    return;
  }
  const bridgeRuntime = await findPaxFleetBridge();
  if (!bridgeRuntime) {
    t.skip('No Pax Fleet Bridge checkout with browser_hub.py found');
    return;
  }

  const tmpDir = await fs.mkdtemp(path.join(os.tmpdir(), 'pax-real-e2e-'));
  const extDir = path.join(tmpDir, 'extension');
  const profileDir = path.join(tmpDir, 'profile');
  const dataDir = path.join(tmpDir, 'bridge-data');
  await fs.cp(EXTENSION_SRC, extDir, { recursive: true });
  await fs.mkdir(profileDir, { recursive: true });
  await fs.mkdir(dataDir, { recursive: true });

  const port = await findFreePort();
  const token = 'pax-real-e2e-secret';
  const httpUrl = `http://127.0.0.1:${port}`;
  const extWsUrl = `ws://127.0.0.1:${port}/ws/extension`;
  const ctrlWsUrl = `ws://127.0.0.1:${port}/ws/controller`;

  await fs.writeFile(
    path.join(extDir, 'config.json'),
    JSON.stringify({ bridgeUrl: extWsUrl, token, autoConnect: true, streamEvents: true }, null, 2)
  );

  const fixture = await startFixtureSite();

  // Start the real Python FastAPI pax-fleet-bridge
  const bridgeProc = spawn(
    bridgeRuntime.cmd,
    bridgeRuntime.args,
    {
      cwd: bridgeRuntime.dir,
      env: {
        ...process.env,
        FLEET_BRIDGE_HOST: '127.0.0.1',
        FLEET_BRIDGE_PORT: String(port),
        FLEET_BEARER_TOKEN: token,
        FLEET_DATA_DIR: dataDir,
        FLEET_ENABLE_AGY: '0',
        FLEET_ENABLE_DOER: '0',
      },
      stdio: ['ignore', 'pipe', 'pipe'],
    }
  );

  let bridgeLogs = '';
  bridgeProc.stderr.on('data', (d) => (bridgeLogs += d.toString('utf8')));
  bridgeProc.stdout.on('data', (d) => (bridgeLogs += d.toString('utf8')));

  let chromeProc = null;
  let controller = null;
  let mcp = null;

  try {
    const health0 = await waitForHealth(httpUrl);
    assert.equal(health0.server.name, 'pax-fleet-bridge');
    assert.equal(health0.connected_browsers, 0);

    controller = new PaxBridgeClient({ url: ctrlWsUrl, token });
    await controller.connect();

    chromeProc = spawn(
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
    const devtoolsWsUrl = await new Promise((resolve, reject) => {
      const timer = setTimeout(() => reject(new Error(`Chrome DevTools timeout:\n${chromeStderr}`)), 10000);
      chromeProc.stderr.on('data', (chunk) => {
        chromeStderr += chunk.toString('utf8');
        const m = chromeStderr.match(/DevTools listening on (ws:\/\/[^\s]+)/);
        if (m) {
          clearTimeout(timer);
          resolve(m[1]);
        }
      });
    });

    const bootWs = new WebSocket(devtoolsWsUrl);
    await new Promise((resolve, reject) => {
      bootWs.addEventListener('open', resolve, { once: true });
      bootWs.addEventListener('error', () => reject(new Error('Bootstrap WS error')), { once: true });
    });
    bootWs.send(JSON.stringify({ id: 1, method: 'Extensions.loadUnpacked', params: { path: extDir } }));
    const loadResp = await new Promise((resolve) => {
      bootWs.addEventListener('message', (e) => resolve(JSON.parse(String(e.data))), { once: true });
    });
    assert.ok(loadResp.result?.id, `Extensions.loadUnpacked failed: ${JSON.stringify(loadResp)}`);
    bootWs.close();

    // 1. Wait for extension to connect to Python pax-fleet-bridge
    const connected = await controller.waitForClient(15000).catch((err) => {
      throw new Error(`${err.message}\nBridge logs:\n${bridgeLogs.slice(-1500)}`);
    });
    assert.ok(connected.clientId.startsWith('pax-ext-'));

    const health1 = await (await fetch(`${httpUrl}/health`)).json();
    assert.equal(health1.connected_browsers, 1);

    // 2. Drive Chrome via pax-fleet-bridge REST API (/api/v1/browser/command)
    const createRes = await fetch(`${httpUrl}/api/v1/browser/command`, {
      method: 'POST',
      headers: {
        Authorization: `Bearer ${token}`,
        'Content-Type': 'application/json',
      },
      body: JSON.stringify({
        method: 'tabs.create',
        params: { url: fixture.url, active: true, waitForLoad: true },
      }),
    });
    assert.equal(createRes.status, 200);
    const createdTab = (await createRes.json()).result;
    assert.equal(createdTab.title, 'Pax Fleet E2E Page');

    // 3. Drive Chrome over real Pax MCP SSE (/mcp_server/sse + /mcp_server/messages)!
    mcp = await openMcpSseSession(httpUrl, token);
    const toolsList = await mcp.call('tools/list');
    const names = toolsList.result.tools.map((tool) => tool.name);
    assert.ok(names.includes('browser_status'));
    assert.ok(names.includes('browser_inspect'));
    assert.ok(names.includes('browser_command'));

    // MCP browser_command: type + click
    const typeRpc = await mcp.call('tools/call', {
      name: 'browser_command',
      arguments: {
        method: 'dom.type',
        params: { tabId: createdTab.id, selector: '#box', text: 'Voice Command' },
      },
    });
    assert.equal(typeRpc.result.isError, false);

    const clickRpc = await mcp.call('tools/call', {
      name: 'browser_command',
      arguments: {
        method: 'dom.click',
        params: { tabId: createdTab.id, selector: '#go', trusted: true },
      },
    });
    assert.equal(clickRpc.result.isError, false);

    // MCP browser_inspect: read back updated DOM text & interactive elements
    const inspectRpc = await mcp.call('tools/call', {
      name: 'browser_inspect',
      arguments: { tab_id: createdTab.id },
    });
    assert.equal(inspectRpc.result.isError, false);
    const inspectData = JSON.parse(inspectRpc.result.content[0].text);
    assert.ok(inspectData.text.includes('Set: Voice Command'));
    assert.ok(inspectData.elements.some((el) => el.selector === '#go'));

    // MCP browser_command: tabs.screenshot persists real PNG to bridge dataDir
    const shotRpc = await mcp.call('tools/call', {
      name: 'browser_command',
      arguments: {
        method: 'tabs.screenshot',
        params: { tabId: createdTab.id, format: 'png' },
      },
    });
    assert.equal(shotRpc.result.isError, false);
    const shotData = JSON.parse(shotRpc.result.content[0].text);
    const pngBytes = await fs.readFile(shotData.result.saved_path);
    assert.deepEqual(pngBytes.subarray(0, 4), Buffer.from([0x89, 0x50, 0x4e, 0x47]));

    // 4. Drive Chrome via WS /ws/controller (PaxBridgeClient) & clean up tab
    const evalRes = await controller.send('page.eval', {
      tabId: createdTab.id,
      expression: 'document.getElementById("res").textContent',
    });
    assert.equal(evalRes.value, 'Set: Voice Command');

    await controller.send('cdp.detach', { tabId: createdTab.id });
    await controller.send('tabs.close', { tabId: createdTab.id });
  } finally {
    mcp?.close();
    controller?.close();
    if (chromeProc) {
      chromeProc.kill('SIGTERM');
      await new Promise((r) => {
        const t = setTimeout(() => { chromeProc.kill('SIGKILL'); r(); }, 3000);
        chromeProc.once('exit', () => { clearTimeout(t); r(); });
      });
    }
    bridgeProc.kill('SIGTERM');
    await new Promise((r) => {
      const t = setTimeout(() => { bridgeProc.kill('SIGKILL'); r(); }, 3000);
      bridgeProc.once('exit', () => { clearTimeout(t); r(); });
    });
    await new Promise((r) => fixture.server.close(r));
    await fs.rm(tmpDir, { recursive: true, force: true });
  }
});
