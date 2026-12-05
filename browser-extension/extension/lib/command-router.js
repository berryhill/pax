import { ERROR_CODES, PaxError } from './protocol.js';

function serializeTab(tab) {
  if (!tab) return null;
  return {
    id: tab.id,
    windowId: tab.windowId,
    index: tab.index,
    active: tab.active,
    pinned: tab.pinned,
    highlighted: tab.highlighted,
    incognito: tab.incognito,
    audible: tab.audible,
    muted: Boolean(tab.mutedInfo?.muted),
    status: tab.status,
    url: tab.url,
    pendingUrl: tab.pendingUrl,
    title: tab.title,
    favIconUrl: tab.favIconUrl,
    width: tab.width,
    height: tab.height,
  };
}

function serializeWindow(win) {
  if (!win) return null;
  return {
    id: win.id,
    focused: win.focused,
    incognito: win.incognito,
    type: win.type,
    state: win.state,
    left: win.left,
    top: win.top,
    width: win.width,
    height: win.height,
    ...(Array.isArray(win.tabs) ? { tabs: win.tabs.map(serializeTab) } : {}),
  };
}

async function resolveTabId(params = {}) {
  if (params.tabId !== undefined && params.tabId !== null) {
    const id = Number(params.tabId);
    if (Number.isNaN(id)) {
      throw new PaxError(ERROR_CODES.INVALID_PARAMS, 'tabId must be a number');
    }
    return id;
  }

  let tabs = await chrome.tabs.query({ active: true, lastFocusedWindow: true });
  if (!tabs || tabs.length === 0) {
    tabs = await chrome.tabs.query({ active: true });
  }
  if (!tabs || tabs.length === 0) {
    tabs = await chrome.tabs.query({});
  }
  if (!tabs || tabs.length === 0 || tabs[0].id === undefined) {
    throw new PaxError(ERROR_CODES.NO_ACTIVE_TAB, 'No active tab found in browser');
  }
  return tabs[0].id;
}

function waitForTabComplete(tabId, { timeoutMs = 30000, expectNewLoad = false, targetUrl = '' } = {}) {
  return new Promise((resolve, reject) => {
    let sawLoading = !expectNewLoad;
    let settled = false;

    const cleanup = () => {
      clearTimeout(timer);
      chrome.tabs.onUpdated.removeListener(onUpdated);
      chrome.tabs.onRemoved.removeListener(onRemoved);
    };

    const finish = (tab) => {
      if (settled) return;
      settled = true;
      cleanup();
      resolve(serializeTab(tab));
    };

    const fail = (err) => {
      if (settled) return;
      settled = true;
      cleanup();
      reject(err);
    };

    const timer = setTimeout(() => {
      fail(new PaxError(ERROR_CODES.TIMEOUT, `Timed out waiting for tab ${tabId} to finish loading`));
    }, timeoutMs);

    const onRemoved = (removedId) => {
      if (removedId === tabId) {
        fail(new PaxError(ERROR_CODES.TAB_NOT_FOUND, `Tab ${tabId} was closed while loading`));
      }
    };

    const onUpdated = (updatedId, changeInfo, tab) => {
      if (updatedId !== tabId) return;
      if (changeInfo.status === 'loading') {
        sawLoading = true;
      }
      if (changeInfo.status === 'complete' && sawLoading) {
        if (targetUrl && targetUrl !== 'about:blank' && tab.url === 'about:blank') {
          return;
        }
        finish(tab);
      }
    };

    chrome.tabs.onUpdated.addListener(onUpdated);
    chrome.tabs.onRemoved.addListener(onRemoved);

    // Immediate state check in case the tab already finished loading before listener registration
    if (!expectNewLoad) {
      chrome.tabs
        .get(tabId)
        .then((tab) => {
          if (tab.status === 'complete') {
            if (targetUrl && targetUrl !== 'about:blank' && tab.url === 'about:blank') {
              return;
            }
            finish(tab);
          }
        })
        .catch(() => {});
    }
  });
}

async function execInTab(tabId, func, args = [], world = 'ISOLATED') {
  try {
    const results = await chrome.scripting.executeScript({
      target: { tabId },
      world,
      func,
      args,
    });
    if (!results || results.length === 0) {
      throw new PaxError(ERROR_CODES.COMMAND_FAILED, `Script returned no result on tab ${tabId}`);
    }
    return results[0].result;
  } catch (err) {
    if (err instanceof PaxError) throw err;
    throw new PaxError(ERROR_CODES.COMMAND_FAILED, `Script execution failed on tab ${tabId}: ${err?.message || String(err)}`);
  }
}

const PAGE_CALL_PATH_RE = /^[A-Za-z_$][A-Za-z0-9_$]*(\.[A-Za-z_$][A-Za-z0-9_$]*)*$/;
const FORBIDDEN_CALL_SEGMENTS = new Set(['__proto__', 'constructor', 'prototype']);
const DEFAULT_PITON_URL = 'https://silas-workstation.taild7c550.ts.net:8445/projects';

function validatePageCallPath(rawPath) {
  if (typeof rawPath !== 'string' || !PAGE_CALL_PATH_RE.test(rawPath)) {
    throw new PaxError(
      ERROR_CODES.INVALID_PARAMS,
      'page.call requires an identifier-only dot path (e.g. "pitonBridge.inspect")'
    );
  }
  const segments = rawPath.split('.');
  for (const seg of segments) {
    if (FORBIDDEN_CALL_SEGMENTS.has(seg)) {
      throw new PaxError(
        ERROR_CODES.INVALID_PARAMS,
        `page.call path segment '${seg}' is forbidden`
      );
    }
  }
  return segments;
}

