from __future__ import annotations

import asyncio
import json
import stat
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient

import fleet_bridge.server as server_mod
from fleet_bridge.adapters import AgentAdapter, AgentInfo
from fleet_bridge.config import BridgeConfig, LocalAgentSpec
from fleet_bridge.jobs import JobManager
from fleet_bridge.runtime_config import (
    CONFIG_SCHEMA,
    TIER_0_KEYS,
    ConfigValidationError,
    RuntimeConfigStore,
)
from fleet_bridge.server import _handle_rpc_request, create_app


def _make_config(tmp_path: Path, **overrides: Any) -> BridgeConfig:
    defaults: dict[str, Any] = {
        "host": "127.0.0.1",
        "port": 8765,
        "bearer_token": "super-secret-bearer-token",
        "allow_legacy_bearer": True,
        "gemini_api_key": "AIza-super-secret-key",
        "data_dir": tmp_path / "data",
        "workdir": str(tmp_path),
        "agy_timeout_sec": 240,
        "hermes_run_budget_sec": 240,
        "agy_effort": "low",
        "agy_skip_permissions": False,
        "enable_doer": True,
        "enable_agy": True,
        "local_agents": (
            LocalAgentSpec(
                name="alice-ops",
                kind="hermes",
                profile="alice-ops",
                aliases=("alice",),
                description="Ops specialist",
                timeout_sec=300,
            ),
        ),
    }
    defaults.update(overrides)
    return BridgeConfig(**defaults)


def _auth_headers(token: str = "super-secret-bearer-token") -> dict[str, str]:
    return {"Authorization": f"Bearer {token}"}


class _SlowAdapter(AgentAdapter):
    def __init__(self, name: str, started: asyncio.Event, release: asyncio.Event) -> None:
        self._info = AgentInfo(name=name, kind="mock", available=True, description="slow mock")
        self._started = started
        self._release = release
        self._session_lock = asyncio.Lock()

    @property
    def info(self) -> AgentInfo:
        return self._info

    @property
    def is_busy(self) -> bool:
        return self._session_lock.locked()

    async def run(self, prompt: str, **kwargs: Any) -> str:
        async with self._session_lock:
            self._started.set()
            await self._release.wait()
            return f"done:{prompt}"


