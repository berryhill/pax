import test from 'node:test';
import assert from 'node:assert/strict';
import {
  buildPickedElementLabel,
  formatPickedElementLiveNotice,
  injectElementPickerController,
  isSensitiveField,
  normalizeFrameworkMetadata,
  normalizePickedElement,
  probeFrameworkMetadataInMainWorld,
  sanitizeHtmlSnippet,
} from '../extension/lib/element-picker.js';

test('isSensitiveField flags passwords, tokens, csrf, and auth fields without false positives', () => {
  assert.equal(isSensitiveField({ type: 'password', name: 'pw' }), true);
  assert.equal(isSensitiveField({ type: 'text', name: 'api_key' }), true);
  assert.equal(isSensitiveField({ type: 'hidden', name: 'csrf_token' }), true);
  assert.equal(isSensitiveField({ type: 'text', autocomplete: 'current-password' }), true);
  assert.equal(isSensitiveField({ type: 'text', id: 'authBearerToken' }), true);

  assert.equal(isSensitiveField({ type: 'email', name: 'work_email', id: 'email' }), false);
  assert.equal(isSensitiveField({ type: 'search', name: 'query', label: 'Search docs' }), false);
  assert.equal(isSensitiveField({ type: 'text', name: 'plan_name' }), false);
});

test('sanitizeHtmlSnippet strips scripts/styles/svg bodies/data URIs, redacts sensitive inputs, and truncates', () => {
  const bigDataUri = `data:image/png;base64,${'A'.repeat(120)}`;
  const rawHtml = `
    <section class="pricing">
      <!-- hidden note -->
      <script>alert("xss")</script>
      <style>.pricing { color: red; }</style>
      <svg viewBox="0 0 24 24"><path d="M0 0 L100 100 Z"></path></svg>
      <img src="${bigDataUri}" alt="Badge" />
      <input type="password" name="user_pass" value="super-secret-42" />
      <input type="hidden" name="csrf_token" value="tok-999" />
      <input type="email" name="email" value="hello@example.com" />
      <p>Pro Plan — $29/mo</p>
    </section>
  `;

  const sanitized = sanitizeHtmlSnippet(rawHtml, 2000);
  assert.doesNotMatch(sanitized, /<script/i);
  assert.doesNotMatch(sanitized, /<style/i);
  assert.doesNotMatch(sanitized, /hidden note/);
  assert.match(sanitized, /<svg viewBox="0 0 24 24"><!-- svg omitted --><\/svg>/);
  assert.match(sanitized, /src="data:\[omitted\]"/);
  assert.doesNotMatch(sanitized, /super-secret-42/);
  assert.doesNotMatch(sanitized, /tok-999/);
  assert.match(sanitized, /value="\[REDACTED\]"/);
  assert.match(sanitized, /value="hello@example\.com"/);
  assert.match(sanitized, /Pro Plan — \$29\/mo/);

  const truncated = sanitizeHtmlSnippet(`<div>${'x'.repeat(500)}</div>`, 80);
  assert.ok(truncated.length <= 80);
  assert.match(truncated, /<!-- truncated -->$/);
});

test('normalizePickedElement normalizes DOM, framework clues, links/images dedupe, and secret redaction', () => {
  const normalized = normalizePickedElement(
    {
      tag: 'DIV',
      elementId: 'pricing-pro',
      classes: ['card', 'card-featured'],
      selector: '#pricing-pro',
      breadcrumb: 'main > section#pricing > div#pricing-pro',
      role: 'region',
      ariaLabel: 'Pro tier',
      attributes: { 'data-testid': 'pro-card', role: 'region' },
      rect: { x: 10.4, y: 20.6, width: 320.2, height: 410.8 },
      text: 'Pro Plan\n\n\n\n$29/mo',
      html: '<div id="pricing-pro"><input type="password" value="pw123"><p>Pro Plan</p></div>',
      links: [
        { text: 'Start Trial', href: 'https://example.com/signup' },
        { text: 'Start Trial', href: 'https://example.com/signup' },
      ],
      images: [
        { alt: 'Icon', src: `data:image/svg+xml;base64,${'B'.repeat(80)}` },
      ],
      fields: [
        { tag: 'input', type: 'password', name: 'password', value: 'pw123' },
        { tag: 'input', type: 'email', name: 'email', value: 'user@example.com' },
      ],
    },
    {
      tab: { id: 12, title: 'Pricing — Example', url: 'https://example.com/pricing' },
      framework: {
        framework: 'react',
        componentName: 'PricingCard',
        componentStack: ['PricingCard', 'PricingGrid', 'App'],
        source: { fileName: 'src/components/PricingCard.tsx', lineNumber: 42, columnNumber: 5 },
      },
    }
  );

  assert.equal(normalized.tabId, 12);
  assert.equal(normalized.url, 'https://example.com/pricing');
  assert.equal(normalized.title, 'Pricing — Example');
  assert.equal(normalized.label, '<PricingCard>');
  assert.equal(normalized.rect.width, 320);
  assert.equal(normalized.rect.height, 411);
  assert.equal(normalized.text, 'Pro Plan\n\n$29/mo');
  assert.doesNotMatch(normalized.html, /pw123/);
  assert.equal(normalized.links.length, 1);
  assert.equal(normalized.images[0].src, 'data:[omitted]');
  assert.equal(normalized.fields[0].value, '[REDACTED]');
  assert.equal(normalized.fields[0].redacted, true);
  assert.equal(normalized.fields[1].value, 'user@example.com');
  assert.equal(normalized.fields[1].redacted, false);
  assert.deepEqual(normalized.framework.source, {
    fileName: 'src/components/PricingCard.tsx',
    lineNumber: 42,
    columnNumber: 5,
  });
});

