from __future__ import annotations

import re

_ANSI_RE = re.compile(r"\x1b\[[0-9;]*[a-zA-Z]")
_FENCED_CODE_RE = re.compile(r"```[\s\S]*?```", re.MULTILINE)
_INLINE_CODE_RE = re.compile(r"`([^`]+)`")
_MD_LINK_RE = re.compile(r"\[([^\]]+)\]\((https?://[^)\s]+)\)")
_MD_ANY_LINK_RE = re.compile(r"\[([^\]]+)\]\([^)]+\)")
_URL_RE = re.compile(r"https?://[^\s<>\"'`]+")
_LINK_TOKEN_RE = re.compile(r"\[([^\]]+)\]\((https?://[^)\s]+)\)|(https?://[^\s<>\"'`]+)")
_LONG_PATH_RE = re.compile(r"(?:/[A-Za-z0-9._-]+){4,}")
_MD_HEADING_RE = re.compile(r"^#{1,6}\s+", re.MULTILINE)
_MD_BULLET_RE = re.compile(r"^\s*[-*•]\s+", re.MULTILINE)
_MD_EMPH_RE = re.compile(r"[*_~]{1,3}")
_TRACEBACK_RE = re.compile(r"Traceback \(most recent call last\):[\s\S]*", re.IGNORECASE)
_SESSION_FOOTER_RE = re.compile(
    r"^\s*(?:session[_\s-]*id|resume\s+with)\s*[:=].*$", re.IGNORECASE | re.MULTILINE
)
_MULTI_SPACE_RE = re.compile(r"[ \t]+")
_MULTI_NEWLINE_RE = re.compile(r"\n{3,}")
_TRAILING_URL_PUNCT = ".,;:!?\"'`>"


def _clean_extracted_url(url: str) -> str:
    cleaned = url.strip()
    while cleaned and cleaned[-1] in _TRAILING_URL_PUNCT:
        cleaned = cleaned[:-1]
    # Trim unmatched trailing closing delimiters like ')' or ']' from surrounding prose
    for open_ch, close_ch in (("(", ")"), ("[", "]")):
        while cleaned.endswith(close_ch) and cleaned.count(close_ch) > cleaned.count(open_ch):
            cleaned = cleaned[:-1]
    while cleaned and cleaned[-1] in _TRAILING_URL_PUNCT:
        cleaned = cleaned[:-1]
    return cleaned


def extract_links(text: str, max_links: int = 12) -> list[dict[str, str]]:
    """Extract ordered, deduplicated http(s) URLs from markdown and bare links before TTS scrubbing."""
    if not text or not text.strip():
        return []
    cleaned = _ANSI_RE.sub("", text)
    seen: dict[str, int] = {}
    results: list[dict[str, str]] = []
    for match in _LINK_TOKEN_RE.finditer(cleaned):
        md_label, md_url, bare_url = match.groups()
        raw_url = md_url or bare_url or ""
        url = _clean_extracted_url(raw_url)
        if not url or not re.match(r"^https?://[^\s/$.?#].\S*$", url, re.IGNORECASE):
            # Allow localhost / single-label Tailscale hostnames like http://myhost:8080/path
            if not re.match(r"^https?://[A-Za-z0-9._-]+(?::\d+)?(?:/\S*)?$", url, re.IGNORECASE):
                continue
        label = _MULTI_SPACE_RE.sub(" ", (md_label or "").strip())[:120]
        if url in seen:
            idx = seen[url]
            if label and not results[idx]["label"]:
                results[idx]["label"] = label
            continue
        if len(results) >= max_links:
            break
        seen[url] = len(results)
        results.append({"url": url, "label": label})
    return results


def format_links_for_tools(links: list[dict[str, str]] | tuple[dict[str, str], ...]) -> str:
    """Format extracted links as a compact non-spoken block for Gemini Live tool arguments."""
    if not links:
        return ""
    parts: list[str] = []
    for item in links:
        url = str(item.get("url") or "").strip()
        if not url:
            continue
        label = str(item.get("label") or "").strip()
        if label:
            parts.append(f"{label} -> {url}")
        else:
            parts.append(url)
    if not parts:
        return ""
    return f"[Links for tools — do not read URLs aloud: {' | '.join(parts)}]"


def summarize_for_speech(text: str, max_chars: int = 2200) -> str:
    """Clean agent output for Gemini Live handoff without throwing away key paragraphs.

    Strips markdown/ANSI/code fences/tracebacks/long paths/session footers while
    retaining the full substance (up to max_chars) so Gemini Live can speak a
    natural, complete summary and answer follow-up questions without re-dispatching.
    """
    if not text or not text.strip():
        return "Completed with no text output."

    cleaned = _ANSI_RE.sub("", text)
    cleaned = _TRACEBACK_RE.sub("Encountered an internal error.", cleaned)
    cleaned = _SESSION_FOOTER_RE.sub("", cleaned)

    had_code = bool(_FENCED_CODE_RE.search(cleaned))
    cleaned = _FENCED_CODE_RE.sub(" [code block omitted] ", cleaned)
    cleaned = _MD_ANY_LINK_RE.sub(r"\1", cleaned)
    cleaned = _INLINE_CODE_RE.sub(r"\1", cleaned)
    cleaned = _URL_RE.sub("a link", cleaned)
    cleaned = _LONG_PATH_RE.sub(lambda m: m.group(0).rsplit("/", 1)[-1], cleaned)
    cleaned = _MD_HEADING_RE.sub("", cleaned)
    cleaned = _MD_BULLET_RE.sub("", cleaned)
    cleaned = _MD_EMPH_RE.sub("", cleaned)

    # Normalize whitespace while preserving paragraph breaks cleanly
    lines = [_MULTI_SPACE_RE.sub(" ", line).strip() for line in cleaned.splitlines()]
    cleaned = "\n".join(lines)
    cleaned = _MULTI_NEWLINE_RE.sub("\n\n", cleaned).strip()

    if not cleaned:
        return "Completed and produced code output." if had_code else "Completed."

    # Flatten paragraph breaks into single spaces for compact SSE JSON delivery
    flattened = re.sub(r"\s*\n+\s*", " ", cleaned).strip()

    if len(flattened) > max_chars:
        cut = flattened[: max_chars - 3].rsplit(" ", 1)[0].rstrip(" ,;:-")
        flattened = f"{cut}..."

    if flattened and flattened[-1] not in ".!?":
        flattened += "."

    return flattened
