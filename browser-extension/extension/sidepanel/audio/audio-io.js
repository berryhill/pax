import {
  LIVE_OUTPUT_SAMPLE_RATE,
  base64ToInt16,
  int16ToFloat32,
} from '../lib/gemini-live-client.js';

function isPermissionError(err) {
  const name = err?.name || '';
  const msg = String(err?.message || '').toLowerCase();
  return (
    name === 'NotAllowedError' ||
    name === 'PermissionDeniedError' ||
    name === 'SecurityError' ||
    msg.includes('permission') ||
    msg.includes('not allowed') ||
    msg.includes('dismissed')
  );
}

/**
 * Captures browser microphone audio via AudioWorklet with AEC/NS/AGC enabled,
 * downsampled to 16 kHz mono Int16 PCM chunks (~100ms each).
 */
export class MicCapture {
  constructor({ onPcmChunk = null, onLevel = null } = {}) {
    this.onPcmChunk = onPcmChunk;
    this.onLevel = onLevel;

    this.muted = false;
    this._stream = null;
    this._audioCtx = null;
    this._sourceNode = null;
    this._workletNode = null;
    this._sinkGain = null;
  }

  async start() {
    if (this._stream) return;

    if (!navigator.mediaDevices?.getUserMedia) {
      throw new Error('Microphone capture is unavailable in this browser context.');
    }

    let stream;
    try {
      stream = await navigator.mediaDevices.getUserMedia({
        audio: {
          echoCancellation: true,
          noiseSuppression: true,
          autoGainControl: true,
          channelCount: 1,
        },
        video: false,
      });
    } catch (err) {
      if (isPermissionError(err)) {
        const permErr = new Error('Microphone permission required for Gemini Live voice.');
        permErr.code = 'MIC_PERMISSION_REQUIRED';
        permErr.cause = err;
        throw permErr;
      }
      throw err;
    }

    this._stream = stream;

    try {
      const AudioCtx = window.AudioContext || window.webkitAudioContext;
      const audioCtx = new AudioCtx();
      if (audioCtx.state === 'suspended') {
        await audioCtx.resume();
      }
      this._audioCtx = audioCtx;

      const workletUrl = chrome.runtime.getURL('sidepanel/audio/pcm-capture-processor.js');
      await audioCtx.audioWorklet.addModule(workletUrl);

      const source = audioCtx.createMediaStreamSource(stream);
      const worklet = new AudioWorkletNode(audioCtx, 'pcm-capture-processor', {
        numberOfInputs: 1,
        numberOfOutputs: 1,
        channelCount: 1,
      });

      worklet.port.onmessage = (event) => {
        const msg = event.data;
        if (!msg || msg.type !== 'pcm' || !msg.buffer) return;
        const int16 = new Int16Array(msg.buffer);
        if (typeof this.onLevel === 'function') {
          try {
            this.onLevel(this.muted ? 0 : Math.min(1, (msg.rms || 0) * 4));
          } catch {
            // Isolate UI callback errors
          }
        }
        if (!this.muted && typeof this.onPcmChunk === 'function') {
          try {
            this.onPcmChunk(int16);
          } catch {
            // Isolate callback errors
          }
        }
      };

      // Route through a zero-gain sink so Chromium always drives the AudioWorklet graph
      const sinkGain = audioCtx.createGain();
      sinkGain.gain.value = 0;

      source.connect(worklet);
      worklet.connect(sinkGain);
      sinkGain.connect(audioCtx.destination);

      this._sourceNode = source;
      this._workletNode = worklet;
      this._sinkGain = sinkGain;

      if (this.muted) {
        worklet.port.postMessage({ type: 'mute', muted: true });
      }
    } catch (err) {
      this.stop();
      throw err;
    }
  }

  setMuted(muted) {
    this.muted = Boolean(muted);
    if (this._workletNode?.port) {
      try {
        this._workletNode.port.postMessage({ type: 'mute', muted: this.muted });
      } catch {
        // Ignore postMessage errors if already stopped
      }
    }
    if (this.muted && typeof this.onLevel === 'function') {
      try {
        this.onLevel(0);
      } catch {
        // Ignore
      }
    }
  }

