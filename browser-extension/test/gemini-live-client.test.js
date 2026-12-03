import test from 'node:test';
import assert from 'node:assert/strict';
import {
  DEFAULT_LIVE_MODEL,
  LIVE_MODEL_PRESETS,
  GeminiLiveClient,
  base64ToInt16,
  buildLiveSetupPayload,
  float32ToInt16Pcm,
  int16ToBase64,
  int16ToFloat32,
  resampleFloat32,
} from '../extension/sidepanel/lib/gemini-live-client.js';

class MockWebSocket extends EventTarget {
  constructor(url) {
    super();
    this.url = url;
    this.readyState = 0; // CONNECTING
    this.sent = [];
    MockWebSocket.instances.push(this);
  }

  open() {
    this.readyState = 1; // OPEN
    this.dispatchEvent(new Event('open'));
  }

  send(data) {
    this.sent.push(JSON.parse(data));
  }

  receiveJson(obj, { asBlob = false } = {}) {
    const json = JSON.stringify(obj);
    const data = asBlob ? new Blob([json], { type: 'application/json' }) : json;
    const evt = new MessageEvent('message', { data });
    this.dispatchEvent(evt);
  }

  close(code = 1000, reason = '') {
    this.readyState = 3; // CLOSED
    const evt = new Event('close');
    evt.code = code;
    evt.reason = reason;
    this.dispatchEvent(evt);
  }
}
MockWebSocket.instances = [];

test('DEFAULT_LIVE_MODEL defaults to gemini-4-live and pins it first in presets', () => {
  assert.equal(DEFAULT_LIVE_MODEL, 'gemini-4-live');
  assert.equal(LIVE_MODEL_PRESETS[0], 'gemini-4-live');
  assert.ok(LIVE_MODEL_PRESETS.includes('gemini-3.1-flash-live-preview'));

  const defaultPayload = buildLiveSetupPayload();
  assert.equal(defaultPayload.setup.model, 'models/gemini-4-live');
});

