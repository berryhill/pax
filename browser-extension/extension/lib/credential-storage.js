/**
 * Resilient credential persistence layer for the Pax Chrome MV3 extension.
 *
 * Mirrors compact credential & configuration stores from `chrome.storage.local`
 * to `chrome.storage.sync` (with automatic chunking below Chrome's 8 KB per-item
 * quota), auto-recovers from `storage.sync` when local storage is wiped on
 * reinstall/update, prevents blank startup defaults from clobbering valid synced
 * credentials, and supports 1-click JSON backup export & restore.
 */

export const BRIDGE_SETTINGS_STORAGE_KEY = 'paxBridgeSettings';
export const PAIRED_BRIDGES_STORAGE_KEY = 'paxPairedBridges';
export const CHAT_SETTINGS_STORAGE_KEY = 'paxSidePanelSettings';
export const DEVICE_IDENTITY_STORAGE_KEY = 'paxDeviceIdentity';
export const CREDENTIAL_SYNC_ENABLED_KEY = 'paxCredentialSyncEnabled';

export const CREDENTIAL_STORAGE_KEYS = Object.freeze([
  BRIDGE_SETTINGS_STORAGE_KEY,
  PAIRED_BRIDGES_STORAGE_KEY,
  CHAT_SETTINGS_STORAGE_KEY,
  DEVICE_IDENTITY_STORAGE_KEY,
]);

export const BACKUP_FORMAT = 'pax-extension-backup';
export const BACKUP_SCHEMA_VERSION = 1;

// Stay comfortably under Chrome's 8192-byte QUOTA_BYTES_PER_ITEM limit
export const SYNC_ITEM_BYTE_LIMIT = 6800;
export const MAX_SYNC_CHUNKS = 12;

const DEFAULT_LOCAL_WS_URL = 'ws://127.0.0.1:8765/ws/extension';
const DEFAULT_LOCAL_HTTP_URL = 'http://127.0.0.1:8765';

const textEncoder = new TextEncoder();

function getDefaultLocalStorage() {
  return globalThis.chrome?.storage?.local || null;
}

function getDefaultSyncStorage() {
  return globalThis.chrome?.storage?.sync || null;
}

function utf8ByteLength(str) {
  return textEncoder.encode(String(str || '')).byteLength;
}

function chunkMetaKey(key) {
  return `${key}__syncMeta`;
}

function chunkPartKey(key, index) {
  return `${key}__syncChunk_${index}`;
}

/**
 * Determine whether `paxBridgeSettings` contains user-configured credentials or URL.
 */
export function hasMeaningfulBridgeSettings(val) {
  if (!val || typeof val !== 'object') return false;
  if (String(val.token || '').trim()) return true;
  if (String(val.httpUrl || '').trim()) return true;
  const wsUrl = String(val.bridgeUrl || '').trim();
  if (wsUrl && wsUrl !== DEFAULT_LOCAL_WS_URL) return true;
  return false;
}

/**
 * Determine whether `paxPairedBridges` contains at least one authenticated or non-stub bridge.
 */
export function hasMeaningfulPairedBridges(val) {
  if (!Array.isArray(val) || val.length === 0) return false;
  return val.some((b) => {
    if (!b || typeof b !== 'object') return false;
    if (b.authMode === 'ed25519' && String(b.bridgePubkey || '').trim()) return true;
    if (String(b.token || '').trim()) return true;
    if (!b.isLocalPrimary && String(b.httpUrl || '').trim()) return true;
    const url = String(b.httpUrl || '').trim().replace(/\/+$/, '');
    if (url && url !== DEFAULT_LOCAL_HTTP_URL) return true;
    return false;
  });
}

/**
 * Determine whether `paxSidePanelSettings` contains a configured Gemini API key or platform URL.
 */
export function hasMeaningfulChatSettings(val) {
  if (!val || typeof val !== 'object') return false;
  return Boolean(
    String(val.geminiApiKey || '').trim() || String(val.platformBaseUrl || '').trim()
  );
}

/**
 * Determine whether `paxDeviceIdentity` contains a complete persisted Ed25519 keypair.
 */
export function hasMeaningfulDeviceIdentity(val) {
  if (!val || typeof val !== 'object') return false;
  return Boolean(
    typeof val.deviceId === 'string' &&
      val.deviceId.trim() &&
      typeof val.publicKeyB64Url === 'string' &&
      val.publicKeyB64Url.trim() &&
      typeof val.privateKeyPkcs8B64Url === 'string' &&
      val.privateKeyPkcs8B64Url.trim()
  );
}

