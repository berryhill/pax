/**
 * Pax Secure Onboarding & Ed25519 Mutual Auth (v1) for Chrome Extension (WebCrypto).
 * Mirrors `bridge/src/fleet_bridge/protocol.py` and Android's `BridgePairingClient.kt`.
 */

export const PROTOCOL_VERSION = 1;

export const HEADER_DEVICE_ID = 'X-Pax-Device-Id';
export const HEADER_TIMESTAMP = 'X-Pax-Timestamp';
export const HEADER_NONCE = 'X-Pax-Nonce';
export const HEADER_SIGNATURE = 'X-Pax-Signature';

export const EMPTY_BODY_SHA256 =
  'e3b0c44298fc1c149afbf4c8996fb92427ae41e4649b934ca495991b7852b855';

export const DOMAIN_PAIR_REQUEST = 'pax-pair-request-v1';
export const DOMAIN_PAIR_RESPONSE = 'pax-pair-response-v1';
export const DOMAIN_HTTP_REQUEST = 'pax-http-v1';

import {
  DEVICE_IDENTITY_STORAGE_KEY as SHARED_DEVICE_IDENTITY_KEY,
  readCredentialKey,
  writeCredentialKey,
} from '../../lib/credential-storage.js';

export const DEFAULT_CLIENT_TYPE = 'chrome-extension';
export const DEVICE_IDENTITY_STORAGE_KEY = SHARED_DEVICE_IDENTITY_KEY;

const DEVICE_ID_RE = /^[A-Za-z0-9._-]{4,64}$/;
const NONCE_RE = /^[A-Za-z0-9._-]{16,64}$/;
const B64URL_RE = /^[A-Za-z0-9_-]+$/;

const textEncoder = new TextEncoder();
const textDecoder = new TextDecoder('utf-8', { fatal: true });

export class PaxProtocolError extends Error {
  constructor(code, message) {
    super(message);
    this.name = 'PaxProtocolError';
    this.code = code;
  }
}

function invokeFetch(fetchImpl, url, init) {
  if (!fetchImpl || fetchImpl === globalThis.fetch) {
    return globalThis.fetch(url, init);
  }
  return fetchImpl(url, init);
}

/**
 * Encode raw Uint8Array bytes to unpadded RFC 4648 §5 base64url.
 */
