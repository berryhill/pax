import test from 'node:test';
import assert from 'node:assert/strict';
import { ConversationStore } from '../extension/sidepanel/lib/conversation-store.js';
import { escapeHtml, renderMarkdownSafe } from '../extension/sidepanel/lib/markdown.js';

function createMemoryStorage() {
  const backing = new Map();
  return {
    async get(key) {
      return { [key]: backing.get(key) };
    },
    async set(obj) {
      for (const [k, v] of Object.entries(obj)) {
        backing.set(k, JSON.parse(JSON.stringify(v)));
      }
    },
  };
}

test('ConversationStore preserves unified timeline across Text -> Voice -> Text handoffs and persistence', async () => {
  const storage = createMemoryStorage();
  const store = new ConversationStore({ storage });

  // 1. Text turn
  store.addMessage({ role: 'user', mode: 'text', text: 'Summarize this tab' });
  store.addMessage({ role: 'assistant', mode: 'text', text: 'It is a documentation page.' });

  // 2. Voice turn with incremental transcript chunks + speaker switch
  store.appendLiveTranscript('user', 'Can you');
  store.appendLiveTranscript('user', 'open the API section?');
  store.appendLiveTranscript('assistant', 'Sure,');
  store.appendLiveTranscript('assistant', 'opening it now.');
  const finalized = store.finalizeLiveTurn();
  assert.equal(finalized.length, 1); // assistant was active; user was finalized on speaker switch

  // Tool chip + fleet update in timeline
  store.addMessage({
    role: 'tool',
    mode: 'voice',
    toolName: 'browser_command',
    toolArgs: { method: 'dom.click' },
    status: 'done',
  });
  store.addMessage({
    role: 'fleet_update',
    mode: 'system',
    text: 'Agent finished background build.',
  });

  // 3. Back to Text turn
  store.addMessage({ role: 'user', mode: 'text', text: 'Great, what next?' });

  await store.save();

  // Verify Gemini history preserves Text -> Voice -> Fleet -> Text seamlessly
  const history = store.toGeminiHistory();
  assert.equal(history.length, 5);
  assert.equal(history[0].role, 'user');
  assert.equal(history[0].parts[0].text, 'Summarize this tab');
  assert.equal(history[1].role, 'model');
  assert.equal(history[1].parts[0].text, 'It is a documentation page.');
  assert.equal(history[2].role, 'user');
  assert.equal(history[2].parts[0].text, 'Can you open the API section?');
  assert.equal(history[3].role, 'model');
  assert.equal(history[3].parts[0].text, 'Sure, opening it now.');
  // Consecutive fleet_update + user text turns are cleanly merged into one user turn
  assert.equal(history[4].role, 'user');
  assert.match(history[4].parts[0].text, /\[Fleet update\]: Agent finished background build\./);
  assert.match(history[4].parts[0].text, /Great, what next\?/);

  // Verify reload from chrome.storage.local equivalent
  const reloaded = new ConversationStore({ storage });
  await reloaded.load();
  assert.equal(reloaded.getMessages().length, store.getMessages().length);
  assert.equal(reloaded.sessionId, store.sessionId);

  // Mark synced & clear
  const unsynced = reloaded.getUnsyncedTurns();
  assert.equal(unsynced.length, 5);
  reloaded.markTurnsSynced(unsynced.map((t) => t.id));
  assert.equal(reloaded.getUnsyncedTurns().length, 0);

  await reloaded.clear();
  assert.equal(reloaded.getMessages().length, 0);
});

test('renderMarkdownSafe escapes HTML/XSS payloads while rendering code, formatting, lists, and safe links', () => {
  assert.equal(escapeHtml('<script>alert("x")</script>'), '&lt;script&gt;alert(&quot;x&quot;)&lt;/script&gt;');

  const xssAttempt =
    '<img src=x onerror=alert(1)> [click](javascript:alert(2)) **bold** `code` [visit https://example.com](https://example.com/a?x=1&y=2)';
  const html = renderMarkdownSafe(xssAttempt);

  assert.doesNotMatch(html, /<img\b/i);
  assert.doesNotMatch(html, /<[^>]+onerror=/i);
  assert.doesNotMatch(html, /href=["']javascript:/i);
  assert.match(html, /&lt;img src=x onerror=alert\(1\)&gt;/);
  assert.match(html, /<strong>bold<\/strong>/);
  assert.match(html, /<code>code<\/code>/);
  assert.match(
    html,
    /<a href="https:\/\/example\.com\/a\?x=1&amp;y=2" target="_blank" rel="noopener noreferrer">visit https:\/\/example\.com<\/a>/
  );

  const fenced = renderMarkdownSafe('```js\nconst x = 1 < 2;\n```\n- one\n- two');
  assert.match(fenced, /<pre><code class="lang-js">const x = 1 &lt; 2;<\/code><\/pre>/);
  assert.match(fenced, /<ul><li>one<\/li><li>two<\/li><\/ul>/);
});
