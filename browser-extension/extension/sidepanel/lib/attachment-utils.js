/**
 * Universal attachment helpers for the Pax Chrome Side Panel extension.
 *
 * Handles file staging, clipboard screenshot extraction, drag-and-drop,
 * compact thumbnail generation (keeping chrome.storage.local tiny),
 * Gemini Live frame compression, and BYOK Cloud inline multimodal packaging.
 */

export const MAX_ATTACHMENT_BYTES = 25 * 1024 * 1024; // 25 MiB (matches Bridge)
export const MAX_STAGED_ATTACHMENTS = 10;
export const MAX_CLOUD_INLINE_BYTES = 15 * 1024 * 1024; // 15 MiB total for Gemini inlineData
export const MAX_TEXT_INLINE_BYTES = 200 * 1024; // 200 KiB per text/code file in Cloud fallback

const TEXT_EXTENSIONS = new Set([
  'txt', 'md', 'markdown', 'json', 'jsonl', 'csv', 'tsv', 'xml', 'yaml', 'yml',
  'toml', 'ini', 'cfg', 'conf', 'log', 'sql', 'sh', 'bash', 'zsh', 'fish',
  'js', 'mjs', 'cjs', 'ts', 'tsx', 'jsx', 'py', 'rb', 'go', 'rs', 'java',
  'kt', 'kts', 'swift', 'c', 'cc', 'cpp', 'h', 'hpp', 'cs', 'php', 'html',
  'htm', 'css', 'scss', 'less', 'svg', 'dockerfile', 'makefile', 'env',
  'gitignore', 'gradle', 'properties', 'proto', 'graphql', 'tf', 'hcl',
]);

const GEMINI_INLINE_PREFIXES = ['image/', 'audio/', 'video/'];
const GEMINI_INLINE_EXACT = new Set(['application/pdf']);

export function formatBytes(sizeBytes) {
  const n = Number(sizeBytes) || 0;
  if (n < 1024) return `${n} B`;
  if (n < 1024 * 1024) return `${(n / 1024).toFixed(1)} KB`;
  return `${(n / (1024 * 1024)).toFixed(1)} MB`;
}

export function isImageMime(mimeType) {
  return typeof mimeType === 'string' && mimeType.toLowerCase().startsWith('image/');
}

export function isVideoMime(mimeType) {
  return typeof mimeType === 'string' && mimeType.toLowerCase().startsWith('video/');
}

export function isGeminiInlineMime(mimeType) {
  if (typeof mimeType !== 'string' || !mimeType.trim()) return false;
  const clean = mimeType.split(';')[0].trim().toLowerCase();
  if (GEMINI_INLINE_EXACT.has(clean)) return true;
  return GEMINI_INLINE_PREFIXES.some((prefix) => clean.startsWith(prefix));
}

export function isInlineTextFile(filename, mimeType) {
  const cleanMime = String(mimeType || '').split(';')[0].trim().toLowerCase();
  if (
    cleanMime.startsWith('text/') ||
    cleanMime === 'application/json' ||
    cleanMime === 'application/xml' ||
    cleanMime === 'application/javascript' ||
    cleanMime === 'application/x-yaml'
  ) {
    return true;
  }
  const base = String(filename || '').trim().toLowerCase();
  const dotIdx = base.lastIndexOf('.');
  if (dotIdx !== -1 && dotIdx < base.length - 1) {
    const ext = base.slice(dotIdx + 1);
    if (TEXT_EXTENSIONS.has(ext)) return true;
  }
  return false;
}

export function bytesToBase64(bytes) {
  const arr = bytes instanceof Uint8Array ? bytes : new Uint8Array(bytes || 0);
  if (typeof Buffer !== 'undefined') {
    return Buffer.from(arr.buffer, arr.byteOffset, arr.byteLength).toString('base64');
  }
  const chunkSize = 0x8000;
  const parts = [];
  for (let i = 0; i < arr.length; i += chunkSize) {
    const slice = arr.subarray(i, i + chunkSize);
    parts.push(String.fromCharCode(...slice));
  }
  return btoa(parts.join(''));
}

export function base64ToBytes(b64) {
  const clean = String(b64 || '').trim();
  if (!clean) return new Uint8Array(0);
  if (typeof Buffer !== 'undefined') {
    const buf = Buffer.from(clean, 'base64');
    return new Uint8Array(buf.buffer, buf.byteOffset, buf.byteLength);
  }
  const binary = atob(clean);
  const out = new Uint8Array(binary.length);
  for (let i = 0; i < binary.length; i += 1) {
    out[i] = binary.charCodeAt(i);
  }
  return out;
}

