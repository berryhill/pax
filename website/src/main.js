import './styles/main.css';

const THEME_STORAGE_KEY = 'pax-site-theme';

const ORB_STATES = {
  listening: {
    label: 'Shared Context · Phone ↔ Desktop Chrome',
    channel: 'phone voice ↔ desktop chrome tab',
    latency: 'live context',
    line: '“Hey Pax, look at the tab open on my computer browser — summarize the spec and compare it with what we discussed yesterday.”',
    nodes: [
      { dot: 'dot-live', text: 'Phone · Voice' },
      { dot: 'dot-accent', text: 'Desktop · Active Tab' },
      { dot: 'dot-thought', text: 'Memory · Yesterday' },
    ],
  },
  speaking: {
    label: 'Agents → You · Proactive Spoken Update',
    channel: 'workstation agent → phone voice',
    latency: 'turn-aware',
    line: '“Your workstation agent finished the tests and opened a pull request. Want me to pull up the diff in Chrome on your desktop?”',
    nodes: [
      { dot: 'dot-thought', text: 'Workstation · Coding Agent' },
      { dot: 'dot-live', text: 'Phone · Speaking' },
      { dot: 'dot-accent', text: 'Desktop · Chrome' },
    ],
  },
  executing: {
    label: 'You → Agents · Non-Blocking Delegation',
    channel: 'phone voice → desktop & research agent',
    latency: 'running in background',
    line: '“Send that article from my desktop tab to my research agent, and tell me here when the breakdown is ready.”',
    nodes: [
      { dot: 'dot-live', text: 'Phone · Voice' },
      { dot: 'dot-accent', text: 'Desktop · Tab Context' },
      { dot: 'dot-executing', text: 'Workstation · Research Agent' },
    ],
  },
  idle: {
    label: 'Always Ready · Encrypted Personal Mesh',
    channel: 'shared context · all devices linked',
    latency: 'standby',
    line: '“Your phone, desktop Chrome, and two computers are bridged in one private context. Speak or type from anywhere.”',
    nodes: [
      { dot: 'dot-idle', text: 'Android · Connected' },
      { dot: 'dot-accent', text: 'Chrome · Side Panel' },
      { dot: 'dot-live', text: '2 Computers + Agents' },
    ],
  },
};

const QUICKSTART_TABS = {
  bridge: {
    hint: 'Run a lightweight Pax bridge on your Linux or macOS machine',
    code: `git clone https://github.com/berryhill/pax.git
cd pax/bridge
cp fleet_context.example.md fleet_context.md
./start.sh

# Verify bridge identity & Ed25519 status
curl http://127.0.0.1:8765/health`,
  },
  android: {
    hint: 'Build & sideload the Pax Android app (nowake flavor)',
    code: `cd pax/android/app
./gradlew assembleNowakeDebug
adb install -r app/build/outputs/apk/nowake/debug/app-nowake-debug.apk

# Linux USB permission helper (Google Pixel, run once)
sudo ../../setup-adb-udev.sh`,
  },
  pair: {
    hint: 'Generate a single-use Ed25519 QR code (5-minute TTL, zero static secrets)',
    code: `cd pax/bridge
uv run pax-bridge pair \\
  --url https://workstation-1.example.ts.net:8765 \\
  --name workstation-1

# Inspect or revoke paired devices anytime
uv run pax-bridge devices list --active-only
uv run pax-bridge devices revoke <device_id>`,
  },
  chrome: {
    hint: 'Load the zero-build Chrome MV3 extension & bridge live tab context',
    code: `# 1. Open chrome://extensions and enable Developer mode
# 2. Click "Load unpacked" -> select pax/browser-extension/extension/
# 3. Open Pax Bridge Control, connect to ws://127.0.0.1:8765/ws/extension

# Optional: inspect connected browser clients via CLI
cd pax/browser-extension
node bridge/cli.js clients
node bridge/cli.js call tabs.list`,
  },
  lane2: {
    hint: 'Optional experimental Lane 2 Pipecat WebRTC multi-model server',
    code: `cd pax/pipecat-server
./start.sh

# Run Lane 2 test suite
uv run pytest tests`,
  },
};

