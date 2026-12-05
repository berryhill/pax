import test from 'node:test';
import assert from 'node:assert/strict';
import fs from 'node:fs';
import path from 'node:path';
import { fileURLToPath } from 'node:url';
import {
  BACKUP_FORMAT,
  BACKUP_SCHEMA_VERSION,
  BRIDGE_SETTINGS_STORAGE_KEY,
  CHAT_SETTINGS_STORAGE_KEY,
  DEVICE_IDENTITY_STORAGE_KEY,
  PAIRED_BRIDGES_STORAGE_KEY,
  buildCredentialBackup,
  deriveChromeExtensionIdFromManifestKey,
  detectChangedCredentialKeysFromSync,
  getCredentialSyncSummary,
  parseCredentialBackup,
  readCredentialKey,
  readSyncValue,
  removeSyncValue,
  restoreCredentialBackup,
  setCredentialSyncEnabled,
  writeCredentialKey,
  writeSyncValue,
} from '../extension/lib/credential-storage.js';
import { BridgeRegistry } from '../extension/sidepanel/lib/bridge-registry.js';
import { getOrCreateDeviceIdentity, syncDeviceIdentity } from '../extension/sidepanel/lib/pax-auth.js';

const __dirname = path.dirname(fileURLToPath(import.meta.url));
const MANIFEST_PATH = path.resolve(__dirname, '../extension/manifest.json');

function createMockStorage(initial = {}) {
  const data = new Map(Object.entries(initial));
  return {
    _data: data,
    async get(keys) {
      if (keys == null) {
        return Object.fromEntries(data.entries());
      }
      const list = Array.isArray(keys) ? keys : [keys];
      const out = {};
      for (const k of list) {
        if (data.has(k)) {
          out[k] = structuredClone(data.get(k));
        }
      }
      return out;
    },
    async set(obj) {
      for (const [k, v] of Object.entries(obj)) {
        data.set(k, structuredClone(v));
      }
    },
    async remove(keys) {
      const list = Array.isArray(keys) ? keys : [keys];
      for (const k of list) {
        data.delete(k);
      }
    },
    clear() {
      data.clear();
    },
  };
}

test('manifest.json pins a valid public SPKI key deriving a stable 32-char Chrome Extension ID', async () => {
  const manifest = JSON.parse(fs.readFileSync(MANIFEST_PATH, 'utf8'));
  assert.ok(typeof manifest.key === 'string' && manifest.key.length > 200);
  const extId = await deriveChromeExtensionIdFromManifestKey(manifest.key);
  assert.match(extId, /^[a-p]{32}$/);
  assert.equal(extId, 'npahpkpmnkdcgakjgolnncgboflmemgh');
});

test('writeCredentialKey mirrors to sync, readCredentialKey recovers after local wipe, and protects sync against blank stubs', async () => {
  const local = createMockStorage();
  const sync = createMockStorage();

  const savedBridge = {
    bridgeUrl: 'ws://127.0.0.1:8765/ws/extension',
    httpUrl: '',
    token: 'secret-bridge-token-123',
    autoConnect: true,
    streamEvents: true,
    clientId: 'pax-ext-aabbccdd',
  };

  const writeRes = await writeCredentialKey(BRIDGE_SETTINGS_STORAGE_KEY, savedBridge, {
    local,
    sync,
    forceSync: true,
  });
  assert.equal(writeRes.ok, true);
  assert.equal(writeRes.synced, true);

  // Simulate extension uninstall/reinstall wiping chrome.storage.local
  local.clear();

  // First startup trying to save a blank default stub must NOT clobber synced credentials
  const stubWrite = await writeCredentialKey(
    BRIDGE_SETTINGS_STORAGE_KEY,
    {
      bridgeUrl: 'ws://127.0.0.1:8765/ws/extension',
      httpUrl: '',
      token: '',
      autoConnect: true,
      streamEvents: true,
      clientId: 'pax-ext-fresh999',
    },
    { local, sync, forceSync: false }
  );
  assert.equal(stubWrite.preservedSync, true);

  // Reading recovers the saved token + original clientId from sync and hydrates local
  const recovered = await readCredentialKey(BRIDGE_SETTINGS_STORAGE_KEY, { local, sync });
  assert.equal(recovered.source, 'sync');
  assert.equal(recovered.restored, true);
  assert.equal(recovered.value.token, 'secret-bridge-token-123');
  assert.equal(recovered.value.clientId, 'pax-ext-aabbccdd');
  assert.equal(local._data.get(BRIDGE_SETTINGS_STORAGE_KEY).token, 'secret-bridge-token-123');
});

