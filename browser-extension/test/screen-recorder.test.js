import test from 'node:test';
import assert from 'node:assert/strict';
import fs from 'node:fs';
import path from 'node:path';
import { fileURLToPath } from 'node:url';

import {
  ScreenRecorder,
  formatRecordingDuration,
  makeTimestampedRecordingName,
  normalizeRecordingMimeType,
  selectBestRecordingMimeType,
} from '../extension/sidepanel/lib/screen-recorder.js';
import {
  buildCloudAttachmentParts,
  buildStagedAttachment,
  toPersistedAttachmentSummary,
} from '../extension/sidepanel/lib/attachment-utils.js';
import { uploadBridgeAttachment } from '../extension/sidepanel/lib/bridge-chat-client.js';

const __dirname = path.dirname(fileURLToPath(import.meta.url));
const SIDEPANEL_HTML_PATH = path.resolve(__dirname, '../extension/sidepanel/sidepanel.html');
const SIDEPANEL_JS_PATH = path.resolve(__dirname, '../extension/sidepanel/sidepanel.js');

function createMockStream() {
  const listeners = new Map();
  let stoppedCount = 0;
  const videoTrack = {
    kind: 'video',
    stopped: false,
    stop() {
      this.stopped = true;
      stoppedCount += 1;
    },
    addEventListener(type, fn) {
      const list = listeners.get(type) || [];
      list.push(fn);
      listeners.set(type, list);
    },
    removeEventListener(type, fn) {
      const list = listeners.get(type) || [];
      listeners.set(
        type,
        list.filter((f) => f !== fn)
      );
    },
    emitEnded() {
      for (const fn of (listeners.get('ended') || []).slice()) {
        fn();
      }
    },
  };
  const audioTrack = {
    kind: 'audio',
    stopped: false,
    stop() {
      this.stopped = true;
      stoppedCount += 1;
    },
  };
  return {
    videoTrack,
    audioTrack,
    getStoppedCount: () => stoppedCount,
    getTracks: () => [videoTrack, audioTrack],
    getVideoTracks: () => [videoTrack],
    getAudioTracks: () => [audioTrack],
  };
}

function createMockMicStream() {
  let stopped = 0;
  const micTrack = {
    kind: 'audio',
    enabled: true,
    stopped: false,
    stop() {
      this.stopped = true;
      stopped += 1;
    },
  };
  return {
    micTrack,
    getStoppedCount: () => stopped,
    getTracks: () => [micTrack],
    getVideoTracks: () => [],
    getAudioTracks: () => [micTrack],
  };
}

function createMockMediaRecorderClass({ supportedTypes = ['video/webm;codecs=vp9,opus'] } = {}) {
  const instances = [];
  class MockMediaRecorder {
    static isTypeSupported(mime) {
      return supportedTypes.includes(mime);
    }

    constructor(stream, options = {}) {
      this.stream = stream;
      this.options = options;
      this.mimeType = options.mimeType || 'video/webm';
      this.state = 'inactive';
      this.timeslice = null;
      this.ondataavailable = null;
      this.onstop = null;
      this.onerror = null;
      instances.push(this);
    }

    start(timeslice) {
      this.state = 'recording';
      this.timeslice = timeslice;
    }

    emitChunk(bytes) {
      const chunk = new Blob([bytes], { type: this.mimeType });
      this.ondataavailable?.({ data: chunk });
    }

    stop() {
      if (this.state === 'inactive') return;
      this.state = 'inactive';
      queueMicrotask(() => {
        this.onstop?.();
      });
    }
  }
  MockMediaRecorder.instances = instances;
  return MockMediaRecorder;
}

