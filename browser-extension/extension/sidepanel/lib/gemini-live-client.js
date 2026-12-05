export const GEMINI_LIVE_WS_ENDPOINT =
  'wss://generativelanguage.googleapis.com/ws/google.ai.generativelanguage.v1beta.GenerativeService.BidiGenerateContent';

export const GEMINI_LIVE_CONSTRAINED_WS_ENDPOINT =
  'wss://generativelanguage.googleapis.com/ws/google.ai.generativelanguage.v1alpha.GenerativeService.BidiGenerateContentConstrained';

export const DEFAULT_LIVE_MODEL = 'gemini-4-live';
export const DEFAULT_LIVE_VOICE = 'Kore';

export const LIVE_MODEL_PRESETS = Object.freeze([
  'gemini-4-live',
  'gemini-3.1-flash-live-preview',
  'gemini-2.5-flash-native-audio-preview-12-2025',
]);

export const VOICE_PRESETS = Object.freeze([
  'Kore',
  'Aoede',
  'Puck',
  'Charon',
  'Fenrir',
  'Zephyr',
  'Leda',
  'Orus',
]);

export const LIVE_INPUT_SAMPLE_RATE = 16000;
export const LIVE_OUTPUT_SAMPLE_RATE = 24000;

/**
 * Linearly resample a mono Float32Array from inputRate to outputRate.
 */
export function resampleFloat32(samples, inputRate, outputRate) {
  if (!samples || samples.length === 0) return new Float32Array(0);
  if (!inputRate || !outputRate || inputRate === outputRate) {
    return new Float32Array(samples);
  }
  const ratio = inputRate / outputRate;
  const outLength = Math.max(1, Math.floor(samples.length / ratio));
  const out = new Float32Array(outLength);
  for (let i = 0; i < outLength; i += 1) {
    const srcIdx = i * ratio;
    const i0 = Math.floor(srcIdx);
    const i1 = Math.min(i0 + 1, samples.length - 1);
    const frac = srcIdx - i0;
    out[i] = samples[i0] + (samples[i1] - samples[i0]) * frac;
  }
  return out;
}

/**
 * Convert Float32 PCM [-1.0, 1.0] to little-endian Int16Array.
 */
export function float32ToInt16Pcm(float32) {
  const out = new Int16Array(float32.length);
  for (let i = 0; i < float32.length; i += 1) {
    const s = Math.max(-1, Math.min(1, float32[i]));
    out[i] = s < 0 ? Math.round(s * 0x8000) : Math.round(s * 0x7fff);
  }
  return out;
}

/**
 * Convert Int16Array PCM to Float32Array [-1.0, 1.0] for Web Audio playback.
 */
export function int16ToFloat32(int16) {
  const out = new Float32Array(int16.length);
  for (let i = 0; i < int16.length; i += 1) {
    out[i] = int16[i] / 0x8000;
  }
  return out;
}

/**
 * Encode Int16Array (little-endian PCM bytes) to base64.
 * Works identically in Chrome MV3 and Node 22+.
 */
export function int16ToBase64(int16) {
  const bytes = new Uint8Array(int16.buffer, int16.byteOffset, int16.byteLength);
  if (typeof Buffer !== 'undefined' && typeof globalThis.btoa !== 'function') {
    return Buffer.from(bytes.buffer, bytes.byteOffset, bytes.byteLength).toString('base64');
  }
  const chunkSize = 0x8000;
  const parts = [];
  for (let i = 0; i < bytes.length; i += chunkSize) {
    parts.push(String.fromCharCode(...bytes.subarray(i, i + chunkSize)));
  }
  return btoa(parts.join(''));
}

/**
 * Decode base64 little-endian 16-bit PCM into Int16Array.
 * Works identically in Chrome MV3 and Node 22+.
 */
export function base64ToInt16(base64) {
  if (!base64) return new Int16Array(0);
  let bytes;
  if (typeof Buffer !== 'undefined' && typeof globalThis.atob !== 'function') {
    const buf = Buffer.from(base64, 'base64');
    bytes = new Uint8Array(buf.buffer, buf.byteOffset, buf.byteLength);
  } else {
    const binary = atob(base64);
    bytes = new Uint8Array(binary.length);
    for (let i = 0; i < binary.length; i += 1) {
      bytes[i] = binary.charCodeAt(i);
    }
  }
  const sampleCount = Math.floor(bytes.byteLength / 2);
  const view = new DataView(bytes.buffer, bytes.byteOffset, sampleCount * 2);
  const out = new Int16Array(sampleCount);
  for (let i = 0; i < sampleCount; i += 1) {
    out[i] = view.getInt16(i * 2, true);
  }
  return out;
}