test('buildPickedElementLabel falls back cleanly across framework, id, data-testid, class, aria-label, and tag', () => {
  assert.equal(
    buildPickedElementLabel({ tag: 'div', framework: { componentName: 'HeroBanner' } }),
    '<HeroBanner>'
  );
  assert.equal(buildPickedElementLabel({ tag: 'section', elementId: 'faq' }), 'section#faq');
  assert.equal(
    buildPickedElementLabel({ tag: 'button', attributes: { 'data-testid': 'cta-buy' } }),
    'button[cta-buy]'
  );
  assert.equal(buildPickedElementLabel({ tag: 'article', classes: ['post-card'] }), 'article.post-card');
  assert.equal(buildPickedElementLabel({ tag: 'nav', ariaLabel: 'Primary' }), 'nav "Primary"');
  assert.equal(buildPickedElementLabel({ tag: 'footer' }), 'footer');
});

test('normalizeFrameworkMetadata handles empty/invalid payloads safely', () => {
  assert.equal(normalizeFrameworkMetadata(null), null);
  assert.equal(normalizeFrameworkMetadata({}), null);
  const fw = normalizeFrameworkMetadata({
    framework: 'Vue',
    componentStack: ['PricingCard', 'HomeView'],
    source: { fileName: 'src/PricingCard.vue' },
  });
  assert.deepEqual(fw, {
    framework: 'vue',
    componentName: 'PricingCard',
    componentStack: ['PricingCard', 'HomeView'],
    source: { fileName: 'src/PricingCard.vue', lineNumber: null, columnNumber: null },
  });
});

test('formatPickedElementLiveNotice creates a read-only Live voice dispatch notice', () => {
  const notice = formatPickedElementLiveNotice({
    label: '<PricingCard>',
    title: 'Pricing',
    url: 'https://example.com/pricing',
    selector: '#pricing-pro',
    framework: {
      framework: 'react',
      componentName: 'PricingCard',
      componentStack: ['PricingCard', 'App'],
      source: { fileName: 'src/PricingCard.tsx', lineNumber: 18, columnNumber: null },
    },
    text: 'Pro Plan $29/mo',
    html: '<div id="pricing-pro">Pro Plan</div>',
  });

  assert.match(notice, /read-only reference/);
  assert.match(notice, /PricingCard/);
  assert.match(notice, /src\/PricingCard\.tsx:18/);
  assert.match(notice, /dispatch_task/);
});

test('probeFrameworkMetadataInMainWorld is self-contained and reads React, Vue, and Svelte metadata', () => {
  // Reconstruct via Function() to guarantee zero outer-scope closure references for executeScript
  const serializedProbe = new Function(`return (${probeFrameworkMetadataInMainWorld.toString()});`)();
  const serializedOverlay = new Function(`return (${injectElementPickerController.toString()});`)();
  assert.equal(typeof serializedProbe, 'function');
  assert.equal(typeof serializedOverlay, 'function');

  const prevDocument = globalThis.document;
  try {
    // React fiber
    function PricingCard() {}
    function App() {}
    const reactEl = {
      __reactFiber$test: {
        type: 'div',
        _debugSource: { fileName: 'src/PricingCard.tsx', lineNumber: 24, columnNumber: 3 },
        return: {
          type: PricingCard,
          return: { type: App, return: null },
        },
      },
    };
    globalThis.document = { querySelector: () => reactEl, elementFromPoint: () => null };
    const reactMeta = serializedProbe('#card', null);
    assert.deepEqual(reactMeta, {
      framework: 'react',
      componentName: 'PricingCard',
      componentStack: ['PricingCard', 'App'],
      source: { fileName: 'src/PricingCard.tsx', lineNumber: 24, columnNumber: 3 },
    });

    // Vue 3 component
    const vueEl = {
      __vueParentComponent: {
        type: { name: 'HeroCard', __file: 'src/HeroCard.vue' },
        parent: { type: { __name: 'LandingPage' }, parent: null },
      },
    };
    globalThis.document = { querySelector: () => vueEl, elementFromPoint: () => null };
    const vueMeta = serializedProbe('#hero', null);
    assert.deepEqual(vueMeta, {
      framework: 'vue',
      componentName: 'HeroCard',
      componentStack: ['HeroCard', 'LandingPage'],
      source: { fileName: 'src/HeroCard.vue', lineNumber: null, columnNumber: null },
    });

    // Svelte dev meta
    const svelteEl = {
      parentElement: {
        __svelte_meta: { loc: { file: 'src/routes/Stats.svelte', line: 9, column: 2 } },
      },
    };
    globalThis.document = { querySelector: () => svelteEl, elementFromPoint: () => null };
    const svelteMeta = serializedProbe('#stats', null);
    assert.deepEqual(svelteMeta, {
      framework: 'svelte',
      componentName: 'Stats',
      componentStack: ['Stats'],
      source: { fileName: 'src/routes/Stats.svelte', lineNumber: 10, columnNumber: 3 },
    });
  } finally {
    globalThis.document = prevDocument;
  }
});
