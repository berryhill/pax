/**
 * Persisted Multi-Bridge MCP Registry (`chrome.storage.local['paxPairedBridges']`).
 *
 * Decouples the background service worker's local browser-automation WebSocket
 * (`paxBridgeSettings`) from the Side Panel's simultaneous multi-bridge MCP connections,
 * with automatic one-time migration for existing single-bridge users.
 */

import { deriveBridgeHttpUrl } from './mcp-client.js';
import {
  PAIRED_BRIDGES_STORAGE_KEY as SHARED_PAIRED_BRIDGES_KEY,
  readCredentialKey,
  writeCredentialKey,
} from '../../lib/credential-storage.js';

export const PAIRED_BRIDGES_STORAGE_KEY = SHARED_PAIRED_BRIDGES_KEY;
export const LOCAL_PRIMARY_ID = 'local-primary';

function invokeFetch(fetchImpl, url, init) {
  if (!fetchImpl || fetchImpl === globalThis.fetch) {
    return globalThis.fetch(url, init);
  }
  return fetchImpl(url, init);
}

/**
 * Normalize an HTTP(S) base URL (strips trailing slashes; accepts ws/wss by converting).
 */
export function normalizeBridgeHttpUrl(rawUrl) {
  return deriveBridgeHttpUrl(rawUrl, '');
}

/**
 * Return true if the URL targets a local loopback host (localhost, 127.0.0.1, ::1).
 */
export function isLoopbackUrl(rawUrl) {
  if (!rawUrl) return false;
  try {
    const parsed = new URL(rawUrl);
    const host = parsed.hostname.toLowerCase().replace(/^\[|\]$/g, '');
    return host === 'localhost' || host === '127.0.0.1' || host === '::1';
  } catch {
    return false;
  }
}

/**
 * Return true when a non-loopback bridge URL uses plaintext `http://` instead of `https://`.
 */
export function isInsecureRemoteUrl(rawUrl) {
  if (!rawUrl) return false;
  try {
    const parsed = new URL(rawUrl);
    return parsed.protocol === 'http:' && !isLoopbackUrl(rawUrl);
  } catch {
    return false;
  }
}

function generateBridgeId() {
  if (globalThis.crypto && typeof globalThis.crypto.randomUUID === 'function') {
    return `brg_manual_${globalThis.crypto.randomUUID().slice(0, 8)}`;
  }
  return `brg_manual_${Math.random().toString(16).slice(2, 10)}`;
}

export function normalizeBridgeEntry(raw = {}) {
  const httpUrl = normalizeBridgeHttpUrl(raw.httpUrl || raw.url || '');
  const id = String(raw.id || raw.bridgeId || generateBridgeId()).trim();
  const bridgeId = String(raw.bridgeId || id).trim();
  const authMode = raw.authMode === 'ed25519' ? 'ed25519' : 'bearer';
  const lastSeenBridgeName = String(raw.lastSeenBridgeName || '').trim();
  const name =
    String(raw.name || '').trim() ||
    lastSeenBridgeName ||
    (raw.isLocalPrimary ? 'Local Bridge' : '');

  return {
    id,
    bridgeId,
    name,
    httpUrl,
    authMode,
    token: authMode === 'bearer' ? String(raw.token || '') : '',
    bridgePubkey: authMode === 'ed25519' ? String(raw.bridgePubkey || '') : '',
    enabled: raw.enabled !== false,
    isLocalPrimary: Boolean(raw.isLocalPrimary),
    isPrimaryMemory: Boolean(raw.isPrimaryMemory),
    lastSeenBridgeName,
    pairedAt: typeof raw.pairedAt === 'number' ? raw.pairedAt : null,
  };
}

/**
 * Probe `GET {httpUrl}/health` to verify reachability and discover `bridge_id`/`bridge_name`.
 */
export async function probeBridgeHealth(
  rawUrl,
  { token = '', authSigner = null, fetchImpl = null, timeoutMs = 8000 } = {}
) {
  const base = normalizeBridgeHttpUrl(rawUrl);
  if (!base) {
    return { ok: false, error: 'Invalid HTTP(S) URL' };
  }

  const url = `${base}/health`;
  const headers = { Accept: 'application/json' };
  if (typeof authSigner === 'function') {
    const signed = await authSigner({ method: 'GET', url, body: '' });
    Object.assign(headers, signed);
  } else if (token) {
    headers.Authorization = `Bearer ${token}`;
  }

  const ac = new AbortController();
  const timer = setTimeout(() => ac.abort(), timeoutMs);
  try {
    const res = await invokeFetch(fetchImpl, url, {
      method: 'GET',
      headers,
      signal: ac.signal,
    });
    const body = await res.json().catch(() => ({}));
    if (!res.ok) {
      return {
        ok: false,
        status: res.status,
        error:
          res.status === 401 || res.status === 403
            ? 'Unauthorized: check Bearer token or Ed25519 pairing'
            : `HTTP ${res.status}`,
      };
    }
    return {
      ok: true,
      status: res.status,
      bridgeId: body.bridge_id || null,
      bridgeName: body.bridge_name || body.name || null,
      agents: Array.isArray(body.agents) ? body.agents : [],
      version: body.version || null,
    };
  } catch (err) {
    const msg =
      err?.name === 'AbortError'
        ? `Timed out after ${Math.round(timeoutMs / 1000)}s`
        : err?.message || String(err);
    return { ok: false, error: msg };
  } finally {
    clearTimeout(timer);
  }
}