test('helper functions select codec MIME, normalize types, format timestamps and durations', () => {
  const MockMR = createMockMediaRecorderClass({
    supportedTypes: ['video/webm;codecs=vp8,opus', 'video/webm'],
  });
  assert.equal(selectBestRecordingMimeType(MockMR), 'video/webm;codecs=vp8,opus');
  assert.equal(selectBestRecordingMimeType(null), '');

  assert.equal(normalizeRecordingMimeType('video/webm;codecs=vp9,opus'), 'video/webm');
  assert.equal(normalizeRecordingMimeType('VIDEO/MP4; codecs=avc1'), 'video/mp4');
  assert.equal(normalizeRecordingMimeType(''), 'video/webm');

  assert.equal(
    makeTimestampedRecordingName('video/webm;codecs=vp9,opus', {
      now: new Date(2026, 11, 29, 15, 4, 9),
    }),
    'screen-recording-150409.webm'
  );
  assert.equal(
    makeTimestampedRecordingName('video/mp4', {
      now: new Date(2026, 11, 29, 9, 30, 0),
      prefix: 'Bug Repro!',
    }),
    'bug-repro-093000.mp4'
  );

  assert.equal(formatRecordingDuration(0), '00:00');
  assert.equal(formatRecordingDuration(5900), '00:05');
  assert.equal(formatRecordingDuration(65_000), '01:05');
});

test('ScreenRecorder records chunks, stages WebM attachment, uploads to Bridge, and packages for Cloud', async () => {
  const stream = createMockStream();
  const MockMR = createMockMediaRecorderClass();
  let fakeNow = 10_000;
  const completed = [];
  const progressEvents = [];

  const recorder = new ScreenRecorder({
    mediaDevices: {
      getDisplayMedia: async () => stream,
    },
    MediaRecorderCtor: MockMR,
    now: () => fakeNow,
    nowDate: () => new Date(2026, 11, 29, 16, 12, 34),
    setIntervalImpl: () => 42,
    clearIntervalImpl: () => {},
    onProgress: (p) => progressEvents.push(p),
    onComplete: (rec) => completed.push(rec),
  });

  const info = await recorder.start({ target: 'chat' });
  assert.equal(info.mimeType, 'video/webm');
  assert.equal(recorder.isRecording, true);

  const mr = MockMR.instances[0];
  assert.equal(mr.options.mimeType, 'video/webm;codecs=vp9,opus');
  assert.equal(mr.timeslice, 1000);

  fakeNow += 4500;
  mr.emitChunk(new Uint8Array([0x1a, 0x45, 0xdf, 0xa3, 1, 2, 3]));
  mr.emitChunk(new Uint8Array([4, 5, 6, 7]));

  const rec = await recorder.stop('user');
  assert.ok(rec);
  assert.equal(rec.name, 'screen-recording-161234.webm');
  assert.equal(rec.mimeType, 'video/webm');
  assert.equal(rec.sizeBytes, 11);
  assert.equal(rec.durationMs, 4500);
  assert.equal(rec.stopReason, 'user');
  assert.equal(rec.target, 'chat');
  assert.equal(completed.length, 1);
  assert.equal(recorder.state, 'idle');
  assert.equal(stream.getStoppedCount(), 2);
  assert.ok(progressEvents.some((p) => p.bytesRecorded === 11));

  // Verify seamless integration with attachment staging, persistence, Cloud inline, and Bridge upload
  const staged = await buildStagedAttachment({
    bytes: rec.bytes,
    name: rec.name,
    mimeType: rec.mimeType,
    durationMs: rec.durationMs,
  });
  assert.equal(staged.isVideo, true);
  assert.equal(staged.isImage, false);
  assert.equal(staged.durationMs, 4500);
  assert.equal(staged.mimeType, 'video/webm');

  const summary = toPersistedAttachmentSummary(staged);
  assert.equal(summary.isVideo, true);
  assert.equal(summary.durationMs, 4500);
  assert.equal('bytes' in summary, false);

  const cloudPkg = buildCloudAttachmentParts([staged]);
  assert.equal(cloudPkg.inlineParts.length, 1);
  assert.equal(cloudPkg.inlineParts[0].inlineData.mimeType, 'video/webm');
  assert.deepEqual(cloudPkg.skippedNames, []);

  let uploadedHeaders = null;
  const bridgeResp = await uploadBridgeAttachment(
    { id: 'b1', httpUrl: 'https://bridge.example:8765', authMode: 'bearer', token: 'tok' },
    { bytes: staged.bytes, filename: staged.name, mimeType: staged.mimeType },
    {
      fetchImpl: async (_url, init) => {
        uploadedHeaders = init.headers;
        return new Response(
          JSON.stringify({ id: 'att_112233445566', filename: staged.name, path: `/tmp/${staged.name}` }),
          { status: 201 }
        );
      },
    }
  );
  assert.equal(bridgeResp.id, 'att_112233445566');
  assert.equal(uploadedHeaders['Content-Type'], 'video/webm');
  assert.equal(uploadedHeaders['X-Pax-Filename'], 'screen-recording-161234.webm');
});

