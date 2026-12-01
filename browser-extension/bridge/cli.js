#!/usr/bin/env node
import fs from 'node:fs/promises';
import path from 'node:path';
import readline from 'node:readline';
import { PaxBridgeClient } from './client.js';

function parseGlobalFlags(argv) {
  const opts = {
    url: process.env.PAX_BRIDGE_CONTROLLER_URL || 'ws://127.0.0.1:8765/ws/controller',
    token: process.env.FLEET_BEARER_TOKEN || process.env.PAX_BRIDGE_TOKEN || '',
    clientId: process.env.PAX_CLIENT_ID || undefined,
  };
  const rest = [];
  for (let i = 0; i < argv.length; i++) {
    const a = argv[i];
    if (a === '--url' && argv[i + 1]) opts.url = argv[++i];
    else if (a === '--token' && argv[i + 1]) opts.token = argv[++i];
    else if (a === '--client' && argv[i + 1]) opts.clientId = argv[++i];
    else rest.push(a);
  }
  return { opts, rest };
}

function pretty(obj) {
  return JSON.stringify(obj, null, 2);
}

function printHelp() {
  console.log(`
Pax Bridge CLI — Control any browser running the Pax Extension

Usage:
  node bridge/cli.js [flags]                 Start interactive REPL
  node bridge/cli.js [flags] clients         List connected browsers
  node bridge/cli.js [flags] call <method> [jsonParams]
  node bridge/cli.js [flags] screenshot [out.png] [--full]
  node bridge/cli.js [flags] events          Stream live browser events
  node bridge/cli.js [flags] demo [url]      Run end-to-end browser control demo

Flags:
  --url <ws://...>     Bridge controller WS URL (default ws://127.0.0.1:8765/ws/controller)
  --token <secret>     Bridge auth token (or set FLEET_BEARER_TOKEN / PAX_BRIDGE_TOKEN)
  --client <clientId>  Target a specific browser clientId

Interactive REPL commands:
  clients                     List connected browser extensions
  use <clientId>              Select target browser (empty resets to auto)
  methods                     List all supported extension commands
  tabs                        List open tabs
  open <url>                  Open URL in new tab & wait for load
  go <url>                    Navigate active tab to URL
  snapshot                    Inspect interactive DOM elements on active tab
  eval <js expression>        Evaluate JS in active tab via CDP
  click <selector>            Click an element on active tab
  type <selector> <text>      Type into an input on active tab
  screenshot [file.png]       Capture screenshot of active tab
  cdp <method> [json]         Send raw Chrome DevTools Protocol command
  call <method> [json]        Call any protocol method directly
  events on|off               Toggle live event printing
  help                        Show this help
  quit / exit                 Exit CLI
`);
}

async function saveScreenshot(client, clientId, outPath, fullPage = false) {
  const res = await client.send(
    'tabs.screenshot',
    { format: 'png', fullPage },
    { clientId }
  );
  const base64 = res.dataUrl ? res.dataUrl.replace(/^data:image\/\w+;base64,/, '') : res.data;
  const target = path.resolve(outPath || `pax-screenshot-${Date.now()}.png`);
  await fs.writeFile(target, Buffer.from(base64, 'base64'));
  console.log(`Saved screenshot (${res.via}, ${Buffer.from(base64, 'base64').length} bytes) -> ${target}`);
}

async function runDemo(client, clientId, url = 'https://example.com') {
  console.log('1) Checking browser info...');
  const info = await client.send('browser.info', {}, { clientId });
  console.log(`   Extension v${info.extensionVersion} | ${info.methodCount} methods available`);

  console.log(`2) Opening ${url} in a new tab...`);
  const tab = await client.send('tabs.create', { url, active: true, waitForLoad: true }, { clientId });
  console.log(`   Tab #${tab.id}: "${tab.title}" (${tab.url})`);

  console.log('3) Capturing interactive DOM snapshot...');
  const snap = await client.send('page.snapshot', { tabId: tab.id, maxElements: 15 }, { clientId });
  console.log(`   Found ${snap.elements.length} interactive elements`);
  for (const el of snap.elements.slice(0, 5)) {
    console.log(`   - <${el.tag}> ${el.selector} "${el.text || el.ariaLabel || ''}"`);
  }

  console.log('4) Running JS expression via CDP Runtime.evaluate...');
  const evalRes = await client.send(
    'page.eval',
    {
      tabId: tab.id,
      expression: '({ title: document.title, h1: document.querySelector("h1")?.textContent?.trim(), ua: navigator.userAgent })',
    },
    { clientId }
  );
  console.log('   Result:', pretty(evalRes.value));

  console.log('5) Capturing PNG screenshot...');
  await saveScreenshot(client, clientId, 'pax-demo-screenshot.png', false);

  console.log('6) Detaching debugger cleanly...');
  await client.send('cdp.detach', { tabId: tab.id }, { clientId });
  console.log('Demo complete!');
}

