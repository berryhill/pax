import {
  deriveBridgeHttpUrl,
  syncChatGptThread,
  syncContextTurns,
} from './lib/mcp-client.js';
import {
  isChatGptConversationUrl,
  normalizeExtractedChatGptThread,
} from '../lib/chatgpt-extractor.js';
import {
  MAX_PICKED_ELEMENTS,
  formatPickedElementLiveNotice,
} from '../lib/element-picker.js';
import {
  BRIDGE_SETTINGS_STORAGE_KEY,
  CHAT_SETTINGS_STORAGE_KEY,
  DEVICE_IDENTITY_STORAGE_KEY,
  PAIRED_BRIDGES_STORAGE_KEY,
  buildCredentialBackup,
  detectChangedCredentialKeysFromSync,
  getCredentialSyncSummary,
  hasMeaningfulDeviceIdentity,
  hasMeaningfulPairedBridges,
  readCredentialKey,
  readSyncValue,
  restoreCredentialBackup,
  setCredentialSyncEnabled,
  writeCredentialKey,
} from '../lib/credential-storage.js';
import {
  BridgeRegistry,
  LOCAL_PRIMARY_ID,
  isInsecureRemoteUrl,
  normalizeBridgeHttpUrl,
  probeBridgeHealth,
} from './lib/bridge-registry.js';
import {
  MultiBridgeMcpManager,
  buildMcpDisconnectedPromptNote,
  getMcpBannerInfo,
} from './lib/multi-bridge-mcp.js';
import {
  completeBridgePairing,
  createPaxRequestSigner,
  getOrCreateDeviceIdentity,
  syncDeviceIdentity,
} from './lib/pax-auth.js';
import { ConversationStore } from './lib/conversation-store.js';
import { renderMarkdownSafe } from './lib/markdown.js';
import {
  DEFAULT_TEXT_MODEL,
  TEXT_MODEL_PRESETS,
  fetchAvailableTextModels,
  formatActiveTabContextPrompt,
  formatSelectedElementsContextPrompt,
  runTurnBasedChat,
} from './lib/gemini-text-client.js';
import {
  LOCAL_BROWSER_TOOL_NAMES,
  buildEffectiveGeminiTools,
  executeLocalBrowserTool,
} from './lib/local-browser-tools.js';
import {
  DEFAULT_LIVE_MODEL,
  DEFAULT_LIVE_VOICE,
  LIVE_MODEL_PRESETS,
  GeminiLiveClient,
} from './lib/gemini-live-client.js';
import { MicCapture, PcmPlaybackQueue } from './audio/audio-io.js';

const TEXT_MODELS_CACHE_KEY = 'paxAvailableTextModels';
const CHAT_SETTINGS_VERSION = 3;
const LEGACY_DEFAULT_TEXT_MODEL = 'gemini-2.5-flash';
const LEGACY_DEFAULT_LIVE_MODEL = 'gemini-3.1-flash-live-preview';

const TEXT_SYSTEM_PROMPT = [
  'You are Pax, a concise, capable personal AI assistant running inside the user\'s Chrome Side Panel with full parity to Pax on Android.',
  'You have direct browser control (`browser_status`, `browser_inspect`, `browser_command`), Piton CAD modeling tools (`piton_inspect`, `piton_create_part`, `piton_preview`, `piton_commit`, `piton_cancel`, `piton_camera`), plus Pax Fleet Bridge MCP tools (fleet agents `dispatch_task`/`check_status`/`list_agents`, live rooms `room_manage`/`room_send`, web & Reddit search, skills, and shared memory `remember_fact`/`recall_memory`).',
  'Conversation boundaries:',
  '- This Chrome Side Panel is a separate active conversation from phone calls, though you are the same Pax agent with shared facts and fleet state.',
  '- Never mix unrelated phone conversation topics into this chat unless asked; when asked about prior phone calls or another device, call `recall_memory(source="phone")` or `recall_memory(query="...")`.',
  'Browser control rules:',
  '- ALWAYS use `browser_command` directly when asked to open tabs (`method="tabs.create"`, `params=\'{"url":"https://...","active":true}\'`), navigate (`tabs.navigate`), list/focus/close tabs, click (`dom.click`), type (`dom.type`), call page methods (`page.call`), evaluate JS (`page.eval`), or take screenshots (`tabs.screenshot`).',
  '- Use `browser_inspect` to read the active tab text and interactive selectors.',
  '- Never claim you lack browser control tools — you ALWAYS have them in this extension.',
  'Piton CAD modeling rules:',
  '- When asked to build, modify, inspect, or photograph a 3D CAD Part in Piton, ALWAYS use the dedicated `piton_*` tools (which run via zero-banner `window.pitonBridge`) instead of DOM scraping or `page.eval`.',
  '- Call `piton_inspect()` first when modifying an existing Part so you know exact feature IDs, current bodyId, hole anchors, and cap/side face supports.',
  '- On direct modeling requests, run `piton_preview` (or `piton_create_part` with `action`), verify the returned bounding box, volume, and 3D viewport screenshot, and immediately call `piton_commit(proposal_key)` in the same turn without asking for extra confirmation.',
  '- Stop at uncommitted preview ONLY if the user explicitly asked to preview first, or if geometry validation / visuals look wrong (in which case self-correct or call `piton_cancel`).',
  '- If `piton_preview` fails with `active_manual_draft`, tell the user to finish or cancel their open sketch first; never overwrite their manual draft.',
  'Fleet rules:',
  '- For multi-step coding, research, or command execution, call `dispatch_task(agent, prompt)` directly to the requested agent.',
  '- When Selected Page Components are attached (picked by the user), treat them as read-only reference context for code, content, or both — do not mutate the live page unless explicitly asked. Always embed the relevant URL, framework component/source clues, selector, trimmed HTML, and text content directly inside `dispatch_task` prompts so dispatched agents receive complete context.',
  '- Keep responses crisp, direct, and cleanly formatted in markdown.',
].join('\n');

const VOICE_SYSTEM_PROMPT = [
  'You are Pax, a concise, natural voice agent running inside the user\'s Chrome Side Panel with full parity to Pax on Android — including direct browser control (`browser_command`, `browser_inspect`, `browser_status`), Piton CAD modeling (`piton_inspect`, `piton_create_part`, `piton_preview`, `piton_commit`, `piton_cancel`, `piton_camera`), local MCP tools, memory, and multi-agent fleet capabilities (`dispatch_task`, `check_status`, live rooms).',
  'Speaking & tool rules:',
  '- Keep every response crisp, direct, and conversational — designed to be spoken aloud. Never read markdown, code fences, brackets, or raw URLs aloud unless asked.',
  '- This Chrome Side Panel is a separate active conversation from phone calls, though you are the same Pax agent; call `recall_memory(source="phone")` whenever asked about prior phone calls.',
  '- Use `browser_command` immediately when asked to open tabs, navigate, click, type, or inspect pages — never say you lack browser tools.',
  '- For Piton 3D CAD requests, use `piton_*` tools directly: inspect if editing an existing Part, preview and visually verify the 3D render, and commit immediately on direct requests unless the user asked to preview first.',
  '- For multi-step coding, research, or command execution, call `dispatch_task(agent, prompt)` directly to the requested agent, confirm briefly, and wait for the automatic fleet update.',
  '- When Selected Page Components are attached (picked by the user), treat them as read-only reference context for code, content, or both — do not mutate the live page unless explicitly asked, and forward their URL, component/source clues, selector, HTML, and text content directly inside `dispatch_task` prompts.',
  '- When a [Fleet update ...] message arrives, summarize it naturally in one or two brief spoken sentences.',
].join('\n');

const els = {
  headerOrb: document.getElementById('headerOrb'),
  mcpDot: document.getElementById('mcpDot'),
  mcpPillLabel: document.getElementById('mcpPillLabel'),
  wsDot: document.getElementById('wsDot'),
  mcpPill: document.getElementById('mcpPill'),
  wsPill: document.getElementById('wsPill'),

  tabChatBtn: document.getElementById('tabChatBtn'),
  tabSettingsBtn: document.getElementById('tabSettingsBtn'),
  clearChatBtn: document.getElementById('clearChatBtn'),
  chatTab: document.getElementById('chatTab'),
  settingsTab: document.getElementById('settingsTab'),

  chatBanner: document.getElementById('chatBanner'),
  timeline: document.getElementById('timeline'),
  voiceStrip: document.getElementById('voiceStrip'),
  voiceOrb: document.getElementById('voiceOrb'),
  voiceStateLabel: document.getElementById('voiceStateLabel'),
  voiceModelLabel: document.getElementById('voiceModelLabel'),
  muteVoiceBtn: document.getElementById('muteVoiceBtn'),
  endVoiceBtn: document.getElementById('endVoiceBtn'),

  includeTabBtn: document.getElementById('includeTabBtn'),
  activeTabLabel: document.getElementById('activeTabLabel'),
  pickElementBtn: document.getElementById('pickElementBtn'),
  pickElementLabel: document.getElementById('pickElementLabel'),
  pickedElementsBar: document.getElementById('pickedElementsBar'),
  pickedElementsList: document.getElementById('pickedElementsList'),
  clearPickedElementsBtn: document.getElementById('clearPickedElementsBtn'),
  pickedElementPreview: document.getElementById('pickedElementPreview'),
  syncChatGptBtn: document.getElementById('syncChatGptBtn'),
  syncChatGptLabel: document.getElementById('syncChatGptLabel'),
  chatInput: document.getElementById('chatInput'),
  voiceBtn: document.getElementById('voiceBtn'),
  stopGenBtn: document.getElementById('stopGenBtn'),
  sendBtn: document.getElementById('sendBtn'),

  // Chat & voice settings
  geminiApiKey: document.getElementById('geminiApiKey'),
  textModelSelect: document.getElementById('textModelSelect'),
  textModelCustom: document.getElementById('textModelCustom'),
  customTextModelWrap: document.getElementById('customTextModelWrap'),
  refreshTextModelsBtn: document.getElementById('refreshTextModelsBtn'),
  textModelsHint: document.getElementById('textModelsHint'),
  liveModelSelect: document.getElementById('liveModelSelect'),
  liveModelCustom: document.getElementById('liveModelCustom'),
  customLiveModelWrap: document.getElementById('customLiveModelWrap'),
  voiceName: document.getElementById('voiceName'),
  memorySync: document.getElementById('memorySync'),
  saveChatSettingsBtn: document.getElementById('saveChatSettingsBtn'),
  chatSettingsSaved: document.getElementById('chatSettingsSaved'),

  // Paired bridges (multi-bridge MCP registry)
  pairedBridgesSummary: document.getElementById('pairedBridgesSummary'),
  pairedBridgesList: document.getElementById('pairedBridgesList'),
  toggleAddBridgeBtn: document.getElementById('toggleAddBridgeBtn'),
  addBridgePanel: document.getElementById('addBridgePanel'),
  addBridgeTitle: document.getElementById('addBridgeTitle'),
  cancelAddBridgeBtn: document.getElementById('cancelAddBridgeBtn'),
  addBridgeModeTabs: document.getElementById('addBridgeModeTabs'),
  modePairBtn: document.getElementById('modePairBtn'),
  modeManualBtn: document.getElementById('modeManualBtn'),
  pairBridgeForm: document.getElementById('pairBridgeForm'),
  pairPayloadInput: document.getElementById('pairPayloadInput'),
  deviceIdentityHint: document.getElementById('deviceIdentityHint'),
  pairFormStatus: document.getElementById('pairFormStatus'),
  completePairBtn: document.getElementById('completePairBtn'),
  manualBridgeForm: document.getElementById('manualBridgeForm'),
  editBridgeId: document.getElementById('editBridgeId'),
  manualBridgeName: document.getElementById('manualBridgeName'),
  manualBridgeUrl: document.getElementById('manualBridgeUrl'),
  manualBridgeUrlWarn: document.getElementById('manualBridgeUrlWarn'),
  manualBridgeTokenWrap: document.getElementById('manualBridgeTokenWrap'),
  manualBridgeToken: document.getElementById('manualBridgeToken'),
  manualFormStatus: document.getElementById('manualFormStatus'),
  testSaveBridgeBtn: document.getElementById('testSaveBridgeBtn'),

  // Local browser automation bridge settings (full popup parity)
  bridgeStatusDot: document.getElementById('bridgeStatusDot'),
  bridgeStatusBadge: document.getElementById('bridgeStatusBadge'),
  bridgeSettingsSaved: document.getElementById('bridgeSettingsSaved'),
  clientId: document.getElementById('clientId'),
  bridgeErrorBanner: document.getElementById('bridgeErrorBanner'),
  bridgeUrl: document.getElementById('bridgeUrl'),
  bridgeHttpUrl: document.getElementById('bridgeHttpUrl'),
  derivedHttpPreview: document.getElementById('derivedHttpPreview'),
  token: document.getElementById('token'),
  autoConnect: document.getElementById('autoConnect'),
  streamEvents: document.getElementById('streamEvents'),
  saveBridgeBtn: document.getElementById('saveBridgeBtn'),
  toggleBridgeBtn: document.getElementById('toggleBridgeBtn'),
  reconnectBridgeBtn: document.getElementById('reconnectBridgeBtn'),
  credentialSyncEnabled: document.getElementById('credentialSyncEnabled'),
  credentialSyncBadge: document.getElementById('credentialSyncBadge'),
  credentialSyncStatus: document.getElementById('credentialSyncStatus'),
  exportBackupBtn: document.getElementById('exportBackupBtn'),
  restoreBackupBtn: document.getElementById('restoreBackupBtn'),
  restoreBackupInput: document.getElementById('restoreBackupInput'),
  backupStatusText: document.getElementById('backupStatusText'),
  mcpStatusText: document.getElementById('mcpStatusText'),
  reconnectMcpBtn: document.getElementById('reconnectMcpBtn'),
  detachAllBtn: document.getElementById('detachAllBtn'),
  attachedList: document.getElementById('attachedList'),
  metaStats: document.getElementById('metaStats'),
  logList: document.getElementById('logList'),
};

