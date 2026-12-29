/**
 * Screen / window / tab recording controller for the Pax Chrome Side Panel.
 *
 * Uses standard `navigator.mediaDevices.getDisplayMedia()` + `MediaRecorder`
 * (zero additional Chrome manifest permissions required) to capture compact
 * WebM recordings that plug straight into the Pax attachment pipeline
 * (25 MB local Bridge upload or 15 MB Cloud BYOK inline multimodal input).
 */

import { MAX_ATTACHMENT_BYTES } from './attachment-utils.js';

export const SCREEN_RECORDING_MIME_CANDIDATES = Object.freeze([
  'video/webm;codecs=vp9,opus',
  'video/webm;codecs=vp8,opus',
  'video/webm;codecs=vp9',
  'video/webm;codecs=vp8',
  'video/webm',
  'video/mp4',
]);

export const DEFAULT_VIDEO_BITS_PER_SECOND = 1_200_000; // ~1.2 Mbps (~9 MB/min)
export const DEFAULT_AUDIO_BITS_PER_SECOND = 64_000; // 64 kbps Opus
export const DEFAULT_TIMESLICE_MS = 1000;
export const DEFAULT_MAX_RECORDING_BYTES = MAX_ATTACHMENT_BYTES; // 25 MiB (matches Bridge)
export const DEFAULT_AUTO_STOP_HEADROOM_BYTES = 1024 * 1024; // 1 MiB flush headroom
export const DEFAULT_MAX_RECORDING_DURATION_MS = 5 * 60 * 1000; // 5 minutes

export function selectBestRecordingMimeType(MediaRecorderCtor = globalThis.MediaRecorder) {
  if (!MediaRecorderCtor || typeof MediaRecorderCtor.isTypeSupported !== 'function') {
    return '';
  }
  for (const candidate of SCREEN_RECORDING_MIME_CANDIDATES) {
    try {
      if (MediaRecorderCtor.isTypeSupported(candidate)) {
        return candidate;
      }
    } catch {
      // Ignore probe errors and keep checking fallbacks
    }
  }
  return '';
}

export function normalizeRecordingMimeType(mimeType = '') {
  const clean = String(mimeType || '').split(';')[0].trim().toLowerCase();
  if (clean.startsWith('video/')) return clean;
  return 'video/webm';
}

export function makeTimestampedRecordingName(
  mimeType = 'video/webm',
  { now = new Date(), prefix = 'screen-recording' } = {}
) {
  const cleanMime = normalizeRecordingMimeType(mimeType);
  const ext = cleanMime === 'video/mp4' ? 'mp4' : 'webm';
  const safePrefix =
    String(prefix || 'screen-recording')
      .toLowerCase()
      .replace(/[^a-z0-9-]+/g, '-')
      .replace(/^-+|-+$/g, '')
      .slice(0, 40) || 'screen-recording';
  const pad = (v) => String(v).padStart(2, '0');
  const stamp = `${pad(now.getHours())}${pad(now.getMinutes())}${pad(now.getSeconds())}`;
  return `${safePrefix}-${stamp}.${ext}`;
}

export function formatRecordingDuration(ms) {
  const totalSec = Math.max(0, Math.floor((Number(ms) || 0) / 1000));
  const mins = Math.floor(totalSec / 60);
  const secs = totalSec % 60;
  return `${String(mins).padStart(2, '0')}:${String(secs).padStart(2, '0')}`;
}

function isUserCancelledCaptureError(err) {
  const name = String(err?.name || '');
  const message = String(err?.message || '').toLowerCase();
  return (
    name === 'NotAllowedError' ||
    name === 'AbortError' ||
    message.includes('permission denied') ||
    message.includes('cancelled') ||
    message.includes('canceled')
  );
}

function computeAutoStopBytes(maxBytes, headroomBytes) {
  const limit = Math.max(1, Number(maxBytes) || DEFAULT_MAX_RECORDING_BYTES);
  const headroom =
    limit >= 4 * 1024 * 1024
      ? Math.min(Math.max(0, Number(headroomBytes) || 0), Math.floor(limit * 0.1))
      : 0;
  return Math.max(1, limit - headroom);
}

