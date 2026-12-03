import {
  McpSseClient,
  deriveBridgeHttpUrl,
  syncContextTurns,
} from './lib/mcp-client.js';
import { ConversationStore } from './lib/conversation-store.js';
import { renderMarkdownSafe } from './lib/markdown.js';
import {
  DEFAULT_TEXT_MODEL,
  formatActiveTabContextPrompt,
  runTurnBasedChat,
} from './lib/gemini-text-client.js';
import {
  DEFAULT_LIVE_MODEL,
  DEFAULT_LIVE_VOICE,
  LIVE_MODEL_PRESETS,
  GeminiLiveClient,
} from './lib/gemini-live-client.js';
import { MicCapture, PcmPlaybackQueue } from './audio/audio-io.js';

const CHAT_SETTINGS_STORAGE_KEY = 'paxSidePanelSettings';
const CHAT_SETTINGS_VERSION = 2;
const LEGACY_DEFAULT_TEXT_MODEL = 'gemini-2.5-flash';

const TEXT_SYSTEM_PROMPT = [
  'You are Pax, a crisp, helpful personal AI assistant running inside the user\'s Chrome Side Panel.',
  'You are connected to Pax Fleet Bridge MCP tools (browser automation, fleet agent dispatch, web search, memory, and skills).',
  'Use MCP tools whenever helpful to inspect pages, interact with the browser, search, or dispatch multi-step tasks to fleet agents.',
  'Keep responses clear, concise, and formatted cleanly with markdown when appropriate.',
].join('\n');

const VOICE_SYSTEM_PROMPT = [
  'You are Pax, a concise, natural voice assistant running inside the user\'s Chrome Side Panel with Pax Fleet Bridge MCP tools.',
  'Speaking style: keep every response crisp, direct, and conversational — designed to be spoken aloud.',
  'Never read markdown symbols, code fences, brackets, or raw URLs aloud unless asked.',
  'When a [Fleet update ...] message arrives, summarize the update naturally in one or two brief spoken sentences.',
].join('\n');

const els = {
  headerOrb: document.getElementById('headerOrb'),
  mcpDot: document.getElementById('mcpDot'),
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
  chatInput: document.getElementById('chatInput'),
  voiceBtn: document.getElementById('voiceBtn'),
  stopGenBtn: document.getElementById('stopGenBtn'),
  sendBtn: document.getElementById('sendBtn'),

  // Chat & voice settings
  geminiApiKey: document.getElementById('geminiApiKey'),
  textModel: document.getElementById('textModel'),
  liveModelSelect: document.getElementById('liveModelSelect'),
  liveModelCustom: document.getElementById('liveModelCustom'),
  customLiveModelWrap: document.getElementById('customLiveModelWrap'),
  voiceName: document.getElementById('voiceName'),
  memorySync: document.getElementById('memorySync'),
  saveChatSettingsBtn: document.getElementById('saveChatSettingsBtn'),
  chatSettingsSaved: document.getElementById('chatSettingsSaved'),

  // Bridge settings (full popup parity)
  bridgeStatusDot: document.getElementById('bridgeStatusDot'),
  bridgeStatusBadge: document.getElementById('bridgeStatusBadge'),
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
  mcpStatusText: document.getElementById('mcpStatusText'),
  reconnectMcpBtn: document.getElementById('reconnectMcpBtn'),
  detachAllBtn: document.getElementById('detachAllBtn'),
  attachedList: document.getElementById('attachedList'),
  metaStats: document.getElementById('metaStats'),
  logList: document.getElementById('logList'),
};

let bridgeState = null;
let bridgeFormDirty = false;
let activeTabMeta = null;
let includeActiveTab = false;
let isGeneratingText = false;
let textAbortController = null;
let pendingVoiceAfterMicGrant = false;
let isVoiceMuted = false;
let isVoiceSpeaking = false;

let chatSettingsDirty = false;
let chatSettingsAutoSaveTimer = null;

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
      const agent = msg.meta?.agent || 'fleet';
      const handle = msg.meta?.handle ? ` ${msg.meta.handle}` : '';
      title.textContent = `Fleet Update • ${agent}${handle}`;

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

async function flushTurnsToBridgeMemory(explicitTurns = null) {
  if (!chatSettings.memorySync) return;
  const turns = explicitTurns || store.getUnsyncedTurns();
  if (!turns || turns.length === 0) return;

  const httpUrl = getEffectiveBridgeHttpUrl();
  if (!httpUrl) return;

  const res = await syncContextTurns({
    httpUrl,
    token: getEffectiveBridgeToken(),
    sessionId: store.sessionId,
    turns,
    enabled: chatSettings.memorySync,
  });

  if (res.ok) {
    store.markTurnsSynced(turns.map((t) => t.id));
    await store.save();
  }
}