/**
 * Embed recent conversation history into a Gemini Live system instruction so
 * `gemini-3.1-flash-live-preview` (and 2.5 native audio) immediately knows the
 * active text thread without sending a post-setup `clientContent` frame that 3.1 rejects.
 */
export function appendHistoryToLiveSystemInstruction(systemInstruction, historyTurns = []) {
  const base = String(systemInstruction || '').trim();
  const validLines = [];

  for (const turn of Array.isArray(historyTurns) ? historyTurns : []) {
    if (!turn || !Array.isArray(turn.parts)) continue;
    const text = turn.parts
      .filter((p) => p && typeof p.text === 'string' && p.text.trim())
      .map((p) => p.text.trim())
      .join(' ')
      .trim();
    if (!text) continue;
    const label = turn.role === 'model' ? 'Pax' : 'User';
    validLines.push(`${label}: ${text.slice(0, 600)}`);
  }

  if (validLines.length === 0) return base;

  const historyBlock = [
    '## Recent Conversation Context (continuing seamlessly from the chat thread)',
    ...validLines.slice(-16),
  ].join('\n');

  return base ? `${base}\n\n${historyBlock}` : historyBlock;
}

/**
 * Build the initial Gemini Live `setup` message payload matching Android's proven
 * `GeminiLiveSession.kt` schema for `gemini-3.1-flash-live-preview` & 2.5 native audio.
 */
