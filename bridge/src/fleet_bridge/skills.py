from __future__ import annotations

import logging
import re
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import yaml

logger = logging.getLogger(__name__)

_FRONTMATTER_RE = re.compile(r"^---\s*\n([\s\S]*?)\n---\s*\n?", re.MULTILINE)
_TOKEN_RE = re.compile(r"[a-z0-9][a-z0-9_-]*")


@dataclass(frozen=True)
class SkillMeta:
    name: str
    description: str
    tags: tuple[str, ...]
    category: str
    source: str
    path: Path


class SkillRegistry:
    """Progressive-disclosure SKILL.md index across local voice, agy, and Hermes skill dirs."""

    def __init__(self, roots: list[tuple[str, Path]], refresh_interval_sec: float = 30.0) -> None:
        self._roots = roots
        self._refresh_interval_sec = refresh_interval_sec
        self._skills: dict[str, SkillMeta] = {}
        self._last_scan: float = 0.0
        self.refresh(force=True)

    def refresh(self, force: bool = False) -> None:
        now = time.monotonic()
        if not force and (now - self._last_scan) < self._refresh_interval_sec and self._skills:
            return
        self._last_scan = now

        found: dict[str, SkillMeta] = {}
        # Scan in reverse priority order so earlier roots (e.g. voice skills) override duplicates
        for source, root in reversed(self._roots):
            if not root.is_dir():
                continue
            for skill_file in _iter_skill_files(root):
                meta = _parse_skill_meta(skill_file, root, source)
                if meta:
                    found[meta.name.lower()] = meta

        self._skills = found
        logger.info("Indexed %d skills across %d root(s)", len(self._skills), len(self._roots))

    def count(self) -> int:
        self.refresh()
        return len(self._skills)

    def list_categories(self, category_filter: str | None = None, limit: int = 20) -> dict[str, Any]:
        self.refresh()
        skills = sorted(self._skills.values(), key=lambda s: (s.category, s.name))
        if category_filter and category_filter.strip():
            needle = category_filter.strip().lower()
            matched = [
                s
                for s in skills
                if needle in s.category.lower()
                or needle in s.source.lower()
                or needle in s.name.lower()
                or any(needle in t.lower() for t in s.tags)
            ]
            return {
                "filter": category_filter,
                "total_matched": len(matched),
                "skills": [
                    {
                        "name": s.name,
                        "category": s.category,
                        "source": s.source,
                        "description": _short_desc(s.description),
                    }
                    for s in matched[:limit]
                ],
            }

        counts: dict[str, int] = {}
        for s in skills:
            counts[s.category] = counts.get(s.category, 0) + 1
        top_cats = sorted(counts.items(), key=lambda kv: (-kv[1], kv[0]))[:20]
        return {
            "total_skills": len(skills),
            "categories": [{"category": k, "count": v} for k, v in top_cats],
            "hint": "Call manage_skills(action='search', query='...') to find skills by topic, or action='load' with an exact skill name.",
        }

    def search(self, query: str, limit: int = 8) -> dict[str, Any]:
        self.refresh()
        q = query.strip().lower()
        if not q:
            return self.list_categories(limit=limit)

        tokens = set(_TOKEN_RE.findall(q))
        scored: list[tuple[float, SkillMeta]] = []
        for skill in self._skills.values():
            score = _score_skill(skill, q, tokens)
            if score > 0:
                scored.append((score, skill))

        scored.sort(key=lambda item: (-item[0], item[1].name))
        results = [
            {
                "name": s.name,
                "category": s.category,
                "source": s.source,
                "tags": list(s.tags[:6]),
                "description": _short_desc(s.description),
            }
            for _, s in scored[:limit]
        ]
        return {
            "query": query,
            "match_count": len(scored),
            "results": results,
        }

    def load(self, name: str, max_chars: int = 6000) -> dict[str, Any]:
        self.refresh()
        key = name.strip().lower()
        skill = self._skills.get(key)
        if skill is None:
            # Soft fallback: substring or hyphen/underscore normalized match
            norm = key.replace("_", "-")
            candidates = [
                s
                for s in self._skills.values()
                if s.name.lower().replace("_", "-") == norm or norm in s.name.lower()
            ]
            if len(candidates) == 1:
                skill = candidates[0]
            elif candidates:
                return {
                    "found": False,
                    "error": f"Multiple skills match '{name}'. Pick an exact name.",
                    "suggestions": [s.name for s in candidates[:6]],
                }
            else:
                search_res = self.search(name, limit=5)
                return {
                    "found": False,
                    "error": f"No skill named '{name}' found.",
                    "suggestions": [r["name"] for r in search_res.get("results", [])],
                }

        try:
            raw = skill.path.read_text(encoding="utf-8", errors="replace")
        except Exception as exc:
            return {"found": False, "error": f"Failed reading skill '{skill.name}': {exc}"}

        body = _FRONTMATTER_RE.sub("", raw, count=1).strip()
        truncated = False
        if len(body) > max_chars:
            body = body[:max_chars].rsplit("\n", 1)[0].rstrip() + "\n\n[Skill body truncated for voice context]"
            truncated = True

        skill_dir = skill.path.parent
        extras = []
        for sub in ("references", "scripts", "examples", "resources"):
            sub_dir = skill_dir / sub
            if sub_dir.is_dir():
                files = sorted(p.name for p in sub_dir.iterdir() if p.is_file())[:8]
                if files:
                    extras.append(f"{sub}/: {', '.join(files)}")

        result: dict[str, Any] = {
            "found": True,
            "name": skill.name,
            "source": skill.source,
            "category": skill.category,
            "description": skill.description,
            "instructions": body,
            "truncated": truncated,
            "note": (
                "Skill loaded into your active session context. Follow these instructions "
                "directly, or pass skills=['" + skill.name + "'] in dispatch_task so Hermes "
                "also preloads this skill."
            ),
        }
        if extras:
            result["bundled_files"] = extras
        return result


