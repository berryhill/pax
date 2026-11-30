from __future__ import annotations

import re

_ANSI_RE = re.compile(r"\x1b\[[0-9;]*[a-zA-Z]")
_FENCED_CODE_RE = re.compile(r"```[\s\S]*?```", re.MULTILINE)
_INLINE_CODE_RE = re.compile(r"`([^`]+)`")
_MD_LINK_RE = re.compile(r"\[([^\]]+)\]\([^)]+\)")
_URL_RE = re.compile(r"https?://\S+")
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
    cleaned = _MD_LINK_RE.sub(r"\1", cleaned)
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
