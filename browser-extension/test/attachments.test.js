import test from 'node:test';
import assert from 'node:assert/strict';
import fs from 'node:fs';
import path from 'node:path';
import { fileURLToPath } from 'node:url';

import {
  buildCloudAttachmentParts,
  buildStagedAttachment,
  buildStagedAttachmentFromDataUrl,
  bytesToBase64,
  extractFilesFromClipboard,
  extractFilesFromDataTransfer,
  formatBytes,
  prepareLiveImageFrame,
  toPersistedAttachmentSummary,
} from '../extension/sidepanel/lib/attachment-utils.js';
import {
  deleteBridgeAttachment,
  dispatchBridgeJob,
  streamBridgeChat,
  uploadBridgeAttachment,
} from '../extension/sidepanel/lib/bridge-chat-client.js';
import { runTurnBasedChat } from '../extension/sidepanel/lib/gemini-text-client.js';

const __dirname = path.dirname(fileURLToPath(import.meta.url));
const SIDEPANEL_HTML_PATH = path.resolve(__dirname, '../extension/sidepanel/sidepanel.html');

test('extractFilesFromClipboard extracts pasted screenshots with timestamped names and ignores text-only', () => {
  const fakePng = { name: 'image.png', type: 'image/png', size: 1024 };
  const fakeClipboard = {
    items: [
      { kind: 'string', type: 'text/plain', getAsFile: () => null },
      { kind: 'file', type: 'image/png', getAsFile: () => fakePng },
    ],
  };
  const files = extractFilesFromClipboard(fakeClipboard, {
    now: new Date(2026, 11, 6, 14, 5, 9),
  });
  assert.equal(files.length, 1);
  assert.equal(files[0].name, 'screenshot-140509.png');
  assert.equal(files[0].mimeType, 'image/png');

  const dropped = extractFilesFromDataTransfer({
    files: [{ name: 'report.pdf', type: 'application/pdf', size: 2048 }],
  });
  assert.equal(dropped.length, 1);
  assert.equal(dropped[0].name, 'report.pdf');
});

test('buildStagedAttachment, dataUrl capture, Live frame prep, and Cloud packaging work cleanly', async () => {
  const pngBytes = new Uint8Array([137, 80, 78, 71, 13, 10, 26, 10, 1, 2, 3]);
  const stagedImg = await buildStagedAttachmentFromDataUrl(
    `data:image/png;base64,${bytesToBase64(pngBytes)}`,
    { name: 'tab-shot.png' }
  );
  assert.equal(stagedImg.name, 'tab-shot.png');
  assert.equal(stagedImg.isImage, true);
  assert.equal(stagedImg.sizeBytes, pngBytes.byteLength);

  // Persisted summary strips raw bytes to protect chrome.storage.local quota
  const summary = toPersistedAttachmentSummary(stagedImg);
  assert.equal(summary.name, 'tab-shot.png');
  assert.equal('bytes' in summary, false);

  // Live voice frame helper returns base64 + mime
  const frame = await prepareLiveImageFrame(stagedImg);
  assert.equal(frame.mimeType, 'image/png');
  assert.equal(frame.base64, bytesToBase64(pngBytes));

  // Size limit enforcement
  await assert.rejects(
    () => buildStagedAttachment({ bytes: new Uint8Array(64), name: 'big.bin', maxBytes: 32 }),
    /exceeds/i
  );

  // Cloud packaging: images/PDF -> inlineData, text/code -> fenced block, zip -> skippedNames
  const textAtt = await buildStagedAttachment({
    bytes: new TextEncoder().encode('const x = 42;\n'),
    name: 'snippet.js',
    mimeType: 'application/javascript',
  });
  const binAtt = await buildStagedAttachment({
    bytes: new Uint8Array([80, 75, 3, 4]),
    name: 'archive.zip',
    mimeType: 'application/zip',
  });
  const packaged = buildCloudAttachmentParts([stagedImg, textAtt, binAtt]);
  assert.equal(packaged.inlineParts.length, 1);
  assert.equal(packaged.inlineParts[0].inlineData.mimeType, 'image/png');
  assert.match(packaged.textAppendix, /snippet\.js/);
  assert.match(packaged.textAppendix, /const x = 42;/);
  assert.deepEqual(packaged.skippedNames, ['archive.zip']);
  assert.equal(formatBytes(1536), '1.5 KB');
});