const DEFAULT_PREDICATES = Object.freeze({
  [BRIDGE_SETTINGS_STORAGE_KEY]: hasMeaningfulBridgeSettings,
  [PAIRED_BRIDGES_STORAGE_KEY]: hasMeaningfulPairedBridges,
  [CHAT_SETTINGS_STORAGE_KEY]: hasMeaningfulChatSettings,
  [DEVICE_IDENTITY_STORAGE_KEY]: hasMeaningfulDeviceIdentity,
});

function getPredicateForKey(key, customPredicate) {
  if (typeof customPredicate === 'function') return customPredicate;
  if (DEFAULT_PREDICATES[key]) return DEFAULT_PREDICATES[key];
  return (val) => val !== undefined && val !== null;
}

/**
 * Split a string into UTF-8 byte-bounded chunks without splitting surrogate pairs.
 */
function splitStringByUtf8Bytes(str, maxBytes) {
  const chunks = [];
  let current = '';
  let currentBytes = 0;

  for (const ch of str) {
    const chBytes = utf8ByteLength(ch);
    if (current && currentBytes + chBytes > maxBytes) {
      chunks.push(current);
      current = ch;
      currentBytes = chBytes;
    } else {
      current += ch;
      currentBytes += chBytes;
    }
  }
  if (current) {
    chunks.push(current);
  }
  return chunks;
}

/**
 * Read a direct or chunked key from `chrome.storage.sync`.
 */
export async function readSyncValue(syncStorage, key) {
  if (!syncStorage || typeof syncStorage.get !== 'function') return undefined;
  try {
    const metaKey = chunkMetaKey(key);
    const stored = await syncStorage.get([key, metaKey]);
    const meta = stored?.[metaKey];
    if (
      meta &&
      meta.chunked === true &&
      Number.isInteger(meta.count) &&
      meta.count > 0 &&
      meta.count <= MAX_SYNC_CHUNKS
    ) {
      const partKeys = [];
      for (let i = 0; i < meta.count; i += 1) {
        partKeys.push(chunkPartKey(key, i));
      }
      const partsObj = await syncStorage.get(partKeys);
      let joined = '';
      for (const pk of partKeys) {
        if (typeof partsObj?.[pk] !== 'string') {
          return undefined;
        }
        joined += partsObj[pk];
      }
      return JSON.parse(joined);
    }
    return stored?.[key];
  } catch {
    return undefined;
  }
}

/**
 * Remove a key (and any chunked parts) from `chrome.storage.sync`.
 */
export async function removeSyncValue(syncStorage, key) {
  if (!syncStorage || typeof syncStorage.remove !== 'function') return false;
  try {
    const metaKey = chunkMetaKey(key);
    const keysToRemove = [key, metaKey];
    let chunkCount = 0;
    if (typeof syncStorage.get === 'function') {
      const stored = await syncStorage.get(metaKey);
      const meta = stored?.[metaKey];
      if (meta && Number.isInteger(meta.count) && meta.count > 0) {
        chunkCount = Math.min(meta.count, MAX_SYNC_CHUNKS);
      }
    }
    for (let i = 0; i < chunkCount; i += 1) {
      keysToRemove.push(chunkPartKey(key, i));
    }
    await syncStorage.remove(keysToRemove);
    return true;
  } catch {
    return false;
  }
}

/**
 * Write a value to `chrome.storage.sync`, automatically chunking if serialized size
 * exceeds `itemByteLimit`.
 */
