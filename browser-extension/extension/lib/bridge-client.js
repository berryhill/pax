import {
  PROTOCOL_VERSION,
  DEFAULT_BRIDGE_URL,
  MSG_TYPES,
  buildResponseOk,
  buildResponseError,
  buildEvent,
} from './protocol.js';
import {
  BRIDGE_SETTINGS_STORAGE_KEY,
  hasMeaningfulBridgeSettings,
  readCredentialKey,
  writeCredentialKey,
} from './credential-storage.js';

const STORAGE_KEY = BRIDGE_SETTINGS_STORAGE_KEY;
const WATCHDOG_ALARM = 'pax-bridge-watchdog';
const HEARTBEAT_INTERVAL_MS = 20000;
const MAX_BACKOFF_MS = 15000;
const MAX_LOGS = 60;

function generateClientId() {
  const bytes = new Uint8Array(4);
  crypto.getRandomValues(bytes);
  const hex = Array.from(bytes, (b) => b.toString(16).padStart(2, '0')).join('');
  return `pax-ext-${hex}`;
}

async function loadBundledDefaults() {
  try {
    const res = await fetch(chrome.runtime.getURL('config.json'));
    if (res.ok) {
      return await res.json();
    }
  } catch {
    // Fallback to built-in constants
  }
  return {
    bridgeUrl: DEFAULT_BRIDGE_URL,
    token: '',
    autoConnect: true,
    streamEvents: true,
  };
}

export class BridgeClient {
  constructor({ onCommand, getMeta }) {
    this.onCommand = onCommand;
    this.getMeta = getMeta;

    this.settings = {
      bridgeUrl: DEFAULT_BRIDGE_URL,
      httpUrl: '',
      token: '',
      autoConnect: true,
      streamEvents: true,
      clientId: '',
    };

    this.status = 'disconnected'; // 'disconnected' | 'connecting' | 'connected'
    this.sessionId = null;
    this.lastError = null;
    this.connectedAt = null;
    this.lastPongAt = null;
    this.reconnectAttempt = 0;

    this._ws = null;
    this._manualDisconnect = false;
    this._authRejected = false;
    this._reconnectTimer = null;
    this._heartbeatTimer = null;
    this._missedPongs = 0;
    this._initialized = false;
    this._initPromise = null;
    this._logs = [];
    this._stateListeners = new Set();
  }

  get isConnected() {
    return this.status === 'connected' && this._ws && this._ws.readyState === WebSocket.OPEN;
  }

  onStateChange(fn) {
    this._stateListeners.add(fn);
    return () => this._stateListeners.delete(fn);
  }

  _emitState() {
    const snapshot = this.getState();
    this._updateBadge();
    for (const fn of this._stateListeners) {
      try {
        fn(snapshot);
      } catch {
        // Ignore subscriber errors
      }
    }
  }

  _log(level, message, extra = undefined) {
    const entry = {
      ts: Date.now(),
      level,
      message,
      ...(extra !== undefined ? { extra } : {}),
    };
    this._logs.unshift(entry);
    if (this._logs.length > MAX_LOGS) {
      this._logs.length = MAX_LOGS;
    }
    this._emitState();
  }

  getState() {
    return {
      status: this.status,
      sessionId: this.sessionId,
      lastError: this.lastError,
      connectedAt: this.connectedAt,
      lastPongAt: this.lastPongAt,
      reconnectAttempt: this.reconnectAttempt,
      settings: { ...this.settings },
      logs: this._logs.slice(0, 40),
    };
  }

  _updateBadge() {
    if (!chrome.action) return;
    let text = 'OFF';
    let color = '#64748b';
    if (this.status === 'connected') {
      text = 'ON';
      color = '#10b981';
    } else if (this.status === 'connecting') {
      text = '...';
      color = '#f59e0b';
    } else if (this.lastError) {
      text = 'ERR';
      color = '#ef4444';
    }
    chrome.action.setBadgeText({ text }).catch(() => {});
    chrome.action.setBadgeBackgroundColor({ color }).catch(() => {});
  }