def _iter_skill_files(root: Path) -> list[Path]:
    results: list[Path] = []
    try:
        for path in root.rglob("SKILL.md"):
            rel_parts = path.relative_to(root).parts
            # Skip archived or hidden directories like .archive, .git, __pycache__
            if any(part.startswith(".") or part == "__pycache__" for part in rel_parts[:-1]):
                continue
            if path.is_file():
                results.append(path)
    except Exception:
        logger.warning("Error scanning skills root %s", root, exc_info=True)
    return results


def _parse_skill_meta(skill_file: Path, root: Path, source: str) -> SkillMeta | None:
    try:
        text = skill_file.read_text(encoding="utf-8", errors="replace")
    except Exception:
        return None

    rel = skill_file.relative_to(root)
    fallback_name = skill_file.parent.name
    category = rel.parts[0] if len(rel.parts) >= 3 else source

    name = fallback_name
    description = ""
    tags: list[str] = []

    match = _FRONTMATTER_RE.match(text)
    if match:
        try:
            fm = yaml.safe_load(match.group(1)) or {}
            if isinstance(fm, dict):
                if isinstance(fm.get("name"), str) and fm["name"].strip():
                    name = fm["name"].strip()
                if isinstance(fm.get("description"), str):
                    description = fm["description"].strip()
                raw_tags = fm.get("tags")
                if not raw_tags and isinstance(fm.get("metadata"), dict):
                    hermes_meta = fm["metadata"].get("hermes")
                    if isinstance(hermes_meta, dict):
                        raw_tags = hermes_meta.get("tags")
                if isinstance(raw_tags, list):
                    tags = [str(t).strip() for t in raw_tags if str(t).strip()]
        except Exception:
            logger.debug("Invalid YAML frontmatter in %s", skill_file)

    if not description:
        body = _FRONTMATTER_RE.sub("", text, count=1).strip()
        for line in body.splitlines():
            clean = line.strip().lstrip("#").strip()
            if clean:
                description = clean
                break

    return SkillMeta(
        name=name,
        description=description,
        tags=tuple(tags),
        category=category,
        source=source,
        path=skill_file,
    )


def _score_skill(skill: SkillMeta, full_query: str, tokens: set[str]) -> float:
    name_l = skill.name.lower()
    desc_l = skill.description.lower()
    cat_l = skill.category.lower()
    tags_l = [t.lower() for t in skill.tags]

    score = 0.0
    if full_query == name_l:
        score += 100.0
    elif full_query in name_l:
        score += 40.0
    if full_query in desc_l:
        score += 15.0

    name_tokens = set(_TOKEN_RE.findall(name_l))
    tag_tokens = set()
    for t in tags_l:
        tag_tokens.update(_TOKEN_RE.findall(t))
    desc_tokens = set(_TOKEN_RE.findall(desc_l))
    cat_tokens = set(_TOKEN_RE.findall(cat_l))

    for tok in tokens:
        if tok in name_tokens:
            score += 12.0
        elif any(tok in nt for nt in name_tokens):
            score += 6.0
        if tok in tag_tokens:
            score += 8.0
        if tok in cat_tokens:
            score += 5.0
        if tok in desc_tokens:
            score += 3.0

    # Slight boost for local voice skills when tied
    if score > 0 and skill.source == "voice":
        score += 1.5
    return score


def _short_desc(text: str, max_chars: int = 180) -> str:
    flat = " ".join(text.split())
    if len(flat) <= max_chars:
        return flat
    return flat[: max_chars - 3].rsplit(" ", 1)[0].rstrip(" ,;:-") + "..."