export class BridgeRegistry {
  constructor({ storage = undefined, syncStorage = undefined, onChange = null } = {}) {
    const customLocalProvided = storage !== undefined;
    this.storage = customLocalProvided ? storage : globalThis.chrome?.storage?.local || null;
    this.syncStorage =
      syncStorage !== undefined
        ? syncStorage
        : customLocalProvided
          ? null
          : globalThis.chrome?.storage?.sync || null;
    this.onChange = onChange;
    this.bridges = [];
    this.loaded = false;
  }

  _notify() {
    if (typeof this.onChange === 'function') {
      try {
        this.onChange(this.getBridges());
      } catch {
        // Isolate callback errors
      }
    }
  }

  _ensurePrimaryMemoryInvariant() {
    if (this.bridges.length === 0) return;
    const enabled = this.bridges.filter((b) => b.enabled);
    const currentPrimary = enabled.find((b) => b.isPrimaryMemory);
    if (currentPrimary) {
      for (const b of this.bridges) {
        b.isPrimaryMemory = b.id === currentPrimary.id;
      }
      return;
    }
    // Promote local primary if enabled, else first enabled, else first bridge
    const candidate =
      enabled.find((b) => b.isLocalPrimary) || enabled[0] || this.bridges[0];
    for (const b of this.bridges) {
      b.isPrimaryMemory = Boolean(candidate && b.id === candidate.id);
    }
  }

  async save({ forceSync = true } = {}) {
    this._ensurePrimaryMemoryInvariant();
    if (this.storage && typeof this.storage.set === 'function') {
      await writeCredentialKey(PAIRED_BRIDGES_STORAGE_KEY, this.bridges, {
        local: this.storage,
        sync: this.syncStorage,
        forceSync,
      });
    }
    this._notify();
  }

  /**
   * Load paired bridges from storage (with automatic Chrome Sync recovery);
   * performs automatic one-time migration from legacy single-bridge `paxBridgeSettings`
   * if no registry exists yet.
   */
  async load({ legacyBridgeSettings = null } = {}) {
    let rawList = null;
    if (this.storage && typeof this.storage.get === 'function') {
      const { value } = await readCredentialKey(PAIRED_BRIDGES_STORAGE_KEY, {
        local: this.storage,
        sync: this.syncStorage,
      });
      if (Array.isArray(value)) {
        rawList = value;
      }
    }

    if (rawList !== null) {
      this.bridges = rawList.map(normalizeBridgeEntry).filter((b) => Boolean(b.httpUrl));
      this._ensurePrimaryMemoryInvariant();
      this.loaded = true;
      this._notify();
      return this.getBridges();
    }

    // One-time migration from legacy single-bridge settings
    this.bridges = [];
    if (legacyBridgeSettings) {
      const httpUrl = deriveBridgeHttpUrl(
        legacyBridgeSettings.bridgeUrl,
        legacyBridgeSettings.httpUrl
      );
      if (httpUrl) {
        this.bridges.push(
          normalizeBridgeEntry({
            id: LOCAL_PRIMARY_ID,
            bridgeId: LOCAL_PRIMARY_ID,
            name: 'Local Bridge',
            httpUrl,
            authMode: 'bearer',
            token: legacyBridgeSettings.token || '',
            enabled: true,
            isLocalPrimary: true,
            isPrimaryMemory: true,
          })
        );
      }
    }

    this._ensurePrimaryMemoryInvariant();
    this.loaded = true;
    await this.save({ forceSync: false });
    return this.getBridges();
  }

  /**
   * Keep the local primary bridge entry linked with local WS `paxBridgeSettings`.
   * Never mutates remote bridges or overrides an Ed25519-paired entry, and never
   * clobbers a saved Bearer token with an empty string unless `allowEmptyTokenClear`
   * is explicitly set (e.g. user clicked Save in the Local Browser Automation form).
   */
  async syncLocalPrimaryFromBridgeSettings(
    legacyBridgeSettings,
    { allowEmptyTokenClear = false } = {}
  ) {
    if (!legacyBridgeSettings) return false;
    const httpUrl = deriveBridgeHttpUrl(
      legacyBridgeSettings.bridgeUrl,
      legacyBridgeSettings.httpUrl
    );
    if (!httpUrl) return false;

    const token = String(legacyBridgeSettings.token || '');
    let local = this.bridges.find((b) => b.isLocalPrimary);

    if (!local && this.bridges.length === 0) {
      local = normalizeBridgeEntry({
        id: LOCAL_PRIMARY_ID,
        bridgeId: LOCAL_PRIMARY_ID,
        name: 'Local Bridge',
        httpUrl,
        authMode: 'bearer',
        token,
        enabled: true,
        isLocalPrimary: true,
        isPrimaryMemory: true,
      });
      this.bridges.push(local);
      await this.save();
      return true;
    }

    if (!local || local.authMode === 'ed25519') return false;

    let changed = false;
    if (local.httpUrl !== httpUrl && (allowEmptyTokenClear || !local.token || Boolean(token))) {
      local.httpUrl = httpUrl;
      changed = true;
    }
    if (local.authMode === 'bearer' && local.token !== token && (Boolean(token) || allowEmptyTokenClear)) {
      local.token = token;
      changed = true;
    }
    if (changed) {
      await this.save();
    }
    return changed;
  }