let bridgeState = null;
let bridgeFormDirty = false;
let lastSyncedBgBridgeSettings = null;
let deviceIdentity = null;
let lastMcpAggregateState = null;
let wasMcpConnected = false;
let activeTabMeta = null;
let includeActiveTab = false;
let isPickingElement = false;
let pickedElements = [];
let previewPickedElementId = null;
let isGeneratingText = false;
let textAbortController = null;
let pendingVoiceAfterMicGrant = false;
let isVoiceMuted = false;
let isVoiceSpeaking = false;

let chatSettingsDirty = false;
let chatSettingsAutoSaveTimer = null;
let availableTextModels = TEXT_MODEL_PRESETS.map((id) => ({ id, displayName: id }));
let lastModelsFetchKey = '';

let chatSettings = {
  settingsVersion: CHAT_SETTINGS_VERSION,
  geminiApiKey: '',
  textModel: DEFAULT_TEXT_MODEL,
  liveModel: DEFAULT_LIVE_MODEL,
  voiceName: DEFAULT_LIVE_VOICE,
  memorySync: true,
};

function sendBgAction(action, payload = {}) {
  return chrome.runtime.sendMessage({ action, ...payload });
}

function formatTime(ts) {
  const d = new Date(ts);
  return d.toTimeString().slice(0, 8);
}

function formatShortTabLabel(tab) {
  if (!tab) return 'No active tab';
  let host = '';
  try {
    host = new URL(tab.url || '').hostname;
  } catch {
    host = '';
  }
  const title = (tab.title || '').trim();
  if (host && title) return `${host} — ${title}`;
  return title || host || tab.url || `Tab #${tab.id}`;
}

function getEffectiveBridgeHttpUrl() {
  const wsUrl = bridgeState?.settings?.bridgeUrl || els.bridgeUrl.value.trim();
  const override = bridgeState?.settings?.httpUrl || els.bridgeHttpUrl.value.trim();
  return deriveBridgeHttpUrl(wsUrl, override);
}

function getEffectiveBridgeToken() {
  return bridgeState?.settings?.token ?? els.token.value ?? '';
}

function showBanner(text, { level = 'warn', actionLabel = '', onAction = null } = {}) {
  els.chatBanner.textContent = '';
  if (!text) {
    els.chatBanner.classList.add('hidden');
    return;
  }
  els.chatBanner.className = `banner banner-${level}`;
  const span = document.createElement('span');
  span.textContent = text;
  els.chatBanner.appendChild(span);

  if (actionLabel && typeof onAction === 'function') {
    const btn = document.createElement('button');
    btn.type = 'button';
    btn.className = 'btn-link';
    btn.textContent = actionLabel;
    btn.addEventListener('click', onAction);
    els.chatBanner.appendChild(btn);
  }
}

function switchTab(name) {
  const isChat = name === 'chat';
  if (isChat && chatSettingsDirty) {
    saveChatSettings({ showIndicator: false });
  }
  if (isChat && bridgeFormDirty) {
    saveBridgeFormSettings({ showIndicator: false });
  }
  els.tabChatBtn.classList.toggle('active', isChat);
  els.tabSettingsBtn.classList.toggle('active', !isChat);
  els.chatTab.classList.toggle('active', isChat);
  els.settingsTab.classList.toggle('active', !isChat);
  els.clearChatBtn.classList.toggle('hidden', !isChat);
}

// ---------------------------------------------------------------------------
// Unified Conversation Store + Timeline Rendering
// ---------------------------------------------------------------------------
const store = new ConversationStore({
  onChange: () => renderTimeline(),
});

function renderTimeline() {
  const messages = store.getMessages();
  const nearBottom =
    els.timeline.scrollHeight - els.timeline.scrollTop - els.timeline.clientHeight < 64;

  els.timeline.textContent = '';

  if (messages.length === 0) {
    const empty = document.createElement('div');
    empty.className = 'empty-state';
    const h2 = document.createElement('h2');
    h2.textContent = 'Pax Side Panel';
    const p = document.createElement('p');
    p.textContent =
      'Chat in text with MCP tools or tap Mic for pure Gemini Live voice. Your thread persists seamlessly across tabs and voice handoffs.';
    empty.append(h2, p);
    els.timeline.appendChild(empty);
    return;
  }

  for (const msg of messages) {
    if (msg.role === 'tool') {
      const details = document.createElement('details');
      details.className = 'tool-chip';

      const summary = document.createElement('summary');
      const nameSpan = document.createElement('span');
      nameSpan.className = 'tool-chip-name';
      nameSpan.textContent = msg.toolName || 'tool';

      const statusSpan = document.createElement('span');
      const status = msg.status || (msg.isError ? 'error' : 'done');
      statusSpan.className = `tool-chip-status tool-status-${status}`;
      statusSpan.textContent = status;

      summary.append(nameSpan, statusSpan);
      details.appendChild(summary);

      const body = document.createElement('div');
      body.className = 'tool-chip-body';

      if (msg.toolArgs !== undefined) {
        const argsLabel = document.createElement('div');
        argsLabel.className = 'muted';
        argsLabel.textContent = 'Arguments';
        const argsPre = document.createElement('pre');
        argsPre.textContent = JSON.stringify(msg.toolArgs, null, 2);
        body.append(argsLabel, argsPre);
      }

      if (msg.toolResult !== undefined) {
        const resLabel = document.createElement('div');
        resLabel.className = 'muted';
        resLabel.textContent = msg.isError ? 'Error' : 'Result';
        const resPre = document.createElement('pre');
        const raw =
          typeof msg.toolResult === 'string'
            ? msg.toolResult
            : JSON.stringify(msg.toolResult, null, 2);
        resPre.textContent = raw.length > 2400 ? `${raw.slice(0, 2400)}\n... (truncated)` : raw;
        body.append(resLabel, resPre);
      }

      details.appendChild(body);
      els.timeline.appendChild(details);
      continue;
    }

    if (msg.role === 'fleet_update') {
      const card = document.createElement('div');
      card.className = 'fleet-card';

      const header = document.createElement('div');
      header.className = 'fleet-card-header';
      const title = document.createElement('span');
      const bridgePrefix = msg.meta?.bridgeName ? `${msg.meta.bridgeName} • ` : '';
      const agent = msg.meta?.agent || 'fleet';
      const handle = msg.meta?.handle ? ` ${msg.meta.handle}` : '';
      title.textContent = `Fleet Update • ${bridgePrefix}${agent}${handle}`;

      const badge = document.createElement('span');
      badge.textContent = msg.meta?.status || 'update';
      header.append(title, badge);

      const body = document.createElement('div');
      body.className = 'fleet-card-body';
      body.innerHTML = renderMarkdownSafe(msg.text);

      card.append(header, body);
      els.timeline.appendChild(card);
      continue;
    }

    if (msg.role === 'system') {
      const notice = document.createElement('div');
      notice.className = msg.isError ? 'system-error' : 'system-notice';
      notice.textContent = msg.text;
      els.timeline.appendChild(notice);
      continue;
    }

    const row = document.createElement('div');
    row.className = `msg-row msg-row-${msg.role === 'user' ? 'user' : 'assistant'}`;

    const meta = document.createElement('div');
    meta.className = 'msg-meta';
    const speaker = document.createElement('span');
    speaker.textContent = msg.role === 'user' ? 'You' : 'Pax';
    meta.appendChild(speaker);

    if (msg.mode === 'voice') {
      const tag = document.createElement('span');
      tag.className = 'mode-tag';
      tag.textContent = 'Voice';
      meta.appendChild(tag);
    }

    const timeSpan = document.createElement('span');
    timeSpan.textContent = formatTime(msg.ts);
    meta.appendChild(timeSpan);

    const bubble = document.createElement('div');
    bubble.className = `bubble bubble-${msg.role === 'user' ? 'user' : 'assistant'}`;
    bubble.innerHTML = renderMarkdownSafe(msg.text);

    row.append(meta, bubble);
    els.timeline.appendChild(row);
  }

  if (isGeneratingText) {
    const thinkingRow = document.createElement('div');
    thinkingRow.className = 'msg-row msg-row-assistant';

    const meta = document.createElement('div');
    meta.className = 'msg-meta';
    const label = document.createElement('span');
    label.textContent = `Pax • ${chatSettings.textModel || DEFAULT_TEXT_MODEL}`;
    meta.appendChild(label);

    const bubble = document.createElement('div');
    bubble.className = 'bubble bubble-assistant bubble-thinking';
    bubble.textContent = 'Thinking...';

    thinkingRow.append(meta, bubble);
    els.timeline.appendChild(thinkingRow);
  }

  if (nearBottom) {
    els.timeline.scrollTop = els.timeline.scrollHeight;
  }
}

async function ensureDeviceIdentity() {
  if (!deviceIdentity) {
    deviceIdentity = await getOrCreateDeviceIdentity();
    if (els.deviceIdentityHint) {
      els.deviceIdentityHint.textContent = `Extension Device ID: ${deviceIdentity.deviceId}`;
    }
  }
  return deviceIdentity;
}

function getAuthSignerForBridge(bridge) {
  if (!bridge || bridge.authMode !== 'ed25519' || !deviceIdentity) return null;
  return createPaxRequestSigner(deviceIdentity);
}

function syncChatStatusBanner() {
  if (!chatSettings.geminiApiKey.trim()) {
    showBanner('Add your Gemini API key in Bridge / Settings to start chatting or using voice.', {
      level: 'warn',
      actionLabel: 'Configure',
      onAction: () => switchTab('settings'),
    });
    return;
  }

  const mcpBanner = getMcpBannerInfo(lastMcpAggregateState);
  if (mcpBanner) {
    showBanner(mcpBanner.text, {
      level: mcpBanner.level,
      actionLabel: mcpBanner.actionLabel,
      onAction: () => switchTab('settings'),
    });
    return;
  }

  showBanner('');
}

