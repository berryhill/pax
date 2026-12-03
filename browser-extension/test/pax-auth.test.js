import test from 'node:test';
import assert from 'node:assert/strict';
import http from 'node:http';

import {
  EMPTY_BODY_SHA256,
  HEADER_DEVICE_ID,
  HEADER_NONCE,
  HEADER_SIGNATURE,
  HEADER_TIMESTAMP,
  PaxProtocolError,
  b64urlDecode,
  b64urlEncode,
  canonicalHttpRequest,
  canonicalPairRequest,
  canonicalPairResponse,
  completeBridgePairing,
  createPaxRequestSigner,
  decodePairingUri,
  deriveBridgeId,
  ed25519Sign,
  ed25519Verify,
  generateDeviceIdentity,
  getOrCreateDeviceIdentity,
  parseAndValidatePairingPayload,
} from '../extension/sidepanel/lib/pax-auth.js';
import { McpSseClient, syncContextTurns } from '../extension/sidepanel/lib/mcp-client.js';

function createMemoryStorage() {
  const map = new Map();
  return {
    async get(key) {
      if (typeof key === 'string') return { [key]: map.get(key) };
      const out = {};
      for (const k of key) out[k] = map.get(k);
      return out;
    },
    async set(obj) {
      for (const [k, v] of Object.entries(obj)) map.set(k, v);
    },
  };
}

async function generateBridgeKeyPair() {
  const kp = await globalThis.crypto.subtle.generateKey({ name: 'Ed25519' }, true, [
    'sign',
    'verify',
  ]);
  const rawPub = new Uint8Array(await globalThis.crypto.subtle.exportKey('raw', kp.publicKey));
  const pubkeyB64Url = b64urlEncode(rawPub);
  const bridgeId = await deriveBridgeId(rawPub);
  return { privateKey: kp.privateKey, rawPub, pubkeyB64Url, bridgeId };
}

test('b64urlEncode/Decode round-trips unpadded base64url and rejects padded/invalid inputs', () => {
  const sample = new Uint8Array([0, 1, 2, 250, 251, 252, 253, 254, 255]);
  const encoded = b64urlEncode(sample);
  assert.ok(!encoded.includes('='));
  assert.deepEqual(b64urlDecode(encoded), sample);

  assert.throws(() => b64urlDecode('abc='), PaxProtocolError);
  assert.throws(() => b64urlDecode('abc+def'), PaxProtocolError);
  assert.throws(() => b64urlDecode(''), PaxProtocolError);
});

test('getOrCreateDeviceIdentity persists and reloads the same Ed25519 keypair', async () => {
  const storage = createMemoryStorage();
  const id1 = await getOrCreateDeviceIdentity(storage, { deviceName: 'Test Chrome' });
  const id2 = await getOrCreateDeviceIdentity(storage, { deviceName: 'Test Chrome' });

  assert.match(id1.deviceId, /^dev_[0-9a-f]{16}$/);
  assert.equal(id2.deviceId, id1.deviceId);
  assert.equal(id2.publicKeyB64Url, id1.publicKeyB64Url);

  const sig = await ed25519Sign(id2.privateKey, 'hello-pax');
  const ok = await ed25519Verify(b64urlDecode(id1.publicKeyB64Url), 'hello-pax', sig);
  assert.equal(ok, true);
});

