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
import { ClientVadGate } from './lib/client-vad-gate.js';
import {
  PLATFORM_AUTH_STORAGE_KEY,
  deletePlatformAccount,
  fetchPlatformUsageSummary,
  unlockPlatformStage2,
  mintPlatformEphemeralToken,
  normalizePlatformBaseUrl,
  reportPlatformLiveUsage,
  resolveVoiceAuthMode,
  signInPlatformEmail,
  signOutPlatform,
  signUpPlatformEmail,
} from './lib/platform-auth-client.js';
import {
  applyBridgeUpdate,
  cancelBridgeSession,
  clearBridgeMemory,
  dispatchBridgeJob,
  exportBridgeMemory,
  fetchBridgeAgents,
  fetchBridgeConfig,
  fetchBridgeSessionDetail,
  fetchBridgeSessions,
  fetchBridgeUpdateStatus,
  mergeMultiBridgeSessions,
  parseChatGptExportJson,
  patchBridgeConfig,
  resetBridgeConfig,
  resolveTextChatRoute,
  streamBridgeChat,
  uploadBridgeAttachment,
} from './lib/bridge-chat-client.js';
import {
  MAX_ATTACHMENT_BYTES,
  MAX_CLOUD_INLINE_BYTES,
  MAX_STAGED_ATTACHMENTS,
  buildCloudAttachmentParts,
  buildStagedAttachment,
  buildStagedAttachmentFromDataUrl,
  extractFilesFromClipboard,
  extractFilesFromDataTransfer,
  formatBytes,
  isVideoMime,
  prepareLiveImageFrame,
  toPersistedAttachmentSummary,
} from './lib/attachment-utils.js';
import {
  ScreenRecorder,
  formatRecordingDuration,
} from './lib/screen-recorder.js';
import { MicCapture, PcmPlaybackQueue } from './audio/audio-io.js';

const TEXT_MODELS_CACHE_KEY = 'paxAvailableTextModels';
const CHAT_SETTINGS_VERSION = 4;
const LEGACY_DEFAULT_TEXT_MODEL = 'gemini-2.5-flash';
const LEGACY_DEFAULT_LIVE_MODEL = 'gemini-3.1-flash-live-preview';
const DEFAULT_QUICK_PROMPTS = Object.freeze([
  'Summarize this page',
  'Check fleet status',
  'Explain selected component',
]);
const USAGE_RING_CIRCUMFERENCE = 2 * Math.PI * 18;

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
  incognitoHeaderBadge: document.getElementById('incognitoHeaderBadge'),
  routePill: document.getElementById('routePill'),
  routeDot: document.getElementById('routeDot'),
  routePillLabel: document.getElementById('routePillLabel'),
  mcpDot: document.getElementById('mcpDot'),
  mcpPillLabel: document.getElementById('mcpPillLabel'),
  wsDot: document.getElementById('wsDot'),
  mcpPill: document.getElementById('mcpPill'),
  wsPill: document.getElementById('wsPill'),

  tabChatBtn: document.getElementById('tabChatBtn'),
  tabActivityBtn: document.getElementById('tabActivityBtn'),
  activityTabBadge: document.getElementById('activityTabBadge'),
  tabSettingsBtn: document.getElementById('tabSettingsBtn'),
  clearChatBtn: document.getElementById('clearChatBtn'),
  chatTab: document.getElementById('chatTab'),
  dropZoneOverlay: document.getElementById('dropZoneOverlay'),
  activityTab: document.getElementById('activityTab'),
  settingsTab: document.getElementById('settingsTab'),

  sessionsTopBar: document.getElementById('sessionsTopBar'),
  topBridgesList: document.getElementById('topBridgesList'),
  topPairBridgeBtn: document.getElementById('topPairBridgeBtn'),
  topSessionsSection: document.getElementById('topSessionsSection'),
  toggleTopSessionsBtn: document.getElementById('toggleTopSessionsBtn'),
  topSessionsRunningBadge: document.getElementById('topSessionsRunningBadge'),
  topSessionsChevron: document.getElementById('topSessionsChevron'),
  openActivityFromTopBtn: document.getElementById('openActivityFromTopBtn'),
  topSessionsList: document.getElementById('topSessionsList'),

  activitySummaryText: document.getElementById('activitySummaryText'),
  toggleDispatchFormBtn: document.getElementById('toggleDispatchFormBtn'),
  refreshSessionsBtn: document.getElementById('refreshSessionsBtn'),
  dispatchJobForm: document.getElementById('dispatchJobForm'),
  cancelDispatchFormBtn: document.getElementById('cancelDispatchFormBtn'),
  dispatchBridgeSelect: document.getElementById('dispatchBridgeSelect'),
  dispatchAgentSelect: document.getElementById('dispatchAgentSelect'),
  dispatchWorkdirInput: document.getElementById('dispatchWorkdirInput'),
  dispatchPromptInput: document.getElementById('dispatchPromptInput'),
  dispatchAttachBtn: document.getElementById('dispatchAttachBtn'),
  dispatchRecordScreenBtn: document.getElementById('dispatchRecordScreenBtn'),
  dispatchFileInput: document.getElementById('dispatchFileInput'),
  dispatchAttachmentsList: document.getElementById('dispatchAttachmentsList'),
  dispatchJobStatus: document.getElementById('dispatchJobStatus'),
  submitDispatchJobBtn: document.getElementById('submitDispatchJobBtn'),
  activityFilterAllBtn: document.getElementById('activityFilterAllBtn'),
  activityFilterRunningBtn: document.getElementById('activityFilterRunningBtn'),
  activityFilterDoneBtn: document.getElementById('activityFilterDoneBtn'),
  activitySessionsList: document.getElementById('activitySessionsList'),

  sessionDetailPanel: document.getElementById('sessionDetailPanel'),
  sessionDetailTitle: document.getElementById('sessionDetailTitle'),
  sessionDetailStatus: document.getElementById('sessionDetailStatus'),
  closeSessionDetailBtn: document.getElementById('closeSessionDetailBtn'),
  sessionDetailMeta: document.getElementById('sessionDetailMeta'),
  sessionDetailStep: document.getElementById('sessionDetailStep'),
  refreshSessionDetailBtn: document.getElementById('refreshSessionDetailBtn'),
  copySessionOutputBtn: document.getElementById('copySessionOutputBtn'),
  cancelSessionDetailBtn: document.getElementById('cancelSessionDetailBtn'),
  sessionDetailOutput: document.getElementById('sessionDetailOutput'),

  chatBanner: document.getElementById('chatBanner'),
  timeline: document.getElementById('timeline'),
  quickPromptsBar: document.getElementById('quickPromptsBar'),
  voiceStrip: document.getElementById('voiceStrip'),
  voiceOrb: document.getElementById('voiceOrb'),
  voiceStateLabel: document.getElementById('voiceStateLabel'),
  voiceModelLabel: document.getElementById('voiceModelLabel'),
  muteVoiceBtn: document.getElementById('muteVoiceBtn'),
  endVoiceBtn: document.getElementById('endVoiceBtn'),

  recordingStrip: document.getElementById('recordingStrip'),
  recordingStateLabel: document.getElementById('recordingStateLabel'),
  recordingMetaLabel: document.getElementById('recordingMetaLabel'),
  toggleRecMicBtn: document.getElementById('toggleRecMicBtn'),
  toggleRecDrawBtn: document.getElementById('toggleRecDrawBtn'),
  cancelRecordingBtn: document.getElementById('cancelRecordingBtn'),
  stopRecordingBtn: document.getElementById('stopRecordingBtn'),

  includeTabBtn: document.getElementById('includeTabBtn'),
  activeTabLabel: document.getElementById('activeTabLabel'),
  pickElementBtn: document.getElementById('pickElementBtn'),
  pickElementLabel: document.getElementById('pickElementLabel'),
  recordScreenChipBtn: document.getElementById('recordScreenChipBtn'),
  recordScreenChipLabel: document.getElementById('recordScreenChipLabel'),
  annotatePageBtn: document.getElementById('annotatePageBtn'),
  annotatePageLabel: document.getElementById('annotatePageLabel'),
  pickedElementsBar: document.getElementById('pickedElementsBar'),
  pickedElementsList: document.getElementById('pickedElementsList'),
  clearPickedElementsBtn: document.getElementById('clearPickedElementsBtn'),
  pickedElementPreview: document.getElementById('pickedElementPreview'),
  syncChatGptBtn: document.getElementById('syncChatGptBtn'),
  syncChatGptLabel: document.getElementById('syncChatGptLabel'),
  stagedAttachmentsBar: document.getElementById('stagedAttachmentsBar'),
  stagedAttachmentsList: document.getElementById('stagedAttachmentsList'),
  clearAttachmentsBtn: document.getElementById('clearAttachmentsBtn'),
  attachBtn: document.getElementById('attachBtn'),
  attachMenu: document.getElementById('attachMenu'),
  attachFilesMenuBtn: document.getElementById('attachFilesMenuBtn'),
  captureTabMenuBtn: document.getElementById('captureTabMenuBtn'),
  recordScreenMenuBtn: document.getElementById('recordScreenMenuBtn'),
  annotatePageMenuBtn: document.getElementById('annotatePageMenuBtn'),
  fileUploadInput: document.getElementById('fileUploadInput'),
  chatInput: document.getElementById('chatInput'),
  voiceBtn: document.getElementById('voiceBtn'),
  stopGenBtn: document.getElementById('stopGenBtn'),
  sendBtn: document.getElementById('sendBtn'),

  // Account & AI provider settings
  authModeManagedBtn: document.getElementById('authModeManagedBtn'),
  authModeByokBtn: document.getElementById('authModeByokBtn'),
  managedCloudPane: document.getElementById('managedCloudPane'),
  byokProviderPane: document.getElementById('byokProviderPane'),
  platformBaseUrl: document.getElementById('platformBaseUrl'),
  platformSignedOutForm: document.getElementById('platformSignedOutForm'),
  platformSignInTabBtn: document.getElementById('platformSignInTabBtn'),
  platformSignUpTabBtn: document.getElementById('platformSignUpTabBtn'),
  platformNameWrap: document.getElementById('platformNameWrap'),
  platformNameInput: document.getElementById('platformNameInput'),
  platformEmailInput: document.getElementById('platformEmailInput'),
  platformPasswordInput: document.getElementById('platformPasswordInput'),
  platformAuthStatus: document.getElementById('platformAuthStatus'),
  platformAuthSubmitBtn: document.getElementById('platformAuthSubmitBtn'),
  platformSignedInCard: document.getElementById('platformSignedInCard'),
  platformUsageRingFill: document.getElementById('platformUsageRingFill'),
  platformUsagePercent: document.getElementById('platformUsagePercent'),
  platformUserEmail: document.getElementById('platformUserEmail'),
  platformTierBadge: document.getElementById('platformTierBadge'),
  platformUsageReset: document.getElementById('platformUsageReset'),
  platformUsageStatus: document.getElementById('platformUsageStatus'),
  platformBillingBtn: document.getElementById('platformBillingBtn'),
  platformRefreshUsageBtn: document.getElementById('platformRefreshUsageBtn'),
  platformSignOutBtn: document.getElementById('platformSignOutBtn'),
  platformDeleteAccountBtn: document.getElementById('platformDeleteAccountBtn'),
  platformDeleteConfirmBox: document.getElementById('platformDeleteConfirmBox'),
  platformDeleteConfirmBtn: document.getElementById('platformDeleteConfirmBtn'),
  platformDeleteCancelBtn: document.getElementById('platformDeleteCancelBtn'),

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
  previewVoiceBtn: document.getElementById('previewVoiceBtn'),
  voicePreviewHint: document.getElementById('voicePreviewHint'),
  bargeInEnabled: document.getElementById('bargeInEnabled'),
  liveTranscription: document.getElementById('liveTranscription'),
  clientVadEnabled: document.getElementById('clientVadEnabled'),
  memorySync: document.getElementById('memorySync'),
  incognitoMode: document.getElementById('incognitoMode'),
  localHistoryStats: document.getElementById('localHistoryStats'),
  clearLocalHistoryBtn: document.getElementById('clearLocalHistoryBtn'),
  pairedBridgeMemorySection: document.getElementById('pairedBridgeMemorySection'),
  bridgeMemoryStatus: document.getElementById('bridgeMemoryStatus'),
  exportBridgeMemoryBtn: document.getElementById('exportBridgeMemoryBtn'),
  clearBridgeMemoryBtn: document.getElementById('clearBridgeMemoryBtn'),
  deviceEd25519Value: document.getElementById('deviceEd25519Value'),
  copyDeviceIdBtn: document.getElementById('copyDeviceIdBtn'),
  saveChatSettingsBtn: document.getElementById('saveChatSettingsBtn'),
  chatSettingsSaved: document.getElementById('chatSettingsSaved'),

  // Connected machines & tucked Machine Admin
  standaloneBanner: document.getElementById('standaloneBanner'),
  pairedBridgesSummary: document.getElementById('pairedBridgesSummary'),
  pairedBridgesList: document.getElementById('pairedBridgesList'),
  toggleAddBridgeBtn: document.getElementById('toggleAddBridgeBtn'),
  machineAdminPanel: document.getElementById('machineAdminPanel'),
  machineAdminTitle: document.getElementById('machineAdminTitle'),
  closeMachineAdminBtn: document.getElementById('closeMachineAdminBtn'),
  machineAdminMeta: document.getElementById('machineAdminMeta'),
  machineAdminAgents: document.getElementById('machineAdminAgents'),
  machineConfigReloadBtn: document.getElementById('machineConfigReloadBtn'),
  machineConfigResetBtn: document.getElementById('machineConfigResetBtn'),
  machineConfigStatus: document.getElementById('machineConfigStatus'),
  machineConfigList: document.getElementById('machineConfigList'),
  machineUpdateCheckBtn: document.getElementById('machineUpdateCheckBtn'),
  machineUpdateInfo: document.getElementById('machineUpdateInfo'),
  machineUpdateApplyBtn: document.getElementById('machineUpdateApplyBtn'),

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

  // Browser context, routing & local automation
  textRouteStatusBadge: document.getElementById('textRouteStatusBadge'),
  textRouteStatusText: document.getElementById('textRouteStatusText'),
  textRoutingModeSelect: document.getElementById('textRoutingModeSelect'),
  attachActiveTabDefault: document.getElementById('attachActiveTabDefault'),
  importChatGptArchiveBtn: document.getElementById('importChatGptArchiveBtn'),
  importChatGptArchiveInput: document.getElementById('importChatGptArchiveInput'),
  importChatGptStatus: document.getElementById('importChatGptStatus'),
  localAutomationDetails: document.getElementById('localAutomationDetails'),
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

  // Appearance, quick prompts, credential sync & diagnostics
  themeSelect: document.getElementById('themeSelect'),
  quickPromptsList: document.getElementById('quickPromptsList'),
  quickPromptInput: document.getElementById('quickPromptInput'),
  addQuickPromptBtn: document.getElementById('addQuickPromptBtn'),
  credentialSyncEnabled: document.getElementById('credentialSyncEnabled'),
  credentialSyncBadge: document.getElementById('credentialSyncBadge'),
  credentialSyncStatus: document.getElementById('credentialSyncStatus'),
  exportBackupBtn: document.getElementById('exportBackupBtn'),
  restoreBackupBtn: document.getElementById('restoreBackupBtn'),
  restoreBackupInput: document.getElementById('restoreBackupInput'),
  backupStatusText: document.getElementById('backupStatusText'),
  exportDiagnosticsBtn: document.getElementById('exportDiagnosticsBtn'),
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
  authMode: 'byok',
  platformBaseUrl: '',
  geminiApiKey: '',
  textModel: DEFAULT_TEXT_MODEL,
  liveModel: DEFAULT_LIVE_MODEL,
  voiceName: DEFAULT_LIVE_VOICE,
  textRoutingMode: 'bridge-first',
  attachActiveTabDefault: false,
  bargeInEnabled: true,
  liveTranscription: true,
  clientVadEnabled: true,
  incognitoMode: false,
  memorySync: true,
  theme: 'system',
  quickPrompts: [...DEFAULT_QUICK_PROMPTS],
};