function makeTimestampedScreenshotName(mimeType = 'image/png', now = new Date()) {
  const cleanMime = String(mimeType || 'image/png').split(';')[0].trim().toLowerCase();
  const ext =
    cleanMime === 'image/jpeg' || cleanMime === 'image/jpg'
      ? 'jpg'
      : cleanMime === 'image/webp'
        ? 'webp'
        : cleanMime === 'image/gif'
          ? 'gif'
          : 'png';
  const pad = (v) => String(v).padStart(2, '0');
  const stamp = `${pad(now.getHours())}${pad(now.getMinutes())}${pad(now.getSeconds())}`;
  return `screenshot-${stamp}.${ext}`;
}

/**
 * Extract pasted images/screenshots/files from a ClipboardEvent's `clipboardData`.
 * Returns an array of `{ file, name, mimeType }` wrappers (does NOT interfere with plain text paste).
 */
export function extractFilesFromClipboard(clipboardData, { now = new Date() } = {}) {
  if (!clipboardData) return [];
  const results = [];
  const seen = new Set();

  const items = clipboardData.items ? Array.from(clipboardData.items) : [];
  for (const item of items) {
    if (!item || item.kind !== 'file' || typeof item.getAsFile !== 'function') continue;
    const file = item.getAsFile();
    if (!file) continue;
    const mimeType = file.type || item.type || 'application/octet-stream';
    const rawName = String(file.name || '').trim();
    const isGenericImage =
      isImageMime(mimeType) && (!rawName || /^image\.(png|jpe?g|webp|gif)$/i.test(rawName));
    const name = isGenericImage ? makeTimestampedScreenshotName(mimeType, now) : rawName || 'pasted-file.bin';
    const key = `${name}:${file.size}:${mimeType}`;
    if (seen.has(key)) continue;
    seen.add(key);
    results.push({ file, name, mimeType });
  }

  if (results.length === 0 && clipboardData.files) {
    for (const file of Array.from(clipboardData.files)) {
      if (!file) continue;
      const mimeType = file.type || 'application/octet-stream';
      const name = String(file.name || '').trim() || makeTimestampedScreenshotName(mimeType, now);
      results.push({ file, name, mimeType });
    }
  }

  return results;
}

export function extractFilesFromDataTransfer(dataTransfer) {
  if (!dataTransfer?.files) return [];
  return Array.from(dataTransfer.files)
    .filter(Boolean)
    .map((file) => ({
      file,
      name: String(file.name || '').trim() || 'dropped-file.bin',
      mimeType: file.type || 'application/octet-stream',
    }));
}

/**
 * Downscale an image blob/bytes into a compact JPEG/PNG data URL (or base64) in browser environments.
 * Safely returns null in non-DOM test environments.
 */
async function renderScaledImage(bytes, mimeType, { maxDim = 160, quality = 0.72, outputMime = 'image/jpeg' } = {}) {
  if (!isImageMime(mimeType)) return null;
  if (typeof createImageBitmap !== 'function' || typeof Blob === 'undefined') return null;

  let bitmap = null;
  try {
    const blob = new Blob([bytes], { type: mimeType });
    bitmap = await createImageBitmap(blob);
    const scale = Math.min(1, maxDim / Math.max(bitmap.width || 1, bitmap.height || 1));
    const targetW = Math.max(1, Math.round((bitmap.width || 1) * scale));
    const targetH = Math.max(1, Math.round((bitmap.height || 1) * scale));

    if (typeof OffscreenCanvas !== 'undefined') {
      const canvas = new OffscreenCanvas(targetW, targetH);
      const ctx = canvas.getContext('2d');
      ctx.drawImage(bitmap, 0, 0, targetW, targetH);
      const outBlob = await canvas.convertToBlob({ type: outputMime, quality });
      const outBytes = new Uint8Array(await outBlob.arrayBuffer());
      return {
        mimeType: outBlob.type || outputMime,
        base64: bytesToBase64(outBytes),
      };
    }

    if (typeof document !== 'undefined') {
      const canvas = document.createElement('canvas');
      canvas.width = targetW;
      canvas.height = targetH;
      const ctx = canvas.getContext('2d');
      ctx.drawImage(bitmap, 0, 0, targetW, targetH);
      const dataUrl = canvas.toDataURL(outputMime, quality);
      const idx = dataUrl.indexOf(',');
      if (idx !== -1) {
        return {
          mimeType: outputMime,
          base64: dataUrl.slice(idx + 1),
        };
      }
    }
  } catch {
    return null;
  } finally {
    try {
      bitmap?.close?.();
    } catch {
      // Ignore cleanup errors
    }
  }
  return null;
}

/**
 * Render a compact JPEG poster thumbnail from the first frame of a video blob in browser environments.
 * Safely returns null in non-DOM test environments or if decoding times out.
 */