  async init() {
    if (this._initialized) return;
    if (this._initPromise) return this._initPromise;

    this._initPromise = (async () => {
      const defaults = await loadBundledDefaults();
      const { value: savedRaw, restored } = await readCredentialKey(STORAGE_KEY);
      const saved = savedRaw && typeof savedRaw === 'object' ? savedRaw : {};

      this.settings = {
        bridgeUrl: saved.bridgeUrl || defaults.bridgeUrl || DEFAULT_BRIDGE_URL,
        httpUrl: saved.httpUrl !== undefined ? saved.httpUrl : defaults.httpUrl || '',
        token: saved.token !== undefined ? saved.token : defaults.token || '',
        autoConnect: saved.autoConnect !== undefined ? Boolean(saved.autoConnect) : defaults.autoConnect !== false,
        streamEvents: saved.streamEvents !== undefined ? Boolean(saved.streamEvents) : defaults.streamEvents !== false,
        clientId: saved.clientId || generateClientId(),
      };

      // Persist clientId and initial defaults locally without clobbering synced credentials
      if (!saved.clientId) {
        await writeCredentialKey(STORAGE_KEY, this.settings, { forceSync: false });
      }

      if (restored) {
        this._log('info', 'Restored bridge settings from Chrome Sync');
      }

      await this._ensureWatchdogAlarm();
      this._initialized = true;
      this._emitState();

      if (this.settings.autoConnect && !this._manualDisconnect) {
        this.connect();
      }
    })();

    return this._initPromise;
  }

  async _ensureWatchdogAlarm() {
    try {
      const existing = await chrome.alarms.get(WATCHDOG_ALARM);
      if (!existing) {
        await chrome.alarms.create(WATCHDOG_ALARM, { periodInMinutes: 0.5 });
      }
    } catch {
      // Fallback for Chromium versions that require >= 1 minute alarm periods
      try {
        await chrome.alarms.create(WATCHDOG_ALARM, { periodInMinutes: 1 });
      } catch {
        // Ignore if alarms API is unavailable
      }
    }
  }

  async handleAlarm(alarm) {
    if (alarm?.name !== WATCHDOG_ALARM) return;
    await this.init();
    if (
      this.settings.autoConnect &&
      !this._manualDisconnect &&
      !this._authRejected &&
      this.status === 'disconnected'
    ) {
      this._log('info', 'Watchdog waking worker and reconnecting');
      this.connect();
    }
  }

  async updateSettings(patch) {
    await this.init();
    const prevUrl = this.settings.bridgeUrl;
    const prevToken = this.settings.token;

    this.settings = {
      ...this.settings,
      ...(patch.bridgeUrl !== undefined ? { bridgeUrl: String(patch.bridgeUrl).trim() } : {}),
      ...(patch.httpUrl !== undefined ? { httpUrl: String(patch.httpUrl).trim() } : {}),
      ...(patch.token !== undefined ? { token: String(patch.token) } : {}),
      ...(patch.autoConnect !== undefined ? { autoConnect: Boolean(patch.autoConnect) } : {}),
      ...(patch.streamEvents !== undefined ? { streamEvents: Boolean(patch.streamEvents) } : {}),
      ...(patch.clientId ? { clientId: String(patch.clientId).trim() } : {}),
    };

    await writeCredentialKey(STORAGE_KEY, this.settings, { forceSync: true });
    this._emitState();

    const connectionChanged = prevUrl !== this.settings.bridgeUrl || prevToken !== this.settings.token;
    if (connectionChanged) {
      this._authRejected = false;
    }
    if (connectionChanged && (this.status !== 'disconnected' || this.settings.autoConnect)) {
      this.reconnect();
    }
    return this.getState();
  }