test('decodePairingUri & parseAndValidatePairingPayload validate URI, JSON, fingerprint, and expiration', async () => {
  const bridge = await generateBridgeKeyPair();
  const payloadObj = {
    v: 1,
    bridge_id: bridge.bridgeId,
    name: 'Workstation',
    url: 'https://workstation.tailnet.ts.net:8765',
    pubkey: bridge.pubkeyB64Url,
    token: 'pair-token-xyz-123456',
    exp: 2000000000,
    bootstrap: { gemini_api_key: 'AIza-bootstrap' },
  };
  const compact = JSON.stringify(payloadObj);
  const uri = `pax://pair?d=${b64urlEncode(new TextEncoder().encode(compact))}`;

  const fromUri = await parseAndValidatePairingPayload(uri, { nowSec: 1999999900 });
  assert.equal(fromUri.bridgeId, bridge.bridgeId);
  assert.equal(fromUri.name, 'Workstation');
  assert.equal(fromUri.bootstrap.gemini_api_key, 'AIza-bootstrap');

  const fromJson = await decodePairingUri(compact);
  assert.equal(fromJson.url, payloadObj.url);

  // Expired payload rejected
  await assert.rejects(
    () => parseAndValidatePairingPayload(uri, { nowSec: 2000000001 }),
    (err) => err instanceof PaxProtocolError && err.code === 'PAIRING_TOKEN_EXPIRED'
  );

  // Mismatched bridge_id rejected
  const badIdJson = JSON.stringify({ ...payloadObj, bridge_id: 'brg_0000000000000000' });
  await assert.rejects(
    () => decodePairingUri(badIdJson),
    (err) => err instanceof PaxProtocolError && err.code === 'BRIDGE_IDENTITY_MISMATCH'
  );

  // Unsupported version rejected
  const badVerJson = JSON.stringify({ ...payloadObj, v: 99 });
  await assert.rejects(
    () => decodePairingUri(badVerJson),
    (err) => err instanceof PaxProtocolError && err.code === 'UNSUPPORTED_VERSION'
  );

  // Trailing slash rejected
  const trailingSlashJson = JSON.stringify({ ...payloadObj, url: `${payloadObj.url}/` });
  await assert.rejects(
    () => decodePairingUri(trailingSlashJson),
    (err) => err instanceof PaxProtocolError && err.code === 'MALFORMED_PAYLOAD'
  );
});

test('createPaxRequestSigner signs HTTP requests matching canonical pax-http-v1 and integrates with syncContextTurns + McpSseClient', async () => {
  const identity = await generateDeviceIdentity({ deviceName: 'Chrome Test' });
  const signer = createPaxRequestSigner(identity, {
    clockEpochSeconds: () => 1700000123,
    nonceGenerator: () => 'nonce_1234567890abcdef',
  });

  const url = 'https://remote.example.ts.net:8765/mcp_server/sse?foo=bar';
  const headers = await signer({ method: 'GET', url, body: '' });

  assert.equal(headers[HEADER_DEVICE_ID], identity.deviceId);
  assert.equal(headers[HEADER_TIMESTAMP], '1700000123');
  assert.equal(headers[HEADER_NONCE], 'nonce_1234567890abcdef');

  const expectedCanonical = canonicalHttpRequest({
    method: 'GET',
    pathAndQuery: '/mcp_server/sse?foo=bar',
    deviceId: identity.deviceId,
    timestamp: 1700000123,
    nonce: 'nonce_1234567890abcdef',
    bodySha256: EMPTY_BODY_SHA256,
  });
  const verified = await ed25519Verify(
    b64urlDecode(identity.publicKeyB64Url),
    expectedCanonical,
    headers[HEADER_SIGNATURE]
  );
  assert.equal(verified, true);

  // Verify syncContextTurns attaches X-Pax-* headers when authSigner is provided
  let capturedHeaders = null;
  const syncRes = await syncContextTurns({
    httpUrl: 'https://remote.example.ts.net:8765',
    authSigner: signer,
    turns: [{ id: 't1', role: 'user', text: 'hi' }],
    fetchImpl: async (_u, init) => {
      capturedHeaders = init.headers;
      return new Response(JSON.stringify({ ok: true }), { status: 200 });
    },
  });
  assert.equal(syncRes.ok, true);
  assert.equal(capturedHeaders[HEADER_DEVICE_ID], identity.deviceId);
  assert.ok(capturedHeaders[HEADER_SIGNATURE]);

  // Verify McpSseClient uses authSigner on SSE GET
  let sseHeaders = null;
  const client = new McpSseClient({
    httpUrl: 'https://remote.example.ts.net:8765',
    authSigner: signer,
    autoReconnect: false,
    fetchImpl: async (_u, init) => {
      sseHeaders = init.headers;
      return new Response('unauthorized', { status: 401 });
    },
  });
  await client.connect();
  assert.equal(sseHeaders[HEADER_DEVICE_ID], identity.deviceId);
  assert.ok(sseHeaders[HEADER_SIGNATURE]);
  assert.equal(sseHeaders.Authorization, undefined);
  client.close();
});