// Theme switcher (defaults to Dark to match Android Pax v3)
function initTheme() {
  const root = document.documentElement;
  const toggleBtn = document.getElementById('theme-toggle');
  const saved = window.localStorage.getItem(THEME_STORAGE_KEY);
  const initialTheme = saved === 'light' || saved === 'dark' ? saved : 'dark';

  const applyTheme = (theme) => {
    root.setAttribute('data-theme', theme);
    const metaTheme = document.querySelector('meta[name="theme-color"]');
    if (metaTheme) {
      metaTheme.setAttribute('content', theme === 'dark' ? '#0B0F17' : '#F8FAFC');
    }
    if (toggleBtn) {
      toggleBtn.setAttribute('aria-pressed', String(theme === 'light'));
    }
  };

  applyTheme(initialTheme);

  toggleBtn?.addEventListener('click', () => {
    const next = root.getAttribute('data-theme') === 'dark' ? 'light' : 'dark';
    window.localStorage.setItem(THEME_STORAGE_KEY, next);
    applyTheme(next);
  });
}

// Toast helper
let toastTimer = null;
function showToast(message) {
  const toast = document.getElementById('copy-toast');
  if (!toast) return;
  toast.textContent = message;
  toast.hidden = false;
  if (toastTimer) window.clearTimeout(toastTimer);
  toastTimer = window.setTimeout(() => {
    toast.hidden = true;
  }, 2100);
}

async function copyText(text, label) {
  try {
    await navigator.clipboard.writeText(text);
    showToast(`Copied ${label}`);
  } catch {
    showToast(`Ready to copy: ${label}`);
  }
}

// Interactive Hero Orb state controls
function initOrbStage() {
  const stage = document.querySelector('.hero-stage');
  const labelEl = document.getElementById('stage-state-label');
  const channelEl = document.getElementById('telemetry-channel');
  const latencyEl = document.getElementById('telemetry-latency');
  const lineEl = document.getElementById('telemetry-line');
  const nodesEl = document.getElementById('telemetry-nodes');
  const buttons = document.querySelectorAll('[data-set-orb]');

  const setState = (key) => {
    const config = ORB_STATES[key];
    if (!config || !stage) return;
    stage.setAttribute('data-orb-state', key);
    if (labelEl) labelEl.textContent = config.label;
    if (channelEl) channelEl.textContent = config.channel;
    if (latencyEl) latencyEl.textContent = config.latency;
    if (lineEl) lineEl.textContent = config.line;
    if (nodesEl && Array.isArray(config.nodes)) {
      nodesEl.replaceChildren(
        ...config.nodes.map((node) => {
          const pill = document.createElement('div');
          pill.className = 'node-pill';
          const dot = document.createElement('span');
          dot.className = `status-dot ${node.dot}`;
          const text = document.createElement('span');
          text.textContent = node.text;
          pill.append(dot, text);
          return pill;
        }),
      );
    }
    buttons.forEach((btn) => {
      btn.classList.toggle('is-active', btn.getAttribute('data-set-orb') === key);
    });
  };

  buttons.forEach((btn) => {
    btn.addEventListener('click', () => {
      setState(btn.getAttribute('data-set-orb'));
    });
  });
}

const DIAGRAM_FLOWS = {
  all: '<strong>Full Setup:</strong> Android &amp; Chrome stay thin clients while per-workstation <code>pax-fleet-bridge</code> instances bridge browser tabs, shared memory, MCP tools, and async <code>agy</code> / <code>Hermes</code> agents in both directions.',
  tab: '<strong>Phone ↔ Desktop Tab:</strong> Speak on Android → signed Ed25519 MCP SSE call to <code>pax-fleet-bridge</code> → Browser Hub WebSocket (<code>/ws/extension</code>) inspects your live Chrome tab and brings full context right back into your voice conversation.',
  agents: '<strong>You ↔ Agents (Two-Way):</strong> Dispatch tasks from Android or Chrome through <code>pax-fleet-bridge</code> to <code>agy</code>, <code>Hermes</code>, or live multi-agent rooms — when done, <code>notifications/fleet_update</code> pushes spoken results back to you automatically.',
  voice: '<strong>Dual-Lane Voice:</strong> Lane 1 connects directly to Gemini Live (<code>BidiGenerateContent</code>) for daily low-latency speech, while optional Lane 2 routes WebRTC audio + video through <code>pipecat-server/</code> (Realtime-Venus Omni / MiniCPM-o) into the same bridge mesh.',
};