async function runRepl(client, initialClientId) {
  let targetClientId = initialClientId;
  let showEvents = false;

  client.on('event', (msg) => {
    if (showEvents) {
      console.log(`\n[event:${msg.clientId || 'bridge'}] ${msg.event}`, JSON.stringify(msg.data));
      rl.prompt(true);
    }
  });

  const rl = readline.createInterface({
    input: process.stdin,
    output: process.stdout,
    prompt: 'pax> ',
  });

  console.log('Connected to Pax Bridge. Type "help" for commands.');
  rl.prompt();

  rl.on('line', async (rawLine) => {
    const line = rawLine.trim();
    if (!line) {
      rl.prompt();
      return;
    }

    const [cmd, ...args] = line.split(/\s+/);
    const restText = line.slice(cmd.length).trim();

    try {
      if (cmd === 'quit' || cmd === 'exit') {
        rl.close();
        return;
      }
      if (cmd === 'help') {
        printHelp();
      } else if (cmd === 'clients') {
        console.log(pretty(await client.listClients()));
      } else if (cmd === 'use') {
        targetClientId = args[0] || undefined;
        console.log(`Target client: ${targetClientId || '(auto)'}`);
      } else if (cmd === 'events') {
        showEvents = args[0] !== 'off';
        console.log(`Live event output: ${showEvents ? 'ON' : 'OFF'}`);
      } else if (cmd === 'methods') {
        console.log(pretty(await client.send('browser.methods', {}, { clientId: targetClientId })));
      } else if (cmd === 'tabs') {
        const tabs = await client.send('tabs.list', {}, { clientId: targetClientId });
        for (const t of tabs) {
          console.log(`  [${t.id}]${t.active ? '*' : ' '} ${t.title} — ${t.url}`);
        }
      } else if (cmd === 'open') {
        if (!args[0]) throw new Error('Usage: open <url>');
        console.log(
          pretty(await client.send('tabs.create', { url: args[0], active: true, waitForLoad: true }, { clientId: targetClientId }))
        );
      } else if (cmd === 'go') {
        if (!args[0]) throw new Error('Usage: go <url>');
        console.log(
          pretty(await client.send('tabs.navigate', { url: args[0], waitForLoad: true }, { clientId: targetClientId }))
        );
      } else if (cmd === 'snapshot') {
        console.log(pretty(await client.send('page.snapshot', {}, { clientId: targetClientId })));
      } else if (cmd === 'eval') {
        if (!restText) throw new Error('Usage: eval <js expression>');
        console.log(pretty(await client.send('page.eval', { expression: restText }, { clientId: targetClientId })));
      } else if (cmd === 'click') {
        if (!restText) throw new Error('Usage: click <selector>');
        console.log(pretty(await client.send('dom.click', { selector: restText }, { clientId: targetClientId })));
      } else if (cmd === 'type') {
        if (args.length < 2) throw new Error('Usage: type <selector> <text>');
        const selector = args[0];
        const text = restText.slice(selector.length).trim();
        console.log(pretty(await client.send('dom.type', { selector, text }, { clientId: targetClientId })));
      } else if (cmd === 'screenshot') {
        const full = args.includes('--full');
        const file = args.find((a) => !a.startsWith('--'));
        await saveScreenshot(client, targetClientId, file, full);
      } else if (cmd === 'cdp') {
        const cdpMethod = args[0];
        if (!cdpMethod) throw new Error('Usage: cdp <Domain.method> [jsonParams]');
        const jsonPart = restText.slice(cdpMethod.length).trim();
        const cdpParams = jsonPart ? JSON.parse(jsonPart) : {};
        console.log(pretty(await client.send('cdp.send', { cdpMethod, cdpParams }, { clientId: targetClientId })));
      } else if (cmd === 'call') {
        const method = args[0];
        if (!method) throw new Error('Usage: call <method> [jsonParams]');
        const jsonPart = restText.slice(method.length).trim();
        const params = jsonPart ? JSON.parse(jsonPart) : {};
        console.log(pretty(await client.send(method, params, { clientId: targetClientId })));
      } else {
        console.log(`Unknown command '${cmd}'. Type "help" for usage.`);
      }
    } catch (err) {
      console.error(`Error${err.code ? ` [${err.code}]` : ''}: ${err.message}`);
    }

    rl.prompt();
  });

  rl.on('close', () => {
    client.close();
    process.exit(0);
  });
}

async function main() {
  const { opts, rest } = parseGlobalFlags(process.argv.slice(2));
  if (rest[0] === '--help' || rest[0] === '-h' || rest[0] === 'help') {
    printHelp();
    return;
  }

  const client = new PaxBridgeClient({
    url: opts.url,
    token: opts.token,
    subscribeEvents: rest.length === 0 || rest[0] === 'events',
  });

  await client.connect();

  if (rest.length === 0) {
    await runRepl(client, opts.clientId);
    return;
  }

  const [cmd, ...args] = rest;
  try {
    if (cmd === 'clients') {
      console.log(pretty(await client.listClients()));
    } else if (cmd === 'call') {
      const method = args[0];
      if (!method) throw new Error('Usage: call <method> [jsonParams]');
      const params = args[1] ? JSON.parse(args[1]) : {};
      console.log(pretty(await client.send(method, params, { clientId: opts.clientId })));
    } else if (cmd === 'screenshot') {
      const full = args.includes('--full');
      const outPath = args.find((a) => !a.startsWith('--'));
      await saveScreenshot(client, opts.clientId, outPath, full);
    } else if (cmd === 'demo') {
      await runDemo(client, opts.clientId, args[0]);
    } else if (cmd === 'events') {
      console.log('Streaming live browser events (Ctrl+C to stop)...');
      client.on('event', (msg) => {
        console.log(`[${new Date(msg.ts || Date.now()).toISOString()}] (${msg.clientId || 'bridge'}) ${msg.event}`, JSON.stringify(msg.data));
      });
      await new Promise(() => {});
    } else {
      throw new Error(`Unknown command '${cmd}'. Run with --help for usage.`);
    }
  } finally {
    if (cmd !== 'events') {
      client.close();
    }
  }
}

main().catch((err) => {
  console.error(`Error${err.code ? ` [${err.code}]` : ''}: ${err.message}`);
  process.exit(1);
});