  stop() {
    if (this._workletNode) {
      try {
        this._workletNode.port.onmessage = null;
        this._workletNode.disconnect();
      } catch {
        // Ignore
      }
      this._workletNode = null;
    }
    if (this._sourceNode) {
      try {
        this._sourceNode.disconnect();
      } catch {
        // Ignore
      }
      this._sourceNode = null;
    }
    if (this._sinkGain) {
      try {
        this._sinkGain.disconnect();
      } catch {
        // Ignore
      }
      this._sinkGain = null;
    }
    if (this._stream) {
      for (const track of this._stream.getTracks()) {
        try {
          track.stop();
        } catch {
          // Ignore
        }
      }
      this._stream = null;
    }
    if (this._audioCtx) {
      const ctx = this._audioCtx;
      this._audioCtx = null;
      ctx.close().catch(() => {});
    }
  }
}

/**
 * Streaming Web Audio playback queue for 24 kHz 16-bit mono PCM chunks from Gemini Live,
 * supporting instant zero-lag flush on barge-in interruption.
 */
export class PcmPlaybackQueue {
  constructor({ sampleRate = LIVE_OUTPUT_SAMPLE_RATE, onSpeakingChange = null } = {}) {
    this.sampleRate = sampleRate;
    this.onSpeakingChange = onSpeakingChange;

    this._audioCtx = null;
    this._nextStartTime = 0;
    this._activeSources = new Set();
    this._isSpeaking = false;
  }

  _setSpeaking(speaking) {
    if (this._isSpeaking === speaking) return;
    this._isSpeaking = speaking;
    if (typeof this.onSpeakingChange === 'function') {
      try {
        this.onSpeakingChange(speaking);
      } catch {
        // Isolate UI errors
      }
    }
  }

  async ensureStarted() {
    if (!this._audioCtx) {
      const AudioCtx = window.AudioContext || window.webkitAudioContext;
      try {
        this._audioCtx = new AudioCtx({ sampleRate: this.sampleRate });
      } catch {
        this._audioCtx = new AudioCtx();
      }
    }
    if (this._audioCtx.state === 'suspended') {
      await this._audioCtx.resume();
    }
  }

  enqueueBase64(base64Pcm) {
    const int16 = base64ToInt16(base64Pcm);
    if (int16.length === 0) return;
    this.enqueueInt16(int16);
  }

  enqueueInt16(int16) {
    if (!int16 || int16.length === 0) return;
    if (!this._audioCtx) {
      const AudioCtx = window.AudioContext || window.webkitAudioContext;
      try {
        this._audioCtx = new AudioCtx({ sampleRate: this.sampleRate });
      } catch {
        this._audioCtx = new AudioCtx();
      }
    }
    if (this._audioCtx.state === 'suspended') {
      this._audioCtx.resume().catch(() => {});
    }

    const float32 = int16ToFloat32(int16);
    const buffer = this._audioCtx.createBuffer(1, float32.length, this.sampleRate);
    buffer.copyToChannel(float32, 0);

    const source = this._audioCtx.createBufferSource();
    source.buffer = buffer;
    source.connect(this._audioCtx.destination);

    const now = this._audioCtx.currentTime;
    const leadSec = 0.04;
    const startAt = Math.max(now + leadSec, this._nextStartTime);
    this._nextStartTime = startAt + buffer.duration;

    this._activeSources.add(source);
    this._setSpeaking(true);

    source.onended = () => {
      this._activeSources.delete(source);
      try {
        source.disconnect();
      } catch {
        // Ignore
      }
      if (this._activeSources.size === 0) {
        this._setSpeaking(false);
      }
    };

    try {
      source.start(startAt);
    } catch {
      this._activeSources.delete(source);
      if (this._activeSources.size === 0) {
        this._setSpeaking(false);
      }
    }
  }

  /**
   * Immediately cancel all scheduled and currently playing audio chunks (barge-in).
   */
  interrupt() {
    for (const source of this._activeSources) {
      source.onended = null;
      try {
        source.stop();
      } catch {
        // Ignore already-stopped sources
      }
      try {
        source.disconnect();
      } catch {
        // Ignore
      }
    }
    this._activeSources.clear();
    this._nextStartTime = 0;
    this._setSpeaking(false);
  }

  close() {
    this.interrupt();
    if (this._audioCtx) {
      const ctx = this._audioCtx;
      this._audioCtx = null;
      ctx.close().catch(() => {});
    }
  }
}