test('readCredentialKey backfills existing local-only credentials into sync for upgrading users', async () => {
  const local = createMockStorage({
    [CHAT_SETTINGS_STORAGE_KEY]: {
      settingsVersion: 3,
      geminiApiKey: 'test-gemini-key-abc',
      textModel: 'gemini-4-hydrogen',
      liveModel: 'gemini-4-live',
      voiceName: 'Kore',
      memorySync: true,
    },
  });
  const sync = createMockStorage();

  const res = await readCredentialKey(CHAT_SETTINGS_STORAGE_KEY, { local, sync });
  assert.equal(res.source, 'local');
  assert.equal(res.restored, false);
  assert.equal(res.value.geminiApiKey, 'test-gemini-key-abc');
  assert.equal((await readSyncValue(sync, CHAT_SETTINGS_STORAGE_KEY)).geminiApiKey, 'test-gemini-key-abc');
});

test('writeSyncValue chunks oversized payloads cleanly, reassembles identically, and cleans stale chunks on shrink/remove', async () => {
  const sync = createMockStorage();
  const largeBridges = Array.from({ length: 24 }, (_, i) => ({
    id: `brg_remote_${i}`,
    bridgeId: `brg_remote_${i}`,
    name: `Workstation ${i}`,
    httpUrl: `https://host-${i}.example.internal:8765`,
    authMode: 'bearer',
    token: `tok-${i}-${'x'.repeat(240)}`,
    enabled: true,
    isLocalPrimary: i === 0,
    isPrimaryMemory: i === 0,
  }));

  const chunkedRes = await writeSyncValue(sync, PAIRED_BRIDGES_STORAGE_KEY, largeBridges, {
    itemByteLimit: 1800,
  });
  assert.equal(chunkedRes.synced, true);
  assert.equal(chunkedRes.chunked, true);
  assert.ok(chunkedRes.chunks >= 3);
  assert.equal(sync._data.has(PAIRED_BRIDGES_STORAGE_KEY), false);

  const reassembled = await readSyncValue(sync, PAIRED_BRIDGES_STORAGE_KEY);
  assert.deepEqual(reassembled, largeBridges);

  // Detect chunked key changes from chrome.storage.onChanged
  const changed = detectChangedCredentialKeysFromSync({
    [`${PAIRED_BRIDGES_STORAGE_KEY}__syncChunk_1`]: { newValue: 'abc' },
  });
  assert.deepEqual(changed, [PAIRED_BRIDGES_STORAGE_KEY]);

  // Shrinking back under limit removes stale chunk keys
  const smallBridges = [largeBridges[0]];
  const directRes = await writeSyncValue(sync, PAIRED_BRIDGES_STORAGE_KEY, smallBridges, {
    itemByteLimit: 1800,
  });
  assert.equal(directRes.synced, true);
  assert.equal(directRes.chunked, false);
  assert.equal(sync._data.has(`${PAIRED_BRIDGES_STORAGE_KEY}__syncMeta`), false);
  assert.equal(sync._data.has(`${PAIRED_BRIDGES_STORAGE_KEY}__syncChunk_0`), false);
  assert.deepEqual(await readSyncValue(sync, PAIRED_BRIDGES_STORAGE_KEY), smallBridges);

  await removeSyncValue(sync, PAIRED_BRIDGES_STORAGE_KEY);
  assert.equal(await readSyncValue(sync, PAIRED_BRIDGES_STORAGE_KEY), undefined);
});

test('setCredentialSyncEnabled(false) wipes sync mirror while keeping local intact, and re-enabling backfills', async () => {
  const local = createMockStorage();
  const sync = createMockStorage();

  await writeCredentialKey(
    BRIDGE_SETTINGS_STORAGE_KEY,
    { bridgeUrl: 'ws://127.0.0.1:8765/ws/extension', token: 'tok-keep-local', clientId: 'pax-ext-1' },
    { local, sync, forceSync: true }
  );
  await writeCredentialKey(
    CHAT_SETTINGS_STORAGE_KEY,
    { geminiApiKey: 'key-keep-local' },
    { local, sync, forceSync: true }
  );

  let summary = await getCredentialSyncSummary({ local, sync });
  assert.equal(summary.enabled, true);
  assert.equal(summary.syncedKeys.length, 2);

  await setCredentialSyncEnabled(false, { local, sync });
  assert.equal(await readSyncValue(sync, BRIDGE_SETTINGS_STORAGE_KEY), undefined);
  assert.equal(await readSyncValue(sync, CHAT_SETTINGS_STORAGE_KEY), undefined);
  assert.equal(local._data.get(BRIDGE_SETTINGS_STORAGE_KEY).token, 'tok-keep-local');

  summary = await getCredentialSyncSummary({ local, sync });
  assert.equal(summary.enabled, false);
  assert.equal(summary.syncedKeys.length, 0);

  const reenabled = await setCredentialSyncEnabled(true, { local, sync });
  assert.equal(reenabled.enabled, true);
  assert.ok(reenabled.syncedKeys.includes(BRIDGE_SETTINGS_STORAGE_KEY));
  assert.ok(reenabled.syncedKeys.includes(CHAT_SETTINGS_STORAGE_KEY));
  assert.equal((await readSyncValue(sync, BRIDGE_SETTINGS_STORAGE_KEY)).token, 'tok-keep-local');
});