test('completeBridgePairing completes mutual Ed25519 handshake and rejects forged bridge signatures', async () => {
  const bridge = await generateBridgeKeyPair();
  const attacker = await generateBridgeKeyPair();
  const identity = await generateDeviceIdentity({ deviceName: 'Chrome Side Panel' });

  let forgeSignature = false;
  let receivedPairReq = null;

  const server = http.createServer(async (req, res) => {
    if (req.method === 'POST' && req.url === '/pair/complete') {
      const chunks = [];
      for await (const c of req) chunks.push(c);
      receivedPairReq = JSON.parse(Buffer.concat(chunks).toString('utf8'));

      // Verify client's Ed25519 request signature
      const canonicalReq = canonicalPairRequest({
        deviceId: receivedPairReq.device_id,
        deviceName: receivedPairReq.device_name,
        pubkey: receivedPairReq.pubkey,
        token: receivedPairReq.token,
        timestamp: receivedPairReq.timestamp,
        nonce: receivedPairReq.nonce,
      });
      const clientSigValid = await ed25519Verify(
        b64urlDecode(receivedPairReq.pubkey),
        canonicalReq,
        receivedPairReq.signature
      );
      assert.equal(clientSigValid, true);

      const pairedAt = 1700000500;
      const runtimes = ['agy', 'hermes'];
      const canonicalRes = canonicalPairResponse({
        bridgeId: bridge.bridgeId,
        deviceId: receivedPairReq.device_id,
        pairedAt,
        bridgeName: 'Studio Rig',
        bridgeVersion: '0.5.2',
        runtimes,
      });
      const signingKey = forgeSignature ? attacker.privateKey : bridge.privateKey;
      const bridgeSig = await ed25519Sign(signingKey, canonicalRes);

      res.writeHead(200, { 'Content-Type': 'application/json' });
      res.end(
        JSON.stringify({
          v: 1,
          bridge_id: bridge.bridgeId,
          device_id: receivedPairReq.device_id,
          paired_at: pairedAt,
          bridge_name: 'Studio Rig',
          bridge_version: '0.5.2',
          runtimes,
          signature: bridgeSig,
        })
      );
      return;
    }
    res.writeHead(404);
    res.end();
  });

  await new Promise((resolve) => server.listen(0, '127.0.0.1', resolve));
  const { port } = server.address();
  const baseUrl = `http://127.0.0.1:${port}`;

  try {
    const payloadObj = {
      v: 1,
      bridge_id: bridge.bridgeId,
      name: 'Studio Rig',
      url: baseUrl,
      pubkey: bridge.pubkeyB64Url,
      token: 'one-time-token-999',
      exp: 1700001000,
      bootstrap: { gemini_api_key: 'AIza-test-bootstrap' },
    };
    const uri = `pax://pair?d=${b64urlEncode(new TextEncoder().encode(JSON.stringify(payloadObj)))}`;

    // 1. Valid mutual pairing succeeds (including terminal-wrapped URI with newlines & indent spaces)
    const wrappedUri = `${uri.slice(0, 48)}\n    ${uri.slice(48, 110)}\n    ${uri.slice(110)}`;
    const result = await completeBridgePairing({
      rawPayload: wrappedUri,
      identity,
      clockEpochSeconds: () => 1700000400,
      nonceGenerator: () => 'pair_nonce_1234567890',
    });

    assert.equal(result.bridgeEntry.bridgeId, bridge.bridgeId);
    assert.equal(result.bridgeEntry.name, 'Studio Rig');
    assert.equal(result.bridgeEntry.authMode, 'ed25519');
    assert.equal(result.bridgeEntry.bridgePubkey, bridge.pubkeyB64Url);
    assert.equal(result.bootstrapGeminiApiKey, 'AIza-test-bootstrap');
    assert.equal(receivedPairReq.client_type, 'chrome-extension');

    // 2. MITM / forged bridge signature is rejected BEFORE persisting
    forgeSignature = true;
    await assert.rejects(
      () =>
        completeBridgePairing({
          rawPayload: uri,
          identity,
          clockEpochSeconds: () => 1700000400,
          nonceGenerator: () => 'pair_nonce_0987654321',
        }),
      (err) => err instanceof PaxProtocolError && err.code === 'BRIDGE_IDENTITY_MISMATCH'
    );
  } finally {
    await new Promise((resolve) => server.close(resolve));
  }
});