let platformSession = null;
let platformUsage = null;
let platformAuthFormMode = 'signin';
let activeManagedVoiceMeta = null;
let voiceInputSamplesSent = 0;
let voiceOutputBase64Bytes = 0;
let activeAdminBridgeId = null;
const bridgeConversationIds = new Map();
const vadGate = new ClientVadGate({ enabled: true });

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

let activeTabName = 'chat';
let activeTextThinkingLabel = '';
let activeLocalChatSession = null;
let fleetSessionsState = { sessions: [], runningCount: 0, totalCount: 0, loading: false, lastError: '' };
let topSessionsCollapsed = false;
let activityFilter = 'all';
let selectedSessionRef = null;
let selectedSessionDetail = null;
let sessionsPollTimer = null;
let stagedAttachments = [];
let dispatchAttachments = [];
let chatDragDepth = 0;

function closeAttachMenu() {
  els.attachMenu?.classList.add('hidden');
  els.attachBtn?.setAttribute('aria-expanded', 'false');
}

function getFileBadgeLabel(name, mimeType) {
  const base = String(name || '').trim();
  const dot = base.lastIndexOf('.');
  if (dot !== -1 && dot < base.length - 1) {
    return base.slice(dot + 1, dot + 6).toUpperCase();
  }
  const cleanMime = String(mimeType || '').split(';')[0].trim().toLowerCase();
  if (cleanMime === 'application/pdf') return 'PDF';
  if (cleanMime.startsWith('text/')) return 'TXT';
  if (cleanMime.startsWith('audio/')) return 'AUD';
  if (cleanMime.startsWith('video/')) return 'VID';
  return 'FILE';
}

function renderAttachmentTray(listEl, items, onRemove) {
  if (!listEl) return;
  listEl.textContent = '';
  for (const att of items) {
    const chip = document.createElement('div');
    chip.className = 'staged-att-chip';
    chip.title = `${att.name} (${att.mimeType}, ${formatBytes(att.sizeBytes)})`;

    if ((att.isImage || att.isVideo) && att.thumbDataUrl) {
      if (att.isVideo) {
        const thumbWrap = document.createElement('span');
        thumbWrap.className = 'staged-att-thumb-wrap';
        const img = document.createElement('img');
        img.className = 'staged-att-thumb';
        img.src = att.thumbDataUrl;
        img.alt = att.name;
        const badge = document.createElement('span');
        badge.className = 'staged-att-video-tag';
        badge.textContent = 'VID';
        thumbWrap.append(img, badge);
        chip.appendChild(thumbWrap);
      } else {
        const img = document.createElement('img');
        img.className = 'staged-att-thumb';
        img.src = att.thumbDataUrl;
        img.alt = att.name;
        chip.appendChild(img);
      }
    } else {
      const icon = document.createElement('span');
      icon.className = 'staged-att-icon';
      icon.textContent = getFileBadgeLabel(att.name, att.mimeType);
      chip.appendChild(icon);
    }

    const meta = document.createElement('div');
    meta.className = 'staged-att-meta';
    const nameSpan = document.createElement('span');
    nameSpan.className = 'staged-att-name';
    nameSpan.textContent = att.name;
    const sizeSpan = document.createElement('span');
    sizeSpan.className = 'staged-att-size';
    sizeSpan.textContent = att.durationMs
      ? `${formatRecordingDuration(att.durationMs)} · ${formatBytes(att.sizeBytes)}`
      : formatBytes(att.sizeBytes);
    meta.append(nameSpan, sizeSpan);

    const removeBtn = document.createElement('button');
    removeBtn.type = 'button';
    removeBtn.className = 'staged-att-remove';
    removeBtn.setAttribute('aria-label', `Remove ${att.name}`);
    removeBtn.textContent = '×';
    removeBtn.addEventListener('click', () => onRemove(att.id));

    chip.append(meta, removeBtn);
    listEl.appendChild(chip);
  }
}

function renderStagedAttachments() {
  if (!els.stagedAttachmentsBar || !els.stagedAttachmentsList) return;
  const hasItems = stagedAttachments.length > 0;
  els.stagedAttachmentsBar.classList.toggle('hidden', !hasItems);
  renderAttachmentTray(els.stagedAttachmentsList, stagedAttachments, (id) => {
    stagedAttachments = stagedAttachments.filter((a) => a.id !== id);
    renderStagedAttachments();
  });
}

function renderDispatchAttachments() {
  renderAttachmentTray(els.dispatchAttachmentsList, dispatchAttachments, (id) => {
    dispatchAttachments = dispatchAttachments.filter((a) => a.id !== id);
    renderDispatchAttachments();
  });
}

async function stageAttachmentEntries(entries, target = 'chat') {
  const list = target === 'dispatch' ? dispatchAttachments : stagedAttachments;
  const errors = [];
  for (const entry of Array.isArray(entries) ? entries : []) {
    if (list.length >= MAX_STAGED_ATTACHMENTS) {
      errors.push(`Up to ${MAX_STAGED_ATTACHMENTS} files can be attached per message.`);
      break;
    }
    try {
      const staged = await buildStagedAttachment(entry);
      list.push(staged);
    } catch (err) {
      errors.push(err?.message || String(err));
    }
  }
  if (target === 'dispatch') {
    renderDispatchAttachments();
    if (errors.length > 0) setFormStatus(els.dispatchJobStatus, errors[0], 'err');
  } else {
    renderStagedAttachments();
    if (errors.length > 0) showBanner(errors[0], { level: 'warn' });
  }
}

async function captureVisibleTabScreenshot() {
  closeAttachMenu();
  if (stagedAttachments.length >= MAX_STAGED_ATTACHMENTS) {
    showBanner(`Up to ${MAX_STAGED_ATTACHMENTS} files can be attached per message.`, { level: 'warn' });
    return;
  }
  try {
    const dataUrl = await new Promise((resolve, reject) => {
      chrome.tabs.captureVisibleTab(null, { format: 'png' }, (url) => {
        if (chrome.runtime.lastError) {
          reject(new Error(chrome.runtime.lastError.message));
          return;
        }
        resolve(url);
      });
    });
    const tabTitle = (activeTabMeta?.title || 'tab')
      .toLowerCase()
      .replace(/[^a-z0-9]+/g, '-')
      .replace(/^-+|-+$/g, '')
      .slice(0, 32);
    const staged = await buildStagedAttachmentFromDataUrl(dataUrl, {
      name: `${tabTitle || 'tab'}-screenshot.png`,
    });
    stagedAttachments.push(staged);
    renderStagedAttachments();
    els.chatInput?.focus();
  } catch (err) {
    showBanner(
      `Could not capture tab screenshot: ${err?.message || String(err)} (chrome:// pages cannot be captured).`,
      { level: 'warn' }
    );
  }
}

let isAnnotatingPage = false;
let annotatorStartedDuringRecording = false;
let pendingMicGrantForRecording = false;

function openMicPermissionTabForRecording() {
  pendingMicGrantForRecording = true;
  chrome.tabs.create({
    url: chrome.runtime.getURL('sidepanel/mic-permission.html'),
    active: true,
  });
}

function renderAnnotatorButton() {
  if (els.annotatePageBtn) {
    els.annotatePageBtn.setAttribute('aria-pressed', isAnnotatingPage ? 'true' : 'false');
  }
  if (els.annotatePageLabel) {
    els.annotatePageLabel.textContent = isAnnotatingPage ? 'Drawing...' : 'Draw';
  }
  if (els.annotatePageMenuBtn) {
    els.annotatePageMenuBtn.textContent = isAnnotatingPage
      ? 'Close drawing overlay'
      : 'Draw on active tab';
  }
  if (els.toggleRecDrawBtn) {
    els.toggleRecDrawBtn.textContent = isAnnotatingPage ? 'Drawing' : 'Draw';
    els.toggleRecDrawBtn.classList.toggle('btn-rec-active', isAnnotatingPage);
  }
}

async function togglePageAnnotator({ fromRecording = false } = {}) {
  closeAttachMenu();
  const res = await sendBgAction('togglePageAnnotator').catch((err) => ({
    ok: false,
    error: err?.message || String(err),
  }));
  if (!res?.ok) {
    isAnnotatingPage = false;
    annotatorStartedDuringRecording = false;
    renderAnnotatorButton();
    if (res?.error) {
      showBanner(res.error, { level: 'warn' });
    }
    return;
  }
  isAnnotatingPage = Boolean(res.active);
  annotatorStartedDuringRecording = Boolean(fromRecording && isAnnotatingPage);
  renderAnnotatorButton();
}

function cleanupRecordingAnnotatorIfNeeded() {
  if (annotatorStartedDuringRecording && isAnnotatingPage) {
    annotatorStartedDuringRecording = false;
    isAnnotatingPage = false;
    renderAnnotatorButton();
    sendBgAction('stopPageAnnotator').catch(() => {});
  } else {
    annotatorStartedDuringRecording = false;
  }
}

function updateRecordingUi(progress = screenRecorder.getProgress()) {
  const state = progress?.state || screenRecorder.state;
  const isActive = state !== 'idle';
  const isRecording = state === 'recording';
  const isStarting = state === 'starting';
  const isStopping = state === 'stopping';
  const target = progress?.target || screenRecorder.target || 'chat';
  const elapsedLabel = formatRecordingDuration(progress?.elapsedMs || 0);
  const sizeLabel = formatBytes(progress?.bytesRecorded || 0);
  const maxLabel = formatBytes(progress?.maxBytes || MAX_ATTACHMENT_BYTES);
  const micStatus = progress?.micStatus || screenRecorder.micStatus || 'off';
  const micLabel =
    micStatus === 'active'
      ? 'Mic'
      : micStatus === 'muted'
        ? 'Mic muted'
        : micStatus === 'permission_required'
          ? 'Mic blocked'
          : 'No mic';

  if (els.recordingStrip) {
    els.recordingStrip.classList.toggle('hidden', !isActive);
  }
  if (els.recordingStateLabel) {
    if (isStarting) {
      els.recordingStateLabel.textContent = 'Choose screen, window, or tab...';
    } else if (isStopping) {
      els.recordingStateLabel.textContent = 'Finalizing recording...';
    } else {
      els.recordingStateLabel.textContent =
        target === 'dispatch' ? 'Recording for Dispatch...' : 'Recording screen...';
    }
  }
  if (els.recordingMetaLabel) {
    els.recordingMetaLabel.textContent = isStarting
      ? 'Waiting for Chrome screen picker...'
      : `${elapsedLabel} · ${micLabel} · ${sizeLabel} / ${maxLabel}`;
  }
  if (els.toggleRecMicBtn) {
    els.toggleRecMicBtn.classList.toggle('btn-rec-active', micStatus === 'active');
    els.toggleRecMicBtn.classList.toggle('btn-rec-muted', micStatus === 'muted');
    if (micStatus === 'active') {
      els.toggleRecMicBtn.textContent = 'Mic On';
      els.toggleRecMicBtn.disabled = isStarting || isStopping;
      els.toggleRecMicBtn.title = 'Mute microphone narration';
    } else if (micStatus === 'muted') {
      els.toggleRecMicBtn.textContent = 'Mic Off';
      els.toggleRecMicBtn.disabled = isStarting || isStopping;
      els.toggleRecMicBtn.title = 'Unmute microphone narration';
    } else if (micStatus === 'permission_required') {
      els.toggleRecMicBtn.textContent = 'Enable Mic';
      els.toggleRecMicBtn.disabled = isStarting || isStopping;
      els.toggleRecMicBtn.title = 'Grant microphone permission in Chrome for voice narration';
    } else {
      els.toggleRecMicBtn.textContent = 'No Mic';
      els.toggleRecMicBtn.disabled = true;
      els.toggleRecMicBtn.title = 'No microphone available';
    }
  }
  if (els.stopRecordingBtn) {
    els.stopRecordingBtn.disabled = isStarting || isStopping;
  }
  if (els.recordScreenChipBtn) {
    els.recordScreenChipBtn.setAttribute('aria-pressed', isActive ? 'true' : 'false');
  }
  if (els.recordScreenChipLabel) {
    if (isRecording) {
      els.recordScreenChipLabel.textContent = `Stop ${elapsedLabel}`;
    } else if (isStarting) {
      els.recordScreenChipLabel.textContent = 'Choosing...';
    } else if (isStopping) {
      els.recordScreenChipLabel.textContent = 'Saving...';
    } else {
      els.recordScreenChipLabel.textContent = 'Record screen';
    }
  }
  if (els.recordScreenMenuBtn) {
    els.recordScreenMenuBtn.textContent = isRecording
      ? 'Stop recording & attach'
      : 'Record screen / tab (with mic)';
  }
  if (els.dispatchRecordScreenBtn) {
    els.dispatchRecordScreenBtn.textContent =
      isRecording && target === 'dispatch' ? `Stop (${elapsedLabel})` : 'Record screen';
  }
  renderAnnotatorButton();
}

async function handleCompletedScreenRecording(recording) {
  cleanupRecordingAnnotatorIfNeeded();
  if (!recording) return;
  const target = recording.target === 'dispatch' ? 'dispatch' : 'chat';
  const list = target === 'dispatch' ? dispatchAttachments : stagedAttachments;
  if (list.length >= MAX_STAGED_ATTACHMENTS) {
    const msg = `Up to ${MAX_STAGED_ATTACHMENTS} files can be attached per message.`;
    if (target === 'dispatch') setFormStatus(els.dispatchJobStatus, msg, 'err');
    else showBanner(msg, { level: 'warn' });
    return;
  }

  try {
    const staged = await buildStagedAttachment({
      bytes: recording.bytes,
      name: recording.name,
      mimeType: recording.mimeType,
      durationMs: recording.durationMs,
    });
    list.push(staged);
    if (target === 'dispatch') {
      renderDispatchAttachments();
      if (recording.stopReason === 'size_limit') {
        setFormStatus(
          els.dispatchJobStatus,
          `Recording reached the ${formatBytes(MAX_ATTACHMENT_BYTES)} cap and was attached (${staged.name}).`,
          'ok'
        );
      } else {
        setFormStatus(
          els.dispatchJobStatus,
          `Attached ${staged.name} (${formatBytes(staged.sizeBytes)}).`,
          'ok'
        );
      }
      els.dispatchPromptInput?.focus();
      return;
    }

    renderStagedAttachments();
    const activeRoute = updateTextRouteStatus();
    if (recording.stopReason === 'size_limit') {
      showBanner(
        `Screen recording reached the ${formatBytes(MAX_ATTACHMENT_BYTES)} limit and was attached automatically (${staged.name}).`,
        { level: 'warn' }
      );
    } else if (recording.stopReason === 'duration_limit') {
      showBanner(
        `Screen recording reached the 5-minute limit and was attached automatically (${staged.name}).`,
        { level: 'warn' }
      );
    } else if (activeRoute.route === 'cloud' && staged.sizeBytes > MAX_CLOUD_INLINE_BYTES) {
      showBanner(
        `${staged.name} (${formatBytes(staged.sizeBytes)}) exceeds the ${formatBytes(MAX_CLOUD_INLINE_BYTES)} Cloud inline limit — pair a Pax Bridge for clips up to ${formatBytes(MAX_ATTACHMENT_BYTES)} or record a shorter clip.`,
        { level: 'warn' }
      );
    }
    els.chatInput?.focus();
  } catch (err) {
    const msg = `Could not stage screen recording: ${err?.message || String(err)}`;
    if (target === 'dispatch') setFormStatus(els.dispatchJobStatus, msg, 'err');
    else showBanner(msg, { level: 'warn' });
  }
}