async function concatChunksToBytes(chunks, mimeType) {
  if (typeof Blob !== 'undefined') {
    const blob = new Blob(chunks, { type: mimeType });
    const bytes = new Uint8Array(await blob.arrayBuffer());
    return { blob, bytes };
  }
  let total = 0;
  const parts = [];
  for (const chunk of chunks) {
    if (chunk instanceof Uint8Array) {
      parts.push(chunk);
      total += chunk.byteLength;
    } else if (chunk && typeof chunk.arrayBuffer === 'function') {
      const arr = new Uint8Array(await chunk.arrayBuffer());
      parts.push(arr);
      total += arr.byteLength;
    }
  }
  const bytes = new Uint8Array(total);
  let offset = 0;
  for (const p of parts) {
    bytes.set(p, offset);
    offset += p.byteLength;
  }
  return { blob: null, bytes };
}

export class ScreenRecorder {
  constructor({
    mediaDevices = null,
    MediaRecorderCtor = null,
    maxBytes = DEFAULT_MAX_RECORDING_BYTES,
    autoStopHeadroomBytes = DEFAULT_AUTO_STOP_HEADROOM_BYTES,
    maxDurationMs = DEFAULT_MAX_RECORDING_DURATION_MS,
    timesliceMs = DEFAULT_TIMESLICE_MS,
    videoBitsPerSecond = DEFAULT_VIDEO_BITS_PER_SECOND,
    audioBitsPerSecond = DEFAULT_AUDIO_BITS_PER_SECOND,
    now = () => Date.now(),
    nowDate = () => new Date(),
    setIntervalImpl = null,
    clearIntervalImpl = null,
    onStateChange = null,
    onProgress = null,
    onComplete = null,
    onCancel = null,
    onError = null,
  } = {}) {
    this._mediaDevices = mediaDevices;
    this._MediaRecorderCtor = MediaRecorderCtor;
    this.maxBytes = Math.max(1, Number(maxBytes) || DEFAULT_MAX_RECORDING_BYTES);
    this.autoStopBytes = computeAutoStopBytes(this.maxBytes, autoStopHeadroomBytes);
    this.maxDurationMs = Math.max(1000, Number(maxDurationMs) || DEFAULT_MAX_RECORDING_DURATION_MS);
    this.timesliceMs = Math.max(100, Number(timesliceMs) || DEFAULT_TIMESLICE_MS);
    this.videoBitsPerSecond = videoBitsPerSecond;
    this.audioBitsPerSecond = audioBitsPerSecond;
    this._now = now;
    this._nowDate = nowDate;
    this._setInterval = setIntervalImpl || ((fn, ms) => globalThis.setInterval(fn, ms));
    this._clearInterval = clearIntervalImpl || ((id) => globalThis.clearInterval(id));
    this._onStateChange = onStateChange;
    this._onProgress = onProgress;
    this._onComplete = onComplete;
    this._onCancel = onCancel;
    this._onError = onError;

    this.state = 'idle'; // 'idle' | 'starting' | 'recording' | 'stopping'
    this.target = 'chat';
    this._stream = null;
    this._recorder = null;
    this._chunks = [];
    this._bytesRecorded = 0;
    this._startedAt = 0;
    this._mimeType = 'video/webm';
    this._stopReason = 'user';
    this._cancelled = false;
    this._finalized = false;
    this._timerId = null;
    this._videoTrack = null;
    this._onTrackEnded = null;
    this._stopPromise = null;
    this._resolveStop = null;
    this._rejectStop = null;
  }

  get isRecording() {
    return this.state === 'recording';
  }

  get isActive() {
    return this.state !== 'idle';
  }

  getElapsedMs() {
    if (!this._startedAt) return 0;
    return Math.max(0, this._now() - this._startedAt);
  }

  getProgress() {
    return {
      state: this.state,
      target: this.target,
      elapsedMs: this.getElapsedMs(),
      bytesRecorded: this._bytesRecorded,
      maxBytes: this.maxBytes,
      mimeType: this._mimeType,
    };
  }