function isScriptableTabUrl(url) {
  return typeof url === 'string' && /^https?:\/\//i.test(url);
}

function looksLikePitonUrl(url) {
  if (typeof url !== 'string') return false;
  return /piton|:8445|:14445|:4173|:5173|localhost|127\.0\.0\.1/i.test(url);
}

async function probePitonBridgeInTab(tabId, url) {
  if (url && !isScriptableTabUrl(url)) return null;
  try {
    const res = await execInTab(
      tabId,
      () => {
        const b = window.pitonBridge;
        if (!b || typeof b !== 'object' || typeof b.inspect !== 'function') return null;
        return { version: typeof b.version === 'string' ? b.version : 'piton-browser-bridge/v1' };
      },
      [],
      'MAIN'
    );
    return res && typeof res === 'object' ? res : null;
  } catch {
    return null;
  }
}

const SPECIAL_KEYS = {
  Enter: { key: 'Enter', code: 'Enter', windowsVirtualKeyCode: 13, text: '\r' },
  Tab: { key: 'Tab', code: 'Tab', windowsVirtualKeyCode: 9 },
  Escape: { key: 'Escape', code: 'Escape', windowsVirtualKeyCode: 27 },
  Backspace: { key: 'Backspace', code: 'Backspace', windowsVirtualKeyCode: 8 },
  Delete: { key: 'Delete', code: 'Delete', windowsVirtualKeyCode: 46 },
  ArrowUp: { key: 'ArrowUp', code: 'ArrowUp', windowsVirtualKeyCode: 38 },
  ArrowDown: { key: 'ArrowDown', code: 'ArrowDown', windowsVirtualKeyCode: 40 },
  ArrowLeft: { key: 'ArrowLeft', code: 'ArrowLeft', windowsVirtualKeyCode: 37 },
  ArrowRight: { key: 'ArrowRight', code: 'ArrowRight', windowsVirtualKeyCode: 39 },
  Home: { key: 'Home', code: 'Home', windowsVirtualKeyCode: 36 },
  End: { key: 'End', code: 'End', windowsVirtualKeyCode: 35 },
  PageUp: { key: 'PageUp', code: 'PageUp', windowsVirtualKeyCode: 33 },
  PageDown: { key: 'PageDown', code: 'PageDown', windowsVirtualKeyCode: 34 },
  Space: { key: ' ', code: 'Space', windowsVirtualKeyCode: 32, text: ' ' },
};

function computeModifierMask(modifiers = []) {
  let mask = 0;
  for (const m of modifiers) {
    const lower = String(m).toLowerCase();
    if (lower === 'alt') mask |= 1;
    else if (lower === 'control' || lower === 'ctrl') mask |= 2;
    else if (lower === 'meta' || lower === 'cmd' || lower === 'command') mask |= 4;
    else if (lower === 'shift') mask |= 8;
  }
  return mask;
}

