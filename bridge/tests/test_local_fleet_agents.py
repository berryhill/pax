"""Tests for direct local multi-profile fleet agents, legacy SSH deprecation safety, and Tailscale pairing URL."""

from __future__ import annotations

import datetime as real_datetime
import json
import logging
import shutil
import socket
import subprocess
from pathlib import Path
from types import SimpleNamespace

import pytest

from fleet_bridge import adapters, pairing, server
from fleet_bridge.adapters import (
    AgyCliAdapter,
    HermesAdapter,
    build_default_registry,
    discover_local_hermes_profiles,
    parse_hermes_profile_list,
)
from fleet_bridge.config import (
    BridgeConfig,
    LocalAgentSpec,
    load_local_agents_file,
    parse_local_profiles_env,
)
from fleet_bridge.jobs import JobManager
from fleet_bridge.mcp_proxy import McpProxyManager
from fleet_bridge.memory import Memory
from fleet_bridge.pairing import resolve_bridge_url
from fleet_bridge.skills import SkillRegistry


def test_ssh_relay_adapters_and_config_fields_removed() -> None:
    assert not hasattr(adapters, "RemoteHermesAdapter")
    assert not hasattr(adapters, "RemoteAgyAdapter")
    assert not hasattr(adapters, "discover_remote_hermes_profiles")

    cfg = BridgeConfig()
    for removed_attr in (
        "remote_ssh_host",
        "remote_agent_name",
        "remote_hermes_bin",
        "remote_agy_name",
        "remote_agy_bin",
        "remote_agy_workdir",
        "remote_agy_skip_permissions",
        "remote_agy_agent",
        "remote_agents",
        "remote_discover_profiles",
    ):
        assert not hasattr(cfg, removed_attr)


