/**
 * Pure URL matching, isolated-world DOM extraction, and batch payload builder
 * for 1-click ChatGPT thread sync from the Pax Chrome Side Panel.
 *
 * Never runs automatically or as a background content script — invoked only
 * when the user explicitly clicks "Sync ChatGPT".
 */

const CHATGPT_URL_RE =
  /^https:\/\/(?:chatgpt\.com|chat\.openai\.com)(?:\/g\/([^/?#]+))?\/c\/([A-Za-z0-9_-]{4,128})(?:[/?#]|$)/i;

/**
 * Parse a ChatGPT conversation URL.
 * @param {string | null | undefined} rawUrl
 * @returns {{ conversationId: string, gizmoId: string | null, canonicalUrl: string } | null}
 */
export function parseChatGptConversationUrl(rawUrl) {
  if (typeof rawUrl !== 'string') return null;
  const match = rawUrl.trim().match(CHATGPT_URL_RE);
  if (!match) return null;
  const gizmoId = match[1] ? match[1].trim() : null;
  const conversationId = match[2].trim();
  const canonicalUrl = gizmoId
    ? `https://chatgpt.com/g/${gizmoId}/c/${conversationId}`
    : `https://chatgpt.com/c/${conversationId}`;
  return { conversationId, gizmoId, canonicalUrl };
}

/**
 * Return true when the URL points to an active ChatGPT conversation thread.
 * @param {string | null | undefined} rawUrl
 */
export function isChatGptConversationUrl(rawUrl) {
  return parseChatGptConversationUrl(rawUrl) !== null;
}

/**
 * Self-contained isolated-world DOM extractor executed via chrome.scripting.executeScript.
 * Must remain free of outer-scope closures so Chrome can serialize it cleanly.
 */
export function extractChatGptTurnsFromPage() {
  const cleanTitle = (raw) =>
    String(raw || '')
      .replace(/\s*\|\s*ChatGPT\s*$/i, '')
      .replace(/\s*-\s*ChatGPT\s*$/i, '')
      .trim();

  const extractVisibleText = (el) => {
    if (!el) return '';
    const clone = el.cloneNode(true);
    // Strip visually hidden accessibility labels and action toolbars
    clone
      .querySelectorAll('button, svg, nav, [aria-hidden="true"], .sr-only')
      .forEach((node) => node.remove());
    const raw =
      typeof clone.innerText === 'string' && clone.innerText.trim()
        ? clone.innerText
        : clone.textContent || '';
    return raw.replace(/\n{3,}/g, '\n\n').trim();
  };

  const turns = [];
  const roleNodes = Array.from(document.querySelectorAll('[data-message-author-role]'));
  if (roleNodes.length > 0) {
    for (const node of roleNodes) {
      const rawRole = String(node.getAttribute('data-message-author-role') || '')
        .trim()
        .toLowerCase();
      if (rawRole !== 'user' && rawRole !== 'assistant') continue;
      const contentRoot =
        node.querySelector('.markdown, .whitespace-pre-wrap') || node;
      const text = extractVisibleText(contentRoot);
      if (!text) continue;
      turns.push({
        turn_index: turns.length,
        role: rawRole,
        content: text,
      });
    }
  } else {
    const articles = Array.from(
      document.querySelectorAll('article[data-testid^="conversation-turn-"]')
    );
    for (let i = 0; i < articles.length; i++) {
      const art = articles[i];
      const text = extractVisibleText(art);
      if (!text) continue;
      const turnAttr = String(art.getAttribute('data-turn') || '').toLowerCase();
      const role =
        turnAttr === 'user' || turnAttr === 'assistant'
          ? turnAttr
          : i % 2 === 0
            ? 'user'
            : 'assistant';
      turns.push({
        turn_index: turns.length,
        role,
        content: text,
      });
    }
  }

  return {
    title: cleanTitle(document.title),
    url: window.location.href,
    turns,
  };
}

/**
 * Normalize an extracted ChatGPT page result into the canonical bridge conversation object.
 */
export function normalizeExtractedChatGptThread(extracted, { tabUrl = '', tabTitle = '', nowSec = Date.now() / 1000 } = {}) {
  const url = String(extracted?.url || tabUrl || '').trim();
  const parsedUrl = parseChatGptConversationUrl(url);
  if (!parsedUrl) {
    throw new Error('Active tab is not an open ChatGPT conversation (/c/<id>).');
  }

  const rawTurns = Array.isArray(extracted?.turns) ? extracted.turns : [];
  const turns = [];
  for (const item of rawTurns) {
    if (!item || typeof item !== 'object') continue;
    const role = String(item.role || '').trim().toLowerCase();
    if (role !== 'user' && role !== 'assistant') continue;
    const content = String(item.content || item.text || '').trim();
    if (!content) continue;
    turns.push({
      turn_index: turns.length,
      role,
      content,
    });
  }

  if (turns.length === 0) {
    throw new Error('No conversation turns found on this ChatGPT page.');
  }

  const stripSuffix = (raw) =>
    String(raw || '')
      .replace(/\s*\|\s*ChatGPT\s*$/i, '')
      .replace(/\s*-\s*ChatGPT\s*$/i, '')
      .trim();
  const title =
    stripSuffix(extracted?.title) ||
    stripSuffix(tabTitle) ||
    'Untitled ChatGPT conversation';

  return {
    conversation_id: parsedUrl.conversationId,
    title: title.slice(0, 300),
    gizmo_id: parsedUrl.gizmoId,
    source_url: parsedUrl.canonicalUrl,
    origin: 'chrome',
    updated_at: Number(nowSec),
    turns,
  };
}
