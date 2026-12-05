/**
 * Optional Managed Cloud Auth & Usage Client for the Pax Chrome Side Panel.
 *
 * Implements the Better Auth Bearer + managed ephemeral Live voice token protocol
 * against any user-configured Pax Platform URL while remaining completely optional
 * so open-source / self-hosted BYOK users need zero cloud dependency.
 */

export const PLATFORM_AUTH_STORAGE_KEY = 'paxPlatformAuthSession';

function invokeFetch(fetchImpl, url, init) {
  if (!fetchImpl || fetchImpl === globalThis.fetch) {
    return globalThis.fetch(url, init);
  }
  return fetchImpl(url, init);
}

export function normalizePlatformBaseUrl(rawUrl) {
  const trimmed = String(rawUrl || '').trim();
  if (!trimmed) return '';
  let parsed;
  try {
    parsed = new URL(trimmed);
  } catch {
    return '';
  }
  if (parsed.protocol !== 'http:' && parsed.protocol !== 'https:') {
    return '';
  }
  return parsed.toString().replace(/\/+$/, '');
}

async function parseJsonSafe(res) {
  const text = await res.text();
  if (!text) return {};
  try {
    return JSON.parse(text);
  } catch {
    return { raw: text };
  }
}

export class PlatformAuthError extends Error {
  constructor(message, { status = 0, code = '', details = null } = {}) {
    super(message);
    this.name = 'PlatformAuthError';
    this.status = status;
    this.code = code;
    this.details = details;
  }
}

async function platformRequest({
  baseUrl,
  path,
  method = 'GET',
  token = '',
  body = undefined,
  fetchImpl = null,
}) {
  const cleanBase = normalizePlatformBaseUrl(baseUrl);
  if (!cleanBase) {
    throw new PlatformAuthError('Configure a valid Pax Platform HTTPS URL first.', {
      code: 'INVALID_BASE_URL',
    });
  }

  const headers = { Accept: 'application/json' };
  if (token) {
    headers.Authorization = `Bearer ${token}`;
  }
  let serializedBody;
  if (body !== undefined) {
    headers['Content-Type'] = 'application/json';
    serializedBody = JSON.stringify(body);
  }

  const res = await invokeFetch(fetchImpl, `${cleanBase}${path}`, {
    method,
    headers,
    ...(serializedBody !== undefined ? { body: serializedBody } : {}),
  });

  const data = await parseJsonSafe(res);
  if (!res.ok) {
    const msg =
      data?.error ||
      data?.message ||
      (res.status === 401 ? 'Session expired — sign in again.' : `HTTP ${res.status}`);
    throw new PlatformAuthError(String(msg), {
      status: res.status,
      code: String(data?.code || ''),
      details: data,
    });
  }

  const headerToken = res.headers?.get?.('set-auth-token') || '';
  return { status: res.status, data, headerToken };
}

export async function signInPlatformEmail({ baseUrl, email, password, fetchImpl = null }) {
  const { data, headerToken } = await platformRequest({
    baseUrl,
    path: '/api/auth/sign-in/email',
    method: 'POST',
    body: {
      email: String(email || '').trim(),
      password: String(password || ''),
    },
    fetchImpl,
  });
  const token = headerToken || data?.token || '';
  if (!token) {
    throw new PlatformAuthError('Sign-in succeeded but no Bearer session token was returned.');
  }
  return {
    baseUrl: normalizePlatformBaseUrl(baseUrl),
    token,
    user: {
      id: data?.user?.id || '',
      email: data?.user?.email || String(email || '').trim(),
      name: data?.user?.name || '',
    },
  };
}