class TestRuntimeConfigStoreValidation:
    def test_tier0_keys_never_exposed_and_always_rejected(self, tmp_path: Path) -> None:
        cfg = _make_config(tmp_path)
        store = RuntimeConfigStore(cfg, tmp_path / "data")

        snap = store.snapshot()
        for secret_key in TIER_0_KEYS:
            assert secret_key not in snap["effective"]
            assert secret_key not in snap["defaults"]
            assert secret_key not in snap["schema"]

        serialized = json.dumps(snap)
        assert "super-secret-bearer-token" not in serialized
        assert "AIza-super-secret-key" not in serialized

        for secret_key in ("bearer_token", "gemini_api_key", "agy_bin", "host", "port"):
            with pytest.raises(ConfigValidationError, match="Tier-0"):
                store.get_effective([secret_key])
            with pytest.raises(ConfigValidationError, match="Tier-0"):
                store.apply_updates({secret_key: "hacked"}, confirmed=True)
            with pytest.raises(ConfigValidationError, match="Tier-0"):
                store.reset([secret_key])

    def test_bounds_and_type_validation(self, tmp_path: Path) -> None:
        cfg = _make_config(tmp_path)
        store = RuntimeConfigStore(cfg, tmp_path / "data")

        # Out of bounds
        with pytest.raises(ConfigValidationError):
            store.apply_updates({"agy_timeout_sec": 30})
        with pytest.raises(ConfigValidationError):
            store.apply_updates({"agy_timeout_sec": 99999})
        with pytest.raises(ConfigValidationError):
            store.apply_updates({"hermes_run_budget_sec": 10})
        with pytest.raises(ConfigValidationError):
            store.apply_updates({"heartbeat_interval_sec": 2})
        with pytest.raises(ConfigValidationError):
            store.apply_updates({"max_job_history": 5})
        with pytest.raises(ConfigValidationError):
            store.apply_updates({"room_idle_ttl_sec": 15.0})
        with pytest.raises(ConfigValidationError):
            store.apply_updates({"memory_chars": 100})

        # Bool rejected for int/float
        with pytest.raises(ConfigValidationError):
            store.apply_updates({"agy_timeout_sec": True})
        with pytest.raises(ConfigValidationError):
            store.apply_updates({"room_disconnect_grace_sec": False})

        # Invalid enum
        with pytest.raises(ConfigValidationError):
            store.apply_updates({"agy_effort": "extreme"})

        # Deprecated SSH relay keys are rejected
        with pytest.raises(ConfigValidationError):
            store.apply_updates({"remote_ssh_host": "workstation"}, confirmed=True)
        with pytest.raises(ConfigValidationError):
            store.apply_updates({"remote_agy_skip_permissions": True}, confirmed=True)

        # Control chars rejected in voice_preview_text
        with pytest.raises(ConfigValidationError):
            store.apply_updates({"voice_preview_text": "hello\nworld"})

        # Unknown key rejected
        with pytest.raises(ConfigValidationError):
            store.apply_updates({"nonexistent_setting": 123})

    def test_tier2_confirmation_gate(self, tmp_path: Path) -> None:
        cfg = _make_config(tmp_path)
        store = RuntimeConfigStore(cfg, tmp_path / "data")

        unconfirmed = store.apply_updates({"agy_skip_permissions": True}, confirmed=False)
        assert unconfirmed["applied"] is False
        assert unconfirmed["confirmation_required"] is True
        assert unconfirmed["tier2_keys"] == ["agy_skip_permissions"]
        assert store.effective_config.agy_skip_permissions is False

        confirmed = store.apply_updates({"agy_skip_permissions": True}, confirmed=True)
        assert confirmed["applied"] is True
        assert confirmed["apply_mode"] == "hot_apply"
        assert confirmed["changes"]["agy_skip_permissions"] == {"old": False, "new": True}
        assert store.effective_config.agy_skip_permissions is True

    def test_atomic_persistence_and_tampered_file_sanitization(self, tmp_path: Path) -> None:
        data_dir = tmp_path / "data"
        cfg = _make_config(tmp_path)
        store = RuntimeConfigStore(cfg, data_dir)

        res = store.apply_updates({"agy_timeout_sec": 1800, "agy_effort": "high"})
        assert res["applied"] is True
        assert store.path.is_file()
        mode = stat.S_IMODE(store.path.stat().st_mode)
        assert mode == 0o600

        # Reload into a fresh store
        reloaded = RuntimeConfigStore(cfg, data_dir)
        assert reloaded.effective_config.agy_timeout_sec == 1800
        assert reloaded.effective_config.agy_effort == "high"
        assert reloaded.get_overrides() == {"agy_timeout_sec": 1800, "agy_effort": "high"}

        # Tamper file with Tier-0 and out-of-bounds values; loader must safely ignore them
        tampered = json.loads(store.path.read_text(encoding="utf-8"))
        tampered["overrides"]["bearer_token"] = "hijacked"
        tampered["overrides"]["agy_timeout_sec"] = 999999
        store.path.write_text(json.dumps(tampered), encoding="utf-8")

        reloaded2 = RuntimeConfigStore(cfg, data_dir)
        assert reloaded2.effective_config.bearer_token == "super-secret-bearer-token"
        assert reloaded2.effective_config.agy_timeout_sec == 240
        assert reloaded2.effective_config.agy_effort == "high"

    def test_legacy_ssh_runtime_config_file_loads_cleanly_without_crash(
        self,
        tmp_path: Path,
        caplog: pytest.LogCaptureFixture,
    ) -> None:
        import logging

        data_dir = tmp_path / "data"
        data_dir.mkdir(parents=True, exist_ok=True)
        (data_dir / "runtime_config.json").write_text(
            json.dumps(
                {
                    "version": 1,
                    "overrides": {
                        "agy_timeout_sec": 900,
                        "remote_ssh_host": "legacy-box",
                        "remote_agy_skip_permissions": True,
                    },
                    "remote_agent_overrides": {"alice-ops": {"ssh_host": "legacy-box"}},
                    "added_remote_agents": {
                        "stale-ssh": {"name": "stale-ssh", "ssh_host": "legacy-box"}
                    },
                }
            ),
            encoding="utf-8",
        )
        cfg = _make_config(tmp_path)
        with caplog.at_level(logging.WARNING):
            store = RuntimeConfigStore(cfg, data_dir)

        assert store.effective_config.agy_timeout_sec == 900
        assert "remote_ssh_host" not in store.get_overrides()
        assert "remote_agy_skip_permissions" not in store.get_overrides()
        assert all(a["name"] != "stale-ssh" for a in store.list_local_agents())
        assert any("deprecated" in rec.message.lower() for rec in caplog.records)


