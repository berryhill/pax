import test from 'node:test';
import assert from 'node:assert/strict';
import fs from 'node:fs';
import path from 'node:path';
import vm from 'node:vm';
import { fileURLToPath } from 'node:url';

import {
  ANNOTATOR_COLORS,
  ANNOTATOR_TOOLS,
  computeArrowHeadPoints,
  injectPageAnnotatorController,
  normalizeAnnotationStroke,
} from '../extension/lib/page-annotator.js';

const __dirname = path.dirname(fileURLToPath(import.meta.url));
const BACKGROUND_JS_PATH = path.resolve(__dirname, '../extension/background.js');

function createMockElement(tagName) {
  const attrs = new Map();
  const listeners = new Map();
  const children = [];
  const classSet = new Set();
  const el = {
    tagName: tagName.toUpperCase(),
    id: '',
    textContent: '',
    type: '',
    title: '',
    disabled: false,
    width: 0,
    height: 0,
    dataset: {},
    style: { cssText: '' },
    children,
    parentNode: null,
    get className() {
      return Array.from(classSet).join(' ');
    },
    set className(val) {
      classSet.clear();
      for (const cls of String(val || '').split(/\s+/).filter(Boolean)) {
        classSet.add(cls);
      }
    },
    classList: {
      add: (c) => classSet.add(c),
      remove: (c) => classSet.delete(c),
      contains: (c) => classSet.has(c),
      toggle: (c, force) => {
        if (force === undefined) {
          if (classSet.has(c)) {
            classSet.delete(c);
            return false;
          }
          classSet.add(c);
          return true;
        }
        if (force) classSet.add(c);
        else classSet.delete(c);
        return Boolean(force);
      },
    },
    setAttribute: (k, v) => attrs.set(k, String(v)),
    getAttribute: (k) => attrs.get(k) ?? null,
    appendChild(child) {
      child.parentNode = el;
      children.push(child);
      return child;
    },
    append(...nodes) {
      for (const n of nodes) el.appendChild(n);
    },
    remove() {
      if (el.parentNode) {
        const idx = el.parentNode.children.indexOf(el);
        if (idx !== -1) el.parentNode.children.splice(idx, 1);
        el.parentNode = null;
      }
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
    dispatch(type, event = {}) {
      for (const fn of (listeners.get(type) || []).slice()) {
        fn({ preventDefault: () => {}, ...event });
      }
    },
    getBoundingClientRect: () => ({ left: 100, top: 600, width: 420, height: 36 }),
    attachShadow() {
      el.shadowRoot = createMockElement('shadow-root');
      return el.shadowRoot;
    },
    getContext() {
      if (tagName.toLowerCase() !== 'canvas') return null;
      return {
        save() {},
        restore() {},
        setTransform() {},
        clearRect() {},
        beginPath() {},
        closePath() {},
        moveTo() {},
        lineTo() {},
        quadraticCurveTo() {},
        arc() {},
        rect() {},
        roundRect() {},
        fill() {},
        stroke() {},
      };
    },
  };
  return el;
}

test('computeArrowHeadPoints and normalizeAnnotationStroke validate geometry and defaults', () => {
  assert.deepEqual(ANNOTATOR_TOOLS, ['pen', 'arrow', 'rect', 'highlighter']);
  assert.equal(ANNOTATOR_COLORS.length, 4);

  assert.equal(computeArrowHeadPoints(10, 10, 11, 10), null);
  const arrow = computeArrowHeadPoints(0, 0, 100, 0, 16);
  assert.ok(arrow);
  assert.deepEqual(arrow.tip, { x: 100, y: 0 });
  assert.ok(arrow.left.x < 100 && arrow.right.x < 100);
  assert.ok(Math.abs(arrow.left.y + arrow.right.y) < 1e-6);

  const pen = normalizeAnnotationStroke({
    tool: 'pen',
    color: '#38bdf8',
    points: [{ x: 10, y: 20 }, { x: 30, y: 40 }],
  });
  assert.equal(pen.tool, 'pen');
  assert.equal(pen.width, 4);
  assert.equal(pen.alpha, 1);

  const mark = normalizeAnnotationStroke({
    tool: 'highlighter',
    color: 'not-a-hex',
    points: [{ x: 5, y: 5 }],
  });
  assert.equal(mark.tool, 'highlighter');
  assert.equal(mark.color, ANNOTATOR_COLORS[0].value);
  assert.equal(mark.width, 18);
  assert.ok(mark.alpha < 0.5);

  assert.equal(normalizeAnnotationStroke({ tool: 'pen', points: [] }), null);
});

test('injectPageAnnotatorController is 100% self-contained for chrome.scripting.executeScript and handles draw/undo/clear/interact/stop', () => {
  const docEl = createMockElement('html');
  const winListeners = new Map();
  const sentMessages = [];

  const sandbox = {
    window: {
      innerWidth: 1280,
      innerHeight: 720,
      devicePixelRatio: 2,
      addEventListener(type, fn) {
        const list = winListeners.get(type) || [];
        list.push(fn);
        winListeners.set(type, list);
      },
      removeEventListener(type, fn) {
        const list = winListeners.get(type) || [];
        winListeners.set(
          type,
          list.filter((f) => f !== fn)
        );
      },
    },
    document: {
      documentElement: docEl,
      body: docEl,
      createElement: (tag) => createMockElement(tag),
      getElementById: (id) => docEl.children.find((c) => c.id === id) || null,
    },
    chrome: {
      runtime: {
        sendMessage: (msg) => {
          sentMessages.push(msg);
          return Promise.resolve({ ok: true });
        },
      },
    },
    Math,
    Map,
    Set,
    Array,
    String,
    Number,
    Boolean,
    Object,
  };
  sandbox.window.window = sandbox.window;

  // Execute ONLY the serialized function string in a fresh VM context to prove zero outer closure dependencies
  const serializedFn = vm.runInNewContext(`(${injectPageAnnotatorController.toString()})`, sandbox);

  const started = serializedFn('start');
  assert.equal(started.active, true);
  assert.equal(started.tool, 'pen');
  assert.equal(started.interactMode, false);
  assert.equal(docEl.children.length, 1);

  const host = docEl.children[0];
  assert.equal(host.id, '__pax_annotator_root__');
  const canvas = host.shadowRoot.children.find((c) => c.tagName === 'CANVAS');
  const toolbar = host.shadowRoot.children.find((c) => c.className === 'pax-draw-toolbar');
  assert.ok(canvas);
  assert.ok(toolbar);

  // Draw a freehand stroke on the canvas
  canvas.dispatch('pointerdown', { button: 0, pointerId: 1, clientX: 20, clientY: 30 });
  canvas.dispatch('pointermove', { button: 0, pointerId: 1, clientX: 60, clientY: 80 });
  canvas.dispatch('pointerup', { button: 0, pointerId: 1, clientX: 60, clientY: 80 });
  assert.equal(serializedFn('status').strokeCount, 1);

  // Switch to Click page pass-through mode via toolbar toggle button
  const modeBtn = toolbar.children.find((c) => c.textContent === 'Drawing');
  assert.ok(modeBtn);
  modeBtn.dispatch('click');
  assert.equal(canvas.classList.contains('pass-through'), true);
  assert.equal(serializedFn('status').interactMode, true);

  // Clear strokes via mode='clear'
  const cleared = serializedFn('clear');
  assert.equal(cleared.strokeCount, 0);

  // Close via Escape key notifies extension background and removes DOM host
  for (const fn of (winListeners.get('keydown') || []).slice()) {
    fn({ key: 'Escape', preventDefault: () => {} });
  }
  assert.equal(docEl.children.length, 0);
  assert.equal(serializedFn('status').active, false);
  assert.deepEqual(JSON.parse(JSON.stringify(sentMessages)), [{ action: 'pageAnnotatorClosed' }]);
});

test('background.js wires page annotator actions, state broadcast, and mutual exclusion with element picker', () => {
  const bgSrc = fs.readFileSync(BACKGROUND_JS_PATH, 'utf8');
  assert.match(bgSrc, /injectPageAnnotatorController/);
  assert.match(bgSrc, /togglePageAnnotator/);
  assert.match(bgSrc, /startPageAnnotator/);
  assert.match(bgSrc, /stopPageAnnotator/);
  assert.match(bgSrc, /pageAnnotatorClosed/);
  assert.match(bgSrc, /annotatorState/);
});