export function createCommandRouter({ cdpManager, eventForwarder }) {
  const manifest = chrome.runtime.getManifest();

  const handlers = {
    // -------------------------------------------------------------------------
    // browser.*
    // -------------------------------------------------------------------------
    'browser.ping': async () => ({
      pong: true,
      ts: Date.now(),
    }),

    'browser.info': async () => ({
      extensionName: manifest.name,
      extensionVersion: manifest.version,
      extensionId: chrome.runtime.id,
      userAgent: navigator.userAgent,
      attachedTabs: cdpManager.listAttached(),
      methodCount: Object.keys(handlers).length,
      events: {
        enabled: eventForwarder.enabled,
        subscriptions: [...eventForwarder.subscriptions],
      },
    }),

    'browser.methods': async () => ({
      methods: Object.keys(handlers).sort(),
    }),

    'browser.reload': async () => {
      const result = {
        reloading: true,
        extensionVersion: manifest.version,
      };
      setTimeout(() => chrome.runtime.reload(), 150);
      return result;
    },

    // -------------------------------------------------------------------------
    // windows.*
    // -------------------------------------------------------------------------
    'windows.list': async (params = {}) => {
      const wins = await chrome.windows.getAll({ populate: params.populate !== false });
      return wins.map(serializeWindow);
    },

    'windows.get': async (params = {}) => {
      const win =
        params.windowId !== undefined
          ? await chrome.windows.get(Number(params.windowId), { populate: params.populate !== false })
          : await chrome.windows.getLastFocused({ populate: params.populate !== false });
      return serializeWindow(win);
    },

    'windows.create': async (params = {}) => {
      const createData = {};
      for (const k of ['url', 'focused', 'incognito', 'type', 'width', 'height', 'left', 'top', 'state']) {
        if (params[k] !== undefined) createData[k] = params[k];
      }
      const win = await chrome.windows.create(createData);
      return serializeWindow(win);
    },

    'windows.update': async (params = {}) => {
      if (params.windowId === undefined) {
        throw new PaxError(ERROR_CODES.INVALID_PARAMS, 'windows.update requires windowId');
      }
      const updateInfo = {};
      for (const k of ['focused', 'state', 'width', 'height', 'left', 'top', 'drawAttention']) {
        if (params[k] !== undefined) updateInfo[k] = params[k];
      }
      const win = await chrome.windows.update(Number(params.windowId), updateInfo);
      return serializeWindow(win);
    },

    'windows.close': async (params = {}) => {
      if (params.windowId === undefined) {
        throw new PaxError(ERROR_CODES.INVALID_PARAMS, 'windows.close requires windowId');
      }
      await chrome.windows.remove(Number(params.windowId));
      return { closed: true, windowId: Number(params.windowId) };
    },

    // -------------------------------------------------------------------------
    // tabs.*
    // -------------------------------------------------------------------------
    'tabs.list': async (params = {}) => {
      const query = {};
      for (const k of ['active', 'windowId', 'url', 'currentWindow', 'pinned', 'status', 'title']) {
        if (params[k] !== undefined) query[k] = params[k];
      }
      const tabs = await chrome.tabs.query(query);
      return tabs.map(serializeTab);
    },

    'tabs.get': async (params = {}) => {
      const tabId = await resolveTabId(params);
      const tab = await chrome.tabs.get(tabId);
      return serializeTab(tab);
    },

    'tabs.active': async () => {
      const tabId = await resolveTabId({});
      const tab = await chrome.tabs.get(tabId);
      return serializeTab(tab);
    },

    'tabs.create': async (params = {}) => {
      const createProps = {};
      for (const k of ['url', 'active', 'windowId', 'index', 'pinned']) {
        if (params[k] !== undefined) createProps[k] = params[k];
      }
      const tab = await chrome.tabs.create(createProps);
      if (params.waitForLoad) {
        return await waitForTabComplete(tab.id, {
          timeoutMs: params.timeoutMs || 30000,
          expectNewLoad: false,
          targetUrl: params.url || '',
        });
      }
      return serializeTab(tab);
    },

    'tabs.navigate': async (params = {}) => {
      if (!params.url || typeof params.url !== 'string') {
        throw new PaxError(ERROR_CODES.INVALID_PARAMS, 'tabs.navigate requires a url string');
      }
      const tabId = await resolveTabId(params);
      const waitPromise = params.waitForLoad
        ? waitForTabComplete(tabId, {
            timeoutMs: params.timeoutMs || 30000,
            expectNewLoad: true,
            targetUrl: params.url,
          })
        : null;
      const updated = await chrome.tabs.update(tabId, { url: params.url });
      if (waitPromise) {
        return await waitPromise;
      }
      return serializeTab(updated);
    },

    'tabs.reload': async (params = {}) => {
      const tabId = await resolveTabId(params);
      const waitPromise = params.waitForLoad
        ? waitForTabComplete(tabId, {
            timeoutMs: params.timeoutMs || 30000,
            expectNewLoad: true,
          })
        : null;
      await chrome.tabs.reload(tabId, { bypassCache: Boolean(params.bypassCache) });
      if (waitPromise) {
        return await waitPromise;
      }
      const tab = await chrome.tabs.get(tabId);
      return serializeTab(tab);
    },

    'tabs.back': async (params = {}) => {
      const tabId = await resolveTabId(params);
      await chrome.tabs.goBack(tabId);
      return { tabId, ok: true };
    },

    'tabs.forward': async (params = {}) => {
      const tabId = await resolveTabId(params);
      await chrome.tabs.goForward(tabId);
      return { tabId, ok: true };
    },

    'tabs.focus': async (params = {}) => {
      const tabId = await resolveTabId(params);
      const tab = await chrome.tabs.update(tabId, { active: true });
      if (tab.windowId !== undefined) {
        await chrome.windows.update(tab.windowId, { focused: true });
      }
      return serializeTab(tab);
    },

    'tabs.duplicate': async (params = {}) => {
      const tabId = await resolveTabId(params);
      const dup = await chrome.tabs.duplicate(tabId);
      return serializeTab(dup);
    },

    'tabs.close': async (params = {}) => {
      if (Array.isArray(params.tabIds)) {
        const ids = params.tabIds.map(Number);
        await chrome.tabs.remove(ids);
        return { closed: ids };
      }
      const tabId = await resolveTabId(params);
      await chrome.tabs.remove(tabId);
      return { closed: [tabId] };
    },

    'tabs.screenshot': async (params = {}) => {
      const tabId = await resolveTabId(params);
      const tab = await chrome.tabs.get(tabId);
      const format = params.format === 'jpeg' ? 'jpeg' : 'png';
      const quality = format === 'jpeg' ? Number(params.quality ?? 85) : undefined;
      const fullPage = Boolean(params.fullPage);
      const forceCdp = fullPage || params.via === 'cdp' || !tab.active;

      if (!forceCdp) {
        try {
          const dataUrl = await chrome.tabs.captureVisibleTab(tab.windowId, {
            format,
            ...(quality !== undefined ? { quality } : {}),
          });
          return {
            tabId,
            format,
            fullPage: false,
            via: 'captureVisibleTab',
            dataUrl,
          };
        } catch {
          // Fallback to CDP below (handles headless / unfocused windows reliably)
        }
      }

      const cdpParams = {
        format,
        fromSurface: true,
        ...(quality !== undefined ? { quality } : {}),
        ...(fullPage ? { captureBeyondViewport: true } : {}),
      };
      const shot = await cdpManager.sendCommand(tabId, 'Page.captureScreenshot', cdpParams, { autoAttach: true });
      return {
        tabId,
        format,
        fullPage,
        via: 'cdp',
        data: shot.data,
        dataUrl: `data:image/${format};base64,${shot.data}`,
      };
    },

    // -------------------------------------------------------------------------
    // page.*
    // -------------------------------------------------------------------------
    'page.call': async (params = {}) => {
      const segments = validatePageCallPath(params.path);
      const args = params.args === undefined ? [] : params.args;
      if (!Array.isArray(args)) {
        throw new PaxError(ERROR_CODES.INVALID_PARAMS, 'page.call args must be an array');
      }
      const tabId = await resolveTabId(params);
      const outcome = await execInTab(
        tabId,
        async (pathSegments, callArgs) => {
          try {
            let parent = window;
            let target = window;
            for (const seg of pathSegments) {
              if (target === null || target === undefined) {
                return {
                  __paxCallError: true,
                  code: 'NOT_FOUND',
                  message: `Cannot read '${seg}' of ${String(target)} while resolving '${pathSegments.join('.')}'`,
                };
              }
              parent = target;
              target = target[seg];
            }
            if (typeof target !== 'function') {
              return {
                __paxCallError: true,
                code: 'NOT_FUNCTION',
                message: `'${pathSegments.join('.')}' is not a function (got ${typeof target})`,
              };
            }
            const value = await target.apply(parent, callArgs);
            return { __paxCallOk: true, value };
          } catch (err) {
            return {
              __paxCallError: true,
              code: 'CALL_THREW',
              message: err?.message || String(err),
            };
          }
        },
        [segments, args],
        'MAIN'
      );

      if (outcome && outcome.__paxCallError) {
        throw new PaxError(ERROR_CODES.COMMAND_FAILED, outcome.message || 'page.call failed', {
          path: params.path,
          callCode: outcome.code,
        });
      }

      return {
        tabId,
        path: params.path,
        value: outcome?.value,
      };
    },

    'piton.resolveTab': async (params = {}) => {
      const defaultUrl =
        typeof params.defaultUrl === 'string' && params.defaultUrl.trim()
          ? params.defaultUrl.trim()
          : DEFAULT_PITON_URL;
      const autoOpen = params.autoOpen !== false;
      const waitTimeoutMs = Math.max(1000, Number(params.waitTimeoutMs ?? 12000));

      if (params.tabId !== undefined && params.tabId !== null) {
        const tabId = Number(params.tabId);
        if (Number.isNaN(tabId)) {
          throw new PaxError(ERROR_CODES.INVALID_PARAMS, 'tabId must be a number');
        }
        const tab = await chrome.tabs.get(tabId);
        const probe = await probePitonBridgeInTab(tabId, tab.url);
        if (!probe) {
          return {
            found: false,
            code: 'no_piton_tab',
            tabId,
            defaultUrl,
            message: `Tab ${tabId} does not expose window.pitonBridge`,
          };
        }
        return {
          found: true,
          tabId: tab.id,
          url: tab.url || '',
          title: tab.title || '',
          windowId: tab.windowId,
          opened: false,
          bridgeVersion: probe.version,
        };
      }

      let focusedWin = null;
      try {
        focusedWin = await chrome.windows.getLastFocused({ populate: true });
      } catch {
        focusedWin = null;
      }

      const seen = new Set();
      const orderedCandidates = [];
      const addCandidates = (tabs) => {
        if (!Array.isArray(tabs)) return;
        const fresh = tabs.filter((t) => t && t.id !== undefined && !seen.has(t.id) && isScriptableTabUrl(t.url));
        const activeTabs = fresh.filter((t) => t.active);
        const likelyPiton = fresh.filter((t) => !t.active && looksLikePitonUrl(t.url));
        const otherTabs = fresh.filter((t) => !t.active && !looksLikePitonUrl(t.url));
        for (const t of [...activeTabs, ...likelyPiton, ...otherTabs]) {
          seen.add(t.id);
          orderedCandidates.push(t);
        }
      };

      // Priority 1: Active/last-focused Chrome window (active tab first, then other tabs in that window)
      if (focusedWin && Array.isArray(focusedWin.tabs)) {
        addCandidates(focusedWin.tabs);
      }

      // Priority 2: Any already-open Piton tab in another window (never pops a new window)
      try {
        const allTabs = await chrome.tabs.query({});
        addCandidates(allTabs);
      } catch {
        // Ignore if query unavailable
      }

      for (const tab of orderedCandidates) {
        const probe = await probePitonBridgeInTab(tab.id, tab.url);
        if (probe) {
          return {
            found: true,
            tabId: tab.id,
            url: tab.url || '',
            title: tab.title || '',
            windowId: tab.windowId,
            opened: false,
            bridgeVersion: probe.version,
          };
        }
      }

      const canAutoOpen =
        autoOpen &&
        focusedWin &&
        focusedWin.focused === true &&
        focusedWin.state !== 'minimized' &&
        (focusedWin.type === undefined || focusedWin.type === 'normal');

      if (!canAutoOpen) {
        return {
          found: false,
          code: 'no_piton_tab',
          defaultUrl,
          chromeFocused: Boolean(focusedWin?.focused),
          message: autoOpen
            ? 'No open Piton tab found and Chrome is not the active focused window (auto-open skipped).'
            : 'No open Piton tab found (auto-open disabled).',
        };
      }

      const created = await chrome.tabs.create({
        url: defaultUrl,
        active: true,
        windowId: focusedWin.id,
      });

      let loadedTab = serializeTab(created);
      try {
        loadedTab = await waitForTabComplete(created.id, {
          timeoutMs: waitTimeoutMs,
          expectNewLoad: false,
          targetUrl: defaultUrl,
        });
      } catch {
        // Fall through to bridge polling in case load event fired early
      }

      const deadline = Date.now() + waitTimeoutMs;
      while (Date.now() < deadline) {
        const probe = await probePitonBridgeInTab(created.id, loadedTab?.url || defaultUrl);
        if (probe) {
          const freshTab = await chrome.tabs.get(created.id).catch(() => loadedTab);
          return {
            found: true,
            tabId: created.id,
            url: freshTab?.url || loadedTab?.url || defaultUrl,
            title: freshTab?.title || loadedTab?.title || '',
            windowId: created.windowId,
            opened: true,
            bridgeVersion: probe.version,
          };
        }
        await new Promise((r) => setTimeout(r, 150));
      }

      return {
        found: false,
        code: 'piton_bridge_timeout',
        tabId: created.id,
        defaultUrl,
        message: `Opened ${defaultUrl} in tab ${created.id}, but window.pitonBridge did not mount within ${waitTimeoutMs}ms.`,
      };
    },

    'page.eval': async (params = {}) => {
      if (!params.expression || typeof params.expression !== 'string') {
        throw new PaxError(ERROR_CODES.INVALID_PARAMS, 'page.eval requires an expression string');
      }
      const tabId = await resolveTabId(params);
      const res = await cdpManager.sendCommand(
        tabId,
        'Runtime.evaluate',
        {
          expression: params.expression,
          awaitPromise: params.awaitPromise !== false,
          returnByValue: params.returnByValue !== false,
          userGesture: true,
        },
        { autoAttach: true }
      );

      if (res.exceptionDetails) {
        const msg =
          res.exceptionDetails.exception?.description ||
          res.exceptionDetails.text ||
          'Uncaught exception during page.eval';
        throw new PaxError(ERROR_CODES.CDP_ERROR, msg, res.exceptionDetails);
      }

      return {
        tabId,
        type: res.result?.type,
        subtype: res.result?.subtype,
        value: res.result?.value,
        description: res.result?.description,
      };
    },

    'page.content': async (params = {}) => {
      const tabId = await resolveTabId(params);
      const maxChars = Number(params.maxChars ?? 250000);
      return await execInTab(
        tabId,
        (limit) => ({
          title: document.title,
          url: location.href,
          readyState: document.readyState,
          text: (document.body?.innerText || '').slice(0, limit),
          html: (document.documentElement?.outerHTML || '').slice(0, limit),
        }),
        [maxChars]
      );
    },

    'page.snapshot': async (params = {}) => {
      const tabId = await resolveTabId(params);
      const maxElements = Number(params.maxElements ?? 120);
      return await execInTab(
        tabId,
        (limit) => {
          const cssEscape = (str) =>
            typeof CSS !== 'undefined' && CSS.escape ? CSS.escape(str) : String(str).replace(/([^\w-])/g, '\\$1');

          const buildSelector = (el) => {
            if (el.id) return `#${cssEscape(el.id)}`;
            const testId = el.getAttribute('data-testid');
            if (testId) return `[data-testid="${testId.replace(/"/g, '\\"')}"]`;
            const name = el.getAttribute('name');
            if (name && ['INPUT', 'TEXTAREA', 'SELECT', 'BUTTON'].includes(el.tagName)) {
              const cand = `${el.tagName.toLowerCase()}[name="${name.replace(/"/g, '\\"')}"]`;
              if (document.querySelectorAll(cand).length === 1) return cand;
            }
            const parts = [];
            let cur = el;
            while (cur && cur.nodeType === 1 && parts.length < 5) {
              let seg = cur.tagName.toLowerCase();
              if (cur.id) {
                parts.unshift(`#${cssEscape(cur.id)}`);
                break;
              }
              const parent = cur.parentElement;
              if (parent) {
                const siblings = Array.from(parent.children).filter((c) => c.tagName === cur.tagName);
                if (siblings.length > 1) {
                  seg += `:nth-of-type(${siblings.indexOf(cur) + 1})`;
                }
              }
              parts.unshift(seg);
              cur = parent;
            }
            return parts.join(' > ');
          };

          const selectorList =
            'a[href], button, input, textarea, select, summary, [role="button"], [role="link"], [role="textbox"], [role="checkbox"], [role="radio"], [role="tab"], [contenteditable="true"]';
          const nodes = Array.from(document.querySelectorAll(selectorList));
          const elements = [];

          for (const el of nodes) {
            if (elements.length >= limit) break;
            const rect = el.getBoundingClientRect();
            const style = window.getComputedStyle(el);
            const visible =
              rect.width > 0 &&
              rect.height > 0 &&
              style.visibility !== 'hidden' &&
              style.display !== 'none' &&
              style.opacity !== '0';
            if (!visible) continue;

            elements.push({
              index: elements.length,
              tag: el.tagName.toLowerCase(),
              type: el.getAttribute('type') || undefined,
              role: el.getAttribute('role') || undefined,
              selector: buildSelector(el),
              text: (el.innerText || el.textContent || '').trim().replace(/\s+/g, ' ').slice(0, 120),
              ariaLabel: el.getAttribute('aria-label') || undefined,
              placeholder: el.getAttribute('placeholder') || undefined,
              href: el.getAttribute('href') || undefined,
              value: 'value' in el && el.type !== 'password' ? String(el.value ?? '').slice(0, 120) : undefined,
              disabled: Boolean(el.disabled),
              checked: typeof el.checked === 'boolean' ? el.checked : undefined,
              rect: {
                x: Math.round(rect.x),
                y: Math.round(rect.y),
                width: Math.round(rect.width),
                height: Math.round(rect.height),
              },
            });
          }

          return {
            title: document.title,
            url: location.href,
            viewport: {
              width: window.innerWidth,
              height: window.innerHeight,
              scrollX: Math.round(window.scrollX),
              scrollY: Math.round(window.scrollY),
            },
            elementCount: elements.length,
            elements,
          };
        },
        [maxElements]
      );
    },

    // -------------------------------------------------------------------------
    // dom.*
    // -------------------------------------------------------------------------
    'dom.query': async (params = {}) => {
      if (!params.selector || typeof params.selector !== 'string') {
        throw new PaxError(ERROR_CODES.INVALID_PARAMS, 'dom.query requires a selector string');
      }
      const tabId = await resolveTabId(params);
      const all = Boolean(params.all);
      const limit = Number(params.limit ?? 50);

      return await execInTab(
        tabId,
        (selector, queryAll, maxItems) => {
          const describe = (el) => {
            const rect = el.getBoundingClientRect();
            const style = window.getComputedStyle(el);
            const attrs = {};
            for (const a of el.attributes) {
              attrs[a.name] = a.value;
            }
            return {
              tag: el.tagName.toLowerCase(),
              id: el.id || undefined,
              classes: Array.from(el.classList),
              text: (el.innerText || el.textContent || '').trim().slice(0, 500),
              value: 'value' in el && el.type !== 'password' ? String(el.value ?? '') : undefined,
              attrs,
              visible: rect.width > 0 && rect.height > 0 && style.visibility !== 'hidden' && style.display !== 'none',
              rect: {
                x: Math.round(rect.x),
                y: Math.round(rect.y),
                width: Math.round(rect.width),
                height: Math.round(rect.height),
              },
            };
          };

          if (queryAll) {
            const matched = Array.from(document.querySelectorAll(selector)).slice(0, maxItems);
            return { count: matched.length, elements: matched.map(describe) };
          }
          const el = document.querySelector(selector);
          return { found: Boolean(el), element: el ? describe(el) : null };
        },
        [params.selector, all, limit]
      );
    },

    'dom.click': async (params = {}) => {
      const tabId = await resolveTabId(params);
      const hasCoords = typeof params.x === 'number' && typeof params.y === 'number';
      if (!hasCoords && (!params.selector || typeof params.selector !== 'string')) {
        throw new PaxError(ERROR_CODES.INVALID_PARAMS, 'dom.click requires either selector or numeric x & y coordinates');
      }

      if (hasCoords || params.trusted) {
        let x = params.x;
        let y = params.y;
        if (!hasCoords) {
          const info = await execInTab(
            tabId,
            (selector) => {
              const el = document.querySelector(selector);
              if (!el) return { found: false };
              el.scrollIntoView({ block: 'center', inline: 'center', behavior: 'instant' });
              const rect = el.getBoundingClientRect();
              return {
                found: true,
                x: rect.left + rect.width / 2,
                y: rect.top + rect.height / 2,
                tag: el.tagName.toLowerCase(),
              };
            },
            [params.selector]
          );
          if (!info.found) {
            throw new PaxError(ERROR_CODES.COMMAND_FAILED, `Element not found for selector: ${params.selector}`);
          }
          x = info.x;
          y = info.y;
        }

        const button = params.button || 'left';
        const clickCount = Number(params.clickCount ?? 1);
        await cdpManager.sendCommand(tabId, 'Input.dispatchMouseEvent', { type: 'mouseMoved', x, y });
        await cdpManager.sendCommand(tabId, 'Input.dispatchMouseEvent', {
          type: 'mousePressed',
          x,
          y,
          button,
          clickCount,
        });
        await cdpManager.sendCommand(tabId, 'Input.dispatchMouseEvent', {
          type: 'mouseReleased',
          x,
          y,
          button,
          clickCount,
        });
        return { clicked: true, via: 'cdp', x: Math.round(x), y: Math.round(y) };
      }

      const res = await execInTab(
        tabId,
        (selector) => {
          const el = document.querySelector(selector);
          if (!el) return { found: false };
          el.scrollIntoView({ block: 'center', inline: 'center', behavior: 'instant' });
          if (typeof el.focus === 'function') el.focus();
          el.click();
          const rect = el.getBoundingClientRect();
          return {
            found: true,
            tag: el.tagName.toLowerCase(),
            text: (el.innerText || el.textContent || '').trim().slice(0, 120),
            x: Math.round(rect.left + rect.width / 2),
            y: Math.round(rect.top + rect.height / 2),
          };
        },
        [params.selector]
      );
      if (!res.found) {
        throw new PaxError(ERROR_CODES.COMMAND_FAILED, `Element not found for selector: ${params.selector}`);
      }
      return { clicked: true, via: 'scripting', ...res };
    },

    'dom.type': async (params = {}) => {
      if (!params.selector || typeof params.selector !== 'string') {
        throw new PaxError(ERROR_CODES.INVALID_PARAMS, 'dom.type requires a selector string');
      }
      if (params.text === undefined || params.text === null) {
        throw new PaxError(ERROR_CODES.INVALID_PARAMS, 'dom.type requires a text value');
      }

      const tabId = await resolveTabId(params);
      const text = String(params.text);
      const clear = Boolean(params.clear);
      const pressEnter = Boolean(params.pressEnter);

      if (params.trusted) {
        const prep = await execInTab(
          tabId,
          (selector, shouldClear) => {
            const el = document.querySelector(selector);
            if (!el) return { found: false };
            el.scrollIntoView({ block: 'center', inline: 'center', behavior: 'instant' });
            el.focus();
            if (shouldClear && 'value' in el) {
              el.value = '';
              el.dispatchEvent(new Event('input', { bubbles: true }));
            }
            return { found: true, tag: el.tagName.toLowerCase() };
          },
          [params.selector, clear]
        );
        if (!prep.found) {
          throw new PaxError(ERROR_CODES.COMMAND_FAILED, `Element not found for selector: ${params.selector}`);
        }
        await cdpManager.sendCommand(tabId, 'Input.insertText', { text });
        if (pressEnter) {
          await handlers['dom.press']({ tabId, key: 'Enter' });
        }
        return { typed: true, via: 'cdp', selector: params.selector, length: text.length };
      }

      const res = await execInTab(
        tabId,
        (selector, valueToType, shouldClear, sendEnter) => {
          const el = document.querySelector(selector);
          if (!el) return { found: false };
          el.scrollIntoView({ block: 'center', inline: 'center', behavior: 'instant' });
          el.focus();

          if (el.isContentEditable) {
            el.textContent = shouldClear ? valueToType : (el.textContent || '') + valueToType;
            el.dispatchEvent(new Event('input', { bubbles: true }));
          } else if ('value' in el) {
            const nextVal = shouldClear ? valueToType : String(el.value || '') + valueToType;
            const proto =
              el.tagName === 'TEXTAREA'
                ? window.HTMLTextAreaElement.prototype
                : el.tagName === 'SELECT'
                ? window.HTMLSelectElement.prototype
                : window.HTMLInputElement.prototype;
            const setter = Object.getOwnPropertyDescriptor(proto, 'value')?.set;
            if (setter) setter.call(el, nextVal);
            else el.value = nextVal;
            el.dispatchEvent(new Event('input', { bubbles: true }));
            el.dispatchEvent(new Event('change', { bubbles: true }));
          }

          if (sendEnter) {
            el.dispatchEvent(new KeyboardEvent('keydown', { key: 'Enter', code: 'Enter', keyCode: 13, bubbles: true }));
            el.dispatchEvent(new KeyboardEvent('keyup', { key: 'Enter', code: 'Enter', keyCode: 13, bubbles: true }));
            if (el.form && typeof el.form.requestSubmit === 'function') {
              el.form.requestSubmit();
            }
          }

          return {
            found: true,
            tag: el.tagName.toLowerCase(),
            value: el.isContentEditable ? el.textContent : el.value,
          };
        },
        [params.selector, text, clear, pressEnter]
      );

      if (!res.found) {
        throw new PaxError(ERROR_CODES.COMMAND_FAILED, `Element not found for selector: ${params.selector}`);
      }
      return { typed: true, via: 'scripting', ...res };
    },

    'dom.press': async (params = {}) => {
      if (!params.key || typeof params.key !== 'string') {
        throw new PaxError(ERROR_CODES.INVALID_PARAMS, 'dom.press requires a key string');
      }
      const tabId = await resolveTabId(params);
      const modifiers = computeModifierMask(params.modifiers || []);
      const spec = SPECIAL_KEYS[params.key] || {
        key: params.key,
        text: params.key.length === 1 ? params.key : undefined,
      };

      await cdpManager.sendCommand(tabId, 'Input.dispatchKeyEvent', {
        type: 'rawKeyDown',
        key: spec.key,
        code: spec.code,
        windowsVirtualKeyCode: spec.windowsVirtualKeyCode,
        modifiers,
      });
      if (spec.text && modifiers === 0) {
        await cdpManager.sendCommand(tabId, 'Input.dispatchKeyEvent', {
          type: 'char',
          text: spec.text,
          key: spec.key,
          modifiers,
        });
      }
      await cdpManager.sendCommand(tabId, 'Input.dispatchKeyEvent', {
        type: 'keyUp',
        key: spec.key,
        code: spec.code,
        windowsVirtualKeyCode: spec.windowsVirtualKeyCode,
        modifiers,
      });

      return { pressed: params.key, modifiers };
    },

    'dom.scroll': async (params = {}) => {
      const tabId = await resolveTabId(params);
      return await execInTab(
        tabId,
        (opts) => {
          if (opts.selector) {
            const el = document.querySelector(opts.selector);
            if (!el) return { found: false };
            el.scrollIntoView({ behavior: opts.behavior || 'instant', block: opts.block || 'center' });
            return { found: true, scrollX: Math.round(window.scrollX), scrollY: Math.round(window.scrollY) };
          }
          if (typeof opts.deltaX === 'number' || typeof opts.deltaY === 'number') {
            window.scrollBy({
              left: opts.deltaX || 0,
              top: opts.deltaY || 0,
              behavior: opts.behavior || 'instant',
            });
          } else {
            window.scrollTo({
              left: opts.x ?? window.scrollX,
              top: opts.y ?? window.scrollY,
              behavior: opts.behavior || 'instant',
            });
          }
          return { scrollX: Math.round(window.scrollX), scrollY: Math.round(window.scrollY) };
        },
        [params]
      );
    },

    'dom.waitFor': async (params = {}) => {
      if (!params.selector || typeof params.selector !== 'string') {
        throw new PaxError(ERROR_CODES.INVALID_PARAMS, 'dom.waitFor requires a selector string');
      }
      const tabId = await resolveTabId(params);
      const timeoutMs = Number(params.timeoutMs ?? 10000);
      const visible = Boolean(params.visible);

      const res = await execInTab(
        tabId,
        (selector, timeout, requireVisible) =>
          new Promise((resolve) => {
            const check = () => {
              const el = document.querySelector(selector);
              if (!el) return null;
              if (requireVisible) {
                const rect = el.getBoundingClientRect();
                const style = window.getComputedStyle(el);
                if (rect.width <= 0 || rect.height <= 0 || style.visibility === 'hidden' || style.display === 'none') {
                  return null;
                }
              }
              return {
                found: true,
                tag: el.tagName.toLowerCase(),
                text: (el.innerText || el.textContent || '').trim().slice(0, 200),
              };
            };

            const immediate = check();
            if (immediate) {
              resolve(immediate);
              return;
            }

            let done = false;
            const finish = (val) => {
              if (done) return;
              done = true;
              clearTimeout(timer);
              clearInterval(poll);
              observer.disconnect();
              resolve(val);
            };

            const observer = new MutationObserver(() => {
              const match = check();
              if (match) finish(match);
            });
            observer.observe(document.documentElement || document, {
              childList: true,
              subtree: true,
              attributes: true,
            });
            const poll = setInterval(() => {
              const match = check();
              if (match) finish(match);
            }, 150);
            const timer = setTimeout(() => finish({ found: false, timedOut: true }), timeout);
          }),
        [params.selector, timeoutMs, visible]
      );

      if (!res.found) {
        throw new PaxError(ERROR_CODES.TIMEOUT, `Timed out after ${timeoutMs}ms waiting for selector '${params.selector}'`);
      }
      return res;
    },

    // -------------------------------------------------------------------------
    // cdp.* (Full raw Chrome DevTools Protocol control)
    // -------------------------------------------------------------------------
    'cdp.attach': async (params = {}) => {
      const tabId = await resolveTabId(params);
      return await cdpManager.attach(tabId, params.protocolVersion || '1.3');
    },

    'cdp.detach': async (params = {}) => {
      if (params.all) {
        return { detached: await cdpManager.detachAll() };
      }
      const tabId = await resolveTabId(params);
      return await cdpManager.detach(tabId);
    },

    'cdp.targets': async () => ({
      targets: await cdpManager.getTargets(),
      attached: cdpManager.listAttached(),
    }),

    'cdp.send': async (params = {}) => {
      const tabId = await resolveTabId(params);
      const cdpMethod = params.cdpMethod || params.method;
      const cdpParams = params.cdpParams || params.params || {};
      const autoAttach = params.autoAttach !== false;
      const result = await cdpManager.sendCommand(tabId, cdpMethod, cdpParams, { autoAttach });
      return { tabId, cdpMethod, result };
    },

    // -------------------------------------------------------------------------
    // cookies.*, history.*, bookmarks.*, downloads.*, events.*
    // -------------------------------------------------------------------------
    'cookies.getAll': async (params = {}) => {
      const details = {};
      for (const k of ['url', 'domain', 'name', 'path', 'secure', 'session', 'storeId']) {
        if (params[k] !== undefined) details[k] = params[k];
      }
      return await chrome.cookies.getAll(details);
    },

    'cookies.set': async (params = {}) => {
      if (!params.url || !params.name) {
        throw new PaxError(ERROR_CODES.INVALID_PARAMS, 'cookies.set requires url and name');
      }
      const details = {};
      for (const k of ['url', 'name', 'value', 'domain', 'path', 'secure', 'httpOnly', 'sameSite', 'expirationDate', 'storeId']) {
        if (params[k] !== undefined) details[k] = params[k];
      }
      return await chrome.cookies.set(details);
    },

    'cookies.remove': async (params = {}) => {
      if (!params.url || !params.name) {
        throw new PaxError(ERROR_CODES.INVALID_PARAMS, 'cookies.remove requires url and name');
      }
      return await chrome.cookies.remove({
        url: params.url,
        name: params.name,
        ...(params.storeId ? { storeId: params.storeId } : {}),
      });
    },

    'history.search': async (params = {}) => {
      return await chrome.history.search({
        text: params.text ?? '',
        maxResults: Number(params.maxResults ?? 25),
        ...(params.startTime !== undefined ? { startTime: Number(params.startTime) } : {}),
        ...(params.endTime !== undefined ? { endTime: Number(params.endTime) } : {}),
      });
    },

    'bookmarks.tree': async () => {
      return await chrome.bookmarks.getTree();
    },

    'bookmarks.search': async (params = {}) => {
      if (!params.query) {
        throw new PaxError(ERROR_CODES.INVALID_PARAMS, 'bookmarks.search requires query');
      }
      return await chrome.bookmarks.search(params.query);
    },

    'downloads.start': async (params = {}) => {
      if (!params.url) {
        throw new PaxError(ERROR_CODES.INVALID_PARAMS, 'downloads.start requires url');
      }
      const downloadId = await chrome.downloads.download({
        url: params.url,
        ...(params.filename ? { filename: params.filename } : {}),
        saveAs: Boolean(params.saveAs),
      });
      return { downloadId };
    },

    'downloads.list': async (params = {}) => {
      return await chrome.downloads.search({
        limit: Number(params.limit ?? 20),
        orderBy: ['-startTime'],
      });
    },

    'events.configure': async (params = {}) => {
      return eventForwarder.configure(params);
    },
  };

  async function dispatch(method, params = {}) {
    const handler = handlers[method];
    if (!handler) {
      throw new PaxError(
        ERROR_CODES.UNKNOWN_METHOD,
        `Unknown method '${method}'. Call 'browser.methods' to list supported commands.`
      );
    }
    return await handler(params || {});
  }

  return {
    dispatch,
    getMethods: () => Object.keys(handlers).sort(),
  };
}