  getBridges() {
    return this.bridges.map((b) => ({ ...b }));
  }

  getEnabledBridges() {
    return this.bridges.filter((b) => b.enabled && b.httpUrl).map((b) => ({ ...b }));
  }

  getBridgeById(id) {
    const found = this.bridges.find((b) => b.id === id || b.bridgeId === id);
    return found ? { ...found } : null;
  }

  getPrimaryMemoryBridge() {
    const enabled = this.bridges.filter((b) => b.enabled && b.httpUrl);
    if (enabled.length === 0) return null;
    const primary = enabled.find((b) => b.isPrimaryMemory) || enabled[0];
    return primary ? { ...primary } : null;
  }

  async upsertBridge(entry) {
    const normalized = normalizeBridgeEntry(entry);
    if (!normalized.httpUrl) {
      throw new Error('Bridge HTTP(S) URL is required.');
    }

    const existingIdx = this.bridges.findIndex(
      (b) =>
        b.id === normalized.id ||
        (normalized.bridgeId && b.bridgeId === normalized.bridgeId && b.bridgeId !== LOCAL_PRIMARY_ID) ||
        b.httpUrl === normalized.httpUrl
    );

    const isAuthenticated = normalized.authMode === 'ed25519' || Boolean(normalized.token);
    let savedId = normalized.id;

    if (existingIdx >= 0) {
      const existing = this.bridges[existingIdx];
      savedId = existing.id;
      this.bridges[existingIdx] = normalizeBridgeEntry({
        ...existing,
        ...normalized,
        id: existing.id,
        isLocalPrimary: existing.isLocalPrimary || normalized.isLocalPrimary,
        isPrimaryMemory: existing.isPrimaryMemory || normalized.isPrimaryMemory,
      });
    } else {
      if (this.bridges.length === 0) {
        normalized.isPrimaryMemory = true;
      }
      this.bridges.push(normalized);
    }

    // If an authenticated bridge was added/updated while the current primary memory bridge
    // is an unconfigured local-primary stub (empty bearer token), promote the authenticated bridge.
    if (isAuthenticated && normalized.enabled !== false) {
      const currentPrimary = this.bridges.find((b) => b.isPrimaryMemory);
      const isUnconfiguredLocalStub =
        currentPrimary &&
        currentPrimary.id !== savedId &&
        currentPrimary.isLocalPrimary &&
        currentPrimary.authMode === 'bearer' &&
        !currentPrimary.token;
      if (isUnconfiguredLocalStub || normalized.isPrimaryMemory) {
        for (const b of this.bridges) {
          b.isPrimaryMemory = b.id === savedId;
        }
      }
    }

    await this.save();
    return this.getBridgeById(savedId) || this.getBridgeById(normalized.bridgeId);
  }

  async updateBridge(id, patch = {}) {
    const idx = this.bridges.findIndex((b) => b.id === id);
    if (idx < 0) return null;

    const current = this.bridges[idx];
    const next = normalizeBridgeEntry({
      ...current,
      ...patch,
      id: current.id,
    });
    if (!next.httpUrl) {
      throw new Error('Bridge HTTP(S) URL is required.');
    }
    this.bridges[idx] = next;
    await this.save();
    return { ...next };
  }

  async updateDiscoveredMetadata(id, { bridgeId, bridgeName } = {}) {
    const idx = this.bridges.findIndex((b) => b.id === id);
    if (idx < 0) return false;
    const current = this.bridges[idx];
    let changed = false;

    if (bridgeId && bridgeId !== current.bridgeId && current.bridgeId === current.id) {
      current.bridgeId = String(bridgeId).trim();
      changed = true;
    }
    if (bridgeName && bridgeName !== current.lastSeenBridgeName) {
      current.lastSeenBridgeName = String(bridgeName).trim();
      if (!current.name || current.name === 'Local Bridge' || current.name === current.id) {
        current.name = current.lastSeenBridgeName;
      }
      changed = true;
    }
    if (changed) {
      await this.save();
    }
    return changed;
  }

  async setEnabled(id, enabled) {
    return this.updateBridge(id, { enabled: Boolean(enabled) });
  }

  async setPrimaryMemory(id) {
    const target = this.bridges.find((b) => b.id === id);
    if (!target) return false;
    for (const b of this.bridges) {
      b.isPrimaryMemory = b.id === id;
    }
    await this.save();
    return true;
  }

  async removeBridge(id) {
    const before = this.bridges.length;
    this.bridges = this.bridges.filter((b) => b.id !== id);
    if (this.bridges.length === before) return false;
    await this.save();
    return true;
  }
}