test('BridgeRegistry and Ed25519 device identity survive a complete local storage wipe via Chrome Sync', async () => {
  const local = createMockStorage();
  const sync = createMockStorage();

  const identity1 = await getOrCreateDeviceIdentity(local, { syncStorage: sync });
  await syncDeviceIdentity(identity1, { local, sync });

  const reg1 = new BridgeRegistry({ storage: local, syncStorage: sync });
  await reg1.load();
  await reg1.upsertBridge({
    bridgeId: 'brg_prod_01',
    name: 'Studio Bridge',
    httpUrl: 'https://studio.example.internal:8765',
    authMode: 'ed25519',
    bridgePubkey: 'abc123pubkey',
    enabled: true,
    isPrimaryMemory: true,
  });

  // Wipe chrome.storage.local completely
  local.clear();

  // Identity recovers identical deviceId + Ed25519 keypair
  const identity2 = await getOrCreateDeviceIdentity(local, { syncStorage: sync });
  assert.equal(identity2.deviceId, identity1.deviceId);
  assert.equal(identity2.publicKeyB64Url, identity1.publicKeyB64Url);

  // BridgeRegistry recovers paired bridges from sync instead of falling back to an empty stub
  const reg2 = new BridgeRegistry({ storage: local, syncStorage: sync });
  const restoredBridges = await reg2.load({
    legacyBridgeSettings: { bridgeUrl: 'ws://127.0.0.1:8765/ws/extension', token: '' },
  });
  assert.equal(restoredBridges.length, 1);
  assert.equal(restoredBridges[0].bridgeId, 'brg_prod_01');
  assert.equal(restoredBridges[0].authMode, 'ed25519');
});

test('buildCredentialBackup, parseCredentialBackup, and restoreCredentialBackup round-trip all 4 stores and reject malformed payloads', async () => {
  const localA = createMockStorage();
  const syncA = createMockStorage();

  const idA = await getOrCreateDeviceIdentity(localA, { syncStorage: syncA });
  await syncDeviceIdentity(idA, { local: localA, sync: syncA });
  await writeCredentialKey(
    BRIDGE_SETTINGS_STORAGE_KEY,
    { bridgeUrl: 'ws://127.0.0.1:8765/ws/extension', token: 'tok-export', clientId: 'pax-ext-export' },
    { local: localA, sync: syncA, forceSync: true }
  );
  await writeCredentialKey(
    CHAT_SETTINGS_STORAGE_KEY,
    { settingsVersion: 3, geminiApiKey: 'gemini-export-key', textModel: 'gemini-4-hydrogen' },
    { local: localA, sync: syncA, forceSync: true }
  );
  await writeCredentialKey(
    PAIRED_BRIDGES_STORAGE_KEY,
    [{ id: 'local-primary', bridgeId: 'brg_1', name: 'Local', httpUrl: 'http://127.0.0.1:8765', authMode: 'bearer', token: 'tok-export' }],
    { local: localA, sync: syncA, forceSync: true }
  );

  const backup = await buildCredentialBackup({ local: localA, sync: syncA, extensionVersion: '0.5.3' });
  assert.equal(backup.format, BACKUP_FORMAT);
  assert.equal(backup.schemaVersion, BACKUP_SCHEMA_VERSION);
  assert.equal(backup.extensionVersion, '0.5.3');

  // Restore into a completely fresh browser profile (empty local + empty sync)
  const localB = createMockStorage();
  const syncB = createMockStorage();
  const restored = await restoreCredentialBackup(JSON.stringify(backup), { local: localB, sync: syncB });
  assert.equal(restored.restoredKeys.length, 4);
  assert.equal(localB._data.get(BRIDGE_SETTINGS_STORAGE_KEY).token, 'tok-export');
  assert.equal(localB._data.get(CHAT_SETTINGS_STORAGE_KEY).geminiApiKey, 'gemini-export-key');
  assert.equal(localB._data.get(DEVICE_IDENTITY_STORAGE_KEY).deviceId, idA.deviceId);
  assert.equal((await readSyncValue(syncB, BRIDGE_SETTINGS_STORAGE_KEY)).token, 'tok-export');

  // Reject invalid backup inputs
  assert.throws(() => parseCredentialBackup(''), /empty/i);
  assert.throws(() => parseCredentialBackup('{bad json'), /Invalid backup JSON/i);
  assert.throws(() => parseCredentialBackup({ format: 'wrong', schemaVersion: 1, credentials: {} }), /Unrecognized backup format/i);
  assert.throws(() => parseCredentialBackup({ format: BACKUP_FORMAT, schemaVersion: 99, credentials: {} }), /Unsupported backup schemaVersion/i);
  assert.throws(() => parseCredentialBackup({ format: BACKUP_FORMAT, schemaVersion: 1, credentials: {} }), /no recognized/i);
});
