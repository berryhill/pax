import test from 'node:test';
import assert from 'node:assert/strict';
import fs from 'node:fs';
import path from 'node:path';
import { fileURLToPath } from 'node:url';

const __filename = fileURLToPath(import.meta.url);
const __dirname = path.dirname(__filename);
const websiteDir = path.resolve(__dirname, '..');
const repoRoot = path.resolve(websiteDir, '..');
const designDir = path.join(repoRoot, 'design');
const distDir = path.join(websiteDir, 'dist');

test('design tokens JSON is valid and matches Pax v3 dark/light canonical accents', () => {
  const tokensPath = path.join(designDir, 'tokens', 'tokens.json');
  const tokens = JSON.parse(fs.readFileSync(tokensPath, 'utf8'));

  assert.equal(tokens.meta.brand, 'Pax');
  assert.equal(tokens.meta.defaultTheme, 'dark');
  assert.equal(tokens.color.dark.bg, '#0B0F17');
  assert.equal(tokens.color.dark.accent, '#2DD4BF');
  assert.equal(tokens.color.light.bg, '#F8FAFC');
  assert.equal(tokens.color.light.accent, '#0D9488');
});

test('all SVG logo masters, exported PNG icons, artwork, and OG card exist', () => {
  const expectedFiles = [
    'logos/pax-mark.svg',
    'logos/pax-mark-light.svg',
    'logos/pax-mark-mono-light.svg',
    'logos/pax-mark-mono-dark.svg',
    'logos/pax-wordmark-dark.svg',
    'logos/pax-wordmark-light.svg',
    'logos/pax-app-icon.svg',
    'icons/favicon.svg',
    'icons/pax-icon-16.png',
    'icons/pax-icon-32.png',
    'icons/pax-icon-48.png',
    'icons/pax-icon-128.png',
    'icons/pax-icon-192.png',
    'icons/pax-icon-512.png',
    'icons/apple-touch-icon.png',
    'social/og-card.svg',
    'social/og-card.png',
    'diagrams/pax-current-setup.svg',
    'diagrams/pax-current-setup.png',
    'artwork/hero-orb.jpg',
  ];

  for (const rel of expectedFiles) {
    const full = path.join(designDir, rel);
    assert.ok(fs.existsSync(full), `Missing design asset: ${rel}`);
    const stat = fs.statSync(full);
    assert.ok(stat.size > 200, `Design asset unexpectedly small (${stat.size}B): ${rel}`);
  }
});

test('production Vite build exists and references synced public assets', () => {
  const indexHtmlPath = path.join(distDir, 'index.html');
  assert.ok(fs.existsSync(indexHtmlPath), 'Run npm run build before npm test');

  const html = fs.readFileSync(indexHtmlPath, 'utf8');
  assert.match(html, /Your personal AI across/);
  assert.match(html, /og-card\.png/);
  assert.match(html, /pax-wordmark-dark\.svg/);
  assert.match(html, /hero-orb\.jpg/);

  // Keep internal architecture plumbing off the public product landing page
  for (const forbidden of [/Lane 1/i, /Lane 2/i, /Pipecat/i, /BidiGenerateContent/i, /pax-fleet-bridge/i, /Ed25519/i, /MCP SSE/i]) {
    assert.doesNotMatch(html, forbidden, `Public landing page should not expose internal plumbing: ${forbidden}`);
  }

  const requiredDistAssets = [
    'favicon.svg',
    'og-card.png',
    'brand/pax-wordmark-dark.svg',
    'brand/pax-wordmark-light.svg',
    'brand/pax-app-icon.svg',
    'images/hero-orb.jpg',
    'diagrams/pax-current-setup.svg',
    'diagrams/pax-current-setup.png',
  ];
  for (const rel of requiredDistAssets) {
    assert.ok(fs.existsSync(path.join(distDir, rel)), `Missing built asset: dist/${rel}`);
  }
});