export function buildLiveSetupPayload({
  model = DEFAULT_LIVE_MODEL,
  voiceName = DEFAULT_LIVE_VOICE,
  systemInstruction = '',
  tools = [],
  historyTurns = [],
} = {}) {
  const cleanModel = String(model || DEFAULT_LIVE_MODEL)
    .trim()
    .replace(/^models\//, '');
  const cleanVoice = String(voiceName || DEFAULT_LIVE_VOICE).trim() || DEFAULT_LIVE_VOICE;

  const setup = {
    model: `models/${cleanModel}`,
    generationConfig: {
      responseModalities: ['AUDIO'],
      speechConfig: {
        voiceConfig: {
          prebuiltVoiceConfig: {
            voiceName: cleanVoice,
          },
        },
      },
    },
    inputAudioTranscription: {},
    outputAudioTranscription: {},
    realtimeInputConfig: {
      automaticActivityDetection: {
        disabled: false,
        startOfSpeechSensitivity: 'START_SENSITIVITY_LOW',
        endOfSpeechSensitivity: 'END_SENSITIVITY_LOW',
        prefixPaddingMs: 150,
        silenceDurationMs: 1000,
      },
      turnCoverage: 'TURN_INCLUDES_ONLY_ACTIVITY',
    },
  };

  const fullInstruction = appendHistoryToLiveSystemInstruction(systemInstruction, historyTurns);
  if (fullInstruction) {
    setup.systemInstruction = {
      parts: [{ text: fullInstruction }],
    };
  }

  if (Array.isArray(tools) && tools.length > 0) {
    setup.tools = tools;
  }

  return { setup };
}

async function decodeWsDataToString(data) {
  if (typeof data === 'string') return data;
  if (typeof Blob !== 'undefined' && data instanceof Blob) {
    return await data.text();
  }
  if (data instanceof ArrayBuffer) {
    return new TextDecoder().decode(new Uint8Array(data));
  }
  if (ArrayBuffer.isView(data)) {
    return new TextDecoder().decode(
      new Uint8Array(data.buffer, data.byteOffset, data.byteLength)
    );
  }
  return String(data ?? '');
}

function normalizeToolResponseObj(result) {
  if (result && typeof result === 'object' && !Array.isArray(result)) {
    return result;
  }
  return { result: result === undefined ? null : result };
}

/**
 * Pure browser/Node Gemini Live (`BidiGenerateContent`) WebSocket client.
 * Handles setup handshake, history seeding, 16 kHz PCM streaming, 24 kHz audio callbacks,
 * input/output transcriptions, barge-in interruptions, mid-call text injection, and async tool calls.
 */
export class GeminiLiveClient {
  constructor({
    WebSocketImpl = globalThis.WebSocket,
    endpoint = GEMINI_LIVE_WS_ENDPOINT,
    onStateChange = null,
    onAudioChunk = null,
    onInputTranscription = null,
    onOutputTranscription = null,
    onInterrupted = null,
    onTurnComplete = null,
    onToolCall = null,
    onToolCallCancellation = null,
    onGoAway = null,
    onError = null,
    onClose = null,
  } = {}) {
    this.WebSocketImpl = WebSocketImpl;
    this.endpoint = endpoint;

    this.onStateChange = onStateChange;
    this.onAudioChunk = onAudioChunk;
    this.onInputTranscription = onInputTranscription;
    this.onOutputTranscription = onOutputTranscription;
    this.onInterrupted = onInterrupted;
    this.onTurnComplete = onTurnComplete;
    this.onToolCall = onToolCall;
    this.onToolCallCancellation = onToolCallCancellation;
    this.onGoAway = onGoAway;
    this.onError = onError;
    this.onClose = onClose;

    this.state = 'idle'; // 'idle' | 'connecting' | 'active' | 'closing' | 'error'
    this._ws = null;
    this._intentionalClose = false;
    this._setupResolver = null;
    this._setupRejecter = null;
    this._setupTimer = null;
    this._inboundChain = Promise.resolve();
  }

  get isActive() {
    return this.state === 'active' && Boolean(this._ws) && this._ws.readyState === 1;
  }

  _setState(next) {
    if (this.state === next) return;
    this.state = next;
    if (typeof this.onStateChange === 'function') {
      try {
        this.onStateChange(next);
      } catch {
        // Isolate subscriber errors
      }
    }
  }

  _sendJson(obj) {
    if (!this._ws || this._ws.readyState !== 1) return false;
    this._ws.send(JSON.stringify(obj));
    return true;
  }

  /**
   * Open the Gemini Live WebSocket, send `setup`, await `setupComplete`,
   * and optionally seed recent conversation history via `clientContent` (`turnComplete: false`).
   *
   * Supports both BYOK (`apiKey`) and Managed Cloud constrained ephemeral tokens
   * (`ephemeralWsUrl` or `ephemeralToken`).
   */
  async connect({
    apiKey = '',
    ephemeralWsUrl = '',
    ephemeralToken = '',
    model = DEFAULT_LIVE_MODEL,
    voiceName = DEFAULT_LIVE_VOICE,
    systemInstruction = '',
    tools = [],
    historyTurns = [],
    setupTimeoutMs = 12000,
  }) {
    const trimmedWsUrl = String(ephemeralWsUrl || '').trim();
    const trimmedEphToken = String(ephemeralToken || '').trim();
    const trimmedKey = String(apiKey || '').trim();

    let url = '';
    if (trimmedWsUrl) {
      url = trimmedWsUrl;
    } else if (trimmedEphToken) {
      url = `${GEMINI_LIVE_CONSTRAINED_WS_ENDPOINT}?access_token=${encodeURIComponent(trimmedEphToken)}`;
    } else if (trimmedKey) {
      url = `${this.endpoint}?key=${encodeURIComponent(trimmedKey)}`;
    } else {
      throw new Error('Gemini API key or managed ephemeral token is required for Live voice.');
    }

    if (this._ws) {
      this.close();
    }

    this._intentionalClose = false;
    this._inboundChain = Promise.resolve();
    this._setState('connecting');

    const setupPayload = buildLiveSetupPayload({
      model,
      voiceName,
      systemInstruction,
      tools,
      historyTurns,
    });

    const ws = new this.WebSocketImpl(url);
    this._ws = ws;

    const setupCompletePromise = new Promise((resolve, reject) => {
      this._setupResolver = resolve;
      this._setupRejecter = reject;
      this._setupTimer = setTimeout(() => {
        this._clearSetupWaiters();
        reject(new Error(`Gemini Live setup timed out after ${setupTimeoutMs}ms`));
      }, setupTimeoutMs);
    });

    ws.addEventListener('open', () => {
      if (this._ws !== ws) return;
      try {
        this._sendJson(setupPayload);
      } catch (err) {
        this._rejectSetup(err);
      }
    });

    ws.addEventListener('message', (evt) => {
      if (this._ws !== ws) return;
      // Preserve strict arrival ordering even when evt.data is an async Blob
      this._inboundChain = this._inboundChain
        .then(async () => {
          if (this._ws !== ws) return;
          const raw = await decodeWsDataToString(evt.data);
          this._handleServerMessage(raw);
        })
        .catch((err) => {
          this._emitError(err);
        });
    });

    ws.addEventListener('error', () => {
      if (this._ws !== ws) return;
      const err = new Error('Gemini Live WebSocket connection error');
      this._rejectSetup(err);
      if (!this._intentionalClose) {
        this._emitError(err);
      }
    });

    ws.addEventListener('close', (evt) => {
      if (this._ws !== ws) return;
      const code = evt?.code ?? 1000;
      const reason = evt?.reason || '';
      const wasIntentional = this._intentionalClose;
      this._ws = null;

      if (this._setupRejecter) {
        const msg = reason
          ? `Gemini Live closed during setup (code ${code}): ${reason}`
          : `Gemini Live closed during setup (code ${code})`;
        this._rejectSetup(new Error(msg));
      }

      this._setState('idle');
      if (typeof this.onClose === 'function') {
        try {
          this.onClose({ code, reason, intentional: wasIntentional });
        } catch {
          // Isolate callback errors
        }
      }
    });

    try {
      await setupCompletePromise;
      this._setState('active');
      return true;
    } catch (err) {
      this._setState('error');
      this.close();
      throw err;
    }
  }

  _clearSetupWaiters() {
    if (this._setupTimer !== null) {
      clearTimeout(this._setupTimer);
      this._setupTimer = null;
    }
    this._setupResolver = null;
    this._setupRejecter = null;
  }

  _resolveSetup() {
    const fn = this._setupResolver;
    this._clearSetupWaiters();
    if (fn) fn(true);
  }

  _rejectSetup(err) {
    const fn = this._setupRejecter;
    this._clearSetupWaiters();
    if (fn) fn(err);
  }

  _emitError(err) {
    if (typeof this.onError === 'function') {
      try {
        this.onError(err);
      } catch {
        // Isolate callback errors
      }
    }
  }

  /**
   * Seed existing text turns into the active Live session without triggering a model reply.
   */
  seedHistory(turns) {
    if (!Array.isArray(turns) || turns.length === 0) return false;
    const validTurns = turns
      .filter((t) => t && (t.role === 'user' || t.role === 'model') && Array.isArray(t.parts) && t.parts.length > 0)
      .map((t) => ({
        role: t.role,
        parts: t.parts
          .filter((p) => p && typeof p.text === 'string' && p.text.trim())
          .map((p) => ({ text: p.text.trim() })),
      }))
      .filter((t) => t.parts.length > 0);

    if (validTurns.length === 0) return false;

    return this._sendJson({
      clientContent: {
        turns: validTurns,
        turnComplete: false,
      },
    });
  }

  /**
   * Stream a 16 kHz mono 16-bit PCM base64 audio chunk to Gemini Live.
   * Uses `realtimeInput.audio` (matching Android GeminiLiveSession.kt) so
   * `gemini-3.1-flash-live-preview` never drops the socket with 1007 on deprecated `mediaChunks`.
   */
  sendAudioPcmBase64(base64Pcm) {
    if (!this.isActive || !base64Pcm) return false;
    return this._sendJson({
      realtimeInput: {
        audio: {
          mimeType: `audio/pcm;rate=${LIVE_INPUT_SAMPLE_RATE}`,
          data: base64Pcm,
        },
      },
    });
  }

  /**
   * Stream an Int16Array 16 kHz PCM buffer to Gemini Live.
   */
  sendAudioPcmInt16(int16Array) {
    if (!this.isActive || !int16Array || int16Array.length === 0) return false;
    return this.sendAudioPcmBase64(int16ToBase64(int16Array));
  }

  /**
   * Signal end-of-speech pause so Gemini Live stops billing silent audio frames
   * while keeping the full-duplex session open (Client VAD silence gating).
   */
  sendAudioStreamEnd() {
    if (!this.isActive) return false;
    return this._sendJson({
      realtimeInput: {
        audioStreamEnd: true,
      },
    });
  }

  /**
   * Inject typed user text (or spontaneous fleet update) into an active Gemini Live session.
   * Uses `realtimeInput.text` (matching Android GeminiLiveSession.kt) for Gemini 3.1 compatibility.
   */
  sendText(text) {
    const clean = String(text || '').trim();
    if (!this.isActive || !clean) return false;
    return this._sendJson({
      realtimeInput: {
        text: clean,
      },
    });
  }

  /**
   * Stream a single JPEG/PNG image frame into the active Gemini Live session.
   * Uses `realtimeInput.video` (matching Android GeminiLiveSession.kt) so
   * `gemini-3.1-flash-live-preview` accepts multimodal visual frames cleanly.
   */
  sendImageFrame(mimeType, base64Data) {
    if (!this.isActive || typeof base64Data !== 'string' || !base64Data) return false;
    const cleanMime = typeof mimeType === 'string' && mimeType.startsWith('image/') ? mimeType : 'image/jpeg';
    return this._sendJson({
      realtimeInput: {
        video: {
          mimeType: cleanMime,
          data: base64Data,
        },
      },
    });
  }

  /**
   * Send function tool execution responses back to Gemini Live.
   */
  sendToolResponses(functionResponses) {
    if (!this.isActive || !Array.isArray(functionResponses) || functionResponses.length === 0) {
      return false;
    }
    return this._sendJson({
      toolResponse: {
        functionResponses,
      },
    });
  }

  _handleServerMessage(raw) {
    let msg;
    try {
      msg = JSON.parse(raw);
    } catch {
      return;
    }
    if (!msg || typeof msg !== 'object') return;

    if ('setupComplete' in msg) {
      this._resolveSetup();
      return;
    }

    if (msg.serverContent) {
      this._handleServerContent(msg.serverContent);
      return;
    }

    if (msg.toolCall) {
      this._handleToolCall(msg.toolCall);
      return;
    }

    if (msg.toolCallCancellation) {
      if (typeof this.onToolCallCancellation === 'function') {
        try {
          this.onToolCallCancellation(msg.toolCallCancellation);
        } catch {
          // Ignore callback errors
        }
      }
      return;
    }

    if (msg.goAway) {
      if (typeof this.onGoAway === 'function') {
        try {
          this.onGoAway(msg.goAway);
        } catch {
          // Ignore callback errors
        }
      }
    }
  }

  _handleServerContent(sc) {
    if (sc.inputTranscription?.text && typeof this.onInputTranscription === 'function') {
      try {
        this.onInputTranscription(sc.inputTranscription.text);
      } catch {
        // Isolate callback error
      }
    }

    if (sc.outputTranscription?.text && typeof this.onOutputTranscription === 'function') {
      try {
        this.onOutputTranscription(sc.outputTranscription.text);
      } catch {
        // Isolate callback error
      }
    }

    if (sc.interrupted === true) {
      if (typeof this.onInterrupted === 'function') {
        try {
          this.onInterrupted();
        } catch {
          // Isolate callback error
        }
      }
    } else if (Array.isArray(sc.modelTurn?.parts)) {
      for (const part of sc.modelTurn.parts) {
        const inline = part?.inlineData;
        if (inline?.data && typeof inline.mimeType === 'string' && inline.mimeType.startsWith('audio/pcm')) {
          if (typeof this.onAudioChunk === 'function') {
            try {
              this.onAudioChunk(inline.data, inline.mimeType);
            } catch {
              // Isolate callback error
            }
          }
        }
      }
    }

    if (sc.turnComplete === true && typeof this.onTurnComplete === 'function') {
      try {
        this.onTurnComplete();
      } catch {
        // Isolate callback error
      }
    }
  }

  _handleToolCall(toolCall) {
    const calls = Array.isArray(toolCall?.functionCalls) ? toolCall.functionCalls : [];
    for (const call of calls) {
      // Execute each tool call asynchronously so audio playback and barge-in never stall
      (async () => {
        const id = String(call.id || '');
        const name = String(call.name || '');
        const args = call.args && typeof call.args === 'object' ? call.args : {};
        try {
          if (typeof this.onToolCall !== 'function') {
            throw new Error(`No tool executor registered for '${name}'`);
          }
          const execResult = await this.onToolCall({ id, name, args });
          if (!this.isActive) return;
          let response = normalizeToolResponseObj(
            execResult?.response !== undefined ? execResult.response : execResult
          );
          const frames = Array.isArray(execResult?.images)
            ? execResult.images.filter(
                (img) =>
                  img &&
                  typeof img.mimeType === 'string' &&
                  img.mimeType.startsWith('image/') &&
                  typeof img.data === 'string' &&
                  img.data.length > 0
              )
            : [];
          if (typeof response?.dataUrl === 'string') {
            const match = response.dataUrl.match(/^data:(image\/[a-zA-Z0-9.+-]+);base64,(.+)$/);
            if (match) {
              frames.push({ mimeType: match[1], data: match[2] });
              const { dataUrl: _omitted, ...rest } = response;
              response = { ...rest, imageAttached: true };
            }
          }
          for (const frame of frames) {
            this.sendImageFrame(frame.mimeType, frame.data);
          }
          this.sendToolResponses([{ id, name, response }]);
        } catch (err) {
          if (!this.isActive) return;
          this.sendToolResponses([
            {
              id,
              name,
              response: { error: err?.message || String(err) },
            },
          ]);
        }
      })();
    }
  }

  close() {
    this._intentionalClose = true;
    this._clearSetupWaiters();
    const ws = this._ws;
    this._ws = null;
    if (ws) {
      this._setState('closing');
      try {
        if (ws.readyState === 0 || ws.readyState === 1) {
          ws.close(1000, 'Client closing');
        }
      } catch {
        // Ignore close errors
      }
    }
    this._setState('idle');
  }
}
