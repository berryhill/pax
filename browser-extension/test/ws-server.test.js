import test from 'node:test';
import assert from 'node:assert/strict';
import net from 'node:net';
import crypto from 'node:crypto';
import { createHttpWsServer } from '../bridge/ws-server.js';

function maskClientFrame(opcode, payload, fin = true) {
  const buf = Buffer.isBuffer(payload) ? payload : Buffer.from(payload);
  const maskKey = crypto.randomBytes(4);
  const len = buf.length;
  let header;
  if (len < 126) {
    header = Buffer.allocUnsafe(2);
    header[0] = (fin ? 0x80 : 0x00) | opcode;
    header[1] = 0x80 | len;
  } else if (len <= 0xffff) {
    header = Buffer.allocUnsafe(4);
    header[0] = (fin ? 0x80 : 0x00) | opcode;
    header[1] = 0x80 | 126;
    header.writeUInt16BE(len, 2);
  } else {
    header = Buffer.allocUnsafe(10);
    header[0] = (fin ? 0x80 : 0x00) | opcode;
    header[1] = 0x80 | 127;
    header.writeBigUInt64BE(BigInt(len), 2);
  }
  const masked = Buffer.allocUnsafe(len);
  for (let i = 0; i < len; i++) {
    masked[i] = buf[i] ^ maskKey[i & 3];
  }
  return Buffer.concat([header, maskKey, masked]);
}

async function startEchoServer() {
  const server = createHttpWsServer({
    onUpgrade(_req, url) {
      if (url.pathname === '/echo') return { accept: true };
      return { accept: false, statusCode: 404, statusText: 'Not Found' };
    },
    onConnection(ws) {
      ws.on('message', (msg) => ws.send(msg));
    },
  });
  await new Promise((resolve) => server.listen(0, '127.0.0.1', resolve));
  const { port } = server.address();
  return { server, port, url: `ws://127.0.0.1:${port}/echo` };
}

test('WebSocket echoes small, medium (16-bit), and large (64-bit) payloads', async () => {
  const { server, url } = await startEchoServer();
  try {
    const ws = new WebSocket(url);
    await new Promise((resolve, reject) => {
      ws.addEventListener('open', resolve, { once: true });
      ws.addEventListener('error', reject, { once: true });
    });

    const roundtrip = (text) =>
      new Promise((resolve) => {
        ws.addEventListener('message', (e) => resolve(String(e.data)), { once: true });
        ws.send(text);
      });

    // Small (< 126 bytes)
    const small = 'hello pax bridge';
    assert.equal(await roundtrip(small), small);

    // Medium (126 .. 65535 bytes)
    const medium = 'M'.repeat(4096);
    assert.equal(await roundtrip(medium), medium);

    // Large (> 65535 bytes — exercises 64-bit extended length both ways)
    const large = 'L'.repeat(180_000);
    const echoedLarge = await roundtrip(large);
    assert.equal(echoedLarge.length, large.length);
    assert.equal(echoedLarge, large);

    ws.close(1000, 'done');
  } finally {
    await new Promise((resolve) => server.close(resolve));
  }
});

test('WebSocket reassembles fragmented frames and handles interleaved ping + partial TCP chunks', async () => {
  let received = null;
  let sawPing = false;
  const server = createHttpWsServer({
    onConnection(ws) {
      ws.on('ping', () => {
        sawPing = true;
      });
      ws.on('message', (msg) => {
        received = msg;
        ws.send(`ACK:${msg}`);
      });
    },
  });

  await new Promise((resolve) => server.listen(0, '127.0.0.1', resolve));
  const { port } = server.address();

  try {
    const sock = net.connect(port, '127.0.0.1');
    await new Promise((resolve) => sock.once('connect', resolve));

    const key = crypto.randomBytes(16).toString('base64');
    sock.write(
      `GET /test HTTP/1.1\r\n` +
        `Host: 127.0.0.1:${port}\r\n` +
        `Upgrade: websocket\r\n` +
        `Connection: Upgrade\r\n` +
        `Sec-WebSocket-Key: ${key}\r\n` +
        `Sec-WebSocket-Version: 13\r\n\r\n`
    );

    const handshakeBuf = await new Promise((resolve) => sock.once('data', resolve));
    assert.ok(handshakeBuf.toString('utf8').includes('101 Switching Protocols'));

    // Fragment 1 (opcode TEXT, FIN=0), interleaved PING, Fragment 2 (opcode CONTINUATION, FIN=1)
    const f1 = maskClientFrame(0x1, 'part-one-', false);
    const ping = maskClientFrame(0x9, 'hb', true);
    const f2 = maskClientFrame(0x0, 'part-two', true);
    const combined = Buffer.concat([f1, ping, f2]);

    // Collect pong + ACK response while dripping fragmented bytes
    const responseChunks = [];
    let resolveResp;
    const respDone = new Promise((resolve) => {
      resolveResp = resolve;
    });
    const timer = setTimeout(resolveResp, 500);
    sock.on('data', (chunk) => {
      responseChunks.push(chunk);
      const all = Buffer.concat(responseChunks);
      if (all.toString('utf8').includes('ACK:part-one-part-two')) {
        clearTimeout(timer);
        resolveResp();
      }
    });

    // Drip bytes in tiny 3-byte chunks to verify streaming buffer assembly
    for (let i = 0; i < combined.length; i += 3) {
      sock.write(combined.subarray(i, i + 3));
      await new Promise((r) => setTimeout(r, 2));
    }

    await respDone;

    assert.equal(sawPing, true);
    assert.equal(received, 'part-one-part-two');
    const rawOut = Buffer.concat(responseChunks);
    // Pong opcode 0x8A followed by payload "hb"
    assert.ok(rawOut.includes(Buffer.from([0x8a, 0x02, 0x68, 0x62])));
    assert.ok(rawOut.toString('utf8').includes('ACK:part-one-part-two'));
    sock.destroy();
  } finally {
    await new Promise((resolve) => server.close(resolve));
  }
});

test('WebSocket rejects unknown upgrade path with 404', async () => {
  const { server, port } = await startEchoServer();
  try {
    await assert.rejects(async () => {
      await new Promise((resolve, reject) => {
        const ws = new WebSocket(`ws://127.0.0.1:${port}/nope`);
        ws.addEventListener('open', resolve, { once: true });
        ws.addEventListener('error', () => reject(new Error('rejected')), { once: true });
      });
    });
  } finally {
    await new Promise((resolve) => server.close(resolve));
  }
});
