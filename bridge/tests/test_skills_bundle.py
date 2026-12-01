from __future__ import annotations

from pathlib import Path

import yaml

from fleet_bridge.skills import SkillRegistry

BRIDGE_ROOT = Path(__file__).resolve().parents[1]
SKILLS_ROOT = BRIDGE_ROOT / "skills"
EXPECTED_BUNDLED_SKILLS = {
    "deep-research",
    "grounded-citations",
    "web-search-ddg",
    "reddit-browse",
    "termux-host",
    "fleet-triage",
    "spotify-control",
}


def test_manifest_and_bundled_skills_parse_and_load():
    manifest_path = SKILLS_ROOT / "manifest.yaml"
    assert manifest_path.is_file(), "bridge/skills/manifest.yaml must exist"

    manifest = yaml.safe_load(manifest_path.read_text(encoding="utf-8"))
    assert isinstance(manifest, dict)
    entries = manifest.get("skills")
    assert isinstance(entries, list)

    manifest_names = {entry["name"] for entry in entries}
    assert EXPECTED_BUNDLED_SKILLS.issubset(manifest_names)

    for entry in entries:
        skill_path = SKILLS_ROOT / entry["path"]
        assert skill_path.is_file(), f"Missing skill file: {skill_path}"
        assert "termux" in entry.get("platforms", [])
        assert "linux" in entry.get("platforms", [])

        raw = skill_path.read_text(encoding="utf-8")
        assert raw.startswith("---\n"), f"{skill_path} must start with YAML frontmatter"
        parts = raw.split("---", 2)
        assert len(parts) >= 3
        fm = yaml.safe_load(parts[1])
        assert isinstance(fm, dict)
        assert fm.get("name") == entry["name"]
        assert isinstance(fm.get("description"), str) and fm["description"].strip()
        assert isinstance(fm.get("tags"), list) and len(fm["tags"]) >= 1

    registry = SkillRegistry([("voice", SKILLS_ROOT)])
    assert registry.count() >= len(EXPECTED_BUNDLED_SKILLS)

    for skill_name in EXPECTED_BUNDLED_SKILLS:
        loaded = registry.load(skill_name)
        assert loaded["found"] is True, f"SkillRegistry failed to load {skill_name}"
        assert loaded["name"] == skill_name
        assert isinstance(loaded["instructions"], str) and len(loaded["instructions"]) > 80
        assert loaded["source"] == "voice"

    search_res = registry.search("duckduckgo web search")
    matched_names = [r["name"] for r in search_res["results"]]
    assert "web-search-ddg" in matched_names


def test_spotify_control_skill_and_helper_script():
    import json
    import subprocess
    import sys

    registry = SkillRegistry([("voice", SKILLS_ROOT)])

    search_res = registry.search("spotify play music android")
    matched_names = [r["name"] for r in search_res["results"]]
    assert "spotify-control" in matched_names

    loaded = registry.load("spotify-control")
    assert loaded["found"] is True
    assert loaded["truncated"] is False
    assert "scripts/: spotify_ctl.py" in loaded.get("bundled_files", [])

    script_path = SKILLS_ROOT / "spotify-control" / "scripts" / "spotify_ctl.py"
    assert script_path.is_file()

    proc = subprocess.run(
        [sys.executable, str(script_path), "--backend", "intent", "--dry-run", "play-query", "Daft Punk"],
        capture_output=True,
        text=True,
        check=True,
    )
    payload = json.loads(proc.stdout)
    assert payload["ok"] is True
    assert payload["dry_run"] is True
    assert payload["command"][:4] == ["am", "start", "-a", "android.media.action.MEDIA_PLAY_FROM_SEARCH"]
    assert "Daft Punk" in payload["command"]

    proc_next = subprocess.run(
        [sys.executable, str(script_path), "--backend", "intent", "--dry-run", "next"],
        capture_output=True,
        text=True,
        check=True,
    )
    payload_next = json.loads(proc_next.stdout)
    assert payload_next["ok"] is True
    assert payload_next["command"] == [
        "am",
        "broadcast",
        "-a",
        "com.spotify.mobile.android.ui.widget.NEXT",
        "-p",
        "com.spotify.music",
    ]


def test_default_startup_skills_include_retrieval_within_budget():
    registry = SkillRegistry([("voice", SKILLS_ROOT)])
    prompt = registry.build_default_startup_prompt(max_chars=2600)
    assert prompt.startswith("<active_skills>")
    assert prompt.endswith("</active_skills>")
    assert "[skill: app-ui-control]" in prompt
    assert "[skill: reddit-browse]" in prompt
    assert "[skill: web-search-ddg]" in prompt
    assert len(prompt) <= 2600
    assert not prompt.endswith("...\n</active_skills>")
