const DEFAULT_STORAGE_KEY = 'paxSidePanelConversation';
const DEFAULT_MAX_MESSAGES = 200;

function generateMessageId(prefix = 'msg') {
  const rand = Math.random().toString(36).slice(2, 8);
  return `${prefix}-${Date.now().toString(36)}-${rand}`;
}

function getDefaultStorage() {
  if (typeof chrome !== 'undefined' && chrome.storage?.local) {
    return chrome.storage.local;
  }
  return null;
}

/**
 * Unified conversation store shared across turn-based text and Gemini Live voice modes.
 */
export class ConversationStore {
  constructor({
    storage = getDefaultStorage(),
    storageKey = DEFAULT_STORAGE_KEY,
    maxMessages = DEFAULT_MAX_MESSAGES,
    onChange = null,
  } = {}) {
    this.storage = storage;
    this.storageKey = storageKey;
    this.maxMessages = maxMessages;
    this.onChange = onChange;

    this.sessionId = generateMessageId('browser');
    this.messages = [];
    this._activeLiveIds = {
      user: null,
      assistant: null,
    };
  }

  _notify() {
    if (typeof this.onChange === 'function') {
      try {
        this.onChange(this.getMessages());
      } catch {
        // Isolate subscriber errors
      }
    }
  }

  async load() {
    if (!this.storage) return this.messages;
    try {
      const data = await this.storage.get(this.storageKey);
      const saved = data?.[this.storageKey];
      if (saved && Array.isArray(saved.messages)) {
        this.messages = saved.messages.slice(-this.maxMessages);
        if (saved.sessionId) {
          this.sessionId = String(saved.sessionId);
        }
      }
    } catch {
      // Non-fatal storage read error
    }
    this._notify();
    return this.messages;
  }

  async save() {
    if (!this.storage) return;
    try {
      await this.storage.set({
        [this.storageKey]: {
          sessionId: this.sessionId,
          messages: this.messages.slice(-this.maxMessages),
        },
      });
    } catch {
      // Non-fatal storage write error
    }
  }

  getMessages() {
    return this.messages.slice();
  }

  addMessage(msg) {
    const entry = {
      id: msg.id || generateMessageId(msg.role || 'msg'),
      role: msg.role || 'system', // 'user' | 'assistant' | 'tool' | 'fleet_update' | 'system'
      mode: msg.mode || 'text', // 'text' | 'voice' | 'system'
      text: typeof msg.text === 'string' ? msg.text : '',
      ts: typeof msg.ts === 'number' ? msg.ts : Date.now(),
      synced: Boolean(msg.synced),
      ...(msg.status ? { status: msg.status } : {}),
      ...(msg.toolName ? { toolName: msg.toolName } : {}),
      ...(msg.toolArgs !== undefined ? { toolArgs: msg.toolArgs } : {}),
      ...(msg.toolResult !== undefined ? { toolResult: msg.toolResult } : {}),
      ...(msg.isError !== undefined ? { isError: Boolean(msg.isError) } : {}),
      ...(Array.isArray(msg.attachments) && msg.attachments.length > 0
        ? { attachments: msg.attachments }
        : {}),
      ...(msg.meta ? { meta: msg.meta } : {}),
    };

    this.messages.push(entry);
    if (this.messages.length > this.maxMessages) {
      this.messages = this.messages.slice(-this.maxMessages);
    }
    this._notify();
    return entry;
  }

  updateMessage(id, patch) {
    const idx = this.messages.findIndex((m) => m.id === id);
    if (idx === -1) return null;
    this.messages[idx] = { ...this.messages[idx], ...patch };
    this._notify();
    return this.messages[idx];
  }

  /**
   * Append incremental transcription text during a Gemini Live voice turn.
   * Keeps one cohesive bubble per active user or assistant utterance and finalizes
   * the opposite speaker automatically on speaker switch.
   */
  appendLiveTranscript(role, deltaText) {
    if (role !== 'user' && role !== 'assistant') return null;
    const chunk = typeof deltaText === 'string' ? deltaText : '';
    if (!chunk) return null;

    const otherRole = role === 'user' ? 'assistant' : 'user';
    if (this._activeLiveIds[otherRole]) {
      this._activeLiveIds[otherRole] = null;
    }

    const activeId = this._activeLiveIds[role];
    if (activeId) {
      const existing = this.messages.find((m) => m.id === activeId);
      if (existing) {
        const needsSpace =
          existing.text.length > 0 &&
          !/\s$/.test(existing.text) &&
          !/^[\s.,!?;:'")\]}]/.test(chunk);
        const merged = needsSpace ? `${existing.text} ${chunk}` : `${existing.text}${chunk}`;
        return this.updateMessage(activeId, {
          text: merged,
          ts: Date.now(),
          synced: false,
        });
      }
    }

    const created = this.addMessage({
      role,
      mode: 'voice',
      text: chunk.trimStart(),
      synced: false,
    });
    this._activeLiveIds[role] = created.id;
    return created;
  }

  /**
   * Finalize in-progress live voice transcript turn(s) on turnComplete, interruption, or voice stop.
   * Returns newly completed unsynced turns ready for `/api/v1/context/turns`.
   */
  finalizeLiveTurn(role = null) {
    const rolesToFinalize = role ? [role] : ['user', 'assistant'];
    const finalized = [];
    for (const r of rolesToFinalize) {
      const id = this._activeLiveIds[r];
      if (!id) continue;
      this._activeLiveIds[r] = null;
      const msg = this.messages.find((m) => m.id === id);
      if (msg && msg.text.trim()) {
        msg.text = msg.text.trim();
        finalized.push(msg);
      }
    }
    if (finalized.length > 0) {
      this._notify();
    }
    return finalized;
  }

  markTurnsSynced(ids = []) {
    const idSet = new Set(ids);
    let changed = false;
    for (const m of this.messages) {
      if (idSet.has(m.id) && !m.synced) {
        m.synced = true;
        changed = true;
      }
    }
    if (changed) this._notify();
  }

  getUnsyncedTurns() {
    return this.messages.filter(
      (m) => (m.role === 'user' || m.role === 'assistant') && !m.synced && m.text.trim().length > 0
    );
  }

  /**
   * Build Gemini `contents` / `clientContent.turns` array from the unified timeline,
   * preserving seamless Text <-> Voice <-> Text history and merging consecutive same-role turns.
   */
  toGeminiHistory({ maxTurns = 24 } = {}) {
    const rawTurns = [];
    for (const msg of this.messages) {
      if (msg.role === 'user' && msg.text.trim()) {
        rawTurns.push({ role: 'user', text: msg.text.trim() });
      } else if (msg.role === 'assistant' && msg.text.trim()) {
        rawTurns.push({ role: 'model', text: msg.text.trim() });
      } else if (msg.role === 'fleet_update' && msg.text.trim()) {
        rawTurns.push({ role: 'user', text: `[Fleet update]: ${msg.text.trim()}` });
      }
    }

    const recent = rawTurns.slice(-maxTurns);
    const merged = [];
    for (const turn of recent) {
      const prev = merged[merged.length - 1];
      if (prev && prev.role === turn.role) {
        prev.parts[0].text += `\n\n${turn.text}`;
      } else {
        merged.push({
          role: turn.role,
          parts: [{ text: turn.text }],
        });
      }
    }
    return merged;
  }

  async clear() {
    this.messages = [];
    this._activeLiveIds = { user: null, assistant: null };
    this.sessionId = generateMessageId('browser');
    this._notify();
    await this.save();
  }
}