test('ScreenRecorder retries video-only if display audio constraint fails, but aborts immediately on picker cancel', async () => {
  const stream = createMockStream();
  const MockMR = createMockMediaRecorderClass();
  const calls = [];

  const recorder = new ScreenRecorder({
    mediaDevices: {
      getDisplayMedia: async (constraints) => {
        calls.push(constraints);
        if (constraints.audio) {
          const err = new Error('System audio capture not supported');
          err.name = 'NotSupportedError';
          throw err;
        }
        return stream;
      },
    },
    MediaRecorderCtor: MockMR,
    setIntervalImpl: () => 1,
    clearIntervalImpl: () => {},
  });

  await recorder.start();
  assert.equal(calls.length, 2);
  assert.equal(calls[0].audio, true);
  assert.equal(calls[1].audio, false);
  recorder.cancel();

  // Picker cancellation should NOT retry and should tag error with code='cancelled'
  const cancelCalls = [];
  const cancelRecorder = new ScreenRecorder({
    mediaDevices: {
      getDisplayMedia: async (constraints) => {
        cancelCalls.push(constraints);
        const err = new Error('Permission denied by user');
        err.name = 'NotAllowedError';
        throw err;
      },
    },
    MediaRecorderCtor: MockMR,
  });

  await assert.rejects(
    () => cancelRecorder.start(),
    (err) => err.code === 'cancelled'
  );
  assert.equal(cancelCalls.length, 1);
  assert.equal(cancelRecorder.state, 'idle');
});

test('ScreenRecorder auto-finalizes cleanly when Chrome native Stop sharing ends the track', async () => {
  const stream = createMockStream();
  const MockMR = createMockMediaRecorderClass();
  let completedRec = null;

  const recorder = new ScreenRecorder({
    mediaDevices: { getDisplayMedia: async () => stream },
    MediaRecorderCtor: MockMR,
    setIntervalImpl: () => 7,
    clearIntervalImpl: () => {},
    onComplete: (rec) => {
      completedRec = rec;
    },
  });

  await recorder.start({ target: 'dispatch' });
  MockMR.instances[0].emitChunk(new Uint8Array([9, 8, 7, 6]));

  // Simulate user clicking Chrome's floating "Stop sharing" button
  stream.videoTrack.emitEnded();
  await new Promise((r) => setTimeout(r, 15));

  assert.ok(completedRec);
  assert.equal(completedRec.stopReason, 'stream_ended');
  assert.equal(completedRec.target, 'dispatch');
  assert.equal(completedRec.sizeBytes, 4);
  assert.equal(recorder.state, 'idle');
});

