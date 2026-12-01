import { ERROR_CODES, PaxError } from './protocol.js';

export class CdpManager {
  constructor() {
    /** @type {Map<number, { protocolVersion: string, attachedAt: number }>} */
    this.attached = new Map();
    this._eventListeners = new Set();
    this._detachListeners = new Set();

    // Register MV3 debugger event listeners synchronously at top-level instantiation
    chrome.debugger.onEvent.addListener((source, method, params) => {
      const tabId = source?.tabId;
      for (const fn of this._eventListeners) {
        try {
          fn({ tabId, method, params: params || {} });
        } catch {
          // Isolate listener errors
        }
      }
    });

    chrome.debugger.onDetach.addListener((source, reason) => {
      const tabId = source?.tabId;
      if (typeof tabId === 'number') {
        this.attached.delete(tabId);
      }
      for (const fn of this._detachListeners) {
        try {
          fn({ tabId, reason });
        } catch {
          // Isolate listener errors
        }
      }
    });

    chrome.tabs.onRemoved.addListener((tabId) => {
      this.attached.delete(tabId);
    });
  }

  onEvent(fn) {
    this._eventListeners.add(fn);
    return () => this._eventListeners.delete(fn);
  }

  onDetach(fn) {
    this._detachListeners.add(fn);
    return () => this._detachListeners.delete(fn);
  }

  isAttached(tabId) {
    return this.attached.has(tabId);
  }

  listAttached() {
    return Array.from(this.attached.entries()).map(([tabId, info]) => ({
      tabId,
      protocolVersion: info.protocolVersion,
      attachedAt: info.attachedAt,
    }));
  }

  async attach(tabId, protocolVersion = '1.3') {
    if (typeof tabId !== 'number' || Number.isNaN(tabId)) {
      throw new PaxError(ERROR_CODES.INVALID_PARAMS, 'cdp.attach requires a numeric tabId');
    }

    if (this.attached.has(tabId)) {
      return { tabId, alreadyAttached: true, ...this.attached.get(tabId) };
    }

    try {
      await chrome.debugger.attach({ tabId }, protocolVersion);
      const record = { protocolVersion, attachedAt: Date.now() };
      this.attached.set(tabId, record);
      return { tabId, alreadyAttached: false, ...record };
    } catch (err) {
      const msg = err?.message || String(err);
      if (msg.includes('Another debugger is already attached')) {
        // Reconcile if this extension already holds the session after a service worker restart
        const targets = await this.getTargets();
        const target = targets.find((t) => t.tabId === tabId && t.attached);
        if (target) {
          const record = { protocolVersion, attachedAt: Date.now() };
          this.attached.set(tabId, record);
          return { tabId, alreadyAttached: true, ...record };
        }
      }
      throw new PaxError(ERROR_CODES.CDP_ERROR, `Failed to attach debugger to tab ${tabId}: ${msg}`);
    }
  }

  async detach(tabId) {
    if (typeof tabId !== 'number' || Number.isNaN(tabId)) {
      throw new PaxError(ERROR_CODES.INVALID_PARAMS, 'cdp.detach requires a numeric tabId');
    }
    try {
      await chrome.debugger.detach({ tabId });
      this.attached.delete(tabId);
      return { tabId, detached: true };
    } catch (err) {
      this.attached.delete(tabId);
      const msg = err?.message || String(err);
      if (msg.includes('Debugger is not attached')) {
        return { tabId, detached: false, reason: 'not_attached' };
      }
      throw new PaxError(ERROR_CODES.CDP_ERROR, `Failed to detach debugger from tab ${tabId}: ${msg}`);
    }
  }

  async detachAll() {
    const ids = Array.from(this.attached.keys());
    const results = [];
    for (const tabId of ids) {
      results.push(await this.detach(tabId));
    }
    return results;
  }

  async sendCommand(tabId, cdpMethod, cdpParams = {}, { autoAttach = true } = {}) {
    if (!cdpMethod || typeof cdpMethod !== 'string') {
      throw new PaxError(ERROR_CODES.INVALID_PARAMS, 'cdp.send requires a non-empty cdpMethod');
    }
    if (autoAttach && !this.attached.has(tabId)) {
      await this.attach(tabId);
    }

    try {
      const result = await chrome.debugger.sendCommand({ tabId }, cdpMethod, cdpParams);
      return result ?? {};
    } catch (err) {
      const msg = err?.message || String(err);
      // If service worker restarted and Chrome actually detached, retry once when autoAttach is enabled
      if (autoAttach && msg.includes('Debugger is not attached')) {
        this.attached.delete(tabId);
        await this.attach(tabId);
        try {
          const retryResult = await chrome.debugger.sendCommand({ tabId }, cdpMethod, cdpParams);
          return retryResult ?? {};
        } catch (retryErr) {
          throw new PaxError(
            ERROR_CODES.CDP_ERROR,
            `CDP ${cdpMethod} failed on tab ${tabId}: ${retryErr?.message || String(retryErr)}`
          );
        }
      }
      throw new PaxError(ERROR_CODES.CDP_ERROR, `CDP ${cdpMethod} failed on tab ${tabId}: ${msg}`);
    }
  }

  async getTargets() {
    const targets = await chrome.debugger.getTargets();
    return targets.map((t) => ({
      id: t.id,
      type: t.type,
      title: t.title,
      url: t.url,
      tabId: t.tabId,
      attached: t.attached,
    }));
  }
}
