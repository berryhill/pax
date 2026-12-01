from __future__ import annotations

import datetime as real_datetime
import json
import shutil
from pathlib import Path

import pytest

from fleet_bridge import adapters, server
from fleet_bridge.adapters import (
    RemoteHermesAdapter,
    build_default_registry,
    parse_hermes_profile_list,
)
from fleet_bridge.config import (
    BridgeConfig,
    RemoteAgentSpec,
    load_remote_agents_file,
    parse_remote_profiles_env,
)
from fleet_bridge.jobs import JobManager
from fleet_bridge.mcp_proxy import McpProxyManager
from fleet_bridge.memory import Memory
from fleet_bridge.skills import SkillRegistry


def test_remote_hermes_adapter_cmd_construction_and_validation(monkeypatch):
    monkeypatch.setattr(shutil, "which", lambda name: "/usr/bin/ssh" if name == "ssh" else None)

    class FakeDate(real_datetime.date):
        @classmethod
        def today(cls):
            return real_datetime.date(2026, 11, 30)

    class FakeDatetimeModule:
        date = FakeDate

    monkeypatch.setattr(adapters, "datetime", FakeDatetimeModule)

    adapter = RemoteHermesAdapter(
        name="alice-ops",
        ssh_host="operator@workstation.ts.net",
        remote_hermes_bin="~/.local/bin/hermes",
        profile="alice-ops",
        aliases=("alice",),
        workdir="~/code/voicerr",
        session_prefix="voice-alice",
        rotate_daily=True,
    )
    assert adapter.info.available is True
    assert adapter.info.profile == "alice-ops"
    assert adapter.info.aliases == ("alice",)

    cmd = adapter.build_remote_cmd(skills=["fleet-triage", "../bad;rm -rf /"])
    assert "~/.local/bin/hermes -p alice-ops chat -Q --query-file - --format stream-json" in cmd
    assert '--in "$HOME"/code/voicerr' in cmd
    assert "--continue voice-alice-2026-11-30 --create-if-missing" in cmd
    assert "-s fleet-triage" in cmd
    assert "bad" not in cmd

    # Default profile (no -p) and oneshot (--source tool)
    gateway = RemoteHermesAdapter(
        name="gateway",
        ssh_host="operator@workstation.ts.net",
        remote_hermes_bin="~/.local/bin/hermes",
    )
    gateway_cmd = gateway.build_remote_cmd()
    assert " -p " not in gateway_cmd
    assert "--source tool" in gateway_cmd
    assert "--format stream-json" in gateway_cmd

    # Strict validation rejects unsafe profile / name / alias / session values
    for bad in ("alice; id", "$(whoami)", "-bad", "a/b", "alice ops", ""):
        if bad != "":
            with pytest.raises(ValueError):
                RemoteHermesAdapter(
                    name="alice",
                    ssh_host="host",
                    profile=bad,
                )
        with pytest.raises(ValueError):
            RemoteHermesAdapter(
                name=bad,
                ssh_host="host",
            )


@pytest.mark.asyncio
async def test_remote_hermes_adapter_direct_ssh_execution_and_stream_progress(tmp_path, monkeypatch):
    ssh_stub = tmp_path / "ssh"
    trace_file = tmp_path / "ssh.trace"
    ssh_stub.write_text(
        "#!/usr/bin/env python3\n"
        "import json, sys\n"
        "prompt = sys.stdin.read()\n"
        f'with open({str(trace_file)!r}, "a", encoding="utf-8") as fh:\n'
        '    fh.write(json.dumps({"argv": sys.argv[1:], "prompt": prompt}) + "\\n")\n'
        'print(json.dumps({"type": "tool_use", "name": "read_file"}))\n'
        'print(json.dumps({"type": "result", "text": "Direct reply from Alice"}))\n'
    )
    ssh_stub.chmod(0o700)
    monkeypatch.setattr(shutil, "which", lambda name: str(ssh_stub) if name == "ssh" else None)

    adapter = RemoteHermesAdapter(
        name="alice-ops",
        ssh_host="operator@workstation.ts.net",
        profile="alice-ops",
        aliases=("alice",),
    )

    progress_steps: list[str] = []
    output = await adapter.run(
        "Summarize the latest brief",
        on_progress=progress_steps.append,
        skills=["deep-research"],
    )
    assert output == "Direct reply from Alice"
    assert "connecting to alice-ops" in progress_steps
    assert "reading files" in progress_steps

    trace = json.loads(trace_file.read_text(encoding="utf-8").strip())
    argv = trace["argv"]
    assert "operator@workstation.ts.net" in argv
    remote_cmd = argv[-1]
    assert "-p alice-ops" in remote_cmd
    assert "-s deep-research" in remote_cmd
    assert "Summarize the latest brief" in trace["prompt"]