const screenRecorder = new ScreenRecorder({
  onStateChange: (_state, progress) => updateRecordingUi(progress),
  onProgress: (progress) => updateRecordingUi(progress),
  onComplete: (recording) => handleCompletedScreenRecording(recording),
  onCancel: () => {
    cleanupRecordingAnnotatorIfNeeded();
    updateRecordingUi();
  },
  onError: (err) => {
    cleanupRecordingAnnotatorIfNeeded();
    updateRecordingUi();
    showBanner(`Screen recording failed: ${err?.message || String(err)}`, { level: 'warn' });
  },
});

async function startOrStopScreenRecording(target = 'chat') {
  closeAttachMenu();
  if (screenRecorder.isRecording) {
    await screenRecorder.stop('user').catch(() => {});
    return;
  }
  if (screenRecorder.isActive) {
    return;
  }
  const list = target === 'dispatch' ? dispatchAttachments : stagedAttachments;
  if (list.length >= MAX_STAGED_ATTACHMENTS) {
    const msg = `Up to ${MAX_STAGED_ATTACHMENTS} files can be attached per message.`;
    if (target === 'dispatch') setFormStatus(els.dispatchJobStatus, msg, 'err');
    else showBanner(msg, { level: 'warn' });
    return;
  }

  try {
    const startInfo = await screenRecorder.start({
      target,
      includeAudio: true,
      includeMic: true,
    });
    if (startInfo?.micStatus === 'permission_required') {
      showBanner('Recording screen without microphone — grant mic access to narrate recordings.', {
        level: 'warn',
        actionLabel: 'Enable Mic',
        onAction: () => openMicPermissionTabForRecording(),
      });
    }
  } catch (err) {
    updateRecordingUi();
    if (err?.code === 'cancelled') return;
    const msg = `Could not start screen recording: ${err?.message || String(err)}`;
    if (target === 'dispatch') setFormStatus(els.dispatchJobStatus, msg, 'err');
    else showBanner(msg, { level: 'warn' });
  }
}

async function uploadAttachmentsToBridge(bridge, attachments, authSigner) {
  const uploaded = [];
  for (const att of attachments) {
    const rec = await uploadBridgeAttachment(
      bridge,
      {
        bytes: att.bytes,
        filename: att.name,
        mimeType: att.mimeType,
        ephemeral: Boolean(chatSettings.incognitoMode),
      },
      {
        incognito: Boolean(chatSettings.incognitoMode),
        authSigner,
      }
    );
    uploaded.push({ id: rec.id, filename: rec.filename, path: rec.path });
  }
  return uploaded;
}

function renderIncognitoBadge() {
  if (!els.incognitoHeaderBadge) return;
  els.incognitoHeaderBadge.classList.toggle('hidden', !chatSettings.incognitoMode);
}

function switchTab(name) {
  const prevTab = activeTabName;
  activeTabName = name === 'activity' || name === 'settings' ? name : 'chat';
  if (prevTab === 'settings' && activeTabName !== 'settings') {
    if (chatSettingsDirty) {
      saveChatSettings({ showIndicator: false });
    }
    if (bridgeFormDirty) {
      saveBridgeFormSettings({ showIndicator: false });
    }
  }
  const isChat = activeTabName === 'chat';
  const isActivity = activeTabName === 'activity';
  const isSettings = activeTabName === 'settings';

  els.tabChatBtn.classList.toggle('active', isChat);
  els.tabActivityBtn?.classList.toggle('active', isActivity);
  els.tabSettingsBtn.classList.toggle('active', isSettings);

  els.chatTab.classList.toggle('active', isChat);
  els.activityTab?.classList.toggle('active', isActivity);
  els.settingsTab.classList.toggle('active', isSettings);
  els.clearChatBtn.classList.toggle('hidden', !isChat);

  if (isActivity) {
    populateDispatchFormOptions();
    refreshFleetSessions({ silent: false }).catch(() => {});
  }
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
    const voiceMode = resolveVoiceAuthMode({
      authMode: chatSettings.authMode,
      platformSession,
      geminiApiKey: chatSettings.geminiApiKey,
    });
    const enabledBridges = bridgeRegistry.getEnabled();

    const h2 = document.createElement('h2');
    const p = document.createElement('p');

    if (voiceMode === 'unconfigured' && enabledBridges.length === 0) {
      h2.textContent = 'Welcome to Pax';
      p.textContent =
        'Start talking right away with Managed Cloud voice, or pair your computer via Pax Bridge for $0 unlimited local text, open-tab context, and coding agents.';
      const doorActions = document.createElement('div');
      doorActions.className = 'empty-door-actions';

      const door1Btn = document.createElement('button');
      door1Btn.type = 'button';
      door1Btn.className = 'btn btn-primary btn-sm';
      door1Btn.textContent = 'Sign In / Set Up Voice';
      door1Btn.addEventListener('click', () => switchTab('settings'));

      const door2Btn = document.createElement('button');
      door2Btn.type = 'button';
      door2Btn.className = 'btn btn-secondary btn-sm';
      door2Btn.textContent = 'Pair Computer (Pax Bridge)';
      door2Btn.addEventListener('click', () => {
        switchTab('settings');
        openAddBridgeForm({ mode: 'pair' });
      });

      doorActions.append(door1Btn, door2Btn);
      empty.append(h2, p, doorActions);
    } else {
      h2.textContent = 'Pax Side Panel';
      p.textContent =
        enabledBridges.length > 0
          ? 'Local Bridge text & agents are ready ($0 cloud usage). Tap Mic anytime for hands-free live voice.'
          : 'Live voice is ready — tap Mic to talk, or pair a Pax Bridge anytime for $0 unlimited local text, tabs, and agents.';
      empty.append(h2, p);
    }

    els.timeline.appendChild(empty);
    if (els.localHistoryStats) {
      els.localHistoryStats.textContent = 'On-Device History: 0 messages';
    }
    if (els.quickPromptsBar) {
      const showQuick =
        Array.isArray(chatSettings.quickPrompts) && chatSettings.quickPrompts.length > 0;
      els.quickPromptsBar.classList.toggle('hidden', !showQuick);
    }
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
    if (Array.isArray(msg.attachments) && msg.attachments.length > 0) {
      const attWrap = document.createElement('div');
      attWrap.className = 'msg-attachments';
      for (const att of msg.attachments) {
        if (att.isImage && att.thumbDataUrl) {
          const img = document.createElement('img');
          img.className = 'msg-att-thumb';
          img.src = att.thumbDataUrl;
          img.alt = att.name || 'Attached image';
          img.title = `${att.name || 'image'} (${formatBytes(att.sizeBytes)})`;
          attWrap.appendChild(img);
        } else if ((att.isVideo || isVideoMime(att.mimeType)) && att.thumbDataUrl) {
          const wrap = document.createElement('span');
          wrap.className = 'msg-att-video-wrap';
          wrap.title = `${att.name || 'video'} (${formatBytes(att.sizeBytes)})`;
          const img = document.createElement('img');
          img.className = 'msg-att-thumb';
          img.src = att.thumbDataUrl;
          img.alt = att.name || 'Attached video';
          const badge = document.createElement('span');
          badge.className = 'msg-att-video-badge';
          badge.textContent = att.durationMs ? formatRecordingDuration(att.durationMs) : 'VID';
          wrap.append(img, badge);
          attWrap.appendChild(wrap);
        } else {
          const pill = document.createElement('span');
          pill.className = 'msg-att-pill';
          const durationPart = att.durationMs ? ` · ${formatRecordingDuration(att.durationMs)}` : '';
          pill.textContent = `${att.name || 'file'}${durationPart} · ${formatBytes(att.sizeBytes)}`;
          attWrap.appendChild(pill);
        }
      }
      bubble.appendChild(attWrap);
    }
    if (msg.text) {
      const textWrap = document.createElement('div');
      textWrap.innerHTML = renderMarkdownSafe(msg.text);
      bubble.appendChild(textWrap);
    }

    row.append(meta, bubble);
    els.timeline.appendChild(row);
  }

  if (isGeneratingText) {
    const thinkingRow = document.createElement('div');
    thinkingRow.className = 'msg-row msg-row-assistant';

    const meta = document.createElement('div');
    meta.className = 'msg-meta';
    const label = document.createElement('span');
    label.textContent = activeTextThinkingLabel || `Pax • ${chatSettings.textModel || DEFAULT_TEXT_MODEL}`;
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

  if (els.localHistoryStats) {
    const count = store.messages.length;
    els.localHistoryStats.textContent = `On-Device History: ${count} ${count === 1 ? 'message' : 'messages'}`;
  }
  if (els.quickPromptsBar) {
    const showQuick =
      store.messages.length === 0 &&
      Array.isArray(chatSettings.quickPrompts) &&
      chatSettings.quickPrompts.length > 0;
    els.quickPromptsBar.classList.toggle('hidden', !showQuick);
  }
}

async function ensureDeviceIdentity() {
  if (!deviceIdentity) {
    deviceIdentity = await getOrCreateDeviceIdentity();
  }
  if (deviceIdentity) {
    if (els.deviceIdentityHint) {
      els.deviceIdentityHint.textContent = `Extension Device ID: ${deviceIdentity.deviceId}`;
    }
    if (els.deviceEd25519Value) {
      els.deviceEd25519Value.textContent = deviceIdentity.deviceId;
    }
  }
  return deviceIdentity;
}

function getAuthSignerForBridge(bridge) {
  if (!bridge || bridge.authMode !== 'ed25519' || !deviceIdentity) return null;
  return createPaxRequestSigner(deviceIdentity);
}

function hasAnyCloudVoiceOrTextAuth() {
  return Boolean(
    chatSettings.geminiApiKey.trim() ||
      (platformSession?.token && normalizePlatformBaseUrl(platformSession?.baseUrl))
  );
}

function updateTextRouteStatus() {
  const bridges = bridgeRegistry.getBridges();
  const routeInfo = resolveTextChatRoute({
    textRoutingMode: chatSettings.textRoutingMode,
    bridges,
    mcpAggregateState: lastMcpAggregateState,
    hasCloudAuth: Boolean(chatSettings.geminiApiKey.trim()),
  });

  if (els.routePillLabel) {
    els.routePillLabel.textContent = routeInfo.route === 'bridge' ? 'Local' : 'Cloud';
  }
  if (els.routeDot) {
    els.routeDot.className =
      routeInfo.route === 'bridge'
        ? 'dot dot-connected'
        : routeInfo.route === 'cloud'
          ? 'dot dot-partial'
          : 'dot dot-disconnected';
  }
  if (els.routePill) {
    els.routePill.title = `Text & Coding Route: ${routeInfo.label}`;
  }
  if (els.textRouteStatusBadge) {
    els.textRouteStatusBadge.textContent = routeInfo.badge;
    els.textRouteStatusBadge.className =
      routeInfo.route === 'bridge'
        ? 'badge badge-connected'
        : routeInfo.route === 'cloud'
          ? 'badge badge-connecting'
          : 'badge badge-disconnected';
  }
  if (els.textRouteStatusText) {
    els.textRouteStatusText.textContent = `Active Route: ${routeInfo.label}`;
  }
  return routeInfo;
}

function updateZeroBridgeVisibility() {
  const bridges = bridgeRegistry.getBridges();
  const hasBridges = bridges.length > 0;
  if (els.standaloneBanner) {
    els.standaloneBanner.classList.toggle('hidden', hasBridges);
  }
  if (els.pairedBridgeMemorySection) {
    els.pairedBridgeMemorySection.classList.toggle('hidden', !hasBridges);
  }
  if (activeAdminBridgeId && !bridges.some((b) => b.id === activeAdminBridgeId)) {
    closeMachineAdmin();
  }
  updateTextRouteStatus();
}

function syncChatStatusBanner() {
  const routeInfo = updateTextRouteStatus();
  const voiceAuth = resolveVoiceAuthMode({
    authMode: chatSettings.authMode,
    platformSession,
    geminiApiKey: chatSettings.geminiApiKey,
  });

  if (routeInfo.route === 'unconfigured' && voiceAuth === 'unconfigured') {
    showBanner(
      'Sign in to Managed Cloud, add a Gemini API key, or pair a Pax Bridge in Settings to start.',
      {
        level: 'warn',
        actionLabel: 'Open Settings',
        onAction: () => switchTab('settings'),
      }
    );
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
  if (chatSettings.incognitoMode || !chatSettings.memorySync) return;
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
  onChange: () => {
    renderPairedBridgesList();
    renderTopBridgesStrip();
  },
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
    renderTopBridgesStrip();
    syncChatStatusBanner();
    if (becameConnected) {
      flushTurnsToBridgeMemory().catch(() => {});
      refreshFleetSessions({ silent: true }).catch(() => {});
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
    refreshFleetSessions({ silent: true }).catch(() => {});

    if (liveClient.isActive) {
      liveClient.sendText(update.voiceText);
    }
  },
});

function isSessionMutatingTool(name) {
  const n = String(name || '').toLowerCase();
  return (
    n.includes('dispatch_task') ||
    n.includes('cancel_job') ||
    n.includes('cancel_session') ||
    n.includes('send_to_session') ||
    n.includes('resume_session') ||
    n.includes('spawn') ||
    n.includes('room_manage')
  );
}

function formatSessionElapsed(seconds) {
  if (typeof seconds !== 'number' || !Number.isFinite(seconds) || seconds < 0) return '';
  if (seconds < 60) return `${Math.round(seconds)}s`;
  const mins = Math.floor(seconds / 60);
  const rem = Math.round(seconds % 60);
  return rem > 0 ? `${mins}m ${rem}s` : `${mins}m`;
}

function sessionStatusClass(status) {
  const s = String(status || '').toLowerCase();
  if (s === 'running' || s === 'queued' || s === 'pending') return 'session-status-running';
  if (s === 'completed' || s === 'done') return 'session-status-done';
  if (s === 'failed' || s === 'error') return 'session-status-error';
  return 'session-status-muted';
}

