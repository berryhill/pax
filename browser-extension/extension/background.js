import { CdpManager } from './lib/cdp-manager.js';
import { BridgeClient } from './lib/bridge-client.js';
import {
  extractChatGptTurnsFromPage,
  isChatGptConversationUrl,
} from './lib/chatgpt-extractor.js';
import {
  MAX_PICKED_ELEMENTS,
  injectElementPickerController,
  normalizePickedElement,
  probeFrameworkMetadataInMainWorld,
} from './lib/element-picker.js';
import { injectPageAnnotatorController } from './lib/page-annotator.js';
import {
  BRIDGE_SETTINGS_STORAGE_KEY,
  detectChangedCredentialKeysFromSync,
} from './lib/credential-storage.js';
import { EventForwarder } from './lib/event-forwarder.js';
import { createCommandRouter } from './lib/command-router.js';

const cdpManager = new CdpManager();
let eventForwarder = null;
let commandRouter = null;

const bridgeClient = new BridgeClient({
  async onCommand(method, params) {
    return await commandRouter.dispatch(method, params);
  },
  getMeta() {
    const manifest = chrome.runtime.getManifest();
    return {
      extensionName: manifest.name,
      extensionVersion: manifest.version,
      extensionId: chrome.runtime.id,
      userAgent: navigator.userAgent,
      capabilities: [
        'browser',
        'windows',
        'tabs',
        'page',
        'dom',
        'cdp',
        'cookies',
        'history',
        'bookmarks',
        'downloads',
        'events',
      ],
    };
  },
});

eventForwarder = new EventForwarder({ bridgeClient, cdpManager });
commandRouter = createCommandRouter({ cdpManager, eventForwarder });

// Track live sidepanel and popup ports for real-time UI updates
const uiPorts = new Set();
const UI_PORT_NAMES = new Set(['pax-sidepanel', 'pax-popup']);

// Element picker & page annotator runtime state (in-memory)
let activePickerTabId = null;
let pendingPickedElements = [];
let pendingPickerError = null;
let activeAnnotatorTabId = null;

function configureSidePanelBehavior() {
  if (chrome.sidePanel?.setPanelBehavior) {
    chrome.sidePanel.setPanelBehavior({ openPanelOnActionClick: true }).catch(() => {});
  }
}

function getFullUiState() {
  return {
    ...bridgeClient.getState(),
    attachedTabs: cdpManager.listAttached(),
    methodCount: commandRouter.getMethods().length,
  };
}

function broadcastToUiPorts(payload) {
  if (uiPorts.size === 0) return;
  for (const port of uiPorts) {
    try {
      port.postMessage(payload);
    } catch {
      uiPorts.delete(port);
    }
  }
}

function broadcastUiState() {
  broadcastToUiPorts({ type: 'state', state: getFullUiState() });
}

async function getActiveTabMetadata() {
  try {
    return await commandRouter.dispatch('tabs.active', {});
  } catch {
    return null;
  }
}

function isInspectableTabUrl(url) {
  return typeof url === 'string' && (url.startsWith('http://') || url.startsWith('https://'));
}

async function getActiveTabContext({ includeSnapshot = true, maxElements = 35, maxTextChars = 3500 } = {}) {
  const tab = await getActiveTabMetadata();
  if (!tab) {
    return { tab: null, snapshot: null, textExcerpt: '' };
  }
  if (!includeSnapshot || !isInspectableTabUrl(tab.url)) {
    return { tab, snapshot: null, textExcerpt: '' };
  }

  let snapshot = null;
  let textExcerpt = '';
  try {
    snapshot = await commandRouter.dispatch('page.snapshot', {
      tabId: tab.id,
      maxElements,
    });
  } catch {
    // Restricted or transitioning page
  }

  try {
    const content = await commandRouter.dispatch('page.content', {
      tabId: tab.id,
      maxChars: maxTextChars,
    });
    textExcerpt = String(content?.text || '').trim().slice(0, maxTextChars);
  } catch {
    // Restricted or transitioning page
  }

  return { tab, snapshot, textExcerpt };
}