async function flushTurnsToBridgeMemory(explicitTurns = null) {
  if (!chatSettings.memorySync) return;
  const turns = explicitTurns || store.getUnsyncedTurns();
  if (!turns || turns.length === 0) return;

  const primary = bridgeRegistry.getPrimaryMemoryBridge();
  let targetBridge = primary;
  if (targetBridge && !mcpClient.isBridgeConnected(targetBridge.id)) {
    const connectedFallback = bridgeRegistry
      .getEnabledBridges()
      .find((b) => mcpClient.isBridgeConnected(b.id));
    if (connectedFallback) {
      targetBridge = connectedFallback;
    } else if (lastMcpAggregateState?.hasAuthError) {
      // Avoid fruitless 401 spam while unauthorized; keep turns unsynced until auth succeeds
      return;
    }
  }

  const httpUrl = targetBridge?.httpUrl || getEffectiveBridgeHttpUrl();
  if (!httpUrl) return;

  const authSigner =
    targetBridge?.authMode === 'ed25519'
      ? createPaxRequestSigner(await ensureDeviceIdentity())
      : null;

  const activeBridgeSessionId = targetBridge
    ? mcpClient.getBridgeSessionId(targetBridge.id)
    : null;

  const res = await syncContextTurns({
    httpUrl,
    token: targetBridge
      ? targetBridge.authMode === 'bearer'
        ? targetBridge.token
        : ''
      : getEffectiveBridgeToken(),
    authSigner,
    sessionId: activeBridgeSessionId || store.sessionId,
    source: 'chrome',
    turns,
    enabled: chatSettings.memorySync,
  });

  if (res.ok) {
    store.markTurnsSynced(turns.map((t) => t.id));
    await store.save();
  }
}

// ---------------------------------------------------------------------------
// Multi-Bridge Registry & MCP Aggregator
// ---------------------------------------------------------------------------
const bridgeRegistry = new BridgeRegistry({
  onChange: () => renderPairedBridgesList(),
});

const mcpClient = new MultiBridgeMcpManager({
  authSignerProvider: (bridge) => getAuthSignerForBridge(bridge),
  onStateChange: (aggState) => {
    const nowConnected = aggState.connectedCount > 0;
    const becameConnected = !wasMcpConnected && nowConnected;
    wasMcpConnected = nowConnected;
    lastMcpAggregateState = aggState;
    renderMcpStatus(aggState);
    renderPairedBridgesList();
    syncChatStatusBanner();
    if (becameConnected) {
      flushTurnsToBridgeMemory().catch(() => {});
    }
  },
  onBridgeMetadata: (id, meta) => {
    bridgeRegistry.updateDiscoveredMetadata(id, meta);
  },
  onFleetUpdate: (update) => {
    store.addMessage({
      role: 'fleet_update',
      mode: 'system',
      text: update.summary,
      meta: {
        agent: update.agent,
        handle: update.handle,
        status: update.status,
        jobId: update.jobId,
        bridgeId: update.bridgeId || null,
        bridgeName: update.bridgeName || null,
        links: update.links,
      },
    });
    store.save();

    if (liveClient.isActive) {
      liveClient.sendText(update.voiceText);
    }
  },
});

function renderMcpStatus(aggState) {
  const state = aggState || mcpClient.getAggregateState();
  const { status, connectedCount, totalEnabled, toolCount, bridges } = state;

  const dotClass =
    status === 'connected'
      ? 'dot-connected'
      : status === 'partial'
      ? 'dot-partial'
      : status === 'connecting'
      ? 'dot-connecting'
      : status === 'error'
      ? 'dot-error'
      : 'dot-disconnected';
  els.mcpDot.className = `dot ${dotClass}`;

  if (totalEnabled > 1) {
    els.mcpPillLabel.textContent = `MCP ${connectedCount}/${totalEnabled}`;
  } else if (connectedCount === 1 && toolCount > 0) {
    els.mcpPillLabel.textContent = `MCP ${toolCount}`;
  } else {
    els.mcpPillLabel.textContent = 'MCP';
  }

  const tooltipLines = bridges.map(
    (b) =>
      `${b.name}: ${b.status}${b.status === 'connected' ? ` (${b.toolCount} tools)` : ''}${
        b.lastError ? ` — ${b.lastError}` : ''
      }`
  );
  els.mcpPill.title =
    tooltipLines.length > 0
      ? `MCP Fleet (${connectedCount}/${totalEnabled} connected, ${toolCount} tools)\n${tooltipLines.join('\n')}`
      : 'MCP Fleet: no bridges configured';

  els.pairedBridgesSummary.textContent = `${connectedCount}/${totalEnabled} connected`;

  if (totalEnabled === 0) {
    els.mcpStatusText.textContent = 'MCP SSE: no bridges configured';
  } else if (status === 'connected') {
    els.mcpStatusText.textContent = `MCP Fleet: ${connectedCount}/${totalEnabled} connected • ${toolCount} tools`;
  } else if (status === 'partial') {
    els.mcpStatusText.textContent = `MCP Fleet: ${connectedCount}/${totalEnabled} connected (partial outage) • ${toolCount} tools`;
  } else if (status === 'connecting') {
    els.mcpStatusText.textContent = `MCP Fleet: connecting (${connectedCount}/${totalEnabled})...`;
  } else {
    const firstErr = bridges.find((b) => b.lastError)?.lastError;
    els.mcpStatusText.textContent = firstErr
      ? `MCP Fleet: offline (${firstErr})`
      : 'MCP Fleet: offline';
  }
}

function renderPairedBridgesList() {
  const bridges = bridgeRegistry.getBridges();
  const stateById = new Map();
  for (const b of lastMcpAggregateState?.bridges || []) {
    stateById.set(b.id, b);
  }

  els.pairedBridgesList.textContent = '';
  if (bridges.length === 0) {
    const empty = document.createElement('div');
    empty.className = 'muted';
    empty.textContent = 'No paired bridges yet. Add a remote bridge or configure the local bridge below.';
    els.pairedBridgesList.appendChild(empty);
    return;
  }

  for (const bridge of bridges) {
    const live = stateById.get(bridge.id);
    const liveStatus = !bridge.enabled ? 'disconnected' : live?.status || 'disconnected';

    const row = document.createElement('div');
    row.className = `bridge-row${bridge.enabled ? '' : ' bridge-disabled'}`;

    const top = document.createElement('div');
    top.className = 'bridge-row-top';

    const ident = document.createElement('div');
    ident.className = 'bridge-row-ident';

    const dot = document.createElement('span');
    dot.className = `dot dot-${liveStatus}`;
    dot.title = live?.lastError ? `${liveStatus}: ${live.lastError}` : liveStatus;

    const nameEl = document.createElement('span');
    nameEl.className = 'bridge-row-name';
    nameEl.textContent = bridge.name || bridge.lastSeenBridgeName || bridge.bridgeId;

    ident.append(dot, nameEl);

    const badges = document.createElement('div');
    badges.className = 'bridge-row-badges';

    const authPill = document.createElement('span');
    authPill.className = `bridge-pill${bridge.authMode === 'ed25519' ? ' bridge-pill-ed25519' : ''}`;
    authPill.textContent = bridge.authMode === 'ed25519' ? 'Ed25519' : 'Bearer';
    badges.appendChild(authPill);

    if (bridge.isPrimaryMemory) {
      const memPill = document.createElement('span');
      memPill.className = 'bridge-pill bridge-pill-memory';
      memPill.title = 'Primary bridge for shared memory turn sync';
      memPill.textContent = 'Memory';
      badges.appendChild(memPill);
    }

    if (live?.status === 'connected') {
      const toolsPill = document.createElement('span');
      toolsPill.className = 'bridge-pill';
      toolsPill.textContent = `${live.toolCount} tools`;
      badges.appendChild(toolsPill);
    }

    top.append(ident, badges);

    const urlEl = document.createElement('div');
    urlEl.className = 'bridge-row-url';
    urlEl.textContent = bridge.httpUrl;

    row.append(top, urlEl);

    if (bridge.enabled && live?.lastError && live.status !== 'connected') {
      const errEl = document.createElement('div');
      errEl.className = 'bridge-row-error';
      errEl.textContent = live.lastError;
      row.appendChild(errEl);
    }

    const actions = document.createElement('div');
    actions.className = 'bridge-row-actions';

    const toggleLabel = document.createElement('label');
    toggleLabel.className = 'checkbox';
    const toggleInput = document.createElement('input');
    toggleInput.type = 'checkbox';
    toggleInput.checked = Boolean(bridge.enabled);
    toggleInput.addEventListener('change', async () => {
      await bridgeRegistry.setEnabled(bridge.id, toggleInput.checked);
      await syncMcpConfigAndConnect();
    });
    const toggleText = document.createElement('span');
    toggleText.textContent = bridge.enabled ? 'Enabled' : 'Disabled';
    toggleLabel.append(toggleInput, toggleText);

    const btns = document.createElement('div');
    btns.className = 'bridge-row-buttons';

    if (bridge.enabled) {
      const reconnectBtn = document.createElement('button');
      reconnectBtn.type = 'button';
      reconnectBtn.className = 'btn-link';
      reconnectBtn.textContent = 'Reconnect';
      reconnectBtn.addEventListener('click', () => {
        mcpClient.reconnectBridge(bridge.id);
      });
      btns.appendChild(reconnectBtn);
    }

    if (bridges.length > 1 && bridge.enabled && !bridge.isPrimaryMemory) {
      const memBtn = document.createElement('button');
      memBtn.type = 'button';
      memBtn.className = 'btn-link';
      memBtn.textContent = 'Set Memory';
      memBtn.title = 'Use this bridge for shared memory turn sync';
      memBtn.addEventListener('click', async () => {
        await bridgeRegistry.setPrimaryMemory(bridge.id);
      });
      btns.appendChild(memBtn);
    }

    const editBtn = document.createElement('button');
    editBtn.type = 'button';
    editBtn.className = 'btn-link';
    editBtn.textContent = 'Edit';
    editBtn.addEventListener('click', () => openEditBridgeForm(bridge));
    btns.appendChild(editBtn);

    if (!bridge.isLocalPrimary || bridges.length > 1) {
      const removeBtn = document.createElement('button');
      removeBtn.type = 'button';
      removeBtn.className = 'btn-link btn-link-danger';
      removeBtn.textContent = 'Remove';
      removeBtn.addEventListener('click', async () => {
        await bridgeRegistry.removeBridge(bridge.id);
        await syncMcpConfigAndConnect();
      });
      btns.appendChild(removeBtn);
    }

    actions.append(toggleLabel, btns);
    row.appendChild(actions);
    els.pairedBridgesList.appendChild(row);
  }
}

async function syncMcpConfigAndConnect({ forceReconnect = false } = {}) {
  const enabled = bridgeRegistry.getEnabledBridges();
  if (enabled.some((b) => b.authMode === 'ed25519')) {
    await ensureDeviceIdentity();
  }
  const incognito = !chatSettings.memorySync;
  await mcpClient.syncBridges(enabled, { incognito, forceReconnect });
}

async function ensureMcpReady(timeoutMs = 3500) {
  if (mcpClient.isConnected) return true;
  const enabled = bridgeRegistry.getEnabledBridges();
  if (enabled.length === 0) return false;
  try {
    await Promise.race([
      syncMcpConfigAndConnect(),
      new Promise((resolve) => setTimeout(resolve, timeoutMs)),
    ]);
  } catch {
    // Non-fatal: local browser tools still remain available
  }
  return mcpClient.isConnected;
}

async function executeUnifiedToolCall({ name, args }) {
  const mcpHasTool =
    mcpClient.isConnected && mcpClient.tools.some((tool) => tool && tool.name === name);

  if (mcpHasTool) {
    try {
      const mcpRes = await mcpClient.callTool(name, args);
      if (
        mcpRes.isError &&
        LOCAL_BROWSER_TOOL_NAMES.has(name) &&
        /no browser|not connected|offline|timeout/i.test(mcpRes.text || '')
      ) {
        return await executeLocalBrowserTool(name, args, sendBgAction);
      }
      return mcpRes;
    } catch (err) {
      if (LOCAL_BROWSER_TOOL_NAMES.has(name)) {
        return await executeLocalBrowserTool(name, args, sendBgAction);
      }
      throw err;
    }
  }

  if (LOCAL_BROWSER_TOOL_NAMES.has(name)) {
    return await executeLocalBrowserTool(name, args, sendBgAction);
  }

  return await mcpClient.callTool(name, args);
}

