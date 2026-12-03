import './styles/main.css';

const THEME_STORAGE_KEY = 'pax-site-theme';

const ORB_STATES = {
  listening: {
    label: 'Shared Context · Phone ↔ Laptop Chrome',
    channel: 'phone voice ↔ laptop bridge #2',
    latency: 'live context',
    line: '“Hey Pax, look at the tab open on my laptop browser — summarize the spec and have my workstation agent draft the update.”',
    nodes: [
      { dot: 'dot-live', text: 'Phone · Voice' },
      { dot: 'dot-accent', text: 'Laptop · Bridge #2' },
      { dot: 'dot-executing', text: 'Workstation · Bridge #1' },
    ],
  },
  speaking: {
    label: 'Agents → You · Proactive Spoken Update',
    channel: 'workstation bridge #1 → phone voice',
    latency: 'speaking naturally',
    line: '“Your workstation agent finished the updates and ran all checks. Want me to open the summary tab on your laptop?”',
    nodes: [
      { dot: 'dot-executing', text: 'Workstation · Bridge #1' },
      { dot: 'dot-live', text: 'Phone · Speaking' },
      { dot: 'dot-accent', text: 'Laptop · Bridge #2' },
    ],
  },
  executing: {
    label: 'You → Agents · Multi-Bridge Delegation',
    channel: 'phone voice → workstation + laptop',
    latency: 'working in background',
    line: '“Pull that article from my laptop tab, send it to my workstation research agent, and tell me here when it is ready.”',
    nodes: [
      { dot: 'dot-live', text: 'Phone · Voice' },
      { dot: 'dot-accent', text: 'Laptop · Bridge #2' },
      { dot: 'dot-executing', text: 'Workstation · Bridge #1' },
    ],
  },
  idle: {
    label: 'Always Ready · 2 Bridges Connected',
    channel: 'workstation + laptop paired live',
    latency: 'ready',
    line: '“Your phone, smart glasses, Chrome browser, workstation, and laptop bridges are all connected in one private context.”',
    nodes: [
      { dot: 'dot-idle', text: 'Phone & Wearables' },
      { dot: 'dot-executing', text: 'Workstation · Bridge #1' },
      { dot: 'dot-accent', text: 'Laptop · Bridge #2' },
    ],
  },
};

const DIAGRAM_FLOWS = {
  all: '<strong>Full Picture:</strong> Pax connects your phone (with paired smart glasses &amp; gesture rings) and Chrome browser to simultaneous Pax Bridges — like Bridge #1 on your workstation and Bridge #2 on your laptop — working in both directions.',
  tab: '<strong>Phone ↔ Laptop Tab:</strong> Talk to Pax on your phone (or smart glasses) about a tab open in Chrome on your laptop — Pax pulls live context through your Laptop Bridge (#2) right into your voice conversation.',
  bridges: '<strong>2 Bridges Active:</strong> Run Bridge #1 on your always-on desk workstation for heavy coding and research agents, while Bridge #2 stays live on your everyday laptop — both connected to Pax simultaneously.',
  inbound: '<strong>Updates → You:</strong> Either bridge can reach back through Pax the moment a build finishes, research wraps up, or an agent needs a quick decision — speaking naturally to your phone, glasses, or browser.',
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