test('buildLiveSetupPayload matches Android Gemini Live wire schema', () => {
  const payload = buildLiveSetupPayload({
    model: 'gemini-4-live',
    voiceName: 'Aoede',
    systemInstruction: 'Speak concisely.',
    tools: [{ functionDeclarations: [{ name: 'browser_status', description: 'Check' }] }],
  });

  assert.deepEqual(payload, {
    setup: {
      model: 'models/gemini-4-live',
      generationConfig: {
        responseModalities: ['AUDIO'],
        speechConfig: {
          voiceConfig: {
            prebuiltVoiceConfig: {
              voiceName: 'Aoede',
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
      systemInstruction: {
        parts: [{ text: 'Speak concisely.' }],
      },
      tools: [{ functionDeclarations: [{ name: 'browser_status', description: 'Check' }] }],
    },
  });
});

test('PCM Float32/Int16/Base64 round-trip and 48kHz -> 16kHz downsampling', () => {
  const input48k = new Float32Array(480); // 10ms at 48kHz
  for (let i = 0; i < input48k.length; i += 1) {
    input48k[i] = Math.sin((2 * Math.PI * 440 * i) / 48000) * 0.5;
  }
  const resampled16k = resampleFloat32(input48k, 48000, 16000);
  assert.equal(resampled16k.length, 160); // 10ms at 16kHz

  const int16 = float32ToInt16Pcm(resampled16k);
  assert.equal(int16.length, 160);

  const b64 = int16ToBase64(int16);
  const decoded = base64ToInt16(b64);
  assert.deepEqual(Array.from(decoded), Array.from(int16));

  const backToFloat = int16ToFloat32(decoded);
  for (let i = 0; i < 10; i += 1) {
    assert.ok(Math.abs(backToFloat[i] - resampled16k[i]) < 0.001);
  }
});

test('GeminiLiveClient handles setup, history seeding, audio, text injection, barge-in, and toolCall', async () => {
  MockWebSocket.instances = [];

  const events = {
    audio: [],
    inputTranscripts: [],
    outputTranscripts: [],
    interrupted: 0,
    turnCompletes: 0,
    toolCalls: [],
  };

  const client = new GeminiLiveClient({
    WebSocketImpl: MockWebSocket,
    onAudioChunk: (data, mime) => events.audio.push({ data, mime }),
    onInputTranscription: (t) => events.inputTranscripts.push(t),
    onOutputTranscription: (t) => events.outputTranscripts.push(t),
    onInterrupted: () => (events.interrupted += 1),
    onTurnComplete: () => (events.turnCompletes += 1),
    onToolCall: async (call) => {
      events.toolCalls.push(call);
      return { response: { ok: true, tabs: 3 } };
    },
  });

  const connectPromise = client.connect({
    apiKey: 'live-test-key',
    model: 'gemini-3.1-flash-live-preview',
    voiceName: 'Kore',
    systemInstruction: 'Voice prompt',
    historyTurns: [
      { role: 'user', parts: [{ text: 'Previous text question' }] },
      { role: 'model', parts: [{ text: 'Previous text answer' }] },
    ],
  });

  const ws = MockWebSocket.instances[0];
  assert.ok(ws);
  assert.match(ws.url, /BidiGenerateContent\?key=live-test-key$/);

  ws.open();
  assert.equal(ws.sent.length, 1);
  assert.equal(ws.sent[0].setup.model, 'models/gemini-3.1-flash-live-preview');
  // Prior history is embedded cleanly in setup.systemInstruction (Gemini 3.1 safe; no post-setup clientContent 1007)
  assert.match(ws.sent[0].setup.systemInstruction.parts[0].text, /Previous text question/);
  assert.match(ws.sent[0].setup.systemInstruction.parts[0].text, /Previous text answer/);

  // Deliver setupComplete as a Blob (testing binary WS frame handling)
  ws.receiveJson({ setupComplete: {} }, { asBlob: true });
  await connectPromise;
  assert.equal(client.isActive, true);
  assert.equal(ws.sent.length, 1);

  // Stream 16kHz PCM audio chunk via realtimeInput.audio (Gemini 3.1 compatible, no deprecated mediaChunks)
  const pcmChunk = new Int16Array([0, 1000, -1000, 2000]);
  assert.equal(client.sendAudioPcmInt16(pcmChunk), true);
  assert.deepEqual(ws.sent[1], {
    realtimeInput: {
      audio: {
        mimeType: 'audio/pcm;rate=16000',
        data: int16ToBase64(pcmChunk),
      },
    },
  });

  // Mid-call text injection via realtimeInput.text (matching Android GeminiLiveSession.kt)
  assert.equal(client.sendText('Also check tab two'), true);
  assert.deepEqual(ws.sent[2], {
    realtimeInput: {
      text: 'Also check tab two',
    },
  });

  // Server sends input/output transcriptions + 24kHz audio chunk
  const modelAudioB64 = int16ToBase64(new Int16Array([500, -500]));
  ws.receiveJson({
    serverContent: {
      inputTranscription: { text: 'Hello Pax' },
      outputTranscription: { text: 'Hi there!' },
      modelTurn: {
        parts: [
          {
            inlineData: {
              mimeType: 'audio/pcm;rate=24000',
              data: modelAudioB64,
            },
          },
        ],
      },
    },
  });

  // Server sends barge-in interruption
  ws.receiveJson({
    serverContent: {
      interrupted: true,
    },
  });

  // Server sends toolCall -> client executes asynchronously and sends toolResponse
  ws.receiveJson({
    toolCall: {
      functionCalls: [
        { id: 'call-7', name: 'browser_status', args: { include_tabs: true } },
      ],
    },
  });

  // Server completes turn
  ws.receiveJson({ serverContent: { turnComplete: true } });

  await new Promise((resolve) => setTimeout(resolve, 30));

  assert.deepEqual(events.inputTranscripts, ['Hello Pax']);
  assert.deepEqual(events.outputTranscripts, ['Hi there!']);
  assert.equal(events.audio.length, 1);
  assert.equal(events.audio[0].data, modelAudioB64);
  assert.equal(events.interrupted, 1);
  assert.equal(events.turnCompletes, 1);
  assert.equal(events.toolCalls.length, 1);
  assert.equal(events.toolCalls[0].name, 'browser_status');

  // Verify toolResponse sent over WebSocket
  const toolRespMsg = ws.sent.find((m) => m.toolResponse);
  assert.deepEqual(toolRespMsg, {
    toolResponse: {
      functionResponses: [
        {
          id: 'call-7',
          name: 'browser_status',
          response: { ok: true, tabs: 3 },
        },
      ],
    },
  });

  client.close();
  assert.equal(client.isActive, false);
});
