import crypto from 'node:crypto';
import { pathToFileURL } from 'node:url';
import { createHttpWsServer } from './ws-server.js';
import {
  PROTOCOL_VERSION,
  MSG_TYPES,
  ERROR_CODES,
} from '../extension/lib/protocol.js';

export const DEFAULT_HOST = '127.0.0.1';
export const DEFAULT_PORT = 18792;

function readJsonBody(req, maxBytes = 10 * 1024 * 1024) {
  return new Promise((resolve, reject) => {
    const chunks = [];
    let total = 0;
    req.on('data', (chunk) => {
      total += chunk.length;
      if (total > maxBytes) {
        reject(new Error('Request body too large'));
        req.destroy();
        return;
      }
      chunks.push(chunk);
    });
    req.on('end', () => {
      if (chunks.length === 0) {
        resolve({});
        return;
      }
      try {
        resolve(JSON.parse(Buffer.concat(chunks).toString('utf8')));
      } catch (err) {
        reject(new Error(`Invalid JSON body: ${err.message}`));
      }
    });
    req.on('error', reject);
  });
}

function sendJson(res, statusCode, payload) {
  const body = JSON.stringify(payload);
  res.writeHead(statusCode, {
    'Content-Type': 'application/json; charset=utf-8',
    'Content-Length': Buffer.byteLength(body),
    'Access-Control-Allow-Origin': '*',
    'Access-Control-Allow-Methods': 'GET, POST, OPTIONS',
    'Access-Control-Allow-Headers': 'Content-Type, Authorization',
  });
  res.end(body);
}