async function broadcastActiveTab() {
  if (uiPorts.size === 0) return;
  const tab = await getActiveTabMetadata();
  broadcastToUiPorts({ type: 'activeTab', tab });
}

function broadcastPickerState() {
  broadcastToUiPorts({
    type: 'pickerState',
    active: activePickerTabId !== null,
    tabId: activePickerTabId,
  });
}

function broadcastAnnotatorState() {
  broadcastToUiPorts({
    type: 'annotatorState',
    active: activeAnnotatorTabId !== null,
    tabId: activeAnnotatorTabId,
  });
}

async function stopAnnotatorOnTab(tabId) {
  if (tabId == null) return;
  try {
    await chrome.scripting.executeScript({
      target: { tabId },
      world: 'ISOLATED',
      func: injectPageAnnotatorController,
      args: ['stop'],
    });
  } catch {
    // Tab may have navigated, closed, or been restricted
  }
}

async function controlPageAnnotator(mode = 'toggle', { tabId = null } = {}) {
  if (mode === 'stop') {
    const prevTabId = activeAnnotatorTabId;
    activeAnnotatorTabId = null;
    if (prevTabId !== null) {
      await stopAnnotatorOnTab(prevTabId);
    }
    broadcastAnnotatorState();
    return { ok: true, active: false, tabId: null };
  }

  if (mode === 'clear') {
    if (activeAnnotatorTabId !== null) {
      try {
        await chrome.scripting.executeScript({
          target: { tabId: activeAnnotatorTabId },
          world: 'ISOLATED',
          func: injectPageAnnotatorController,
          args: ['clear'],
        });
      } catch {
        // Ignore stale tab
      }
    }
    return { ok: true, active: activeAnnotatorTabId !== null, tabId: activeAnnotatorTabId };
  }

  const tab = await resolvePickerTargetTab(tabId);
  if (!tab || tab.id == null) {
    return { ok: false, active: false, error: 'No active browser tab found.' };
  }

  if (mode === 'toggle' && activeAnnotatorTabId === tab.id) {
    activeAnnotatorTabId = null;
    await stopAnnotatorOnTab(tab.id);
    broadcastAnnotatorState();
    return { ok: true, active: false, tabId: null };
  }

  if (!isInspectableTabUrl(tab.url)) {
    if (activeAnnotatorTabId !== null) {
      const prev = activeAnnotatorTabId;
      activeAnnotatorTabId = null;
      await stopAnnotatorOnTab(prev);
      broadcastAnnotatorState();
    }
    return {
      ok: false,
      active: false,
      error: 'Drawing overlay works on http(s) pages only (Chrome restricts chrome:// and extension pages).',
    };
  }

  // Ensure element picker is cleanly dismissed before activating drawing overlay
  if (activePickerTabId !== null) {
    const prevPicker = activePickerTabId;
    activePickerTabId = null;
    await stopPickerOnTab(prevPicker);
    broadcastPickerState();
  }

  if (activeAnnotatorTabId !== null && activeAnnotatorTabId !== tab.id) {
    await stopAnnotatorOnTab(activeAnnotatorTabId);
    activeAnnotatorTabId = null;
  }

  try {
    const results = await chrome.scripting.executeScript({
      target: { tabId: tab.id },
      world: 'ISOLATED',
      func: injectPageAnnotatorController,
      args: [mode === 'toggle' ? 'toggle' : 'start'],
    });
    const active = Boolean(results?.[0]?.result?.active);
    activeAnnotatorTabId = active ? tab.id : null;
    broadcastAnnotatorState();
    return { ok: true, active, tabId: activeAnnotatorTabId };
  } catch (err) {
    activeAnnotatorTabId = null;
    broadcastAnnotatorState();
    return {
      ok: false,
      active: false,
      error: `Cannot activate drawing overlay on this page (${err?.message || 'restricted page'}).`,
    };
  }
}

async function stopPickerOnTab(tabId) {
  if (tabId == null) return;
  try {
    await chrome.scripting.executeScript({
      target: { tabId },
      world: 'ISOLATED',
      func: injectElementPickerController,
      args: ['stop'],
    });
  } catch {
    // Tab may have navigated, closed, or been restricted
  }
}