function renderTopBridgesStrip() {
  if (!els.topBridgesList) return;
  els.topBridgesList.textContent = '';
  const bridges = bridgeRegistry.getAll();
  const liveById = new Map();
  for (const item of lastMcpAggregateState?.bridges || []) {
    liveById.set(item.id, item);
  }

  if (bridges.length === 0) {
    const btn = document.createElement('button');
    btn.type = 'button';
    btn.className = 'bridge-micro-chip';
    const dot = document.createElement('span');
    dot.className = 'dot dot-disconnected';
    const label = document.createElement('span');
    label.textContent = 'Standalone';
    btn.append(dot, label);
    btn.addEventListener('click', () => {
      switchTab('settings');
      openAddBridgeForm({ mode: 'pair' });
    });
    els.topBridgesList.appendChild(btn);
    return;
  }

  for (const bridge of bridges) {
    const live = liveById.get(bridge.id);
    const online = bridge.enabled && live?.status === 'connected';
    const chip = document.createElement('button');
    chip.type = 'button';
    chip.className = `bridge-micro-chip${online ? ' is-online' : ''}`;
    chip.title = `${bridge.name || bridge.id}: ${online ? 'connected' : bridge.enabled ? live?.status || 'offline' : 'disabled'}`;
    const dot = document.createElement('span');
    dot.className = `dot ${online ? 'dot-connected' : 'dot-disconnected'}`;
    const name = document.createElement('span');
    name.textContent = bridge.name || bridge.lastSeenBridgeName || 'Bridge';
    chip.append(dot, name);
    chip.addEventListener('click', () => switchTab('settings'));
    els.topBridgesList.appendChild(chip);
  }
}

function getCombinedFleetSessions() {
  const combined = activeLocalChatSession
    ? [activeLocalChatSession, ...fleetSessionsState.sessions]
    : [...fleetSessionsState.sessions];
  const runningCount = combined.filter(
    (s) => s.status === 'running' || s.status === 'queued' || s.status === 'pending'
  ).length;
  return { sessions: combined, runningCount };
}

function renderSessionsUi() {
  const { sessions, runningCount } = getCombinedFleetSessions();

  // Header Activity tab running badge
  if (els.activityTabBadge) {
    els.activityTabBadge.textContent = String(runningCount);
    els.activityTabBadge.classList.toggle('hidden', runningCount === 0);
  }
  if (els.activitySummaryText) {
    els.activitySummaryText.textContent = `${runningCount} running · ${sessions.length} total`;
  }

  // Pinned top sessions strip in Chat tab
  if (els.topSessionsSection && els.topSessionsList) {
    const showTop = sessions.length > 0;
    els.topSessionsSection.classList.toggle('hidden', !showTop);
    if (els.topSessionsRunningBadge) {
      els.topSessionsRunningBadge.textContent =
        runningCount > 0 ? `${runningCount} running` : `${sessions.length}`;
      els.topSessionsRunningBadge.classList.toggle('is-running', runningCount > 0);
    }
    if (els.toggleTopSessionsBtn) {
      els.toggleTopSessionsBtn.setAttribute('aria-expanded', String(!topSessionsCollapsed));
    }
    if (els.topSessionsChevron) {
      els.topSessionsChevron.textContent = topSessionsCollapsed ? '▸' : '▾';
    }

    els.topSessionsList.classList.toggle('hidden', topSessionsCollapsed);
    els.topSessionsList.textContent = '';

    for (const s of sessions.slice(0, 3)) {
      const row = document.createElement('button');
      row.type = 'button';
      row.className = 'top-session-row';

      const dot = document.createElement('span');
      dot.className = `dot ${
        s.status === 'running'
          ? 'dot-connecting'
          : s.status === 'completed' || s.status === 'done'
            ? 'dot-connected'
            : s.status === 'failed' || s.status === 'error'
              ? 'dot-error'
              : 'dot-disconnected'
      }`;

      const textWrap = document.createElement('span');
      textWrap.className = 'top-session-text';
      const titleText = s.currentStep ? `${s.agent} · ${s.currentStep}` : `${s.agent} · ${s.title}`;
      textWrap.textContent = titleText;

      const pill = document.createElement('span');
      pill.className = `session-status-pill ${sessionStatusClass(s.status)}`;
      pill.textContent = s.status;

      row.append(dot, textWrap, pill);
      row.addEventListener('click', () => {
        if (s.isSynthetic) return;
        switchTab('activity');
        openSessionDetail(s.bridgeId, s.jobId);
      });
      els.topSessionsList.appendChild(row);
    }
  }

  // Activity tab full session list
  if (els.activitySessionsList) {
    els.activitySessionsList.textContent = '';
    const filtered = sessions.filter((s) => {
      if (activityFilter === 'running') {
        return s.status === 'running' || s.status === 'queued' || s.status === 'pending';
      }
      if (activityFilter === 'done') {
        return s.status !== 'running' && s.status !== 'queued' && s.status !== 'pending';
      }
      return true;
    });

    if (bridgeRegistry.getEnabled().length === 0) {
      const empty = document.createElement('div');
      empty.className = 'standalone-callout';
      empty.innerHTML =
        '<strong>No Paired Machines</strong><div class="field-hint">Pair a workstation Pax Bridge in Settings to run background coding, research, and fleet agents.</div>';
      els.activitySessionsList.appendChild(empty);
      return;
    }

    if (filtered.length === 0) {
      const empty = document.createElement('div');
      empty.className = 'field-hint';
      empty.textContent =
        activityFilter === 'running'
          ? 'No sessions currently running. Dispatch a task or ask Pax in Chat/Voice.'
          : 'No sessions recorded on paired bridges yet.';
      els.activitySessionsList.appendChild(empty);
      return;
    }

    for (const s of filtered) {
      const card = document.createElement('div');
      card.className = 'session-card';

      const head = document.createElement('div');
      head.className = 'session-card-head';
      const title = document.createElement('strong');
      title.className = 'session-card-agent';
      title.textContent = `${s.agent} · ${s.bridgeName}${s.handle ? ` (${s.handle})` : ''}`;
      const statusPill = document.createElement('span');
      statusPill.className = `session-status-pill ${sessionStatusClass(s.status)}`;
      statusPill.textContent = s.status;
      head.append(title, statusPill);

      const preview = document.createElement('div');
      preview.className = 'session-card-preview';
      preview.textContent = s.title;

      card.append(head, preview);

      if (s.currentStep) {
        const step = document.createElement('div');
        step.className = 'session-step-line';
        step.textContent = s.currentStep;
        card.appendChild(step);
      } else if (s.summary) {
        const sum = document.createElement('div');
        sum.className = 'field-hint';
        sum.textContent = s.summary;
        card.appendChild(sum);
      }

      const foot = document.createElement('div');
      foot.className = 'session-card-foot';
      const meta = document.createElement('span');
      meta.className = 'muted';
      const elapsed = formatSessionElapsed(s.elapsedSeconds);
      meta.textContent = [s.jobId.slice(0, 12), elapsed, s.branch].filter(Boolean).join(' · ');

      const actions = document.createElement('div');
      actions.className = 'card-header-actions';
      if (!s.isSynthetic) {
        const inspectBtn = document.createElement('button');
        inspectBtn.type = 'button';
        inspectBtn.className = 'btn-link';
        inspectBtn.textContent = 'Inspect';
        inspectBtn.addEventListener('click', () => openSessionDetail(s.bridgeId, s.jobId));
        actions.appendChild(inspectBtn);

        if (s.status === 'running') {
          const cancelBtn = document.createElement('button');
          cancelBtn.type = 'button';
          cancelBtn.className = 'btn-link btn-link-danger';
          cancelBtn.textContent = 'Cancel';
          cancelBtn.addEventListener('click', () => cancelSessionFromList(s.bridgeId, s.jobId));
          actions.appendChild(cancelBtn);
        }
      }

      foot.append(meta, actions);
      card.appendChild(foot);
      els.activitySessionsList.appendChild(card);
    }
  }
}

function scheduleSessionsPoll() {
  if (sessionsPollTimer !== null) {
    clearTimeout(sessionsPollTimer);
    sessionsPollTimer = null;
  }
  const hasBridges = bridgeRegistry.getEnabled().length > 0;
  if (!hasBridges) return;
  const { runningCount } = getCombinedFleetSessions();
  const intervalMs =
    runningCount > 0 ? 3000 : activeTabName === 'activity' ? 12000 : 30000;
  sessionsPollTimer = setTimeout(() => {
    sessionsPollTimer = null;
    if (document.visibilityState === 'hidden') {
      scheduleSessionsPoll();
      return;
    }
    refreshFleetSessions({ silent: true }).catch(() => {});
  }, intervalMs);
}

async function refreshFleetSessions({ silent = true } = {}) {
  const enabledBridges = bridgeRegistry.getEnabled().filter((b) => b.httpUrl);
  renderTopBridgesStrip();
  if (enabledBridges.length === 0) {
    fleetSessionsState = { sessions: [], runningCount: 0, totalCount: 0, loading: false, lastError: '' };
    renderSessionsUi();
    return;
  }

  fleetSessionsState.loading = true;
  try {
    const perBridge = await Promise.all(
      enabledBridges.map(async (bridge) => {
        try {
          const authSigner =
            bridge.authMode === 'ed25519'
              ? createPaxRequestSigner(await ensureDeviceIdentity())
              : null;
          const res = await fetchBridgeSessions(bridge, {
            limit: 20,
            incognito: Boolean(chatSettings.incognitoMode),
            authSigner,
          });
          return { bridge, sessions: res.sessions };
        } catch {
          return { bridge, sessions: [] };
        }
      })
    );
    const merged = mergeMultiBridgeSessions(perBridge);
    fleetSessionsState = { ...merged, loading: false, lastError: '' };
  } catch (err) {
    fleetSessionsState.loading = false;
    fleetSessionsState.lastError = err?.message || String(err);
    if (!silent) {
      showBanner(`Could not load sessions: ${fleetSessionsState.lastError}`, { level: 'warn' });
    }
  }

  renderSessionsUi();
  if (
    selectedSessionRef &&
    els.sessionDetailPanel &&
    !els.sessionDetailPanel.classList.contains('hidden') &&
    selectedSessionDetail?.status === 'running'
  ) {
    refreshSelectedSessionDetail({ silent: true }).catch(() => {});
  }
  scheduleSessionsPoll();
}

async function openSessionDetail(bridgeId, jobId) {
  selectedSessionRef = { bridgeId, jobId };
  els.sessionDetailPanel?.classList.remove('hidden');
  await refreshSelectedSessionDetail({ silent: false });
}

async function refreshSelectedSessionDetail({ silent = false } = {}) {
  if (!selectedSessionRef) return;
  const bridge = bridgeRegistry.getById(selectedSessionRef.bridgeId);
  if (!bridge) return;
  try {
    const authSigner =
      bridge.authMode === 'ed25519'
        ? createPaxRequestSigner(await ensureDeviceIdentity())
        : null;
    const detail = await fetchBridgeSessionDetail(bridge, selectedSessionRef.jobId, {
      incognito: Boolean(chatSettings.incognitoMode),
      authSigner,
    });
    selectedSessionDetail = detail;
    if (!detail) return;
    if (els.sessionDetailTitle) {
      els.sessionDetailTitle.textContent = `${detail.agent} · ${detail.handle || detail.jobId.slice(0, 12)}`;
    }
    if (els.sessionDetailStatus) {
      els.sessionDetailStatus.className = `session-status-pill ${sessionStatusClass(detail.status)}`;
      els.sessionDetailStatus.textContent = detail.status;
    }
    if (els.sessionDetailMeta) {
      const elapsed = formatSessionElapsed(detail.elapsedSeconds);
      els.sessionDetailMeta.textContent = [
        detail.bridgeName,
        detail.jobId,
        elapsed,
        detail.workdir,
        detail.branch,
      ]
        .filter(Boolean)
        .join(' · ');
    }
    if (els.sessionDetailStep) {
      els.sessionDetailStep.textContent = detail.currentStep || '';
      els.sessionDetailStep.classList.toggle('hidden', !detail.currentStep);
    }
    if (els.cancelSessionDetailBtn) {
      els.cancelSessionDetailBtn.classList.toggle('hidden', detail.status !== 'running');
    }
    if (els.sessionDetailOutput) {
      els.sessionDetailOutput.textContent =
        detail.rawOutput || detail.error || detail.summary || detail.title || '(No output yet)';
    }
  } catch (err) {
    if (!silent && els.sessionDetailOutput) {
      els.sessionDetailOutput.textContent = `Error loading session: ${err?.message || String(err)}`;
    }
  }
}

async function cancelSessionFromList(bridgeId, jobId) {
  const bridge = bridgeRegistry.getById(bridgeId);
  if (!bridge) return;
  try {
    const authSigner =
      bridge.authMode === 'ed25519'
        ? createPaxRequestSigner(await ensureDeviceIdentity())
        : null;
    await cancelBridgeSession(bridge, jobId, {
      incognito: Boolean(chatSettings.incognitoMode),
      authSigner,
    });
    await refreshFleetSessions({ silent: true });
    if (selectedSessionRef?.jobId === jobId) {
      await refreshSelectedSessionDetail({ silent: true });
    }
  } catch (err) {
    showBanner(`Cancel failed: ${err?.message || String(err)}`, { level: 'error' });
  }
}

async function populateDispatchFormOptions() {
  if (!els.dispatchBridgeSelect) return;
  const enabledBridges = bridgeRegistry.getEnabled().filter((b) => b.httpUrl);
  const prevBridgeId = els.dispatchBridgeSelect.value;
  els.dispatchBridgeSelect.textContent = '';
  for (const bridge of enabledBridges) {
    const opt = document.createElement('option');
    opt.value = bridge.id;
    opt.textContent = bridge.name || bridge.lastSeenBridgeName || bridge.id;
    els.dispatchBridgeSelect.appendChild(opt);
  }
  if (prevBridgeId && enabledBridges.some((b) => b.id === prevBridgeId)) {
    els.dispatchBridgeSelect.value = prevBridgeId;
  }

  const activeBridge = bridgeRegistry.getById(els.dispatchBridgeSelect.value) || enabledBridges[0];
  if (!activeBridge || !els.dispatchAgentSelect) return;
  try {
    const authSigner =
      activeBridge.authMode === 'ed25519'
        ? createPaxRequestSigner(await ensureDeviceIdentity())
        : null;
    const agents = await fetchBridgeAgents(activeBridge, {
      incognito: Boolean(chatSettings.incognitoMode),
      authSigner,
    });
    const usable = agents.filter((a) => a && a.available !== false && a.name);
    if (usable.length > 0) {
      const prevAgent = els.dispatchAgentSelect.value;
      els.dispatchAgentSelect.textContent = '';
      for (const a of usable) {
        const opt = document.createElement('option');
        opt.value = a.name;
        opt.textContent = a.label ? `${a.name} (${a.label})` : a.name;
        els.dispatchAgentSelect.appendChild(opt);
      }
      if (prevAgent && usable.some((a) => a.name === prevAgent)) {
        els.dispatchAgentSelect.value = prevAgent;
      }
    }
  } catch {
    // Keep default options when offline
  }
}