// ---------------------------------------------------------------------------
// Active Tab Context Chip
// ---------------------------------------------------------------------------
function renderActiveTabChip() {
  els.includeTabBtn.classList.toggle('active', includeActiveTab);
  els.includeTabBtn.setAttribute('aria-pressed', String(includeActiveTab));
  els.activeTabLabel.textContent = formatShortTabLabel(activeTabMeta);
  if (els.syncChatGptBtn) {
    const onChatGpt = isChatGptConversationUrl(activeTabMeta?.url);
    els.syncChatGptBtn.classList.toggle('hidden', !onChatGpt);
  }
}

async function handleSyncChatGptClick() {
  if (!els.syncChatGptBtn || els.syncChatGptBtn.disabled) return;

  let targetBridge = bridgeRegistry.getPrimaryMemoryBridge();
  if (targetBridge && !mcpClient.isBridgeConnected(targetBridge.id)) {
    const connectedFallback = bridgeRegistry
      .getEnabledBridges()
      .find((b) => mcpClient.isBridgeConnected(b.id));
    if (connectedFallback) {
      targetBridge = connectedFallback;
    }
  }
  const httpUrl = targetBridge?.httpUrl || getEffectiveBridgeHttpUrl();
  if (!httpUrl) {
    showBanner('Pair a Pax Bridge in Settings to save ChatGPT conversations locally.', {
      level: 'warn',
      actionLabel: 'Settings',
      onAction: () => switchTab('settings'),
    });
    return;
  }

  els.syncChatGptBtn.disabled = true;
  if (els.syncChatGptLabel) els.syncChatGptLabel.textContent = 'Syncing...';
  try {
    const extractedRes = await sendBgAction('extractChatGptThread');
    if (extractedRes?.error) {
      showBanner(extractedRes.error, { level: 'warn' });
      return;
    }

    const conversation = normalizeExtractedChatGptThread(extractedRes?.extracted, {
      tabUrl: extractedRes?.tab?.url || activeTabMeta?.url || '',
      tabTitle: extractedRes?.tab?.title || activeTabMeta?.title || '',
    });

    const authSigner =
      targetBridge?.authMode === 'ed25519'
        ? createPaxRequestSigner(await ensureDeviceIdentity())
        : null;
    const token = targetBridge
      ? targetBridge.authMode === 'bearer'
        ? targetBridge.token
        : ''
      : getEffectiveBridgeToken();

    const res = await syncChatGptThread({
      httpUrl,
      token,
      authSigner,
      conversation,
    });
    if (!res.ok) {
      showBanner(`ChatGPT sync failed: ${res.error || 'Bridge error'}`, {
        level: 'error',
        actionLabel: 'Settings',
        onAction: () => switchTab('settings'),
      });
      return;
    }

    const verb = res.updated > 0 ? 'Updated' : res.skipped > 0 ? 'Already synced' : 'Synced';
    const shortTitle =
      conversation.title.length > 48
        ? `${conversation.title.slice(0, 45).trim()}...`
        : conversation.title;
    showBanner(
      `${verb} "${shortTitle}" (${conversation.turns.length} turns) to Pax archive.`,
      { level: 'info' }
    );
  } catch (err) {
    showBanner(`ChatGPT sync failed: ${err?.message || String(err)}`, {
      level: 'error',
    });
  } finally {
    els.syncChatGptBtn.disabled = false;
    if (els.syncChatGptLabel) els.syncChatGptLabel.textContent = 'Sync ChatGPT';
  }
}

if (els.syncChatGptBtn) {
  els.syncChatGptBtn.addEventListener('click', handleSyncChatGptClick);
}

els.includeTabBtn.addEventListener('click', async () => {
  includeActiveTab = !includeActiveTab;
  renderActiveTabChip();
  if (includeActiveTab && !activeTabMeta) {
    const res = await sendBgAction('getActiveTab').catch(() => null);
    if (res?.tab) {
      activeTabMeta = res.tab;
      renderActiveTabChip();
    }
  }
});

// ---------------------------------------------------------------------------
// Element Picker Toggle & Selected Component Chips
// ---------------------------------------------------------------------------
function renderPickerButton() {
  if (!els.pickElementBtn) return;
  els.pickElementBtn.classList.toggle('active', isPickingElement);
  els.pickElementBtn.setAttribute('aria-pressed', String(isPickingElement));
  if (els.pickElementLabel) {
    els.pickElementLabel.textContent = isPickingElement ? 'Picking... (Esc)' : 'Pick element';
  }
}

function renderPickedElements() {
  if (!els.pickedElementsBar || !els.pickedElementsList) return;
  els.pickedElementsList.textContent = '';

  const hasItems = pickedElements.length > 0;
  els.pickedElementsBar.classList.toggle('hidden', !hasItems);
  if (els.clearPickedElementsBtn) {
    els.clearPickedElementsBtn.classList.toggle('hidden', pickedElements.length < 2);
  }

  if (!hasItems) {
    previewPickedElementId = null;
    if (els.pickedElementPreview) {
      els.pickedElementPreview.classList.add('hidden');
      els.pickedElementPreview.textContent = '';
    }
    return;
  }

  if (previewPickedElementId && !pickedElements.some((el) => el.id === previewPickedElementId)) {
    previewPickedElementId = null;
  }

  for (const item of pickedElements) {
    const chip = document.createElement('span');
    chip.className = `picked-chip${previewPickedElementId === item.id ? ' selected' : ''}`;

    const labelBtn = document.createElement('button');
    labelBtn.type = 'button';
    labelBtn.className = 'picked-chip-btn';
    labelBtn.textContent = item.label || item.selector || item.tag || 'element';
    const tooltipParts = [item.selector];
    if (item.framework?.source?.fileName) {
      tooltipParts.push(
        `${item.framework.source.fileName}${
          item.framework.source.lineNumber ? `:${item.framework.source.lineNumber}` : ''
        }`
      );
    }
    if (item.text) tooltipParts.push(item.text.slice(0, 120));
    labelBtn.title = tooltipParts.filter(Boolean).join('\n');
    labelBtn.addEventListener('click', () => {
      previewPickedElementId = previewPickedElementId === item.id ? null : item.id;
      renderPickedElements();
    });

    const removeBtn = document.createElement('button');
    removeBtn.type = 'button';
    removeBtn.className = 'picked-chip-remove';
    removeBtn.textContent = '×';
    removeBtn.title = `Remove ${item.label || item.selector} from context`;
    removeBtn.setAttribute('aria-label', `Remove ${item.label || item.selector}`);
    removeBtn.addEventListener('click', () => {
      pickedElements = pickedElements.filter((el) => el.id !== item.id);
      if (previewPickedElementId === item.id) previewPickedElementId = null;
      renderPickedElements();
    });

    chip.append(labelBtn, removeBtn);
    els.pickedElementsList.appendChild(chip);
  }

  if (els.pickedElementPreview) {
    const previewItem = pickedElements.find((el) => el.id === previewPickedElementId);
    if (!previewItem) {
      els.pickedElementPreview.classList.add('hidden');
      els.pickedElementPreview.textContent = '';
    } else {
      els.pickedElementPreview.classList.remove('hidden');
      els.pickedElementPreview.textContent = '';

      const meta = document.createElement('div');
      meta.className = 'picked-preview-meta';
      const metaBits = [previewItem.selector];
      if (previewItem.framework?.componentStack?.length) {
        metaBits.unshift(
          `${previewItem.framework.framework}: ${previewItem.framework.componentStack.join(' > ')}`
        );
      }
      if (previewItem.framework?.source?.fileName) {
        metaBits.push(
          `${previewItem.framework.source.fileName}${
            previewItem.framework.source.lineNumber ? `:${previewItem.framework.source.lineNumber}` : ''
          }`
        );
      }
      meta.textContent = metaBits.filter(Boolean).join(' • ');
      els.pickedElementPreview.appendChild(meta);

      if (previewItem.text) {
        const textEl = document.createElement('div');
        textEl.className = 'picked-preview-text';
        textEl.textContent = previewItem.text.slice(0, 320);
        els.pickedElementPreview.appendChild(textEl);
      }
    }
  }
}

function attachPickedElement(element, { multi = false } = {}) {
  if (!element || typeof element !== 'object') return;
  const dedupeIdx = pickedElements.findIndex(
    (existing) => existing.url === element.url && existing.selector === element.selector
  );
  if (dedupeIdx >= 0) {
    pickedElements[dedupeIdx] = element;
  } else {
    pickedElements.push(element);
    if (pickedElements.length > MAX_PICKED_ELEMENTS) {
      pickedElements = pickedElements.slice(-MAX_PICKED_ELEMENTS);
    }
  }
  renderPickedElements();

  if (liveClient.isActive) {
    const notice = formatPickedElementLiveNotice(element);
    if (notice) {
      liveClient.sendText(notice);
    }
    store.addMessage({
      role: 'system',
      mode: 'system',
      text: `Attached component to Live voice context: ${element.label || element.selector}`,
    });
    store.save();
  }

  if (!multi && els.chatInput) {
    els.chatInput.focus();
  }
}

if (els.pickElementBtn) {
  els.pickElementBtn.addEventListener('click', async () => {
    const res = await sendBgAction('toggleElementPicker').catch((err) => ({
      ok: false,
      active: false,
      error: err?.message || String(err),
    }));
    isPickingElement = Boolean(res?.active);
    renderPickerButton();
    if (!res?.ok && res?.error) {
      showBanner(res.error, { level: 'warn' });
    } else if (res?.ok) {
      syncChatStatusBanner();
    }
  });
}

if (els.clearPickedElementsBtn) {
  els.clearPickedElementsBtn.addEventListener('click', () => {
    pickedElements = [];
    previewPickedElementId = null;
    renderPickedElements();
  });
}

window.addEventListener('keydown', (evt) => {
  if (evt.key === 'Escape' && isPickingElement) {
    evt.preventDefault();
    isPickingElement = false;
    renderPickerButton();
    sendBgAction('stopElementPicker').catch(() => {});
  }
});

async function buildSystemPrompt({ voice = false } = {}) {
  const sections = [voice ? VOICE_SYSTEM_PROMPT : TEXT_SYSTEM_PROMPT];
  if (mcpClient.instructions) {
    sections.push(mcpClient.instructions);
  }
  if (!mcpClient.isConnected) {
    const disconnectedNote = buildMcpDisconnectedPromptNote(mcpClient.getAggregateState());
    if (disconnectedNote) {
      sections.push(disconnectedNote);
    }
  }
  if (includeActiveTab) {
    try {
      const ctx = await sendBgAction('getActiveTabContext', {
        includeSnapshot: true,
        maxElements: 35,
        maxTextChars: 3500,
      });
      if (ctx?.tab) {
        activeTabMeta = ctx.tab;
        renderActiveTabChip();
        const block = formatActiveTabContextPrompt(ctx);
        if (block) sections.push(block);
      }
    } catch {
      // Non-fatal active tab inspection failure
    }
  }
  if (pickedElements.length > 0) {
    const pickedBlock = formatSelectedElementsContextPrompt(pickedElements);
    if (pickedBlock) sections.push(pickedBlock);
  }
  return sections.join('\n\n');
}

// ---------------------------------------------------------------------------
// Pure Gemini Live Voice Engine
// ---------------------------------------------------------------------------
const playbackQueue = new PcmPlaybackQueue({
  onSpeakingChange: (speaking) => {
    isVoiceSpeaking = speaking;
    updateVoiceUi();
  },
});

const micCapture = new MicCapture({
  onPcmChunk: (int16) => {
    liveClient.sendAudioPcmInt16(int16);
  },
  onLevel: (level) => {
    if (!liveClient.isActive) return;
    const scale = 1 + Math.min(0.45, level * 0.45);
    els.voiceOrb.style.transform = `scale(${scale.toFixed(2)})`;
  },
});