async function resolvePickerTargetTab(explicitTabId = null) {
  if (explicitTabId != null && chrome.tabs?.get) {
    try {
      return await chrome.tabs.get(Number(explicitTabId));
    } catch {
      return null;
    }
  }
  return await getActiveTabMetadata();
}

async function controlElementPicker(mode = 'toggle', { tabId = null } = {}) {
  if (mode === 'stop') {
    const prevTabId = activePickerTabId;
    activePickerTabId = null;
    if (prevTabId !== null) {
      await stopPickerOnTab(prevTabId);
    }
    broadcastPickerState();
    return { ok: true, active: false, tabId: null };
  }

  const tab = await resolvePickerTargetTab(tabId);
  if (!tab || tab.id == null) {
    return { ok: false, active: false, error: 'No active browser tab found.' };
  }

  if (mode === 'toggle' && activePickerTabId === tab.id) {
    activePickerTabId = null;
    await stopPickerOnTab(tab.id);
    broadcastPickerState();
    return { ok: true, active: false, tabId: null };
  }

  if (!isInspectableTabUrl(tab.url)) {
    if (activePickerTabId !== null) {
      const prev = activePickerTabId;
      activePickerTabId = null;
      await stopPickerOnTab(prev);
      broadcastPickerState();
    }
    return {
      ok: false,
      active: false,
      error: 'Element picker works on http(s) pages only (Chrome restricts chrome:// and extension pages).',
    };
  }

  if (activeAnnotatorTabId !== null) {
    const prevAnnotator = activeAnnotatorTabId;
    activeAnnotatorTabId = null;
    await stopAnnotatorOnTab(prevAnnotator);
    broadcastAnnotatorState();
  }

  if (activePickerTabId !== null && activePickerTabId !== tab.id) {
    await stopPickerOnTab(activePickerTabId);
    activePickerTabId = null;
  }

  try {
    const results = await chrome.scripting.executeScript({
      target: { tabId: tab.id },
      world: 'ISOLATED',
      func: injectElementPickerController,
      args: [mode === 'toggle' ? 'toggle' : 'start'],
    });
    const active = Boolean(results?.[0]?.result?.active);
    activePickerTabId = active ? tab.id : null;
    broadcastPickerState();
    return { ok: true, active, tabId: activePickerTabId };
  } catch (err) {
    activePickerTabId = null;
    broadcastPickerState();
    return {
      ok: false,
      active: false,
      error: `Cannot activate element picker on this page (${err?.message || 'restricted page'}).`,
    };
  }
}

async function handleElementPickedFromPage(message, sender) {
  const tab = sender?.tab || (await getActiveTabMetadata());
  let framework = null;
  if (tab?.id != null && isInspectableTabUrl(tab.url)) {
    try {
      const probeRes = await chrome.scripting.executeScript({
        target: { tabId: tab.id },
        world: 'MAIN',
        func: probeFrameworkMetadataInMainWorld,
        args: [message?.element?.selector || '', message?.element?.point || null],
      });
      framework = probeRes?.[0]?.result || null;
    } catch {
      // Non-fatal: page CSP or transient navigation
    }
  }

  const normalized = normalizePickedElement(message.element, { tab, framework });
  const multi = Boolean(message.multi);

  if (!multi) {
    activePickerTabId = null;
    broadcastPickerState();
  }

  if (uiPorts.size > 0) {
    broadcastToUiPorts({ type: 'elementPicked', element: normalized, multi });
  } else {
    pendingPickedElements.push(normalized);
    if (pendingPickedElements.length > MAX_PICKED_ELEMENTS) {
      pendingPickedElements = pendingPickedElements.slice(-MAX_PICKED_ELEMENTS);
    }
  }

  return { ok: true, element: normalized, multi };
}

bridgeClient.onStateChange(broadcastUiState);
cdpManager.onDetach(broadcastUiState);

// Top-level MV3 lifecycle listeners
chrome.alarms.onAlarm.addListener((alarm) => {
  bridgeClient.handleAlarm(alarm);
});

