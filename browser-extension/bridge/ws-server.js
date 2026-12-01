import http from 'node:http';
import crypto from 'node:crypto';
import { EventEmitter } from 'node:events';

const WS_MAGIC_GUID = '258EAFA5-E914-47DA-95CA-C5AB0DC85B11';

export const WS_READY_STATE = Object.freeze({
  OPEN: 1,
  CLOSING: 2,
  CLOSED: 3,
});

export const WS_OPCODES = Object.freeze({
  CONTINUATION: 0x0,
  TEXT: 0x1,
  BINARY: 0x2,
  CLOSE: 0x8,
  PING: 0x9,
  PONG: 0xa,
});

export function encodeServerFrame(opcode, payloadBuf, fin = true) {
  const payload = Buffer.isBuffer(payloadBuf) ? payloadBuf : Buffer.from(payloadBuf || '');
  const len = payload.length;
  let header;

  if (len < 126) {
    header = Buffer.allocUnsafe(2);
    header[0] = (fin ? 0x80 : 0x00) | (opcode & 0x0f);
    header[1] = len;
  } else if (len <= 0xffff) {
    header = Buffer.allocUnsafe(4);
    header[0] = (fin ? 0x80 : 0x00) | (opcode & 0x0f);
    header[1] = 126;
    header.writeUInt16BE(len, 2);
  } else {
    header = Buffer.allocUnsafe(10);
    header[0] = (fin ? 0x80 : 0x00) | (opcode & 0x0f);
    header[1] = 127;
    header.writeBigUInt64BE(BigInt(len), 2);
  }

  return len === 0 ? header : Buffer.concat([header, payload]);
}

export class WebSocketConnection extends EventEmitter {
  constructor(socket, req, url, { maxPayloadBytes = 32 * 1024 * 1024 } = {}) {
    super();
    this.id = `ws-${crypto.randomBytes(6).toString('hex')}`;
    this.socket = socket;
    this.req = req;
    this.url = url;
    this.maxPayloadBytes = maxPayloadBytes;
    this.readyState = WS_READY_STATE.OPEN;

    this._buffer = Buffer.alloc(0);
    this._fragmentOpcode = null;
    this._fragments = [];
    this._fragmentBytes = 0;
    this._closeSent = false;
    this._closed = false;

    socket.setNoDelay(true);

    socket.on('data', (chunk) => this._onData(chunk));
    socket.on('error', (err) => {
      this.emit('error', err);
      this._finalizeClose(1006, err.message);
    });
    socket.on('close', () => {
      this._finalizeClose(1006, 'Socket closed');
    });
    socket.on('end', () => {
      if (!socket.destroyed) {
        socket.end();
      }
      this._finalizeClose(1000, '');
    });
  }

  get isOpen() {
    return this.readyState === WS_READY_STATE.OPEN && !this.socket.destroyed;
  }

  send(data) {
    if (!this.isOpen) {
      return false;
    }
    if (Buffer.isBuffer(data)) {
      this.socket.write(encodeServerFrame(WS_OPCODES.BINARY, data));
    } else {
      this.socket.write(encodeServerFrame(WS_OPCODES.TEXT, Buffer.from(String(data), 'utf8')));
    }
    return true;
  }

  sendJson(obj) {
    return this.send(JSON.stringify(obj));
  }

  ping(payload = '') {
    if (!this.isOpen) {
      return false;
    }
    this.socket.write(encodeServerFrame(WS_OPCODES.PING, Buffer.from(payload)));
    return true;
  }

  pong(payload = '') {
    if (!this.isOpen) {
      return false;
    }
    this.socket.write(encodeServerFrame(WS_OPCODES.PONG, Buffer.from(payload)));
    return true;
  }

  close(code = 1000, reason = '') {
    if (this.readyState === WS_READY_STATE.CLOSED) {
      return;
    }
    this.readyState = WS_READY_STATE.CLOSING;
    if (!this._closeSent && !this.socket.destroyed) {
      this._closeSent = true;
      const reasonBuf = Buffer.from(String(reason || ''), 'utf8');
      const payload = Buffer.allocUnsafe(2 + reasonBuf.length);
      payload.writeUInt16BE(code, 0);
      reasonBuf.copy(payload, 2);
      try {
        this.socket.write(encodeServerFrame(WS_OPCODES.CLOSE, payload));
      } catch {
        // Ignore write errors during shutdown.
      }
      this.socket.end();
    }
    this._finalizeClose(code, reason);
  }

  _finalizeClose(code, reason) {
    if (this._closed) {
      return;
    }
    this._closed = true;
    this.readyState = WS_READY_STATE.CLOSED;
    this._buffer = Buffer.alloc(0);
    this._fragments = [];
    this.emit('close', code, reason);
  }