  /**
   * Hydrate bridge settings if Chrome Sync finishes pulling saved credentials after startup
   * while this instance only has unconfigured defaults.
   */
  async handleSyncStorageChange() {
    await this.init();
    if (hasMeaningfulBridgeSettings(this.settings)) return false;

    const { value: synced, source } = await readCredentialKey(STORAGE_KEY);
    if (source !== 'sync' || !hasMeaningfulBridgeSettings(synced)) return false;

    this.settings = {
      ...this.settings,
      bridgeUrl: synced.bridgeUrl || this.settings.bridgeUrl,
      httpUrl: synced.httpUrl !== undefined ? String(synced.httpUrl) : this.settings.httpUrl,
      token: synced.token !== undefined ? String(synced.token) : this.settings.token,
      autoConnect: synced.autoConnect !== undefined ? Boolean(synced.autoConnect) : this.settings.autoConnect,
      streamEvents: synced.streamEvents !== undefined ? Boolean(synced.streamEvents) : this.settings.streamEvents,
      clientId: synced.clientId || this.settings.clientId,
    };

    this._authRejected = false;
    this._log('info', 'Hydrated bridge settings from Chrome Sync');
    if (this.settings.autoConnect && !this._manualDisconnect) {
      this.reconnect();
    }
    return true;
  }

  connect() {
    this._manualDisconnect = false;
    this._authRejected = false;
    this._clearReconnectTimer();

    if (this._ws && (this._ws.readyState === WebSocket.OPEN || this._ws.readyState === WebSocket.CONNECTING)) {
      return;
    }

    const url = this.settings.bridgeUrl;
    if (!url || (!url.startsWith('ws://') && !url.startsWith('wss://'))) {
      this.lastError = `Invalid WebSocket URL: ${url}`;
      this.status = 'disconnected';
      this._log('error', this.lastError);
      return;
    }

    this.status = 'connecting';
    this.lastError = null;
    this._log('info', `Connecting to ${url}`);

    let ws;
    try {
      ws = new WebSocket(url);
    } catch (err) {
      this.status = 'disconnected';
      this.lastError = err.message || String(err);
      this._log('error', `WebSocket init failed: ${this.lastError}`);
      this._scheduleReconnect();
      return;
    }

    this._ws = ws;

    ws.addEventListener('open', () => {
      if (this._ws !== ws) return;
      this._sendRaw({
        type: MSG_TYPES.HELLO,
        protocolVersion: PROTOCOL_VERSION,
        role: 'extension',
        clientId: this.settings.clientId,
        token: this.settings.token,
        meta: this.getMeta ? this.getMeta() : {},
      });
    });

    ws.addEventListener('message', (evt) => {
      if (this._ws !== ws) return;
      this._handleMessage(String(evt.data));
    });

    ws.addEventListener('error', () => {
      if (this._ws !== ws) return;
      this.lastError = `Connection error to ${url}`;
      this._emitState();
    });

    ws.addEventListener('close', (evt) => {
      if (this._ws !== ws) return;
      this._stopHeartbeat();
      this._ws = null;
      this.sessionId = null;
      this.connectedAt = null;
      this.status = 'disconnected';

      const reason = evt.reason ? ` (${evt.reason})` : '';
      this._log(evt.code === 1000 ? 'info' : 'warn', `Disconnected [code ${evt.code}]${reason}`);

      if (evt.code === 4001) {
        this._authRejected = true;
        this.lastError = 'Unauthorized: check bridge token';
        this._emitState();
        return; // Do not spam reconnect on auth rejection
      }

      if (!this._manualDisconnect && this.settings.autoConnect) {
        this._scheduleReconnect();
      } else {
        this._emitState();
      }
    });
  }

  disconnect() {
    this._manualDisconnect = true;
    this._clearReconnectTimer();
    this._stopHeartbeat();
    this.reconnectAttempt = 0;
    if (this._ws) {
      try {
        this._ws.close(1000, 'Manual disconnect');
      } catch {
        // Ignore close errors
      }
      this._ws = null;
    }
    this.status = 'disconnected';
    this.sessionId = null;
    this.connectedAt = null;
    this._log('info', 'Disconnected manually');
  }