export function b64urlEncode(bytes) {
  const arr = bytes instanceof Uint8Array ? bytes : new Uint8Array(bytes);
  let binary = '';
  for (let i = 0; i < arr.length; i += 1) {
    binary += String.fromCharCode(arr[i]);
  }
  return btoa(binary).replace(/\+/g, '-').replace(/\//g, '_').replace(/=+$/g, '');
}

/**
 * Decode an unpadded RFC 4648 §5 base64url string into Uint8Array.
 */
export function b64urlDecode(encoded) {
  if (typeof encoded !== 'string' || !encoded || encoded.includes('=')) {
    throw new PaxProtocolError(
      'MALFORMED_PAYLOAD',
      'Expected non-empty unpadded base64url string.'
    );
  }
  if (!B64URL_RE.test(encoded)) {
    throw new PaxProtocolError('MALFORMED_PAYLOAD', 'Invalid characters in base64url string.');
  }
  const rem = encoded.length % 4;
  if (rem === 1) {
    throw new PaxProtocolError('MALFORMED_PAYLOAD', 'Invalid base64url length.');
  }
  const padded = encoded.replace(/-/g, '+').replace(/_/g, '/') + '='.repeat((4 - rem) % 4);
  let binary;
  try {
    binary = atob(padded);
  } catch (err) {
    throw new PaxProtocolError('MALFORMED_PAYLOAD', `Invalid base64url encoding: ${err.message}`);
  }
  const out = new Uint8Array(binary.length);
  for (let i = 0; i < binary.length; i += 1) {
    out[i] = binary.charCodeAt(i);
  }
  return out;
}

export async function sha256Hex(data) {
  const bytes =
    typeof data === 'string'
      ? textEncoder.encode(data)
      : data instanceof Uint8Array
      ? data
      : new Uint8Array(data || 0);
  const digest = await globalThis.crypto.subtle.digest('SHA-256', bytes);
  const arr = new Uint8Array(digest);
  let hex = '';
  for (let i = 0; i < arr.length; i += 1) {
    hex += arr[i].toString(16).padStart(2, '0');
  }
  return hex;
}

export async function bodySha256Hex(body) {
  if (body === null || body === undefined) return EMPTY_BODY_SHA256;
  if (typeof body === 'string') {
    if (!body) return EMPTY_BODY_SHA256;
    return sha256Hex(textEncoder.encode(body));
  }
  const bytes = body instanceof Uint8Array ? body : new Uint8Array(body);
  if (bytes.byteLength === 0) return EMPTY_BODY_SHA256;
  return sha256Hex(bytes);
}

export async function deriveBridgeId(pubkeyBytes) {
  if (!(pubkeyBytes instanceof Uint8Array) || pubkeyBytes.length !== 32) {
    throw new PaxProtocolError('MALFORMED_PAYLOAD', 'Ed25519 public key must be exactly 32 bytes.');
  }
  const hex = await sha256Hex(pubkeyBytes);
  return `brg_${hex.slice(0, 16)}`;
}

export async function deriveDeviceId(pubkeyBytes) {
  if (!(pubkeyBytes instanceof Uint8Array) || pubkeyBytes.length !== 32) {
    throw new PaxProtocolError('MALFORMED_PAYLOAD', 'Ed25519 public key must be exactly 32 bytes.');
  }
  const hex = await sha256Hex(pubkeyBytes);
  return `dev_${hex.slice(0, 16)}`;
}

export function generateNonce(byteLength = 18) {
  const bytes = new Uint8Array(byteLength);
  globalThis.crypto.getRandomValues(bytes);
  return b64urlEncode(bytes);
}

function validateSingleLine(value, fieldName, maxLen = null) {
  if (typeof value !== 'string' || !value) {
    throw new PaxProtocolError('MALFORMED_PAYLOAD', `${fieldName} must be a non-empty string.`);
  }
  if (value.includes('\n') || value.includes('\r')) {
    throw new PaxProtocolError('MALFORMED_PAYLOAD', `${fieldName} must not contain CR or LF.`);
  }
  if (maxLen !== null && value.length > maxLen) {
    throw new PaxProtocolError(
      'MALFORMED_PAYLOAD',
      `${fieldName} exceeds maximum length of ${maxLen}.`
    );
  }
  return value;
}

export function validateDeviceId(deviceId) {
  if (typeof deviceId !== 'string' || !DEVICE_ID_RE.test(deviceId)) {
    throw new PaxProtocolError(
      'MALFORMED_PAYLOAD',
      'device_id must be 4-64 ASCII characters matching [A-Za-z0-9._-].'
    );
  }
  return deviceId;
}

export function validateNonce(nonce) {
  if (typeof nonce !== 'string' || !NONCE_RE.test(nonce)) {
    throw new PaxProtocolError(
      'MALFORMED_PAYLOAD',
      'nonce must be 16-64 ASCII characters matching [A-Za-z0-9._-].'
    );
  }
  return nonce;
}

export function normalizePathAndQuery(pathname, search = '') {
  let normalizedPath = pathname || '/';
  if (!normalizedPath.startsWith('/')) {
    normalizedPath = `/${normalizedPath}`;
  }
  const rawQuery = search ? String(search).replace(/^\?/, '') : '';
  return rawQuery ? `${normalizedPath}?${rawQuery}` : normalizedPath;
}

export function extractPathAndQueryFromUrl(rawUrl) {
  const parsed = new URL(rawUrl);
  return normalizePathAndQuery(parsed.pathname, parsed.search);
}

/**
 * Generate a new Ed25519 device identity using WebCrypto.
 * Returns { deviceId, deviceName, publicKeyB64Url, privateKeyPkcs8B64Url, privateKey }.
 */
export async function generateDeviceIdentity({ deviceName = 'Chrome Side Panel' } = {}) {
  const keyPair = await globalThis.crypto.subtle.generateKey(
    { name: 'Ed25519' },
    true,
    ['sign', 'verify']
  );
  const rawPub = new Uint8Array(await globalThis.crypto.subtle.exportKey('raw', keyPair.publicKey));
  const pkcs8Priv = new Uint8Array(
    await globalThis.crypto.subtle.exportKey('pkcs8', keyPair.privateKey)
  );
  const publicKeyB64Url = b64urlEncode(rawPub);
  const privateKeyPkcs8B64Url = b64urlEncode(pkcs8Priv);
  const deviceId = await deriveDeviceId(rawPub);
  return {
    deviceId,
    deviceName: String(deviceName || 'Chrome Side Panel').slice(0, 64),
    publicKeyB64Url,
    privateKeyPkcs8B64Url,
    privateKey: keyPair.privateKey,
  };
}

/**
 * Re-import a persisted Ed25519 private key from PKCS8 base64url.
 */
export async function importPrivateKeyPkcs8(pkcs8B64Url) {
  const bytes = b64urlDecode(pkcs8B64Url);
  return globalThis.crypto.subtle.importKey(
    'pkcs8',
    bytes,
    { name: 'Ed25519' },
    false,
    ['sign']
  );
}

/**
 * Import a raw 32-byte Ed25519 public key for signature verification.
 */
export async function importPublicKeyRaw(pubkeyBytes) {
  if (!(pubkeyBytes instanceof Uint8Array) || pubkeyBytes.length !== 32) {
    throw new PaxProtocolError('MALFORMED_PAYLOAD', 'Ed25519 public key must be 32 bytes.');
  }
  return globalThis.crypto.subtle.importKey(
    'raw',
    pubkeyBytes,
    { name: 'Ed25519' },
    false,
    ['verify']
  );
}

/**
 * Load or create the extension's persistent Ed25519 device identity in storage
 * (with automatic Chrome Sync fallback & mirroring).
 */
export async function getOrCreateDeviceIdentity(
  storage = undefined,
  { syncStorage = undefined, deviceName = 'Chrome Side Panel' } = {}
) {
  const customLocalProvided = storage !== undefined;
  const local = customLocalProvided ? storage : globalThis.chrome?.storage?.local || null;
  const sync =
    syncStorage !== undefined
      ? syncStorage
      : customLocalProvided
        ? null
        : globalThis.chrome?.storage?.sync || null;

  if (local && typeof local.get === 'function') {
    const { value: saved } = await readCredentialKey(DEVICE_IDENTITY_STORAGE_KEY, {
      local,
      sync,
    });
    if (
      saved &&
      typeof saved.deviceId === 'string' &&
      typeof saved.publicKeyB64Url === 'string' &&
      typeof saved.privateKeyPkcs8B64Url === 'string'
    ) {
      const privateKey = await importPrivateKeyPkcs8(saved.privateKeyPkcs8B64Url);
      return {
        deviceId: saved.deviceId,
        deviceName: saved.deviceName || deviceName,
        publicKeyB64Url: saved.publicKeyB64Url,
        privateKeyPkcs8B64Url: saved.privateKeyPkcs8B64Url,
        privateKey,
      };
    }
  }

  const created = await generateDeviceIdentity({ deviceName });
  if (local && typeof local.set === 'function') {
    // Store newly generated identity locally first; mirror to Chrome Sync once paired
    // so an async post-install sync pull never gets overwritten by an unused keypair.
    await local.set({
      [DEVICE_IDENTITY_STORAGE_KEY]: {
        deviceId: created.deviceId,
        deviceName: created.deviceName,
        publicKeyB64Url: created.publicKeyB64Url,
        privateKeyPkcs8B64Url: created.privateKeyPkcs8B64Url,
      },
    });
  }
  return created;
}

/**
 * Persist an active Ed25519 device identity to both `storage.local` and `storage.sync`
 * (called after successful pairing so the trusted identity survives extension updates).
 */
export async function syncDeviceIdentity(
  identity,
  { local = globalThis.chrome?.storage?.local || null, sync = globalThis.chrome?.storage?.sync || null } = {}
) {
  if (
    !identity ||
    typeof identity.deviceId !== 'string' ||
    typeof identity.publicKeyB64Url !== 'string' ||
    typeof identity.privateKeyPkcs8B64Url !== 'string'
  ) {
    return { ok: false, synced: false };
  }
  return writeCredentialKey(
    DEVICE_IDENTITY_STORAGE_KEY,
    {
      deviceId: identity.deviceId,
      deviceName: identity.deviceName || 'Chrome Side Panel',
      publicKeyB64Url: identity.publicKeyB64Url,
      privateKeyPkcs8B64Url: identity.privateKeyPkcs8B64Url,
    },
    { local, sync, forceSync: true }
  );
}

export async function ed25519Sign(privateKey, message) {
  const bytes = typeof message === 'string' ? textEncoder.encode(message) : message;
  const sigBuf = await globalThis.crypto.subtle.sign({ name: 'Ed25519' }, privateKey, bytes);
  return b64urlEncode(new Uint8Array(sigBuf));
}

export async function ed25519Verify(pubkeyBytes, message, signatureB64Url) {
  if (!(pubkeyBytes instanceof Uint8Array) || pubkeyBytes.length !== 32) {
    return false;
  }
  let sigBytes;
  try {
    sigBytes = b64urlDecode(signatureB64Url);
  } catch {
    return false;
  }
  if (sigBytes.length !== 64) {
    return false;
  }
  try {
    const pubKey = await importPublicKeyRaw(pubkeyBytes);
    const bytes = typeof message === 'string' ? textEncoder.encode(message) : message;
    return await globalThis.crypto.subtle.verify({ name: 'Ed25519' }, pubKey, sigBytes, bytes);
  } catch {
    return false;
  }
}

export function canonicalPairRequest({ deviceId, deviceName, pubkey, token, timestamp, nonce }) {
  validateDeviceId(deviceId);
  validateSingleLine(deviceName, 'device_name', 64);
  validateSingleLine(pubkey, 'pubkey', 64);
  validateSingleLine(token, 'token', 128);
  validateNonce(nonce);
  if (!Number.isInteger(timestamp)) {
    throw new PaxProtocolError('MALFORMED_PAYLOAD', 'timestamp must be an integer.');
  }
  return [
    DOMAIN_PAIR_REQUEST,
    deviceId,
    deviceName,
    pubkey,
    token,
    String(timestamp),
    nonce,
  ].join('\n');
}

export function canonicalPairResponse({
  bridgeId,
  deviceId,
  pairedAt,
  bridgeName,
  bridgeVersion,
  runtimes,
}) {
  validateSingleLine(bridgeId, 'bridge_id', 64);
  validateDeviceId(deviceId);
  validateSingleLine(bridgeName, 'bridge_name', 64);
  validateSingleLine(bridgeVersion, 'bridge_version', 64);
  if (!Number.isInteger(pairedAt)) {
    throw new PaxProtocolError('MALFORMED_PAYLOAD', 'paired_at must be an integer.');
  }
  if (!Array.isArray(runtimes)) {
    throw new PaxProtocolError('MALFORMED_PAYLOAD', 'runtimes must be an array.');
  }
  const cleaned = runtimes.map((rt) => {
    validateSingleLine(rt, 'runtime', 32);
    if (rt.includes(',')) {
      throw new PaxProtocolError('MALFORMED_PAYLOAD', 'runtime names must not contain commas.');
    }
    return rt;
  });
  cleaned.sort();
  return [
    DOMAIN_PAIR_RESPONSE,
    bridgeId,
    deviceId,
    String(pairedAt),
    bridgeName,
    bridgeVersion,
    cleaned.join(','),
  ].join('\n');
}

export function canonicalHttpRequest({
  method,
  pathAndQuery,
  deviceId,
  timestamp,
  nonce,
  bodySha256,
}) {
  const upperMethod = validateSingleLine(method, 'method', 16).toUpperCase();
  validateSingleLine(pathAndQuery, 'path_and_query', 4096);
  validateDeviceId(deviceId);
  const tsStr = validateSingleLine(String(timestamp), 'timestamp', 32);
  validateNonce(nonce);
  validateSingleLine(bodySha256, 'body_sha256', 64);
  return [
    DOMAIN_HTTP_REQUEST,
    upperMethod,
    pathAndQuery,
    deviceId,
    tsStr,
    nonce,
    bodySha256.toLowerCase(),
  ].join('\n');
}

/**
 * Decode and validate a `pax://pair?d=...` URI or raw compact JSON pairing payload.
 */
export async function decodePairingUri(raw) {
  if (typeof raw !== 'string' || !raw.trim()) {
    throw new PaxProtocolError('MALFORMED_PAYLOAD', 'Pairing payload is empty.');
  }
  const text = raw.trim();
  let jsonStr;

  if (text.startsWith('{')) {
    jsonStr = text;
  } else {
    // Strip embedded newlines/indentation introduced by terminal line-wrapping on copy/paste
    const compactUri = text.replace(/\s+/g, '');
    let parsed;
    try {
      parsed = new URL(compactUri);
    } catch {
      throw new PaxProtocolError('MALFORMED_PAYLOAD', 'Invalid pairing URI.');
    }
    if (parsed.protocol !== 'pax:' || parsed.hostname !== 'pair') {
      throw new PaxProtocolError('MALFORMED_PAYLOAD', 'Invalid pairing URI scheme or host.');
    }
    const dValues = parsed.searchParams.getAll('d').filter(Boolean);
    if (dValues.length !== 1) {
      throw new PaxProtocolError('MALFORMED_PAYLOAD', "Pairing URI missing 'd' parameter.");
    }
    const rawBytes = b64urlDecode(dValues[0]);
    try {
      jsonStr = textDecoder.decode(rawBytes);
    } catch (err) {
      throw new PaxProtocolError('MALFORMED_PAYLOAD', `Invalid UTF-8 in pairing payload: ${err.message}`);
    }
  }

  let obj;
  try {
    obj = JSON.parse(jsonStr);
  } catch (err) {
    throw new PaxProtocolError('MALFORMED_PAYLOAD', `Invalid JSON in pairing payload: ${err.message}`);
  }

  if (!obj || typeof obj !== 'object' || Array.isArray(obj)) {
    throw new PaxProtocolError('MALFORMED_PAYLOAD', 'Pairing payload must be a JSON object.');
  }

  if (!Number.isInteger(obj.v)) {
    throw new PaxProtocolError('MALFORMED_PAYLOAD', "Pairing payload 'v' must be an integer.");
  }
  if (obj.v !== PROTOCOL_VERSION) {
    throw new PaxProtocolError(
      'UNSUPPORTED_VERSION',
      `Unsupported pairing protocol version: ${obj.v}.`
    );
  }

  const bridgeId = validateSingleLine(obj.bridge_id, 'bridge_id', 64);
  const name = validateSingleLine(obj.name, 'name', 64);
  const url = validateSingleLine(obj.url, 'url', 512);
  const pubkey = validateSingleLine(obj.pubkey, 'pubkey', 64);
  const token = validateSingleLine(obj.token, 'token', 128);
  const exp = obj.exp;
  if (!Number.isInteger(exp) || exp <= 0) {
    throw new PaxProtocolError('MALFORMED_PAYLOAD', "Pairing payload 'exp' must be a positive integer.");
  }

  let parsedUrl;
  try {
    parsedUrl = new URL(url);
  } catch {
    throw new PaxProtocolError(
      'MALFORMED_PAYLOAD',
      'Pairing URL must be an http:// or https:// URL with a host.'
    );
  }
  if (
    (parsedUrl.protocol !== 'http:' && parsedUrl.protocol !== 'https:') ||
    !parsedUrl.host
  ) {
    throw new PaxProtocolError(
      'MALFORMED_PAYLOAD',
      'Pairing URL must be an http:// or https:// URL with a host.'
    );
  }
  if (parsedUrl.search || parsedUrl.hash) {
    throw new PaxProtocolError(
      'MALFORMED_PAYLOAD',
      'Pairing URL must not contain query or fragment.'
    );
  }
  if (url.endsWith('/')) {
    throw new PaxProtocolError(
      'MALFORMED_PAYLOAD',
      'Pairing URL must not end with a trailing slash.'
    );
  }

  const pubkeyBytes = b64urlDecode(pubkey);
  if (pubkeyBytes.length !== 32) {
    throw new PaxProtocolError('MALFORMED_PAYLOAD', 'Bridge public key must decode to 32 bytes.');
  }
  const expectedBridgeId = await deriveBridgeId(pubkeyBytes);
  if (bridgeId !== expectedBridgeId) {
    throw new PaxProtocolError(
      'BRIDGE_IDENTITY_MISMATCH',
      `bridge_id '${bridgeId}' does not match derived pubkey fingerprint '${expectedBridgeId}'.`
    );
  }

  const bootstrap =
    obj.bootstrap !== undefined && obj.bootstrap !== null ? obj.bootstrap : null;
  if (bootstrap !== null && (typeof bootstrap !== 'object' || Array.isArray(bootstrap))) {
    throw new PaxProtocolError('MALFORMED_PAYLOAD', "Optional 'bootstrap' field must be a JSON object.");
  }

  return {
    v: obj.v,
    bridgeId,
    name,
    url,
    pubkey,
    token,
    exp,
    bootstrap,
  };
}

/**
 * Parse and pre-flight validate a pairing URI/JSON including expiration check.
 */
export async function parseAndValidatePairingPayload(
  raw,
  { nowSec = Math.floor(Date.now() / 1000) } = {}
) {
  const payload = await decodePairingUri(raw);
  if (payload.exp <= nowSec) {
    throw new PaxProtocolError(
      'PAIRING_TOKEN_EXPIRED',
      'Pairing code has expired. Generate a fresh pairing code with `pax-bridge pair`.'
    );
  }
  return payload;
}

/**
 * Create an HTTP request signer function compatible with `McpSseClient` and `syncContextTurns`.
 */
export function createPaxRequestSigner(
  identity,
  {
    clockEpochSeconds = () => Math.floor(Date.now() / 1000),
    nonceGenerator = generateNonce,
  } = {}
) {
  if (!identity?.deviceId || !identity?.privateKey) {
    throw new Error('Valid Ed25519 device identity is required to sign requests.');
  }
  return async function signRequest({ method, url, body = '' }) {
    const timestamp = clockEpochSeconds();
    const nonce = nonceGenerator();
    const pathAndQuery = extractPathAndQueryFromUrl(url);
    const bodyHash = await bodySha256Hex(body);
    const canonical = canonicalHttpRequest({
      method,
      pathAndQuery,
      deviceId: identity.deviceId,
      timestamp,
      nonce,
      bodySha256: bodyHash,
    });
    const signature = await ed25519Sign(identity.privateKey, canonical);
    return {
      [HEADER_DEVICE_ID]: identity.deviceId,
      [HEADER_TIMESTAMP]: String(timestamp),
      [HEADER_NONCE]: nonce,
      [HEADER_SIGNATURE]: signature,
    };
  };
}

/**
 * Complete mutual Ed25519 pairing against `POST {url}/pair/complete` and verify
 * the bridge's confirmation signature against the pairing payload's public key.
 */
export async function completeBridgePairing({
  rawPayload,
  identity,
  fetchImpl = null,
  clockEpochSeconds = () => Math.floor(Date.now() / 1000),
  nonceGenerator = generateNonce,
} = {}) {
  const nowSec = clockEpochSeconds();
  const payload = await parseAndValidatePairingPayload(rawPayload, { nowSec });
  const nonce = nonceGenerator();

  const canonicalReq = canonicalPairRequest({
    deviceId: identity.deviceId,
    deviceName: identity.deviceName,
    pubkey: identity.publicKeyB64Url,
    token: payload.token,
    timestamp: nowSec,
    nonce,
  });
  const signature = await ed25519Sign(identity.privateKey, canonicalReq);

  const reqBody = JSON.stringify({
    v: PROTOCOL_VERSION,
    device_id: identity.deviceId,
    device_name: identity.deviceName,
    pubkey: identity.publicKeyB64Url,
    token: payload.token,
    timestamp: nowSec,
    nonce,
    client_type: DEFAULT_CLIENT_TYPE,
    signature,
  });

  const res = await invokeFetch(fetchImpl, `${payload.url}/pair/complete`, {
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    body: reqBody,
  });

  const responseText = await res.text().catch(() => '');
  if (!res.ok) {
    let errCode = 'PAIRING_FAILED';
    let errMsg = `Bridge pairing failed (HTTP ${res.status})`;
    try {
      const parsedErr = JSON.parse(responseText);
      if (parsedErr?.error?.code) errCode = parsedErr.error.code;
      if (parsedErr?.error?.message) errMsg = parsedErr.error.message;
    } catch {
      if (responseText) errMsg = `${errMsg}: ${responseText.slice(0, 200)}`;
    }
    throw new PaxProtocolError(errCode, errMsg);
  }

  let conf;
  try {
    conf = JSON.parse(responseText);
  } catch (err) {
    throw new PaxProtocolError(
      'MALFORMED_PAYLOAD',
      `Invalid JSON in pairing confirmation response: ${err.message}`
    );
  }

  if (!Number.isInteger(conf.v)) {
    throw new PaxProtocolError('MALFORMED_PAYLOAD', "Pairing response 'v' must be an integer.");
  }
  if (conf.v !== PROTOCOL_VERSION) {
    throw new PaxProtocolError(
      'UNSUPPORTED_VERSION',
      `Unsupported pairing response version: ${conf.v}.`
    );
  }
  if (!Number.isInteger(conf.paired_at)) {
    throw new PaxProtocolError('MALFORMED_PAYLOAD', "Pairing response 'paired_at' must be an integer.");
  }
  if (!Array.isArray(conf.runtimes)) {
    throw new PaxProtocolError('MALFORMED_PAYLOAD', "Pairing response missing 'runtimes' array.");
  }
  if (conf.bridge_id !== payload.bridgeId || conf.device_id !== identity.deviceId) {
    throw new PaxProtocolError(
      'BRIDGE_IDENTITY_MISMATCH',
      `Bridge confirmation identity mismatch (expected bridge=${payload.bridgeId}, device=${identity.deviceId}).`
    );
  }

  const canonicalRes = canonicalPairResponse({
    bridgeId: conf.bridge_id,
    deviceId: conf.device_id,
    pairedAt: conf.paired_at,
    bridgeName: conf.bridge_name || '',
    bridgeVersion: conf.bridge_version || '',
    runtimes: conf.runtimes,
  });
  const qrPubkeyBytes = b64urlDecode(payload.pubkey);
  const validSig = await ed25519Verify(qrPubkeyBytes, canonicalRes, conf.signature || '');
  if (!validSig) {
    throw new PaxProtocolError(
      'BRIDGE_IDENTITY_MISMATCH',
      'Bridge confirmation Ed25519 signature did not match pairing public key.'
    );
  }

  const bridgeEntry = {
    id: conf.bridge_id,
    bridgeId: conf.bridge_id,
    name: (conf.bridge_name || payload.name || conf.bridge_id).trim(),
    httpUrl: payload.url,
    authMode: 'ed25519',
    token: '',
    bridgePubkey: payload.pubkey,
    enabled: true,
    isLocalPrimary: false,
    isPrimaryMemory: false,
    lastSeenBridgeName: (conf.bridge_name || payload.name || '').trim(),
    pairedAt: conf.paired_at,
  };

  const bootstrapGeminiApiKey =
    typeof payload.bootstrap?.gemini_api_key === 'string' && payload.bootstrap.gemini_api_key.trim()
      ? payload.bootstrap.gemini_api_key.trim()
      : null;

  return {
    bridgeEntry,
    confirmation: {
      bridgeId: conf.bridge_id,
      deviceId: conf.device_id,
      pairedAt: conf.paired_at,
      bridgeName: conf.bridge_name,
      bridgeVersion: conf.bridge_version,
      runtimes: conf.runtimes,
    },
    bootstrapGeminiApiKey,
  };
}