const liveClient = new GeminiLiveClient({
  onStateChange: () => updateVoiceUi(),
  onAudioChunk: (base64Pcm) => {
    playbackQueue.enqueueBase64(base64Pcm);
  },
  onInputTranscription: (delta) => {
    store.appendLiveTranscript('user', delta);
  },
  onOutputTranscription: (delta) => {
    store.appendLiveTranscript('assistant', delta);
  },
  onInterrupted: () => {
    playbackQueue.interrupt();
    const finalized = store.finalizeLiveTurn();
    if (finalized.length > 0) {
      store.save();
      flushTurnsToBridgeMemory(finalized);
    }
  },
  onTurnComplete: () => {
    const finalized = store.finalizeLiveTurn();
    if (finalized.length > 0) {
      store.save();
      flushTurnsToBridgeMemory(finalized);
    }
  },
  onToolCall: async ({ name, args }) => {
    const chip = store.addMessage({
      role: 'tool',
      mode: 'voice',
      toolName: name,
      toolArgs: args,
      status: 'running',
    });
    try {
      const result = await executeUnifiedToolCall({ name, args });
      store.updateMessage(chip.id, {
        status: result.isError ? 'error' : 'done',
        toolResult: result.response,
        isError: result.isError,
      });
      store.save();
      return result;
    } catch (err) {
      const errMsg = err?.message || String(err);
      store.updateMessage(chip.id, {
        status: 'error',
        toolResult: { error: errMsg },
        isError: true,
      });
      store.save();
      throw err;
    }
  },
  onError: (err) => {
    const msg = `Voice error: ${err?.message || String(err)}`;
    showBanner(msg, { level: 'error' });
    store.addMessage({ role: 'system', mode: 'system', text: msg, isError: true });
    store.save();
  },
  onClose: ({ code, reason, intentional }) => {
    micCapture.stop();
    playbackQueue.interrupt();
    isVoiceSpeaking = false;
    const finalized = store.finalizeLiveTurn();
    if (finalized.length > 0) {
      store.save();
      flushTurnsToBridgeMemory(finalized);
    }
    if (!intentional) {
      const detail = reason ? ` (${code}: ${reason})` : ` (code ${code})`;
      const isErr = code !== 1000;
      const msg = `Live voice ended${detail}. Returned to text chat.`;
      if (isErr) {
        showBanner(msg, { level: 'error' });
      }
      store.addMessage({
        role: 'system',
        mode: 'system',
        text: msg,
        isError: isErr,
      });
      store.save();
    }
    updateVoiceUi();
  },
});

function updateVoiceUi() {
  const state = liveClient.state;
  const active = state === 'active';
  const connecting = state === 'connecting';
  const showStrip = active || connecting;

  els.voiceStrip.classList.toggle('hidden', !showStrip);
  els.voiceBtn.classList.toggle('voice-active', showStrip);
  els.voiceBtn.textContent = showStrip ? 'End' : 'Mic';
  els.voiceBtn.title = showStrip ? 'End Gemini Live voice' : 'Start Gemini Live voice';
  els.chatInput.placeholder = active
    ? 'Type to inject into live voice...'
    : 'Ask Pax anything...';

  els.muteVoiceBtn.textContent = isVoiceMuted ? 'Unmute' : 'Mute';
  els.voiceModelLabel.textContent = `${chatSettings.liveModel} • ${chatSettings.voiceName}`;

  els.voiceOrb.classList.remove('speaking', 'muted');
  if (connecting) {
    els.voiceStateLabel.textContent = 'Connecting Gemini Live...';
    els.headerOrb.className = 'header-orb orb-connecting';
  } else if (active && isVoiceMuted) {
    els.voiceStateLabel.textContent = 'Voice active (Muted)';
    els.voiceOrb.classList.add('muted');
    els.headerOrb.className = 'header-orb orb-muted';
  } else if (active && isVoiceSpeaking) {
    els.voiceStateLabel.textContent = 'Pax speaking...';
    els.voiceOrb.classList.add('speaking');
    els.headerOrb.className = 'header-orb orb-speaking';
  } else if (active) {
    els.voiceStateLabel.textContent = 'Listening...';
    els.headerOrb.className = 'header-orb orb-listening';
  } else {
    els.voiceOrb.style.transform = '';
    els.headerOrb.className = 'header-orb orb-idle';
  }
}

async function startVoiceSession() {
  if (chatSettingsDirty) {
    await saveChatSettings({ showIndicator: false });
  }
  if (!chatSettings.geminiApiKey.trim()) {
    showBanner('Add your Gemini API key to start Live voice.', {
      level: 'warn',
      actionLabel: 'Open Settings',
      onAction: () => switchTab('settings'),
    });
    return;
  }

  syncChatStatusBanner();
  isVoiceMuted = false;

  try {
    await playbackQueue.ensureStarted();
    await micCapture.start();
  } catch (err) {
    if (err?.code === 'MIC_PERMISSION_REQUIRED') {
      pendingVoiceAfterMicGrant = true;
      showBanner('Grant microphone access in the opened tab to start voice.', { level: 'warn' });
      store.addMessage({
        role: 'system',
        mode: 'system',
        text: 'Opening microphone permission tab — allow access to start Live voice automatically.',
      });
      store.save();
      chrome.tabs.create({
        url: chrome.runtime.getURL('sidepanel/mic-permission.html'),
        active: true,
      });
      return;
    }
    const errMsg = `Microphone error: ${err?.message || String(err)}`;
    showBanner(errMsg, { level: 'error' });
    store.addMessage({ role: 'system', mode: 'system', text: errMsg, isError: true });
    store.save();
    return;
  }

  try {
    await ensureMcpReady();
    const systemInstruction = await buildSystemPrompt({ voice: true });
    const historyTurns = store.toGeminiHistory({ maxTurns: 16 });
    const effectiveTools = buildEffectiveGeminiTools(mcpClient.tools);

    await liveClient.connect({
      apiKey: chatSettings.geminiApiKey,
      model: chatSettings.liveModel,
      voiceName: chatSettings.voiceName,
      systemInstruction,
      tools: effectiveTools,
      historyTurns,
    });

    store.addMessage({
      role: 'system',
      mode: 'system',
      text: `Live voice started (${chatSettings.voiceName}). Speak freely or type below.`,
    });
    store.save();
    updateVoiceUi();
  } catch (err) {
    micCapture.stop();
    playbackQueue.interrupt();
    const errMsg = `Could not start Live voice: ${err?.message || String(err)}`;
    showBanner(errMsg, { level: 'error' });
    store.addMessage({ role: 'system', mode: 'system', text: errMsg, isError: true });
    store.save();
    updateVoiceUi();
  }
}

async function stopVoiceSession() {
  pendingVoiceAfterMicGrant = false;
  micCapture.stop();
  playbackQueue.interrupt();
  const wasActive = liveClient.state === 'active' || liveClient.state === 'connecting';
  liveClient.close();

  const finalized = store.finalizeLiveTurn();
  if (wasActive) {
    store.addMessage({
      role: 'system',
      mode: 'system',
      text: 'Live voice ended. Conversation preserved in text mode.',
    });
  }
  await store.save();
  await flushTurnsToBridgeMemory(finalized.length > 0 ? finalized : null);
  updateVoiceUi();
}

// ---------------------------------------------------------------------------
// Turn-Based Text Engine
// ---------------------------------------------------------------------------
function updateComposerButtons() {
  els.stopGenBtn.classList.toggle('hidden', !isGeneratingText);
  els.sendBtn.disabled = isGeneratingText;
}

async function handleSendMessage() {
  if (chatSettingsDirty) {
    await saveChatSettings({ showIndicator: false });
  }

  const text = els.chatInput.value.trim();
  if (!text) return;

  // Mid-call text injection into active Gemini Live session
  if (liveClient.isActive) {
    els.chatInput.value = '';
    autoResizeInput();
    const userMsg = store.addMessage({
      role: 'user',
      mode: 'voice',
      text,
      synced: false,
    });
    liveClient.sendText(text);
    await store.save();
    flushTurnsToBridgeMemory([userMsg]);
    return;
  }

  if (liveClient.state === 'connecting') {
    showBanner('Voice session is still connecting — wait a moment or click End.', { level: 'warn' });
    return;
  }

  if (isGeneratingText) return;

  if (!chatSettings.geminiApiKey.trim()) {
    showBanner('Add your Gemini API key in Bridge / Settings to chat.', {
      level: 'warn',
      actionLabel: 'Open Settings',
      onAction: () => switchTab('settings'),
    });
    return;
  }

  syncChatStatusBanner();
  els.chatInput.value = '';
  autoResizeInput();

  // Capture prior history BEFORE adding current user turn
  const priorHistory = store.toGeminiHistory({ maxTurns: 24 });
  const userMsg = store.addMessage({
    role: 'user',
    mode: 'text',
    text,
    synced: false,
  });
  await store.save();

  isGeneratingText = true;
  textAbortController = new AbortController();
  updateComposerButtons();
  renderTimeline();

  let turnsToSync = null;
  try {
    await ensureMcpReady();
    const systemInstruction = await buildSystemPrompt({ voice: false });
    const effectiveTools = buildEffectiveGeminiTools(mcpClient.tools);
    const result = await runTurnBasedChat({
      apiKey: chatSettings.geminiApiKey,
      model: chatSettings.textModel,
      systemInstruction,
      history: priorHistory,
      userMessage: text,
      tools: effectiveTools,
      signal: textAbortController.signal,
      onToolCall: async ({ name, args }) => {
        const chip = store.addMessage({
          role: 'tool',
          mode: 'text',
          toolName: name,
          toolArgs: args,
          status: 'running',
        });
        try {
          const toolRes = await executeUnifiedToolCall({ name, args });
          store.updateMessage(chip.id, {
            status: toolRes.isError ? 'error' : 'done',
            toolResult: toolRes.response,
            isError: toolRes.isError,
          });
          store.save();
          return toolRes;
        } catch (err) {
          const errMsg = err?.message || String(err);
          store.updateMessage(chip.id, {
            status: 'error',
            toolResult: { error: errMsg },
            isError: true,
          });
          store.save();
          throw err;
        }
      },
    });

    const assistantMsg = store.addMessage({
      role: 'assistant',
      mode: 'text',
      text: result.text || '(Empty response)',
      synced: false,
    });
    turnsToSync = [userMsg, assistantMsg];
    await store.save();
  } catch (err) {
    if (err?.name === 'AbortError') {
      store.addMessage({
        role: 'system',
        mode: 'system',
        text: 'Generation stopped.',
      });
    } else {
      const errMsg = err?.message || String(err);
      showBanner(`Chat error: ${errMsg}`, { level: 'error' });
      store.addMessage({
        role: 'system',
        mode: 'system',
        text: `Chat error: ${errMsg}`,
        isError: true,
      });
    }
    await store.save();
  } finally {
    isGeneratingText = false;
    textAbortController = null;
    updateComposerButtons();
    renderTimeline();
  }

  if (turnsToSync) {
    flushTurnsToBridgeMemory(turnsToSync);
  }
}

function autoResizeInput() {
  els.chatInput.style.height = 'auto';
  els.chatInput.style.height = `${Math.min(els.chatInput.scrollHeight, 120)}px`;
}

// ---------------------------------------------------------------------------
// Settings & Bridge Controls (Full Popup Parity)
// ---------------------------------------------------------------------------
function renderTextModelDropdown(selectedModel) {
  const select = els.textModelSelect;
  const knownIds = new Set();
  const options = [];

  for (const item of availableTextModels) {
    const id = typeof item === 'string' ? item : item?.id;
    if (!id || knownIds.has(id)) continue;
    knownIds.add(id);
    options.push({ id, label: id });
  }

  for (const preset of TEXT_MODEL_PRESETS) {
    if (!knownIds.has(preset)) {
      knownIds.add(preset);
      options.push({ id: preset, label: preset });
    }
  }

  select.textContent = '';
  for (const opt of options) {
    const el = document.createElement('option');
    el.value = opt.id;
    el.textContent = opt.label;
    select.appendChild(el);
  }
  const customOpt = document.createElement('option');
  customOpt.value = 'custom';
  customOpt.textContent = 'Custom...';
  select.appendChild(customOpt);

  const target = (selectedModel || DEFAULT_TEXT_MODEL).trim() || DEFAULT_TEXT_MODEL;
  if (knownIds.has(target)) {
    select.value = target;
    els.customTextModelWrap.classList.add('hidden');
  } else {
    select.value = 'custom';
    els.textModelCustom.value = target;
    els.customTextModelWrap.classList.remove('hidden');
  }
}

