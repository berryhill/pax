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

    proc_vol = subprocess.run(
        [sys.executable, str(script_path), "--backend", "intent", "--dry-run", "volume", "--percent", "50"],
        capture_output=True,
        text=True,
        check=True,
    )
    payload_vol = json.loads(proc_vol.stdout)
    assert payload_vol["ok"] is True
    assert payload_vol["dry_run"] is True
    assert payload_vol["stream"] == "music"
    assert payload_vol["percent"] == 50


def test_spotify_ctl_volume_verifies_stream_and_reports_stuck_25_of_25(monkeypatch):
    import importlib.util
    import json

    script_path = SKILLS_ROOT / "spotify-control" / "scripts" / "spotify_ctl.py"
    spec = importlib.util.spec_from_file_location("spotify_ctl_test_mod", script_path)
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)

    # Case 1: Successful 50% on a 25-step Pixel Bluetooth scale, call stream untouched.
    state = {"music": 25, "call": 5}

    def fake_run_ok(cmd, dry_run=False):
        if cmd == ["termux-volume"]:
            out = json.dumps([
                {"stream": "call", "volume": state["call"], "max_volume": 7},
                {"stream": "music", "volume": state["music"], "max_volume": 25},
            ])
            return {"ok": True, "returncode": 0, "command": cmd, "stdout": out, "stderr": ""}
        if cmd[:2] == ["termux-volume", "music"]:
            state["music"] = int(cmd[2])
            return {"ok": True, "returncode": 0, "command": cmd, "stdout": "", "stderr": ""}
        raise AssertionError(f"Unexpected command: {cmd}")

    monkeypatch.setattr(mod, "_run_cmd", fake_run_ok)
    res_ok = mod._intent_volume(percent=50)
    assert res_ok["ok"] is True
    assert res_ok["verified"] is True
    assert res_ok["before_volume"] == 25
    assert res_ok["target_level"] == 12
    assert res_ok["after_volume"] == 12
    assert res_ok["max_volume"] == 25
    assert res_ok["call_volume_unchanged"] is True

    # Case 2: Android keeps STREAM_MUSIC stuck at 25/25 during an active call (direct 50% and --step -1).
    def fake_run_stuck(cmd, dry_run=False):
        if cmd == ["termux-volume"]:
            out = json.dumps([
                {"stream": "call", "volume": 5, "max_volume": 7},
                {"stream": "music", "volume": 25, "max_volume": 25},
            ])
            return {"ok": True, "returncode": 0, "command": cmd, "stdout": out, "stderr": ""}
        if cmd[:2] == ["termux-volume", "music"]:
            return {"ok": True, "returncode": 0, "command": cmd, "stdout": "", "stderr": ""}
        raise AssertionError(f"Unexpected command: {cmd}")

    monkeypatch.setattr(mod, "_run_cmd", fake_run_stuck)
    res_stuck = mod._intent_volume(percent=50)
    assert res_stuck["ok"] is False
    assert res_stuck["verified"] is False
    assert res_stuck["after_volume"] == 25
    assert res_stuck["max_volume"] == 25
    assert res_stuck["call_volume_unchanged"] is True
    assert "25/25" in res_stuck["error"]
    assert "STREAM_MUSIC" in res_stuck["error"]

    res_step_stuck = mod._intent_volume(step=-1)
    assert res_step_stuck["ok"] is False
    assert res_step_stuck["verified"] is False
    assert res_step_stuck["target_level"] == 24
    assert res_step_stuck["after_volume"] == 25
    assert res_step_stuck["call_volume_unchanged"] is True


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