export function createBridgeServer(options = {}) {
  const host = options.host ?? DEFAULT_HOST;
  const port = options.port ?? DEFAULT_PORT;
  const token = options.token ?? '';
  const defaultCommandTimeoutMs = options.defaultCommandTimeoutMs ?? 30000;
  const logger = options.logger === undefined ? console : options.logger;

  /** @type {Map<string, { clientId: string, sessionId: string, ws: any, connectedAt: number, lastSeenAt: number, meta: any }>} */
  const extensions = new Map();

  /** @type {Map<string, { controllerId: string, sessionId: string, ws: any, subscribeEvents: boolean, connectedAt: number }>} */
  const controllers = new Map();

  /** @type {Map<string, { clientId: string, resolve: Function, reject: Function, timer: NodeJS.Timeout, method: string }>} */
  const pendingCommands = new Map();

  let commandSeq = 0;

  function checkToken(candidate) {
    if (!token) return true;
    return candidate === token;
  }

  function listClients() {
    return Array.from(extensions.values()).map((ext) => ({
      clientId: ext.clientId,
      sessionId: ext.sessionId,
      connectedAt: ext.connectedAt,
      lastSeenAt: ext.lastSeenAt,
      meta: ext.meta,
    }));
  }

  function resolveTargetExtension(requestedClientId) {
    if (requestedClientId) {
      const ext = extensions.get(requestedClientId);
      if (!ext) {
        const err = new Error(`Extension client '${requestedClientId}' is not connected`);
        err.code = 'CLIENT_NOT_FOUND';
        throw err;
      }
      return ext;
    }

    if (extensions.size === 0) {
      const err = new Error('No browser extension is currently connected to Pax Bridge');
      err.code = 'NO_CLIENT_CONNECTED';
      throw err;
    }

    // Pick most recently seen connected extension when clientId is omitted
    let chosen = null;
    for (const ext of extensions.values()) {
      if (!chosen || ext.lastSeenAt >= chosen.lastSeenAt) {
        chosen = ext;
      }
    }
    return chosen;
  }

  function broadcastEvent(eventPayload) {
    for (const ctrl of controllers.values()) {
      if (ctrl.subscribeEvents && ctrl.ws.isOpen) {
        ctrl.ws.sendJson(eventPayload);
      }
    }
  }

  function sendCommandToExtension({ clientId, method, params = {}, timeoutMs = defaultCommandTimeoutMs }) {
    if (!method || typeof method !== 'string') {
      const err = new Error('Command method must be a non-empty string');
      err.code = ERROR_CODES.INVALID_PARAMS;
      return Promise.reject(err);
    }

    let ext;
    try {
      ext = resolveTargetExtension(clientId);
    } catch (err) {
      return Promise.reject(err);
    }

    const internalId = `bridge-cmd-${++commandSeq}-${crypto.randomBytes(3).toString('hex')}`;

    return new Promise((resolve, reject) => {
      const timer = setTimeout(() => {
        pendingCommands.delete(internalId);
        const err = new Error(`Command '${method}' timed out after ${timeoutMs}ms`);
        err.code = ERROR_CODES.TIMEOUT;
        reject(err);
      }, timeoutMs);

      pendingCommands.set(internalId, {
        clientId: ext.clientId,
        method,
        resolve,
        reject,
        timer,
      });

      const sent = ext.ws.sendJson({
        type: MSG_TYPES.COMMAND,
        id: internalId,
        method,
        params,
      });

      if (!sent) {
        clearTimeout(timer);
        pendingCommands.delete(internalId);
        const err = new Error(`Failed to send command '${method}': extension socket closed`);
        err.code = 'SOCKET_CLOSED';
        reject(err);
      }
    });
  }

  function failPendingForClient(clientId, reason) {
    for (const [id, pending] of pendingCommands.entries()) {
      if (pending.clientId === clientId) {
        clearTimeout(pending.timer);
        pendingCommands.delete(id);
        const err = new Error(`Extension '${clientId}' disconnected while running '${pending.method}': ${reason}`);
        err.code = 'CLIENT_DISCONNECTED';
        pending.reject(err);
      }
    }
  }

  function handleExtensionConnection(ws, url) {
    let registeredClientId = null;
    const queryToken = url.searchParams.get('token') || '';
    const sessionId = `sess-ext-${crypto.randomBytes(6).toString('hex')}`;

    ws.on('message', (raw, isBinary) => {
      if (isBinary) return;
      let msg;
      try {
        msg = JSON.parse(raw);
      } catch {
        ws.sendJson({
          type: MSG_TYPES.ERROR,
          error: { code: ERROR_CODES.INVALID_MESSAGE, message: 'Malformed JSON message' },
        });
        return;
      }

      if (msg.type === MSG_TYPES.PING) {
        if (registeredClientId && extensions.has(registeredClientId)) {
          extensions.get(registeredClientId).lastSeenAt = Date.now();
        }
        ws.sendJson({ type: MSG_TYPES.PONG, ts: msg.ts ?? Date.now() });
        return;
      }

      if (msg.type === MSG_TYPES.HELLO) {
        const providedToken = msg.token || queryToken;
        if (!checkToken(providedToken)) {
          ws.sendJson({
            type: MSG_TYPES.ERROR,
            error: { code: ERROR_CODES.UNAUTHORIZED, message: 'Invalid or missing bridge token' },
          });
          ws.close(4001, 'Unauthorized');
          return;
        }

        const clientId = String(msg.clientId || `pax-ext-${crypto.randomBytes(4).toString('hex')}`);

        // Replace stale connection with the same clientId if present
        const existing = extensions.get(clientId);
        if (existing && existing.ws !== ws) {
          existing.ws.close(4002, 'Replaced by newer connection');
        }

        registeredClientId = clientId;
        const now = Date.now();
        const record = {
          clientId,
          sessionId,
          ws,
          connectedAt: now,
          lastSeenAt: now,
          meta: msg.meta || {},
        };
        extensions.set(clientId, record);

        ws.sendJson({
          type: MSG_TYPES.HELLO_ACK,
          protocolVersion: PROTOCOL_VERSION,
          sessionId,
          clientId,
          serverTime: now,
        });

        logger?.info?.(`[pax-bridge] extension connected: ${clientId}`);
        broadcastEvent({
          type: MSG_TYPES.EVENT,
          clientId,
          event: 'bridge.clientConnected',
          ts: now,
          data: { clientId, sessionId, meta: record.meta },
        });
        return;
      }

      if (!registeredClientId) {
        ws.sendJson({
          type: MSG_TYPES.ERROR,
          error: { code: ERROR_CODES.INVALID_MESSAGE, message: 'Must send hello before other messages' },
        });
        return;
      }

      const ext = extensions.get(registeredClientId);
      if (ext) {
        ext.lastSeenAt = Date.now();
      }

      if (msg.type === MSG_TYPES.RESPONSE && msg.id) {
        const pending = pendingCommands.get(msg.id);
        if (!pending) return;
        clearTimeout(pending.timer);
        pendingCommands.delete(msg.id);
        if (msg.ok) {
          pending.resolve(msg.result);
        } else {
          const err = new Error(msg.error?.message || 'Extension command failed');
          err.code = msg.error?.code || ERROR_CODES.COMMAND_FAILED;
          err.details = msg.error?.details;
          pending.reject(err);
        }
        return;
      }

      if (msg.type === MSG_TYPES.EVENT) {
        broadcastEvent({
          type: MSG_TYPES.EVENT,
          clientId: registeredClientId,
          event: msg.event,
          ts: msg.ts || Date.now(),
          data: msg.data,
        });
      }
    });

    ws.on('close', (_code, reason) => {
      if (registeredClientId) {
        const current = extensions.get(registeredClientId);
        if (current && current.ws === ws) {
          extensions.delete(registeredClientId);
          failPendingForClient(registeredClientId, reason || 'Connection closed');
          logger?.info?.(`[pax-bridge] extension disconnected: ${registeredClientId}`);
          broadcastEvent({
            type: MSG_TYPES.EVENT,
            clientId: registeredClientId,
            event: 'bridge.clientDisconnected',
            ts: Date.now(),
            data: { clientId: registeredClientId, reason: reason || '' },
          });
        }
      }
    });
  }

  function handleControllerConnection(ws, url) {
    const queryToken = url.searchParams.get('token') || '';
    const sessionId = `sess-ctrl-${crypto.randomBytes(6).toString('hex')}`;
    let controllerId = null;
    let authenticated = false;

    ws.on('message', async (raw, isBinary) => {
      if (isBinary) return;
      let msg;
      try {
        msg = JSON.parse(raw);
      } catch {
        ws.sendJson({
          type: MSG_TYPES.ERROR,
          error: { code: ERROR_CODES.INVALID_MESSAGE, message: 'Malformed JSON message' },
        });
        return;
      }

      if (msg.type === MSG_TYPES.PING) {
        ws.sendJson({ type: MSG_TYPES.PONG, ts: msg.ts ?? Date.now() });
        return;
      }

      if (msg.type === MSG_TYPES.HELLO) {
        const providedToken = msg.token || queryToken;
        if (!checkToken(providedToken)) {
          ws.sendJson({
            type: MSG_TYPES.ERROR,
            error: { code: ERROR_CODES.UNAUTHORIZED, message: 'Invalid or missing bridge token' },
          });
          ws.close(4001, 'Unauthorized');
          return;
        }

        authenticated = true;
        controllerId = String(msg.clientId || `ctrl-${crypto.randomBytes(4).toString('hex')}`);
        const now = Date.now();
        controllers.set(sessionId, {
          controllerId,
          sessionId,
          ws,
          subscribeEvents: msg.subscribeEvents !== false,
          connectedAt: now,
        });

        ws.sendJson({
          type: MSG_TYPES.HELLO_ACK,
          protocolVersion: PROTOCOL_VERSION,
          sessionId,
          clientId: controllerId,
          serverTime: now,
        });
        return;
      }

      // Allow tokenless immediate command if no server token is set and controller skips hello
      if (!authenticated) {
        if (!token) {
          authenticated = true;
          controllerId = `ctrl-${crypto.randomBytes(4).toString('hex')}`;
          controllers.set(sessionId, {
            controllerId,
            sessionId,
            ws,
            subscribeEvents: false,
            connectedAt: Date.now(),
          });
        } else {
          ws.sendJson({
            type: MSG_TYPES.ERROR,
            error: { code: ERROR_CODES.UNAUTHORIZED, message: 'Must authenticate with hello first' },
          });
          return;
        }
      }

      if (msg.type === MSG_TYPES.COMMAND) {
        const reqId = msg.id ?? `anon-${crypto.randomBytes(4).toString('hex')}`;
        const method = msg.method;

        // Bridge meta-commands
        if (method === 'bridge.clients') {
          ws.sendJson({
            type: MSG_TYPES.RESPONSE,
            id: reqId,
            ok: true,
            result: { clients: listClients() },
          });
          return;
        }

        if (method === 'bridge.ping') {
          ws.sendJson({
            type: MSG_TYPES.RESPONSE,
            id: reqId,
            ok: true,
            result: { pong: true, serverTime: Date.now(), connectedClients: extensions.size },
          });
          return;
        }

        if (method === 'bridge.subscribeEvents') {
          const rec = controllers.get(sessionId);
          if (rec) {
            rec.subscribeEvents = Boolean(msg.params?.enabled ?? true);
          }
          ws.sendJson({
            type: MSG_TYPES.RESPONSE,
            id: reqId,
            ok: true,
            result: { subscribeEvents: controllers.get(sessionId)?.subscribeEvents ?? false },
          });
          return;
        }

        try {
          const result = await sendCommandToExtension({
            clientId: msg.clientId,
            method,
            params: msg.params || {},
            timeoutMs: msg.timeoutMs || defaultCommandTimeoutMs,
          });
          ws.sendJson({
            type: MSG_TYPES.RESPONSE,
            id: reqId,
            ok: true,
            result,
          });
        } catch (err) {
          ws.sendJson({
            type: MSG_TYPES.RESPONSE,
            id: reqId,
            ok: false,
            error: {
              code: err.code || ERROR_CODES.COMMAND_FAILED,
              message: err.message,
              ...(err.details !== undefined ? { details: err.details } : {}),
            },
          });
        }
      }
    });

    ws.on('close', () => {
      controllers.delete(sessionId);
    });
  }

  async function handleHttpRequest(req, res) {
    if (req.method === 'OPTIONS') {
      res.writeHead(204, {
        'Access-Control-Allow-Origin': '*',
        'Access-Control-Allow-Methods': 'GET, POST, OPTIONS',
        'Access-Control-Allow-Headers': 'Content-Type, Authorization',
      });
      res.end();
      return;
    }

    const url = new URL(req.url || '/', `http://${req.headers.host || '127.0.0.1'}`);

    if (req.method === 'GET' && url.pathname === '/health') {
      sendJson(res, 200, {
        ok: true,
        service: 'pax-bridge',
        protocolVersion: PROTOCOL_VERSION,
        connectedExtensions: extensions.size,
        connectedControllers: controllers.size,
        serverTime: Date.now(),
      });
      return;
    }

    // Auth check for /api/* routes
    if (url.pathname.startsWith('/api/')) {
      const authHeader = req.headers.authorization || '';
      const bearer = authHeader.startsWith('Bearer ') ? authHeader.slice(7).trim() : '';
      const queryToken = url.searchParams.get('token') || '';
      if (!checkToken(bearer || queryToken)) {
        sendJson(res, 401, {
          ok: false,
          error: { code: ERROR_CODES.UNAUTHORIZED, message: 'Invalid or missing Authorization token' },
        });
        return;
      }
    }

    if (req.method === 'GET' && url.pathname === '/api/clients') {
      sendJson(res, 200, { ok: true, clients: listClients() });
      return;
    }

    if (req.method === 'POST' && url.pathname === '/api/command') {
      let body;
      try {
        body = await readJsonBody(req);
      } catch (err) {
        sendJson(res, 400, {
          ok: false,
          error: { code: ERROR_CODES.INVALID_MESSAGE, message: err.message },
        });
        return;
      }

      if (body.method === 'bridge.clients') {
        sendJson(res, 200, { ok: true, result: { clients: listClients() } });
        return;
      }

      try {
        const result = await sendCommandToExtension({
          clientId: body.clientId,
          method: body.method,
          params: body.params || {},
          timeoutMs: body.timeoutMs || defaultCommandTimeoutMs,
        });
        sendJson(res, 200, { ok: true, result });
      } catch (err) {
        const status =
          err.code === 'NO_CLIENT_CONNECTED' || err.code === 'CLIENT_NOT_FOUND'
            ? 503
            : err.code === ERROR_CODES.TIMEOUT
            ? 504
            : 400;
        sendJson(res, status, {
          ok: false,
          error: {
            code: err.code || ERROR_CODES.COMMAND_FAILED,
            message: err.message,
            ...(err.details !== undefined ? { details: err.details } : {}),
          },
        });
      }
      return;
    }

    sendJson(res, 404, { ok: false, error: { code: 'NOT_FOUND', message: `Unknown route ${req.method} ${url.pathname}` } });
  }

  const httpServer = createHttpWsServer({
    onRequest: handleHttpRequest,
    onUpgrade(_req, url) {
      if (url.pathname === '/ws/extension' || url.pathname === '/ws/controller') {
        return { accept: true };
      }
      return { accept: false, statusCode: 404, statusText: 'Not Found' };
    },
    onConnection(ws, _req, url) {
      if (url.pathname === '/ws/extension') {
        handleExtensionConnection(ws, url);
      } else if (url.pathname === '/ws/controller') {
        handleControllerConnection(ws, url);
      }
    },
  });

  async function start() {
    await new Promise((resolve, reject) => {
      httpServer.once('error', reject);
      httpServer.listen(port, host, () => {
        httpServer.off('error', reject);
        resolve();
      });
    });
    const addr = httpServer.address();
    return {
      host: addr.address,
      port: addr.port,
      httpUrl: `http://${addr.address}:${addr.port}`,
      extensionWsUrl: `ws://${addr.address}:${addr.port}/ws/extension`,
      controllerWsUrl: `ws://${addr.address}:${addr.port}/ws/controller`,
    };
  }

  async function stop() {
    for (const ext of extensions.values()) {
      ext.ws.close(1001, 'Server shutting down');
    }
    for (const ctrl of controllers.values()) {
      ctrl.ws.close(1001, 'Server shutting down');
    }
    extensions.clear();
    controllers.clear();
    for (const [id, pending] of pendingCommands.entries()) {
      clearTimeout(pending.timer);
      pending.reject(new Error('Server stopped'));
      pendingCommands.delete(id);
    }
    await new Promise((resolve) => httpServer.close(() => resolve()));
  }

  return {
    httpServer,
    start,
    stop,
    listClients,
    sendCommandToExtension,
  };
}