async function renderVideoPosterThumbnail(
  bytes,
  mimeType,
  { maxDim = 160, quality = 0.72, timeoutMs = 1500 } = {}
) {
  if (!isVideoMime(mimeType)) return null;
  if (
    typeof document === 'undefined' ||
    typeof Blob === 'undefined' ||
    typeof URL === 'undefined' ||
    typeof URL.createObjectURL !== 'function'
  ) {
    return null;
  }

  let objectUrl = '';
  let video = null;
  try {
    const blob = new Blob([bytes], { type: mimeType });
    objectUrl = URL.createObjectURL(blob);
    video = document.createElement('video');
    video.muted = true;
    video.playsInline = true;
    video.preload = 'auto';
    video.src = objectUrl;

    await new Promise((resolve, reject) => {
      let settled = false;
      const done = (err) => {
        if (settled) return;
        settled = true;
        clearTimeout(timer);
        if (err) reject(err);
        else resolve();
      };
      const timer = setTimeout(() => done(new Error('video poster timeout')), timeoutMs);
      video.addEventListener('loadeddata', () => done(null), { once: true });
      video.addEventListener('error', () => done(new Error('video poster load error')), { once: true });
    });

    const vw = video.videoWidth || 0;
    const vh = video.videoHeight || 0;
    if (vw <= 0 || vh <= 0) return null;

    const scale = Math.min(1, maxDim / Math.max(vw, vh));
    const targetW = Math.max(1, Math.round(vw * scale));
    const targetH = Math.max(1, Math.round(vh * scale));
    const canvas = document.createElement('canvas');
    canvas.width = targetW;
    canvas.height = targetH;
    const ctx = canvas.getContext('2d');
    if (!ctx) return null;
    ctx.drawImage(video, 0, 0, targetW, targetH);
    const dataUrl = canvas.toDataURL('image/jpeg', quality);
    return dataUrl && dataUrl.startsWith('data:image/') ? dataUrl : null;
  } catch {
    return null;
  } finally {
    try {
      if (video) {
        video.pause();
        video.removeAttribute('src');
        video.load();
      }
    } catch {
      // Ignore cleanup errors
    }
    if (objectUrl) {
      try {
        URL.revokeObjectURL(objectUrl);
      } catch {
        // Ignore cleanup errors
      }
    }
  }
}

/**
 * Convert a File/Blob or raw Uint8Array into a staged attachment object ready for UI preview & send.
 */
export async function buildStagedAttachment({
  file = null,
  bytes = null,
  name = '',
  mimeType = '',
  durationMs = null,
  maxBytes = MAX_ATTACHMENT_BYTES,
}) {
  let rawBytes = bytes instanceof Uint8Array ? bytes : null;
  if (!rawBytes && file && typeof file.arrayBuffer === 'function') {
    rawBytes = new Uint8Array(await file.arrayBuffer());
  }
  if (!rawBytes || rawBytes.byteLength === 0) {
    throw new Error(`Attachment "${name || file?.name || 'file'}" is empty.`);
  }
  if (rawBytes.byteLength > maxBytes) {
    throw new Error(
      `"${name || file?.name || 'file'}" (${formatBytes(rawBytes.byteLength)}) exceeds the ${formatBytes(maxBytes)} limit.`
    );
  }

  const resolvedMime =
    String(mimeType || file?.type || '').split(';')[0].trim().toLowerCase() ||
    'application/octet-stream';
  const resolvedName =
    String(name || file?.name || '').trim() ||
    (isImageMime(resolvedMime) ? makeTimestampedScreenshotName(resolvedMime) : 'attachment.bin');

  let thumbDataUrl = '';
  if (isImageMime(resolvedMime)) {
    const scaled = await renderScaledImage(rawBytes, resolvedMime, {
      maxDim: 160,
      quality: 0.72,
      outputMime: 'image/jpeg',
    });
    if (scaled?.base64) {
      thumbDataUrl = `data:${scaled.mimeType};base64,${scaled.base64}`;
    } else if (rawBytes.byteLength <= 64 * 1024) {
      thumbDataUrl = `data:${resolvedMime};base64,${bytesToBase64(rawBytes)}`;
    }
  } else if (isVideoMime(resolvedMime)) {
    thumbDataUrl = (await renderVideoPosterThumbnail(rawBytes, resolvedMime)) || '';
  }

  const cleanDurationMs =
    typeof durationMs === 'number' && Number.isFinite(durationMs) && durationMs > 0
      ? Math.round(durationMs)
      : null;

  const id = `stage_${Date.now().toString(36)}_${Math.random().toString(36).slice(2, 7)}`;
  return {
    id,
    name: resolvedName,
    mimeType: resolvedMime,
    sizeBytes: rawBytes.byteLength,
    bytes: rawBytes,
    thumbDataUrl,
    isImage: isImageMime(resolvedMime),
    isVideo: isVideoMime(resolvedMime),
    ...(cleanDurationMs !== null ? { durationMs: cleanDurationMs } : {}),
  };
}