def test_local_hermes_adapter_cmd_construction_and_validation(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setattr(shutil, "which", lambda name: "/usr/bin/hermes" if name == "hermes" else None)

    class FakeDate(real_datetime.date):
        @classmethod
        def today(cls):
            return real_datetime.date(2026, 12, 2)

    class FakeDatetimeModule:
        date = FakeDate

    monkeypatch.setattr(adapters, "datetime", FakeDatetimeModule)

    adapter = HermesAdapter(
        name="alice-ops",
        hermes_bin="hermes",
        profile="alice-ops",
        aliases=("alice",),
        workdir=str(tmp_path),
        session_prefix="voice-alice",
        rotate_daily=True,
    )
    assert adapter.info.kind == "hermes"
    assert adapter.info.available is True
    assert adapter.info.profile == "alice-ops"
    assert adapter.info.aliases == ("alice",)

    cmd, effective_cwd = adapter.build_local_cmd(skills=["fleet-triage", "../bad;rm -rf /"])
    assert cmd[:8] == [
        "/usr/bin/hermes",
        "-p",
        "alice-ops",
        "chat",
        "-Q",
        "--query-file",
        "-",
        "--format",
    ]
    assert "stream-json" in cmd
    assert "--continue" in cmd
    assert "voice-alice-2026-12-02" in cmd
    assert "-s" in cmd
    assert "fleet-triage" in cmd
    assert not any("bad" in part for part in cmd)
    assert effective_cwd == str(tmp_path.resolve())

    # Default profile (no -p) and oneshot (--source tool)
    default_agent = HermesAdapter(name="gateway", hermes_bin="hermes")
    gw_cmd, _ = default_agent.build_local_cmd()
    assert "-p" not in gw_cmd
    assert "--source" in gw_cmd
    assert "tool" in gw_cmd

    # Strict validation rejects unsafe profile / name values
    for bad in ("alice; id", "$(whoami)", "-bad", "a/b", "alice ops", ""):
        if bad != "":
            with pytest.raises(ValueError):
                HermesAdapter(name="alice", profile=bad)
        with pytest.raises(ValueError):
            HermesAdapter(name=bad)


@pytest.mark.asyncio
async def test_local_hermes_specialist_execution_and_gateway_only(tmp_path: Path, monkeypatch) -> None:
    hermes_stub = tmp_path / "hermes"
    trace_file = tmp_path / "hermes.trace"
    hermes_stub.write_text(
        "#!/usr/bin/env python3\n"
        "import json, sys\n"
        "prompt = sys.stdin.read()\n"
        f'with open({str(trace_file)!r}, "a", encoding="utf-8") as fh:\n'
        '    fh.write(json.dumps({"argv": sys.argv[1:], "prompt": prompt}) + "\\n")\n'
        'print(json.dumps({"type": "tool_use", "name": "read_file"}))\n'
        'print(json.dumps({"type": "result", "text": "Direct local reply from Alice"}))\n'
    )
    hermes_stub.chmod(0o700)

    adapter = HermesAdapter(
        name="alice-ops",
        hermes_bin=str(hermes_stub),
        profile="alice-ops",
        aliases=("alice",),
    )

    progress_steps: list[str] = []
    output = await adapter.run(
        "Summarize the latest brief",
        on_progress=progress_steps.append,
        skills=["deep-research"],
    )
    assert output == "Direct local reply from Alice"
    assert "starting alice-ops" in progress_steps
    assert "reading files" in progress_steps

    trace = json.loads(trace_file.read_text(encoding="utf-8").strip())
    argv = trace["argv"]
    assert "-p" in argv
    assert argv[argv.index("-p") + 1] == "alice-ops"
    assert "-s" in argv
    assert argv[argv.index("-s") + 1] == "deep-research"
    assert "Summarize the latest brief" in trace["prompt"]

    gw_only = HermesAdapter(
        name="board-bot",
        hermes_bin=str(hermes_stub),
        profile="board-bot",
        gateway_only=True,
    )
    assert gw_only.info.gateway_only is True
    assert gw_only.info.available is False
    with pytest.raises(RuntimeError, match="gateway_only"):
        await gw_only.run("hello")


def test_local_agents_file_env_parsing_and_legacy_ssh_deprecation_warning(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    monkeypatch.setattr("fleet_bridge.config._load_dotenv_if_present", lambda: None)

    agents_file = tmp_path / "fleet_agents.json"
    agents_file.write_text(
        json.dumps(
            {
                "agents": [
                    {
                        "name": "alice-ops",
                        "profile": "alice-ops",
                        "aliases": ["alice"],
                        "description": "Local Alice specialist",
                    },
                    {
                        "name": "carol-review",
                        "requires_approval": True,
                    },
                    {
                        "name": "agy-shipper",
                        "kind": "agy",
                        "agent": "pax-shipper",
                        "effort": "high",
                        "aliases": ["shipper"],
                        "description": "Local Antigravity shipper profile",
                    },
                    {
                        "name": "disabled-agent",
                        "enabled": False,
                    },
                    {
                        "name": "legacy-ssh-bot",
                        "profile": "legacy-bot",
                        "ssh_host": "ops@other-host.ts.net",
                    },
                ]
            }
        ),
        encoding="utf-8",
    )

    with caplog.at_level(logging.WARNING):
        loaded = load_local_agents_file(agents_file)

    by_name = {s.name: s for s in loaded}
    assert set(by_name) == {"alice-ops", "carol-review", "agy-shipper"}
    assert "legacy-ssh-bot" not in by_name
    assert by_name["alice-ops"].aliases == ("alice",)
    assert by_name["carol-review"].profile == "carol-review"
    assert by_name["carol-review"].aliases == ("carol",)
    assert by_name["carol-review"].requires_approval is True
    assert by_name["agy-shipper"].kind == "agy"
    assert by_name["agy-shipper"].agy_agent == "pax-shipper"
    assert any(
        "Skipping deprecated SSH relay agent" in rec.message and "pax-bridge pair" in rec.message
        for rec in caplog.records
    )

    # Env parsing with unambiguous & ambiguous short aliases
    env_specs = parse_local_profiles_env(
        "alice=alice-ops,bob-research,john-doe,john-smith,dave"
    )
    env_by_name = {s.name: s for s in env_specs}
    assert env_by_name["alice-ops"].aliases == ("alice",)
    assert env_by_name["bob-research"].aliases == ("bob",)
    assert "john" not in env_by_name["john-doe"].aliases
    assert "john" not in env_by_name["john-smith"].aliases
    assert env_by_name["dave"].aliases == ()

    # Legacy FLEET_REMOTE_* env vars log clear deprecation warning without crashing
    caplog.clear()
    monkeypatch.setenv("FLEET_REMOTE_SSH_HOST", "operator@workstation.ts.net")
    monkeypatch.setenv("FLEET_REMOTE_PROFILES", "stale-ssh-profile")
    monkeypatch.setenv("FLEET_AGENTS_FILE", str(agents_file))
    monkeypatch.setenv("FLEET_LOCAL_PROFILES", "alice-ops,dave")
    monkeypatch.setenv("FLEET_DISCOVER_LOCAL_PROFILES", "1")
    with caplog.at_level(logging.WARNING):
        cfg = BridgeConfig.from_env(load_dotenv=False)

    cfg_by_name = {s.name: s for s in cfg.local_agents}
    assert set(cfg_by_name) == {"alice-ops", "carol-review", "agy-shipper", "dave"}
    assert "stale-ssh-profile" not in cfg_by_name
    assert cfg_by_name["alice-ops"].description == "Local Alice specialist"
    assert cfg.discover_local_profiles is True
    assert any(
        "FLEET_REMOTE_SSH_HOST" in rec.message and "pax-bridge pair" in rec.message
        for rec in caplog.records
    )


def test_discover_local_hermes_profiles_without_ssh(tmp_path: Path, monkeypatch) -> None:
    hermes_stub = tmp_path / "hermes"
    hermes_stub.write_text(
        "#!/usr/bin/env python3\n"
        "import sys\n"
        "assert sys.argv[1:] == ['profile', 'list']\n"
        "print('NAME            STATUS')\n"
        "print('----            ------')\n"
        "print('* default       active')\n"
        "print('  alice-ops     ready')\n"
        "print('  bob-research  ready')\n"
        "print('  doer          ready')\n"
    )
    hermes_stub.chmod(0o700)

    discovered = discover_local_hermes_profiles(str(hermes_stub))
    by_name = {s.name: s for s in discovered}
    assert set(by_name) == {"alice-ops", "bob-research", "doer"}
    assert by_name["alice-ops"].aliases == ("alice",)
    assert by_name["bob-research"].aliases == ("bob",)

    # Built registry registers discovered profiles locally and avoids duplicating enabled hermes_doer
    cfg = BridgeConfig(
        hermes_bin=str(hermes_stub),
        enable_doer=True,
        enable_agy=False,
    )
    registry = build_default_registry(cfg, discovered_local_agents=discovered)
    assert "alice-ops" in registry
    assert "bob-research" in registry
    assert "hermes_doer" in registry
    assert "doer" not in registry  # not duplicated when hermes_doer already owns profile='doer'
    assert all(a.info.kind in ("hermes", "agy") for a in registry.values())


def test_parse_hermes_profile_list() -> None:
    text_out = """
    NAME            STATUS
    ----            ------
    * default       active
      alice-ops  ready
      bob-research    ready
      dave        ready
    """
    assert parse_hermes_profile_list(text_out) == ["alice-ops", "bob-research", "dave"]

    json_out = json.dumps({"profiles": [{"name": "default"}, {"name": "alice-ops"}, {"name": "eve"}]})
    assert parse_hermes_profile_list(json_out) == ["alice-ops", "eve"]


def test_resolve_bridge_url_prefers_public_url_then_tailscale_then_hostname(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # 1. Explicit override wins over everything
    cfg_pub = BridgeConfig(host="0.0.0.0", port=8765, public_url="https://pub.example.ts.net")
    assert resolve_bridge_url(cfg_pub, override_url="https://override.example.ts.net/") == "https://override.example.ts.net"

    # 2. FLEET_PUBLIC_URL wins over Tailscale auto-detection
    assert resolve_bridge_url(cfg_pub) == "https://pub.example.ts.net"

    # 3. Explicit non-wildcard bind host (e.g. 127.0.0.1) is used directly
    cfg_loopback = BridgeConfig(host="127.0.0.1", port=9000, public_url="")
    assert resolve_bridge_url(cfg_loopback) == "http://127.0.0.1:9000"

    # 4. Wildcard 0.0.0.0 auto-detects Tailscale IPv4 from `tailscale status --json`
    cfg_wild = BridgeConfig(host="0.0.0.0", port=8765, public_url="")
    monkeypatch.setattr(pairing.shutil, "which", lambda name: "/usr/bin/tailscale" if name == "tailscale" else None)
    monkeypatch.setattr(
        pairing.subprocess,
        "run",
        lambda cmd, **kwargs: SimpleNamespace(
            returncode=0,
            stdout=json.dumps(
                {
                    "BackendState": "Running",
                    "Self": {
                        "DNSName": "workstation.example.ts.net.",
                        "TailscaleIPs": ["100.64.12.34", "fd7a:115c:a1e0::1"],
                    },
                }
            ),
            stderr="",
        ),
    )
    assert resolve_bridge_url(cfg_wild) == "http://100.64.12.34:8765"

    # 5. Falls back to MagicDNS when TailscaleIPs has no IPv4
    monkeypatch.setattr(
        pairing.subprocess,
        "run",
        lambda cmd, **kwargs: SimpleNamespace(
            returncode=0,
            stdout=json.dumps(
                {
                    "BackendState": "Running",
                    "Self": {
                        "DNSName": "workstation.example.ts.net.",
                        "TailscaleIPs": ["fd7a:115c:a1e0::1"],
                    },
                }
            ),
            stderr="",
        ),
    )
    assert resolve_bridge_url(cfg_wild) == "http://workstation.example.ts.net:8765"

    # 6. Falls back to socket.gethostname() when Tailscale is Stopped or unavailable
    monkeypatch.setattr(
        pairing.subprocess,
        "run",
        lambda cmd, **kwargs: SimpleNamespace(
            returncode=0,
            stdout=json.dumps({"BackendState": "Stopped", "Self": {"TailscaleIPs": ["100.64.12.34"]}}),
            stderr="",
        ),
    )
    monkeypatch.setattr(socket, "gethostname", lambda: "my-local-box")
    assert resolve_bridge_url(cfg_wild) == "http://my-local-box:8765"

    monkeypatch.setattr(pairing.shutil, "which", lambda _name: None)
    assert resolve_bridge_url(cfg_wild) == "http://my-local-box:8765"


@pytest.mark.asyncio
async def test_job_manager_local_alias_resolution_dispatch_and_host_scoped_briefing(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    hermes_stub = tmp_path / "hermes"
    trace_file = tmp_path / "local_dispatch.trace"
    hermes_stub.write_text(
        "#!/usr/bin/env python3\n"
        "import json, sys\n"
        "prompt = sys.stdin.read()\n"
        f'with open({str(trace_file)!r}, "a", encoding="utf-8") as fh:\n'
        '    fh.write(json.dumps({"argv": sys.argv[1:], "prompt": prompt}) + "\\n")\n'
        'print(json.dumps({"type": "result", "text": "ok"}))\n'
    )
    hermes_stub.chmod(0o700)

    agy_stub = tmp_path / "agy"
    agy_stub.write_text("#!/usr/bin/env python3\nprint('ok')\n")
    agy_stub.chmod(0o700)

    cfg = BridgeConfig(
        hermes_bin=str(hermes_stub),
        agy_bin=str(agy_stub),
        enable_doer=False,
        enable_agy=True,
        local_agents=(
            LocalAgentSpec(
                name="alice-ops",
                kind="hermes",
                profile="alice-ops",
                aliases=("alice",),
                description="Alice specialist",
            ),
            LocalAgentSpec(
                name="carol-review",
                kind="hermes",
                profile="carol-review",
                aliases=("carol",),
                requires_approval=True,
            ),
            LocalAgentSpec(
                name="shipper-agy",
                kind="agy",
                aliases=("shipper",),
                agy_agent="pax-shipper",
                description="Local shipper",
            ),
            LocalAgentSpec(
                name="gateway-only-bot",
                kind="hermes",
                profile="gateway-only-bot",
                gateway_only=True,
            ),
        ),
    )
    registry = build_default_registry(cfg)
    assert isinstance(registry["shipper-agy"], AgyCliAdapter)
    assert registry["shipper-agy"]._agent == "pax-shipper"

    updates: list[dict] = []

    async def on_update(payload: dict) -> None:
        updates.append(payload)

    jobs = JobManager(registry, on_update)

    # Alias and canonical resolution (local only; remote_hermes / remote_agy no longer exist)
    assert jobs.resolve_agent("alice").info.name == "alice-ops"
    assert jobs.resolve_agent("ALICE").info.name == "alice-ops"
    assert jobs.resolve_agent("carol").info.name == "carol-review"
    assert jobs.resolve_agent("shipper").info.name == "shipper-agy"
    with pytest.raises(KeyError):
        jobs.resolve_agent("remote_hermes")
    with pytest.raises(KeyError):
        jobs.resolve_agent("remote_agy")

    # Dispatching to 'alice' runs local `hermes -p alice-ops`
    rec = jobs.dispatch("alice", "Check the latest manuscript")
    assert rec.agent == "alice-ops"
    assert rec._task is not None
    await rec._task
    assert rec.status == "completed"

    # Dispatching to gateway_only raises clearly
    with pytest.raises(RuntimeError, match="gateway_only"):
        jobs.dispatch("gateway-only-bot", "hello")

    traces = [json.loads(line) for line in trace_file.read_text(encoding="utf-8").splitlines() if line.strip()]
    assert "-p" in traces[0]["argv"]
    assert "alice-ops" in traces[0]["argv"]

    # MCP initialize scopes instructions to this bridge's identity and local agents
    skills = SkillRegistry([])
    mcp_proxy = McpProxyManager.from_file(None, tmp_path)
    memory = Memory(tmp_path / "mem")
    monkeypatch.setattr(server, "_load_fleet_instructions", lambda: "Base local context")
    try:
        init_resp = await server._handle_rpc_request(
            1,
            "initialize",
            {},
            jobs,
            skills,
            mcp_proxy,
            "sess-1",
            memory,
            "default",
            True,
            {},
            bridge_id="brg_workstation01",
            bridge_name="Workstation Alpha",
        )
        result = init_resp["result"]
        assert result["serverInfo"]["bridge_id"] == "brg_workstation01"
        assert result["serverInfo"]["bridge_name"] == "Workstation Alpha"
        assert "alice-ops" in result["serverInfo"]["agents"]
        assert "gateway-only-bot" not in result["serverInfo"]["agents"]

        instructions = result["instructions"]
        assert "Bridge: Workstation Alpha (brg_workstation01)" in instructions
        assert "alice-ops" in instructions
        assert "no SSH relays" in instructions
        assert "Base local context" in instructions
    finally:
        memory.db.close()