function parseArgs(argv) {
  const opts = {
    host: process.env.PAX_BRIDGE_HOST || DEFAULT_HOST,
    port: Number(process.env.PAX_BRIDGE_PORT || DEFAULT_PORT),
    token: process.env.PAX_BRIDGE_TOKEN || '',
  };
  for (let i = 0; i < argv.length; i++) {
    const arg = argv[i];
    if (arg === '--host' && argv[i + 1]) opts.host = argv[++i];
    else if (arg === '--port' && argv[i + 1]) opts.port = Number(argv[++i]);
    else if (arg === '--token' && argv[i + 1]) opts.token = argv[++i];
  }
  return opts;
}

const isMain = process.argv[1] && import.meta.url === pathToFileURL(process.argv[1]).href;
if (isMain) {
  const opts = parseArgs(process.argv.slice(2));
  const bridge = createBridgeServer(opts);
  const info = await bridge.start();
  console.log(`Pax Bridge listening on ${info.httpUrl}`);
  console.log(`  Extension WebSocket : ${info.extensionWsUrl}`);
  console.log(`  Controller WebSocket: ${info.controllerWsUrl}`);
  console.log(`  HTTP Command API    : ${info.httpUrl}/api/command`);
  if (opts.token) {
    console.log('  Authentication      : Bearer / handshake token enabled');
  } else {
    console.log('  Authentication      : Disabled (set PAX_BRIDGE_TOKEN or --token to require auth)');
  }

  const shutdown = async () => {
    console.log('\nShutting down Pax Bridge...');
    await bridge.stop();
    process.exit(0);
  };
  process.on('SIGINT', shutdown);
  process.on('SIGTERM', shutdown);
}
