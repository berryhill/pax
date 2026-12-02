"""Tests for Antigravity shipper agent profile wiring and end-to-end delivery prompt."""

from __future__ import annotations

import asyncio
from pathlib import Path

from fleet_bridge import adapters as adapters_mod
from fleet_bridge.adapters import AgyCliAdapter, build_default_registry
from fleet_bridge.config import BridgeConfig, LocalAgentSpec


def test_bridge_config_reads_agy_agent_env(monkeypatch):
    monkeypatch.setattr("fleet_bridge.config._load_dotenv_if_present", lambda: None)
    monkeypatch.setenv("AGY_AGENT", "pax-shipper")
    cfg = BridgeConfig.from_env(load_dotenv=False)
    assert cfg.agy_agent == "pax-shipper"
    assert not hasattr(cfg, "remote_agy_agent")
    assert not hasattr(adapters_mod, "RemoteAgyAdapter")


def test_agy_cli_adapter_passes_agent_flag_and_e2e_shipping_prompt(monkeypatch):
    captured: dict = {}

    async def fake_exec(cmd, **kwargs):
        captured["cmd"] = cmd
        captured["kwargs"] = kwargs
        return "done"

    monkeypatch.setattr(adapters_mod, "_exec_agy_stream", fake_exec)
    monkeypatch.setattr(adapters_mod.shutil, "which", lambda name: f"/usr/bin/{name}")

    adapter = AgyCliAdapter(
        agy_bin="agy",
        skip_permissions=True,
        effort="medium",
        agent="pax-shipper",
    )
    res = asyncio.run(adapter.run("Implement feature X"))
    assert res == "done"

    cmd = captured["cmd"]
    assert "--agent" in cmd
    assert cmd[cmd.index("--agent") + 1] == "pax-shipper"
    assert "--dangerously-skip-permissions" in cmd

    prompt_arg = next(a for a in cmd if a.startswith("-p="))
    assert "ship end-to-end" in prompt_arg
    assert "Pull Request" in prompt_arg
    assert "never stop at an unpushed branch" in prompt_arg


def test_agy_cli_adapter_sanitizes_invalid_agent_name(monkeypatch):
    captured: dict = {}

    async def fake_exec(cmd, **kwargs):
        captured["cmd"] = cmd
        return "done"

    monkeypatch.setattr(adapters_mod, "_exec_agy_stream", fake_exec)
    monkeypatch.setattr(adapters_mod.shutil, "which", lambda name: f"/usr/bin/{name}")

    adapter = AgyCliAdapter(agy_bin="agy", agent="bad agent; rm -rf /")
    asyncio.run(adapter.run("Check status"))
    assert "--agent" not in captured["cmd"]


def test_build_default_registry_wires_local_agy_and_specialist_agy_profiles(monkeypatch):
    monkeypatch.setattr(adapters_mod.shutil, "which", lambda name: f"/usr/bin/{name}")
    cfg = BridgeConfig(
        enable_agy=True,
        agy_agent="pax-shipper",
        local_agents=(
            LocalAgentSpec(
                name="agy-reviewer",
                kind="agy",
                aliases=("reviewer",),
                agy_agent="code-reviewer",
                effort="high",
            ),
        ),
        data_dir=Path("/tmp/pax-test-data"),
    )
    built = build_default_registry(cfg)
    assert built["agy"]._agent == "pax-shipper"
    assert built["agy-reviewer"]._agent == "code-reviewer"
    assert built["agy-reviewer"].info.aliases == ("reviewer",)