// ---------------------------------------------------------------------------
// Bridge MCP SSE Client
// ---------------------------------------------------------------------------
const mcpClient = new McpSseClient({
  onStatusChange: (mcpState) => renderMcpStatus(mcpState),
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
        links: update.links,
      },
    });
    store.save();

    if (liveClient.isActive) {
      liveClient.sendText(update.voiceText);
    }
  },
});

function renderMcpStatus(mcpState) {
  const status = mcpState?.status || 'disconnected';
  els.mcpDot.className = `dot dot-${status}`;
  els.mcpPill.title = mcpState?.lastError
    ? `MCP SSE (${status}): ${mcpState.lastError}`
    : `MCP SSE (${status}) — ${mcpState?.toolCount || 0} tools`;

  if (status === 'connected') {
    const srv = mcpState.serverName ? ` (${mcpState.serverName})` : '';
    els.mcpStatusText.textContent = `MCP SSE: connected${srv} • ${mcpState.toolCount} tools`;
  } else if (status === 'connecting') {
    els.mcpStatusText.textContent = `MCP SSE: connecting to ${mcpState.httpUrl}...`;
  } else if (mcpState?.lastError) {
    els.mcpStatusText.textContent = `MCP SSE: ${mcpState.lastError}`;
  } else {
    els.mcpStatusText.textContent = 'MCP SSE: disconnected';
  }
}

function syncMcpConfigAndConnect({ forceReconnect = false } = {}) {
  const httpUrl = getEffectiveBridgeHttpUrl();
  const token = getEffectiveBridgeToken();
  const incognito = !chatSettings.memorySync;

  const changed = mcpClient.updateConfig({ httpUrl, token, incognito });
  if (httpUrl && (forceReconnect || changed || mcpClient.status === 'disconnected')) {
    mcpClient.connect();
  }
}

