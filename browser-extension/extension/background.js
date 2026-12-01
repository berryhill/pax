import { CdpManager } from './lib/cdp-manager.js';
import { BridgeClient } from './lib/bridge-client.js';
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

// Track live popup ports for real-time UI updates
const popupPorts = new Set();

function getFullUiState() {
  return {
    ...bridgeClient.getState(),
    attachedTabs: cdpManager.listAttached(),
    methodCount: commandRouter.getMethods().length,
  };
}

function broadcastUiState() {
  if (popupPorts.size === 0) return;
  const payload = { type: 'state', state: getFullUiState() };
  for (const port of popupPorts) {
    try {
      port.postMessage(payload);
    } catch {
      popupPorts.delete(port);
    }
  }
}

bridgeClient.onStateChange(broadcastUiState);
cdpManager.onDetach(broadcastUiState);

// Top-level MV3 lifecycle listeners
chrome.alarms.onAlarm.addListener((alarm) => {
  bridgeClient.handleAlarm(alarm);
});

chrome.runtime.onInstalled.addListener(() => {
  bridgeClient.init();
});

chrome.runtime.onStartup.addListener(() => {
  bridgeClient.init();
});

chrome.runtime.onConnect.addListener((port) => {
  if (port.name !== 'pax-popup') return;
  popupPorts.add(port);
  port.onDisconnect.addListener(() => popupPorts.delete(port));
  bridgeClient.init().then(() => {
    try {
      port.postMessage({ type: 'state', state: getFullUiState() });
    } catch {
      popupPorts.delete(port);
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
      default:
        return { error: `Unknown popup action: ${message?.action}` };
    }
  })()
    .then(sendResponse)
    .catch((err) => sendResponse({ error: err?.message || String(err) }));
  return true;
});

// Initialize immediately on service worker startup
bridgeClient.init();