test('ScreenRecorder auto-stops at size cap and duration cap, and cancel discards chunks', async () => {
  const stream1 = createMockStream();
  const MockMR = createMockMediaRecorderClass();
  let sizeStopRec = null;

  const sizeRecorder = new ScreenRecorder({
    mediaDevices: { getDisplayMedia: async () => stream1 },
    MediaRecorderCtor: MockMR,
    maxBytes: 16,
    setIntervalImpl: () => 11,
    clearIntervalImpl: () => {},
    onComplete: (rec) => {
      sizeStopRec = rec;
    },
  });

  await sizeRecorder.start();
  MockMR.instances[0].emitChunk(new Uint8Array(10));
  assert.equal(sizeRecorder.state, 'recording');
  MockMR.instances[0].emitChunk(new Uint8Array(8)); // pushes total to 18 >= 16
  await new Promise((r) => setTimeout(r, 15));

  assert.ok(sizeStopRec);
  assert.equal(sizeStopRec.stopReason, 'size_limit');
  assert.equal(sizeStopRec.sizeBytes, 18);
  assert.equal(sizeRecorder.state, 'idle');

  // Duration cap via timer tick
  const stream2 = createMockStream();
  let fakeNow = 50_000;
  let intervalCb = null;
  let durationRec = null;
  const durRecorder = new ScreenRecorder({
    mediaDevices: { getDisplayMedia: async () => stream2 },
    MediaRecorderCtor: MockMR,
    maxDurationMs: 5000,
    now: () => fakeNow,
    setIntervalImpl: (fn) => {
      intervalCb = fn;
      return 22;
    },
    clearIntervalImpl: () => {},
    onComplete: (rec) => {
      durationRec = rec;
    },
  });

  await durRecorder.start();
  MockMR.instances[1].emitChunk(new Uint8Array([1, 2, 3]));
  fakeNow += 5200;
  intervalCb();
  await new Promise((r) => setTimeout(r, 15));
  assert.ok(durationRec);
  assert.equal(durationRec.stopReason, 'duration_limit');

  // Cancel discards chunks and calls onCancel without onComplete
  const stream3 = createMockStream();
  let cancelledCalled = false;
  let unexpectedComplete = false;
  const cancelRec = new ScreenRecorder({
    mediaDevices: { getDisplayMedia: async () => stream3 },
    MediaRecorderCtor: MockMR,
    setIntervalImpl: () => 33,
    clearIntervalImpl: () => {},
    onCancel: () => {
      cancelledCalled = true;
    },
    onComplete: () => {
      unexpectedComplete = true;
    },
  });

  await cancelRec.start();
  MockMR.instances[2].emitChunk(new Uint8Array([1, 2, 3]));
  cancelRec.cancel();
  await new Promise((r) => setTimeout(r, 15));

  assert.equal(cancelledCalled, true);
  assert.equal(unexpectedComplete, false);
  assert.equal(cancelRec.state, 'idle');
  assert.equal(stream3.getStoppedCount(), 2);
});

