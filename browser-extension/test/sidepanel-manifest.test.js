import test from 'node:test';
import assert from 'node:assert/strict';
import fs from 'node:fs';
import path from 'node:path';
import { fileURLToPath } from 'node:url';

const __dirname = path.dirname(fileURLToPath(import.meta.url));
const EXT_DIR = path.resolve(__dirname, '../extension');

test('manifest.json configures MV3 sidePanel, toolbar action, and keyboard command', () => {
  const manifest = JSON.parse(fs.readFileSync(path.join(EXT_DIR, 'manifest.json'), 'utf8'));

  assert.equal(manifest.manifest_version, 3);
  assert.ok(typeof manifest.key === 'string' && manifest.key.length > 200, 'manifest must pin public key for stable extension ID');
  assert.ok(Array.isArray(manifest.permissions), 'permissions must be an array');
  assert.ok(manifest.permissions.includes('sidePanel'), 'manifest must declare sidePanel permission');
  assert.deepEqual(manifest.side_panel, { default_path: 'sidepanel/sidepanel.html' });

  // Removing default_popup allows openPanelOnActionClick to open the persistent Side Panel
  assert.equal(manifest.action?.default_popup, undefined);
  assert.ok(manifest.action?.default_title);

  // Keyboard shortcuts to toggle side panel and activate element picker
  assert.ok(manifest.commands?._execute_action, 'manifest should define _execute_action command');
  assert.ok(manifest.commands._execute_action.suggested_key?.default);
  assert.ok(manifest.commands?.['pick-element'], 'manifest should define pick-element command');
  assert.ok(manifest.commands['pick-element'].suggested_key?.default);

  // Side panel target file exists on disk
  assert.ok(
    fs.existsSync(path.join(EXT_DIR, manifest.side_panel.default_path)),
    'side_panel.default_path must exist'
  );
});

test('sidepanel HTML pages obey strict MV3 CSP (zero inline scripts or inline event handlers)', () => {
  const htmlFiles = [
    path.join(EXT_DIR, 'sidepanel', 'sidepanel.html'),
    path.join(EXT_DIR, 'sidepanel', 'mic-permission.html'),
  ];

  for (const filePath of htmlFiles) {
    assert.ok(fs.existsSync(filePath), `Expected HTML file to exist: ${filePath}`);
    const html = fs.readFileSync(filePath, 'utf8');

    // Every <script> tag must load an external src and contain no inline body
    const scriptTags = [...html.matchAll(/<script\b([^>]*)>([\s\S]*?)<\/script>/gi)];
    assert.ok(scriptTags.length >= 1, `${path.basename(filePath)} must reference a module script`);
    for (const [, attrs, body] of scriptTags) {
      assert.match(attrs, /\bsrc=["'][^"']+["']/i, 'script tag must use external src');
      assert.equal(body.trim(), '', 'inline <script> content is forbidden by MV3 CSP');
    }

    // No inline DOM event handlers (onclick=, oninput=, onload=, etc.)
    assert.doesNotMatch(
      html,
      /\son[a-z]+\s*=/i,
      `${path.basename(filePath)} must not contain inline on* event handlers`
    );
  }
});

test('AudioWorklet processor exists and is referenced via chrome.runtime.getURL', () => {
  const workletPath = path.join(EXT_DIR, 'sidepanel', 'audio', 'pcm-capture-processor.js');
  assert.ok(fs.existsSync(workletPath), 'pcm-capture-processor.js must exist');

  const audioIoSrc = fs.readFileSync(
    path.join(EXT_DIR, 'sidepanel', 'audio', 'audio-io.js'),
    'utf8'
  );
  assert.match(
    audioIoSrc,
    /chrome\.runtime\.getURL\(['"]sidepanel\/audio\/pcm-capture-processor\.js['"]\)/
  );
});

test('background.js enables openPanelOnActionClick and supports sidepanel + popup ports', () => {
  const bgSrc = fs.readFileSync(path.join(EXT_DIR, 'background.js'), 'utf8');
  assert.match(bgSrc, /setPanelBehavior\(\{\s*openPanelOnActionClick:\s*true\s*\}\)/);
  assert.match(bgSrc, /pax-sidepanel/);
  assert.match(bgSrc, /pax-popup/);
  assert.match(bgSrc, /getActiveTabContext/);
  assert.match(bgSrc, /commands\.onCommand/);
  assert.match(bgSrc, /toggleElementPicker/);
  assert.match(bgSrc, /elementPicked/);
  assert.match(bgSrc, /storage\.onChanged/);
});