export async function writeSyncValue(
  syncStorage,
  key,
  value,
  { itemByteLimit = SYNC_ITEM_BYTE_LIMIT } = {}
) {
  if (!syncStorage || typeof syncStorage.set !== 'function') {
    return { synced: false, error: 'storage.sync unavailable' };
  }

  try {
    const metaKey = chunkMetaKey(key);
    const serialized = JSON.stringify(value);
    const directBytes = utf8ByteLength(key) + utf8ByteLength(serialized) + 16;

    // Inspect any previous chunk metadata so stale trailing chunks are removed cleanly
    let prevChunkCount = 0;
    if (typeof syncStorage.get === 'function') {
      const prev = await syncStorage.get(metaKey);
      if (prev?.[metaKey]?.chunked && Number.isInteger(prev[metaKey].count)) {
        prevChunkCount = Math.min(prev[metaKey].count, MAX_SYNC_CHUNKS);
      }
    }

    if (directBytes <= itemByteLimit) {
      await syncStorage.set({ [key]: value });
      if (prevChunkCount > 0 && typeof syncStorage.remove === 'function') {
        const stale = [metaKey];
        for (let i = 0; i < prevChunkCount; i += 1) {
          stale.push(chunkPartKey(key, i));
        }
        await syncStorage.remove(stale);
      }
      return { synced: true, chunked: false };
    }

    const chunkBudget = Math.max(256, itemByteLimit - utf8ByteLength(chunkPartKey(key, 99)) - 64);
    const chunks = splitStringByUtf8Bytes(serialized, chunkBudget);
    if (chunks.length > MAX_SYNC_CHUNKS) {
      return {
        synced: false,
        error: `Payload for ${key} exceeds sync chunk limit (${chunks.length} > ${MAX_SYNC_CHUNKS})`,
      };
    }

    const payload = {
      [metaKey]: { chunked: true, count: chunks.length, updatedAt: Date.now() },
    };
    chunks.forEach((chunk, i) => {
      payload[chunkPartKey(key, i)] = chunk;
    });
    await syncStorage.set(payload);

    if (typeof syncStorage.remove === 'function') {
      const stale = [key];
      for (let i = chunks.length; i < prevChunkCount; i += 1) {
        stale.push(chunkPartKey(key, i));
      }
      await syncStorage.remove(stale);
    }

    return { synced: true, chunked: true, chunks: chunks.length };
  } catch (err) {
    return { synced: false, error: err?.message || String(err) };
  }
}

/**
 * Return whether Chrome Sync credential mirroring is enabled (defaults to true).
 */
export async function isCredentialSyncEnabled({
  local = getDefaultLocalStorage(),
  sync = getDefaultSyncStorage(),
} = {}) {
  try {
    if (local && typeof local.get === 'function') {
      const res = await local.get(CREDENTIAL_SYNC_ENABLED_KEY);
      if (typeof res?.[CREDENTIAL_SYNC_ENABLED_KEY] === 'boolean') {
        return res[CREDENTIAL_SYNC_ENABLED_KEY];
      }
    }
    if (sync && typeof sync.get === 'function') {
      const res = await sync.get(CREDENTIAL_SYNC_ENABLED_KEY);
      if (typeof res?.[CREDENTIAL_SYNC_ENABLED_KEY] === 'boolean') {
        const syncedPref = res[CREDENTIAL_SYNC_ENABLED_KEY];
        if (local && typeof local.set === 'function') {
          await local.set({ [CREDENTIAL_SYNC_ENABLED_KEY]: syncedPref }).catch(() => {});
        }
        return syncedPref;
      }
    }
  } catch {
    // Default to enabled
  }
  return true;
}

/**
 * Toggle Chrome Sync credential mirroring.
 * - Enabling immediately backfills all meaningful local credentials to `storage.sync`.
 * - Disabling removes all mirrored credential keys from `storage.sync` while keeping `storage.local` intact.
 */
export async function setCredentialSyncEnabled(
  enabled,
  { local = getDefaultLocalStorage(), sync = getDefaultSyncStorage() } = {}
) {
  const flag = Boolean(enabled);
  if (local && typeof local.set === 'function') {
    await local.set({ [CREDENTIAL_SYNC_ENABLED_KEY]: flag });
  }
  if (sync && typeof sync.set === 'function') {
    await sync.set({ [CREDENTIAL_SYNC_ENABLED_KEY]: flag }).catch(() => {});
  }

  if (flag) {
    const syncedKeys = [];
    if (local && typeof local.get === 'function' && sync) {
      const allLocal = await local.get(CREDENTIAL_STORAGE_KEYS);
      for (const key of CREDENTIAL_STORAGE_KEYS) {
        const val = allLocal?.[key];
        const pred = getPredicateForKey(key);
        if (pred(val)) {
          const res = await writeSyncValue(sync, key, val);
          if (res.synced) syncedKeys.push(key);
        }
      }
    }
    return { enabled: true, syncedKeys };
  }

  if (sync) {
    for (const key of CREDENTIAL_STORAGE_KEYS) {
      await removeSyncValue(sync, key);
    }
  }
  return { enabled: false, syncedKeys: [] };
}

/**
 * Read a credential key from `storage.local` with automatic read-through recovery
 * from `storage.sync` when local is empty or holds only an unconfigured stub.
 */