@pytest.mark.asyncio
async def test_remote_hermes_adapter_plain_text_fallback_and_gateway_only(tmp_path, monkeypatch):
    ssh_stub = tmp_path / "ssh"
    ssh_stub.write_text("#!/usr/bin/env python3\nprint('Plain text remote response')\n")
    ssh_stub.chmod(0o700)
    monkeypatch.setattr(shutil, "which", lambda name: str(ssh_stub) if name == "ssh" else None)

    adapter = RemoteHermesAdapter(
        name="bob-research",
        ssh_host="operator@workstation.ts.net",
        profile="bob-research",
    )
    assert await adapter.run("hello") == "Plain text remote response"

    gw_only = RemoteHermesAdapter(
        name="board-bot",
        ssh_host="operator@workstation.ts.net",
        profile="board-bot",
        gateway_only=True,
    )
    assert gw_only.info.gateway_only is True
    assert gw_only.info.available is False
    with pytest.raises(RuntimeError, match="gateway_only"):
        await gw_only.run("hello")


def test_multi_agent_config_loading_and_env_parsing(tmp_path: Path, monkeypatch):
    agents_file = tmp_path / "fleet_agents.json"
    agents_file.write_text(
        json.dumps(
            {
                "agents": [
                    {
                        "name": "alice-ops",
                        "profile": "alice-ops",
                        "aliases": ["alice"],
                        "description": "Alice specialist",
                    },
                    {
                        "name": "carol-review",
                        "requires_approval": True,
                    },
                    {
                        "name": "disabled-agent",
                        "enabled": False,
                    },
                    {
                        "name": "alt-host-bot",
                        "profile": "alt-bot",
                        "ssh_host": "ops@other-host.ts.net",
                        "gateway_only": True,
                    },
                ]
            }
        ),
        encoding="utf-8",
    )

    loaded = load_remote_agents_file(
        agents_file,
        default_ssh_host="operator@workstation.ts.net",
        default_remote_bin="~/.local/bin/hermes",
    )
    by_name = {s.name: s for s in loaded}
    assert set(by_name) == {"alice-ops", "carol-review", "alt-host-bot"}
    assert by_name["alice-ops"].aliases == ("alice",)
    assert by_name["carol-review"].profile == "carol-review"
    assert by_name["carol-review"].aliases == ("carol",)
    assert by_name["carol-review"].requires_approval is True
    assert by_name["alt-host-bot"].ssh_host == "ops@other-host.ts.net"
    assert by_name["alt-host-bot"].gateway_only is True

    # Env parsing with unambiguous & ambiguous short aliases
    env_specs = parse_remote_profiles_env(
        "alice=alice-ops,bob-research,john-doe,john-smith,dave",
        default_ssh_host="operator@workstation.ts.net",
    )
    env_by_name = {s.name: s for s in env_specs}
    assert env_by_name["alice-ops"].aliases == ("alice",)
    assert env_by_name["bob-research"].aliases == ("bob",)
    # Ambiguous first token 'john' should not be auto-assigned
    assert "john" not in env_by_name["john-doe"].aliases
    assert "john" not in env_by_name["john-smith"].aliases
    assert env_by_name["dave"].aliases == ()

    # BridgeConfig.from_env merges file + env with file precedence
    monkeypatch.setenv("FLEET_REMOTE_SSH_HOST", "operator@workstation.ts.net")
    monkeypatch.setenv("FLEET_REMOTE_AGENT_NAME", "gateway")
    monkeypatch.setenv("FLEET_AGENTS_FILE", str(agents_file))
    monkeypatch.setenv("FLEET_REMOTE_PROFILES", "alice-ops,dave")
    cfg = BridgeConfig.from_env()
    cfg_by_name = {s.name: s for s in cfg.remote_agents}
    assert set(cfg_by_name) == {"alice-ops", "carol-review", "alt-host-bot", "dave"}
    assert cfg_by_name["alice-ops"].description == "Alice specialist"


def test_parse_hermes_profile_list():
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


