#!/usr/bin/env node
/**
 * Export raster PNG app icons and Open Graph card from Pax SVG masters,
 * and sync public brand assets into website/public/.
 */
import fs from 'node:fs';
import path from 'node:path';
import { fileURLToPath } from 'node:url';
import { createRequire } from 'node:module';

const __filename = fileURLToPath(import.meta.url);
const __dirname = path.dirname(__filename);
const designDir = path.resolve(__dirname, '..');
const repoRoot = path.resolve(designDir, '..');
const websitePublic = path.join(repoRoot, 'website', 'public');

// Resolve @resvg/resvg-js from website/node_modules
const require = createRequire(path.join(repoRoot, 'website', 'package.json'));
const { Resvg } = require('@resvg/resvg-js');

function ensureDir(dir) {
  fs.mkdirSync(dir, { recursive: true });
}

function renderSvgToPng(svgPath, outPath, width) {
  const svg = fs.readFileSync(svgPath, 'utf8');
  const resvg = new Resvg(svg, {
    fitTo: { mode: 'width', value: width },
    font: {
      loadSystemFonts: true,
      defaultFontFamily: 'DejaVu Sans',
    },
  });
  const pngData = resvg.render();
  const pngBuffer = pngData.asPng();
  ensureDir(path.dirname(outPath));
  fs.writeFileSync(outPath, pngBuffer);
  return pngBuffer.length;
}

function copyFile(src, dest) {
  if (!fs.existsSync(src)) return false;
  ensureDir(path.dirname(dest));
  fs.copyFileSync(src, dest);
  return true;
}

const appIconSvg = path.join(designDir, 'logos', 'pax-app-icon.svg');
const ogCardSvg = path.join(designDir, 'social', 'og-card.svg');
const setupDiagramSvg = path.join(designDir, 'diagrams', 'pax-current-setup.svg');
const iconsOut = path.join(designDir, 'icons');

const iconSizes = [
  { size: 16, name: 'pax-icon-16.png' },
  { size: 32, name: 'pax-icon-32.png' },
  { size: 48, name: 'pax-icon-48.png' },
  { size: 128, name: 'pax-icon-128.png' },
  { size: 180, name: 'apple-touch-icon.png' },
  { size: 192, name: 'pax-icon-192.png' },
  { size: 512, name: 'pax-icon-512.png' },
];

for (const { size, name } of iconSizes) {
  const bytes = renderSvgToPng(appIconSvg, path.join(iconsOut, name), size);
  console.log(`Rendered design/icons/${name} (${size}x${size}, ${bytes} bytes)`);
}

const ogBytes = renderSvgToPng(ogCardSvg, path.join(designDir, 'social', 'og-card.png'), 1200);
console.log(`Rendered design/social/og-card.png (1200x630, ${ogBytes} bytes)`);

if (fs.existsSync(setupDiagramSvg)) {
  const diagBytes = renderSvgToPng(
    setupDiagramSvg,
    path.join(designDir, 'diagrams', 'pax-current-setup.png'),
    1600,
  );
  console.log(`Rendered design/diagrams/pax-current-setup.png (1600px wide, ${diagBytes} bytes)`);
}

// Sync website/public assets
const copies = [
  [path.join(designDir, 'icons', 'favicon.svg'), path.join(websitePublic, 'favicon.svg')],
  [path.join(designDir, 'icons', 'pax-icon-32.png'), path.join(websitePublic, 'favicon-32.png')],
  [path.join(designDir, 'icons', 'apple-touch-icon.png'), path.join(websitePublic, 'apple-touch-icon.png')],
  [path.join(designDir, 'icons', 'pax-icon-192.png'), path.join(websitePublic, 'icon-192.png')],
  [path.join(designDir, 'icons', 'pax-icon-512.png'), path.join(websitePublic, 'icon-512.png')],
  [path.join(designDir, 'social', 'og-card.png'), path.join(websitePublic, 'og-card.png')],
  [path.join(designDir, 'logos', 'pax-mark.svg'), path.join(websitePublic, 'brand', 'pax-mark.svg')],
  [path.join(designDir, 'logos', 'pax-mark-light.svg'), path.join(websitePublic, 'brand', 'pax-mark-light.svg')],
  [path.join(designDir, 'logos', 'pax-mark-mono-light.svg'), path.join(websitePublic, 'brand', 'pax-mark-mono-light.svg')],
  [path.join(designDir, 'logos', 'pax-mark-mono-dark.svg'), path.join(websitePublic, 'brand', 'pax-mark-mono-dark.svg')],
  [path.join(designDir, 'logos', 'pax-wordmark-dark.svg'), path.join(websitePublic, 'brand', 'pax-wordmark-dark.svg')],
  [path.join(designDir, 'logos', 'pax-wordmark-light.svg'), path.join(websitePublic, 'brand', 'pax-wordmark-light.svg')],
  [path.join(designDir, 'logos', 'pax-app-icon.svg'), path.join(websitePublic, 'brand', 'pax-app-icon.svg')],
  [path.join(designDir, 'artwork', 'hero-orb.jpg'), path.join(websitePublic, 'images', 'hero-orb.jpg')],
  [path.join(designDir, 'diagrams', 'pax-current-setup.svg'), path.join(websitePublic, 'diagrams', 'pax-current-setup.svg')],
  [path.join(designDir, 'diagrams', 'pax-current-setup.png'), path.join(websitePublic, 'diagrams', 'pax-current-setup.png')],
];

for (const [src, dest] of copies) {
  if (copyFile(src, dest)) {
    console.log(`Synced ${path.relative(repoRoot, dest)}`);
  }
}