export async function readCredentialKey(
  key,
  {
    local = getDefaultLocalStorage(),
    sync = getDefaultSyncStorage(),
    hasMeaningfulData = null,
    itemByteLimit = SYNC_ITEM_BYTE_LIMIT,
  } = {}
) {
  const predicate = getPredicateForKey(key, hasMeaningfulData);
  let localVal;
  if (local && typeof local.get === 'function') {
    try {
      const stored = await local.get(key);
      localVal = stored?.[key];
    } catch {
      localVal = undefined;
    }
  }

  const syncEnabled = await isCredentialSyncEnabled({ local, sync });
  const localMeaningful = predicate(localVal);

  if (localMeaningful) {
    // One-time best-effort backfill into storage.sync for existing users upgrading
    if (syncEnabled && sync) {
      const existingSync = await readSyncValue(sync, key);
      if (!predicate(existingSync)) {
        await writeSyncValue(sync, key, localVal, { itemByteLimit });
      }
    }
    return { value: localVal, source: 'local', restored: false };
  }

  if (syncEnabled && sync) {
    const syncVal = await readSyncValue(sync, key);
    if (predicate(syncVal) || (localVal === undefined && syncVal !== undefined)) {
      if (local && typeof local.set === 'function') {
        await local.set({ [key]: syncVal }).catch(() => {});
      }
      return { value: syncVal, source: 'sync', restored: true };
    }
  }

  if (localVal !== undefined) {
    return { value: localVal, source: 'local', restored: false };
  }
  return { value: undefined, source: 'none', restored: false };
}

/**
 * Write a credential key to `storage.local` and mirror to `storage.sync` when enabled.
 * By default (`forceSync = false`), refuses to clobber meaningful credentials already
 * in `storage.sync` with a blank/unconfigured stub.
 */
export async function writeCredentialKey(
  key,
  value,
  {
    local = getDefaultLocalStorage(),
    sync = getDefaultSyncStorage(),
    hasMeaningfulData = null,
    forceSync = false,
    itemByteLimit = SYNC_ITEM_BYTE_LIMIT,
  } = {}
) {
  if (local && typeof local.set === 'function') {
    await local.set({ [key]: value });
  }

  const syncEnabled = await isCredentialSyncEnabled({ local, sync });
  if (!syncEnabled || !sync) {
    return { ok: true, synced: false };
  }

  const predicate = getPredicateForKey(key, hasMeaningfulData);
  if (!forceSync && !predicate(value)) {
    const existingSync = await readSyncValue(sync, key);
    if (predicate(existingSync)) {
      return { ok: true, synced: false, preservedSync: true };
    }
  }

  const res = await writeSyncValue(sync, key, value, { itemByteLimit });
  return { ok: true, ...res };
}

/**
 * Inspect whether a `chrome.storage.onChanged` event in `sync` carries a credential update
 * that should hydrate the extension.
 */
export function detectChangedCredentialKeysFromSync(changes = {}) {
  const affected = new Set();
  for (const rawKey of Object.keys(changes || {})) {
    for (const baseKey of CREDENTIAL_STORAGE_KEYS) {
      if (
        rawKey === baseKey ||
        rawKey === chunkMetaKey(baseKey) ||
        rawKey.startsWith(`${baseKey}__syncChunk_`)
      ) {
        affected.add(baseKey);
      }
    }
  }
  return Array.from(affected);
}

/**
 * Summarize current synced credential status for display in Settings.
 */
export async function getCredentialSyncSummary({
  local = getDefaultLocalStorage(),
  sync = getDefaultSyncStorage(),
} = {}) {
  const enabled = await isCredentialSyncEnabled({ local, sync });
  const syncedKeys = [];
  if (enabled && sync) {
    for (const key of CREDENTIAL_STORAGE_KEYS) {
      const val = await readSyncValue(sync, key);
      if (getPredicateForKey(key)(val)) {
        syncedKeys.push(key);
      }
    }
  }
  return {
    enabled,
    syncAvailable: Boolean(sync && typeof sync.get === 'function'),
    syncedKeys,
  };
}

/**
 * Export all extension credentials & bridge configs as a versioned backup object.
 */
export async function buildCredentialBackup({
  local = getDefaultLocalStorage(),
  sync = getDefaultSyncStorage(),
  extensionVersion = '',
} = {}) {
  const credentials = {};
  for (const key of CREDENTIAL_STORAGE_KEYS) {
    const { value } = await readCredentialKey(key, { local, sync });
    if (value !== undefined) {
      credentials[key] = value;
    }
  }

  return {
    format: BACKUP_FORMAT,
    schemaVersion: BACKUP_SCHEMA_VERSION,
    exportedAt: new Date().toISOString(),
    ...(extensionVersion ? { extensionVersion: String(extensionVersion) } : {}),
    credentials,
  };
}