export async function signUpPlatformEmail({ baseUrl, name, email, password, fetchImpl = null }) {
  const { data, headerToken } = await platformRequest({
    baseUrl,
    path: '/api/auth/sign-up/email',
    method: 'POST',
    body: {
      name: String(name || '').trim() || String(email || '').split('@')[0] || 'Pax User',
      email: String(email || '').trim(),
      password: String(password || ''),
    },
    fetchImpl,
  });
  const token = headerToken || data?.token || '';
  if (!token) {
    throw new PlatformAuthError('Account created but no Bearer session token was returned.');
  }
  return {
    baseUrl: normalizePlatformBaseUrl(baseUrl),
    token,
    user: {
      id: data?.user?.id || '',
      email: data?.user?.email || String(email || '').trim(),
      name: data?.user?.name || String(name || '').trim(),
    },
  };
}

export async function signOutPlatform({ baseUrl, token, fetchImpl = null }) {
  if (!baseUrl || !token) return { ok: true };
  try {
    await platformRequest({
      baseUrl,
      path: '/api/auth/sign-out',
      method: 'POST',
      token,
      body: {},
      fetchImpl,
    });
  } catch {
    // Always clear local session even if server revoke fails
  }
  return { ok: true };
}

export async function fetchPlatformUsageSummary({ baseUrl, token, fetchImpl = null }) {
  const { data } = await platformRequest({
    baseUrl,
    path: '/api/v1/usage/summary',
    method: 'GET',
    token,
    fetchImpl,
  });
  return data;
}

export async function mintPlatformEphemeralToken({
  baseUrl,
  token,
  deepMemory = false,
  fetchImpl = null,
}) {
  const { data } = await platformRequest({
    baseUrl,
    path: '/api/v1/live/ephemeral-token',
    method: 'POST',
    token,
    body: { deepMemory: Boolean(deepMemory) },
    fetchImpl,
  });
  if (!data?.wsUrl || !data?.token) {
    throw new PlatformAuthError('Platform returned an incomplete ephemeral voice token payload.');
  }
  return data;
}

export async function reportPlatformLiveUsage({
  baseUrl,
  token,
  eventId,
  sessionId,
  model,
  audioInputSeconds = 0,
  audioOutputSeconds = 0,
  imageFrames = 0,
  fetchImpl = null,
}) {
  if (!baseUrl || !token || !eventId) return { ok: false };
  const { data } = await platformRequest({
    baseUrl,
    path: '/api/v1/live/usage',
    method: 'POST',
    token,
    body: {
      eventId,
      sessionId,
      model,
      audioInputSeconds: Math.max(0, Number(audioInputSeconds) || 0),
      audioOutputSeconds: Math.max(0, Number(audioOutputSeconds) || 0),
      imageFrames: Math.max(0, Math.floor(Number(imageFrames) || 0)),
    },
    fetchImpl,
  });
  return { ok: true, data };
}

export async function unlockPlatformStage2({
  baseUrl,
  token,
  reason = 'bridge_paired',
  fetchImpl = null,
}) {
  if (!baseUrl || !token) return null;
  const { data } = await platformRequest({
    baseUrl,
    path: '/api/v1/onboarding/unlock-stage2',
    method: 'POST',
    token,
    body: { reason },
    fetchImpl,
  });
  return data;
}

export async function deletePlatformAccount({ baseUrl, token, fetchImpl = null }) {
  const { data } = await platformRequest({
    baseUrl,
    path: '/api/v1/me',
    method: 'DELETE',
    token,
    fetchImpl,
  });
  return data;
}

/**
 * Resolve the active voice auth transport from user settings & optional platform session.
 */
export function resolveVoiceAuthMode({ authMode = 'byok', platformSession = null, geminiApiKey = '' } = {}) {
  if (
    authMode === 'managed' &&
    platformSession?.token &&
    normalizePlatformBaseUrl(platformSession?.baseUrl)
  ) {
    return 'managed';
  }
  if (String(geminiApiKey || '').trim()) {
    return 'byok';
  }
  if (
    platformSession?.token &&
    normalizePlatformBaseUrl(platformSession?.baseUrl)
  ) {
    return 'managed';
  }
  return 'unconfigured';
}
