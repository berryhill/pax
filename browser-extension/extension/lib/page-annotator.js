/**
 * On-page browser drawing & annotation overlay for Pax.
 *
 * Injected on-demand into any active `http(s)` tab via `chrome.scripting.executeScript`
 * (zero permanent content scripts, zero extra manifest permissions). Renders a
 * full-viewport HiDPI Shadow-DOM canvas with Pen, Arrow, Box, Highlighter, color
 * swatches, Draw/Interact pass-through toggle, Undo, Clear, and draggable toolbar.
 * Works both during screen recordings and before taking tab screenshots.
 */

export const ANNOTATOR_TOOLS = Object.freeze(['pen', 'arrow', 'rect', 'highlighter']);

export const ANNOTATOR_COLORS = Object.freeze([
  { id: 'red', label: 'Red', value: '#ef4444' },
  { id: 'amber', label: 'Amber', value: '#f59e0b' },
  { id: 'cyan', label: 'Cyan', value: '#38bdf8' },
  { id: 'emerald', label: 'Green', value: '#34d399' },
]);

/**
 * Compute triangle wing coordinates for an arrowhead pointing from (x1, y1) -> (x2, y2).
 * Returns null if the arrow length is too short (< 2px).
 */
export function computeArrowHeadPoints(
  x1,
  y1,
  x2,
  y2,
  headLength = 16,
  spreadRad = Math.PI / 6
) {
  const dx = Number(x2) - Number(x1);
  const dy = Number(y2) - Number(y1);
  const len = Math.hypot(dx, dy);
  if (!Number.isFinite(len) || len < 2) return null;
  const angle = Math.atan2(dy, dx);
  const clampedHead = Math.min(headLength, Math.max(8, len * 0.45));
  return {
    tip: { x: Number(x2), y: Number(y2) },
    left: {
      x: Number(x2) - clampedHead * Math.cos(angle - spreadRad),
      y: Number(y2) - clampedHead * Math.sin(angle - spreadRad),
    },
    right: {
      x: Number(x2) - clampedHead * Math.cos(angle + spreadRad),
      y: Number(y2) - clampedHead * Math.sin(angle + spreadRad),
    },
  };
}

/**
 * Normalize and validate an annotation stroke object.
 */
export function normalizeAnnotationStroke(raw) {
  if (!raw || typeof raw !== 'object') return null;
  const tool = ANNOTATOR_TOOLS.includes(raw.tool) ? raw.tool : 'pen';
  const color =
    typeof raw.color === 'string' && /^#[0-9a-fA-F]{3,8}$/.test(raw.color.trim())
      ? raw.color.trim()
      : ANNOTATOR_COLORS[0].value;
  const points = Array.isArray(raw.points)
    ? raw.points
        .filter((p) => p && Number.isFinite(Number(p.x)) && Number.isFinite(Number(p.y)))
        .map((p) => ({ x: Number(p.x), y: Number(p.y) }))
    : [];
  if (points.length === 0) return null;
  const defaultWidth = tool === 'highlighter' ? 18 : 4;
  const width = Math.max(1, Math.min(48, Number(raw.width) || defaultWidth));
  const defaultAlpha = tool === 'highlighter' ? 0.34 : 1;
  const alpha = Math.max(0.1, Math.min(1, Number(raw.alpha) || defaultAlpha));
  return { tool, color, width, alpha, points };
}

/**
 * Self-contained page annotator controller injected via `chrome.scripting.executeScript`.
 * MUST NOT reference outer module scope variables because Chrome serializes only this function body.
 */
