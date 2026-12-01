function serializeTab(tab) {
  if (!tab) return null;
  return {
    id: tab.id,
    windowId: tab.windowId,
    index: tab.index,
    active: tab.active,
    pinned: tab.pinned,
    status: tab.status,
    url: tab.url,
    title: tab.title,
  };
}

export class EventForwarder {
  constructor({ bridgeClient, cdpManager }) {
    this.bridgeClient = bridgeClient;
    this.cdpManager = cdpManager;
    this.enabled = true;
    this.subscriptions = ['tabs.*', 'windows.*', 'navigation.*', 'cdp.*'];

    this._registerListeners();
  }

  configure({ enabled, subscriptions } = {}) {
    if (enabled !== undefined) {
      this.enabled = Boolean(enabled);
    }
    if (Array.isArray(subscriptions)) {
      this.subscriptions = subscriptions.map(String);
    }
    return {
      enabled: this.enabled,
      subscriptions: [...this.subscriptions],
    };
  }

  _matches(eventName) {
    if (!this.enabled) return false;
    if (this.subscriptions.includes('*')) return true;
    return this.subscriptions.some((pattern) => {
      if (pattern.endsWith('*')) {
        return eventName.startsWith(pattern.slice(0, -1));
      }
      return eventName === pattern;
    });
  }

  _emit(eventName, data) {
    if (!this._matches(eventName)) return;
    this.bridgeClient.sendEvent(eventName, data);
  }

  _registerListeners() {
    chrome.tabs.onCreated.addListener((tab) => {
      this._emit('tabs.created', { tab: serializeTab(tab) });
    });

    chrome.tabs.onUpdated.addListener((tabId, changeInfo, tab) => {
      // Emit meaningful updates (status/url/title) to avoid excessive noise
      if (changeInfo.status || changeInfo.url || changeInfo.title) {
        this._emit('tabs.updated', {
          tabId,
          changeInfo,
          tab: serializeTab(tab),
        });
      }
    });

    chrome.tabs.onRemoved.addListener((tabId, removeInfo) => {
      this._emit('tabs.removed', { tabId, removeInfo });
    });

    chrome.tabs.onActivated.addListener((activeInfo) => {
      this._emit('tabs.activated', activeInfo);
    });

    chrome.windows.onCreated.addListener((win) => {
      this._emit('windows.created', {
        id: win.id,
        type: win.type,
        focused: win.focused,
        incognito: win.incognito,
      });
    });

    chrome.windows.onRemoved.addListener((windowId) => {
      this._emit('windows.removed', { windowId });
    });

    chrome.windows.onFocusChanged.addListener((windowId) => {
      this._emit('windows.focusChanged', { windowId });
    });

    if (chrome.webNavigation) {
      chrome.webNavigation.onCommitted.addListener((details) => {
        if (details.frameId === 0) {
          this._emit('navigation.committed', {
            tabId: details.tabId,
            url: details.url,
            transitionType: details.transitionType,
          });
        }
      });

      chrome.webNavigation.onCompleted.addListener((details) => {
        if (details.frameId === 0) {
          this._emit('navigation.completed', {
            tabId: details.tabId,
            url: details.url,
          });
        }
      });
    }

    this.cdpManager.onEvent(({ tabId, method, params }) => {
      this._emit('cdp.event', { tabId, method, params });
    });

    this.cdpManager.onDetach(({ tabId, reason }) => {
      this._emit('cdp.detached', { tabId, reason });
    });
  }
}