/**
 * Parse and validate a versioned Pax extension credential backup JSON string or object.
 */
export function parseCredentialBackup(raw) {
  let obj = raw;
  if (typeof raw === 'string') {
    const trimmed = raw.trim();
    if (!trimmed) {
      throw new Error('Backup file is empty.');
    }
    try {
      obj = JSON.parse(trimmed);
    } catch (err) {
      throw new Error(`Invalid backup JSON: ${err?.message || String(err)}`);
    }
  }

  if (!obj || typeof obj !== 'object' || Array.isArray(obj)) {
    throw new Error('Backup must be a JSON object.');
  }
  if (obj.format !== BACKUP_FORMAT) {
    throw new Error(`Unrecognized backup format (expected "${BACKUP_FORMAT}").`);
  }
  if (Number(obj.schemaVersion) !== BACKUP_SCHEMA_VERSION) {
    throw new Error(`Unsupported backup schemaVersion: ${obj.schemaVersion}`);
  }
  if (!obj.credentials || typeof obj.credentials !== 'object' || Array.isArray(obj.credentials)) {
    throw new Error('Backup is missing a valid "credentials" section.');
  }

  const credentials = {};
  for (const key of CREDENTIAL_STORAGE_KEYS) {
    const val = obj.credentials[key];
    if (val === undefined) continue;
    if (key === PAIRED_BRIDGES_STORAGE_KEY) {
      if (!Array.isArray(val)) {
        throw new Error(`Invalid "${key}" in backup (expected array).`);
      }
      credentials[key] = val;
    } else if (val && typeof val === 'object' && !Array.isArray(val)) {
      if (key === DEVICE_IDENTITY_STORAGE_KEY && !hasMeaningfulDeviceIdentity(val)) {
        throw new Error('Invalid Ed25519 device identity in backup.');
      }
      credentials[key] = val;
    } else {
      throw new Error(`Invalid "${key}" in backup.`);
    }
  }

  if (Object.keys(credentials).length === 0) {
    throw new Error('Backup contains no recognized Pax credential entries.');
  }

  return {
    format: BACKUP_FORMAT,
    schemaVersion: BACKUP_SCHEMA_VERSION,
    exportedAt: typeof obj.exportedAt === 'string' ? obj.exportedAt : null,
    extensionVersion: typeof obj.extensionVersion === 'string' ? obj.extensionVersion : '',
    credentials,
  };
}

/**
 * Validate and restore a Pax extension credential backup into `storage.local` + `storage.sync`.
 */
export async function restoreCredentialBackup(
  raw,
  { local = getDefaultLocalStorage(), sync = getDefaultSyncStorage() } = {}
) {
  const parsed = parseCredentialBackup(raw);
  const restoredKeys = [];

  for (const [key, val] of Object.entries(parsed.credentials)) {
    await writeCredentialKey(key, val, { local, sync, forceSync: true });
    restoredKeys.push(key);
  }

  return {
    restoredKeys,
    credentials: parsed.credentials,
    exportedAt: parsed.exportedAt,
    extensionVersion: parsed.extensionVersion,
  };
}

/**
 * Derive the deterministic 32-character Chrome Extension ID from a manifest `"key"`
 * (base64-encoded DER SubjectPublicKeyInfo public key).
 */
export async function deriveChromeExtensionIdFromManifestKey(publicKeyB64) {
  const cleaned = String(publicKeyB64 || '').replace(/\s+/g, '');
  if (!cleaned) {
    throw new Error('Manifest public key is empty.');
  }
  let bytes;
  if (typeof Buffer !== 'undefined' && typeof globalThis.atob !== 'function') {
    bytes = new Uint8Array(Buffer.from(cleaned, 'base64'));
  } else {
    const binary = atob(cleaned);
    bytes = new Uint8Array(binary.length);
    for (let i = 0; i < binary.length; i += 1) {
      bytes[i] = binary.charCodeAt(i);
    }
  }
  const digest = new Uint8Array(await globalThis.crypto.subtle.digest('SHA-256', bytes));
  let id = '';
  for (let i = 0; i < 16; i += 1) {
    id += String.fromCharCode(97 + (digest[i] >> 4));
    id += String.fromCharCode(97 + (digest[i] & 0x0f));
  }
  return id;
}