  _onData(chunk) {
    if (!chunk || chunk.length === 0 || this._closed) {
      return;
    }
    this._buffer = this._buffer.length === 0 ? chunk : Buffer.concat([this._buffer, chunk]);

    let offset = 0;
    const buf = this._buffer;

    while (buf.length - offset >= 2) {
      const b0 = buf[offset];
      const b1 = buf[offset + 1];
      const fin = (b0 & 0x80) !== 0;
      const opcode = b0 & 0x0f;
      const masked = (b1 & 0x80) !== 0;
      let payloadLen = b1 & 0x7f;
      let headerLen = 2;

      if (payloadLen === 126) {
        if (buf.length - offset < 4) break;
        payloadLen = buf.readUInt16BE(offset + 2);
        headerLen = 4;
      } else if (payloadLen === 127) {
        if (buf.length - offset < 10) break;
        const bigLen = buf.readBigUInt64BE(offset + 2);
        if (bigLen > BigInt(this.maxPayloadBytes)) {
          this.close(1009, 'Payload too large');
          return;
        }
        payloadLen = Number(bigLen);
        headerLen = 10;
      }

      if (payloadLen > this.maxPayloadBytes) {
        this.close(1009, 'Payload too large');
        return;
      }

      const maskLen = masked ? 4 : 0;
      const frameLen = headerLen + maskLen + payloadLen;
      if (buf.length - offset < frameLen) {
        break;
      }

      let payload;
      const payloadStart = offset + headerLen + maskLen;
      if (masked) {
        const maskKey = buf.subarray(offset + headerLen, payloadStart);
        payload = Buffer.allocUnsafe(payloadLen);
        for (let i = 0; i < payloadLen; i++) {
          payload[i] = buf[payloadStart + i] ^ maskKey[i & 3];
        }
      } else {
        payload = Buffer.from(buf.subarray(payloadStart, payloadStart + payloadLen));
      }

      offset += frameLen;
      this._handleFrame(fin, opcode, payload);
      if (this._closed) {
        return;
      }
    }

    this._buffer = offset > 0 ? Buffer.from(buf.subarray(offset)) : buf;
  }

  _handleFrame(fin, opcode, payload) {
    // Control frames
    if (opcode === WS_OPCODES.CLOSE) {
      let code = 1005;
      let reason = '';
      if (payload.length >= 2) {
        code = payload.readUInt16BE(0);
        reason = payload.subarray(2).toString('utf8');
      }
      this.close(code === 1005 ? 1000 : code, reason);
      return;
    }

    if (opcode === WS_OPCODES.PING) {
      this.pong(payload);
      this.emit('ping', payload);
      return;
    }

    if (opcode === WS_OPCODES.PONG) {
      this.emit('pong', payload);
      return;
    }

    // Data frames
    if (opcode === WS_OPCODES.TEXT || opcode === WS_OPCODES.BINARY) {
      if (this._fragmentOpcode !== null) {
        this.close(1002, 'Unexpected new data frame during fragmented message');
        return;
      }
      if (fin) {
        this._emitMessage(opcode, payload);
      } else {
        this._fragmentOpcode = opcode;
        this._fragments = [payload];
        this._fragmentBytes = payload.length;
      }
      return;
    }

    if (opcode === WS_OPCODES.CONTINUATION) {
      if (this._fragmentOpcode === null) {
        this.close(1002, 'Unexpected continuation frame');
        return;
      }
      this._fragmentBytes += payload.length;
      if (this._fragmentBytes > this.maxPayloadBytes) {
        this.close(1009, 'Fragmented message too large');
        return;
      }
      this._fragments.push(payload);
      if (fin) {
        const fullPayload = Buffer.concat(this._fragments, this._fragmentBytes);
        const origOpcode = this._fragmentOpcode;
        this._fragmentOpcode = null;
        this._fragments = [];
        this._fragmentBytes = 0;
        this._emitMessage(origOpcode, fullPayload);
      }
      return;
    }

    this.close(1002, `Unsupported opcode ${opcode}`);
  }

  _emitMessage(opcode, payload) {
    if (opcode === WS_OPCODES.TEXT) {
      this.emit('message', payload.toString('utf8'), false);
    } else {
      this.emit('message', payload, true);
    }
  }
}

function rejectUpgrade(socket, statusCode, statusText) {
  const body = `${statusCode} ${statusText}\r\n`;
  socket.write(
    `HTTP/1.1 ${statusCode} ${statusText}\r\n` +
      `Content-Type: text/plain\r\n` +
      `Content-Length: ${Buffer.byteLength(body)}\r\n` +
      `Connection: close\r\n\r\n${body}`
  );
  socket.destroy();
}

export function createHttpWsServer({
  onRequest,
  onUpgrade,
  onConnection,
  maxPayloadBytes = 32 * 1024 * 1024,
}) {
  const server = http.createServer((req, res) => {
    if (onRequest) {
      onRequest(req, res);
    } else {
      res.writeHead(404, { 'Content-Type': 'application/json' });
      res.end(JSON.stringify({ error: 'Not Found' }));
    }
  });

  server.on('upgrade', (req, socket, head) => {
    const upgradeHeader = (req.headers.upgrade || '').toLowerCase();
    const wsKey = req.headers['sec-websocket-key'];
    if (upgradeHeader !== 'websocket' || !wsKey) {
      rejectUpgrade(socket, 400, 'Bad Request');
      return;
    }

    const host = req.headers.host || '127.0.0.1';
    let url;
    try {
      url = new URL(req.url || '/', `http://${host}`);
    } catch {
      rejectUpgrade(socket, 400, 'Bad Request');
      return;
    }

    let upgradeContext;
    if (onUpgrade) {
      const decision = onUpgrade(req, url);
      if (decision && decision.accept === false) {
        rejectUpgrade(socket, decision.statusCode || 403, decision.statusText || 'Forbidden');
        return;
      }
      upgradeContext = decision?.context;
    }

    const acceptKey = crypto
      .createHash('sha1')
      .update(wsKey + WS_MAGIC_GUID)
      .digest('base64');

    socket.write(
      'HTTP/1.1 101 Switching Protocols\r\n' +
        'Upgrade: websocket\r\n' +
        'Connection: Upgrade\r\n' +
        `Sec-WebSocket-Accept: ${acceptKey}\r\n\r\n`
    );

    const conn = new WebSocketConnection(socket, req, url, { maxPayloadBytes });
    if (onConnection) {
      onConnection(conn, req, url, upgradeContext);
    }
    if (head && head.length > 0) {
      conn._onData(head);
    }
  });

  return server;
}