test('uploadBridgeAttachment signs binary upload with SHA-256 and wires attachments into chat stream and jobs', async () => {
  const seen = [];
  const bridge = {
    id: 'brg-1',
    name: 'Workstation',
    httpUrl: 'https://bridge.example:8765',
    authMode: 'bearer',
    token: 'tok-123',
  };
  const payloadBytes = new TextEncoder().encode('screenshot-bytes');

  const mockFetch = async (url, init = {}) => {
    seen.push({ url, method: init.method, headers: init.headers, body: init.body });
    if (url.includes('/api/v1/attachments') && init.method === 'POST') {
      return new Response(
        JSON.stringify({
          id: 'att_abcdef123456',
          filename: 'bug_shot.png',
          mime_type: 'image/png',
          size_bytes: payloadBytes.byteLength,
          path: '/tmp/attachments/att_abcdef123456/bug_shot.png',
          ephemeral: true,
        }),
        { status: 201 }
      );
    }
    if (url.endsWith('/api/v1/chat/stream')) {
      return new Response(
        'event: done\ndata: {"chat_id":"c1","agent":"hermes","text":"Looks good"}\n\n',
        { status: 200, headers: { 'Content-Type': 'text/event-stream' } }
      );
    }
    if (url.endsWith('/api/v1/jobs')) {
      return new Response(
        JSON.stringify({
          session: { job_id: 'job_99', handle: 'S9', agent: 'agy', status: 'running' },
        }),
        { status: 202 }
      );
    }
    if (url.includes('/api/v1/attachments/att_abcdef123456') && init.method === 'DELETE') {
      return new Response(JSON.stringify({ deleted: true, id: 'att_abcdef123456' }), { status: 200 });
    }
    return new Response('{}', { status: 404 });
  };

  const uploaded = await uploadBridgeAttachment(
    bridge,
    { bytes: payloadBytes, filename: 'bug shot.png', mimeType: 'image/png', ephemeral: true },
    { incognito: true, fetchImpl: mockFetch }
  );
  assert.equal(uploaded.id, 'att_abcdef123456');
  assert.match(seen[0].url, /\/api\/v1\/attachments\?ephemeral=true$/);
  assert.equal(seen[0].headers['X-Fleet-Incognito'], '1');
  assert.equal(seen[0].headers['X-Pax-Filename'], 'bug%20shot.png');
  assert.match(seen[0].headers['X-Pax-Sha256'], /^[a-f0-9]{64}$/);

  const streamRes = await streamBridgeChat({
    httpUrl: bridge.httpUrl,
    token: bridge.token,
    message: '',
    attachments: [{ id: uploaded.id }],
    fetchImpl: mockFetch,
  });
  assert.equal(streamRes.ok, true);
  assert.deepEqual(JSON.parse(seen[1].body).attachments, [{ id: 'att_abcdef123456' }]);

  const job = await dispatchBridgeJob(
    bridge,
    { agent: 'agy', prompt: '', attachments: [{ id: uploaded.id }] },
    { fetchImpl: mockFetch }
  );
  assert.equal(job.jobId, 'job_99');
  assert.deepEqual(JSON.parse(seen[2].body).attachments, [{ id: 'att_abcdef123456' }]);

  const deleted = await deleteBridgeAttachment(bridge, uploaded.id, { fetchImpl: mockFetch });
  assert.equal(deleted.deleted, true);
});

test('runTurnBasedChat sends userInlineParts alongside prompt (and allows image-only messages)', async () => {
  let capturedBody = null;
  const res = await runTurnBasedChat({
    apiKey: 'test-key',
    userMessage: '',
    userInlineParts: [{ inlineData: { mimeType: 'image/png', data: 'AQID' } }],
    fetchImpl: async (_url, init) => {
      capturedBody = JSON.parse(init.body);
      return new Response(
        JSON.stringify({
          candidates: [{ content: { parts: [{ text: 'I see the image.' }] }, finishReason: 'STOP' }],
        }),
        { status: 200 }
      );
    },
  });
  assert.equal(res.text, 'I see the image.');
  const parts = capturedBody.contents[0].parts;
  assert.equal(parts.length, 2);
  assert.equal(parts[1].inlineData.mimeType, 'image/png');
  assert.equal(parts[1].inlineData.data, 'AQID');
});

test('sidepanel.html exposes attachment CTA menu, file inputs, tab capture, staged tray, and drop zone', () => {
  const html = fs.readFileSync(SIDEPANEL_HTML_PATH, 'utf8');
  assert.match(html, /id="dropZoneOverlay"/);
  assert.match(html, /id="stagedAttachmentsBar"/);
  assert.match(html, /id="attachBtn"/);
  assert.match(html, /id="attachMenu"/);
  assert.match(html, /id="attachFilesMenuBtn"/);
  assert.match(html, /id="captureTabMenuBtn"/);
  assert.match(html, /id="fileUploadInput"/);
  assert.match(html, /id="dispatchAttachBtn"/);
  assert.match(html, /id="dispatchFileInput"/);
});
