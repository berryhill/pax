import { CdpManager } from './lib/cdp-manager.js';
import { BridgeClient } from './lib/bridge-client.js';
import {
  extractChatGptTurnsFromPage,
  isChatGptConversationUrl,
} from './lib/chatgpt-extractor.js';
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

bridgeClient.onStateChange(broadcastUiState);
cdpManager.onDetach(broadcastUiState);

// Top-level MV3 lifecycle listeners
chrome.alarms.onAlarm.addListener((alarm) => {
  bridgeClient.handleAlarm(alarm);
});

chrome.runtime.onInstalled.addListener(() => {
  configureSidePanelBehavior();
  bridgeClient.init();
});

chrome.runtime.onStartup.addListener(() => {
  configureSidePanelBehavior();
  bridgeClient.init();
});

if (chrome.tabs?.onActivated) {
  chrome.tabs.onActivated.addListener(() => {
    broadcastActiveTab();
  });
}

if (chrome.tabs?.onUpdated) {
  chrome.tabs.onUpdated.addListener((_tabId, changeInfo, tab) => {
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
    } catch {
      uiPorts.delete(port);
    }
  });
});

chrome.runtime.onMessage.addListener((message, _sender, sendResponse) => {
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