export function injectPageAnnotatorController(mode = 'toggle', options = {}) {
  const GLOBAL_KEY = '__paxPageAnnotator';
  const HOST_ID = '__pax_annotator_root__';

  const existing = window[GLOBAL_KEY];
  if (mode === 'status') {
    return {
      active: Boolean(existing?.active),
      tool: existing?.getState?.().tool || 'pen',
      interactMode: Boolean(existing?.getState?.().interactMode),
      strokeCount: existing?.getState?.().strokeCount || 0,
    };
  }
  if (mode === 'clear') {
    if (existing?.clear) existing.clear();
    return {
      active: Boolean(existing?.active),
      strokeCount: 0,
    };
  }
  if (mode === 'stop') {
    if (existing?.stop) existing.stop(false);
    return { active: false };
  }
  if (mode === 'toggle' && existing?.active) {
    existing.stop(false);
    return { active: false };
  }
  if (existing?.active) {
    return {
      active: true,
      ...(existing.getState ? existing.getState() : {}),
    };
  }

  const TOOLS = [
    { id: 'pen', label: 'Pen', title: 'Freehand pen (1)' },
    { id: 'arrow', label: 'Arrow', title: 'Draw arrow (2)' },
    { id: 'rect', label: 'Box', title: 'Draw highlight box (3)' },
    { id: 'highlighter', label: 'Mark', title: 'Highlighter marker (4)' },
  ];

  const COLORS = [
    { id: 'red', label: 'Red', value: '#ef4444' },
    { id: 'amber', label: 'Amber', value: '#f59e0b' },
    { id: 'cyan', label: 'Cyan', value: '#38bdf8' },
    { id: 'emerald', label: 'Green', value: '#34d399' },
  ];

  let activeTool = TOOLS.some((t) => t.id === options?.tool) ? options.tool : 'pen';
  let activeColor =
    typeof options?.color === 'string' && /^#[0-9a-fA-F]{3,8}$/.test(options.color)
      ? options.color
      : COLORS[0].value;
  let interactMode = false;
  let strokes = [];
  let draftStroke = null;
  let activePointerId = null;
  let isActive = true;

  // Cleanup any stale host left behind from an interrupted injection
  const stale = document.getElementById(HOST_ID);
  if (stale) stale.remove();

  const host = document.createElement('div');
  host.id = HOST_ID;
  host.style.cssText =
    'position:fixed;inset:0;z-index:2147483647;pointer-events:none;margin:0;padding:0;border:0;';

  const shadow = host.attachShadow({ mode: 'open' });

  const style = document.createElement('style');
  style.textContent = `
    :host { all: initial; }
    .pax-draw-canvas {
      position: fixed;
      inset: 0;
      width: 100vw;
      height: 100vh;
      display: block;
      pointer-events: auto;
      cursor: crosshair;
      touch-action: none;
      user-select: none;
      -webkit-user-select: none;
    }
    .pax-draw-canvas.pass-through {
      pointer-events: none;
      cursor: default;
    }
    .pax-draw-toolbar {
      position: fixed;
      left: 50%;
      bottom: 18px;
      transform: translateX(-50%);
      display: inline-flex;
      align-items: center;
      gap: 4px;
      padding: 6px 8px;
      border-radius: 12px;
      background: rgba(15, 23, 42, 0.94);
      border: 1px solid rgba(148, 163, 184, 0.28);
      box-shadow: 0 12px 32px rgba(0, 0, 0, 0.45);
      backdrop-filter: blur(10px);
      -webkit-backdrop-filter: blur(10px);
      color: #f8fafc;
      font-family: -apple-system, BlinkMacSystemFont, "Segoe UI", Roboto, sans-serif;
      font-size: 12px;
      line-height: 1;
      pointer-events: auto;
      user-select: none;
      -webkit-user-select: none;
      z-index: 2;
      max-width: calc(100vw - 24px);
      flex-wrap: wrap;
    }
    .pax-draw-grip {
      cursor: grab;
      color: #94a3b8;
      padding: 4px 3px;
      font-size: 12px;
      letter-spacing: -1px;
    }
    .pax-draw-grip:active {
      cursor: grabbing;
    }
    .pax-draw-sep {
      width: 1px;
      height: 18px;
      background: rgba(148, 163, 184, 0.24);
      margin: 0 2px;
    }
    .pax-draw-btn {
      appearance: none;
      border: 1px solid transparent;
      background: transparent;
      color: #cbd5e1;
      font: inherit;
      font-size: 11.5px;
      font-weight: 600;
      padding: 5px 8px;
      border-radius: 7px;
      cursor: pointer;
      transition: background 0.12s ease, color 0.12s ease, border-color 0.12s ease;
    }
    .pax-draw-btn:hover:not(:disabled) {
      background: rgba(148, 163, 184, 0.18);
      color: #ffffff;
    }
    .pax-draw-btn:disabled {
      opacity: 0.38;
      cursor: not-allowed;
    }
    .pax-draw-btn.active {
      background: rgba(56, 189, 248, 0.2);
      border-color: rgba(56, 189, 248, 0.55);
      color: #7dd3fc;
    }
    .pax-draw-btn.mode-draw {
      background: rgba(239, 68, 68, 0.2);
      border-color: rgba(239, 68, 68, 0.55);
      color: #fca5a5;
    }
    .pax-draw-btn.mode-interact {
      background: rgba(52, 211, 153, 0.18);
      border-color: rgba(52, 211, 153, 0.5);
      color: #6ee7b7;
    }
    .pax-draw-btn.close-btn {
      color: #fca5a5;
      padding: 5px 7px;
    }
    .pax-draw-btn.close-btn:hover {
      background: rgba(239, 68, 68, 0.22);
      color: #ffffff;
    }
    .pax-draw-swatch {
      appearance: none;
      width: 18px;
      height: 18px;
      border-radius: 50%;
      border: 2px solid rgba(255, 255, 255, 0.25);
      padding: 0;
      cursor: pointer;
      transition: transform 0.1s ease, border-color 0.12s ease;
    }
    .pax-draw-swatch:hover {
      transform: scale(1.12);
    }
    .pax-draw-swatch.active {
      border-color: #ffffff;
      box-shadow: 0 0 0 2px rgba(56, 189, 248, 0.65);
      transform: scale(1.12);
    }
  `;

  const canvas = document.createElement('canvas');
  canvas.className = 'pax-draw-canvas';

  const toolbar = document.createElement('div');
  toolbar.className = 'pax-draw-toolbar';
  toolbar.setAttribute('role', 'toolbar');
  toolbar.setAttribute('aria-label', 'Pax browser drawing tools');

  const grip = document.createElement('span');
  grip.className = 'pax-draw-grip';
  grip.title = 'Drag toolbar';
  grip.textContent = '⋮⋮';
  toolbar.appendChild(grip);

  const modeBtn = document.createElement('button');
  modeBtn.type = 'button';
  modeBtn.className = 'pax-draw-btn mode-draw';
  modeBtn.title = 'Toggle between drawing on the page and clicking through to interact with the page';
  modeBtn.textContent = 'Drawing';
  toolbar.appendChild(modeBtn);

  const sep1 = document.createElement('span');
  sep1.className = 'pax-draw-sep';
  toolbar.appendChild(sep1);

  const toolButtons = new Map();
  for (const t of TOOLS) {
    const btn = document.createElement('button');
    btn.type = 'button';
    btn.className = 'pax-draw-btn';
    btn.dataset.tool = t.id;
    btn.title = t.title;
    btn.textContent = t.label;
    toolbar.appendChild(btn);
    toolButtons.set(t.id, btn);
  }

  const sep2 = document.createElement('span');
  sep2.className = 'pax-draw-sep';
  toolbar.appendChild(sep2);

  const swatchButtons = new Map();
  for (const c of COLORS) {
    const sw = document.createElement('button');
    sw.type = 'button';
    sw.className = 'pax-draw-swatch';
    sw.dataset.color = c.value;
    sw.title = c.label;
    sw.setAttribute('aria-label', c.label);
    sw.style.backgroundColor = c.value;
    toolbar.appendChild(sw);
    swatchButtons.set(c.value, sw);
  }

  const sep3 = document.createElement('span');
  sep3.className = 'pax-draw-sep';
  toolbar.appendChild(sep3);

  const undoBtn = document.createElement('button');
  undoBtn.type = 'button';
  undoBtn.className = 'pax-draw-btn';
  undoBtn.title = 'Undo last stroke (Ctrl/Cmd+Z)';
  undoBtn.textContent = 'Undo';
  toolbar.appendChild(undoBtn);

  const clearBtn = document.createElement('button');
  clearBtn.type = 'button';
  clearBtn.className = 'pax-draw-btn';
  clearBtn.title = 'Clear all drawings (C)';
  clearBtn.textContent = 'Clear';
  toolbar.appendChild(clearBtn);

  const closeBtn = document.createElement('button');
  closeBtn.type = 'button';
  closeBtn.className = 'pax-draw-btn close-btn';
  closeBtn.title = 'Close drawing overlay (Esc)';
  closeBtn.setAttribute('aria-label', 'Close drawing overlay');
  closeBtn.textContent = '✕';
  toolbar.appendChild(closeBtn);

  shadow.append(style, canvas, toolbar);
  (document.documentElement || document.body).appendChild(host);

  const ctx = canvas.getContext('2d');

  function syncToolbarState() {
    canvas.classList.toggle('pass-through', interactMode);
    modeBtn.className = `pax-draw-btn ${interactMode ? 'mode-interact' : 'mode-draw'}`;
    modeBtn.textContent = interactMode ? 'Click page' : 'Drawing';
    modeBtn.setAttribute('aria-pressed', interactMode ? 'false' : 'true');

    for (const [id, btn] of toolButtons.entries()) {
      btn.classList.toggle('active', !interactMode && id === activeTool);
    }
    for (const [val, sw] of swatchButtons.entries()) {
      sw.classList.toggle('active', val === activeColor);
    }
    const empty = strokes.length === 0;
    undoBtn.disabled = empty;
    clearBtn.disabled = empty;
  }

  function drawStroke(stroke) {
    if (!ctx || !stroke || !stroke.points || stroke.points.length === 0) return;
    ctx.save();
    ctx.globalAlpha = stroke.alpha;
    ctx.strokeStyle = stroke.color;
    ctx.fillStyle = stroke.color;
    ctx.lineWidth = stroke.width;
    ctx.lineCap = 'round';
    ctx.lineJoin = 'round';

    if (stroke.tool !== 'highlighter') {
      ctx.shadowColor = 'rgba(0, 0, 0, 0.32)';
      ctx.shadowBlur = 3;
      ctx.shadowOffsetY = 1;
    }

    const pts = stroke.points;
    if (stroke.tool === 'pen' || stroke.tool === 'highlighter') {
      ctx.beginPath();
      if (pts.length === 1) {
        ctx.arc(pts[0].x, pts[0].y, stroke.width / 2, 0, Math.PI * 2);
        ctx.fill();
      } else {
        ctx.moveTo(pts[0].x, pts[0].y);
        for (let i = 1; i < pts.length - 1; i += 1) {
          const midX = (pts[i].x + pts[i + 1].x) / 2;
          const midY = (pts[i].y + pts[i + 1].y) / 2;
          ctx.quadraticCurveTo(pts[i].x, pts[i].y, midX, midY);
        }
        const last = pts[pts.length - 1];
        ctx.lineTo(last.x, last.y);
        ctx.stroke();
      }
    } else if (stroke.tool === 'arrow') {
      const start = pts[0];
      const end = pts[pts.length - 1];
      const dx = end.x - start.x;
      const dy = end.y - start.y;
      const len = Math.hypot(dx, dy);
      if (len >= 2) {
        const angle = Math.atan2(dy, dx);
        const headLen = Math.min(18, Math.max(9, len * 0.4));
        const spread = Math.PI / 6;
        // Stop shaft slightly inside arrowhead base for a razor-sharp tip
        const shaftEndX = end.x - headLen * 0.65 * Math.cos(angle);
        const shaftEndY = end.y - headLen * 0.65 * Math.sin(angle);

        ctx.beginPath();
        ctx.moveTo(start.x, start.y);
        ctx.lineTo(shaftEndX, shaftEndY);
        ctx.stroke();

        ctx.beginPath();
        ctx.moveTo(end.x, end.y);
        ctx.lineTo(
          end.x - headLen * Math.cos(angle - spread),
          end.y - headLen * Math.sin(angle - spread)
        );
        ctx.lineTo(
          end.x - headLen * Math.cos(angle + spread),
          end.y - headLen * Math.sin(angle + spread)
        );
        ctx.closePath();
        ctx.fill();
      }
    } else if (stroke.tool === 'rect') {
      const start = pts[0];
      const end = pts[pts.length - 1];
      const x = Math.min(start.x, end.x);
      const y = Math.min(start.y, end.y);
      const w = Math.abs(end.x - start.x);
      const h = Math.abs(end.y - start.y);
      if (w >= 2 || h >= 2) {
        const r = Math.min(8, w / 4, h / 4);
        ctx.beginPath();
        if (typeof ctx.roundRect === 'function') {
          ctx.roundRect(x, y, w, h, r);
        } else {
          ctx.rect(x, y, w, h);
        }
        ctx.save();
        ctx.globalAlpha = 0.08;
        ctx.fill();
        ctx.restore();
        ctx.stroke();
      }
    }

    ctx.restore();
  }

  function redraw() {
    if (!ctx) return;
    const dpr = Math.max(1, window.devicePixelRatio || 1);
    const cssW = window.innerWidth || 1;
    const cssH = window.innerHeight || 1;
    ctx.setTransform(dpr, 0, 0, dpr, 0, 0);
    ctx.clearRect(0, 0, cssW, cssH);
    for (const stroke of strokes) {
      drawStroke(stroke);
    }
    if (draftStroke) {
      drawStroke(draftStroke);
    }
  }

  function resizeCanvas() {
    const dpr = Math.max(1, window.devicePixelRatio || 1);
    const cssW = Math.max(1, window.innerWidth || 1);
    const cssH = Math.max(1, window.innerHeight || 1);
    canvas.width = Math.round(cssW * dpr);
    canvas.height = Math.round(cssH * dpr);
    redraw();
  }

  function onCanvasPointerDown(e) {
    if (interactMode || e.button !== 0) return;
    e.preventDefault();
    activePointerId = e.pointerId;
    try {
      canvas.setPointerCapture?.(e.pointerId);
    } catch {
      // Ignore synthetic events
    }
    const pt = { x: e.clientX, y: e.clientY };
    draftStroke = {
      tool: activeTool,
      color: activeColor,
      width: activeTool === 'highlighter' ? 18 : 4,
      alpha: activeTool === 'highlighter' ? 0.34 : 1,
      points: [pt],
    };
    redraw();
  }

  function onCanvasPointerMove(e) {
    if (!draftStroke || e.pointerId !== activePointerId) return;
    e.preventDefault();
    const pt = { x: e.clientX, y: e.clientY };
    if (draftStroke.tool === 'arrow' || draftStroke.tool === 'rect') {
      draftStroke.points = [draftStroke.points[0], pt];
    } else {
      const prev = draftStroke.points[draftStroke.points.length - 1];
      if (!prev || Math.hypot(pt.x - prev.x, pt.y - prev.y) >= 1.5) {
        draftStroke.points.push(pt);
      }
    }
    redraw();
  }

  function finishDraftStroke(e) {
    if (!draftStroke || (e && e.pointerId !== activePointerId)) return;
    try {
      if (e) canvas.releasePointerCapture?.(e.pointerId);
    } catch {
      // Ignore
    }
    strokes.push(draftStroke);
    draftStroke = null;
    activePointerId = null;
    syncToolbarState();
    redraw();
  }

  // Draggable toolbar support
  let draggingBar = false;
  let dragOffsetX = 0;
  let dragOffsetY = 0;

  function onGripPointerDown(e) {
    if (e.button !== 0) return;
    e.preventDefault();
    const rect = toolbar.getBoundingClientRect();
    toolbar.style.left = `${rect.left}px`;
    toolbar.style.top = `${rect.top}px`;
    toolbar.style.bottom = 'auto';
    toolbar.style.transform = 'none';
    draggingBar = true;
    dragOffsetX = e.clientX - rect.left;
    dragOffsetY = e.clientY - rect.top;
  }

  function onWindowPointerMove(e) {
    if (!draggingBar) return;
    const rect = toolbar.getBoundingClientRect();
    const maxX = Math.max(8, window.innerWidth - rect.width - 8);
    const maxY = Math.max(8, window.innerHeight - rect.height - 8);
    const nextX = Math.max(8, Math.min(maxX, e.clientX - dragOffsetX));
    const nextY = Math.max(8, Math.min(maxY, e.clientY - dragOffsetY));
    toolbar.style.left = `${nextX}px`;
    toolbar.style.top = `${nextY}px`;
  }

  function onWindowPointerUp() {
    draggingBar = false;
  }

  function isEditableTarget(el) {
    if (!el || typeof el !== 'object') return false;
    const tag = String(el.tagName || '').toLowerCase();
    return tag === 'input' || tag === 'textarea' || tag === 'select' || Boolean(el.isContentEditable);
  }

  function onKeyDown(e) {
    if (!isActive) return;
    if (e.key === 'Escape') {
      e.preventDefault();
      stop(true);
      return;
    }
    if (interactMode || isEditableTarget(e.target)) return;

    if ((e.metaKey || e.ctrlKey) && e.key.toLowerCase() === 'z') {
      e.preventDefault();
      undo();
      return;
    }
    if (e.key === '1') {
      activeTool = 'pen';
      syncToolbarState();
    } else if (e.key === '2') {
      activeTool = 'arrow';
      syncToolbarState();
    } else if (e.key === '3') {
      activeTool = 'rect';
      syncToolbarState();
    } else if (e.key === '4') {
      activeTool = 'highlighter';
      syncToolbarState();
    } else if (!e.metaKey && !e.ctrlKey && !e.altKey && e.key.toLowerCase() === 'c') {
      e.preventDefault();
      clear();
    }
  }

  function undo() {
    if (strokes.length === 0) return;
    strokes.pop();
    syncToolbarState();
    redraw();
  }

  function clear() {
    strokes = [];
    draftStroke = null;
    syncToolbarState();
    redraw();
  }

  function stop(notifyExtension = false) {
    if (!isActive) return;
    isActive = false;
    window.removeEventListener('resize', resizeCanvas);
    window.removeEventListener('keydown', onKeyDown, true);
    window.removeEventListener('pointermove', onWindowPointerMove);
    window.removeEventListener('pointerup', onWindowPointerUp);
    host.remove();
    if (window[GLOBAL_KEY] === controller) {
      delete window[GLOBAL_KEY];
    }
    if (notifyExtension && typeof chrome !== 'undefined' && chrome.runtime?.sendMessage) {
      try {
        chrome.runtime.sendMessage({ action: 'pageAnnotatorClosed' }).catch?.(() => {});
      } catch {
        // Ignore disconnected runtime
      }
    }
  }

  modeBtn.addEventListener('click', () => {
    interactMode = !interactMode;
    syncToolbarState();
  });

  for (const [id, btn] of toolButtons.entries()) {
    btn.addEventListener('click', () => {
      activeTool = id;
      interactMode = false;
      syncToolbarState();
    });
  }

  for (const [val, sw] of swatchButtons.entries()) {
    sw.addEventListener('click', () => {
      activeColor = val;
      interactMode = false;
      syncToolbarState();
    });
  }

  undoBtn.addEventListener('click', undo);
  clearBtn.addEventListener('click', clear);
  closeBtn.addEventListener('click', () => stop(true));
  grip.addEventListener('pointerdown', onGripPointerDown);

  canvas.addEventListener('pointerdown', onCanvasPointerDown);
  canvas.addEventListener('pointermove', onCanvasPointerMove);
  canvas.addEventListener('pointerup', finishDraftStroke);
  canvas.addEventListener('pointercancel', finishDraftStroke);

  window.addEventListener('resize', resizeCanvas);
  window.addEventListener('keydown', onKeyDown, true);
  window.addEventListener('pointermove', onWindowPointerMove);
  window.addEventListener('pointerup', onWindowPointerUp);

  resizeCanvas();
  syncToolbarState();

  const controller = {
    active: true,
    stop,
    clear,
    undo,
    getState: () => ({
      active: isActive,
      tool: activeTool,
      color: activeColor,
      interactMode,
      strokeCount: strokes.length,
    }),
  };

  window[GLOBAL_KEY] = controller;
  return controller.getState();
}
