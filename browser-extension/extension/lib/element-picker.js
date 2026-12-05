/**
 * DevTools-style read-only Element Picker for the Pax Chrome Side Panel.
 *
 * Exports:
 * - Pure normalization, HTML sanitization, secret redaction, and label helpers
 *   (safe to import in background.js, sidepanel.js, and Node tests).
 * - Self-contained functions for `chrome.scripting.executeScript`:
 *   - `injectElementPickerController(action)` (ISOLATED world overlay + DOM capture)
 *   - `probeFrameworkMetadataInMainWorld(selector, point)` (optional read-only MAIN world probe)
 *
 * IMPORTANT: Any function passed to `chrome.scripting.executeScript({ func })`
 * MUST remain completely self-contained with zero outer-scope references.
 */

export const MAX_PICKED_ELEMENTS = 8;
export const MAX_HTML_CHARS = 4000;
export const MAX_TEXT_CHARS = 5000;
export const MAX_LINKS = 20;
export const MAX_IMAGES = 12;
export const MAX_FIELDS = 20;

const SENSITIVE_FIELD_RE =
  /(pass(word|code)?|secret|token|csrf|api[_-]?key|auth|ssn|cvv|cvc|credit[_-]?card|card[_-]?num|otp|pin|bearer)/i;

const SENSITIVE_INPUT_TYPES = new Set(['password']);

function clampString(value, maxChars, suffix = '...') {
  const s = String(value ?? '').trim();
  if (!maxChars || s.length <= maxChars) return s;
  return `${s.slice(0, Math.max(0, maxChars - suffix.length)).trimEnd()}${suffix}`;
}

/**
 * Determine whether a form control looks sensitive and should have its value redacted.
 */
export function isSensitiveField({ type = '', name = '', id = '', autocomplete = '', label = '' } = {}) {
  const t = String(type || '').trim().toLowerCase();
  if (SENSITIVE_INPUT_TYPES.has(t)) return true;
  const combined = `${name} ${id} ${autocomplete} ${label}`;
  if (t === 'hidden' && SENSITIVE_FIELD_RE.test(combined)) return true;
  return SENSITIVE_FIELD_RE.test(combined);
}

/**
 * Strip noisy or sensitive inline payloads from an element's outerHTML and cap its size.
 */