  reconnect() {
    this._manualDisconnect = false;
    this._authRejected = false;
    this._clearReconnectTimer();
    this._stopHeartbeat();
    if (this._ws) {
      try {
        this._ws.close(1000, 'Reconnecting');
      } catch {
        // Ignore
      }
      this._ws = null;
    }
    this.status = 'disconnected';
    this.reconnectAttempt = 0;
    this.connect();
  }

  _scheduleReconnect() {
    this._clearReconnectTimer();
    const delay = Math.min(1000 * Math.pow(2, this.reconnectAttempt), MAX_BACKOFF_MS);
    this.reconnectAttempt += 1;
    this._emitState();
    this._reconnectTimer = setTimeout(() => {
      this._reconnectTimer = null;
      if (!this._manualDisconnect && this.settings.autoConnect) {
        this.connect();
      }
    }, delay);
  }

  _clearReconnectTimer() {
    if (this._reconnectTimer !== null) {
      clearTimeout(this._reconnectTimer);
      this._reconnectTimer = null;
    }
  }

  _startHeartbeat() {
    this._stopHeartbeat();
    this._missedPongs = 0;
    this._heartbeatTimer = setInterval(() => {
      if (!this.isConnected) return;
      if (this._missedPongs >= 2) {
        this._log('warn', 'Heartbeat timeout — reconnecting');
        this.reconnect();
        return;
      }
      this._missedPongs += 1;
      this._sendRaw({ type: MSG_TYPES.PING, ts: Date.now() });
    }, HEARTBEAT_INTERVAL_MS);
  }

  _stopHeartbeat() {
    if (this._heartbeatTimer !== null) {
      clearInterval(this._heartbeatTimer);
      this._heartbeatTimer = null;
    }
  }

  _sendRaw(obj) {
    if (!this._ws || this._ws.readyState !== WebSocket.OPEN) {
      return false;
    }
    try {
      this._ws.send(JSON.stringify(obj));
      return true;
    } catch {
      return false;
    }
  }

  sendEvent(eventName, data) {
    if (!this.isConnected || !this.settings.streamEvents) {
      return false;
    }
    return this._sendRaw(buildEvent(eventName, data));
  }

  async _handleMessage(raw) {
    let msg;
    try {
      msg = JSON.parse(raw);
    } catch {
      this._log('warn', 'Received invalid JSON from bridge');
      return;
    }

    if (msg.type === MSG_TYPES.HELLO_ACK) {
      this.status = 'connected';
      this.sessionId = msg.sessionId;
      this.connectedAt = Date.now();
      this.lastPongAt = Date.now();
      this.lastError = null;
      this.reconnectAttempt = 0;
      this._startHeartbeat();
      this._log('info', `Connected as ${this.settings.clientId} (${msg.sessionId})`);
      return;
    }

    if (msg.type === MSG_TYPES.PONG) {
      this._missedPongs = 0;
      this.lastPongAt = Date.now();
      return;
    }

    if (msg.type === MSG_TYPES.PING) {
      this._sendRaw({ type: MSG_TYPES.PONG, ts: msg.ts ?? Date.now() });
      return;
    }

    if (msg.type === MSG_TYPES.ERROR) {
      this.lastError = msg.error?.message || 'Bridge error';
      this._log('error', `Bridge error: ${this.lastError}`);
      return;
    }

    if (msg.type === MSG_TYPES.COMMAND) {
      const started = Date.now();
      const { id, method, params = {} } = msg;
      try {
        const result = await this.onCommand(method, params);
        this._sendRaw(buildResponseOk(id, result));
        this._log('cmd', `${method} (${Date.now() - started}ms)`);
      } catch (err) {
        this._sendRaw(buildResponseError(id, err));
        this._log('error', `${method} failed: ${err?.message || String(err)}`);
      }
    }
  }
}