// Interactive Current Setup diagram filter
function initSetupDiagram() {
  const frame = document.getElementById('setup-diagram-frame');
  const captionEl = document.getElementById('diagram-caption');
  const tabs = document.querySelectorAll('[data-diagram-flow]');
  if (!frame) return;

  tabs.forEach((tab) => {
    tab.addEventListener('click', () => {
      const flow = tab.getAttribute('data-diagram-flow') || 'all';
      frame.setAttribute('data-flow', flow);
      if (captionEl && DIAGRAM_FLOWS[flow]) {
        captionEl.innerHTML = DIAGRAM_FLOWS[flow];
      }
      tabs.forEach((item) => {
        const active = item === tab;
        item.classList.toggle('is-active', active);
        item.setAttribute('aria-selected', String(active));
      });
    });
  });
}

// Architecture filter tabs
function initLaneTabs() {
  const grid = document.getElementById('lanes-grid');
  const tabs = document.querySelectorAll('[data-lane-tab]');
  tabs.forEach((tab) => {
    tab.addEventListener('click', () => {
      const target = tab.getAttribute('data-lane-tab') || 'both';
      grid?.setAttribute('data-lane-filter', target);
      tabs.forEach((item) => {
        const active = item === tab;
        item.classList.toggle('is-active', active);
        item.setAttribute('aria-selected', String(active));
      });
    });
  });
}

// Quickstart terminal tabs & copy
function initQuickstart() {
  const tabs = document.querySelectorAll('[data-qs-tab]');
  const hintEl = document.getElementById('qs-hint');
  const codeEl = document.getElementById('qs-code');
  const copyBtn = document.getElementById('qs-copy-btn');
  let activeKey = 'bridge';

  const selectTab = (key) => {
    const tabData = QUICKSTART_TABS[key];
    if (!tabData) return;
    activeKey = key;
    if (hintEl) hintEl.textContent = tabData.hint;
    if (codeEl) codeEl.textContent = tabData.code;
    tabs.forEach((btn) => {
      const active = btn.getAttribute('data-qs-tab') === key;
      btn.classList.toggle('is-active', active);
      btn.setAttribute('aria-selected', String(active));
    });
  };

  tabs.forEach((btn) => {
    btn.addEventListener('click', () => {
      selectTab(btn.getAttribute('data-qs-tab'));
    });
  });

  copyBtn?.addEventListener('click', () => {
    const text = QUICKSTART_TABS[activeKey]?.code || '';
    copyText(text, `${activeKey} commands`);
  });
}

// Swatch click-to-copy
function initSwatches() {
  document.querySelectorAll('[data-copy-hex]').forEach((btn) => {
    btn.addEventListener('click', () => {
      const hex = btn.getAttribute('data-copy-hex');
      if (hex) copyText(hex, hex);
    });
  });
}

// Mobile nav drawer
function initMobileNav() {
  const btn = document.getElementById('mobile-menu-toggle');
  const nav = document.getElementById('mobile-nav');
  if (!btn || !nav) return;

  btn.addEventListener('click', () => {
    const isHidden = nav.hidden;
    nav.hidden = !isHidden;
    btn.setAttribute('aria-expanded', String(isHidden));
  });

  nav.querySelectorAll('a').forEach((link) => {
    link.addEventListener('click', () => {
      nav.hidden = true;
      btn.setAttribute('aria-expanded', 'false');
    });
  });
}

initTheme();
initOrbStage();
initSetupDiagram();
initLaneTabs();
initQuickstart();
initSwatches();
initMobileNav();
