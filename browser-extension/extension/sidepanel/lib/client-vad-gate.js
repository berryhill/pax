/**
 * Deterministic Client-Side VAD Silence Gate for 16 kHz mono Int16 PCM streams.
 *
 * Mirrors PaxCore's `ClientVadGate` on iOS: forwards PCM chunks during active speech
 * and a short hangover tail, then emits a single `send_audio_stream_end` directive
 * and suppresses silent frames until speech resumes.
 */

export const DEFAULT_VAD_RMS_THRESHOLD = 0.015;
export const DEFAULT_VAD_HANGOVER_MS = 3500;

/**
 * Compute normalized [0, 1] RMS energy of an Int16Array PCM frame.
 */
export function computePcm16Rms(int16) {
  if (!int16 || int16.length === 0) return 0;
  let sumSq = 0;
  for (let i = 0; i < int16.length; i += 1) {
    const sample = int16[i] / 32768;
    sumSq += sample * sample;
  }
  return Math.sqrt(sumSq / int16.length);
}

export class ClientVadGate {
  constructor({
    enabled = true,
    rmsThreshold = DEFAULT_VAD_RMS_THRESHOLD,
    hangoverMs = DEFAULT_VAD_HANGOVER_MS,
  } = {}) {
    this.enabled = Boolean(enabled);
    this.rmsThreshold = rmsThreshold;
    this.hangoverMs = hangoverMs;
    this.reset();
  }

  reset() {
    this._speaking = false;
    this._lastVoiceMs = null;
    this._streamEndedSent = false;
  }

  setEnabled(enabled) {
    this.enabled = Boolean(enabled);
    this.reset();
  }

  /**
   * Evaluate one PCM chunk at timestamp `nowMs`.
   * Returns one of:
   *  - `{ action: 'send_audio', rms }`
   *  - `{ action: 'send_audio_stream_end', rms }`
   *  - `{ action: 'suppress', rms }`
   */
  process(int16, nowMs = Date.now()) {
    const rms = computePcm16Rms(int16);
    if (!this.enabled) {
      return { action: 'send_audio', rms };
    }

    if (rms >= this.rmsThreshold) {
      this._speaking = true;
      this._lastVoiceMs = nowMs;
      this._streamEndedSent = false;
      return { action: 'send_audio', rms };
    }

    if (this._speaking && this._lastVoiceMs !== null) {
      if (nowMs - this._lastVoiceMs < this.hangoverMs) {
        return { action: 'send_audio', rms };
      }
      this._speaking = false;
      if (!this._streamEndedSent) {
        this._streamEndedSent = true;
        return { action: 'send_audio_stream_end', rms };
      }
    }

    return { action: 'suppress', rms };
  }
}
