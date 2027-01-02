export const GEMINI_API_BASE = 'https://generativelanguage.googleapis.com/v1beta';
export const DEFAULT_TEXT_MODEL = 'gemini-4-hydrogen';
export const TEXT_MODEL_PRESETS = Object.freeze([
  'gemini-4-hydrogen',
  'gemini-4-carbon',
  'gemini-4-argon',
  'gemini-4-neon',
  'gemini-3.8-flash',
  'gemini-3.6-flash',
  'gemini-3.5-flash-lite',
  'gemini-3.1-pro',
  'gemini-2.5-flash',
]);
export const DEFAULT_MAX_TOOL_ITERATIONS = 25;

const FINAL_ITERATION_WRAP_UP_INSTRUCTION =
  'You have reached the tool call limit for this turn. Do not call any more tools. Provide a clear, concise final response summarizing what you completed or discovered so far and any remaining next steps if the task is not finished.';

const EXCLUDED_TEXT_MODEL_RE =
  /(embedding|imagen|veo|tts|aqa|native-audio|live|robotics|computer-use|image-generation|bisociative)/i;

function invokeFetch(fetchImpl, url, init) {
  if (!fetchImpl || fetchImpl === globalThis.fetch) {
    return globalThis.fetch(url, init);
  }
  return fetchImpl(url, init);
}

function parseGeminiVersion(modelId) {
  const m = String(modelId || '').match(/^gemini-(\d+)(?:\.(\d+))?/i);
  if (!m) return null;
  return {
    major: Number(m[1]),
    minor: m[2] !== undefined ? Number(m[2]) : 0,
  };
}

/**
 * Filter raw Gemini ListModels entries to turn-based text chat models (Gemini 2.5+
 * supporting `generateContent`) and sort newest-first with `gemini-4-hydrogen` at the top.
 */
