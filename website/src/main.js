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
    channel: 'coding agent → phone voice',
    latency: 'speaking naturally',
    line: '“Your coding agent finished the updates and ran all checks. Want me to pull up the summary in Chrome on your desktop?”',
    nodes: [
      { dot: 'dot-thought', text: 'Computer · Coding Agent' },
      { dot: 'dot-live', text: 'Phone · Speaking' },
      { dot: 'dot-accent', text: 'Desktop · Chrome' },
    ],
  },
  executing: {
    label: 'You → Agents · Background Delegation',
    channel: 'phone voice → desktop & research agent',
    latency: 'working in background',
    line: '“Send that article from my desktop tab to my research agent, and tell me here when the breakdown is ready.”',
    nodes: [
      { dot: 'dot-live', text: 'Phone · Voice' },
      { dot: 'dot-accent', text: 'Desktop · Tab Context' },
      { dot: 'dot-executing', text: 'Computer · Research Agent' },
    ],
  },
  idle: {
    label: 'Always Ready · Shared Personal Context',
    channel: 'all devices & agents connected',
    latency: 'ready',
    line: '“Your phone, desktop Chrome, and computers are connected in one private context. Speak or type from anywhere.”',
    nodes: [
      { dot: 'dot-idle', text: 'Phone · Connected' },
      { dot: 'dot-accent', text: 'Chrome · Side Panel' },
      { dot: 'dot-live', text: 'Computers & Agents' },
    ],
  },
};

const DIAGRAM_FLOWS = {
  all: '<strong>Full Picture:</strong> Pax connects your phone (paired with wearables like smart glasses and gesture rings), your computer browser, and the AI agents on your machines into one shared personal context — working in both directions.',
  tab: '<strong>Phone ↔ Computer Tab:</strong> Talk to Pax on your phone — or hands-free through paired smart glasses — about the page open in Chrome on your computer, keeping your phone and browser in sync.',
  outbound: '<strong>You → Your Agents:</strong> Ask from your phone, wearables, or Chrome side panel to kick off coding, research, or web tasks on your computers — while you keep moving without waiting.',
  inbound: '<strong>Agents → You:</strong> When an agent finishes a task, finds an answer, or needs a decision, it reaches back through Pax and speaks up naturally on your phone, glasses, or browser when you are free.',
};

// Theme switcher (defaults to Dark to match Pax mobile & Chrome)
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

// Interactive Product Setup diagram filter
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
initSwatches();
initMobileNav();