  _setState(nextState) {
    if (this.state === nextState) return;
    this.state = nextState;
    if (typeof this._onStateChange === 'function') {
      try {
        this._onStateChange(nextState, this.getProgress());
      } catch {
        // Isolate UI callback errors
      }
    }
  }

  _emitProgress() {
    if (typeof this._onProgress === 'function') {
      try {
        this._onProgress(this.getProgress());
      } catch {
        // Isolate UI callback errors
      }
    }
  }

  _clearTimer() {
    if (this._timerId !== null) {
      this._clearInterval(this._timerId);
      this._timerId = null;
    }
  }

  _detachTrackListener() {
    if (this._videoTrack && this._onTrackEnded && typeof this._videoTrack.removeEventListener === 'function') {
      try {
        this._videoTrack.removeEventListener('ended', this._onTrackEnded);
      } catch {
        // Ignore cleanup errors
      }
    }
    this._videoTrack = null;
    this._onTrackEnded = null;
  }

  _stopStreamTracks() {
    this._detachTrackListener();
    if (this._stream && typeof this._stream.getTracks === 'function') {
      for (const track of this._stream.getTracks()) {
        try {
          track?.stop?.();
        } catch {
          // Ignore track cleanup errors
        }
      }
    }
    this._stream = null;
  }

  _createMediaRecorder(stream, preferredMime) {
    const Ctor = this._MediaRecorderCtor || globalThis.MediaRecorder;
    if (typeof Ctor !== 'function') {
      throw new Error('Screen recording (MediaRecorder) is not supported in this browser.');
    }

    const attempts = [];
    if (preferredMime) {
      attempts.push({
        mimeType: preferredMime,
        videoBitsPerSecond: this.videoBitsPerSecond,
        audioBitsPerSecond: this.audioBitsPerSecond,
      });
      attempts.push({ mimeType: preferredMime });
    }
    attempts.push({
      videoBitsPerSecond: this.videoBitsPerSecond,
      audioBitsPerSecond: this.audioBitsPerSecond,
    });
    attempts.push({});

    let lastErr = null;
    for (const opts of attempts) {
      try {
        return Object.keys(opts).length > 0 ? new Ctor(stream, opts) : new Ctor(stream);
      } catch (err) {
        lastErr = err;
      }
    }
    throw lastErr || new Error('Could not initialize MediaRecorder.');
  }

  async _acquireDisplayStream({ includeAudio = true } = {}) {
    const md = this._mediaDevices || globalThis.navigator?.mediaDevices;
    if (!md || typeof md.getDisplayMedia !== 'function') {
      throw new Error('Screen capture (getDisplayMedia) is not available in this browser.');
    }

    try {
      return await md.getDisplayMedia({
        video: { frameRate: { ideal: 15, max: 30 } },
        audio: Boolean(includeAudio),
      });
    } catch (err) {
      if (isUserCancelledCaptureError(err)) {
        const cancelErr = new Error('Screen sharing was cancelled.');
        cancelErr.code = 'cancelled';
        throw cancelErr;
      }
      if (!includeAudio) {
        throw err;
      }
      // Some platforms/window managers reject display audio constraints; retry video-only.
      try {
        return await md.getDisplayMedia({
          video: true,
          audio: false,
        });
      } catch (fallbackErr) {
        if (isUserCancelledCaptureError(fallbackErr)) {
          const cancelErr = new Error('Screen sharing was cancelled.');
          cancelErr.code = 'cancelled';
          throw cancelErr;
        }
        throw fallbackErr;
      }
    }
  }