async function refreshAvailableTextModels({ force = false } = {}) {
  const apiKey = (els.geminiApiKey.value || chatSettings.geminiApiKey || '').trim();
  if (!apiKey) {
    els.textModelsHint.textContent = 'Showing Gemini 2.5+ presets (add API key to load live list)';
    return;
  }
  if (!force && lastModelsFetchKey === apiKey) return;

  els.refreshTextModelsBtn.disabled = true;
  els.textModelsHint.textContent = 'Loading available Gemini 2.5+ models...';
  try {
    const res = await fetchAvailableTextModels({ apiKey });
    if (res.ok && res.models.length > 0) {
      lastModelsFetchKey = apiKey;
      availableTextModels = res.models;
      await chrome.storage.local.set({ [TEXT_MODELS_CACHE_KEY]: res.models }).catch(() => {});
      renderTextModelDropdown(chatSettings.textModel);
      els.textModelsHint.textContent = `Loaded ${res.models.length} Gemini 2.5+ models from API`;
    } else {
      els.textModelsHint.textContent = res.error
        ? `Using presets (ListModels: ${res.error})`
        : 'Using built-in Gemini 2.5+ presets';
    }
  } finally {
    els.refreshTextModelsBtn.disabled = false;
  }
}

async function loadChatSettings() {
  let needsMigrationSave = false;
  try {
    const [cachedModelsRes, chatStoredRes] = await Promise.all([
      chrome.storage.local.get(TEXT_MODELS_CACHE_KEY),
      readCredentialKey(CHAT_SETTINGS_STORAGE_KEY),
    ]);
    const cachedModels = cachedModelsRes?.[TEXT_MODELS_CACHE_KEY];
    if (Array.isArray(cachedModels) && cachedModels.length > 0) {
      availableTextModels = cachedModels;
    }

    const saved =
      chatStoredRes?.value && typeof chatStoredRes.value === 'object' ? chatStoredRes.value : {};
    const savedVersion = Number(saved.settingsVersion || 0);
    let textModel =
      typeof saved.textModel === 'string' && saved.textModel.trim()
        ? saved.textModel.trim()
        : DEFAULT_TEXT_MODEL;

    // One-time upgrade from previous default (gemini-2.5-flash) to gemini-4-hydrogen
    if (savedVersion < 2 && textModel === LEGACY_DEFAULT_TEXT_MODEL) {
      textModel = DEFAULT_TEXT_MODEL;
      needsMigrationSave = true;
    }

    let liveModel =
      typeof saved.liveModel === 'string' && saved.liveModel.trim()
        ? saved.liveModel.trim()
        : DEFAULT_LIVE_MODEL;

    // One-time upgrade from previous default (gemini-3.1-flash-live-preview) to gemini-4-live
    if (savedVersion < CHAT_SETTINGS_VERSION && liveModel === LEGACY_DEFAULT_LIVE_MODEL) {
      liveModel = DEFAULT_LIVE_MODEL;
      needsMigrationSave = true;
    }
    if (savedVersion < CHAT_SETTINGS_VERSION && Object.keys(saved).length > 0) {
      needsMigrationSave = true;
    }

    chatSettings = {
      settingsVersion: CHAT_SETTINGS_VERSION,
      geminiApiKey: typeof saved.geminiApiKey === 'string' ? saved.geminiApiKey : '',
      textModel,
      liveModel,
      voiceName:
        typeof saved.voiceName === 'string' && saved.voiceName.trim()
          ? saved.voiceName.trim()
          : DEFAULT_LIVE_VOICE,
      memorySync: saved.memorySync !== false,
    };

    if (needsMigrationSave) {
      await writeCredentialKey(CHAT_SETTINGS_STORAGE_KEY, chatSettings, { forceSync: false });
    }
  } catch {
    // Use defaults
  }

  chatSettingsDirty = false;
  els.geminiApiKey.value = chatSettings.geminiApiKey;
  renderTextModelDropdown(chatSettings.textModel);
  els.voiceName.value = chatSettings.voiceName;
  els.memorySync.checked = chatSettings.memorySync;

  if (LIVE_MODEL_PRESETS.includes(chatSettings.liveModel)) {
    els.liveModelSelect.value = chatSettings.liveModel;
    els.customLiveModelWrap.classList.add('hidden');
  } else {
    els.liveModelSelect.value = 'custom';
    els.liveModelCustom.value = chatSettings.liveModel;
    els.customLiveModelWrap.classList.remove('hidden');
  }

  if (!chatSettings.geminiApiKey) {
    els.textModelsHint.textContent = 'Showing Gemini 2.5+ presets (add API key to load live list)';
  } else {
    refreshAvailableTextModels();
  }
  syncChatStatusBanner();
}

async function saveChatSettings({ showIndicator = true } = {}) {
  if (chatSettingsAutoSaveTimer !== null) {
    clearTimeout(chatSettingsAutoSaveTimer);
    chatSettingsAutoSaveTimer = null;
  }
  chatSettingsDirty = false;

  const selectedText =
    els.textModelSelect.value === 'custom'
      ? els.textModelCustom.value.trim() || DEFAULT_TEXT_MODEL
      : els.textModelSelect.value || DEFAULT_TEXT_MODEL;

  const selectedLive =
    els.liveModelSelect.value === 'custom'
      ? els.liveModelCustom.value.trim() || DEFAULT_LIVE_MODEL
      : els.liveModelSelect.value;

  const prevApiKey = chatSettings.geminiApiKey;
  chatSettings = {
    settingsVersion: CHAT_SETTINGS_VERSION,
    geminiApiKey: els.geminiApiKey.value.trim(),
    textModel: selectedText,
    liveModel: selectedLive,
    voiceName: els.voiceName.value || DEFAULT_LIVE_VOICE,
    memorySync: Boolean(els.memorySync.checked),
  };

  await writeCredentialKey(CHAT_SETTINGS_STORAGE_KEY, chatSettings, { forceSync: true });
  if (showIndicator) {
    els.chatSettingsSaved.classList.remove('hidden');
    setTimeout(() => els.chatSettingsSaved.classList.add('hidden'), 1800);
  }

  if (chatSettings.geminiApiKey && chatSettings.geminiApiKey !== prevApiKey) {
    refreshAvailableTextModels({ force: true });
  }
  syncChatStatusBanner();
  syncMcpConfigAndConnect();
  renderCredentialSyncStatus().catch(() => {});
}

function scheduleChatSettingsAutoSave() {
  chatSettingsDirty = true;
  if (chatSettingsAutoSaveTimer !== null) {
    clearTimeout(chatSettingsAutoSaveTimer);
  }
  chatSettingsAutoSaveTimer = setTimeout(() => {
    chatSettingsAutoSaveTimer = null;
    saveChatSettings({ showIndicator: true });
  }, 250);
}

function updateDerivedHttpPreview() {
  const derived = deriveBridgeHttpUrl(els.bridgeUrl.value.trim(), els.bridgeHttpUrl.value.trim());
  els.derivedHttpPreview.textContent = derived
    ? `Effective MCP / Memory URL: ${derived}`
    : 'Enter a valid ws:// or http:// Bridge URL';
}

function renderBridgeState(state) {
  if (!state) return;
  bridgeState = state;

  const status = state.status || 'disconnected';
  els.wsDot.className = `dot dot-${status}`;
  els.wsPill.title = `Extension WS: ${status}`;

  els.bridgeStatusDot.className = `dot dot-${status}`;
  els.bridgeStatusBadge.className = `badge badge-${status}`;
  els.bridgeStatusBadge.textContent =
    status === 'connecting' && state.reconnectAttempt > 0
      ? `Retrying (#${state.reconnectAttempt})`
      : status;

  els.clientId.textContent = state.settings?.clientId || 'pax-ext';
  els.metaStats.textContent = state.methodCount ? `${state.methodCount} commands` : '';

  if (state.lastError) {
    els.bridgeErrorBanner.textContent = state.lastError;
    els.bridgeErrorBanner.classList.remove('hidden');
  } else {
    els.bridgeErrorBanner.classList.add('hidden');
  }

  if (!bridgeFormDirty && state.settings) {
    els.bridgeUrl.value = state.settings.bridgeUrl || '';
    els.bridgeHttpUrl.value = state.settings.httpUrl || '';
    els.token.value = state.settings.token || '';
    els.autoConnect.checked = Boolean(state.settings.autoConnect);
    els.streamEvents.checked = Boolean(state.settings.streamEvents);
    updateDerivedHttpPreview();
  }

  if (status === 'connected' || status === 'connecting') {
    els.toggleBridgeBtn.textContent = 'Disconnect';
    els.toggleBridgeBtn.className = 'btn btn-danger';
  } else {
    els.toggleBridgeBtn.textContent = 'Connect';
    els.toggleBridgeBtn.className = 'btn btn-primary';
  }

  // Attached CDP sessions
  const attached = state.attachedTabs || [];
  els.attachedList.textContent = '';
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
      btn.type = 'button';
      btn.className = 'btn-link';
      btn.textContent = 'Detach';
      btn.addEventListener('click', async () => {
        const next = await sendBgAction('detachTab', { tabId: item.tabId });
        renderBridgeState(next);
      });

      row.append(label, btn);
      els.attachedList.appendChild(row);
    }
  }

  // Activity log
  const logs = state.logs || [];
  els.logList.textContent = '';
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

  if (bridgeRegistry.loaded && state.settings) {
    const nextBgKey = JSON.stringify({
      bridgeUrl: state.settings.bridgeUrl || '',
      httpUrl: state.settings.httpUrl || '',
      token: state.settings.token || '',
    });
    if (nextBgKey !== lastSyncedBgBridgeSettings) {
      lastSyncedBgBridgeSettings = nextBgKey;
      bridgeRegistry
        .syncLocalPrimaryFromBridgeSettings(state.settings)
        .then((changed) => {
          if (changed) return syncMcpConfigAndConnect();
          return undefined;
        })
        .catch(() => {});
    }
  }
}

function looksLikePairingUri(raw) {
  return typeof raw === 'string' && /^pax:\/\/pair\b/i.test(raw.replace(/\s+/g, ''));
}

function redirectPastedPairingUri(rawUri) {
  openAddBridgeForm();
  setAddBridgeMode('pair');
  els.pairPayloadInput.value = rawUri.replace(/\s+/g, '');
  setFormStatus(
    els.pairFormStatus,
    'Detected a pax://pair URI — click Pair & Connect here (Bearer Token is only for static FLEET_BEARER_TOKEN).',
    'ok'
  );
  els.addBridgePanel.scrollIntoView({ behavior: 'smooth', block: 'nearest' });
}

async function saveBridgeFormSettings({ showIndicator = true } = {}) {
  if (looksLikePairingUri(els.token.value)) {
    const pastedUri = els.token.value;
    els.token.value = bridgeState?.settings?.token || '';
    bridgeFormDirty = false;
    redirectPastedPairingUri(pastedUri);
    return;
  }
  bridgeFormDirty = false;
  const next = await sendBgAction('updateSettings', {
    settings: {
      bridgeUrl: els.bridgeUrl.value.trim(),
      httpUrl: els.bridgeHttpUrl.value.trim(),
      token: els.token.value,
      autoConnect: els.autoConnect.checked,
      streamEvents: els.streamEvents.checked,
    },
  });
  if (next?.settings) {
    lastSyncedBgBridgeSettings = JSON.stringify({
      bridgeUrl: next.settings.bridgeUrl || '',
      httpUrl: next.settings.httpUrl || '',
      token: next.settings.token || '',
    });
    await bridgeRegistry.syncLocalPrimaryFromBridgeSettings(next.settings, {
      allowEmptyTokenClear: true,
    });
  }
  renderBridgeState(next);
  if (showIndicator && els.bridgeSettingsSaved) {
    els.bridgeSettingsSaved.classList.remove('hidden');
    setTimeout(() => els.bridgeSettingsSaved.classList.add('hidden'), 1800);
  }
  await syncMcpConfigAndConnect({ forceReconnect: true });
  renderCredentialSyncStatus().catch(() => {});
}