export function filterAndSortGeminiTextModels(rawModels = []) {
  const seen = new Set();
  const filtered = [];

  for (const item of Array.isArray(rawModels) ? rawModels : []) {
    const rawName = typeof item === 'string' ? item : item?.name;
    if (!rawName || typeof rawName !== 'string') continue;

    const id = rawName.replace(/^models\//, '').trim();
    if (!id || seen.has(id)) continue;

    if (typeof item === 'object' && Array.isArray(item.supportedGenerationMethods)) {
      if (!item.supportedGenerationMethods.includes('generateContent')) continue;
    }

    const ver = parseGeminiVersion(id);
    if (!ver) continue;
    if (ver.major < 2 || (ver.major === 2 && ver.minor < 5)) continue;
    if (EXCLUDED_TEXT_MODEL_RE.test(id)) continue;

    seen.add(id);
    filtered.push({
      id,
      displayName:
        typeof item === 'object' && typeof item.displayName === 'string' && item.displayName.trim()
          ? item.displayName.trim()
          : id,
      major: ver.major,
      minor: ver.minor,
    });
  }

  filtered.sort((a, b) => {
    if (a.id === DEFAULT_TEXT_MODEL && b.id !== DEFAULT_TEXT_MODEL) return -1;
    if (b.id === DEFAULT_TEXT_MODEL && a.id !== DEFAULT_TEXT_MODEL) return 1;
    if (b.major !== a.major) return b.major - a.major;
    if (b.minor !== a.minor) return b.minor - a.minor;
    return a.id.localeCompare(b.id);
  });

  return filtered.map(({ id, displayName }) => ({ id, displayName }));
}

/**
 * Fetch available Gemini 2.5+ text chat models from the Gemini `v1beta/models` endpoint.
 * Fails non-fatally so the UI can always fall back to `TEXT_MODEL_PRESETS`.
 */
export async function fetchAvailableTextModels({
  apiKey,
  apiBaseUrl = GEMINI_API_BASE,
  fetchImpl = null,
} = {}) {
  const trimmedKey = String(apiKey || '').trim();
  if (!trimmedKey) {
    return { ok: false, models: [], error: 'No API key configured' };
  }

  const baseUrl = String(apiBaseUrl || GEMINI_API_BASE).replace(/\/+$/, '');
  const endpoint = `${baseUrl}/models?pageSize=100&key=${encodeURIComponent(trimmedKey)}`;

  try {
    const res = await invokeFetch(fetchImpl, endpoint, { method: 'GET' });
    const rawText = await res.text();
    let payload = {};
    try {
      payload = rawText ? JSON.parse(rawText) : {};
    } catch {
      payload = {};
    }
    if (!res.ok) {
      return {
        ok: false,
        models: [],
        error: payload?.error?.message || `HTTP ${res.status}`,
      };
    }
    const models = filterAndSortGeminiTextModels(payload.models || []);
    return { ok: true, models };
  } catch (err) {
    return { ok: false, models: [], error: err?.message || String(err) };
  }
}

/**
 * Format active Chrome tab metadata + optional compact DOM snapshot/text into
 * a concise context block for Gemini system instructions.
 */
export function formatActiveTabContextPrompt(tabContext) {
  const tab = tabContext?.tab;
  if (!tab) return '';

  const lines = [
    '## Active Browser Tab Context (user attached)',
    `- Tab ID: ${tab.id ?? 'unknown'}`,
    `- Title: ${tab.title || '(untitled)'}`,
    `- URL: ${tab.url || '(unknown)'}`,
  ];

  const textExcerpt = String(tabContext.textExcerpt || '').trim();
  if (textExcerpt) {
    lines.push('', 'Visible page text excerpt:', textExcerpt.slice(0, 3000));
  }

  const elements = Array.isArray(tabContext.snapshot?.elements)
    ? tabContext.snapshot.elements.slice(0, 25)
    : [];
  if (elements.length > 0) {
    lines.push('', 'Key interactive elements (selector | tag | label):');
    for (const el of elements) {
      const label = (el.text || el.ariaLabel || el.placeholder || el.href || '').slice(0, 80);
      lines.push(`- ${el.selector} | ${el.tag}${label ? ` | ${label}` : ''}`);
    }
  }

  return lines.join('\n');
}

/**
 * Format user-picked page components (read-only code + content context)
 * into a structured block for Gemini system instructions and agent-dispatch handoff.
 */
export function formatSelectedElementsContextPrompt(selectedElements = []) {
  if (!Array.isArray(selectedElements) || selectedElements.length === 0) return '';

  const lines = [
    '## Selected Page Components (user picked, read-only reference)',
    'Treat these user-picked components as read-only reference context for code, content, or both. Do NOT mutate the live webpage DOM unless the user explicitly asks you to.',
    'When dispatching a fleet agent via `dispatch_task(agent, prompt)` about any picked component, include the relevant Page URL, framework component/source clues, CSS selector, compact HTML snippet, and text content directly inside `prompt` so the remote agent has complete self-contained context.',
  ];

  selectedElements.forEach((el, idx) => {
    if (!el || typeof el !== 'object') return;
    const heading = el.label || el.selector || el.tag || `element-${idx + 1}`;
    lines.push('', `### Component ${idx + 1}: ${heading}`);

    if (el.title || el.url) {
      lines.push(`- Page: ${el.title || '(untitled)'}${el.url ? ` (${el.url})` : ''}`);
    }
    if (el.framework?.componentName || el.framework?.componentStack?.length) {
      const fw = el.framework.framework ? `[${el.framework.framework}] ` : '';
      const name = el.framework.componentName || el.framework.componentStack[0];
      const stack =
        el.framework.componentStack?.length > 1
          ? ` (stack: ${el.framework.componentStack.join(' > ')})`
          : '';
      lines.push(`- Component: ${fw}${name}${stack}`);
    }
    if (el.framework?.source?.fileName) {
      const src = el.framework.source;
      const loc = `${src.fileName}${src.lineNumber ? `:${src.lineNumber}` : ''}${
        src.columnNumber ? `:${src.columnNumber}` : ''
      }`;
      lines.push(`- Source hint: ${loc}`);
    }
    if (el.selector) {
      lines.push(`- Selector: ${el.selector}`);
    }
    if (el.breadcrumb && el.breadcrumb !== el.selector) {
      lines.push(`- Breadcrumb: ${el.breadcrumb}`);
    }
    if (el.rect && (el.rect.width || el.rect.height)) {
      lines.push(`- Size: ${el.rect.width}x${el.rect.height}`);
    }
    if (el.attributes && typeof el.attributes === 'object') {
      const attrEntries = Object.entries(el.attributes)
        .filter(([, v]) => String(v || '').trim() !== '')
        .slice(0, 10)
        .map(([k, v]) => `${k}="${String(v).slice(0, 80)}"`);
      if (attrEntries.length > 0) {
        lines.push(`- Attributes: ${attrEntries.join(', ')}`);
      }
    }
    if (el.text) {
      lines.push('- Visible text:', el.text);
    }
    if (Array.isArray(el.links) && el.links.length > 0) {
      lines.push(`- Links (${el.links.length}):`);
      for (const link of el.links.slice(0, 12)) {
        lines.push(`  - ${link.text || '(no text)'} -> ${link.href}`);
      }
    }
    if (Array.isArray(el.images) && el.images.length > 0) {
      lines.push(`- Images (${el.images.length}):`);
      for (const img of el.images.slice(0, 8)) {
        lines.push(`  - alt="${img.alt || ''}" src=${img.src || '(none)'}`);
      }
    }
    if (Array.isArray(el.fields) && el.fields.length > 0) {
      lines.push(`- Form fields (${el.fields.length}):`);
      for (const field of el.fields.slice(0, 12)) {
        const meta = [
          field.type ? `type="${field.type}"` : '',
          field.name ? `name="${field.name}"` : '',
          field.label ? `label="${field.label}"` : '',
          field.placeholder ? `placeholder="${field.placeholder}"` : '',
          field.value !== '' ? `value="${field.value}"` : '',
        ]
          .filter(Boolean)
          .join(' ');
        lines.push(`  - ${field.tag}${meta ? ` [${meta}]` : ''}`);
      }
    }
    if (el.html) {
      lines.push('- Compact HTML:', '```html', el.html, '```');
    }
  });

  return lines.join('\n');
}

function normalizeModelId(model) {
  const cleaned = String(model || DEFAULT_TEXT_MODEL)
    .trim()
    .replace(/^models\//, '');
  return cleaned || DEFAULT_TEXT_MODEL;
}

function appendUserTurn(contents, text, extraParts = []) {
  const next = contents.map((turn) => ({
    role: turn.role,
    parts: Array.isArray(turn.parts) ? turn.parts.map((p) => ({ ...p })) : [],
  }));
  const newParts = [];
  if (text) newParts.push({ text });
  if (Array.isArray(extraParts) && extraParts.length > 0) {
    newParts.push(...extraParts);
  }
  const prev = next[next.length - 1];
  if (
    prev &&
    prev.role === 'user' &&
    extraParts.length === 0 &&
    prev.parts.every((p) => typeof p.text === 'string')
  ) {
    prev.parts.push(...newParts);
  } else {
    next.push({ role: 'user', parts: newParts });
  }
  return next;
}

function ensurePlainObjectResponse(value) {
  if (value && typeof value === 'object' && !Array.isArray(value)) {
    return value;
  }
  return { result: value === undefined ? null : value };
}

function canonicalizeForKey(value) {
  if (value === null || typeof value !== 'object') {
    return JSON.stringify(value);
  }
  if (Array.isArray(value)) {
    return `[${value.map(canonicalizeForKey).join(',')}]`;
  }
  const keys = Object.keys(value).sort();
  return `{${keys.map((k) => `${JSON.stringify(k)}:${canonicalizeForKey(value[k])}`).join(',')}}`;
}

function buildMaxIterationsFallbackText(toolRecords = []) {
  const count = Array.isArray(toolRecords) ? toolRecords.length : 0;
  if (count === 0) {
    return 'Reached maximum tool iterations before a final response was produced.';
  }
  const seenTools = [];
  for (const rec of toolRecords) {
    if (rec?.name && !seenTools.includes(rec.name)) {
      seenTools.push(rec.name);
    }
  }
  const shown = seenTools.slice(0, 5).join(', ');
  const extra = seenTools.length > 5 ? `, +${seenTools.length - 5} more` : '';
  const toolsNote = shown ? ` (${shown}${extra})` : '';
  return `Reached the tool-step limit after ${count} tool ${count === 1 ? 'call' : 'calls'}${toolsNote} before a final response was produced. Reply "continue" to keep going.`;
}

/**
 * Execute a turn-based Gemini `generateContent` conversation with an iterative
 * MCP tool-calling loop.
 */
export async function runTurnBasedChat({
  apiKey,
  model = DEFAULT_TEXT_MODEL,
  systemInstruction = '',
  history = [],
  userMessage,
  userInlineParts = [],
  tools = [],
  onToolCall = null,
  onToolResult = null,
  maxIterations = DEFAULT_MAX_TOOL_ITERATIONS,
  signal = undefined,
  fetchImpl = null,
  apiBaseUrl = GEMINI_API_BASE,
}) {
  const trimmedKey = String(apiKey || '').trim();
  if (!trimmedKey) {
    throw new Error('Gemini API key is not configured. Add it in the Bridge / Settings tab.');
  }

  const inlineParts = Array.isArray(userInlineParts) ? userInlineParts.filter(Boolean) : [];
  const promptText =
    String(userMessage || '').trim() ||
    (inlineParts.length > 0 ? 'Please inspect the attached file(s).' : '');
  if (!promptText && inlineParts.length === 0) {
    throw new Error('Message cannot be empty.');
  }

  const cleanModel = normalizeModelId(model);
  const baseUrl = String(apiBaseUrl || GEMINI_API_BASE).replace(/\/+$/, '');
  const endpoint = `${baseUrl}/models/${encodeURIComponent(cleanModel)}:generateContent?key=${encodeURIComponent(trimmedKey)}`;

  let contents = appendUserTurn(Array.isArray(history) ? history : [], promptText, inlineParts);
  const toolRecords = [];
  let lastText = '';
  let finalIterationText = '';
  let lastErrorSig = '';
  let consecutiveIdenticalErrors = 0;

  const limit = Math.max(1, Number(maxIterations) || DEFAULT_MAX_TOOL_ITERATIONS);
  const baseSystemInstruction =
    systemInstruction && String(systemInstruction).trim()
      ? String(systemInstruction).trim()
      : '';
  const hasTools = Array.isArray(tools) && tools.length > 0;

  for (let iteration = 1; iteration <= limit; iteration += 1) {
    if (signal?.aborted) {
      const abortErr = new Error('Generation stopped');
      abortErr.name = 'AbortError';
      throw abortErr;
    }

    const isFinalIteration = iteration === limit;
    const needsFinalWrapUp = isFinalIteration && toolRecords.length > 0;

    const requestBody = {
      contents,
    };
    const effectiveSystemInstruction = needsFinalWrapUp
      ? [baseSystemInstruction, FINAL_ITERATION_WRAP_UP_INSTRUCTION].filter(Boolean).join('\n\n')
      : baseSystemInstruction;
    if (effectiveSystemInstruction) {
      requestBody.systemInstruction = {
        parts: [{ text: effectiveSystemInstruction }],
      };
    }
    if (hasTools) {
      if (!isFinalIteration) {
        requestBody.tools = tools;
      } else if (toolRecords.length > 0) {
        // Keep tool declarations present for functionCall/functionResponse history
        // while explicitly prohibiting new function calls so Gemini produces a final answer.
        requestBody.tools = tools;
        requestBody.toolConfig = {
          functionCallingConfig: {
            mode: 'NONE',
          },
        };
      }
    }

    const res = await invokeFetch(fetchImpl, endpoint, {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify(requestBody),
      signal,
    });

    const rawText = await res.text();
    let payload;
    try {
      payload = rawText ? JSON.parse(rawText) : {};
    } catch {
      payload = {};
    }

    if (!res.ok) {
      const apiMsg =
        payload?.error?.message ||
        payload?.message ||
        `Gemini API request failed with HTTP ${res.status}`;
      throw new Error(apiMsg);
    }

    const candidate = payload?.candidates?.[0];
    const parts = Array.isArray(candidate?.content?.parts) ? candidate.content.parts : [];

    const textParts = parts
      .filter((part) => !part?.thought && typeof part?.text === 'string' && part.text.length > 0)
      .map((part) => part.text);
    const currentText = textParts.join('\n').trim();
    if (currentText) {
      lastText = currentText;
      if (isFinalIteration) {
        finalIterationText = currentText;
      }
    }

    const functionCalls = parts
      .filter((part) => part && part.functionCall && typeof part.functionCall.name === 'string')
      .map((part) => ({
        id: part.functionCall.id || null,
        name: part.functionCall.name,
        args:
          part.functionCall.args && typeof part.functionCall.args === 'object'
            ? part.functionCall.args
            : {},
      }));

    if (functionCalls.length === 0) {
      const finishReason = candidate?.finishReason;
      let finalText = currentText || lastText;
      if (!finalText && finishReason && finishReason !== 'STOP') {
        finalText = `(No response returned — finishReason: ${finishReason})`;
      }
      if (!finalText && needsFinalWrapUp) {
        finalText = buildMaxIterationsFallbackText(toolRecords);
      }
      return {
        text: finalText,
        toolCalls: toolRecords,
        iterations: iteration,
        reachedMaxIterations: needsFinalWrapUp,
      };
    }

    if (typeof onToolCall !== 'function') {
      throw new Error(`Model requested tool '${functionCalls[0].name}', but no tool executor is connected.`);
    }

    // Do not execute new tool calls on the final wrap-up iteration since there
    // is no subsequent model turn to consume their results.
    if (isFinalIteration) {
      break;
    }

    // Preserve exact model content parts (including any thoughtSignature metadata)
    contents.push({
      role: 'model',
      parts,
    });

    const responseParts = [];
    const responseImageParts = [];
    for (const call of functionCalls) {
      if (signal?.aborted) {
        const abortErr = new Error('Generation stopped');
        abortErr.name = 'AbortError';
        throw abortErr;
      }

      let responseObj;
      let isError = false;
      let resultText = '';
      let inlineImages = [];
      try {
        const execResult = await onToolCall(call);
        isError = Boolean(execResult?.isError);
        responseObj = ensurePlainObjectResponse(
          execResult?.response !== undefined ? execResult.response : execResult
        );
        if (Array.isArray(execResult?.images)) {
          inlineImages = execResult.images.filter(
            (img) =>
              img &&
              typeof img.mimeType === 'string' &&
              img.mimeType.startsWith('image/') &&
              typeof img.data === 'string' &&
              img.data.length > 0
          );
        }
        // Also extract and strip any inline dataUrl from tool responses so base64 never floods text tokens
        if (typeof responseObj?.dataUrl === 'string') {
          const match = responseObj.dataUrl.match(/^data:(image\/[a-zA-Z0-9.+-]+);base64,(.+)$/);
          if (match) {
            inlineImages.push({ mimeType: match[1], data: match[2] });
            const { dataUrl: _omitted, ...rest } = responseObj;
            responseObj = { ...rest, imageAttached: true };
          }
        }
        resultText =
          typeof execResult?.text === 'string'
            ? execResult.text
            : JSON.stringify(responseObj);
      } catch (err) {
        isError = true;
        const errMsg = err?.message || String(err);
        responseObj = { error: errMsg };
        resultText = JSON.stringify(responseObj);
      }

      if (isError) {
        const errSig = `${call.name}|${canonicalizeForKey(call.args)}|${resultText.slice(0, 300)}`;
        if (errSig === lastErrorSig) {
          consecutiveIdenticalErrors += 1;
        } else {
          lastErrorSig = errSig;
          consecutiveIdenticalErrors = 1;
        }
      } else {
        lastErrorSig = '';
        consecutiveIdenticalErrors = 0;
      }

      const record = {
        name: call.name,
        args: call.args,
        response: responseObj,
        text: resultText,
        ...(inlineImages.length > 0 ? { imageCount: inlineImages.length } : {}),
        isError,
      };
      toolRecords.push(record);
      if (typeof onToolResult === 'function') {
        try {
          onToolResult(record);
        } catch {
          // Isolate UI callback errors
        }
      }

      const modelResponseObj =
        isError && consecutiveIdenticalErrors >= 3
          ? {
              ...responseObj,
              retryWarning:
                'This exact tool call failed multiple times consecutively with the same error. Do not repeat it verbatim; try a different approach or explain the issue to the user.',
            }
          : responseObj;

      responseParts.push({
        functionResponse: {
          ...(call.id ? { id: call.id } : {}),
          name: call.name,
          response: modelResponseObj,
        },
      });
      for (const img of inlineImages) {
        responseImageParts.push({
          inlineData: {
            mimeType: img.mimeType,
            data: img.data,
          },
        });
      }
    }

    contents.push({
      role: 'user',
      parts: [...responseParts, ...responseImageParts],
    });
  }

  const fallbackText = buildMaxIterationsFallbackText(toolRecords);
  const text = finalIterationText
    ? finalIterationText
    : lastText
      ? `${lastText}\n\n${fallbackText}`
      : fallbackText;

  return {
    text,
    toolCalls: toolRecords,
    iterations: limit,
    reachedMaxIterations: true,
  };
}
