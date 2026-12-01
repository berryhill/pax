import crypto from 'node:crypto';
import { EventEmitter } from 'node:events';
import { PROTOCOL_VERSION, MSG_TYPES } from '../extension/lib/protocol.js';

export class PaxBridgeClient extends EventEmitter {
  constructor({
    url = 'ws://127.0.0.1:8765/ws/controller',
    token = '',
    clientId = `ctrl-${crypto.randomBytes(4).toString('hex')}`,
    subscribeEvents = true,
    defaultTimeoutMs = 30000,
  } = {}) {
    super();
    this.url = url;
    this.token = token;
    this.clientId = clientId;
    this.subscribeEvents = subscribeEvents;
    this.defaultTimeoutMs = defaultTimeoutMs;
    this.ws = null;
    this.sessionId = null;
    this._seq = 0;
    this._pending = new Map();
  }

  connect() {
    return new Promise((resolve, reject) => {
      const ws = new WebSocket(this.url);
      this.ws = ws;
      let settled = false;

      ws.addEventListener('open', () => {
        ws.send(
          JSON.stringify({
            type: MSG_TYPES.HELLO,
            protocolVersion: PROTOCOL_VERSION,
            role: 'controller',
            clientId: this.clientId,
            token: this.token,
            subscribeEvents: this.subscribeEvents,
          })
        );
      });

      ws.addEventListener('message', (evt) => {
        let msg;
        try {
          msg = JSON.parse(String(evt.data));
        } catch {
          return;
        }

        if (msg.type === MSG_TYPES.HELLO_ACK) {
          this.sessionId = msg.sessionId;
          if (!settled) {
            settled = true;
            resolve(msg);
          }
          return;
        }

        if (msg.type === MSG_TYPES.ERROR && !settled) {
          settled = true;
          const err = new Error(msg.error?.message || 'Bridge handshake error');
          err.code = msg.error?.code;
          reject(err);
          return;
        }

        if (msg.type === MSG_TYPES.RESPONSE && msg.id) {
          const entry = this._pending.get(msg.id);
          if (!entry) return;
          clearTimeout(entry.timer);
          this._pending.delete(msg.id);
          if (msg.ok) {
            entry.resolve(msg.result);
          } else {
            const err = new Error(msg.error?.message || 'Command failed');
            err.code = msg.error?.code;
            err.details = msg.error?.details;
            entry.reject(err);
          }
          return;
        }

        if (msg.type === MSG_TYPES.EVENT) {
          this.emit('event', msg);
          if (msg.event) {
            this.emit(msg.event, msg);
          }
        }
      });

      ws.addEventListener('error', (err) => {
        if (!settled) {
          settled = true;
          reject(new Error(`WebSocket connection error: ${err.message || 'failed to connect'}`));
        }
      });

      ws.addEventListener('close', (evt) => {
        for (const [id, entry] of this._pending.entries()) {
          clearTimeout(entry.timer);
          entry.reject(new Error(`Bridge connection closed (code ${evt.code})`));
          this._pending.delete(id);
        }
        if (!settled) {
          settled = true;
          reject(new Error(`Bridge closed during handshake (code ${evt.code}: ${evt.reason || ''})`));
        }
        this.emit('close', evt);
      });
    });
  }

  send(method, params = {}, { clientId, timeoutMs = this.defaultTimeoutMs } = {}) {
    if (!this.ws || this.ws.readyState !== WebSocket.OPEN) {
      return Promise.reject(new Error('PaxBridgeClient is not connected'));
    }

    const id = `c-${++this._seq}`;
    return new Promise((resolve, reject) => {
      const timer = setTimeout(() => {
        this._pending.delete(id);
        reject(new Error(`Command '${method}' timed out after ${timeoutMs}ms`));
      }, timeoutMs);

      this._pending.set(id, { resolve, reject, timer });

      this.ws.send(
        JSON.stringify({
          type: MSG_TYPES.COMMAND,
          id,
          ...(clientId ? { clientId } : {}),
          method,
          params,
          timeoutMs,
        })
      );
    });
  }

  async listClients() {
    const res = await this.send('bridge.clients');
    return res.clients;
  }

  async waitForClient(timeoutMs = 15000) {
    const existing = await this.listClients();
    if (existing.length > 0) {
      return existing[0];
    }
    return new Promise((resolve, reject) => {
      const timer = setTimeout(() => {
        this.off('bridge.clientConnected', onConnect);
        reject(new Error(`Timed out after ${timeoutMs}ms waiting for a browser extension to connect`));
      }, timeoutMs);
      const onConnect = (msg) => {
        clearTimeout(timer);
        this.off('bridge.clientConnected', onConnect);
        resolve(msg.data);
      };
      this.on('bridge.clientConnected', onConnect);
    });
  }

  close() {
    if (this.ws && this.ws.readyState === WebSocket.OPEN) {
      this.ws.close(1000, 'Client closing');
    }
  }
}