// ---------------------------------------------------------------------------
// Credential Sync & Backup / Restore
// ---------------------------------------------------------------------------
async function renderCredentialSyncStatus() {
  if (!els.credentialSyncEnabled || !els.credentialSyncStatus) return;
  try {
    const summary = await getCredentialSyncSummary();
    els.credentialSyncEnabled.checked = summary.enabled;
    if (!summary.syncAvailable) {
      if (els.credentialSyncBadge) els.credentialSyncBadge.textContent = 'Local only';
      els.credentialSyncStatus.textContent =
        'Chrome Sync storage is unavailable in this browser; use Export/Restore Backup to keep credentials across reinstalls.';
      return;
    }
    if (summary.enabled) {
      const count = summary.syncedKeys.length;
      if (els.credentialSyncBadge) {
        els.credentialSyncBadge.textContent = count > 0 ? `Synced (${count}/4)` : 'Enabled';
      }
      els.credentialSyncStatus.textContent =
        count > 0
          ? `Synced ${count} credential store${count === 1 ? '' : 's'} to your Chrome profile (survives extension updates and reinstalls).`
          : 'Enabled — bridge tokens, paired bridges, Gemini API key, and paired device identity will mirror automatically once saved.';
    } else {
      if (els.credentialSyncBadge) els.credentialSyncBadge.textContent = 'Off';
      els.credentialSyncStatus.textContent =
        'Chrome Sync mirroring is off. Credentials are stored locally only; export a backup before removing the extension.';
    }
  } catch {
    // Non-fatal UI refresh failure
  }
}

async function handleExportBackup() {
  try {
    const manifestVersion = chrome.runtime.getManifest?.()?.version || '';
    const backup = await buildCredentialBackup({ extensionVersion: manifestVersion });
    const count = Object.keys(backup.credentials).length;
    if (count === 0) {
      setFormStatus(els.backupStatusText, 'No saved credentials to export yet.', 'err');
      return;
    }
    const json = JSON.stringify(backup, null, 2);
    const blob = new Blob([json], { type: 'application/json' });
    const url = URL.createObjectURL(blob);
    const dateStamp = new Date().toISOString().slice(0, 10);
    const link = document.createElement('a');
    link.href = url;
    link.download = `pax-extension-backup-${dateStamp}.json`;
    document.body.appendChild(link);
    link.click();
    link.remove();
    setTimeout(() => URL.revokeObjectURL(url), 1000);
    setFormStatus(
      els.backupStatusText,
      `Exported ${count} credential store${count === 1 ? '' : 's'}. Keep this file private (contains tokens & keys).`,
      'ok'
    );
  } catch (err) {
    setFormStatus(els.backupStatusText, `Export failed: ${err?.message || String(err)}`, 'err');
  }
}

async function handleRestoreBackupFile(file) {
  if (!file) return;
  try {
    const rawText = await file.text();
    const restored = await restoreCredentialBackup(rawText);

    // Re-hydrate in-memory service worker + side panel state from restored stores
    if (restored.credentials[BRIDGE_SETTINGS_STORAGE_KEY]) {
      const bSettings = restored.credentials[BRIDGE_SETTINGS_STORAGE_KEY];
      bridgeFormDirty = false;
      const nextState = await sendBgAction('updateSettings', { settings: bSettings }).catch(
        () => null
      );
      if (nextState) {
        if (nextState.settings) {
          lastSyncedBgBridgeSettings = JSON.stringify({
            bridgeUrl: nextState.settings.bridgeUrl || '',
            httpUrl: nextState.settings.httpUrl || '',
            token: nextState.settings.token || '',
          });
        }
        renderBridgeState(nextState);
      }
    }

    if (restored.credentials[DEVICE_IDENTITY_STORAGE_KEY]) {
      deviceIdentity = null;
      await ensureDeviceIdentity().catch(() => null);
    }

    if (restored.credentials[CHAT_SETTINGS_STORAGE_KEY]) {
      await loadChatSettings();
    }

    await bridgeRegistry.load({
      legacyBridgeSettings: restored.credentials[BRIDGE_SETTINGS_STORAGE_KEY] || bridgeState?.settings || null,
    });
    renderPairedBridgesList();
    await syncMcpConfigAndConnect({ forceReconnect: true });
    await renderCredentialSyncStatus();

    setFormStatus(
      els.backupStatusText,
      `Restored ${restored.restoredKeys.length} credential store${
        restored.restoredKeys.length === 1 ? '' : 's'
      } and reconnected.`,
      'ok'
    );
  } catch (err) {
    setFormStatus(els.backupStatusText, `Restore failed: ${err?.message || String(err)}`, 'err');
  } finally {
    if (els.restoreBackupInput) {
      els.restoreBackupInput.value = '';
    }
  }
}

// ---------------------------------------------------------------------------
// Paired Bridges Add / Edit / Pair Form Helpers
// ---------------------------------------------------------------------------
function setAddBridgeMode(mode) {
  const isPair = mode === 'pair';
  els.modePairBtn.classList.toggle('active', isPair);
  els.modeManualBtn.classList.toggle('active', !isPair);
  els.pairBridgeForm.classList.toggle('hidden', !isPair);
  els.manualBridgeForm.classList.toggle('hidden', isPair);
}

function setFormStatus(el, text, level = 'muted') {
  if (!el) return;
  if (!text) {
    el.textContent = '';
    el.className = 'field-hint hidden';
    return;
  }
  el.textContent = text;
  el.className = `field-hint ${level === 'ok' ? 'status-ok' : level === 'err' ? 'status-err' : ''}`;
}

function updateManualUrlWarning() {
  const normalized = normalizeBridgeHttpUrl(els.manualBridgeUrl.value.trim());
  els.manualBridgeUrlWarn.classList.toggle('hidden', !isInsecureRemoteUrl(normalized));
}

function openAddBridgeForm() {
  els.addBridgeTitle.textContent = 'Add Remote Bridge';
  els.addBridgeModeTabs.classList.remove('hidden');
  els.editBridgeId.value = '';
  els.manualBridgeName.value = '';
  els.manualBridgeUrl.value = '';
  els.manualBridgeToken.value = '';
  els.manualBridgeTokenWrap.classList.remove('hidden');
  els.pairPayloadInput.value = '';
  setFormStatus(els.pairFormStatus, '');
  setFormStatus(els.manualFormStatus, '');
  updateManualUrlWarning();
  setAddBridgeMode('pair');
  els.addBridgePanel.classList.remove('hidden');
  ensureDeviceIdentity().catch(() => {});
}

function openEditBridgeForm(bridge) {
  els.addBridgeTitle.textContent = `Edit Bridge — ${bridge.name || bridge.bridgeId}`;
  els.addBridgeModeTabs.classList.add('hidden');
  els.editBridgeId.value = bridge.id;
  els.manualBridgeName.value = bridge.name || '';
  els.manualBridgeUrl.value = bridge.httpUrl || '';
  els.manualBridgeToken.value = bridge.authMode === 'bearer' ? bridge.token || '' : '';
  els.manualBridgeTokenWrap.classList.toggle('hidden', bridge.authMode === 'ed25519');
  setFormStatus(els.manualFormStatus, '');
  updateManualUrlWarning();
  setAddBridgeMode('manual');
  els.addBridgePanel.classList.remove('hidden');
}

function closeAddBridgeForm() {
  els.addBridgePanel.classList.add('hidden');
  els.editBridgeId.value = '';
  els.manualBridgeToken.value = '';
  els.pairPayloadInput.value = '';
  setFormStatus(els.pairFormStatus, '');
  setFormStatus(els.manualFormStatus, '');
}

async function handleCompletePairing() {
  const rawPayload = els.pairPayloadInput.value.trim();
  if (!rawPayload) {
    setFormStatus(els.pairFormStatus, 'Paste a pax://pair?d=... URI or JSON payload first.', 'err');
    return;
  }

  els.completePairBtn.disabled = true;
  setFormStatus(els.pairFormStatus, 'Completing Ed25519 mutual pairing...');
  try {
    const identity = await ensureDeviceIdentity();
    const { bridgeEntry, confirmation, bootstrapGeminiApiKey } = await completeBridgePairing({
      rawPayload,
      identity,
    });

    // If an unconfigured local-primary stub points to the exact same bridge_id,
    // upgrade it in-place to Ed25519 so we don't leave a duplicate 401ing stub behind.
    const localPrimary = bridgeRegistry.getBridges().find((b) => b.isLocalPrimary);
    if (
      localPrimary &&
      localPrimary.authMode === 'bearer' &&
      !localPrimary.token &&
      localPrimary.bridgeId === LOCAL_PRIMARY_ID &&
      localPrimary.httpUrl &&
      localPrimary.httpUrl !== bridgeEntry.httpUrl
    ) {
      const localProbe = await probeBridgeHealth(localPrimary.httpUrl, { timeoutMs: 2500 }).catch(
        () => null
      );
      if (localProbe?.ok && localProbe.bridgeId === confirmation.bridgeId) {
        bridgeEntry.id = localPrimary.id;
        bridgeEntry.isLocalPrimary = true;
        bridgeEntry.isPrimaryMemory = true;
      }
    }

    await bridgeRegistry.upsertBridge(bridgeEntry);
    await syncDeviceIdentity(identity).catch(() => {});

    if (bootstrapGeminiApiKey && !chatSettings.geminiApiKey) {
      els.geminiApiKey.value = bootstrapGeminiApiKey;
      await saveChatSettings({ showIndicator: false });
    }

    setFormStatus(
      els.pairFormStatus,
      `Paired with ${confirmation.bridgeName || bridgeEntry.name} (${confirmation.bridgeId}). Connecting...`,
      'ok'
    );
    await syncMcpConfigAndConnect({ forceReconnect: false });
    renderCredentialSyncStatus().catch(() => {});
    setTimeout(() => closeAddBridgeForm(), 700);
  } catch (err) {
    setFormStatus(els.pairFormStatus, err?.message || String(err), 'err');
  } finally {
    els.completePairBtn.disabled = false;
  }
}

async function handleTestAndSaveManualBridge() {
  if (looksLikePairingUri(els.manualBridgeToken.value) || looksLikePairingUri(els.manualBridgeUrl.value)) {
    const pastedUri = looksLikePairingUri(els.manualBridgeToken.value)
      ? els.manualBridgeToken.value
      : els.manualBridgeUrl.value;
    redirectPastedPairingUri(pastedUri);
    return;
  }
  const editId = els.editBridgeId.value.trim();
  const existing = editId ? bridgeRegistry.getBridgeById(editId) : null;
  const rawUrl = els.manualBridgeUrl.value.trim();
  const httpUrl = normalizeBridgeHttpUrl(rawUrl);
  if (!httpUrl) {
    setFormStatus(els.manualFormStatus, 'Enter a valid http:// or https:// Bridge URL.', 'err');
    return;
  }

  const authMode = existing?.authMode === 'ed25519' ? 'ed25519' : 'bearer';
  const token = authMode === 'bearer' ? els.manualBridgeToken.value : '';
  const manualName = els.manualBridgeName.value.trim();

  els.testSaveBridgeBtn.disabled = true;
  setFormStatus(els.manualFormStatus, 'Testing bridge /health...');
  try {
    const authSigner =
      authMode === 'ed25519' ? createPaxRequestSigner(await ensureDeviceIdentity()) : null;
    const probe = await probeBridgeHealth(httpUrl, { token, authSigner });

    const effectiveName = manualName || probe.bridgeName || existing?.name || new URL(httpUrl).hostname;
    const effectiveBridgeId = probe.bridgeId || existing?.bridgeId || undefined;

    let savedBridge = null;
    if (existing) {
      savedBridge = await bridgeRegistry.updateBridge(existing.id, {
        name: effectiveName,
        httpUrl,
        ...(authMode === 'bearer' ? { token } : {}),
        ...(probe.bridgeId ? { bridgeId: probe.bridgeId } : {}),
        ...(probe.bridgeName ? { lastSeenBridgeName: probe.bridgeName } : {}),
      });
    } else {
      savedBridge = await bridgeRegistry.upsertBridge({
        bridgeId: effectiveBridgeId,
        name: effectiveName,
        httpUrl,
        authMode: 'bearer',
        token,
        enabled: true,
        lastSeenBridgeName: probe.bridgeName || '',
      });
    }

    // Keep Local Browser Automation WS settings in sync when editing the local primary bridge
    // so background state ticks never overwrite the newly saved token/URL.
    if (savedBridge?.isLocalPrimary && savedBridge.authMode === 'bearer') {
      const derivedFromWs = deriveBridgeHttpUrl(bridgeState?.settings?.bridgeUrl || '', '');
      const bgPatch = {
        token: savedBridge.token || '',
        ...(savedBridge.httpUrl !== derivedFromWs ? { httpUrl: savedBridge.httpUrl } : { httpUrl: '' }),
      };
      const nextBg = await sendBgAction('updateSettings', { settings: bgPatch }).catch(() => null);
      if (nextBg?.settings) {
        lastSyncedBgBridgeSettings = JSON.stringify({
          bridgeUrl: nextBg.settings.bridgeUrl || '',
          httpUrl: nextBg.settings.httpUrl || '',
          token: nextBg.settings.token || '',
        });
        renderBridgeState(nextBg);
      }
    }

    if (probe.ok) {
      setFormStatus(
        els.manualFormStatus,
        `Saved ${effectiveName} (/health OK${probe.agents.length ? `, ${probe.agents.length} agents` : ''}).`,
        'ok'
      );
    } else {
      setFormStatus(
        els.manualFormStatus,
        `Saved ${effectiveName} (health probe warning: ${probe.error}). Will retry MCP connect.`,
        'err'
      );
    }

    await syncMcpConfigAndConnect();
    renderCredentialSyncStatus().catch(() => {});
    setTimeout(() => closeAddBridgeForm(), probe.ok ? 600 : 1400);
  } catch (err) {
    setFormStatus(els.manualFormStatus, err?.message || String(err), 'err');
  } finally {
    els.testSaveBridgeBtn.disabled = false;
  }
}

