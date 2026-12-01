const els = {
  statusDot: document.getElementById('statusDot'),
  statusBadge: document.getElementById('statusBadge'),
  clientId: document.getElementById('clientId'),
  errorBanner: document.getElementById('errorBanner'),
  bridgeUrl: document.getElementById('bridgeUrl'),
  token: document.getElementById('token'),
  autoConnect: document.getElementById('autoConnect'),
  streamEvents: document.getElementById('streamEvents'),
  saveBtn: document.getElementById('saveBtn'),
  toggleBtn: document.getElementById('toggleBtn'),
  detachAllBtn: document.getElementById('detachAllBtn'),
  attachedList: document.getElementById('attachedList'),
  logList: document.getElementById('logList'),
  metaStats: document.getElementById('metaStats'),
};

let currentState = null;
let formDirty = false;

for (const input of [els.bridgeUrl, els.token, els.autoConnect, els.streamEvents]) {
  input.addEventListener('input', () => {
    formDirty = true;
  });
}

function sendAction(action, payload = {}) {
  return chrome.runtime.sendMessage({ action, ...payload });
}

function formatTime(ts) {
  const d = new Date(ts);
  return d.toTimeString().slice(0, 8);
}

function render(state) {
  if (!state) return;
  currentState = state;

  const status = state.status || 'disconnected';
  els.statusDot.className = `dot dot-${status}`;
  els.statusBadge.className = `badge badge-${status}`;
  els.statusBadge.textContent =
    status === 'connecting' && state.reconnectAttempt > 0
      ? `Retrying (#${state.reconnectAttempt})`
      : status;

  els.clientId.textContent = state.settings?.clientId || 'pax-ext';
  els.metaStats.textContent = state.methodCount ? `${state.methodCount} commands` : '';

  if (state.lastError) {
    els.errorBanner.textContent = state.lastError;
    els.errorBanner.classList.remove('hidden');
  } else {
    els.errorBanner.classList.add('hidden');
  }

  if (!formDirty && state.settings) {
    els.bridgeUrl.value = state.settings.bridgeUrl || '';
    els.token.value = state.settings.token || '';
    els.autoConnect.checked = Boolean(state.settings.autoConnect);
    els.streamEvents.checked = Boolean(state.settings.streamEvents);
  }

  if (status === 'connected' || status === 'connecting') {
    els.toggleBtn.textContent = 'Disconnect';
    els.toggleBtn.className = 'btn btn-danger';
  } else {
    els.toggleBtn.textContent = 'Connect';
    els.toggleBtn.className = 'btn btn-primary';
  }

  // Attached CDP sessions
  const attached = state.attachedTabs || [];
  els.attachedList.innerHTML = '';
  if (attached.length === 0) {
    els.attachedList.classList.add('empty');
    els.attachedList.textContent = 'No active debugger attachments';
    els.detachAllBtn.classList.add('hidden');
  } else {
    els.attachedList.classList.remove('empty');
    els.detachAllBtn.classList.remove('hidden');
    for (const item of attached) {
      const row = document.createElement('div');
      row.className = 'attached-item';

      const label = document.createElement('span');
      label.textContent = `Tab #${item.tabId} (CDP ${item.protocolVersion})`;

      const btn = document.createElement('button');
      btn.className = 'btn-link';
      btn.textContent = 'Detach';
      btn.addEventListener('click', async () => {
        const next = await sendAction('detachTab', { tabId: item.tabId });
        render(next);
      });

      row.append(label, btn);
      els.attachedList.appendChild(row);
    }
  }

  // Activity log
  const logs = state.logs || [];
  els.logList.innerHTML = '';
  if (logs.length === 0) {
    const empty = document.createElement('div');
    empty.className = 'muted';
    empty.textContent = 'Waiting for activity...';
    els.logList.appendChild(empty);
  } else {
    for (const entry of logs) {
      const row = document.createElement('div');
      row.className = 'log-entry';

      const time = document.createElement('span');
      time.className = 'log-time';
      time.textContent = formatTime(entry.ts);

      const msg = document.createElement('span');
      msg.className = `log-level-${entry.level || 'info'}`;
      msg.textContent = entry.message;

      row.append(time, msg);
      els.logList.appendChild(row);
    }
  }
}

els.saveBtn.addEventListener('click', async () => {
  formDirty = false;
  const next = await sendAction('updateSettings', {
    settings: {
      bridgeUrl: els.bridgeUrl.value.trim(),
      token: els.token.value,
      autoConnect: els.autoConnect.checked,
      streamEvents: els.streamEvents.checked,
    },
  });
  render(next);
});

els.toggleBtn.addEventListener('click', async () => {
  if (formDirty) {
    formDirty = false;
    await sendAction('updateSettings', {
      settings: {
        bridgeUrl: els.bridgeUrl.value.trim(),
        token: els.token.value,
        autoConnect: els.autoConnect.checked,
        streamEvents: els.streamEvents.checked,
      },
    });
  }
  const action =
    currentState?.status === 'connected' || currentState?.status === 'connecting'
      ? 'disconnect'
      : 'connect';
  const next = await sendAction(action);
  render(next);
});

els.detachAllBtn.addEventListener('click', async () => {
  const next = await sendAction('detachAll');
  render(next);
});

// Connect a live port to receive pushed state updates while popup is open
const port = chrome.runtime.connect({ name: 'pax-popup' });
port.onMessage.addListener((msg) => {
  if (msg?.type === 'state') {
    render(msg.state);
  }
});

sendAction('getState').then(render);