/**
 * Convert a `data:image/png;base64,...` URL (e.g. from chrome.tabs.captureVisibleTab) into a staged attachment.
 */
export async function buildStagedAttachmentFromDataUrl(dataUrl, { name = '' } = {}) {
  const match = String(dataUrl || '').match(/^data:([^;]+);base64,(.+)$/);
  if (!match) {
    throw new Error('Invalid captured screenshot data URL.');
  }
  const mimeType = match[1].toLowerCase();
  const bytes = base64ToBytes(match[2]);
  return buildStagedAttachment({
    bytes,
    name: name || makeTimestampedScreenshotName(mimeType),
    mimeType,
  });
}

/**
 * Strip heavy binary bytes so persisted conversation history stays well under Chrome storage quotas.
 */
export function toPersistedAttachmentSummary(attachment) {
  const cleanDurationMs =
    typeof attachment?.durationMs === 'number' &&
    Number.isFinite(attachment.durationMs) &&
    attachment.durationMs > 0
      ? Math.round(attachment.durationMs)
      : null;
  return {
    name: String(attachment?.name || 'attachment'),
    mimeType: String(attachment?.mimeType || 'application/octet-stream'),
    sizeBytes: Number(attachment?.sizeBytes || 0),
    isImage: Boolean(attachment?.isImage || isImageMime(attachment?.mimeType)),
    isVideo: Boolean(attachment?.isVideo || isVideoMime(attachment?.mimeType)),
    ...(cleanDurationMs !== null ? { durationMs: cleanDurationMs } : {}),
    ...(attachment?.thumbDataUrl && attachment.thumbDataUrl.length <= 28_000
      ? { thumbDataUrl: attachment.thumbDataUrl }
      : {}),
    ...(attachment?.bridgeAttachmentId ? { bridgeAttachmentId: attachment.bridgeAttachmentId } : {}),
  };
}

/**
 * Compress an image attachment for Gemini Live `realtimeInput.video` streaming.
 */
export async function prepareLiveImageFrame(attachment, { maxDim = 1280, quality = 0.82 } = {}) {
  if (!attachment || !isImageMime(attachment.mimeType) || !attachment.bytes) return null;
  const scaled = await renderScaledImage(attachment.bytes, attachment.mimeType, {
    maxDim,
    quality,
    outputMime: 'image/jpeg',
  });
  if (scaled?.base64) {
    return scaled;
  }
  return {
    mimeType: attachment.mimeType,
    base64: bytesToBase64(attachment.bytes),
  };
}

/**
 * Package staged attachments for direct BYOK Gemini `generateContent` calls (no cloud proxy).
 * - Images, PDFs, audio, video -> `inlineData` parts (within MAX_CLOUD_INLINE_BYTES).
 * - Small text/code/CSV/JSON files -> UTF-8 fenced text blocks.
 * - Arbitrary binary files -> reported in `skippedNames` so UI can suggest pairing a Bridge.
 */
export function buildCloudAttachmentParts(attachments = []) {
  const inlineParts = [];
  const textBlocks = [];
  const skippedNames = [];
  let inlineBytesTotal = 0;
  const decoder = new TextDecoder('utf-8', { fatal: false });

  for (const att of Array.isArray(attachments) ? attachments : []) {
    if (!att || !(att.bytes instanceof Uint8Array)) continue;

    if (isGeminiInlineMime(att.mimeType)) {
      if (inlineBytesTotal + att.bytes.byteLength <= MAX_CLOUD_INLINE_BYTES) {
        inlineBytesTotal += att.bytes.byteLength;
        inlineParts.push({
          inlineData: {
            mimeType: att.mimeType,
            data: bytesToBase64(att.bytes),
          },
        });
      } else {
        skippedNames.push(`${att.name} (exceeds 15 MB Cloud inline limit)`);
      }
      continue;
    }

    if (isInlineTextFile(att.name, att.mimeType)) {
      const slice =
        att.bytes.byteLength > MAX_TEXT_INLINE_BYTES
          ? att.bytes.subarray(0, MAX_TEXT_INLINE_BYTES)
          : att.bytes;
      const decoded = decoder.decode(slice);
      const truncatedNote =
        att.bytes.byteLength > MAX_TEXT_INLINE_BYTES
          ? `\n...[truncated from ${formatBytes(att.bytes.byteLength)}]`
          : '';
      textBlocks.push(
        `### Attached file: ${att.name} (${att.mimeType}, ${formatBytes(att.sizeBytes)})\n\`\`\`\n${decoded}${truncatedNote}\n\`\`\``
      );
      continue;
    }

    skippedNames.push(att.name);
  }

  return {
    inlineParts,
    textAppendix: textBlocks.join('\n\n'),
    skippedNames,
  };
}