// ---------------------------------------------------------------------------
// Event Wiring (strict MV3 CSP — zero inline handlers)
// ---------------------------------------------------------------------------
els.tabChatBtn.addEventListener('click', () => switchTab('chat'));
els.tabSettingsBtn.addEventListener('click', () => switchTab('settings'));
els.mcpPill.addEventListener('click', () => switchTab('settings'));
els.wsPill.addEventListener('click', () => switchTab('settings'));

els.clearChatBtn.addEventListener('click', async () => {
  if (isGeneratingText && textAbortController) {
    textAbortController.abort();
  }
  if (isPickingElement) {
    isPickingElement = false;
    renderPickerButton();
    sendBgAction('stopElementPicker').catch(() => {});
  }
  pickedElements = [];
  previewPickedElementId = null;
  renderPickedElements();
  await store.clear();
});

els.chatInput.addEventListener('input', autoResizeInput);
els.chatInput.addEventListener('keydown', (evt) => {
  if (evt.key === 'Enter' && !evt.shiftKey && !evt.isComposing) {
    evt.preventDefault();
    handleSendMessage();
  }
});

els.sendBtn.addEventListener('click', () => handleSendMessage());

els.stopGenBtn.addEventListener('click', () => {
  if (textAbortController) {
    textAbortController.abort();
  }
});

els.voiceBtn.addEventListener('click', () => {
  if (liveClient.state === 'active' || liveClient.state === 'connecting') {
    stopVoiceSession();
  } else {
    startVoiceSession();
  }
});

els.muteVoiceBtn.addEventListener('click', () => {
  isVoiceMuted = !isVoiceMuted;
  micCapture.setMuted(isVoiceMuted);
  updateVoiceUi();
});

els.endVoiceBtn.addEventListener('click', () => {
  stopVoiceSession();
});

els.textModelSelect.addEventListener('change', () => {
  const isCustom = els.textModelSelect.value === 'custom';
  els.customTextModelWrap.classList.toggle('hidden', !isCustom);
  saveChatSettings({ showIndicator: true });
});

els.refreshTextModelsBtn.addEventListener('click', () => {
  refreshAvailableTextModels({ force: true });
});

els.liveModelSelect.addEventListener('change', () => {
  const isCustom = els.liveModelSelect.value === 'custom';
  els.customLiveModelWrap.classList.toggle('hidden', !isCustom);
  scheduleChatSettingsAutoSave();
});

for (const input of [els.geminiApiKey, els.textModelCustom, els.liveModelCustom]) {
  input.addEventListener('input', scheduleChatSettingsAutoSave);
}
for (const control of [els.voiceName, els.memorySync]) {
  control.addEventListener('change', () => saveChatSettings({ showIndicator: true }));
}

els.saveChatSettingsBtn.addEventListener('click', () => {
  saveChatSettings({ showIndicator: true });
});

for (const input of [els.bridgeUrl, els.bridgeHttpUrl, els.token, els.autoConnect, els.streamEvents]) {
  input.addEventListener('input', () => {
    bridgeFormDirty = true;
    updateDerivedHttpPreview();
  });
}

for (const input of [els.bridgeUrl, els.bridgeHttpUrl, els.token]) {
  input.addEventListener('blur', () => {
    if (bridgeFormDirty) {
      saveBridgeFormSettings({ showIndicator: true });
    }
  });
}

for (const toggle of [els.autoConnect, els.streamEvents]) {
  toggle.addEventListener('change', () => {
    saveBridgeFormSettings({ showIndicator: true });
  });
}

els.saveBridgeBtn.addEventListener('click', () => {
  saveBridgeFormSettings({ showIndicator: true });
});

if (els.credentialSyncEnabled) {
  els.credentialSyncEnabled.addEventListener('change', async () => {
    await setCredentialSyncEnabled(els.credentialSyncEnabled.checked).catch(() => {});
    await renderCredentialSyncStatus();
  });
}

if (els.exportBackupBtn) {
  els.exportBackupBtn.addEventListener('click', () => handleExportBackup());
}

if (els.restoreBackupBtn && els.restoreBackupInput) {
  els.restoreBackupBtn.addEventListener('click', () => els.restoreBackupInput.click());
  els.restoreBackupInput.addEventListener('change', () => {
    const file = els.restoreBackupInput.files?.[0];
    if (file) handleRestoreBackupFile(file);
  });
}

// Hydrate credentials automatically if Chrome Sync delivers saved keys after startup
if (chrome.storage?.onChanged) {
  chrome.storage.onChanged.addListener((changes, areaName) => {
    if (areaName !== 'sync') return;
    const changedKeys = detectChangedCredentialKeysFromSync(changes);
    if (changedKeys.length === 0) return;

    (async () => {
      if (changedKeys.includes(CHAT_SETTINGS_STORAGE_KEY) && !chatSettings.geminiApiKey) {
        await loadChatSettings();
      }
      if (changedKeys.includes(DEVICE_IDENTITY_STORAGE_KEY)) {
        const syncedId = await readSyncValue(chrome.storage.sync, DEVICE_IDENTITY_STORAGE_KEY);
        if (hasMeaningfulDeviceIdentity(syncedId) && syncedId.deviceId !== deviceIdentity?.deviceId) {
          await chrome.storage.local.set({ [DEVICE_IDENTITY_STORAGE_KEY]: syncedId }).catch(() => {});
          deviceIdentity = null;
          await ensureDeviceIdentity().catch(() => null);
          if (bridgeRegistry.getBridges().some((b) => b.authMode === 'ed25519')) {
            await syncMcpConfigAndConnect({ forceReconnect: true });
          }
        }
      }
      if (
        changedKeys.includes(PAIRED_BRIDGES_STORAGE_KEY) &&
        !hasMeaningfulPairedBridges(bridgeRegistry.getBridges())
      ) {
        await bridgeRegistry.load({ legacyBridgeSettings: bridgeState?.settings || null });
        renderPairedBridgesList();
        await syncMcpConfigAndConnect();
      }
      await renderCredentialSyncStatus();
    })().catch(() => {});
  });
}

els.toggleBridgeBtn.addEventListener('click', async () => {
  if (bridgeFormDirty) {
    await saveBridgeFormSettings();
  }
  const action =
    bridgeState?.status === 'connected' || bridgeState?.status === 'connecting'
      ? 'disconnect'
      : 'connect';
  const next = await sendBgAction(action);
  renderBridgeState(next);
});

els.reconnectBridgeBtn.addEventListener('click', async () => {
  if (bridgeFormDirty) {
    await saveBridgeFormSettings();
  }
  const next = await sendBgAction('reconnect');
  renderBridgeState(next);
  syncMcpConfigAndConnect({ forceReconnect: true });
});

els.reconnectMcpBtn.addEventListener('click', () => {
  mcpClient.reconnectAll();
});

els.toggleAddBridgeBtn.addEventListener('click', () => {
  if (els.addBridgePanel.classList.contains('hidden')) {
    openAddBridgeForm();
  } else {
    closeAddBridgeForm();
  }
});

els.cancelAddBridgeBtn.addEventListener('click', () => closeAddBridgeForm());
els.modePairBtn.addEventListener('click', () => setAddBridgeMode('pair'));
els.modeManualBtn.addEventListener('click', () => setAddBridgeMode('manual'));
els.manualBridgeUrl.addEventListener('input', updateManualUrlWarning);
els.completePairBtn.addEventListener('click', () => handleCompletePairing());
els.testSaveBridgeBtn.addEventListener('click', () => handleTestAndSaveManualBridge());

els.detachAllBtn.addEventListener('click', async () => {
  const next = await sendBgAction('detachAll');
  renderBridgeState(next);
});

// Connect persistent port to background service worker with auto-reconnect
let bgPort = null;
let bgPortReconnectTimer = null;

function connectBackgroundPort() {
  if (bgPortReconnectTimer !== null) {
    clearTimeout(bgPortReconnectTimer);
    bgPortReconnectTimer = null;
  }
  try {
    const port = chrome.runtime.connect({ name: 'pax-sidepanel' });
    bgPort = port;
    port.onMessage.addListener((msg) => {
      if (msg?.type === 'state') {
        renderBridgeState(msg.state);
      } else if (msg?.type === 'activeTab') {
        activeTabMeta = msg.tab || null;
        renderActiveTabChip();
      } else if (msg?.type === 'pickerState') {
        isPickingElement = Boolean(msg.active);
        renderPickerButton();
      } else if (msg?.type === 'elementPicked' && msg.element) {
        attachPickedElement(msg.element, { multi: Boolean(msg.multi) });
      } else if (msg?.type === 'pickerError' && msg.error) {
        isPickingElement = false;
        renderPickerButton();
        showBanner(msg.error, { level: 'warn' });
      } else if (msg?.type === 'micPermissionGranted' && pendingVoiceAfterMicGrant) {
        pendingVoiceAfterMicGrant = false;
        startVoiceSession();
      }
    });
    port.onDisconnect.addListener(() => {
      if (bgPort === port) {
        bgPort = null;
      }
      bgPortReconnectTimer = setTimeout(connectBackgroundPort, 1000);
    });
  } catch {
    bgPortReconnectTimer = setTimeout(connectBackgroundPort, 1500);
  }
}

window.addEventListener('beforeunload', () => {
  if (bgPortReconnectTimer !== null) {
    clearTimeout(bgPortReconnectTimer);
    bgPortReconnectTimer = null;
  }
  if (isPickingElement) {
    sendBgAction('stopElementPicker').catch(() => {});
  }
  micCapture.stop();
  playbackQueue.close();
  liveClient.close();
  mcpClient.close();
});

// Bootstrap: load persisted chat settings, timeline, and multi-bridge registry
(async () => {
  await Promise.all([loadChatSettings(), store.load(), ensureDeviceIdentity().catch(() => null)]);
  renderTimeline();
  updateVoiceUi();
  connectBackgroundPort();
  const state = await sendBgAction('getState').catch(() => null);
  await bridgeRegistry.load({ legacyBridgeSettings: state?.settings || null });
  if (state?.settings) {
    lastSyncedBgBridgeSettings = JSON.stringify({
      bridgeUrl: state.settings.bridgeUrl || '',
      httpUrl: state.settings.httpUrl || '',
      token: state.settings.token || '',
    });
    await bridgeRegistry.syncLocalPrimaryFromBridgeSettings(state.settings);
  }
  if (state) renderBridgeState(state);
  renderPairedBridgesList();
  await syncMcpConfigAndConnect();
  syncChatStatusBanner();
  renderCredentialSyncStatus().catch(() => {});
  const tabRes = await sendBgAction('getActiveTab').catch(() => null);
  if (tabRes?.tab) {
    activeTabMeta = tabRes.tab;
    renderActiveTabChip();
  }
})();
