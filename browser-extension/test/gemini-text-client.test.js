import test from 'node:test';
import assert from 'node:assert/strict';
import {
  DEFAULT_TEXT_MODEL,
  fetchAvailableTextModels,
  filterAndSortGeminiTextModels,
  formatActiveTabContextPrompt,
  formatSelectedElementsContextPrompt,
  runTurnBasedChat,
} from '../extension/sidepanel/lib/gemini-text-client.js';

test('DEFAULT_TEXT_MODEL defaults to gemini-4-hydrogen', async () => {
  assert.equal(DEFAULT_TEXT_MODEL, 'gemini-4-hydrogen');

  let calledUrl = '';
  const result = await runTurnBasedChat({
    apiKey: 'fake-key',
    userMessage: 'Hello',
    fetchImpl: async (url) => {
      calledUrl = url;
      return {
        ok: true,
        status: 200,
        text: async () =>
          JSON.stringify({
            candidates: [{ content: { role: 'model', parts: [{ text: 'Hi from Hydrogen!' }] } }],
          }),
      };
    },
  });

  assert.match(calledUrl, /\/models\/gemini-4-hydrogen:generateContent\?key=fake-key$/);
  assert.equal(result.text, 'Hi from Hydrogen!');
});

test('runTurnBasedChat executes MCP tool-calling loop and returns final answer', async () => {
  const fetchCalls = [];
  const toolCalls = [];
  const toolResults = [];

  const mockResponses = [
    {
      candidates: [
        {
          content: {
            role: 'model',
            parts: [
              {
                functionCall: {
                  name: 'browser_inspect',
                  args: { max_elements: 20 },
                },
                thoughtSignature: 'sig-abc',
              },
            ],
          },
        },
      ],
    },
    {
      candidates: [
        {
          content: {
            role: 'model',
            parts: [{ text: 'The active page title is **Example Domain**.' }],
          },
          finishReason: 'STOP',
        },
      ],
    },
  ];

  const fetchImpl = async (url, init) => {
    fetchCalls.push({ url, body: JSON.parse(init.body) });
    const payload = mockResponses[fetchCalls.length - 1];
    return {
      ok: true,
      status: 200,
      text: async () => JSON.stringify(payload),
    };
  };

  const result = await runTurnBasedChat({
    apiKey: 'fake-gemini-key',
    model: 'gemini-2.5-flash',
    systemInstruction: 'You are Pax.',
    history: [
      { role: 'user', parts: [{ text: 'Hi' }] },
      { role: 'model', parts: [{ text: 'Hello!' }] },
    ],
    userMessage: 'What page is open?',
    tools: [
      {
        functionDeclarations: [
          {
            name: 'browser_inspect',
            description: 'Inspect active tab',
            parameters: {
              type: 'object',
              properties: { max_elements: { type: 'integer' } },
            },
          },
        ],
      },
    ],
    fetchImpl,
    onToolCall: async (call) => {
      toolCalls.push(call);
      return {
        isError: false,
        response: { title: 'Example Domain', url: 'https://example.com' },
        text: '{"title":"Example Domain"}',
      };
    },
    onToolResult: (rec) => toolResults.push(rec),
  });

  assert.equal(result.text, 'The active page title is **Example Domain**.');
  assert.equal(result.iterations, 2);
  assert.equal(result.toolCalls.length, 1);
  assert.equal(toolCalls.length, 1);
  assert.equal(toolCalls[0].name, 'browser_inspect');
  assert.equal(toolResults.length, 1);
  assert.equal(toolResults[0].isError, false);

  // Verify second Gemini request carried both preserved model parts and functionResponse
  assert.equal(fetchCalls.length, 2);
  assert.match(fetchCalls[0].url, /\/models\/gemini-2\.5-flash:generateContent\?key=fake-gemini-key$/);
  const secondContents = fetchCalls[1].body.contents;
  assert.equal(secondContents[secondContents.length - 2].role, 'model');
  assert.equal(secondContents[secondContents.length - 2].parts[0].thoughtSignature, 'sig-abc');
  assert.deepEqual(secondContents[secondContents.length - 1], {
    role: 'user',
    parts: [
      {
        functionResponse: {
          name: 'browser_inspect',
          response: { title: 'Example Domain', url: 'https://example.com' },
        },
      },
    ],
  });
});