// ---------------------------------------------------------------------------
// Active Tab Context Chip
// ---------------------------------------------------------------------------
function renderActiveTabChip() {
  els.includeTabBtn.classList.toggle('active', includeActiveTab);
  els.includeTabBtn.setAttribute('aria-pressed', String(includeActiveTab));
  els.activeTabLabel.textContent = formatShortTabLabel(activeTabMeta);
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

async function buildSystemPrompt({ voice = false } = {}) {
  const sections = [voice ? VOICE_SYSTEM_PROMPT : TEXT_SYSTEM_PROMPT];
  if (mcpClient.instructions) {
    sections.push(mcpClient.instructions);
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
      const result = await mcpClient.callTool(name, args);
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
    showBanner(`Voice error: ${err?.message || String(err)}`, { level: 'error' });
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
      store.addMessage({
        role: 'system',
        mode: 'system',
        text: `Live voice ended${detail}. Returned to text chat.`,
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

  showBanner('');
  isVoiceMuted = false;

  try {
    await playbackQueue.ensureStarted();
    await micCapture.start();
  } catch (err) {
    if (err?.code === 'MIC_PERMISSION_REQUIRED') {
      pendingVoiceAfterMicGrant = true;
      showBanner('Grant microphone access in the opened tab to start voice.', { level: 'warn' });
      chrome.tabs.create({
        url: chrome.runtime.getURL('sidepanel/mic-permission.html'),
        active: true,
      });
      return;
    }
    showBanner(`Microphone error: ${err?.message || String(err)}`, { level: 'error' });
    return;
  }

  try {
    const systemInstruction = await buildSystemPrompt({ voice: true });
    const historyTurns = store.toGeminiHistory({ maxTurns: 16 });

    await liveClient.connect({
      apiKey: chatSettings.geminiApiKey,
      model: chatSettings.liveModel,
      voiceName: chatSettings.voiceName,
      systemInstruction,
      tools: mcpClient.geminiTools,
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
    showBanner(`Could not start Live voice: ${err?.message || String(err)}`, { level: 'error' });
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

  showBanner('');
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

  try {
    const systemInstruction = await buildSystemPrompt({ voice: false });
    const result = await runTurnBasedChat({
      apiKey: chatSettings.geminiApiKey,
      model: chatSettings.textModel,
      systemInstruction,
      history: priorHistory,
      userMessage: text,
      tools: mcpClient.geminiTools,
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
          const toolRes = await mcpClient.callTool(name, args);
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
    await store.save();
    await flushTurnsToBridgeMemory([userMsg, assistantMsg]);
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
}

function autoResizeInput() {
  els.chatInput.style.height = 'auto';
  els.chatInput.style.height = `${Math.min(els.chatInput.scrollHeight, 120)}px`;
}

// ---------------------------------------------------------------------------
// Settings & Bridge Controls (Full Popup Parity)
// ---------------------------------------------------------------------------
async function loadChatSettings() {
  let needsMigrationSave = false;
  try {
    const stored = await chrome.storage.local.get(CHAT_SETTINGS_STORAGE_KEY);
    const saved = stored?.[CHAT_SETTINGS_STORAGE_KEY] || {};
    const savedVersion = Number(saved.settingsVersion || 0);
    let textModel =
      typeof saved.textModel === 'string' && saved.textModel.trim()
        ? saved.textModel.trim()
        : DEFAULT_TEXT_MODEL;

    // One-time upgrade from previous default (gemini-2.5-flash) to gemini-4-hydrogen
    if (savedVersion < CHAT_SETTINGS_VERSION && textModel === LEGACY_DEFAULT_TEXT_MODEL) {
      textModel = DEFAULT_TEXT_MODEL;
      needsMigrationSave = true;
    }

    chatSettings = {
      settingsVersion: CHAT_SETTINGS_VERSION,
      geminiApiKey: typeof saved.geminiApiKey === 'string' ? saved.geminiApiKey : '',
      textModel,
      liveModel:
        typeof saved.liveModel === 'string' && saved.liveModel.trim()
          ? saved.liveModel.trim()
          : DEFAULT_LIVE_MODEL,
      voiceName:
        typeof saved.voiceName === 'string' && saved.voiceName.trim()
          ? saved.voiceName.trim()
          : DEFAULT_LIVE_VOICE,
      memorySync: saved.memorySync !== false,
    };

    if (needsMigrationSave) {
      await chrome.storage.local.set({ [CHAT_SETTINGS_STORAGE_KEY]: chatSettings });
    }
  } catch {
    // Use defaults
  }

  chatSettingsDirty = false;
  els.geminiApiKey.value = chatSettings.geminiApiKey;
  els.textModel.value = chatSettings.textModel;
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
    showBanner('Add your Gemini API key in Bridge / Settings to start chatting or using voice.', {
      level: 'warn',
      actionLabel: 'Configure',
      onAction: () => switchTab('settings'),
    });
  }
}

async function saveChatSettings({ showIndicator = true } = {}) {
  if (chatSettingsAutoSaveTimer !== null) {
    clearTimeout(chatSettingsAutoSaveTimer);
    chatSettingsAutoSaveTimer = null;
  }
  chatSettingsDirty = false;

  const selectedLive =
    els.liveModelSelect.value === 'custom'
      ? els.liveModelCustom.value.trim() || DEFAULT_LIVE_MODEL
      : els.liveModelSelect.value;

  chatSettings = {
    settingsVersion: CHAT_SETTINGS_VERSION,
    geminiApiKey: els.geminiApiKey.value.trim(),
    textModel: els.textModel.value.trim() || DEFAULT_TEXT_MODEL,
    liveModel: selectedLive,
    voiceName: els.voiceName.value || DEFAULT_LIVE_VOICE,
    memorySync: Boolean(els.memorySync.checked),
  };

  await chrome.storage.local.set({ [CHAT_SETTINGS_STORAGE_KEY]: chatSettings });
  if (showIndicator) {
    els.chatSettingsSaved.classList.remove('hidden');
    setTimeout(() => els.chatSettingsSaved.classList.add('hidden'), 1800);
  }

  if (chatSettings.geminiApiKey) {
    showBanner('');
  }
  syncMcpConfigAndConnect();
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

  syncMcpConfigAndConnect();
}

async function saveBridgeFormSettings() {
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
  renderBridgeState(next);
  syncMcpConfigAndConnect({ forceReconnect: true });
}

// ---------------------------------------------------------------------------
// Event Wiring (strict MV3 CSP — zero inline handlers)
// ---------------------------------------------------------------------------
els.tabChatBtn.addEventListener('click', () => switchTab('chat'));
els.tabSettingsBtn.addEventListener('click', () => switchTab('settings'));

els.clearChatBtn.addEventListener('click', async () => {
  if (isGeneratingText && textAbortController) {
    textAbortController.abort();
  }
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

els.liveModelSelect.addEventListener('change', () => {
  const isCustom = els.liveModelSelect.value === 'custom';
  els.customLiveModelWrap.classList.toggle('hidden', !isCustom);
  scheduleChatSettingsAutoSave();
});

for (const input of [els.geminiApiKey, els.textModel, els.liveModelCustom]) {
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

els.saveBridgeBtn.addEventListener('click', () => {
  saveBridgeFormSettings();
});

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
  syncMcpConfigAndConnect({ forceReconnect: true });
});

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
  micCapture.stop();
  playbackQueue.close();
  liveClient.close();
  mcpClient.close();
});

// Bootstrap: load persisted chat settings & timeline before opening background/MCP streams
(async () => {
  await Promise.all([loadChatSettings(), store.load()]);
  renderTimeline();
  updateVoiceUi();
  connectBackgroundPort();
  const state = await sendBgAction('getState').catch(() => null);
  if (state) renderBridgeState(state);
  const tabRes = await sendBgAction('getActiveTab').catch(() => null);
  if (tabRes?.tab) {
    activeTabMeta = tabRes.tab;
    renderActiveTabChip();
  }
})();
