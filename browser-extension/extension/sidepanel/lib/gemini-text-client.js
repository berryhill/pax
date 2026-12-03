export const GEMINI_API_BASE = 'https://generativelanguage.googleapis.com/v1beta';
export const DEFAULT_TEXT_MODEL = 'gemini-4-hydrogen';
export const TEXT_MODEL_PRESETS = Object.freeze([
  'gemini-4-hydrogen',
  'gemini-2.5-flash',
]);
export const DEFAULT_MAX_TOOL_ITERATIONS = 8;

function invokeFetch(fetchImpl, url, init) {
  if (!fetchImpl || fetchImpl === globalThis.fetch) {
    return globalThis.fetch(url, init);
  }
  return fetchImpl(url, init);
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

function normalizeModelId(model) {
  const cleaned = String(model || DEFAULT_TEXT_MODEL)
    .trim()
    .replace(/^models\//, '');
  return cleaned || DEFAULT_TEXT_MODEL;
}

function appendUserTurn(contents, text) {
  const next = contents.map((turn) => ({
    role: turn.role,
    parts: Array.isArray(turn.parts) ? turn.parts.map((p) => ({ ...p })) : [],
  }));
  const prev = next[next.length - 1];
  if (prev && prev.role === 'user' && prev.parts.every((p) => typeof p.text === 'string')) {
    prev.parts.push({ text });
  } else {
    next.push({ role: 'user', parts: [{ text }] });
  }
  return next;
}

function ensurePlainObjectResponse(value) {
  if (value && typeof value === 'object' && !Array.isArray(value)) {
    return value;
  }
  return { result: value === undefined ? null : value };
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

  const promptText = String(userMessage || '').trim();
  if (!promptText) {
    throw new Error('Message cannot be empty.');
  }

  const cleanModel = normalizeModelId(model);
  const baseUrl = String(apiBaseUrl || GEMINI_API_BASE).replace(/\/+$/, '');
  const endpoint = `${baseUrl}/models/${encodeURIComponent(cleanModel)}:generateContent?key=${encodeURIComponent(trimmedKey)}`;

  let contents = appendUserTurn(Array.isArray(history) ? history : [], promptText);
  const toolRecords = [];
  let lastText = '';

  const limit = Math.max(1, Number(maxIterations) || DEFAULT_MAX_TOOL_ITERATIONS);

  for (let iteration = 1; iteration <= limit; iteration += 1) {
    if (signal?.aborted) {
      const abortErr = new Error('Generation stopped');
      abortErr.name = 'AbortError';
      throw abortErr;
    }

    const requestBody = {
      contents,
    };
    if (systemInstruction && String(systemInstruction).trim()) {
      requestBody.systemInstruction = {
        parts: [{ text: String(systemInstruction).trim() }],
      };
    }
    if (Array.isArray(tools) && tools.length > 0 && iteration < limit) {
      requestBody.tools = tools;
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
    if (textParts.length > 0) {
      lastText = textParts.join('\n').trim();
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
      if (!lastText && finishReason && finishReason !== 'STOP') {
        lastText = `(No response returned — finishReason: ${finishReason})`;
      }
      return {
        text: lastText,
        toolCalls: toolRecords,
        iterations: iteration,
      };
    }

    if (typeof onToolCall !== 'function') {
      throw new Error(`Model requested tool '${functionCalls[0].name}', but no tool executor is connected.`);
    }

    // Preserve exact model content parts (including any thoughtSignature metadata)
    contents.push({
      role: 'model',
      parts,
    });

    const responseParts = [];
    for (const call of functionCalls) {
      if (signal?.aborted) {
        const abortErr = new Error('Generation stopped');
        abortErr.name = 'AbortError';
        throw abortErr;
      }

      let responseObj;
      let isError = false;
      let resultText = '';
      try {
        const execResult = await onToolCall(call);
        isError = Boolean(execResult?.isError);
        responseObj = ensurePlainObjectResponse(
          execResult?.response !== undefined ? execResult.response : execResult
        );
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

      const record = {
        name: call.name,
        args: call.args,
        response: responseObj,
        text: resultText,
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

      responseParts.push({
        functionResponse: {
          ...(call.id ? { id: call.id } : {}),
          name: call.name,
          response: responseObj,
        },
      });
    }

    contents.push({
      role: 'user',
      parts: responseParts,
    });
  }

  return {
    text: lastText || 'Reached maximum tool iterations before a final response was produced.',
    toolCalls: toolRecords,
    iterations: limit,
  };
}