test('ScreenRecorder captures microphone narration, mixes with display audio, supports live mute, and falls back when mic is blocked', async () => {
  const displayStream = createMockStream();
  const micStream = createMockMicStream();
  const MockMR = createMockMediaRecorderClass();

  let resumed = false;
  let closed = false;
  const mixedTrack = { kind: 'audio', id: 'mixed-audio' };
  let gainNodeRef = null;
  let connectedSources = 0;

  class MockAudioContext {
    constructor() {
      this.state = 'suspended';
    }
    resume() {
      resumed = true;
      this.state = 'running';
      return Promise.resolve();
    }
    createMediaStreamDestination() {
      return {
        stream: {
          getAudioTracks: () => [mixedTrack],
          getTracks: () => [mixedTrack],
        },
      };
    }
    createMediaStreamSource(_stream) {
      connectedSources += 1;
      return {
        connect(target) {
          return target;
        },
      };
    }
    createGain() {
      gainNodeRef = {
        gain: { value: 1 },
        connect(target) {
          return target;
        },
      };
      return gainNodeRef;
    }
    close() {
      closed = true;
      return Promise.resolve();
    }
  }

  const recorder = new ScreenRecorder({
    mediaDevices: {
      getDisplayMedia: async () => displayStream,
      getUserMedia: async () => micStream,
    },
    MediaRecorderCtor: MockMR,
    AudioContextCtor: MockAudioContext,
    setIntervalImpl: () => 55,
    clearIntervalImpl: () => {},
  });

  const started = await recorder.start({ target: 'chat', includeAudio: true, includeMic: true });
  assert.equal(started.micActive, true);
  assert.equal(started.micStatus, 'active');
  assert.equal(resumed, true);
  assert.equal(connectedSources, 2);

  // Verify MediaRecorder received the video track + mixed audio track
  const recStream = MockMR.instances[0].stream;
  assert.equal(recStream.getVideoTracks().length, 1);
  assert.deepEqual(recStream.getAudioTracks(), [mixedTrack]);

  // Live mute / unmute toggles both track.enabled and Web Audio gain
  assert.equal(recorder.toggleMicMuted(), true);
  assert.equal(recorder.micStatus, 'muted');
  assert.equal(micStream.micTrack.enabled, false);
  assert.equal(gainNodeRef.gain.value, 0);

  assert.equal(recorder.toggleMicMuted(), false);
  assert.equal(recorder.micStatus, 'active');
  assert.equal(micStream.micTrack.enabled, true);
  assert.equal(gainNodeRef.gain.value, 1);

  MockMR.instances[0].emitChunk(new Uint8Array([1, 2, 3, 4]));
  const rec = await recorder.stop('user');
  assert.equal(rec.hasMicAudio, true);
  assert.equal(micStream.getStoppedCount(), 1);
  assert.equal(displayStream.getStoppedCount(), 2);
  assert.equal(closed, true);

  // Mic permission denied should NOT abort screen recording; reports micStatus='permission_required'
  const displayStream2 = createMockStream();
  const fallbackRecorder = new ScreenRecorder({
    mediaDevices: {
      getDisplayMedia: async () => displayStream2,
      getUserMedia: async () => {
        const err = new Error('Permission denied');
        err.name = 'NotAllowedError';
        throw err;
      },
    },
    MediaRecorderCtor: MockMR,
    setIntervalImpl: () => 56,
    clearIntervalImpl: () => {},
  });

  const info2 = await fallbackRecorder.start({ includeMic: true });
  assert.equal(info2.micActive, false);
  assert.equal(info2.micStatus, 'permission_required');
  assert.equal(fallbackRecorder.isRecording, true);
  fallbackRecorder.cancel();
});

test('sidepanel HTML and JS expose screen recording, mic narration, and draw controls cleanly without inline handlers', () => {
  const html = fs.readFileSync(SIDEPANEL_HTML_PATH, 'utf8');
  const js = fs.readFileSync(SIDEPANEL_JS_PATH, 'utf8');

  assert.match(html, /id="recordingStrip"/);
  assert.match(html, /id="recordingStateLabel"/);
  assert.match(html, /id="recordingMetaLabel"/);
  assert.match(html, /id="toggleRecMicBtn"/);
  assert.match(html, /id="toggleRecDrawBtn"/);
  assert.match(html, /id="stopRecordingBtn"/);
  assert.match(html, /id="cancelRecordingBtn"/);
  assert.match(html, /id="recordScreenChipBtn"/);
  assert.match(html, /id="recordScreenMenuBtn"/);
  assert.match(html, /id="annotatePageBtn"/);
  assert.match(html, /id="annotatePageMenuBtn"/);
  assert.match(html, /id="dispatchRecordScreenBtn"/);
  assert.doesNotMatch(html, /\son[a-z]+\s*=/i);

  assert.match(js, /from '\.\/lib\/screen-recorder\.js'/);
  assert.match(js, /startOrStopScreenRecording/);
  assert.match(js, /togglePageAnnotator/);
  assert.match(js, /screenRecorder\.toggleMicMuted\(\)/);
  assert.match(js, /screenRecorder\.cancel\(\)/);
});