  async start({ target = 'chat', includeAudio = true, filenamePrefix = 'screen-recording' } = {}) {
    if (this.state !== 'idle') {
      throw new Error('A screen recording is already in progress.');
    }

    const Ctor = this._MediaRecorderCtor || globalThis.MediaRecorder;
    if (typeof Ctor !== 'function') {
      throw new Error('Screen recording (MediaRecorder) is not supported in this browser.');
    }

    this.target = target === 'dispatch' ? 'dispatch' : 'chat';
    this._filenamePrefix = filenamePrefix || 'screen-recording';
    this._chunks = [];
    this._bytesRecorded = 0;
    this._startedAt = 0;
    this._stopReason = 'user';
    this._cancelled = false;
    this._finalized = false;
    this._stopPromise = null;
    this._resolveStop = null;
    this._rejectStop = null;

    this._setState('starting');

    let stream;
    try {
      stream = await this._acquireDisplayStream({ includeAudio });
    } catch (err) {
      this._setState('idle');
      throw err;
    }

    // In case cancel() was called while waiting for the browser picker
    if (this._cancelled) {
      if (typeof stream?.getTracks === 'function') {
        for (const t of stream.getTracks()) {
          try {
            t?.stop?.();
          } catch {
            // ignore
          }
        }
      }
      this._setState('idle');
      const cancelErr = new Error('Screen sharing was cancelled.');
      cancelErr.code = 'cancelled';
      throw cancelErr;
    }

    this._stream = stream;
    const preferredMime = selectBestRecordingMimeType(Ctor);

    let recorder;
    try {
      recorder = this._createMediaRecorder(stream, preferredMime);
    } catch (err) {
      this._stopStreamTracks();
      this._setState('idle');
      throw err;
    }

    this._recorder = recorder;
    this._mimeType = normalizeRecordingMimeType(recorder.mimeType || preferredMime || 'video/webm');

    recorder.ondataavailable = (event) => {
      if (this._cancelled) return;
      const chunk = event?.data;
      const size = Number(chunk?.size ?? chunk?.byteLength ?? 0);
      if (chunk && size > 0) {
        this._chunks.push(chunk);
        this._bytesRecorded += size;
        this._emitProgress();
        if (this.state === 'recording' && this._bytesRecorded >= this.autoStopBytes) {
          this._stopReason = 'size_limit';
          this.stop().catch(() => {});
        }
      }
    };

    recorder.onerror = (event) => {
      const err =
        event?.error instanceof Error
          ? event.error
          : new Error(event?.error?.message || 'Screen recorder encountered an error.');
      this._finishWithError(err);
    };

    recorder.onstop = () => {
      this._finalizeStop().catch((err) => {
        this._finishWithError(err);
      });
    };

    const videoTracks = typeof stream.getVideoTracks === 'function' ? stream.getVideoTracks() : [];
    const primaryVideoTrack = videoTracks[0] || null;
    if (primaryVideoTrack && typeof primaryVideoTrack.addEventListener === 'function') {
      this._videoTrack = primaryVideoTrack;
      this._onTrackEnded = () => {
        if (this.state === 'recording') {
          this._stopReason = 'stream_ended';
          this.stop().catch(() => {});
        }
      };
      primaryVideoTrack.addEventListener('ended', this._onTrackEnded, { once: true });
    }

    this._startedAt = this._now();
    this._setState('recording');

    try {
      recorder.start(this.timesliceMs);
    } catch (err) {
      this._stopStreamTracks();
      this._recorder = null;
      this._startedAt = 0;
      this._setState('idle');
      throw err;
    }

    this._timerId = this._setInterval(() => {
      if (this.state !== 'recording') return;
      this._emitProgress();
      if (this.getElapsedMs() >= this.maxDurationMs) {
        this._stopReason = 'duration_limit';
        this.stop().catch(() => {});
      }
    }, 250);

    this._emitProgress();

    return {
      target: this.target,
      mimeType: this._mimeType,
      startedAt: this._startedAt,
    };
  }

  stop(reason = null) {
    if (this.state === 'idle') {
      return Promise.resolve(null);
    }
    if (this.state === 'starting') {
      this.cancel();
      return Promise.resolve(null);
    }
    if (reason && this._stopReason === 'user') {
      this._stopReason = reason;
    }
    if (this._stopPromise) {
      return this._stopPromise;
    }

    this._setState('stopping');
    this._clearTimer();

    this._stopPromise = new Promise((resolve, reject) => {
      this._resolveStop = resolve;
      this._rejectStop = reject;
    });

    const recorder = this._recorder;
    if (!recorder || recorder.state === 'inactive') {
      this._finalizeStop().catch((err) => this._finishWithError(err));
    } else {
      try {
        recorder.stop();
      } catch (err) {
        this._finishWithError(err);
      }
    }

    return this._stopPromise;
  }

