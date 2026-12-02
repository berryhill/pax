/**
 * Escape HTML special characters so untrusted model/tool/page text can never inject markup or scripts.
 */
export function escapeHtml(input) {
  return String(input ?? '')
    .replace(/&/g, '&amp;')
    .replace(/</g, '&lt;')
    .replace(/>/g, '&gt;')
    .replace(/"/g, '&quot;')
    .replace(/'/g, '&#39;');
}

function isSafeHttpUrl(url) {
  try {
    const parsed = new URL(url);
    return parsed.protocol === 'http:' || parsed.protocol === 'https:';
  } catch {
    return false;
  }
}

function formatInline(escapedLine) {
  const inlineCodeTokens = [];
  let text = escapedLine.replace(/`([^`\n]+)`/g, (_m, code) => {
    const idx = inlineCodeTokens.length;
    inlineCodeTokens.push(`<code>${code}</code>`);
    return `\u0000CODE${idx}\u0000`;
  });

  // Markdown links: [label](url) - allow only http(s) URLs; tokenize so bare-URL pass never nests <a>
  const linkTokens = [];
  text = text.replace(/\[([^\]]+)\]\(([^)\s]+)\)/g, (_m, label, rawUrl) => {
    const decodedUrl = rawUrl.replace(/&amp;/g, '&');
    if (!isSafeHttpUrl(decodedUrl)) {
      return `${label} (${rawUrl})`;
    }
    const idx = linkTokens.length;
    linkTokens.push(
      `<a href="${escapeHtml(decodedUrl)}" target="_blank" rel="noopener noreferrer">${label}</a>`
    );
    return `\u0000LINK${idx}\u0000`;
  });

  // Bare http(s) URLs not already tokenized inside markdown links or inline code
  text = text.replace(/(^|[\s(])(https?:\/\/[^\s<)"']+)/g, (_m, prefix, rawUrl) => {
    let url = rawUrl;
    let trailing = '';
    while (/[.,!?;:]$/.test(url)) {
      trailing = url.slice(-1) + trailing;
      url = url.slice(0, -1);
    }
    const decodedUrl = url.replace(/&amp;/g, '&');
    if (!isSafeHttpUrl(decodedUrl)) {
      return `${prefix}${rawUrl}`;
    }
    return `${prefix}<a href="${escapeHtml(decodedUrl)}" target="_blank" rel="noopener noreferrer">${url}</a>${trailing}`;
  });

  // Bold & italic
  text = text.replace(/\*\*([^*]+)\*\*/g, '<strong>$1</strong>');
  text = text.replace(/(^|[^*])\*([^*\n]+)\*(?!\*)/g, '$1<em>$2</em>');

  // Restore link and inline code placeholders
  text = text.replace(/\u0000LINK(\d+)\u0000/g, (_m, idx) => linkTokens[Number(idx)] || '');
  text = text.replace(/\u0000CODE(\d+)\u0000/g, (_m, idx) => inlineCodeTokens[Number(idx)] || '');
  return text;
}

/**
 * Safely render lightweight markdown (fenced code blocks, inline code, bold, italic,
 * lists, and http/https links) with strict HTML escaping first.
 */
export function renderMarkdownSafe(markdown) {
  const source = String(markdown ?? '').replace(/\r\n/g, '\n');
  if (!source.trim()) return '';

  const segments = [];
  const fenceRegex = /```([a-zA-Z0-9_+-]*)\n?([\s\S]*?)```/g;
  let lastIndex = 0;
  let match;

  while ((match = fenceRegex.exec(source)) !== null) {
    if (match.index > lastIndex) {
      segments.push({ type: 'text', value: source.slice(lastIndex, match.index) });
    }
    segments.push({
      type: 'code',
      lang: match[1] || '',
      value: match[2].replace(/\n$/, ''),
    });
    lastIndex = fenceRegex.lastIndex;
  }

  if (lastIndex < source.length) {
    segments.push({ type: 'text', value: source.slice(lastIndex) });
  }

  const htmlParts = [];
  for (const seg of segments) {
    if (seg.type === 'code') {
      const langClass = seg.lang ? ` class="lang-${escapeHtml(seg.lang)}"` : '';
      htmlParts.push(`<pre><code${langClass}>${escapeHtml(seg.value)}</code></pre>`);
      continue;
    }

    const lines = escapeHtml(seg.value).split('\n');
    let listType = null; // 'ul' | 'ol' | null
    let paraLines = [];

    const flushPara = () => {
      if (paraLines.length > 0) {
        htmlParts.push(`<p>${paraLines.map(formatInline).join('<br>')}</p>`);
        paraLines = [];
      }
    };

    const flushList = () => {
      if (listType) {
        htmlParts.push(`</${listType}>`);
        listType = null;
      }
    };

    for (const line of lines) {
      const trimmed = line.trim();
      if (!trimmed) {
        flushPara();
        flushList();
        continue;
      }

      const ulMatch = line.match(/^\s*[-*]\s+(.+)$/);
      if (ulMatch) {
        flushPara();
        if (listType !== 'ul') {
          flushList();
          listType = 'ul';
          htmlParts.push('<ul>');
        }
        htmlParts.push(`<li>${formatInline(ulMatch[1])}</li>`);
        continue;
      }

      const olMatch = line.match(/^\s*\d+\.\s+(.+)$/);
      if (olMatch) {
        flushPara();
        if (listType !== 'ol') {
          flushList();
          listType = 'ol';
          htmlParts.push('<ol>');
        }
        htmlParts.push(`<li>${formatInline(olMatch[1])}</li>`);
        continue;
      }

      const headingMatch = line.match(/^#{1,3}\s+(.+)$/);
      if (headingMatch) {
        flushPara();
        flushList();
        htmlParts.push(`<div class="md-heading">${formatInline(headingMatch[1])}</div>`);
        continue;
      }

      flushList();
      paraLines.push(line);
    }

    flushPara();
    flushList();
  }

  return htmlParts.join('');
}