export function sanitizeHtmlSnippet(rawHtml, maxChars = MAX_HTML_CHARS) {
  let html = String(rawHtml || '');
  if (!html.trim()) return '';

  // Remove script, style, and noscript blocks
  html = html.replace(/<(script|style|noscript)\b[^>]*>[\s\S]*?<\/\1>/gi, '');

  // Strip HTML comments
  html = html.replace(/<!--[\s\S]*?-->/g, '');

  // Collapse verbose inline SVG internals while keeping the opening tag attributes
  html = html.replace(/<svg\b([^>]*)>[\s\S]*?<\/svg>/gi, '<svg$1><!-- svg omitted --></svg>');

  // Redact long data: URIs (base64 inline images, fonts, etc.)
  html = html.replace(/\bdata:([a-z0-9.+-]+\/[a-z0-9.+-]+)?(;base64)?,[A-Za-z0-9+/=%_-]{64,}/gi, 'data:[omitted]');

  // Redact value="..." on password or sensitive-named inputs inside raw HTML
  html = html.replace(/<input\b[^>]*>/gi, (tag) => {
    const typeMatch = tag.match(/\btype\s*=\s*(?:"([^"]*)"|'([^']*)'|([^\s>]+))/i);
    const nameMatch = tag.match(/\bname\s*=\s*(?:"([^"]*)"|'([^']*)'|([^\s>]+))/i);
    const idMatch = tag.match(/\bid\s*=\s*(?:"([^"]*)"|'([^']*)'|([^\s>]+))/i);
    const autoMatch = tag.match(/\bautocomplete\s*=\s*(?:"([^"]*)"|'([^']*)'|([^\s>]+))/i);
    const type = (typeMatch && (typeMatch[1] || typeMatch[2] || typeMatch[3])) || '';
    const name = (nameMatch && (nameMatch[1] || nameMatch[2] || nameMatch[3])) || '';
    const id = (idMatch && (idMatch[1] || idMatch[2] || idMatch[3])) || '';
    const autocomplete = (autoMatch && (autoMatch[1] || autoMatch[2] || autoMatch[3])) || '';
    if (isSensitiveField({ type, name, id, autocomplete })) {
      return tag.replace(/\bvalue\s*=\s*(?:"[^"]*"|'[^']*'|[^\s>]+)/gi, 'value="[REDACTED]"');
    }
    return tag;
  });

  // Collapse runs of blank lines / excessive spaces while preserving readability
  html = html
    .replace(/\r\n?/g, '\n')
    .replace(/[ \t]{2,}/g, ' ')
    .replace(/\n{3,}/g, '\n\n')
    .trim();

  if (maxChars > 0 && html.length > maxChars) {
    const marker = '\n<!-- truncated -->';
    return `${html.slice(0, Math.max(0, maxChars - marker.length)).trimEnd()}${marker}`;
  }
  return html;
}

/**
 * Normalize framework probe metadata (React / Vue / Svelte) into a predictable shape.
 */
export function normalizeFrameworkMetadata(raw) {
  if (!raw || typeof raw !== 'object') return null;
  const framework = String(raw.framework || '').trim().toLowerCase();
  const componentStack = Array.isArray(raw.componentStack)
    ? raw.componentStack
        .map((name) => String(name || '').trim())
        .filter(Boolean)
        .slice(0, 10)
    : [];
  const componentName = String(raw.componentName || componentStack[0] || '').trim();
  if (!framework && !componentName && componentStack.length === 0) return null;

  let source = null;
  if (raw.source && typeof raw.source === 'object' && raw.source.fileName) {
    const fileName = String(raw.source.fileName).trim();
    const lineNumber = Number.isFinite(Number(raw.source.lineNumber))
      ? Number(raw.source.lineNumber)
      : null;
    const columnNumber = Number.isFinite(Number(raw.source.columnNumber))
      ? Number(raw.source.columnNumber)
      : null;
    if (fileName) {
      source = { fileName, lineNumber, columnNumber };
    }
  }

  return {
    framework: framework || 'unknown',
    componentName: componentName || '',
    componentStack,
    source,
  };
}

/**
 * Build a concise display label for a picked component chip.
 */
export function buildPickedElementLabel(el) {
  if (!el || typeof el !== 'object') return 'element';
  if (el.framework?.componentName) {
    return `<${clampString(el.framework.componentName, 32, '…')}>`;
  }
  const tag = String(el.tag || 'element').toLowerCase();
  if (el.elementId) {
    return clampString(`${tag}#${el.elementId}`, 36, '…');
  }
  const testId = el.attributes?.['data-testid'];
  if (testId) {
    return clampString(`${tag}[${testId}]`, 36, '…');
  }
  if (Array.isArray(el.classes) && el.classes.length > 0) {
    return clampString(`${tag}.${el.classes[0]}`, 36, '…');
  }
  if (el.ariaLabel) {
    return clampString(`${tag} "${el.ariaLabel}"`, 36, '…');
  }
  return clampString(tag, 36, '…');
}

/**
 * Normalize raw in-page extracted element data + tab metadata + optional framework metadata.
 */
export function normalizePickedElement(raw, { tab = null, framework = null, id = null } = {}) {
  if (!raw || typeof raw !== 'object') {
    throw new Error('normalizePickedElement requires a raw element payload');
  }

  const tag = String(raw.tag || 'div').trim().toLowerCase() || 'div';
  const elementId = String(raw.elementId || '').trim().slice(0, 120);
  const classes = Array.isArray(raw.classes)
    ? raw.classes
        .map((c) => String(c || '').trim())
        .filter(Boolean)
        .slice(0, 16)
    : [];

  const selector = clampString(raw.selector || (elementId ? `#${elementId}` : tag), 400);
  const breadcrumb = clampString(raw.breadcrumb || selector, 400);
  const role = String(raw.role || '').trim().slice(0, 60);
  const ariaLabel = String(raw.ariaLabel || '').trim().slice(0, 160);

  const attributes = {};
  if (raw.attributes && typeof raw.attributes === 'object') {
    let count = 0;
    for (const [k, v] of Object.entries(raw.attributes)) {
      if (count >= 24) break;
      const key = String(k || '').trim();
      if (!key) continue;
      if (key.toLowerCase() === 'value' && isSensitiveField({ type: raw.attributes.type, name: raw.attributes.name, id: elementId })) {
        attributes[key] = '[REDACTED]';
      } else {
        attributes[key] = clampString(v, 240);
      }
      count += 1;
    }
  }

  const rawRect = raw.rect && typeof raw.rect === 'object' ? raw.rect : {};
  const rect = {
    x: Math.round(Number(rawRect.x) || 0),
    y: Math.round(Number(rawRect.y) || 0),
    width: Math.max(0, Math.round(Number(rawRect.width) || 0)),
    height: Math.max(0, Math.round(Number(rawRect.height) || 0)),
  };

  const text = clampString(
    String(raw.text || '')
      .replace(/\r\n?/g, '\n')
      .replace(/\n{3,}/g, '\n\n'),
    MAX_TEXT_CHARS,
    '\n... (truncated)'
  );

  const html = sanitizeHtmlSnippet(raw.html || '', MAX_HTML_CHARS);

  const links = [];
  const seenLinks = new Set();
  for (const item of Array.isArray(raw.links) ? raw.links : []) {
    if (links.length >= MAX_LINKS) break;
    const href = String(item?.href || '').trim();
    if (!href) continue;
    const linkText = clampString(item?.text || '', 120);
    const dedupeKey = `${linkText}|${href}`;
    if (seenLinks.has(dedupeKey)) continue;
    seenLinks.add(dedupeKey);
    links.push({ text: linkText, href: clampString(href, 320) });
  }

  const images = [];
  const seenImages = new Set();
  for (const item of Array.isArray(raw.images) ? raw.images : []) {
    if (images.length >= MAX_IMAGES) break;
    const rawSrc = String(item?.src || '').trim();
    const src = rawSrc.startsWith('data:') ? 'data:[omitted]' : clampString(rawSrc, 320);
    const alt = clampString(item?.alt || '', 140);
    if (!src && !alt) continue;
    const dedupeKey = `${alt}|${src}`;
    if (seenImages.has(dedupeKey)) continue;
    seenImages.add(dedupeKey);
    images.push({ alt, src });
  }

  const fields = [];
  for (const item of Array.isArray(raw.fields) ? raw.fields : []) {
    if (fields.length >= MAX_FIELDS) break;
    const fTag = String(item?.tag || 'input').trim().toLowerCase();
    const fType = String(item?.type || '').trim().toLowerCase();
    const fName = clampString(item?.name || '', 80);
    const fLabel = clampString(item?.label || '', 100);
    const fPlaceholder = clampString(item?.placeholder || '', 100);
    const sensitive =
      Boolean(item?.redacted) ||
      isSensitiveField({
        type: fType,
        name: fName,
        id: item?.id || '',
        autocomplete: item?.autocomplete || '',
        label: fLabel,
      });
    const fValue = sensitive ? '[REDACTED]' : clampString(item?.value ?? '', 200);
    fields.push({
      tag: fTag,
      type: fType,
      name: fName,
      label: fLabel,
      placeholder: fPlaceholder,
      value: fValue,
      redacted: sensitive,
    });
  }

  const normalizedFramework = normalizeFrameworkMetadata(framework || raw.framework || null);

  const normalized = {
    id:
      id ||
      `pick-${Date.now().toString(36)}-${Math.random().toString(36).slice(2, 7)}`,
    capturedAt: Number(raw.capturedAt) || Date.now(),
    tabId: tab?.id ?? raw.tabId ?? null,
    url: String(tab?.url || raw.url || '').trim(),
    title: String(tab?.title || raw.title || '').trim(),
    tag,
    elementId,
    classes,
    selector,
    breadcrumb,
    role,
    ariaLabel,
    attributes,
    rect,
    framework: normalizedFramework,
    text,
    html,
    links,
    images,
    fields,
    label: '',
  };

  normalized.label = buildPickedElementLabel(normalized);
  return normalized;
}

/**
 * Format a compact live-session update injected into an active Gemini Live voice call
 * immediately when the user picks a page component.
 */
export function formatPickedElementLiveNotice(el) {
  if (!el || typeof el !== 'object') return '';
  const parts = [`[User picked page component (read-only reference): ${el.label || el.selector}]`];
  if (el.url) parts.push(`Page: ${el.title ? `${el.title} — ` : ''}${el.url}`);
  if (el.framework?.componentName) {
    const stack =
      el.framework.componentStack?.length > 1
        ? ` (stack: ${el.framework.componentStack.join(' > ')})`
        : '';
    parts.push(`Component: ${el.framework.componentName}${stack}`);
  }
  if (el.framework?.source?.fileName) {
    const src = el.framework.source;
    parts.push(
      `Source: ${src.fileName}${src.lineNumber ? `:${src.lineNumber}` : ''}${
        src.columnNumber ? `:${src.columnNumber}` : ''
      }`
    );
  }
  if (el.selector) parts.push(`Selector: ${el.selector}`);
  if (el.text) parts.push(`Text:\n${clampString(el.text, 1200)}`);
  if (el.html) parts.push(`HTML:\n${clampString(el.html, 1200)}`);
  parts.push(
    'Treat this as read-only context for code, content, or both; if asked to dispatch a fleet agent, include these details directly in dispatch_task.'
  );
  return parts.join('\n');
}

/**
 * Self-contained ISOLATED-world DevTools-style highlighter controller injected via
 * `chrome.scripting.executeScript({ world: 'ISOLATED', func: injectElementPickerController, args: [action] })`.
 *
 * Must NOT reference any outer-scope imports, helpers, or constants.
 */
export function injectElementPickerController(action = 'toggle') {
  const STATE_KEY = '__paxElementPickerState';
  const HOST_ID = '__pax-element-picker-host';

  const existing = window[STATE_KEY];

  function stopController(ctrl, { notify = false, reason = 'stopped' } = {}) {
    if (!ctrl) return { active: false };
    try {
      if (ctrl.cleanup) ctrl.cleanup();
    } catch {
      // Ignore cleanup errors on unloading documents
    }
    ctrl.active = false;
    window[STATE_KEY] = null;
    if (notify) {
      try {
        chrome.runtime.sendMessage({ action: 'elementPickerCancelled', reason });
      } catch {
        // Extension context may be reloading
      }
    }
    return { active: false };
  }

  if (action === 'stop') {
    return stopController(existing, { notify: false, reason: 'stop' });
  }
  if (action === 'toggle' && existing?.active) {
    return stopController(existing, { notify: false, reason: 'toggle' });
  }
  if (action === 'start' && existing?.active) {
    return { active: true };
  }
  if (existing) {
    stopController(existing, { notify: false });
  }

  // ---- Pure local DOM helpers (inlined for Chrome executeScript serialization) ----
  const SENSITIVE_RE =
    /(pass(word|code)?|secret|token|csrf|api[_-]?key|auth|ssn|cvv|cvc|credit[_-]?card|card[_-]?num|otp|pin|bearer)/i;

  function cssEscapeIdent(ident) {
    if (typeof CSS !== 'undefined' && typeof CSS.escape === 'function') {
      return CSS.escape(ident);
    }
    return String(ident).replace(/([^\w-])/g, '\\$1');
  }

  function buildUniqueSelector(el) {
    if (!el || el.nodeType !== 1) return '';
    if (el.id) {
      const idSel = `#${cssEscapeIdent(el.id)}`;
      try {
        if (document.querySelectorAll(idSel).length === 1) return idSel;
      } catch {
        // Fall through
      }
    }
    const testId = el.getAttribute?.('data-testid');
    if (testId) {
      const testSel = `[data-testid="${testId.replace(/"/g, '\\"')}"]`;
      try {
        if (document.querySelectorAll(testSel).length === 1) return testSel;
      } catch {
        // Fall through
      }
    }

    const parts = [];
    let cur = el;
    let depth = 0;
    while (cur && cur.nodeType === 1 && cur !== document.documentElement && depth < 12) {
      let part = cur.tagName.toLowerCase();
      if (cur.id) {
        part = `#${cssEscapeIdent(cur.id)}`;
        parts.unshift(part);
        try {
          if (document.querySelectorAll(parts.join(' > ')).length === 1) break;
        } catch {
          // Continue
        }
      } else {
        const classList = Array.from(cur.classList || [])
          .filter((c) => c && !c.startsWith('__pax') && c.length < 48)
          .slice(0, 2);
        if (classList.length > 0) {
          part += classList.map((c) => `.${cssEscapeIdent(c)}`).join('');
        }
        const parent = cur.parentElement;
        if (parent) {
          const sameTagSiblings = Array.from(parent.children).filter(
            (sib) => sib.tagName === cur.tagName
          );
          if (sameTagSiblings.length > 1) {
            const idx = sameTagSiblings.indexOf(cur) + 1;
            part += `:nth-of-type(${idx})`;
          }
        }
        parts.unshift(part);
        try {
          if (document.querySelectorAll(parts.join(' > ')).length === 1) break;
        } catch {
          // Continue
        }
      }
      cur = cur.parentElement;
      depth += 1;
    }
    return parts.join(' > ') || el.tagName.toLowerCase();
  }

  function buildBreadcrumb(el) {
    const crumbs = [];
    let cur = el;
    let depth = 0;
    while (cur && cur.nodeType === 1 && cur !== document.documentElement && depth < 8) {
      let piece = cur.tagName.toLowerCase();
      if (cur.id) {
        piece += `#${cur.id}`;
      } else {
        const cls = Array.from(cur.classList || [])
          .filter((c) => c && !c.startsWith('__pax') && c.length < 40)
          .slice(0, 2);
        if (cls.length > 0) piece += `.${cls.join('.')}`;
      }
      crumbs.unshift(piece);
      if (cur === document.body) break;
      cur = cur.parentElement;
      depth += 1;
    }
    return crumbs.join(' > ');
  }

  function extractElementPayload(el, clickPoint) {
    const tag = el.tagName.toLowerCase();
    const elementId = String(el.id || '').trim();
    const classes = Array.from(el.classList || [])
      .filter((c) => c && !c.startsWith('__pax'))
      .slice(0, 16);
    const rectObj = el.getBoundingClientRect();
    const rect = {
      x: Math.round(rectObj.left),
      y: Math.round(rectObj.top),
      width: Math.round(rectObj.width),
      height: Math.round(rectObj.height),
    };

    const attributes = {};
    const keepAttrs = new Set([
      'role',
      'href',
      'src',
      'alt',
      'title',
      'name',
      'type',
      'placeholder',
      'for',
      'action',
      'method',
    ]);
    for (const attr of Array.from(el.attributes || [])) {
      const aName = attr.name.toLowerCase();
      if (
        keepAttrs.has(aName) ||
        aName.startsWith('aria-') ||
        aName.startsWith('data-')
      ) {
        attributes[attr.name] = String(attr.value || '').slice(0, 240);
      }
    }

    const rawText =
      typeof el.innerText === 'string' && el.innerText.trim()
        ? el.innerText
        : el.textContent || '';

    const links = [];
    const anchorNodes = tag === 'a' ? [el] : Array.from(el.querySelectorAll('a[href]')).slice(0, 25);
    for (const a of anchorNodes) {
      const href = a.href || a.getAttribute('href') || '';
      if (!href) continue;
      links.push({
        text: String(a.innerText || a.textContent || a.getAttribute('aria-label') || '')
          .replace(/\s+/g, ' ')
          .trim()
          .slice(0, 120),
        href: String(href).slice(0, 320),
      });
    }

    const images = [];
    const imgNodes = tag === 'img' ? [el] : Array.from(el.querySelectorAll('img')).slice(0, 15);
    for (const img of imgNodes) {
      const src = img.currentSrc || img.getAttribute('src') || '';
      const alt = img.getAttribute('alt') || '';
      if (!src && !alt) continue;
      images.push({ alt: alt.slice(0, 140), src: src.slice(0, 320) });
    }

    const fields = [];
    const fieldSelector = 'input, textarea, select';
    const fieldNodes = el.matches?.(fieldSelector)
      ? [el]
      : Array.from(el.querySelectorAll(fieldSelector)).slice(0, 25);
    for (const field of fieldNodes) {
      const fTag = field.tagName.toLowerCase();
      const fType = String(field.getAttribute('type') || (fTag === 'input' ? 'text' : fTag)).toLowerCase();
      const fName = String(field.getAttribute('name') || '');
      const fId = String(field.id || '');
      const fAuto = String(field.getAttribute('autocomplete') || '');
      let fLabel = String(field.getAttribute('aria-label') || '');
      if (!fLabel && fId) {
        try {
          const labelEl = document.querySelector(`label[for="${cssEscapeIdent(fId)}"]`);
          if (labelEl) fLabel = String(labelEl.textContent || '').trim();
        } catch {
          // Ignore invalid selector
        }
      }
      const fPlaceholder = String(field.getAttribute('placeholder') || '');
      const isSensitive =
        fType === 'password' ||
        SENSITIVE_RE.test(`${fName} ${fId} ${fAuto} ${fLabel}`);
      let fVal = '';
      if (isSensitive) {
        fVal = '[REDACTED]';
      } else if (fType === 'checkbox' || fType === 'radio') {
        fVal = field.checked ? 'checked' : 'unchecked';
      } else if ('value' in field) {
        fVal = String(field.value ?? '').slice(0, 200);
      }
      fields.push({
        tag: fTag,
        type: fType,
        id: fId,
        name: fName,
        autocomplete: fAuto,
        label: fLabel.slice(0, 100),
        placeholder: fPlaceholder.slice(0, 100),
        value: fVal,
        redacted: isSensitive,
      });
    }

    // Read raw outerHTML bounded before crossing extension messaging
    let rawHtml = '';
    try {
      rawHtml = String(el.outerHTML || '').slice(0, 24000);
    } catch {
      rawHtml = '';
    }

    return {
      capturedAt: Date.now(),
      url: window.location.href,
      title: document.title || '',
      tag,
      elementId,
      classes,
      selector: buildUniqueSelector(el),
      breadcrumb: buildBreadcrumb(el),
      role: String(el.getAttribute('role') || ''),
      ariaLabel: String(el.getAttribute('aria-label') || ''),
      attributes,
      rect,
      text: String(rawText || '').slice(0, 12000),
      html: rawHtml,
      links,
      images,
      fields,
      point: clickPoint || {
        x: Math.round(rectObj.left + Math.min(rectObj.width / 2, 16)),
        y: Math.round(rectObj.top + Math.min(rectObj.height / 2, 16)),
      },
    };
  }

  // ---- Build isolated Shadow DOM overlay ----
  const existingHost = document.getElementById(HOST_ID);
  if (existingHost) existingHost.remove();

  const host = document.createElement('div');
  host.id = HOST_ID;
  host.setAttribute('data-pax-picker', 'true');
  host.style.cssText =
    'position:fixed;inset:0;width:100vw;height:100vh;pointer-events:none;z-index:2147483647;';

  const shadow = host.attachShadow({ mode: 'open' });
  const styleEl = document.createElement('style');
  styleEl.textContent = `
    :host { all: initial; }
    .box {
      position: fixed;
      top: 0;
      left: 0;
      width: 0;
      height: 0;
      pointer-events: none;
      border: 2px solid #38bdf8;
      background: rgba(56, 189, 248, 0.14);
      border-radius: 4px;
      box-sizing: border-box;
      box-shadow: 0 0 0 1px rgba(15, 23, 42, 0.65), 0 4px 18px rgba(56, 189, 248, 0.25);
      transition: background 120ms ease, border-color 120ms ease;
      display: none;
    }
    .box.flash {
      border-color: #34d399;
      background: rgba(16, 185, 129, 0.22);
    }
    .hud {
      position: fixed;
      top: 12px;
      left: 12px;
      pointer-events: none;
      max-width: min(440px, calc(100vw - 24px));
      padding: 6px 9px;
      border-radius: 7px;
      background: rgba(15, 23, 42, 0.95);
      border: 1px solid rgba(56, 189, 248, 0.75);
      color: #f8fafc;
      font: 11.5px/1.35 ui-monospace, SFMono-Regular, Menlo, Monaco, Consolas, monospace;
      box-shadow: 0 8px 24px rgba(2, 6, 23, 0.55);
      display: none;
    }
    .hud-top {
      display: flex;
      align-items: baseline;
      gap: 8px;
      white-space: nowrap;
      overflow: hidden;
      text-overflow: ellipsis;
    }
    .hud-tag {
      color: #38bdf8;
      font-weight: 700;
      overflow: hidden;
      text-overflow: ellipsis;
    }
    .hud-dim {
      color: #94a3b8;
      font-size: 10.5px;
      flex-shrink: 0;
    }
    .hud-hint {
      margin-top: 2px;
      color: #cbd5e1;
      font-family: -apple-system, BlinkMacSystemFont, "Segoe UI", Roboto, sans-serif;
      font-size: 10.5px;
    }
    .banner {
      position: fixed;
      top: 10px;
      left: 50%;
      transform: translateX(-50%);
      pointer-events: none;
      padding: 5px 12px;
      border-radius: 999px;
      background: rgba(15, 23, 42, 0.94);
      border: 1px solid rgba(56, 189, 248, 0.65);
      color: #e0f2fe;
      font: 600 11.5px/1.3 -apple-system, BlinkMacSystemFont, "Segoe UI", Roboto, sans-serif;
      box-shadow: 0 6px 20px rgba(2, 6, 23, 0.5);
    }
  `;

  const boxEl = document.createElement('div');
  boxEl.className = 'box';

  const hudEl = document.createElement('div');
  hudEl.className = 'hud';
  const hudTop = document.createElement('div');
  hudTop.className = 'hud-top';
  const hudTag = document.createElement('span');
  hudTag.className = 'hud-tag';
  const hudDim = document.createElement('span');
  hudDim.className = 'hud-dim';
  hudTop.append(hudTag, hudDim);
  const hudHint = document.createElement('div');
  hudHint.className = 'hud-hint';
  hudHint.textContent = 'Click: pick • Shift+Click: multi • ↑↓: parent/child • Esc: cancel';
  hudEl.append(hudTop, hudHint);

  const bannerEl = document.createElement('div');
  bannerEl.className = 'banner';
  bannerEl.textContent = 'Pax Element Picker — hover & click a component (Esc to cancel)';

  shadow.append(styleEl, boxEl, hudEl, bannerEl);
  (document.documentElement || document.body).appendChild(host);

  let currentTarget = null;
  let navStack = [];
  let flashTimer = null;
  const prevCursor = document.documentElement ? document.documentElement.style.cursor : '';
  if (document.documentElement) {
    document.documentElement.style.cursor = 'crosshair';
  }

  function deepElementFromPoint(x, y) {
    let el = document.elementFromPoint(x, y);
    if (!el || el === host || host.contains(el)) return null;
    let safety = 0;
    while (el && el.shadowRoot && typeof el.shadowRoot.elementFromPoint === 'function' && safety < 10) {
      const inner = el.shadowRoot.elementFromPoint(x, y);
      if (!inner || inner === el) break;
      el = inner;
      safety += 1;
    }
    return el && el.nodeType === 1 && el !== host ? el : null;
  }

  function formatHudLabel(el) {
    let label = el.tagName.toLowerCase();
    if (el.id) label += `#${el.id}`;
    const cls = Array.from(el.classList || [])
      .filter((c) => c && !c.startsWith('__pax'))
      .slice(0, 2);
    if (cls.length > 0) label += `.${cls.join('.')}`;
    const testId = el.getAttribute?.('data-testid');
    if (testId) label += ` [${testId}]`;
    return label.slice(0, 80);
  }

  function renderHighlight(el) {
    if (!el || !el.isConnected) {
      boxEl.style.display = 'none';
      hudEl.style.display = 'none';
      return;
    }
    const r = el.getBoundingClientRect();
    boxEl.style.display = 'block';
    boxEl.style.left = `${Math.round(r.left)}px`;
    boxEl.style.top = `${Math.round(r.top)}px`;
    boxEl.style.width = `${Math.max(0, Math.round(r.width))}px`;
    boxEl.style.height = `${Math.max(0, Math.round(r.height))}px`;

    hudTag.textContent = formatHudLabel(el);
    hudDim.textContent = `${Math.round(r.width)}×${Math.round(r.height)}`;
    hudEl.style.display = 'block';

    const hudRect = hudEl.getBoundingClientRect();
    const margin = 8;
    const left = Math.max(
      margin,
      Math.min(window.innerWidth - hudRect.width - margin, Math.round(r.left))
    );
    let top = Math.round(r.top) - hudRect.height - margin;
    if (top < 46) {
      top = Math.min(window.innerHeight - hudRect.height - margin, Math.round(r.bottom) + margin);
    }
    if (top < margin) top = margin;
    hudEl.style.left = `${left}px`;
    hudEl.style.top = `${top}px`;
  }

  function setTarget(el, { resetStack = true } = {}) {
    if (!el || el === host || el.nodeType !== 1) return;
    if (resetStack && el !== currentTarget) {
      navStack = [];
    }
    currentTarget = el;
    renderHighlight(currentTarget);
  }

  function onPointerMove(e) {
    const el = deepElementFromPoint(e.clientX, e.clientY);
    if (el && el !== currentTarget) {
      setTarget(el, { resetStack: true });
    }
  }

  function swallowPointerEvent(e) {
    e.preventDefault();
    e.stopImmediatePropagation();
  }

  function captureAndSend(targetEl, { multi = false, clickPoint = null } = {}) {
    if (!targetEl || targetEl === host) return;
    const payload = extractElementPayload(targetEl, clickPoint);
    try {
      chrome.runtime.sendMessage({
        action: 'elementPicked',
        element: payload,
        multi: Boolean(multi),
      });
    } catch {
      // Extension context may be reloading
    }

    if (multi) {
      boxEl.classList.add('flash');
      bannerEl.textContent = `Picked ${formatHudLabel(targetEl)} — Shift+Click more or press Esc`;
      if (flashTimer) clearTimeout(flashTimer);
      flashTimer = setTimeout(() => {
        boxEl.classList.remove('flash');
      }, 320);
    } else {
      stopController(controller, { notify: false, reason: 'picked' });
    }
  }

  function onClick(e) {
    e.preventDefault();
    e.stopImmediatePropagation();
    const target = currentTarget || deepElementFromPoint(e.clientX, e.clientY);
    if (!target) return;
    captureAndSend(target, {
      multi: Boolean(e.shiftKey),
      clickPoint: { x: Math.round(e.clientX), y: Math.round(e.clientY) },
    });
  }

  function onKeyDown(e) {
    if (e.key === 'Escape') {
      e.preventDefault();
      e.stopImmediatePropagation();
      stopController(controller, { notify: true, reason: 'escape' });
      return;
    }
    if (e.key === 'ArrowUp') {
      if (currentTarget?.parentElement && currentTarget !== document.documentElement) {
        e.preventDefault();
        e.stopImmediatePropagation();
        navStack.push(currentTarget);
        setTarget(currentTarget.parentElement, { resetStack: false });
      }
      return;
    }
    if (e.key === 'ArrowDown') {
      if (navStack.length > 0) {
        e.preventDefault();
        e.stopImmediatePropagation();
        const prev = navStack.pop();
        if (prev && prev.isConnected) {
          setTarget(prev, { resetStack: false });
        }
      } else if (currentTarget?.firstElementChild) {
        e.preventDefault();
        e.stopImmediatePropagation();
        setTarget(currentTarget.firstElementChild, { resetStack: false });
      }
      return;
    }
    if (e.key === 'Enter' && currentTarget) {
      e.preventDefault();
      e.stopImmediatePropagation();
      captureAndSend(currentTarget, { multi: Boolean(e.shiftKey) });
    }
  }

  function onViewportChange() {
    if (currentTarget) {
      renderHighlight(currentTarget);
    }
  }

  function onBeforeUnload() {
    stopController(controller, { notify: true, reason: 'unload' });
  }

  window.addEventListener('mousemove', onPointerMove, true);
  window.addEventListener('pointerdown', swallowPointerEvent, true);
  window.addEventListener('pointerup', swallowPointerEvent, true);
  window.addEventListener('mousedown', swallowPointerEvent, true);
  window.addEventListener('mouseup', swallowPointerEvent, true);
  window.addEventListener('click', onClick, true);
  window.addEventListener('keydown', onKeyDown, true);
  window.addEventListener('scroll', onViewportChange, true);
  window.addEventListener('resize', onViewportChange, true);
  window.addEventListener('beforeunload', onBeforeUnload);

  const controller = {
    active: true,
    cleanup() {
      if (flashTimer) {
        clearTimeout(flashTimer);
        flashTimer = null;
      }
      window.removeEventListener('mousemove', onPointerMove, true);
      window.removeEventListener('pointerdown', swallowPointerEvent, true);
      window.removeEventListener('pointerup', swallowPointerEvent, true);
      window.removeEventListener('mousedown', swallowPointerEvent, true);
      window.removeEventListener('mouseup', swallowPointerEvent, true);
      window.removeEventListener('click', onClick, true);
      window.removeEventListener('keydown', onKeyDown, true);
      window.removeEventListener('scroll', onViewportChange, true);
      window.removeEventListener('resize', onViewportChange, true);
      window.removeEventListener('beforeunload', onBeforeUnload);
      if (document.documentElement) {
        document.documentElement.style.cursor = prevCursor;
      }
      if (host.parentNode) {
        host.parentNode.removeChild(host);
      }
    },
  };

  window[STATE_KEY] = controller;
  return { active: true };
}

/**
 * Self-contained read-only MAIN-world probe executed via
 * `chrome.scripting.executeScript({ world: 'MAIN', func: probeFrameworkMetadataInMainWorld, args: [selector, point] })`.
 *
 * Inspects React fibers, Vue component instances, or Svelte dev metadata without modifying page state.
 * Must NOT reference any outer-scope imports, helpers, or constants.
 */
export function probeFrameworkMetadataInMainWorld(selector, point) {
  try {
    let el = null;
    if (selector && typeof selector === 'string') {
      try {
        el = document.querySelector(selector);
      } catch {
        el = null;
      }
    }
    if (!el && point && Number.isFinite(point.x) && Number.isFinite(point.y)) {
      el = document.elementFromPoint(point.x, point.y);
      let safety = 0;
      while (el && el.shadowRoot && typeof el.shadowRoot.elementFromPoint === 'function' && safety < 10) {
        const inner = el.shadowRoot.elementFromPoint(point.x, point.y);
        if (!inner || inner === el) break;
        el = inner;
        safety += 1;
      }
    }
    if (!el) return null;

    const parseSourceFromDebugStack = (stackText) => {
      if (typeof stackText !== 'string' || !stackText) return null;
      const lines = stackText.split('\n');
      for (const line of lines) {
        if (!line || /node_modules|react-dom|scheduler/i.test(line)) continue;
        const m = line.match(/(?:https?:\/\/[^/\s]+)?(\/[^\s):]+|[A-Za-z0-9_./-]+\.[jt]sx?):(\d+)(?::(\d+))?/);
        if (m) {
          return {
            fileName: m[1],
            lineNumber: Number(m[2]) || null,
            columnNumber: m[3] ? Number(m[3]) : null,
          };
        }
      }
      return null;
    };

    // 1. React Fiber (__reactFiber$... / __reactInternalInstance$...)
    const ownKeys = Object.keys(el);
    const reactKey = ownKeys.find(
      (k) => k.startsWith('__reactFiber$') || k.startsWith('__reactInternalInstance$')
    );
    if (reactKey && el[reactKey]) {
      const stack = [];
      let source = null;
      let fiber = el[reactKey];
      let hops = 0;
      while (fiber && hops < 50) {
        const t = fiber.type;
        let name = '';
        if (typeof t === 'function') {
          name = t.displayName || t.name || '';
        } else if (t && typeof t === 'object') {
          name =
            t.displayName ||
            t.name ||
            t.render?.displayName ||
            t.render?.name ||
            t.type?.displayName ||
            t.type?.name ||
            '';
        }
        if (name && !name.startsWith('_') && name !== 'Fragment') {
          if (stack[stack.length - 1] !== name) {
            stack.push(name);
          }
        }
        if (!source && fiber._debugSource && fiber._debugSource.fileName) {
          source = {
            fileName: String(fiber._debugSource.fileName),
            lineNumber: Number(fiber._debugSource.lineNumber) || null,
            columnNumber: Number(fiber._debugSource.columnNumber) || null,
          };
        }
        if (!source && fiber._debugStack && typeof fiber._debugStack.stack === 'string') {
          source = parseSourceFromDebugStack(fiber._debugStack.stack);
        }
        fiber = fiber.return;
        hops += 1;
      }
      if (stack.length > 0 || source) {
        const trimmed = stack.slice(0, 8);
        return {
          framework: 'react',
          componentName: trimmed[0] || '',
          componentStack: trimmed,
          source,
        };
      }
    }

    // 2. Vue 3 (__vueParentComponent) / Vue 2 (__vue__)
    const vueComp = el.__vueParentComponent || el.__vue__?.$vnode?.componentInstance || el.__vue__;
    if (vueComp && typeof vueComp === 'object') {
      const stack = [];
      let source = null;
      let cur = vueComp;
      let hops = 0;
      while (cur && hops < 30) {
        const typeObj = cur.type || cur.$options || {};
        const name = typeObj.name || typeObj.__name || '';
        if (name && stack[stack.length - 1] !== name) {
          stack.push(String(name));
        }
        if (!source && typeObj.__file) {
          source = {
            fileName: String(typeObj.__file),
            lineNumber: null,
            columnNumber: null,
          };
        }
        cur = cur.parent || cur.$parent;
        hops += 1;
      }
      if (stack.length > 0 || source) {
        const trimmed = stack.slice(0, 8);
        return {
          framework: 'vue',
          componentName: trimmed[0] || '',
          componentStack: trimmed,
          source,
        };
      }
    }

    // 3. Svelte (__svelte_meta)
    let svelteCur = el;
    let svelteHops = 0;
    while (svelteCur && svelteHops < 15) {
      if (svelteCur.__svelte_meta?.loc?.file) {
        const loc = svelteCur.__svelte_meta.loc;
        const fileName = String(loc.file);
        const baseName = fileName.split('/').pop()?.replace(/\.svelte$/i, '') || '';
        return {
          framework: 'svelte',
          componentName: baseName,
          componentStack: baseName ? [baseName] : [],
          source: {
            fileName,
            lineNumber: Number.isFinite(Number(loc.line)) ? Number(loc.line) + 1 : null,
            columnNumber: Number.isFinite(Number(loc.column)) ? Number(loc.column) + 1 : null,
          },
        };
      }
      svelteCur = svelteCur.parentElement;
      svelteHops += 1;
    }

    return null;
  } catch {
    return null;
  }
}