class TestRestAndHotApplyIntegration:
    def test_rest_config_lifecycle_hot_apply_persistence_and_audit(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        audit_file = tmp_path / "logs" / "events.jsonl"
        monkeypatch.setattr(server_mod, "AUDIT_LOG_PATH", audit_file)

        cfg = _make_config(tmp_path)
        app = create_app(cfg)
        client = TestClient(app)

        # Unauthenticated request must fail
        unauth = client.get("/api/v1/config")
        assert unauth.status_code == 401

        # GET effective config
        resp = client.get("/api/v1/config", headers=_auth_headers())
        assert resp.status_code == 200
        body = resp.json()
        assert body["effective"]["agy_timeout_sec"] == 240
        assert body["overrides"] == {}
        assert set(body["schema"].keys()) == set(CONFIG_SCHEMA.keys())

        # Tier-0 key query returns 422
        bad_get = client.get("/api/v1/config?keys=bearer_token", headers=_auth_headers())
        assert bad_get.status_code == 422

        # Initialize a live pool before patching config so we can verify hot-apply on existing pools
        jobs, _, _ = app.state.get_manager("sess1", False)
        rooms = app.state.get_room_manager("sess1", False)
        assert jobs._adapters["agy"]._timeout_sec == 240
        assert jobs._adapters["agy"]._effort == "low"

        # PATCH Tier 1 settings
        patch_resp = client.patch(
            "/api/v1/config",
            headers=_auth_headers(),
            json={
                "updates": {
                    "agy_timeout_sec": 1800,
                    "agy_effort": "high",
                    "max_job_history": 80,
                    "room_disconnect_grace_sec": 45.0,
                    "room_idle_ttl_sec": 600.0,
                    "memory_chars": 4096,
                    "voice_preview_model": "gemini-2.5-pro-preview-tts",
                    "voice_preview_text": "Hello from Pax.",
                }
            },
        )
        assert patch_resp.status_code == 200
        pdata = patch_resp.json()
        assert pdata["applied"] is True
        assert pdata["apply_mode"] == "hot_apply"
        assert pdata["changes"]["agy_timeout_sec"] == {"old": 240, "new": 1800}

        # Verify live subsystems immediately picked up new values
        assert app.state.config.agy_timeout_sec == 1800
        assert jobs._adapters["agy"]._timeout_sec == 1800
        assert jobs._adapters["agy"]._effort == "high"
        assert jobs._max_history == 80
        assert rooms._disconnect_grace_sec == 45.0
        assert rooms._idle_ttl_sec == 600.0
        assert app.state.memory.budget == 4096
        assert app.state.voice_previews.model == "gemini-2.5-pro-preview-tts"
        assert app.state.voice_previews.default_text == "Hello from Pax."

        # Tier 2 without confirmed=true returns confirmation_required
        t2_resp = client.patch(
            "/api/v1/config",
            headers=_auth_headers(),
            json={"updates": {"agy_skip_permissions": True}, "confirmed": False},
        )
        assert t2_resp.status_code == 200
        assert t2_resp.json()["confirmation_required"] is True
        assert jobs._adapters["agy"]._skip_permissions is False

        # Tier 2 with confirmed=true applies
        t2_ok = client.patch(
            "/api/v1/config",
            headers=_auth_headers(),
            json={"updates": {"agy_skip_permissions": True}, "confirmed": True},
        )
        assert t2_ok.status_code == 200
        assert t2_ok.json()["applied"] is True
        assert jobs._adapters["agy"]._skip_permissions is True

        # Persistence across fresh app startup
        app2 = create_app(cfg)
        assert app2.state.config.agy_timeout_sec == 1800
        assert app2.state.config.agy_effort == "high"
        assert app2.state.config.agy_skip_permissions is True

        # Reset single key via REST
        reset_one = client.post(
            "/api/v1/config/reset",
            headers=_auth_headers(),
            json={"keys": ["agy_timeout_sec"]},
        )
        assert reset_one.status_code == 200
        assert reset_one.json()["reset_keys"] == ["agy_timeout_sec"]
        assert jobs._adapters["agy"]._timeout_sec == 240
        assert jobs._adapters["agy"]._effort == "high"

        # Reset all overrides
        reset_all = client.post("/api/v1/config/reset", headers=_auth_headers())
        assert reset_all.status_code == 200
        assert jobs._adapters["agy"]._effort == "low"
        assert jobs._adapters["agy"]._skip_permissions is False

        # Verify audit log recorded mutations without leaking secrets
        lines = [json.loads(line) for line in audit_file.read_text(encoding="utf-8").splitlines() if line.strip()]
        config_events = [ev for ev in lines if ev.get("event") == "config_change"]
        assert len(config_events) >= 4
        assert config_events[0]["caller"] == "rest"
        assert config_events[0]["action"] == "update"
        assert config_events[0]["changes"]["agy_timeout_sec"] == {"old": 240, "new": 1800}
        raw_audit = audit_file.read_text(encoding="utf-8")
        assert "super-secret-bearer-token" not in raw_audit
        assert "AIza-super-secret-key" not in raw_audit

    def test_hot_apply_preserves_in_flight_jobs_and_session_lock(self, tmp_path: Path) -> None:
        async def _scenario() -> None:
            started = asyncio.Event()
            release = asyncio.Event()
            notifications: list[dict[str, Any]] = []

            async def on_update(msg: dict[str, Any]) -> None:
                notifications.append(msg)

            slow1 = _SlowAdapter("hermes", started, release)
            jm = JobManager({"hermes": slow1}, on_update, max_history=20)

            record = jm.dispatch("hermes", "long build")
            await asyncio.wait_for(started.wait(), timeout=2.0)
            assert jm.active_job_count() == 1
            assert jm._adapters["hermes"].is_busy is True

            # Hot-swap adapters while job is in flight
            slow2 = _SlowAdapter("hermes", asyncio.Event(), asyncio.Event())
            jm.refresh_adapters({"hermes": slow2})

            # Running job is undisturbed and new adapter inherits busy lock state
            assert jm.active_job_count() == 1
            assert jm._adapters["hermes"] is slow2
            assert jm._adapters["hermes"].is_busy is True

            # Release in-flight job and verify clean completion
            release.set()
            assert record._task is not None
            await asyncio.wait_for(record._task, timeout=2.0)
            assert record.status == "completed"
            assert record.raw_output == "done:long build"
            assert jm._adapters["hermes"].is_busy is False

        asyncio.run(_scenario())


class TestMcpConfigToolsAndFleetAgents:
    def test_mcp_tools_update_reset_and_manage_fleet_agents(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        audit_file = tmp_path / "logs" / "events.jsonl"
        monkeypatch.setattr(server_mod, "AUDIT_LOG_PATH", audit_file)

        cfg = _make_config(tmp_path)
        app = create_app(cfg)
        jobs, origins, epoch = app.state.get_manager("sess-mcp", False)
        rooms = app.state.get_room_manager("sess-mcp", False)

        async def call_tool(name: str, arguments: dict[str, Any]) -> tuple[dict[str, Any], bool]:
            resp = await _handle_rpc_request(
                1,
                "tools/call",
                {"name": name, "arguments": arguments},
                jobs,
                app.state.skills,
                app.state.mcp_proxy,
                "sess-mcp",
                app.state.memory,
                cfg.context_namespace,
                False,
                origins,
                epoch,
                rooms=rooms,
                agy_bin=cfg.agy_bin,
                browser_hub=app.state.browser_hub,
                config_store=app.state.runtime_config,
                on_config_change=app.state.apply_live_config,
                caller="device:dev-123",
            )
            result = resp["result"]
            return json.loads(result["content"][0]["text"]), bool(result["isError"])

        async def _scenario() -> None:
            # 1. tools/list exposes all 4 new tools
            list_resp = await _handle_rpc_request(
                0,
                "tools/list",
                {},
                jobs,
                app.state.skills,
                app.state.mcp_proxy,
                "sess-mcp",
                app.state.memory,
                cfg.context_namespace,
                False,
                origins,
                epoch,
                rooms=rooms,
                config_store=app.state.runtime_config,
            )
            tools_by_name = {t["name"]: t for t in list_resp["result"]["tools"]}
            assert {
                "get_bridge_config",
                "update_bridge_config",
                "reset_bridge_config",
                "manage_fleet_agents",
            }.issubset(tools_by_name.keys())

            # Verify update_bridge_config.updates declares explicit properties for Gemini Live
            update_props = tools_by_name["update_bridge_config"]["inputSchema"]["properties"][
                "updates"
            ]["properties"]
            assert set(update_props.keys()) == set(CONFIG_SCHEMA.keys())
            assert update_props["agy_timeout_sec"]["type"] == "integer"
            assert update_props["agy_timeout_sec"]["minimum"] == 60
            assert update_props["agy_timeout_sec"]["maximum"] == 7200
            assert update_props["agy_effort"]["enum"] == ["low", "medium", "high"]
            assert update_props["enable_agy"]["type"] == "boolean"
            assert "confirmed=true" in update_props["agy_skip_permissions"]["description"]

            # Verify manage_fleet_agents.updates declares explicit local properties (no ssh_host)
            agent_update_props = tools_by_name["manage_fleet_agents"]["inputSchema"]["properties"][
                "updates"
            ]["properties"]
            assert {
                "timeout_sec",
                "description",
                "aliases",
                "requires_approval",
                "kind",
                "profile",
                "enabled",
            }.issubset(agent_update_props.keys())
            assert "ssh_host" not in agent_update_props
            assert agent_update_props["aliases"]["type"] == "array"
            assert agent_update_props["aliases"]["items"] == {"type": "string"}

            # 2. get_bridge_config returns effective settings & rejects Tier-0
            data, is_err = await call_tool("get_bridge_config", {"keys": ["agy_timeout_sec"]})
            assert not is_err
            assert data["effective"]["agy_timeout_sec"] == 240
            assert data["defaults"]["agy_timeout_sec"] == 240
            assert data["overrides"] == {}

            for secret_key in ("bearer_token", "gemini_api_key", "agy_bin"):
                err_data, is_err = await call_tool("get_bridge_config", {"keys": [secret_key]})
                assert is_err
                assert "Tier-0" in err_data["error"]

                upd_err, is_err = await call_tool(
                    "update_bridge_config",
                    {"updates": {secret_key: "tampered"}, "confirmed": True},
                )
                assert is_err
                assert "Tier-0" in upd_err["error"]

            # 3. update_bridge_config hot-applies Tier 1 & get_bridge_config surfaces overrides vs defaults
            upd, is_err = await call_tool(
                "update_bridge_config",
                {"updates": {"agy_timeout_sec": 1800}},
            )
            assert not is_err
            assert upd["applied"] is True
            assert upd["apply_mode"] == "hot_apply"
            assert jobs._adapters["agy"]._timeout_sec == 1800

            timeouts_after, is_err = await call_tool(
                "get_bridge_config",
                {"keys": ["agy_timeout_sec", "hermes_run_budget_sec"]},
            )
            assert not is_err
            assert timeouts_after["effective"]["agy_timeout_sec"] == 1800
            assert timeouts_after["defaults"]["agy_timeout_sec"] == 240
            assert timeouts_after["overrides"] == {"agy_timeout_sec": 1800}
            assert timeouts_after["effective"]["hermes_run_budget_sec"] == 240
            assert "hermes_run_budget_sec" not in timeouts_after["overrides"]
            assert "super-secret-bearer-token" not in json.dumps(timeouts_after)
            assert "AIza-super-secret-key" not in json.dumps(timeouts_after)

            # 3b. Tier-2 setting via MCP requires confirmed=true, then hot-applies and persists across restart
            t2_unconf, is_err = await call_tool(
                "update_bridge_config",
                {"updates": {"agy_skip_permissions": True}},
            )
            assert not is_err
            assert t2_unconf["applied"] is False
            assert t2_unconf["confirmation_required"] is True
            assert t2_unconf["tier2_keys"] == ["agy_skip_permissions"]
            assert jobs._adapters["agy"]._skip_permissions is False

            t2_conf, is_err = await call_tool(
                "update_bridge_config",
                {"updates": {"agy_skip_permissions": True}, "confirmed": True},
            )
            assert not is_err
            assert t2_conf["applied"] is True
            assert jobs._adapters["agy"]._skip_permissions is True

            # Verify MCP-applied overrides persist across a fresh app reload
            reloaded_app = create_app(cfg)
            assert reloaded_app.state.config.agy_timeout_sec == 1800
            assert reloaded_app.state.config.agy_skip_permissions is True

            # 4. manage_fleet_agents: list, update timeout (Tier 1), disable/enable, add/remove (Tier 2)
            listed, is_err = await call_tool("manage_fleet_agents", {"action": "list"})
            assert not is_err
            assert len(listed["local_agents"]) == 1
            assert listed["local_agents"][0]["name"] == "alice-ops"
            assert "ssh_host" not in listed["local_agents"][0]

            upd_agent, is_err = await call_tool(
                "manage_fleet_agents",
                {
                    "action": "update",
                    "name": "alice-ops",
                    "updates": {"timeout_sec": 900, "requires_approval": True},
                },
            )
            assert not is_err
            assert upd_agent["applied"] is True
            assert jobs._adapters["alice-ops"]._timeout_sec == 900
            assert jobs._adapters["alice-ops"].info.requires_approval is True

            # Deprecated ssh_host update is cleanly rejected
            ssh_err, is_err = await call_tool(
                "manage_fleet_agents",
                {"action": "update", "name": "alice-ops", "updates": {"ssh_host": "box2"}},
            )
            assert is_err
            assert "ssh_host" in ssh_err["error"]

            # Disable removes agent from live registry; enable restores it
            dis, is_err = await call_tool("manage_fleet_agents", {"action": "disable", "name": "alice-ops"})
            assert not is_err and dis["applied"] is True
            assert "alice-ops" not in jobs._adapters

            ena, is_err = await call_tool("manage_fleet_agents", {"action": "enable", "name": "alice-ops"})
            assert not is_err and ena["applied"] is True
            assert "alice-ops" in jobs._adapters

            # Adding new local agent rejects binary path overrides and ssh_host, and requires confirmation
            bad_add, is_err = await call_tool(
                "manage_fleet_agents",
                {
                    "action": "add",
                    "name": "bob-ops",
                    "updates": {"hermes_bin": "/tmp/evil"},
                    "confirmed": True,
                },
            )
            assert is_err
            assert "hermes_bin" in bad_add["error"]

            ssh_add, is_err = await call_tool(
                "manage_fleet_agents",
                {
                    "action": "add",
                    "name": "bob-ops",
                    "updates": {"ssh_host": "workstation"},
                    "confirmed": True,
                },
            )
            assert is_err
            assert "ssh_host" in ssh_add["error"]

            unconf_add, is_err = await call_tool(
                "manage_fleet_agents",
                {
                    "action": "add",
                    "name": "bob-ops",
                    "updates": {"description": "Bob local agent"},
                },
            )
            assert not is_err
            assert unconf_add["confirmation_required"] is True
            assert "bob-ops" not in jobs._adapters

            conf_add, is_err = await call_tool(
                "manage_fleet_agents",
                {
                    "action": "add",
                    "name": "bob-ops",
                    "updates": {"description": "Bob local agent"},
                    "confirmed": True,
                },
            )
            assert not is_err and conf_add["applied"] is True
            assert "bob-ops" in jobs._adapters
            assert jobs._adapters["bob-ops"].info.kind == "hermes"

            # Remove requires confirmation
            unconf_rm, is_err = await call_tool(
                "manage_fleet_agents",
                {"action": "remove", "name": "bob-ops"},
            )
            assert not is_err and unconf_rm["confirmation_required"] is True

            conf_rm, is_err = await call_tool(
                "manage_fleet_agents",
                {"action": "remove", "name": "bob-ops", "confirmed": True},
            )
            assert not is_err and conf_rm["applied"] is True
            assert "bob-ops" not in jobs._adapters

            # 5. reset_bridge_config reverts all overrides
            rst, is_err = await call_tool("reset_bridge_config", {})
            assert not is_err and rst["applied"] is True
            assert jobs._adapters["agy"]._timeout_sec == 240
            assert jobs._adapters["alice-ops"]._timeout_sec == 300

        asyncio.run(_scenario())

        # Audit log captured caller device ID
        events = [
            json.loads(line)
            for line in audit_file.read_text(encoding="utf-8").splitlines()
            if line.strip()
        ]
        cfg_events = [e for e in events if e.get("event") == "config_change"]
        assert len(cfg_events) >= 7
        assert all(e.get("caller") == "device:dev-123" for e in cfg_events)

    def test_fleet_context_example_documents_config_tools_and_guardrails(self) -> None:
        example_path = Path(__file__).resolve().parents[1] / "fleet_context.example.md"
        text = example_path.read_text(encoding="utf-8")

        # Documents all three conversational runtime config tools and concrete examples
        assert "get_bridge_config" in text
        assert "update_bridge_config" in text
        assert "reset_bridge_config" in text
        assert 'update_bridge_config(updates={"agy_timeout_sec": 1800})' in text
        assert "overridden from startup defaults" in text.lower() or "overridden" in text.lower()
        assert 'bridge="workstation"' in text

        # Explicit guardrails: Tier-2 confirmation, Tier-0 secrets/bootstrap paths, no unprompted self-edits
        assert "Tier-2" in text
        assert "confirmed=true" in text
        assert "confirmation_required: true" in text
        assert "Tier-0" in text
        assert "bearer_token" in text
        assert "gemini_api_key" in text
        assert "agy_bin" in text
        assert "unprompted" in text.lower()
        assert "remote_ssh_host" not in text
        assert "remote_hermes" not in text
        assert "agy_workstation" not in text
