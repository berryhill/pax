import test from 'node:test';
import assert from 'node:assert/strict';
import fs from 'node:fs';
import path from 'node:path';
import { fileURLToPath } from 'node:url';

import {
  isChatGptConversationUrl,
  normalizeExtractedChatGptThread,
  parseChatGptConversationUrl,
} from '../extension/lib/chatgpt-extractor.js';
import { syncChatGptThread } from '../extension/sidepanel/lib/mcp-client.js';

const __dirname = path.dirname(fileURLToPath(import.meta.url));
const EXT_DIR = path.resolve(__dirname, '../extension');

test('parseChatGptConversationUrl matches standard and custom GPT conversation URLs only', () => {
  assert.deepEqual(
    parseChatGptConversationUrl('https://chatgpt.com/c/674f12ab-90cd-4ef1-9999-abcdef123456'),
    {
      conversationId: '674f12ab-90cd-4ef1-9999-abcdef123456',
      gizmoId: null,
      canonicalUrl: 'https://chatgpt.com/c/674f12ab-90cd-4ef1-9999-abcdef123456',
    }
  );

  assert.deepEqual(
    parseChatGptConversationUrl('https://chatgpt.com/g/g-p-architect123/c/thread-abc-99?model=o3'),
    {
      conversationId: 'thread-abc-99',
      gizmoId: 'g-p-architect123',
      canonicalUrl: 'https://chatgpt.com/g/g-p-architect123/c/thread-abc-99',
    }
  );

  assert.equal(isChatGptConversationUrl('https://chat.openai.com/c/legacy-conv-42'), true);
  assert.equal(isChatGptConversationUrl('https://chatgpt.com/'), false);
  assert.equal(isChatGptConversationUrl('https://chatgpt.com/gpts'), false);
  assert.equal(isChatGptConversationUrl('https://example.com/c/12345'), false);
  assert.equal(isChatGptConversationUrl(null), false);
});

test('normalizeExtractedChatGptThread cleans titles, strips noise, and produces bridge batch shape', () => {
  const conv = normalizeExtractedChatGptThread(
    {
      title: 'Pax Bridge Sync Notes | ChatGPT',
      url: 'https://chatgpt.com/g/g-pax/c/thread-1234',
      turns: [
        { role: 'user', content: '  How do we sync threads?  ' },
        { role: 'system', content: 'ignore me' },
        { role: 'assistant', content: '   ' },
        { role: 'assistant', content: 'POST them to /api/v1/imports/chatgpt/batch.' },
      ],
    },
    { nowSec: 1733200000 }
  );

  assert.deepEqual(conv, {
    conversation_id: 'thread-1234',
    title: 'Pax Bridge Sync Notes',
    gizmo_id: 'g-pax',
    source_url: 'https://chatgpt.com/g/g-pax/c/thread-1234',
    origin: 'chrome',
    updated_at: 1733200000,
    turns: [
      { turn_index: 0, role: 'user', content: 'How do we sync threads?' },
      { turn_index: 1, role: 'assistant', content: 'POST them to /api/v1/imports/chatgpt/batch.' },
    ],
  });

  assert.throws(
    () => normalizeExtractedChatGptThread({ url: 'https://chatgpt.com/', turns: [{ role: 'user', content: 'hi' }] }),
    /not an open ChatGPT conversation/
  );
  assert.throws(
    () => normalizeExtractedChatGptThread({ url: 'https://chatgpt.com/c/abcd1234', turns: [] }),
    /No conversation turns/
  );
});

test('syncChatGptThread signs and POSTs to /api/v1/imports/chatgpt/batch with X-Pax-Client: chrome', async () => {
  const calls = [];
  const fakeFetch = async (url, init) => {
    calls.push({ url, init });
    return {
      ok: true,
      status: 200,
      async json() {
        return { imported: 1, updated: 0, skipped: 0, message_count: 2 };
      },
    };
  };

  const authSigner = async ({ method, url, body }) => ({
    'X-Pax-Device-Id': 'dev-chrome-1',
    'X-Pax-Signature': `sig:${method}:${url.length}:${body.length}`,
  });

  const conversation = normalizeExtractedChatGptThread(
    {
      title: 'Test Thread',
      url: 'https://chatgpt.com/c/thread-9999',
      turns: [
        { role: 'user', content: 'Hello' },
        { role: 'assistant', content: 'Hi!' },
      ],
    },
    { nowSec: 1733200000 }
  );

  const res = await syncChatGptThread({
    httpUrl: 'http://127.0.0.1:8765/',
    authSigner,
    conversation,
    fetchImpl: fakeFetch,
  });

  assert.equal(res.ok, true);
  assert.equal(res.imported, 1);
  assert.equal(calls.length, 1);
  assert.equal(calls[0].url, 'http://127.0.0.1:8765/api/v1/imports/chatgpt/batch');
  assert.equal(calls[0].init.method, 'POST');
  assert.equal(calls[0].init.headers['X-Pax-Client'], 'chrome');
  assert.equal(calls[0].init.headers['X-Pax-Device-Id'], 'dev-chrome-1');
  const parsedBody = JSON.parse(calls[0].init.body);
  assert.equal(parsedBody.origin, 'chrome');
  assert.equal(parsedBody.conversations.length, 1);
  assert.equal(parsedBody.conversations[0].conversation_id, 'thread-9999');
});

test('manifest adds zero content_scripts and sidepanel exposes hidden #syncChatGptBtn', () => {
  const manifest = JSON.parse(fs.readFileSync(path.join(EXT_DIR, 'manifest.json'), 'utf8'));
  assert.equal(manifest.content_scripts, undefined);

  const html = fs.readFileSync(path.join(EXT_DIR, 'sidepanel', 'sidepanel.html'), 'utf8');
  assert.match(html, /id="syncChatGptBtn"[^>]*class="[^"]*\bhidden\b[^"]*"/);
  const bgSrc = fs.readFileSync(path.join(EXT_DIR, 'background.js'), 'utf8');
  assert.match(bgSrc, /extractChatGptThread/);
  assert.match(bgSrc, /world:\s*'ISOLATED'/);
});