async function handleDispatchJobSubmit() {
  const bridge = bridgeRegistry.getById(els.dispatchBridgeSelect?.value || '');
  const agent = els.dispatchAgentSelect?.value || 'hermes';
  const workdir = els.dispatchWorkdirInput?.value?.trim() || '';
  const prompt = els.dispatchPromptInput?.value?.trim() || '';

  if (!bridge) {
    setFormStatus(els.dispatchJobStatus, 'Pair and enable a Pax Bridge first.', 'err');
    return;
  }
  if (!prompt && dispatchAttachments.length === 0) {
    setFormStatus(els.dispatchJobStatus, 'Enter a task prompt or attach a file to dispatch.', 'err');
    return;
  }

  els.submitDispatchJobBtn.disabled = true;
  const filesToUpload = dispatchAttachments.slice();
  setFormStatus(
    els.dispatchJobStatus,
    filesToUpload.length > 0
      ? `Uploading ${filesToUpload.length} file(s) and dispatching to ${agent}...`
      : `Dispatching to ${agent} on ${bridge.name || 'Bridge'}...`,
    'ok'
  );
  try {
    const authSigner =
      bridge.authMode === 'ed25519'
        ? createPaxRequestSigner(await ensureDeviceIdentity())
        : null;
    const uploadedRefs =
      filesToUpload.length > 0
        ? await uploadAttachmentsToBridge(bridge, filesToUpload, authSigner)
        : [];
    const spawned = await dispatchBridgeJob(
      bridge,
      { agent, prompt, workdir, attachments: uploadedRefs },
      { incognito: Boolean(chatSettings.incognitoMode), authSigner }
    );
    els.dispatchPromptInput.value = '';
    dispatchAttachments = [];
    renderDispatchAttachments();
    els.dispatchJobForm?.classList.add('hidden');
    setFormStatus(els.dispatchJobStatus, '', '');
    await refreshFleetSessions({ silent: true });
    if (spawned?.jobId) {
      await openSessionDetail(bridge.id, spawned.jobId);
    }
  } catch (err) {
    setFormStatus(els.dispatchJobStatus, err?.message || String(err), 'err');
  } finally {
    els.submitDispatchJobBtn.disabled = false;
  }
}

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
  updateZeroBridgeVisibility();
  if (bridges.length === 0) {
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

    const manageBtn = document.createElement('button');
    manageBtn.type = 'button';
    manageBtn.className = 'btn-link';
    manageBtn.textContent = 'Manage';
    manageBtn.title = 'Open tucked Bridge Runtime Config & OTA Updates';
    manageBtn.addEventListener('click', () => openMachineAdmin(bridge));
    btns.appendChild(manageBtn);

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
  const incognito = Boolean(chatSettings.incognitoMode || !chatSettings.memorySync);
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
    if (!liveClient.isActive) return;
    const verdict = vadGate.process(int16);
    if (verdict.action === 'send_audio') {
      voiceInputSamplesSent += int16.length;
      liveClient.sendAudioPcmInt16(int16);
    } else if (verdict.action === 'send_audio_stream_end') {
      liveClient.sendAudioStreamEnd();
    }
  },
  onLevel: (level) => {
    if (!liveClient.isActive) return;
    const scale = 1 + Math.min(0.45, level * 0.45);
    els.voiceOrb.style.transform = `scale(${scale.toFixed(2)})`;
  },
});

async function flushManagedVoiceUsage() {
  const meta = activeManagedVoiceMeta;
  if (!meta) return;
  activeManagedVoiceMeta = null;
  const audioInputSeconds = voiceInputSamplesSent / 16000;
  // Base64 PCM at 24kHz 16-bit mono: 48,000 raw bytes/sec (~64,000 base64 chars/sec)
  const audioOutputSeconds = (voiceOutputBase64Bytes * 0.75) / 48000;
  voiceInputSamplesSent = 0;
  voiceOutputBase64Bytes = 0;

  if (!platformSession?.token || !platformSession?.baseUrl) return;
  if (audioInputSeconds < 0.25 && audioOutputSeconds < 0.25) return;

  try {
    await reportPlatformLiveUsage({
      baseUrl: platformSession.baseUrl,
      token: platformSession.token,
      eventId: `ext-voice-${meta.sessionId}-${Date.now()}`,
      sessionId: meta.sessionId,
      model: meta.model,
      audioInputSeconds: Number(audioInputSeconds.toFixed(2)),
      audioOutputSeconds: Number(audioOutputSeconds.toFixed(2)),
    });
    refreshPlatformUsage({ silent: true }).catch(() => {});
  } catch {
    // Non-fatal usage telemetry failure
  }
}