@pytest.mark.asyncio
async def test_job_manager_alias_resolution_and_direct_dispatch(tmp_path: Path, monkeypatch):
    ssh_stub = tmp_path / "ssh"
    trace_file = tmp_path / "ssh_dispatch.trace"
    ssh_stub.write_text(
        "#!/usr/bin/env python3\n"
        "import json, sys\n"
        "prompt = sys.stdin.read()\n"
        f'with open({str(trace_file)!r}, "a", encoding="utf-8") as fh:\n'
        '    fh.write(json.dumps({"argv": sys.argv[1:], "prompt": prompt}) + "\\n")\n'
        'print(json.dumps({"type": "result", "text": "ok"}))\n'
    )
    ssh_stub.chmod(0o700)
    monkeypatch.setattr(shutil, "which", lambda name: str(ssh_stub) if name == "ssh" else None)

    cfg = BridgeConfig(
        remote_ssh_host="operator@workstation.ts.net",
        remote_agent_name="gateway",
        enable_doer=False,
        enable_agy=False,
        remote_agents=(
            RemoteAgentSpec(
                name="alice-ops",
                profile="alice-ops",
                aliases=("alice",),
                description="Alice specialist",
            ),
            RemoteAgentSpec(
                name="carol-review",
                profile="carol-review",
                aliases=("carol",),
                requires_approval=True,
            ),
            RemoteAgentSpec(
                name="gateway-only-bot",
                profile="gateway-only-bot",
                gateway_only=True,
            ),
        ),
    )
    registry = build_default_registry(cfg)
    updates: list[dict] = []

    async def on_update(payload: dict) -> None:
        updates.append(payload)

    jobs = JobManager(registry, on_update)

    # Alias and canonical resolution
    assert jobs.resolve_agent("alice").info.name == "alice-ops"
    assert jobs.resolve_agent("ALICE").info.name == "alice-ops"
    assert jobs.resolve_agent("alice-ops").info.name == "alice-ops"
    assert jobs.resolve_agent("carol").info.name == "carol-review"
    # Primary gateway agent remains directly callable and mapped to remote_hermes
    assert jobs.resolve_agent("gateway").info.name == "gateway"
    assert jobs.resolve_agent("remote_hermes").info.name == "gateway"

    # Dispatching to 'alice' executes directly against '-p alice-ops' (no gateway hop)
    rec = jobs.dispatch("alice", "Check the latest manuscript")
    assert rec.agent == "alice-ops"
    assert rec._task is not None
    await rec._task
    assert rec.status == "completed"

    # Dispatching to 'gateway' still works directly without -p
    rec_gateway = jobs.dispatch("gateway", "Check Kanban board")
    assert rec_gateway.agent == "gateway"
    assert rec_gateway._task is not None
    await rec_gateway._task
    assert rec_gateway.status == "completed"

    # Dispatching to gateway_only raises clearly
    with pytest.raises(RuntimeError, match="gateway_only"):
        jobs.dispatch("gateway-only-bot", "hello")

    traces = [json.loads(line) for line in trace_file.read_text(encoding="utf-8").splitlines() if line.strip()]
    alice_cmd = traces[0]["argv"][-1]
    gateway_cmd = traces[1]["argv"][-1]
    assert "-p alice-ops" in alice_cmd
    assert " -p " not in gateway_cmd

    # list_agents exposes metadata cleanly
    agents_list = {a["name"]: a for a in jobs.list_agents()}
    assert agents_list["alice-ops"]["aliases"] == ["alice"]
    assert agents_list["alice-ops"]["profile"] == "alice-ops"
    assert agents_list["carol-review"]["requires_approval"] is True
    assert agents_list["gateway-only-bot"]["gateway_only"] is True


@pytest.mark.asyncio
async def test_mcp_list_agents_and_tools_list_concise_roster(tmp_path: Path, monkeypatch):
    monkeypatch.setattr(shutil, "which", lambda name: "/usr/bin/ssh" if name == "ssh" else None)

    many_specs = tuple(
        RemoteAgentSpec(
            name=f"specialist-{i:02d}",
            profile=f"specialist-{i:02d}",
            aliases=(f"spec{i:02d}",),
        )
        for i in range(1, 15)
    ) + (
        RemoteAgentSpec(
            name="gw-locked",
            profile="gw-locked",
            gateway_only=True,
        ),
    )

    cfg = BridgeConfig(
        remote_ssh_host="operator@workstation.ts.net",
        remote_agent_name="gateway",
        enable_doer=False,
        enable_agy=False,
        remote_agents=many_specs,
    )
    registry = build_default_registry(cfg)

    async def noop(_payload: dict) -> None:
        return None

    jobs = JobManager(registry, noop)
    skills = SkillRegistry([])
    mcp_proxy = McpProxyManager.from_file(None, tmp_path)
    memory = Memory(tmp_path / "mem")

    try:
        tools_resp = await server._handle_rpc_request(
            1, "tools/list", {}, jobs, skills, mcp_proxy, "sess-1", memory, "default", True, {}
        )
        tools = {t["name"]: t for t in tools_resp["result"]["tools"]}
        dispatch_desc = tools["dispatch_task"]["description"]
        agent_param_desc = tools["dispatch_task"]["inputSchema"]["properties"]["agent"]["description"]

        assert "'gateway'" in dispatch_desc
        assert "'specialist-01'" in dispatch_desc
        assert "'gw-locked'" not in dispatch_desc
        assert "call list_agents to see all" in dispatch_desc
        assert "alias" in agent_param_desc.lower()

        list_resp = await server._handle_rpc_request(
            2,
            "tools/call",
            {"name": "list_agents", "arguments": {}},
            jobs,
            skills,
            mcp_proxy,
            "sess-1",
            memory,
            "default",
            True,
            {},
        )
        payload = json.loads(list_resp["result"]["content"][0]["text"])
        listed = {a["name"]: a for a in payload["agents"]}
        assert "gateway" in listed
        assert "specialist-14" in listed
        assert listed["specialist-01"]["aliases"] == ["spec01"]
        assert listed["gw-locked"]["gateway_only"] is True
    finally:
        memory.db.close()