  cancel() {
    if (this.state === 'idle') return;
    const prevTarget = this.target;
    this._cancelled = true;
    this._clearTimer();

    const recorder = this._recorder;
    this._recorder = null;
    if (recorder && recorder.state !== 'inactive') {
      try {
        recorder.ondataavailable = null;
        recorder.onstop = null;
        recorder.onerror = null;
        recorder.stop();
      } catch {
        // Ignore stop errors during cancel
      }
    }
    this._stopStreamTracks();
    this._chunks = [];
    this._bytesRecorded = 0;
    this._startedAt = 0;
    this._finalized = true;

    const resolveStop = this._resolveStop;
    this._stopPromise = null;
    this._resolveStop = null;
    this._rejectStop = null;

    this._setState('idle');
    if (typeof resolveStop === 'function') {
      resolveStop(null);
    }
    if (typeof this._onCancel === 'function') {
      try {
        this._onCancel({ target: prevTarget });
      } catch {
        // Isolate UI callback errors
      }
    }
  }

  async _finalizeStop() {
    if (this._finalized) return;
    this._finalized = true;
    this._clearTimer();

    const chunks = this._chunks.slice();
    const mimeType = normalizeRecordingMimeType(this._recorder?.mimeType || this._mimeType);
    const durationMs = this.getElapsedMs();
    const stopReason = this._stopReason;
    const target = this.target;
    const cancelled = this._cancelled;
    const prefix = this._filenamePrefix || 'screen-recording';

    this._chunks = [];
    this._recorder = null;
    this._stopStreamTracks();

    const resolveStop = this._resolveStop;
    const rejectStop = this._rejectStop;
    this._stopPromise = null;
    this._resolveStop = null;
    this._rejectStop = null;

    this._bytesRecorded = 0;
    this._startedAt = 0;
    this._setState('idle');

    if (cancelled) {
      if (typeof resolveStop === 'function') resolveStop(null);
      return;
    }

    const { blob, bytes } = await concatChunksToBytes(chunks, mimeType);
    if (!bytes || bytes.byteLength === 0) {
      const emptyErr = new Error('Recording captured no video frames.');
      if (typeof rejectStop === 'function') rejectStop(emptyErr);
      if (typeof this._onError === 'function') {
        try {
          this._onError(emptyErr);
        } catch {
          // Ignore callback error
        }
      }
      return;
    }

    const recording = {
      blob,
      bytes,
      name: makeTimestampedRecordingName(mimeType, {
        now: this._nowDate(),
        prefix,
      }),
      mimeType,
      sizeBytes: bytes.byteLength,
      durationMs,
      stopReason,
      target,
    };

    if (typeof resolveStop === 'function') {
      resolveStop(recording);
    }
    if (typeof this._onComplete === 'function') {
      try {
        await this._onComplete(recording);
      } catch (err) {
        if (typeof this._onError === 'function') {
          try {
            this._onError(err);
          } catch {
            // Ignore callback error
          }
        }
      }
    }
  }

  _finishWithError(err) {
    if (this._finalized) return;
    this._finalized = true;
    this._clearTimer();
    this._chunks = [];
    this._recorder = null;
    this._stopStreamTracks();
    this._bytesRecorded = 0;
    this._startedAt = 0;

    const rejectStop = this._rejectStop;
    this._stopPromise = null;
    this._resolveStop = null;
    this._rejectStop = null;

    this._setState('idle');

    if (typeof rejectStop === 'function') {
      rejectStop(err);
    }
    if (typeof this._onError === 'function') {
      try {
        this._onError(err);
      } catch {
        // Ignore callback error
      }
    }
  }
}