const liveClient = new GeminiLiveClient({
  onStateChange: () => updateVoiceUi(),
  onAudioChunk: (base64Pcm) => {
    if (typeof base64Pcm === 'string') {
      voiceOutputBase64Bytes += base64Pcm.length;
    }
    playbackQueue.enqueueBase64(base64Pcm);
  },
  onInputTranscription: (delta) => {
    if (!chatSettings.liveTranscription) return;
    store.appendLiveTranscript('user', delta);
  },
  onOutputTranscription: (delta) => {
    if (!chatSettings.liveTranscription) return;
    store.appendLiveTranscript('assistant', delta);
  },
  onInterrupted: () => {
    if (chatSettings.bargeInEnabled) {
      playbackQueue.interrupt();
    }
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
      if (isSessionMutatingTool(name)) {
        refreshFleetSessions({ silent: true }).catch(() => {});
      }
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
    vadGate.reset();
    isVoiceSpeaking = false;
    flushManagedVoiceUsage().catch(() => {});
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
  const voiceMode = resolveVoiceAuthMode({
    authMode: chatSettings.authMode,
    platformSession,
    geminiApiKey: chatSettings.geminiApiKey,
  });
  if (voiceMode === 'unconfigured') {
    showBanner('Sign in to Managed Cloud or add a Gemini API key in Settings to start Live voice.', {
      level: 'warn',
      actionLabel: 'Open Settings',
      onAction: () => switchTab('settings'),
    });
    return;
  }

  syncChatStatusBanner();
  isVoiceMuted = false;
  vadGate.setEnabled(chatSettings.clientVadEnabled);
  voiceInputSamplesSent = 0;
  voiceOutputBase64Bytes = 0;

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

    if (voiceMode === 'managed') {
      const minted = await mintPlatformEphemeralToken({
        baseUrl: platformSession.baseUrl,
        token: platformSession.token,
      });
      activeManagedVoiceMeta = {
        sessionId: minted.sessionId || `live-${Date.now()}`,
        model: minted.model || DEFAULT_LIVE_MODEL,
      };
      await liveClient.connect({
        ephemeralWsUrl: minted.wsUrl,
        ephemeralToken: minted.token,
        model: minted.model || DEFAULT_LIVE_MODEL,
        voiceName: chatSettings.voiceName,
        systemInstruction,
        tools: effectiveTools,
        historyTurns,
      });
      store.addMessage({
        role: 'system',
        mode: 'system',
        text: `Managed Live voice started (${chatSettings.voiceName} • ${minted.model || DEFAULT_LIVE_MODEL}). Speak freely or type below.`,
      });
    } else {
      activeManagedVoiceMeta = null;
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
    }

    store.save();
    updateVoiceUi();
  } catch (err) {
    activeManagedVoiceMeta = null;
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
  vadGate.reset();
  const wasActive = liveClient.state === 'active' || liveClient.state === 'connecting';
  liveClient.close();
  await flushManagedVoiceUsage();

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
  const attachmentsToSend = stagedAttachments.slice();
  if (!text && attachmentsToSend.length === 0) return;

  // Mid-call text & image injection into active Gemini Live session
  if (liveClient.isActive) {
    els.chatInput.value = '';
    autoResizeInput();
    stagedAttachments = [];
    renderStagedAttachments();

    let sentImages = 0;
    const nonImageNames = [];
    for (const att of attachmentsToSend) {
      if (att.isImage) {
        const frame = await prepareLiveImageFrame(att);
        if (frame?.base64) {
          liveClient.sendVideoFrame(frame.base64, frame.mimeType);
          sentImages += 1;
        }
      } else {
        nonImageNames.push(att.name);
      }
    }
    if (nonImageNames.length > 0) {
      showBanner(
        `Live Voice streams images/screenshots directly; send non-image files (${nonImageNames.join(', ')}) in text chat via a paired Bridge.`,
        { level: 'warn' }
      );
    }

    const voicePrompt = text || (sentImages > 0 ? 'Please look at the attached image(s).' : '');
    const userMsg = store.addMessage({
      role: 'user',
      mode: 'voice',
      text,
      attachments: attachmentsToSend.map(toPersistedAttachmentSummary),
      synced: false,
    });
    if (voicePrompt) {
      liveClient.sendText(voicePrompt);
    }
    await store.save();
    flushTurnsToBridgeMemory([userMsg]);
    return;
  }

  if (liveClient.state === 'connecting') {
    showBanner('Voice session is still connecting — wait a moment or click End.', { level: 'warn' });
    return;
  }

  if (isGeneratingText) return;

  const routeInfo = updateTextRouteStatus();
  const hasByokKey = Boolean(chatSettings.geminiApiKey.trim());
  const voiceMode = resolveVoiceAuthMode({
    authMode: chatSettings.authMode,
    platformSession,
    geminiApiKey: chatSettings.geminiApiKey,
  });
  if (routeInfo.route === 'unconfigured' && !hasByokKey) {
    const msg =
      voiceMode === 'managed'
        ? 'Voice works right now — click the Mic to talk! Pair a Pax Bridge in Settings to unlock $0 local text chat, open-tab context, and agents (or add a Gemini API key).'
        : 'Pair a Pax Bridge (for $0 local text & agents), sign in for Voice, or add a Gemini API key in Settings.';
    showBanner(msg, {
      level: 'warn',
      actionLabel: 'Open Settings',
      onAction: () => switchTab('settings'),
    });
    return;
  }

  syncChatStatusBanner();
  els.chatInput.value = '';
  autoResizeInput();
  stagedAttachments = [];
  renderStagedAttachments();

  // Capture prior history BEFORE adding current user turn
  const priorHistory = store.toGeminiHistory({ maxTurns: 24 });
  const priorBridgeHistory = store.messages
    .filter((m) => (m.role === 'user' || m.role === 'assistant') && m.text)
    .slice(-16)
    .map((m) => ({ role: m.role, text: m.text }));

  const userMsg = store.addMessage({
    role: 'user',
    mode: 'text',
    text,
    attachments: attachmentsToSend.map(toPersistedAttachmentSummary),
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
    const latestRoute = updateTextRouteStatus();
    let handledByBridge = false;

    if (latestRoute.route === 'bridge' && latestRoute.bridge) {
      const targetBridge = latestRoute.bridge;
      const contextParts = [];
      if (includeActiveTab) {
        const tabCtx = await sendBgAction('getActiveTabContext').catch(() => null);
        const formatted = formatActiveTabContextPrompt(tabCtx);
        if (formatted) contextParts.push(formatted);
      }
      if (pickedElements.length > 0) {
        const formattedPicked = formatSelectedElementsContextPrompt(pickedElements);
        if (formattedPicked) contextParts.push(formattedPicked);
      }

      const authSigner =
        targetBridge.authMode === 'ed25519'
          ? createPaxRequestSigner(await ensureDeviceIdentity())
          : null;

      let streamingMsg = null;
      const bridgeDisplayName =
        targetBridge.name || targetBridge.lastSeenBridgeName || 'Bridge';
      activeTextThinkingLabel =
        attachmentsToSend.length > 0
          ? `Pax • Uploading ${attachmentsToSend.length} file(s) to ${bridgeDisplayName}...`
          : `Pax • Local (${bridgeDisplayName})`;
      activeLocalChatSession = {
        jobId: `chat_${Date.now()}`,
        handle: 'live-chat',
        agent: 'local',
        title: (text || attachmentsToSend.map((a) => a.name).join(', ')).slice(0, 120),
        status: 'running',
        elapsedSeconds: 0,
        currentStep:
          attachmentsToSend.length > 0
            ? `Uploading ${attachmentsToSend.length} attachment(s) to ${bridgeDisplayName}...`
            : `Streaming on ${bridgeDisplayName}...`,
        stepsCompleted: 0,
        summary: '',
        rawOutput: '',
        error: '',
        workdir: '',
        branch: '',
        links: [],
        bridgeId: targetBridge.id,
        bridgeName: bridgeDisplayName,
        isSynthetic: true,
      };
      renderSessionsUi();
      renderTimeline();

      let uploadedBridgeRefs = [];
      let attachmentUploadFallback = false;
      if (attachmentsToSend.length > 0) {
        try {
          uploadedBridgeRefs = await uploadAttachmentsToBridge(
            targetBridge,
            attachmentsToSend,
            authSigner
          );
          activeTextThinkingLabel = `Pax • Local (${bridgeDisplayName})`;
          if (activeLocalChatSession) {
            activeLocalChatSession.currentStep = `Streaming on ${bridgeDisplayName}...`;
            renderSessionsUi();
          }
        } catch (upErr) {
          if (upErr?.status === 404 && hasByokKey) {
            attachmentUploadFallback = true;
          } else {
            activeLocalChatSession = null;
            activeTextThinkingLabel = '';
            renderSessionsUi();
            throw upErr;
          }
        }
      }

      let bridgeRes;
      try {
        if (attachmentUploadFallback) {
          bridgeRes = {
            ok: false,
            fallbackRecommended: true,
            error: 'Bridge does not support /api/v1/attachments yet (update pax-bridge)',
          };
        } else {
          bridgeRes = await streamBridgeChat({
            httpUrl: targetBridge.httpUrl,
            token: targetBridge.authMode === 'bearer' ? targetBridge.token : '',
            authSigner,
            message: text,
            threadId: store.sessionId,
            conversationId: bridgeConversationIds.get(targetBridge.id) || undefined,
            context: contextParts.join('\n\n'),
            history: priorBridgeHistory,
            attachments: uploadedBridgeRefs,
            incognito: Boolean(chatSettings.incognitoMode),
            signal: textAbortController.signal,
          onMeta: (meta) => {
            if (meta?.agent) {
              activeTextThinkingLabel = `Pax • Local (${meta.agent})`;
              if (activeLocalChatSession) {
                activeLocalChatSession.agent = meta.agent;
                renderSessionsUi();
              }
              renderTimeline();
            }
          },
          onTool: (evt) => {
            if (activeLocalChatSession && evt?.step) {
              activeLocalChatSession.agent = evt.agent || activeLocalChatSession.agent;
              activeLocalChatSession.currentStep = String(evt.step);
              renderSessionsUi();
            }
            store.addMessage({
              role: 'tool',
              mode: 'text',
              toolName: `${evt.agent || 'local'}:step`,
              toolArgs: { step: evt.step },
              status: 'done',
            });
            renderTimeline();
          },
          onDelta: (_piece, fullSoFar) => {
            if (!streamingMsg) {
              streamingMsg = store.addMessage({
                role: 'assistant',
                mode: 'text',
                text: fullSoFar,
                synced: true,
              });
            } else {
              store.updateMessage(streamingMsg.id, { text: fullSoFar });
            }
            renderTimeline();
          },
          });
        }
      } finally {
        activeLocalChatSession = null;
        activeTextThinkingLabel = '';
        renderSessionsUi();
        refreshFleetSessions({ silent: true }).catch(() => {});
      }

      if (bridgeRes.ok) {
        handledByBridge = true;
        if (bridgeRes.conversationId) {
          bridgeConversationIds.set(targetBridge.id, bridgeRes.conversationId);
        }
        const finalText = bridgeRes.text || '(Empty response)';
        if (streamingMsg) {
          store.updateMessage(streamingMsg.id, { text: finalText, synced: true });
        } else {
          store.addMessage({
            role: 'assistant',
            mode: 'text',
            text: finalText,
            synced: true,
          });
        }
        // Bridge already persisted turns into its local SQLite memory when non-incognito
        store.markTurnsSynced([userMsg.id]);
        await store.save();
      } else if (bridgeRes.fallbackRecommended && hasByokKey) {
        store.addMessage({
          role: 'system',
          mode: 'system',
          text: `Local Bridge chat unavailable (${bridgeRes.error}); falling back to Cloud.`,
        });
        await store.save();
      } else {
        throw new Error(bridgeRes.error || 'Local Bridge chat failed');
      }
    }

    if (!handledByBridge) {
      if (!hasByokKey) {
        throw new Error('Bridge offline and no Cloud fallback Gemini API key is configured.');
      }
      const cloudAtt = buildCloudAttachmentParts(attachmentsToSend);
      if (cloudAtt.skippedNames.length > 0) {
        showBanner(
          `Skipped ${cloudAtt.skippedNames.join(', ')} in Cloud mode — pair a Pax Bridge to upload arbitrary files to local agents.`,
          { level: 'warn' }
        );
      }
      const cloudPrompt = [text, cloudAtt.textAppendix].filter(Boolean).join('\n\n');
      const systemInstruction = await buildSystemPrompt({ voice: false });
      const effectiveTools = buildEffectiveGeminiTools(mcpClient.tools);
      const result = await runTurnBasedChat({
        apiKey: chatSettings.geminiApiKey,
        model: chatSettings.textModel,
        systemInstruction,
        history: priorHistory,
        userMessage: cloudPrompt,
        userInlineParts: cloudAtt.inlineParts,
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
            if (isSessionMutatingTool(name)) {
              refreshFleetSessions({ silent: true }).catch(() => {});
            }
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
    }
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
      authMode: saved.authMode === 'managed' ? 'managed' : 'byok',
      platformBaseUrl: typeof saved.platformBaseUrl === 'string' ? saved.platformBaseUrl : '',
      geminiApiKey: typeof saved.geminiApiKey === 'string' ? saved.geminiApiKey : '',
      textModel,
      liveModel,
      voiceName:
        typeof saved.voiceName === 'string' && saved.voiceName.trim()
          ? saved.voiceName.trim()
          : DEFAULT_LIVE_VOICE,
      textRoutingMode: saved.textRoutingMode === 'cloud-only' ? 'cloud-only' : 'bridge-first',
      attachActiveTabDefault: Boolean(saved.attachActiveTabDefault),
      bargeInEnabled: saved.bargeInEnabled !== false,
      liveTranscription: saved.liveTranscription !== false,
      clientVadEnabled: saved.clientVadEnabled !== false,
      incognitoMode: Boolean(saved.incognitoMode),
      memorySync: saved.memorySync !== false,
      theme: ['dark', 'light', 'system'].includes(saved.theme) ? saved.theme : 'system',
      quickPrompts:
        Array.isArray(saved.quickPrompts) && saved.quickPrompts.length > 0
          ? saved.quickPrompts.map((p) => String(p || '').trim()).filter(Boolean).slice(0, 12)
          : [...DEFAULT_QUICK_PROMPTS],
    };

    if (needsMigrationSave) {
      await writeCredentialKey(CHAT_SETTINGS_STORAGE_KEY, chatSettings, { forceSync: false });
    }
  } catch {
    // Use defaults
  }

  chatSettingsDirty = false;
  vadGate.setEnabled(chatSettings.clientVadEnabled);
  includeActiveTab = Boolean(chatSettings.attachActiveTabDefault);
  if (els.includeTabBtn) {
    els.includeTabBtn.setAttribute('aria-pressed', String(includeActiveTab));
    els.includeTabBtn.classList.toggle('active', includeActiveTab);
  }
  if (els.platformBaseUrl) els.platformBaseUrl.value = chatSettings.platformBaseUrl;
  els.geminiApiKey.value = chatSettings.geminiApiKey;
  renderTextModelDropdown(chatSettings.textModel);
  els.voiceName.value = chatSettings.voiceName;
  els.memorySync.checked = chatSettings.memorySync;
  if (els.textRoutingModeSelect) els.textRoutingModeSelect.value = chatSettings.textRoutingMode;
  if (els.attachActiveTabDefault) els.attachActiveTabDefault.checked = chatSettings.attachActiveTabDefault;
  if (els.bargeInEnabled) els.bargeInEnabled.checked = chatSettings.bargeInEnabled;
  if (els.liveTranscription) els.liveTranscription.checked = chatSettings.liveTranscription;
  if (els.clientVadEnabled) els.clientVadEnabled.checked = chatSettings.clientVadEnabled;
  if (els.incognitoMode) els.incognitoMode.checked = chatSettings.incognitoMode;
  if (els.themeSelect) els.themeSelect.value = chatSettings.theme;

  applyTheme(chatSettings.theme);
  renderIncognitoBadge();
  renderAuthModeTabs();
  renderQuickPrompts();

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
    authMode: chatSettings.authMode === 'managed' ? 'managed' : 'byok',
    platformBaseUrl: els.platformBaseUrl ? els.platformBaseUrl.value.trim() : chatSettings.platformBaseUrl,
    geminiApiKey: els.geminiApiKey.value.trim(),
    textModel: selectedText,
    liveModel: selectedLive,
    voiceName: els.voiceName.value || DEFAULT_LIVE_VOICE,
    textRoutingMode: els.textRoutingModeSelect?.value === 'cloud-only' ? 'cloud-only' : 'bridge-first',
    attachActiveTabDefault: Boolean(els.attachActiveTabDefault?.checked),
    bargeInEnabled: els.bargeInEnabled ? Boolean(els.bargeInEnabled.checked) : true,
    liveTranscription: els.liveTranscription ? Boolean(els.liveTranscription.checked) : true,
    clientVadEnabled: els.clientVadEnabled ? Boolean(els.clientVadEnabled.checked) : true,
    incognitoMode: Boolean(els.incognitoMode?.checked),
    memorySync: Boolean(els.memorySync.checked),
    theme: els.themeSelect?.value || chatSettings.theme || 'system',
    quickPrompts: Array.isArray(chatSettings.quickPrompts)
      ? chatSettings.quickPrompts
      : [...DEFAULT_QUICK_PROMPTS],
  };

  vadGate.setEnabled(chatSettings.clientVadEnabled);
  applyTheme(chatSettings.theme);
  renderIncognitoBadge();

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
    if (platformSession?.token && platformSession?.baseUrl) {
      unlockPlatformStage2({
        baseUrl: platformSession.baseUrl,
        token: platformSession.token,
      })
        .then((res) => {
          if (res?.usage) {
            platformUsage = res.usage;
            renderPlatformAuthUi();
          }
        })
        .catch(() => {});
    }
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
// Unified v5.2 Controls: Managed Cloud Auth, Machine Admin, Voice Preview,
// ChatGPT Archive Import, Bridge Memory, Themes, Quick Prompts & Diagnostics
// ---------------------------------------------------------------------------
function applyTheme(theme) {
  const mode = ['dark', 'light', 'system'].includes(theme) ? theme : 'system';
  const prefersLight =
    typeof window !== 'undefined' &&
    typeof window.matchMedia === 'function' &&
    window.matchMedia('(prefers-color-scheme: light)').matches;
  const resolved = mode === 'system' ? (prefersLight ? 'light' : 'dark') : mode;
  document.documentElement.dataset.theme = resolved;
}

function renderAuthModeTabs() {
  const isManaged = chatSettings.authMode === 'managed';
  els.authModeManagedBtn?.classList.toggle('active', isManaged);
  els.authModeByokBtn?.classList.toggle('active', !isManaged);
  els.managedCloudPane?.classList.toggle('hidden', !isManaged);
  els.byokProviderPane?.classList.toggle('hidden', isManaged);
}

function setPlatformFormMode(mode) {
  platformAuthFormMode = mode === 'signup' ? 'signup' : 'signin';
  const isSignup = platformAuthFormMode === 'signup';
  els.platformSignInTabBtn?.classList.toggle('active', !isSignup);
  els.platformSignUpTabBtn?.classList.toggle('active', isSignup);
  els.platformNameWrap?.classList.toggle('hidden', !isSignup);
  if (els.platformAuthSubmitBtn) {
    els.platformAuthSubmitBtn.textContent = isSignup ? 'Create Account' : 'Sign In';
  }
}

async function loadPlatformSession() {
  try {
    const res = await chrome.storage.local.get(PLATFORM_AUTH_STORAGE_KEY);
    const saved = res?.[PLATFORM_AUTH_STORAGE_KEY];
    if (saved && typeof saved === 'object' && saved.token && saved.baseUrl) {
      platformSession = saved;
      if (!chatSettings.platformBaseUrl) {
        chatSettings.platformBaseUrl = saved.baseUrl;
        if (els.platformBaseUrl) els.platformBaseUrl.value = saved.baseUrl;
      }
    } else {
      platformSession = null;
    }
  } catch {
    platformSession = null;
  }
  renderPlatformAuthUi();
  if (platformSession?.token) {
    refreshPlatformUsage({ silent: true }).catch(() => {});
  }
}

async function savePlatformSession(next) {
  platformSession = next;
  if (next) {
    await chrome.storage.local.set({ [PLATFORM_AUTH_STORAGE_KEY]: next });
  } else {
    await chrome.storage.local.remove(PLATFORM_AUTH_STORAGE_KEY);
  }
  renderPlatformAuthUi();
  syncChatStatusBanner();
}

function renderPlatformAuthUi() {
  const signedIn = Boolean(platformSession?.token && platformSession?.baseUrl);
  els.platformSignedOutForm?.classList.toggle('hidden', signedIn);
  els.platformSignedInCard?.classList.toggle('hidden', !signedIn);
  if (!signedIn) {
    els.platformDeleteConfirmBox?.classList.add('hidden');
    return;
  }

  if (els.platformUserEmail) {
    els.platformUserEmail.textContent = platformSession.user?.email || 'Signed in';
  }

  const pct = Math.max(0, Math.min(100, Math.round(platformUsage?.primaryWindow?.percentUsed ?? 0)));
  if (els.platformUsagePercent) {
    els.platformUsagePercent.textContent = `${pct}%`;
  }
  if (els.platformUsageRingFill) {
    const offset = USAGE_RING_CIRCUMFERENCE * (1 - pct / 100);
    els.platformUsageRingFill.setAttribute('stroke-dasharray', USAGE_RING_CIRCUMFERENCE.toFixed(1));
    els.platformUsageRingFill.setAttribute('stroke-dashoffset', offset.toFixed(1));
    els.platformUsageRingFill.classList.toggle('usage-warn', pct >= 75 && pct < 100);
    els.platformUsageRingFill.classList.toggle('usage-full', pct >= 100);
  }
  if (els.platformTierBadge) {
    const tierName = platformUsage?.tierName || 'Pax Cloud';
    const mult = platformUsage?.multiplierLabel ? ` · ${platformUsage.multiplierLabel}` : '';
    els.platformTierBadge.textContent = `${tierName}${mult}`;
  }
  if (els.platformUsageReset) {
    const resetAt = platformUsage?.primaryWindow?.resetAt;
    if (resetAt) {
      const dt = new Date(resetAt);
      els.platformUsageReset.textContent = Number.isNaN(dt.getTime())
        ? `${pct}% used`
        : `${pct}% used • Resets ${dt.toLocaleDateString()}`;
    } else {
      els.platformUsageReset.textContent = `${pct}% used`;
    }
  }
}

async function refreshPlatformUsage({ silent = false } = {}) {
  if (!platformSession?.token || !platformSession?.baseUrl) return;
  try {
    platformUsage = await fetchPlatformUsageSummary({
      baseUrl: platformSession.baseUrl,
      token: platformSession.token,
    });
    if (
      platformUsage &&
      platformUsage.freeStage2Unlocked === false &&
      bridgeRegistry.getAll().length > 0
    ) {
      const unlocked = await unlockPlatformStage2({
        baseUrl: platformSession.baseUrl,
        token: platformSession.token,
      }).catch(() => null);
      if (unlocked?.usage) {
        platformUsage = unlocked.usage;
      }
    }
    renderPlatformAuthUi();
    if (!silent && els.platformUsageStatus) {
      setFormStatus(els.platformUsageStatus, 'Usage refreshed.', 'ok');
    }
  } catch (err) {
    if (err?.status === 401) {
      await savePlatformSession(null);
      if (els.platformAuthStatus) {
        setFormStatus(els.platformAuthStatus, 'Session expired — please sign in again.', 'err');
      }
      return;
    }
    if (!silent && els.platformUsageStatus) {
      setFormStatus(els.platformUsageStatus, err?.message || String(err), 'err');
    }
  }
}

async function handlePlatformAuthSubmit() {
  const baseUrl = normalizePlatformBaseUrl(els.platformBaseUrl?.value || '');
  const email = els.platformEmailInput?.value.trim() || '';
  const password = els.platformPasswordInput?.value || '';
  const name = els.platformNameInput?.value.trim() || '';
  if (!baseUrl) {
    setFormStatus(els.platformAuthStatus, 'Enter a valid Pax Platform https:// URL first.', 'err');
    return;
  }
  if (!email || !password) {
    setFormStatus(els.platformAuthStatus, 'Email and password are required.', 'err');
    return;
  }

  els.platformAuthSubmitBtn.disabled = true;
  setFormStatus(
    els.platformAuthStatus,
    platformAuthFormMode === 'signup' ? 'Creating account...' : 'Signing in...',
    'muted'
  );
  try {
    const session =
      platformAuthFormMode === 'signup'
        ? await signUpPlatformEmail({ baseUrl, name, email, password })
        : await signInPlatformEmail({ baseUrl, email, password });
    chatSettings.platformBaseUrl = baseUrl;
    await saveChatSettings({ showIndicator: false });
    await savePlatformSession(session);
    if (els.platformPasswordInput) els.platformPasswordInput.value = '';
    setFormStatus(els.platformAuthStatus, '', 'muted');
    await refreshPlatformUsage({ silent: true });
  } catch (err) {
    setFormStatus(els.platformAuthStatus, err?.message || String(err), 'err');
  } finally {
    els.platformAuthSubmitBtn.disabled = false;
  }
}

async function handlePlatformSignOut() {
  const prev = platformSession;
  platformUsage = null;
  await savePlatformSession(null);
  if (prev?.baseUrl && prev?.token) {
    signOutPlatform({ baseUrl: prev.baseUrl, token: prev.token }).catch(() => {});
  }
}

async function handlePlatformDeleteAccount() {
  if (!platformSession?.token || !platformSession?.baseUrl) return;
  els.platformDeleteConfirmBtn.disabled = true;
  try {
    await deletePlatformAccount({
      baseUrl: platformSession.baseUrl,
      token: platformSession.token,
    });
    platformUsage = null;
    await savePlatformSession(null);
    els.platformDeleteConfirmBox?.classList.add('hidden');
    setFormStatus(els.platformAuthStatus, 'Account deleted.', 'ok');
  } catch (err) {
    setFormStatus(els.platformUsageStatus, `Delete failed: ${err?.message || String(err)}`, 'err');
  } finally {
    els.platformDeleteConfirmBtn.disabled = false;
  }
}

function getManagedAdminBridge() {
  if (!activeAdminBridgeId) return null;
  return bridgeRegistry.getBridges().find((b) => b.id === activeAdminBridgeId) || null;
}

function closeMachineAdmin() {
  activeAdminBridgeId = null;
  els.machineAdminPanel?.classList.add('hidden');
}

async function openMachineAdmin(bridge) {
  if (!bridge) return;
  activeAdminBridgeId = bridge.id;
  els.addBridgePanel?.classList.add('hidden');
  els.machineAdminPanel?.classList.remove('hidden');
  if (els.machineAdminTitle) {
    els.machineAdminTitle.textContent = `Manage: ${bridge.name || bridge.lastSeenBridgeName || bridge.bridgeId}`;
  }
  if (els.machineAdminMeta) {
    els.machineAdminMeta.textContent = `${bridge.httpUrl} • ${bridge.authMode === 'ed25519' ? 'Ed25519' : 'Bearer'}`;
  }
  if (els.machineUpdateApplyBtn) els.machineUpdateApplyBtn.classList.add('hidden');
  await loadMachineAdminConfig();
}

async function loadMachineAdminConfig() {
  const bridge = getManagedAdminBridge();
  if (!bridge || !els.machineConfigList) return;
  els.machineConfigList.textContent = '';
  setFormStatus(els.machineConfigStatus, 'Loading live bridge runtime config...', 'muted');
  try {
    const authSigner =
      bridge.authMode === 'ed25519' ? createPaxRequestSigner(await ensureDeviceIdentity()) : null;
    const [health, cfgData] = await Promise.all([
      probeBridgeHealth(bridge.httpUrl, {
        token: bridge.authMode === 'bearer' ? bridge.token : '',
        authSigner,
      }),
      fetchBridgeConfig(bridge, { authSigner }),
    ]);

    if (els.machineAdminAgents) {
      els.machineAdminAgents.textContent = '';
      for (const ag of health.agents || []) {
        const chip = document.createElement('span');
        chip.className = `bridge-pill${ag.available ? ' bridge-pill-ed25519' : ''}`;
        chip.textContent = `${ag.name}${ag.available ? '' : ' (off)'}`;
        els.machineAdminAgents.appendChild(chip);
      }
    }

    const entries = cfgData?.config || cfgData?.keys || {};
    const keys = Object.keys(entries).slice(0, 18);
    if (keys.length === 0) {
      setFormStatus(els.machineConfigStatus, 'No configurable runtime keys returned.', 'muted');
      return;
    }

    for (const key of keys) {
      const meta = entries[key];
      const val = meta && typeof meta === 'object' && 'value' in meta ? meta.value : meta;
      const tier = meta && typeof meta === 'object' && meta.tier ? `T${meta.tier}` : '';
      const row = document.createElement('div');
      row.className = 'admin-config-row';

      const kSpan = document.createElement('span');
      kSpan.className = 'admin-config-key';
      kSpan.title = meta?.description || key;
      kSpan.textContent = tier ? `[${tier}] ${key}` : key;

      const controls = document.createElement('div');
      controls.className = 'admin-config-controls';

      let inputEl;
      if (typeof val === 'boolean') {
        inputEl = document.createElement('input');
        inputEl.type = 'checkbox';
        inputEl.checked = val;
      } else {
        inputEl = document.createElement('input');
        inputEl.type = typeof val === 'number' ? 'number' : 'text';
        inputEl.value = val == null ? '' : String(val);
      }

      const saveBtn = document.createElement('button');
      saveBtn.type = 'button';
      saveBtn.className = 'btn-link';
      saveBtn.textContent = 'Apply';
      saveBtn.addEventListener('click', async () => {
        const nextVal =
          typeof val === 'boolean'
            ? inputEl.checked
            : typeof val === 'number'
              ? Number(inputEl.value)
              : inputEl.value;
        saveBtn.disabled = true;
        try {
          let res = await patchBridgeConfig(bridge, { [key]: nextVal }, { confirmed: false, authSigner });
          if (res?.requires_confirmation) {
            const ok = window.confirm(
              `Tier 2 setting '${key}' requires confirmation on ${bridge.name || 'this bridge'}. Apply change?`
            );
            if (!ok) {
              setFormStatus(els.machineConfigStatus, `Cancelled change to ${key}.`, 'muted');
              return;
            }
            res = await patchBridgeConfig(bridge, { [key]: nextVal }, { confirmed: true, authSigner });
          }
          setFormStatus(
            els.machineConfigStatus,
            res?.applied ? `Updated ${key}.` : `No change applied for ${key}.`,
            'ok'
          );
        } catch (err) {
          setFormStatus(els.machineConfigStatus, err?.message || String(err), 'err');
        } finally {
          saveBtn.disabled = false;
        }
      });

      controls.append(inputEl, saveBtn);
      row.append(kSpan, controls);
      els.machineConfigList.appendChild(row);
    }
    setFormStatus(els.machineConfigStatus, `Loaded ${keys.length} runtime config keys.`, 'ok');
  } catch (err) {
    setFormStatus(els.machineConfigStatus, `Could not load config: ${err?.message || String(err)}`, 'err');
  }
}

async function handleResetMachineConfig() {
  const bridge = getManagedAdminBridge();
  if (!bridge) return;
  if (!window.confirm(`Reset runtime config overrides to defaults on ${bridge.name || 'this bridge'}?`)) {
    return;
  }
  try {
    const authSigner =
      bridge.authMode === 'ed25519' ? createPaxRequestSigner(await ensureDeviceIdentity()) : null;
    await resetBridgeConfig(bridge, null, { authSigner });
    setFormStatus(els.machineConfigStatus, 'Reset to defaults.', 'ok');
    await loadMachineAdminConfig();
  } catch (err) {
    setFormStatus(els.machineConfigStatus, err?.message || String(err), 'err');
  }
}

async function handleCheckMachineUpdates() {
  const bridge = getManagedAdminBridge();
  if (!bridge) return;
  setFormStatus(els.machineUpdateInfo, 'Checking bridge update status...', 'muted');
  try {
    const authSigner =
      bridge.authMode === 'ed25519' ? createPaxRequestSigner(await ensureDeviceIdentity()) : null;
    const status = await fetchBridgeUpdateStatus(bridge, { refresh: true, authSigner });
    const current = status.current_version || status.current_sha || 'unknown';
    const available = Boolean(status.update_available);
    setFormStatus(
      els.machineUpdateInfo,
      available
        ? `Update available (current: ${current} → latest: ${status.latest_sha || status.latest_version || 'newer'}).`
        : `Up to date (${current}, channel: ${status.channel || 'main'}).`,
      available ? 'ok' : 'muted'
    );
    els.machineUpdateApplyBtn?.classList.toggle('hidden', !available);
  } catch (err) {
    setFormStatus(els.machineUpdateInfo, err?.message || String(err), 'err');
  }
}

async function handleApplyMachineUpdate() {
  const bridge = getManagedAdminBridge();
  if (!bridge) return;
  els.machineUpdateApplyBtn.disabled = true;
  setFormStatus(els.machineUpdateInfo, 'Applying bridge update...', 'muted');
  try {
    const authSigner =
      bridge.authMode === 'ed25519' ? createPaxRequestSigner(await ensureDeviceIdentity()) : null;
    const res = await applyBridgeUpdate(bridge, { authSigner });
    setFormStatus(
      els.machineUpdateInfo,
      res?.message || 'Bridge update initiated — reconnecting shortly.',
      'ok'
    );
    els.machineUpdateApplyBtn.classList.add('hidden');
  } catch (err) {
    setFormStatus(els.machineUpdateInfo, err?.message || String(err), 'err');
  } finally {
    els.machineUpdateApplyBtn.disabled = false;
  }
}

function previewSelectedVoice() {
  const name = els.voiceName?.value || DEFAULT_LIVE_VOICE;
  if (typeof window === 'undefined' || !('speechSynthesis' in window)) {
    if (els.voicePreviewHint) {
      els.voicePreviewHint.textContent = 'Offline browser speech preview unavailable in this browser.';
    }
    return;
  }
  try {
    window.speechSynthesis.cancel();
    const utter = new SpeechSynthesisUtterance(
      `Hi, I'm Pax using the ${name} voice profile. Offline preview works standalone.`
    );
    const voices = window.speechSynthesis.getVoices();
    if (voices.length > 0) {
      const idx = Math.max(0, ['Kore', 'Aoede', 'Puck', 'Charon', 'Fenrir', 'Zephyr', 'Leda', 'Orus'].indexOf(name));
      utter.voice = voices[idx % voices.length];
    }
    window.speechSynthesis.speak(utter);
    if (els.voicePreviewHint) {
      els.voicePreviewHint.textContent = `Playing offline preview for ${name}...`;
    }
  } catch (err) {
    if (els.voicePreviewHint) {
      els.voicePreviewHint.textContent = `Preview unavailable: ${err?.message || String(err)}`;
    }
  }
}

async function handleImportChatGptArchiveFile(file) {
  if (!file) return;
  const primary = bridgeRegistry.getPrimaryMemoryBridge() || bridgeRegistry.getEnabledBridges()[0];
  if (!primary) {
    setFormStatus(
      els.importChatGptStatus,
      'Pair a Bridge first to import your ChatGPT archive into its SQLite FTS5 store.',
      'err'
    );
    return;
  }

  setFormStatus(els.importChatGptStatus, `Parsing ${file.name}...`, 'muted');
  try {
    const raw = await file.text();
    const threads = parseChatGptExportJson(raw);
    if (threads.length === 0) {
      setFormStatus(els.importChatGptStatus, 'No readable conversations found in JSON.', 'err');
      return;
    }

    const authSigner =
      primary.authMode === 'ed25519' ? createPaxRequestSigner(await ensureDeviceIdentity()) : null;
    let imported = 0;
    for (const thread of threads) {
      const res = await syncChatGptThread({
        httpUrl: primary.httpUrl,
        token: primary.authMode === 'bearer' ? primary.token : '',
        authSigner,
        thread,
      });
      if (res.ok) imported += 1;
    }
    setFormStatus(
      els.importChatGptStatus,
      `Imported ${imported}/${threads.length} ChatGPT conversations to ${primary.name || 'Bridge'}.`,
      'ok'
    );
  } catch (err) {
    setFormStatus(els.importChatGptStatus, err?.message || String(err), 'err');
  } finally {
    if (els.importChatGptArchiveInput) els.importChatGptArchiveInput.value = '';
  }
}

async function handleExportBridgeMemory() {
  const primary = bridgeRegistry.getPrimaryMemoryBridge() || bridgeRegistry.getEnabledBridges()[0];
  if (!primary) return;
  try {
    const authSigner =
      primary.authMode === 'ed25519' ? createPaxRequestSigner(await ensureDeviceIdentity()) : null;
    const data = await exportBridgeMemory(primary, { authSigner });
    const blob = new Blob([JSON.stringify(data, null, 2)], { type: 'application/json' });
    const url = URL.createObjectURL(blob);
    const a = document.createElement('a');
    a.href = url;
    a.download = `pax-bridge-memory-${new Date().toISOString().slice(0, 10)}.json`;
    a.click();
    setTimeout(() => URL.revokeObjectURL(url), 1000);
    setFormStatus(els.bridgeMemoryStatus, 'Exported bridge memory JSON.', 'ok');
  } catch (err) {
    setFormStatus(els.bridgeMemoryStatus, err?.message || String(err), 'err');
  }
}

async function handleClearBridgeMemory() {
  const primary = bridgeRegistry.getPrimaryMemoryBridge() || bridgeRegistry.getEnabledBridges()[0];
  if (!primary) return;
  if (!window.confirm(`Clear all shared SQLite memory on ${primary.name || 'this bridge'}?`)) return;
  try {
    const authSigner =
      primary.authMode === 'ed25519' ? createPaxRequestSigner(await ensureDeviceIdentity()) : null;
    await clearBridgeMemory(primary, { authSigner });
    setFormStatus(els.bridgeMemoryStatus, 'Bridge memory cleared.', 'ok');
  } catch (err) {
    setFormStatus(els.bridgeMemoryStatus, err?.message || String(err), 'err');
  }
}

function renderQuickPrompts() {
  const prompts = Array.isArray(chatSettings.quickPrompts) ? chatSettings.quickPrompts : [];
  if (els.quickPromptsBar) {
    els.quickPromptsBar.textContent = '';
    for (const prompt of prompts) {
      const btn = document.createElement('button');
      btn.type = 'button';
      btn.className = 'quick-prompt-chip';
      btn.textContent = prompt;
      btn.addEventListener('click', () => {
        els.chatInput.value = prompt;
        autoResizeInput();
        handleSendMessage();
      });
      els.quickPromptsBar.appendChild(btn);
    }
    const showQuick = store.messages.length === 0 && prompts.length > 0;
    els.quickPromptsBar.classList.toggle('hidden', !showQuick);
  }

  if (els.quickPromptsList) {
    els.quickPromptsList.textContent = '';
    prompts.forEach((prompt, idx) => {
      const row = document.createElement('div');
      row.className = 'quick-prompt-item';
      const span = document.createElement('span');
      span.textContent = prompt;
      const del = document.createElement('button');
      del.type = 'button';
      del.className = 'btn-link btn-link-danger';
      del.textContent = 'Remove';
      del.addEventListener('click', () => {
        chatSettings.quickPrompts = prompts.filter((_, i) => i !== idx);
        renderQuickPrompts();
        saveChatSettings({ showIndicator: true });
      });
      row.append(span, del);
      els.quickPromptsList.appendChild(row);
    });
  }
}

function handleExportDiagnostics() {
  const payload = {
    exportedAt: new Date().toISOString(),
    extensionVersion: chrome.runtime?.getManifest?.().version || 'unknown',
    authMode: chatSettings.authMode,
    managedSignedIn: Boolean(platformSession?.token),
    hasByokApiKey: Boolean(chatSettings.geminiApiKey.trim()),
    textRoutingMode: chatSettings.textRoutingMode,
    activeRoute: updateTextRouteStatus().label,
    voiceSettings: {
      voiceName: chatSettings.voiceName,
      bargeInEnabled: chatSettings.bargeInEnabled,
      liveTranscription: chatSettings.liveTranscription,
      clientVadEnabled: chatSettings.clientVadEnabled,
    },
    incognitoMode: chatSettings.incognitoMode,
    pairedBridgeCount: bridgeRegistry.getBridges().length,
    bridges: bridgeRegistry.getBridges().map((b) => ({
      id: b.id,
      name: b.name,
      authMode: b.authMode,
      enabled: b.enabled,
      isPrimaryMemory: b.isPrimaryMemory,
    })),
    mcpSummary: lastMcpAggregateState
      ? {
          status: lastMcpAggregateState.status,
          connectedCount: lastMcpAggregateState.connectedCount,
          totalEnabled: lastMcpAggregateState.totalEnabled,
          toolCount: lastMcpAggregateState.toolCount,
        }
      : null,
    localHistoryCount: store.messages.length,
    deviceId: deviceIdentity?.deviceId || null,
  };
  const blob = new Blob([JSON.stringify(payload, null, 2)], { type: 'application/json' });
  const url = URL.createObjectURL(blob);
  const a = document.createElement('a');
  a.href = url;
  a.download = `pax-diagnostics-${new Date().toISOString().slice(0, 10)}.json`;
  a.click();
  setTimeout(() => URL.revokeObjectURL(url), 1000);
}

// ---------------------------------------------------------------------------
// Event Wiring (strict MV3 CSP — zero inline handlers)
// ---------------------------------------------------------------------------
els.tabChatBtn.addEventListener('click', () => switchTab('chat'));
els.tabActivityBtn?.addEventListener('click', () => switchTab('activity'));
els.tabSettingsBtn.addEventListener('click', () => switchTab('settings'));
els.routePill?.addEventListener('click', () => switchTab('settings'));
els.mcpPill.addEventListener('click', () => switchTab('settings'));
els.wsPill.addEventListener('click', () => switchTab('settings'));

els.topPairBridgeBtn?.addEventListener('click', () => {
  switchTab('settings');
  openAddBridgeForm({ mode: 'pair' });
});
els.toggleTopSessionsBtn?.addEventListener('click', () => {
  topSessionsCollapsed = !topSessionsCollapsed;
  renderSessionsUi();
});
els.openActivityFromTopBtn?.addEventListener('click', () => switchTab('activity'));

els.refreshSessionsBtn?.addEventListener('click', () => refreshFleetSessions({ silent: false }));
els.toggleDispatchFormBtn?.addEventListener('click', () => {
  const opening = els.dispatchJobForm?.classList.contains('hidden');
  els.dispatchJobForm?.classList.toggle('hidden');
  if (opening) {
    populateDispatchFormOptions();
    els.dispatchPromptInput?.focus();
  }
});
els.cancelDispatchFormBtn?.addEventListener('click', () => {
  els.dispatchJobForm?.classList.add('hidden');
});
els.dispatchBridgeSelect?.addEventListener('change', () => populateDispatchFormOptions());
els.submitDispatchJobBtn?.addEventListener('click', () => handleDispatchJobSubmit());

for (const filterBtn of [
  els.activityFilterAllBtn,
  els.activityFilterRunningBtn,
  els.activityFilterDoneBtn,
]) {
  filterBtn?.addEventListener('click', () => {
    activityFilter = filterBtn.getAttribute('data-filter') || 'all';
    for (const b of [
      els.activityFilterAllBtn,
      els.activityFilterRunningBtn,
      els.activityFilterDoneBtn,
    ]) {
      b?.classList.toggle('active', b === filterBtn);
    }
    renderSessionsUi();
  });
}

els.closeSessionDetailBtn?.addEventListener('click', () => {
  selectedSessionRef = null;
  selectedSessionDetail = null;
  els.sessionDetailPanel?.classList.add('hidden');
});
els.refreshSessionDetailBtn?.addEventListener('click', () => refreshSelectedSessionDetail({ silent: false }));
els.copySessionOutputBtn?.addEventListener('click', () => {
  const txt = els.sessionDetailOutput?.textContent || '';
  if (txt) {
    navigator.clipboard?.writeText(txt).catch(() => {});
  }
});
els.cancelSessionDetailBtn?.addEventListener('click', () => {
  if (selectedSessionRef) {
    cancelSessionFromList(selectedSessionRef.bridgeId, selectedSessionRef.jobId);
  }
});

els.authModeManagedBtn?.addEventListener('click', () => {
  chatSettings.authMode = 'managed';
  renderAuthModeTabs();
  saveChatSettings({ showIndicator: false });
});
els.authModeByokBtn?.addEventListener('click', () => {
  chatSettings.authMode = 'byok';
  renderAuthModeTabs();
  saveChatSettings({ showIndicator: false });
});
els.platformSignInTabBtn?.addEventListener('click', () => setPlatformFormMode('signin'));
els.platformSignUpTabBtn?.addEventListener('click', () => setPlatformFormMode('signup'));
els.platformAuthSubmitBtn?.addEventListener('click', () => handlePlatformAuthSubmit());
els.platformBillingBtn?.addEventListener('click', () => {
  const base = normalizePlatformBaseUrl(platformSession?.baseUrl || chatSettings.platformBaseUrl);
  if (!base) return;
  const targetUrl = `${base}/dashboard`;
  if (typeof chrome !== 'undefined' && chrome.tabs?.create) {
    chrome.tabs.create({ url: targetUrl });
  } else {
    window.open(targetUrl, '_blank', 'noopener,noreferrer');
  }
});
els.platformRefreshUsageBtn?.addEventListener('click', () => refreshPlatformUsage({ silent: false }));
els.platformSignOutBtn?.addEventListener('click', () => handlePlatformSignOut());
els.platformDeleteAccountBtn?.addEventListener('click', () => {
  els.platformDeleteConfirmBox?.classList.toggle('hidden');
});
els.platformDeleteCancelBtn?.addEventListener('click', () => {
  els.platformDeleteConfirmBox?.classList.add('hidden');
});
els.platformDeleteConfirmBtn?.addEventListener('click', () => handlePlatformDeleteAccount());

els.closeMachineAdminBtn?.addEventListener('click', () => closeMachineAdmin());
els.machineConfigReloadBtn?.addEventListener('click', () => loadMachineAdminConfig());
els.machineConfigResetBtn?.addEventListener('click', () => handleResetMachineConfig());
els.machineUpdateCheckBtn?.addEventListener('click', () => handleCheckMachineUpdates());
els.machineUpdateApplyBtn?.addEventListener('click', () => handleApplyMachineUpdate());

els.previewVoiceBtn?.addEventListener('click', () => previewSelectedVoice());
els.importChatGptArchiveBtn?.addEventListener('click', () => els.importChatGptArchiveInput?.click());
els.importChatGptArchiveInput?.addEventListener('change', () => {
  const file = els.importChatGptArchiveInput.files?.[0];
  if (file) handleImportChatGptArchiveFile(file);
});
els.clearLocalHistoryBtn?.addEventListener('click', async () => {
  await store.clear();
  renderTimeline();
});
els.exportBridgeMemoryBtn?.addEventListener('click', () => handleExportBridgeMemory());
els.clearBridgeMemoryBtn?.addEventListener('click', () => handleClearBridgeMemory());
els.copyDeviceIdBtn?.addEventListener('click', async () => {
  const id = deviceIdentity?.deviceId || '';
  if (id && navigator.clipboard?.writeText) {
    await navigator.clipboard.writeText(id).catch(() => {});
    els.copyDeviceIdBtn.textContent = 'Copied';
    setTimeout(() => {
      els.copyDeviceIdBtn.textContent = 'Copy ID';
    }, 1500);
  }
});
els.addQuickPromptBtn?.addEventListener('click', () => {
  const val = els.quickPromptInput?.value.trim() || '';
  if (!val) return;
  chatSettings.quickPrompts = [...(chatSettings.quickPrompts || []), val].slice(0, 12);
  els.quickPromptInput.value = '';
  renderQuickPrompts();
  saveChatSettings({ showIndicator: true });
});
els.exportDiagnosticsBtn?.addEventListener('click', () => handleExportDiagnostics());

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

// Attachment CTA (+ menu), File Picker, Tab Screenshot Capture, Clipboard Paste & Drag-Drop
els.attachBtn?.addEventListener('click', (e) => {
  e.stopPropagation();
  const opening = els.attachMenu?.classList.contains('hidden');
  els.attachMenu?.classList.toggle('hidden', !opening);
  els.attachBtn.setAttribute('aria-expanded', opening ? 'true' : 'false');
});

els.attachFilesMenuBtn?.addEventListener('click', () => {
  closeAttachMenu();
  els.fileUploadInput?.click();
});

els.captureTabMenuBtn?.addEventListener('click', () => {
  captureVisibleTabScreenshot();
});

els.recordScreenMenuBtn?.addEventListener('click', () => {
  startOrStopScreenRecording('chat');
});

els.recordScreenChipBtn?.addEventListener('click', () => {
  startOrStopScreenRecording('chat');
});

els.annotatePageBtn?.addEventListener('click', () => {
  togglePageAnnotator({ fromRecording: screenRecorder.isRecording });
});

els.annotatePageMenuBtn?.addEventListener('click', () => {
  togglePageAnnotator({ fromRecording: screenRecorder.isRecording });
});

els.toggleRecMicBtn?.addEventListener('click', () => {
  if (screenRecorder.micStatus === 'permission_required') {
    openMicPermissionTabForRecording();
    return;
  }
  screenRecorder.toggleMicMuted();
});

els.toggleRecDrawBtn?.addEventListener('click', () => {
  togglePageAnnotator({ fromRecording: true });
});

els.stopRecordingBtn?.addEventListener('click', () => {
  screenRecorder.stop('user').catch(() => {});
});

els.cancelRecordingBtn?.addEventListener('click', () => {
  screenRecorder.cancel();
});

els.fileUploadInput?.addEventListener('change', async () => {
  const files = Array.from(els.fileUploadInput.files || []);
  els.fileUploadInput.value = '';
  if (files.length > 0) {
    await stageAttachmentEntries(
      files.map((file) => ({ file, name: file.name, mimeType: file.type })),
      'chat'
    );
    els.chatInput?.focus();
  }
});

els.clearAttachmentsBtn?.addEventListener('click', () => {
  stagedAttachments = [];
  renderStagedAttachments();
});

document.addEventListener('click', (e) => {
  if (
    els.attachMenu &&
    !els.attachMenu.classList.contains('hidden') &&
    !els.attachMenu.contains(e.target) &&
    e.target !== els.attachBtn
  ) {
    closeAttachMenu();
  }
});

document.addEventListener('keydown', (e) => {
  if (e.key === 'Escape') {
    closeAttachMenu();
  }
});

// Paste screenshots or copied files directly into Chat composer / Chat tab
els.chatTab?.addEventListener('paste', async (e) => {
  const extracted = extractFilesFromClipboard(e.clipboardData);
  if (extracted.length === 0) return;
  const plainText = e.clipboardData?.getData?.('text/plain')?.trim() || '';
  if (!plainText) {
    e.preventDefault();
  }
  await stageAttachmentEntries(extracted, 'chat');
});

// Drag & drop files/images anywhere onto Chat tab
const hasDraggedFiles = (e) =>
  Array.from(e.dataTransfer?.types || []).includes('Files');

els.chatTab?.addEventListener('dragenter', (e) => {
  if (!hasDraggedFiles(e)) return;
  e.preventDefault();
  chatDragDepth += 1;
  els.dropZoneOverlay?.classList.remove('hidden');
});

els.chatTab?.addEventListener('dragover', (e) => {
  if (!hasDraggedFiles(e)) return;
  e.preventDefault();
  if (e.dataTransfer) e.dataTransfer.dropEffect = 'copy';
});

els.chatTab?.addEventListener('dragleave', (e) => {
  if (!hasDraggedFiles(e)) return;
  chatDragDepth = Math.max(0, chatDragDepth - 1);
  if (chatDragDepth === 0) {
    els.dropZoneOverlay?.classList.add('hidden');
  }
});

els.chatTab?.addEventListener('drop', async (e) => {
  if (!hasDraggedFiles(e)) return;
  e.preventDefault();
  chatDragDepth = 0;
  els.dropZoneOverlay?.classList.add('hidden');
  const extracted = extractFilesFromDataTransfer(e.dataTransfer);
  if (extracted.length > 0) {
    await stageAttachmentEntries(extracted, 'chat');
    els.chatInput?.focus();
  }
});

// Activity tab + Dispatch attachments (file picker + screen recording + screenshot paste)
els.dispatchAttachBtn?.addEventListener('click', () => {
  els.dispatchFileInput?.click();
});

els.dispatchRecordScreenBtn?.addEventListener('click', () => {
  startOrStopScreenRecording('dispatch');
});

els.dispatchFileInput?.addEventListener('change', async () => {
  const files = Array.from(els.dispatchFileInput.files || []);
  els.dispatchFileInput.value = '';
  if (files.length > 0) {
    await stageAttachmentEntries(
      files.map((file) => ({ file, name: file.name, mimeType: file.type })),
      'dispatch'
    );
  }
});

els.dispatchPromptInput?.addEventListener('paste', async (e) => {
  const extracted = extractFilesFromClipboard(e.clipboardData);
  if (extracted.length === 0) return;
  const plainText = e.clipboardData?.getData?.('text/plain')?.trim() || '';
  if (!plainText) {
    e.preventDefault();
  }
  await stageAttachmentEntries(extracted, 'dispatch');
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

for (const input of [els.geminiApiKey, els.textModelCustom, els.liveModelCustom, els.platformBaseUrl].filter(Boolean)) {
  input.addEventListener('input', scheduleChatSettingsAutoSave);
}
for (const control of [
  els.voiceName,
  els.memorySync,
  els.textRoutingModeSelect,
  els.attachActiveTabDefault,
  els.bargeInEnabled,
  els.liveTranscription,
  els.clientVadEnabled,
  els.incognitoMode,
  els.themeSelect,
].filter(Boolean)) {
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
      } else if (msg?.type === 'annotatorState') {
        isAnnotatingPage = Boolean(msg.active);
        if (!isAnnotatingPage) annotatorStartedDuringRecording = false;
        renderAnnotatorButton();
      } else if (msg?.type === 'elementPicked' && msg.element) {
        attachPickedElement(msg.element, { multi: Boolean(msg.multi) });
      } else if (msg?.type === 'pickerError' && msg.error) {
        isPickingElement = false;
        renderPickerButton();
        showBanner(msg.error, { level: 'warn' });
      } else if (msg?.type === 'micPermissionGranted') {
        if (pendingVoiceAfterMicGrant) {
          pendingVoiceAfterMicGrant = false;
          startVoiceSession();
        }
        if (pendingMicGrantForRecording) {
          pendingMicGrantForRecording = false;
          showBanner('Microphone enabled — your next screen recording will include voice narration!', {
            level: 'info',
          });
        }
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
  if (sessionsPollTimer !== null) {
    clearTimeout(sessionsPollTimer);
    sessionsPollTimer = null;
  }
  if (isPickingElement) {
    sendBgAction('stopElementPicker').catch(() => {});
  }
  if (isAnnotatingPage) {
    sendBgAction('stopPageAnnotator').catch(() => {});
  }
  screenRecorder.cancel();
  micCapture.stop();
  playbackQueue.close();
  liveClient.close();
  mcpClient.close();
});

// Bootstrap: load persisted chat settings, platform session, timeline, and multi-bridge registry
(async () => {
  await Promise.all([
    loadChatSettings(),
    loadPlatformSession(),
    store.load(),
    ensureDeviceIdentity().catch(() => null),
  ]);
  renderTimeline();
  renderQuickPrompts();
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
  renderTopBridgesStrip();
  await syncMcpConfigAndConnect();
  refreshFleetSessions({ silent: true }).catch(() => {});
  syncChatStatusBanner();
  renderCredentialSyncStatus().catch(() => {});
  const tabRes = await sendBgAction('getActiveTab').catch(() => null);
  if (tabRes?.tab) {
    activeTabMeta = tabRes.tab;
    renderActiveTabChip();
  }
})();
