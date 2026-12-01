"""Tests for Antigravity shipper agent profile wiring and end-to-end delivery prompt."""

from __future__ import annotations

import asyncio
from pathlib import Path

from fleet_bridge import adapters as adapters_mod
from fleet_bridge.adapters import AgyCliAdapter, RemoteAgyAdapter, build_default_registry
from fleet_bridge.config import BridgeConfig


def test_bridge_config_reads_agy_agent_env(monkeypatch):
    monkeypatch.setenv("AGY_AGENT", "pax-shipper")
    monkeypatch.setenv("FLEET_REMOTE_AGY_AGENT", "remote-shipper")
    cfg = BridgeConfig.from_env()
    assert cfg.agy_agent == "pax-shipper"
    assert cfg.remote_agy_agent == "remote-shipper"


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


def test_remote_agy_adapter_passes_agent_flag(monkeypatch):
    captured: dict = {}

    async def fake_exec(cmd, **kwargs):
        captured["cmd"] = cmd
        captured["stdin_text"] = kwargs.get("stdin_text", "")
        return "remote done"

    monkeypatch.setattr(adapters_mod, "_exec_agy_stream", fake_exec)
    monkeypatch.setattr(adapters_mod.shutil, "which", lambda name: f"/usr/bin/{name}")

    adapter = RemoteAgyAdapter(
        ssh_host="example-host",
        remote_agy_bin="~/.local/bin/agy",
        skip_permissions=True,
        agent="project-shipper",
    )
    res = asyncio.run(adapter.run("Ship fix"))
    assert res == "remote done"
    remote_script = captured["cmd"][-1]
    assert "--agent project-shipper" in remote_script
    assert "ship end-to-end" in captured["stdin_text"]


def test_build_default_registry_wires_agy_agent(monkeypatch):
    monkeypatch.setattr(adapters_mod.shutil, "which", lambda name: f"/usr/bin/{name}")
    cfg = BridgeConfig(
        enable_agy=True,
        agy_agent="pax-shipper",
        remote_ssh_host="example-host",
        remote_agy_bin="~/.local/bin/agy",
        remote_agy_agent="remote-shipper",
        data_dir=Path("/tmp/pax-test-data"),
    )
    built = build_default_registry(cfg)
    assert built["agy"]._agent == "pax-shipper"
    assert built["agy_workstation"]._agent == "remote-shipper"
