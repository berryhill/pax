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

VALID_LOCALITIES = frozenset({"on-device", "local-bridge", "remote-fleet"})
VALID_PROMPT_BUDGET_TIERS = frozenset({"compact-startup", "on-demand"})
DEFAULT_LOCALITY = "local-bridge"
DEFAULT_PROMPT_BUDGET_TIER = "on-demand"


@dataclass(frozen=True)
class SkillMeta:
    name: str
    description: str
    tags: tuple[str, ...]
    category: str
    source: str
    path: Path
    locality: str = DEFAULT_LOCALITY
    default_active: bool = False
    required_local_tools: tuple[str, ...] = ()
    required_mcp: tuple[str, ...] = ()
    prompt_budget_tier: str = DEFAULT_PROMPT_BUDGET_TIER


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
            manifest_entries = _load_root_manifest(root)
            for skill_file in _iter_skill_files(root):
                meta = _parse_skill_meta(skill_file, root, source, manifest_entries=manifest_entries)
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

    def _resolve_skill(self, name: str) -> SkillMeta | None:
        key = name.strip().lower()
        if not key:
            return None
        skill = self._skills.get(key)
        if skill is not None:
            return skill
        norm = key.replace("_", "-")
        candidates = [
            s
            for s in self._skills.values()
            if s.name.lower().replace("_", "-") == norm
        ]
        if len(candidates) == 1:
            return candidates[0]
        return None

    def list_skills_metadata(
        self,
        available_mcp_servers: set[str] | None = None,
        available_local_tools: set[str] | None = None,
    ) -> list[dict[str, Any]]:
        self.refresh()
        ordered = sorted(self._skills.values(), key=lambda s: s.name.lower())
        return [
            _skill_meta_to_dict(
                s,
                available_mcp_servers=available_mcp_servers,
                available_local_tools=available_local_tools,
            )
            for s in ordered
        ]

    def get_skill_detail(
        self,
        name: str,
        available_mcp_servers: set[str] | None = None,
        available_local_tools: set[str] | None = None,
        max_chars: int = 12000,
    ) -> dict[str, Any] | None:
        self.refresh()
        skill = self._resolve_skill(name)
        if skill is None:
            return None

        try:
            raw = skill.path.read_text(encoding="utf-8", errors="replace")
        except Exception as exc:
            logger.warning("Failed reading skill '%s': %s", skill.name, exc)
            return None

        body = _FRONTMATTER_RE.sub("", raw, count=1).strip()
        truncated = False
        if len(body) > max_chars:
            body = body[:max_chars].rsplit("\n", 1)[0].rstrip() + "\n\n[Skill body truncated]"
            truncated = True

        skill_dir = skill.path.parent
        extras: list[str] = []
        for sub in ("references", "scripts", "examples", "resources"):
            sub_dir = skill_dir / sub
            if sub_dir.is_dir():
                files = sorted(p.name for p in sub_dir.iterdir() if p.is_file())[:8]
                if files:
                    extras.append(f"{sub}/: {', '.join(files)}")

        detail = _skill_meta_to_dict(
            skill,
            available_mcp_servers=available_mcp_servers,
            available_local_tools=available_local_tools,
        )
        detail["body"] = body
        detail["truncated"] = truncated
        if extras:
            detail["bundled_files"] = extras
        return detail

    def build_default_startup_prompt(self, max_chars: int = 1800) -> str:
        self.refresh()
        if max_chars <= 0:
            return ""
        selected = sorted(
            (
                s
                for s in self._skills.values()
                if s.default_active and s.prompt_budget_tier == "compact-startup"
            ),
            key=lambda s: s.name.lower(),
        )
        if not selected:
            return ""

        header = "<active_skills>\n"
        footer = "\n</active_skills>"
        overhead = len(header) + len(footer)
        if max_chars <= overhead + 16:
            return ""

        budget = max_chars - overhead
        blocks: list[str] = []
        used = 0
        for skill in selected:
            try:
                raw = skill.path.read_text(encoding="utf-8", errors="replace")
            except Exception:
                continue
            body = _FRONTMATTER_RE.sub("", raw, count=1).strip()
            if not body:
                continue
            block = f"[skill: {skill.name}]\n{body}"
            sep = 2 if blocks else 0
            if used + sep + len(block) <= budget:
                blocks.append(block)
                used += sep + len(block)
            else:
                remaining = budget - used - sep
                if remaining > 40:
                    trimmed = block[: remaining - 3].rsplit("\n", 1)[0].rstrip()
                    if not trimmed:
                        trimmed = block[: remaining - 3].rstrip()
                    blocks.append(trimmed + "...")
                break

        if not blocks:
            return ""
        return f"{header}" + "\n\n".join(blocks) + f"{footer}"


