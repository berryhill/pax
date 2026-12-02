from __future__ import annotations

from pathlib import Path

from fastapi.testclient import TestClient

from fleet_bridge.config import BridgeConfig, resolve_default_data_dir
from fleet_bridge.mcp_proxy import CLIENT_INFO
from fleet_bridge.server import BRIDGE_ROOT, SERVER_INFO, create_app
from fleet_bridge.skills import SkillRegistry


def test_bridge_identifies_as_pax(tmp_path: Path) -> None:
    assert SERVER_INFO["name"] == "pax-fleet-bridge"
    assert CLIENT_INFO["name"] == "pax-fleet-bridge"

    cfg = BridgeConfig(
        host="127.0.0.1",
        port=8765,
        bearer_token="",
        workdir=str(tmp_path),
        data_dir=tmp_path / "data",
        enable_agy=False,
        enable_doer=False,
    )
    app = create_app(cfg)
    assert app.title == "Pax Fleet MCP SSE Bridge"

    with TestClient(app) as client:
        resp = client.get("/health")
        assert resp.status_code == 200
        body = resp.json()
        assert body["server"]["name"] == "pax-fleet-bridge"


def test_resolve_default_data_dir_fresh_and_legacy_fallback(tmp_path: Path) -> None:
    # Fresh home defaults to ~/.local/share/pax
    fresh = resolve_default_data_dir(home=tmp_path)
    assert fresh == tmp_path / ".local" / "share" / "pax"

    # Existing legacy ~/.local/share/voicerr with memory.sqlite3 is preserved
    legacy = tmp_path / ".local" / "share" / "voicerr"
    legacy.mkdir(parents=True)
    (legacy / "memory.sqlite3").write_bytes(b"sqlite-fixture")
    assert resolve_default_data_dir(home=tmp_path) == legacy

    # Once ~/.local/share/pax exists, prefer it
    pax_dir = tmp_path / ".local" / "share" / "pax"
    pax_dir.mkdir(parents=True)
    assert resolve_default_data_dir(home=tmp_path) == pax_dir


def test_templates_and_bundled_skills_identify_as_pax() -> None:
    for filename in ("fleet_context.example.md", "fleet_context.termux.md"):
        text = (BRIDGE_ROOT / filename).read_text(encoding="utf-8")
        assert "You are Pax" in text
        assert "You are Voicerr" not in text

    deprecated_ctx = (BRIDGE_ROOT / "fleet_context.termux.md").read_text(encoding="utf-8")
    assert "DEPRECATED" in deprecated_ctx

    registry = SkillRegistry([("voice", BRIDGE_ROOT / "skills")])
    assert registry.load("termux-host")["found"] is False
    assert registry.load("device-ops-termux")["found"] is False

    ddg_skill = registry.load("web-search-ddg")
    assert ddg_skill["found"] is True
    assert "Pax bridge" in ddg_skill["instructions"]