test('runTurnBasedChat feeds tool errors back to Gemini gracefully and enforces maxIterations', async () => {
  let count = 0;
  const fetchImpl = async () => {
    count += 1;
    return {
      ok: true,
      status: 200,
      text: async () =>
        JSON.stringify({
          candidates: [
            {
              content: {
                role: 'model',
                parts: [{ functionCall: { name: 'flaky_tool', args: {} } }],
              },
            },
          ],
        }),
    };
  };

  const res = await runTurnBasedChat({
    apiKey: 'fake-key',
    userMessage: 'Run flaky tool',
    tools: [{ functionDeclarations: [{ name: 'flaky_tool', description: 'Flaky' }] }],
    maxIterations: 2,
    fetchImpl,
    onToolCall: async () => {
      throw new Error('Bridge offline');
    },
  });

  assert.equal(count, 2);
  assert.equal(res.iterations, 2);
  assert.equal(res.toolCalls[0].isError, true);
  assert.deepEqual(res.toolCalls[0].response, { error: 'Bridge offline' });
});

test('formatActiveTabContextPrompt formats tab metadata, text excerpt, and compact selectors', () => {
  const prompt = formatActiveTabContextPrompt({
    tab: { id: 7, title: 'Docs Page', url: 'https://example.org/docs' },
    textExcerpt: 'Welcome to the documentation.',
    snapshot: {
      elements: [{ selector: '#search', tag: 'input', placeholder: 'Search docs' }],
    },
  });

  assert.match(prompt, /Tab ID: 7/);
  assert.match(prompt, /Title: Docs Page/);
  assert.match(prompt, /URL: https:\/\/example\.org\/docs/);
  assert.match(prompt, /Welcome to the documentation\./);
  assert.match(prompt, /#search \| input \| Search docs/);
});

test('formatSelectedElementsContextPrompt formats read-only component clues, content, and dispatch guidance', () => {
  assert.equal(formatSelectedElementsContextPrompt([]), '');

  const prompt = formatSelectedElementsContextPrompt([
    {
      label: '<PricingCard>',
      title: 'Pricing — Example',
      url: 'https://example.com/pricing',
      selector: '#pricing-pro',
      breadcrumb: 'main > section#pricing > div#pricing-pro',
      rect: { x: 0, y: 0, width: 320, height: 440 },
      attributes: { 'data-testid': 'pro-plan', role: 'region' },
      framework: {
        framework: 'react',
        componentName: 'PricingCard',
        componentStack: ['PricingCard', 'PricingSection', 'App'],
        source: { fileName: 'src/components/PricingCard.tsx', lineNumber: 42, columnNumber: 5 },
      },
      text: 'Pro Plan\n$29/mo',
      links: [{ text: 'Get Started', href: 'https://example.com/signup' }],
      images: [{ alt: 'Badge', src: 'https://example.com/badge.png' }],
      fields: [{ tag: 'input', type: 'password', name: 'pw', value: '[REDACTED]', redacted: true }],
      html: '<div id="pricing-pro"><p>Pro Plan</p></div>',
    },
  ]);

  assert.match(prompt, /## Selected Page Components \(user picked, read-only reference\)/);
  assert.match(prompt, /Do NOT mutate the live webpage DOM/);
  assert.match(prompt, /dispatch_task\(agent, prompt\)/);
  assert.match(prompt, /### Component 1: <PricingCard>/);
  assert.match(prompt, /Component: \[react\] PricingCard \(stack: PricingCard > PricingSection > App\)/);
  assert.match(prompt, /Source hint: src\/components\/PricingCard\.tsx:42:5/);
  assert.match(prompt, /Selector: #pricing-pro/);
  assert.match(prompt, /Pro Plan\n\$29\/mo/);
  assert.match(prompt, /Get Started -> https:\/\/example\.com\/signup/);
  assert.match(prompt, /value="\[REDACTED\]"/);
  assert.match(prompt, /```html\n<div id="pricing-pro"><p>Pro Plan<\/p><\/div>\n```/);
});

test('globalThis.fetch receiver guard: McpSseClient and runTurnBasedChat bind fetch to globalThis', async () => {
  const originalFetch = globalThis.fetch;
  let observedReceivers = [];
  globalThis.fetch = async function strictWindowFetch() {
    if (this !== globalThis) {
      throw new TypeError("Failed to execute 'fetch' on 'Window': Illegal invocation");
    }
    observedReceivers.push(this);
    return {
      ok: true,
      status: 200,
      text: async () =>
        JSON.stringify({
          candidates: [{ content: { role: 'model', parts: [{ text: 'Bound OK' }] } }],
        }),
    };
  };

  try {
    const res = await runTurnBasedChat({
      apiKey: 'fake-key',
      userMessage: 'Check fetch binding',
    });
    assert.equal(res.text, 'Bound OK');
    assert.equal(observedReceivers.length, 1);
  } finally {
    globalThis.fetch = originalFetch;
  }
});

test('filterAndSortGeminiTextModels keeps Gemini 2.5+ generateContent models and pins gemini-4-hydrogen first', () => {
  const models = filterAndSortGeminiTextModels([
    { name: 'models/gemini-2.0-flash', supportedGenerationMethods: ['generateContent'] },
    { name: 'models/gemini-1.5-pro', supportedGenerationMethods: ['generateContent'] },
    { name: 'models/gemini-2.5-flash', supportedGenerationMethods: ['generateContent'] },
    { name: 'models/gemini-2.5-flash-native-audio-preview-12-2025', supportedGenerationMethods: ['bidiGenerateContent'] },
    { name: 'models/gemini-3.5-flash-lite', supportedGenerationMethods: ['generateContent'] },
    { name: 'models/gemini-3.8-flash', supportedGenerationMethods: ['generateContent'] },
    { name: 'models/gemini-4-carbon', supportedGenerationMethods: ['generateContent'] },
    { name: 'models/gemini-4-hydrogen', supportedGenerationMethods: ['generateContent'] },
    { name: 'models/gemini-3.1-flash-live-preview', supportedGenerationMethods: ['generateContent'] },
    { name: 'models/text-embedding-004', supportedGenerationMethods: ['embedContent'] },
    { name: 'models/gemini-2.5-flash-tts', supportedGenerationMethods: ['generateContent'] },
  ]);

  assert.deepEqual(
    models.map((m) => m.id),
    [
      'gemini-4-hydrogen',
      'gemini-4-carbon',
      'gemini-3.8-flash',
      'gemini-3.5-flash-lite',
      'gemini-2.5-flash',
    ]
  );
});

test('fetchAvailableTextModels fetches and filters v1beta/models cleanly', async () => {
  let calledUrl = '';
  const res = await fetchAvailableTextModels({
    apiKey: 'list-key',
    fetchImpl: async (url) => {
      calledUrl = url;
      return {
        ok: true,
        status: 200,
        text: async () =>
          JSON.stringify({
            models: [
              { name: 'models/gemini-3.5-flash-lite', supportedGenerationMethods: ['generateContent'] },
              { name: 'models/gemini-4-hydrogen', supportedGenerationMethods: ['generateContent'] },
              { name: 'models/gemini-2.0-flash', supportedGenerationMethods: ['generateContent'] },
            ],
          }),
      };
    },
  });

  assert.match(calledUrl, /\/models\?pageSize=100&key=list-key$/);
  assert.equal(res.ok, true);
  assert.deepEqual(
    res.models.map((m) => m.id),
    ['gemini-4-hydrogen', 'gemini-3.5-flash-lite']
  );
});