if (chrome.storage?.onChanged) {
  chrome.storage.onChanged.addListener((changes, areaName) => {
    if (areaName !== 'sync') return;
    const changedKeys = detectChangedCredentialKeysFromSync(changes);
    if (changedKeys.includes(BRIDGE_SETTINGS_STORAGE_KEY)) {
      bridgeClient.handleSyncStorageChange().catch(() => {});
    }
  });
}

chrome.runtime.onInstalled.addListener(() => {
  configureSidePanelBehavior();
  bridgeClient.init();
});

chrome.runtime.onStartup.addListener(() => {
  configureSidePanelBehavior();
  bridgeClient.init();
});

if (chrome.commands?.onCommand) {
  chrome.commands.onCommand.addListener((command, tab) => {
    if (command !== 'pick-element') return;

    // Preserve user gesture by opening the Side Panel synchronously when closed
    if (uiPorts.size === 0 && chrome.sidePanel?.open) {
      const openOpts =
        tab?.windowId != null
          ? { windowId: tab.windowId }
          : tab?.id != null
            ? { tabId: tab.id }
            : null;
      if (openOpts) {
        chrome.sidePanel.open(openOpts).catch(() => {});
      }
    }

    controlElementPicker('toggle', { tabId: tab?.id ?? null })
      .then((res) => {
        if (!res?.ok && res?.error) {
          if (uiPorts.size > 0) {
            broadcastToUiPorts({ type: 'pickerError', error: res.error });
          } else {
            pendingPickerError = res.error;
          }
        }
      })
      .catch(() => {});
  });
}

if (chrome.tabs?.onActivated) {
  chrome.tabs.onActivated.addListener((activeInfo) => {
    if (activePickerTabId !== null && activePickerTabId !== activeInfo?.tabId) {
      const prevTabId = activePickerTabId;
      activePickerTabId = null;
      stopPickerOnTab(prevTabId);
      broadcastPickerState();
    }
    broadcastActiveTab();
  });
}

if (chrome.tabs?.onRemoved) {
  chrome.tabs.onRemoved.addListener((tabId) => {
    if (tabId === activePickerTabId) {
      activePickerTabId = null;
      broadcastPickerState();
    }
    if (tabId === activeAnnotatorTabId) {
      activeAnnotatorTabId = null;
      broadcastAnnotatorState();
    }
  });
}

if (chrome.tabs?.onUpdated) {
  chrome.tabs.onUpdated.addListener((tabId, changeInfo, tab) => {
    if (tabId === activePickerTabId && changeInfo.status === 'loading') {
      activePickerTabId = null;
      broadcastPickerState();
    }
    if (tabId === activeAnnotatorTabId && changeInfo.status === 'loading') {
      activeAnnotatorTabId = null;
      broadcastAnnotatorState();
    }
    if (tab?.active && (changeInfo.title || changeInfo.url || changeInfo.status === 'complete')) {
      broadcastActiveTab();
    }
  });
}

if (chrome.windows?.onFocusChanged) {
  chrome.windows.onFocusChanged.addListener((windowId) => {
    if (windowId !== chrome.windows.WINDOW_ID_NONE) {
      broadcastActiveTab();
    }
  });
}

chrome.runtime.onConnect.addListener((port) => {
  if (!UI_PORT_NAMES.has(port.name)) return;
  uiPorts.add(port);
  port.onDisconnect.addListener(() => uiPorts.delete(port));
  bridgeClient.init().then(async () => {
    try {
      port.postMessage({ type: 'state', state: getFullUiState() });
      const tab = await getActiveTabMetadata();
      port.postMessage({ type: 'activeTab', tab });
      port.postMessage({
        type: 'pickerState',
        active: activePickerTabId !== null,
        tabId: activePickerTabId,
      });
      port.postMessage({
        type: 'annotatorState',
        active: activeAnnotatorTabId !== null,
        tabId: activeAnnotatorTabId,
      });
      if (pendingPickerError) {
        const errText = pendingPickerError;
        pendingPickerError = null;
        port.postMessage({ type: 'pickerError', error: errText });
      }
      if (pendingPickedElements.length > 0) {
        const queued = pendingPickedElements.splice(0, pendingPickedElements.length);
        for (const el of queued) {
          port.postMessage({ type: 'elementPicked', element: el, multi: false });
        }
      }
    } catch {
      uiPorts.delete(port);
    }
  });
});

