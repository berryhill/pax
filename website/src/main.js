import './styles/main.css';

const THEME_STORAGE_KEY = 'pax-site-theme';

const ORB_STATES = {
  listening: {
    label: 'Listening · Lane 1 Gemini Direct',
    channel: 'voice · full-duplex VAD',
    latency: 'barge-in ready',
    line: '“Kick off the test suite on workstation-1 and inspect the open PR diff in Chrome.”',
  },
  speaking: {
    label: 'Speaking · Turn-Aware Push-Back',
    channel: 'notifications/fleet_update',
    latency: 'streaming audio',
    line: '“Workstation-1 finished all 148 bridge tests green, and PR #118 is ready to merge.”',
  },
  executing: {
    label: 'Dispatching · Async Fleet Bridge',
    channel: 'dispatch_task → agy + hermes',
    latency: 'non-blocking',
    line: '“Queued parallel tasks across workstation-1 and workstation-2 — voice stays unblocked.”',
  },
  idle: {
    label: 'Ready · Multi-Bridge Connected',
    channel: 'ed25519 · 2 bridges synced',
    latency: 'standby',
    line: '“Paired with workstation-1 and workstation-2 over mutual Ed25519. Tap or speak anytime.”',
  },
};

const QUICKSTART_TABS = {
  bridge: {
    hint: 'Run a per-workstation FastAPI MCP SSE bridge (Linux / macOS)',
    code: `git clone https://github.com/berryhill/pax.git
cd pax/bridge
cp fleet_context.example.md fleet_context.md
./start.sh

# Verify bridge identity & Ed25519 status
curl http://127.0.0.1:8765/health`,
  },
  android: {
    hint: 'Build & sideload the Android client (nowake flavor)',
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
    hint: 'Load the zero-build Chrome MV3 extension & connect to pax-fleet-bridge',
    code: `# 1. Open chrome://extensions and enable Developer mode
# 2. Click "Load unpacked" -> select pax/browser-extension/extension/
# 3. Open Pax Bridge Control, connect to ws://127.0.0.1:8765/ws/extension

# Optional: inspect connected browser clients via CLI
cd pax/browser-extension
node bridge/cli.js clients
node bridge/cli.js call tabs.list`,
  },
  lane2: {
    hint: 'Optional experimental Lane 2 Pipecat WebRTC media server',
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
  const buttons = document.querySelectorAll('[data-set-orb]');

  const setState = (key) => {
    const config = ORB_STATES[key];
    if (!config || !stage) return;
    stage.setAttribute('data-orb-state', key);
    if (labelEl) labelEl.textContent = config.label;
    if (channelEl) channelEl.textContent = config.channel;
    if (latencyEl) latencyEl.textContent = config.latency;
    if (lineEl) lineEl.textContent = config.line;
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

// Dual-Lane filter tabs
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
initLaneTabs();
initQuickstart();
initSwatches();
initMobileNav();