def _load_root_manifest(root: Path) -> dict[str, dict[str, Any]]:
    manifest_path = root / "manifest.yaml"
    if not manifest_path.is_file():
        return {}
    try:
        data = yaml.safe_load(manifest_path.read_text(encoding="utf-8", errors="replace"))
    except Exception:
        logger.warning("Failed parsing skills manifest %s", manifest_path, exc_info=True)
        return {}
    if not isinstance(data, dict):
        return {}
    entries = data.get("skills")
    if not isinstance(entries, list):
        return {}
    result: dict[str, dict[str, Any]] = {}
    for entry in entries:
        if isinstance(entry, dict) and isinstance(entry.get("name"), str) and entry["name"].strip():
            result[entry["name"].strip().lower()] = entry
    return result


def _normalize_str_tuple(raw: Any) -> tuple[str, ...]:
    if not isinstance(raw, (list, tuple)):
        return ()
    seen: list[str] = []
    for item in raw:
        text = str(item).strip()
        if text and text not in seen:
            seen.append(text)
    return tuple(seen)


def _compute_dependency_health(
    skill: SkillMeta,
    available_mcp_servers: set[str] | None = None,
    available_local_tools: set[str] | None = None,
) -> dict[str, Any]:
    missing_mcp = (
        [m for m in skill.required_mcp if m not in available_mcp_servers]
        if available_mcp_servers is not None
        else []
    )
    missing_local_tools = (
        [t for t in skill.required_local_tools if t not in available_local_tools]
        if available_local_tools is not None
        else []
    )
    return {
        "ready": not missing_mcp and not missing_local_tools,
        "missing_mcp": missing_mcp,
        "missing_local_tools": missing_local_tools,
    }


def _skill_meta_to_dict(
    skill: SkillMeta,
    available_mcp_servers: set[str] | None = None,
    available_local_tools: set[str] | None = None,
) -> dict[str, Any]:
    health = _compute_dependency_health(
        skill,
        available_mcp_servers=available_mcp_servers,
        available_local_tools=available_local_tools,
    )
    return {
        "name": skill.name,
        "description": skill.description,
        "tags": list(skill.tags),
        "category": skill.category,
        "source": skill.source,
        "locality": skill.locality,
        "default_active": skill.default_active,
        "prompt_budget_tier": skill.prompt_budget_tier,
        "required_local_tools": list(skill.required_local_tools),
        "required_mcp": list(skill.required_mcp),
        "ready": health["ready"],
        "missing_mcp": health["missing_mcp"],
        "missing_local_tools": health["missing_local_tools"],
    }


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


def _parse_skill_meta(
    skill_file: Path,
    root: Path,
    source: str,
    manifest_entries: dict[str, dict[str, Any]] | None = None,
) -> SkillMeta | None:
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
    fm: dict[str, Any] = {}

    match = _FRONTMATTER_RE.match(text)
    if match:
        try:
            loaded_fm = yaml.safe_load(match.group(1)) or {}
            if isinstance(loaded_fm, dict):
                fm = loaded_fm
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

    manifest_entry: dict[str, Any] = {}
    if manifest_entries:
        manifest_entry = (
            manifest_entries.get(name.lower())
            or manifest_entries.get(fallback_name.lower())
            or {}
        )

    raw_locality = manifest_entry.get("locality", fm.get("locality", DEFAULT_LOCALITY))
    locality = str(raw_locality).strip() if isinstance(raw_locality, str) else DEFAULT_LOCALITY
    if locality not in VALID_LOCALITIES:
        locality = DEFAULT_LOCALITY

    if "default_active" in manifest_entry:
        default_active = bool(manifest_entry["default_active"])
    elif "default_active" in fm:
        default_active = bool(fm["default_active"])
    else:
        default_active = False

    if "required_local_tools" in manifest_entry:
        required_local_tools = _normalize_str_tuple(manifest_entry["required_local_tools"])
    else:
        required_local_tools = _normalize_str_tuple(fm.get("required_local_tools"))

    if "required_mcp" in manifest_entry:
        required_mcp = _normalize_str_tuple(manifest_entry["required_mcp"])
    else:
        required_mcp = _normalize_str_tuple(fm.get("required_mcp"))

    raw_tier = manifest_entry.get(
        "prompt_budget_tier",
        fm.get("prompt_budget_tier", DEFAULT_PROMPT_BUDGET_TIER),
    )
    prompt_budget_tier = (
        str(raw_tier).strip() if isinstance(raw_tier, str) else DEFAULT_PROMPT_BUDGET_TIER
    )
    if prompt_budget_tier not in VALID_PROMPT_BUDGET_TIERS:
        prompt_budget_tier = DEFAULT_PROMPT_BUDGET_TIER

    return SkillMeta(
        name=name,
        description=description,
        tags=tuple(tags),
        category=category,
        source=source,
        path=skill_file,
        locality=locality,
        default_active=default_active,
        required_local_tools=required_local_tools,
        required_mcp=required_mcp,
        prompt_budget_tier=prompt_budget_tier,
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