chrome.runtime.onMessage.addListener((message, sender, sendResponse) => {
  (async () => {
    await bridgeClient.init();
    switch (message?.action) {
      case 'getState':
        return getFullUiState();
      case 'connect':
        bridgeClient.connect();
        return getFullUiState();
      case 'disconnect':
        bridgeClient.disconnect();
        return getFullUiState();
      case 'reconnect':
        bridgeClient.reconnect();
        return getFullUiState();
      case 'updateSettings':
        await bridgeClient.updateSettings(message.settings || {});
        return getFullUiState();
      case 'detachTab':
        await cdpManager.detach(Number(message.tabId));
        broadcastUiState();
        return getFullUiState();
      case 'detachAll':
        await cdpManager.detachAll();
        broadcastUiState();
        return getFullUiState();
      case 'getActiveTab':
        return { tab: await getActiveTabMetadata() };
      case 'getActiveTabContext':
        return await getActiveTabContext({
          includeSnapshot: message.includeSnapshot !== false,
          maxElements: message.maxElements ?? 35,
          maxTextChars: message.maxTextChars ?? 3500,
        });
      case 'extractChatGptThread': {
        const tab = await getActiveTabMetadata();
        if (!tab || !isChatGptConversationUrl(tab.url)) {
          return { error: 'Open a ChatGPT conversation tab (/c/...) before syncing.' };
        }
        const results = await chrome.scripting.executeScript({
          target: { tabId: tab.id },
          world: 'ISOLATED',
          func: extractChatGptTurnsFromPage,
        });
        const extracted = results?.[0]?.result || null;
        if (!extracted) {
          return { error: 'Could not read turns from the active ChatGPT tab.' };
        }
        return { tab, extracted };
      }
      case 'executeLocalCommand': {
        const method = String(message.method || '').trim();
        if (!method) {
          return { error: 'executeLocalCommand requires a method string' };
        }
        const result = await commandRouter.dispatch(method, message.params || {});
        return { result };
      }
      case 'startElementPicker':
        return await controlElementPicker('start', { tabId: message.tabId ?? null });
      case 'stopElementPicker':
        return await controlElementPicker('stop');
      case 'toggleElementPicker':
        return await controlElementPicker('toggle', { tabId: message.tabId ?? null });
      case 'getElementPickerState':
        return { active: activePickerTabId !== null, tabId: activePickerTabId };
      case 'elementPicked':
        return await handleElementPickedFromPage(message, sender);
      case 'elementPickerCancelled':
        if (activePickerTabId === sender?.tab?.id || sender?.tab == null) {
          activePickerTabId = null;
          broadcastPickerState();
        }
        return { ok: true, active: false };
      case 'startPageAnnotator':
        return await controlPageAnnotator('start', { tabId: message.tabId ?? null });
      case 'stopPageAnnotator':
        return await controlPageAnnotator('stop');
      case 'togglePageAnnotator':
        return await controlPageAnnotator('toggle', { tabId: message.tabId ?? null });
      case 'clearPageAnnotator':
        return await controlPageAnnotator('clear');
      case 'getPageAnnotatorState':
        return { active: activeAnnotatorTabId !== null, tabId: activeAnnotatorTabId };
      case 'pageAnnotatorClosed':
        if (activeAnnotatorTabId === sender?.tab?.id || sender?.tab == null) {
          activeAnnotatorTabId = null;
          broadcastAnnotatorState();
        }
        return { ok: true, active: false };
      case 'micPermissionGranted':
        broadcastToUiPorts({ type: 'micPermissionGranted' });
        return { ok: true };
      default:
        return { error: `Unknown UI action: ${message?.action}` };
    }
  })()
    .then(sendResponse)
    .catch((err) => sendResponse({ error: err?.message || String(err) }));
  return true;
});

// Initialize immediately on service worker startup
configureSidePanelBehavior();
bridgeClient.init();
