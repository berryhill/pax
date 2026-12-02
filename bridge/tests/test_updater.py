"""Unit tests for unified versioning, /health metadata, BridgeUpdater, REST/MCP endpoints, and CLI (#76)."""

from __future__ import annotations

import asyncio
import json
import subprocess
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient

import fleet_bridge.server as server_mod
from fleet_bridge import get_bridge_version
from fleet_bridge.cli import build_parser
from fleet_bridge.config import BridgeConfig
from fleet_bridge.runtime_config import RuntimeConfigStore
from fleet_bridge.server import create_app
from fleet_bridge.updater import (
    BridgeUpdater,
    CommandResult,
    UpdateValidationError,
    default_run_cmd,
    detect_install_mode,
    detect_supervisor,
    validate_update_target,
)


def _git(cwd: Path, *args: str) -> str:
    proc = subprocess.run(
        ["git", *args],
        cwd=str(cwd),
        capture_output=True,
        text=True,
        check=True,
    )
    return proc.stdout.strip()


def _init_temp_git_repos(tmp_path: Path) -> tuple[Path, Path, Path]:
    """Create a bare origin repo, an author working clone, and a local bridge clone."""
    origin = tmp_path / "origin.git"
    author = tmp_path / "author"
    local = tmp_path / "local"

    origin.mkdir()
    _git(origin, "init", "--bare", "-b", "main")

    author.mkdir()
    _git(author, "init", "-b", "main")
    _git(author, "config", "user.email", "test@example.com")
    _git(author, "config", "user.name", "Test Bot")
    _git(author, "remote", "add", "origin", str(origin))

    (author / "VERSION").write_text("0.4.0\n", encoding="utf-8")
    (author / "bridge").mkdir(parents=True)
    (author / "bridge" / "pyproject.toml").write_text(
        '[project]\nname = "pax-fleet-bridge"\nversion = "0.4.0"\n',
        encoding="utf-8",
    )
    ext_dir = author / "browser-extension" / "extension"
    ext_dir.mkdir(parents=True)
    (ext_dir / "manifest.json").write_text(
        json.dumps(
            {
                "manifest_version": 3,
                "name": "Pax Test",
                "version": "0.4.0",
                "permissions": ["tabs"],
                "host_permissions": ["<all_urls>"],
            }
        ),
        encoding="utf-8",
    )
    _git(author, "add", ".")
    _git(author, "commit", "-m", "chore: initial 0.4.0")
    _git(author, "tag", "v0.4.0")
    _git(author, "push", "-u", "origin", "main", "--tags")

    _git(tmp_path, "clone", str(origin), str(local))
    _git(local, "config", "user.email", "test@example.com")
    _git(local, "config", "user.name", "Test Bot")
    return origin, author, local


def _push_upstream_commit(
    author: Path,
    *,
    version: str,
    message: str,
    tag: str | None = None,
    touch_pyproject: bool = False,
    touch_node_lock: bool = False,
    ext_version: str | None = None,
    extra_permissions: list[str] | None = None,
) -> str:
    (author / "VERSION").write_text(f"{version}\n", encoding="utf-8")
    if touch_pyproject:
        (author / "bridge" / "pyproject.toml").write_text(
            f'[project]\nname = "pax-fleet-bridge"\nversion = "{version}"\n',
            encoding="utf-8",
        )
    if touch_node_lock:
        node_dir = author / "bridge" / "node_tools"
        node_dir.mkdir(parents=True, exist_ok=True)
        (node_dir / "package-lock.json").write_text(
            json.dumps({"name": "node-tools", "version": version}),
            encoding="utf-8",
        )
    if ext_version is not None or extra_permissions is not None:
        mpath = author / "browser-extension" / "extension" / "manifest.json"
        data = json.loads(mpath.read_text(encoding="utf-8"))
        if ext_version is not None:
            data["version"] = ext_version
        if extra_permissions:
            data["permissions"] = list(dict.fromkeys([*data.get("permissions", []), *extra_permissions]))
        mpath.write_text(json.dumps(data), encoding="utf-8")
    _git(author, "add", ".")
    _git(author, "commit", "-m", message)
    if tag:
        _git(author, "tag", tag)
    _git(author, "push", "origin", "main", "--tags")
    return _git(author, "rev-parse", "--short", "HEAD")


class FakeBrowserHub:
    def __init__(self, clients: list[dict[str, Any]] | None = None, fail_reload: bool = False) -> None:
        self._clients = list(clients or [])
        self.fail_reload = fail_reload
        self.commands: list[tuple[str, dict[str, Any], str | None]] = []

    def count(self) -> int:
        return len(self._clients)

    def list_clients(self) -> list[dict[str, Any]]:
        return list(self._clients)

    async def send_command(
        self,
        method: str,
        params: dict[str, Any] | None = None,
        *,
        client_id: str | None = None,
        timeout_sec: float | None = None,
    ) -> Any:
        self.commands.append((method, params or {}, client_id))
        if self.fail_reload:
            raise RuntimeError("socket closed")
        return {"reloading": True, "extensionVersion": "0.4.0"}


def test_version_detection_and_runtime_config_update_channel(tmp_path: Path) -> None:
    assert get_bridge_version() == (Path(__file__).resolve().parents[2] / "VERSION").read_text().strip()

    fake_root = tmp_path / "repo"
    fake_root.mkdir()
    (fake_root / "VERSION").write_text("1.2.3\n", encoding="utf-8")
    assert get_bridge_version(fake_root) == "1.2.3"
    assert detect_install_mode(fake_root) == "package"

    store = RuntimeConfigStore(BridgeConfig(data_dir=tmp_path), tmp_path)
    assert store.effective_config.update_channel == "main"
    res = store.apply_updates({"update_channel": "stable"})
    assert res["applied"] is True
    assert store.effective_config.update_channel == "stable"


def test_validate_update_target_rejects_unsafe_inputs() -> None:
    assert validate_update_target(None, "main") == ("main", "origin/main")
    assert validate_update_target(None, "stable") == ("stable", None)
    assert validate_update_target("main", "stable") == ("main", "origin/main")
    assert validate_update_target("origin/main", "main") == ("main", "origin/main")
    assert validate_update_target("v0.4.1", "main") == ("tag", "v0.4.1")

    for bad in (
        "https://evil.example/repo.git",
        "deadbeef1234567",
        "v0.4.1; rm -rf /",
        "../main",
        "feature/branch",
        "v1.2",
        "0.4.1",
    ):
        with pytest.raises(UpdateValidationError):
            validate_update_target(bad, "main")


def test_detect_supervisor_modes(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("INVOCATION_ID", raising=False)
    monkeypatch.delenv("SYSTEMD_EXEC_PID", raising=False)
    monkeypatch.delenv("NOTIFY_SOCKET", raising=False)
    monkeypatch.delenv("SVDIR", raising=False)
    monkeypatch.delenv("PREFIX", raising=False)
    assert detect_supervisor(termux_mode=False) == "standalone"

    monkeypatch.setenv("INVOCATION_ID", "unit-123")
    assert detect_supervisor(termux_mode=False) == "systemd"

    monkeypatch.setenv("SVDIR", "/data/data/com.termux/files/usr/var/service")
    assert detect_supervisor(termux_mode=True) == "termux-runit"


@pytest.mark.asyncio
async def test_check_updates_main_vs_stable_cache_and_extension_staleness(tmp_path: Path) -> None:
    _, author, local = _init_temp_git_repos(tmp_path)
    new_sha = _push_upstream_commit(
        author,
        version="0.4.1",
        message="feat: add updater endpoint",
        ext_version="0.4.1",
    )
    tag_sha = _push_upstream_commit(
        author,
        version="0.5.0",
        message="release: v0.5.0",
        tag="v0.5.0",
        ext_version="0.5.0",
    )

    hub = FakeBrowserHub(
        [
            {"clientId": "ext-stale", "meta": {"extensionVersion": "0.3.9"}},
            {"clientId": "ext-fresh", "meta": {"extensionVersion": "0.4.0"}},
        ]
    )
    updater = BridgeUpdater(
        repo_root=local,
        get_channel=lambda: "main",
        browser_hub=hub,
        termux_mode=False,
        cache_ttl_sec=300.0,
    )

    # First main-channel check fetches from origin and detects 2 commits behind
    status_main = await updater.check_updates(refresh=False)
    assert status_main["update_channel"] == "main"
    assert status_main["current_version"] == "0.4.0"
    assert status_main["latest_version"] == "0.5.0"
    assert status_main["latest_sha"] == tag_sha
    assert status_main["commits_behind"] == 2
    assert status_main["update_available"] is True
    assert status_main["can_update"] is True
    assert status_main["blocking_reasons"] == []
    assert status_main["cached"] is False
    assert status_main["extensions_stale"] is True
    assert any(e["clientId"] == "ext-stale" and e["stale"] is True for e in status_main["browser_extensions"])
    assert any(e["clientId"] == "ext-fresh" and e["stale"] is False for e in status_main["browser_extensions"])
    assert len(status_main["recent_commits"]) == 2
    assert any(new_sha in line for line in status_main["recent_commits"])

    # Second call uses cache unless refresh=True
    cached = await updater.check_updates(refresh=False)
    assert cached["cached"] is True
    refreshed = await updater.check_updates(refresh=True)
    assert refreshed["cached"] is False

    # Stable channel detects latest v*.*.* tag (v0.5.0)
    status_stable = await updater.check_updates(refresh=True, channel="stable")
    assert status_stable["update_channel"] == "stable"
    assert status_stable["target_ref"] == "v0.5.0"
    assert status_stable["latest_version"] == "0.5.0"
    assert status_stable["latest_sha"] == tag_sha
    assert status_stable["update_available"] is True


@pytest.mark.asyncio
async def test_preflight_guards_dirty_tree_non_main_and_active_jobs(tmp_path: Path) -> None:
    _, author, local = _init_temp_git_repos(tmp_path)
    _push_upstream_commit(author, version="0.4.1", message="feat: upstream")

    active = {"jobs": 2, "rooms": 1}
    restarts: list[str] = []

    async def mock_runner(argv: list[str], cwd: Path, timeout_sec: float) -> CommandResult:
        if argv[:1] == ["git"]:
            return await default_run_cmd(argv, cwd, timeout_sec)
        return CommandResult(0, "ok", "")

    updater = BridgeUpdater(
        repo_root=local,
        get_active_jobs=lambda: active["jobs"],
        get_active_rooms=lambda: active["rooms"],
        termux_mode=False,
        restart_delay_sec=0.0,
        restart_fn=restarts.append,
        cmd_runner=mock_runner,
    )

    # Active jobs + rooms block apply unless force=True
    blocked = await updater.apply_update(confirmed=True, force=False)
    assert blocked["applied"] is False
    assert blocked["status"] == "blocked"
    assert "active_jobs" in blocked["blocking_reasons"]
    assert "active_rooms" in blocked["blocking_reasons"]
    assert restarts == []

    # Dirty tree blocks even when force=True!
    (local / "dirty.txt").write_text("uncommitted", encoding="utf-8")
    dirty_blocked = await updater.apply_update(confirmed=True, force=True)
    assert dirty_blocked["applied"] is False
    assert dirty_blocked["status"] == "blocked"
    assert "git_dirty" in dirty_blocked["blocking_reasons"]
    (local / "dirty.txt").unlink()

    # Non-main branch blocks on main channel
    _git(local, "checkout", "-b", "feat/other")
    branch_blocked = await updater.apply_update(confirmed=True, force=True)
    assert branch_blocked["applied"] is False
    assert "non_main_branch" in branch_blocked["blocking_reasons"]
    _git(local, "checkout", "main")

    # With clean tree on main and force=True, active jobs are overridden and update proceeds
    applied = await updater.apply_update(confirmed=True, force=True)
    assert applied["applied"] is True
    assert applied["status"] == "restarting"
    assert applied["to_version"] == "0.4.1"
    await asyncio.sleep(0.05)
    assert len(restarts) == 1


@pytest.mark.asyncio
async def test_apply_update_syncs_deps_reloads_extensions_and_warns_on_new_permissions(
    tmp_path: Path,
) -> None:
    _, author, local = _init_temp_git_repos(tmp_path)
    _push_upstream_commit(
        author,
        version="0.4.2",
        message="feat: bump deps and extension permissions",
        touch_pyproject=True,
        touch_node_lock=True,
        ext_version="0.4.2",
        extra_permissions=["notifications"],
    )

    hub = FakeBrowserHub([{"clientId": "chrome-main", "meta": {"extensionVersion": "0.4.0"}}])
    executed: list[list[str]] = []
    restarts: list[str] = []

    async def mock_runner(argv: list[str], cwd: Path, timeout_sec: float) -> CommandResult:
        executed.append(list(argv))
        if argv[0] == "git":
            return await default_run_cmd(argv, cwd, timeout_sec)
        return CommandResult(0, "ok", "")

    updater = BridgeUpdater(
        repo_root=local,
        browser_hub=hub,
        termux_mode=True,
        restart_delay_sec=0.0,
        restart_fn=restarts.append,
        cmd_runner=mock_runner,
    )

    res = await updater.apply_update(confirmed=True, reload_extensions=True)
    assert res["applied"] is True
    assert res["status"] == "restarting"
    assert res["from_version"] == "0.4.0"
    assert res["to_version"] == "0.4.2"
    assert "termux-pip" in res["deps_synced"]
    assert "npm-ci" in res["deps_synced"]
    assert any("pip" in cmd[0] and "--no-build-isolation" in cmd for cmd in executed)
    assert any(cmd[:3] == ["npm", "ci", "--omit=dev"] for cmd in executed)
    assert any("-c" in cmd and "import fleet_bridge.server" in cmd for cmd in executed)

    assert len(hub.commands) == 1
    assert hub.commands[0][0] == "browser.reload"
    assert hub.commands[0][2] == "chrome-main"
    assert res["extensions_reloaded"][0]["ok"] is True
    assert any("notifications" in w for w in res["extension_warnings"])
    await asyncio.sleep(0.05)
    assert len(restarts) == 1


@pytest.mark.asyncio
async def test_smoke_test_failure_auto_rolls_back_without_restarting(tmp_path: Path) -> None:
    _, author, local = _init_temp_git_repos(tmp_path)
    before_sha = _git(local, "rev-parse", "--short", "HEAD")
    _push_upstream_commit(author, version="0.4.9", message="feat: broken import commit")

    restarts: list[str] = []

    async def failing_smoke_runner(argv: list[str], cwd: Path, timeout_sec: float) -> CommandResult:
        if argv[0] == "git":
            return await default_run_cmd(argv, cwd, timeout_sec)
        if "-c" in argv and "import fleet_bridge.server" in argv:
            return CommandResult(1, "", "SyntaxError: invalid syntax in server.py")
        return CommandResult(0, "ok", "")

    updater = BridgeUpdater(
        repo_root=local,
        termux_mode=False,
        restart_delay_sec=0.0,
        restart_fn=restarts.append,
        cmd_runner=failing_smoke_runner,
    )

    res = await updater.apply_update(confirmed=True)
    assert res["applied"] is False
    assert res["status"] == "rolled_back"
    assert res["rolled_back"] is True
    assert res["restarting"] is False
    assert "SyntaxError" in res["error"]
    assert _git(local, "rev-parse", "--short", "HEAD") == before_sha
    assert get_bridge_version(local) == "0.4.0"
    await asyncio.sleep(0.05)
    assert restarts == []


def test_rest_health_update_endpoints_auth_confirmation_and_audit_log(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _, author, local = _init_temp_git_repos(tmp_path)
    _push_upstream_commit(author, version="0.4.1", message="feat: upstream release", tag="v0.4.1")

    audit_path = tmp_path / "events.jsonl"
    monkeypatch.setattr(server_mod, "AUDIT_LOG_PATH", audit_path)

    hub = FakeBrowserHub([{"clientId": "pax-ext-abc", "meta": {"extensionVersion": "0.3.5"}}])
    restarts: list[str] = []

    async def mock_runner(argv: list[str], cwd: Path, timeout_sec: float) -> CommandResult:
        if argv[0] == "git":
            return await default_run_cmd(argv, cwd, timeout_sec)
        return CommandResult(0, "ok", "")

    updater = BridgeUpdater(
        repo_root=local,
        browser_hub=hub,
        termux_mode=False,
        restart_delay_sec=0.0,
        restart_fn=restarts.append,
        cmd_runner=mock_runner,
    )

    cfg = BridgeConfig(
        host="127.0.0.1",
        port=8765,
        bearer_token="test-secret-tok",
        allow_legacy_bearer=True,
        data_dir=tmp_path / "data",
        skill_dirs=(("test", tmp_path / "skills"),),
    )
    app = create_app(cfg, updater=updater)
    auth_headers = {"Authorization": "Bearer test-secret-tok"}

    with TestClient(app) as client:
        # 1. /health reports enriched version/git/update/extension metadata
        health = client.get("/health")
        assert health.status_code == 200
        h = health.json()
        assert h["server"]["version"] == "0.4.0"
        assert h["git_sha"]
        assert h["git_branch"] == "main"
        assert h["git_dirty"] is False
        assert h["update_channel"] == "main"
        assert h["install_mode"] == "git"
        assert h["supervisor"] in ("systemd", "termux-runit", "standalone")
        assert h["browser_extensions"] == [{"clientId": "pax-ext-abc", "extensionVersion": "0.3.5"}]

        # 2. /api/v1/update/* enforces auth
        assert client.get("/api/v1/update/status").status_code == 401
        assert client.post("/api/v1/update/apply", json={"confirmed": True}).status_code == 401

        # 3. Authenticated update status reports update available
        st = client.get("/api/v1/update/status?refresh=1", headers=auth_headers)
        assert st.status_code == 200
        st_body = st.json()
        assert st_body["update_available"] is True
        assert st_body["latest_version"] == "0.4.1"
        assert st_body["extensions_stale"] is True

        # 4. Invalid target rejected with 422
        bad = client.post(
            "/api/v1/update/apply",
            headers=auth_headers,
            json={"target": "https://evil.example/x.git", "confirmed": True},
        )
        assert bad.status_code == 422

        # 5. Unconfirmed apply returns confirmation_required=true and writes audit log
        unconfirmed = client.post(
            "/api/v1/update/apply",
            headers=auth_headers,
            json={"confirmed": False},
        )
        assert unconfirmed.status_code == 200
        assert unconfirmed.json()["confirmation_required"] is True
        assert unconfirmed.json()["applied"] is False

        # 6. Confirmed apply returns 202 restarting and writes audit log
        applied = client.post(
            "/api/v1/update/apply",
            headers=auth_headers,
            json={"confirmed": True, "reload_extensions": True},
        )
        assert applied.status_code == 202
        body = applied.json()
        assert body["applied"] is True
        assert body["status"] == "restarting"
        assert body["from_version"] == "0.4.0"
        assert body["to_version"] == "0.4.1"
        assert len(hub.commands) == 1
        assert hub.commands[0][0] == "browser.reload"

    assert audit_path.is_file()
    events = [json.loads(line) for line in audit_path.read_text(encoding="utf-8").splitlines() if line.strip()]
    update_events = [e for e in events if e.get("event") == "bridge_update"]
    assert len(update_events) >= 2
    assert any(e.get("status") == "confirmation_required" and e.get("confirmed") is False for e in update_events)
    assert any(e.get("status") == "restarting" and e.get("confirmed") is True for e in update_events)


def test_mcp_update_tools_expose_schemas_and_enforce_confirmation(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _, author, local = _init_temp_git_repos(tmp_path)
    _push_upstream_commit(author, version="0.4.1", message="feat: mcp test commit")

    audit_path = tmp_path / "mcp_events.jsonl"
    monkeypatch.setattr(server_mod, "AUDIT_LOG_PATH", audit_path)

    async def mock_runner(argv: list[str], cwd: Path, timeout_sec: float) -> CommandResult:
        if argv[0] == "git":
            return await default_run_cmd(argv, cwd, timeout_sec)
        return CommandResult(0, "ok", "")

    updater = BridgeUpdater(
        repo_root=local,
        termux_mode=False,
        restart_delay_sec=0.0,
        restart_fn=lambda _sup: None,
        cmd_runner=mock_runner,
    )

    from fleet_bridge.jobs import JobManager
    from fleet_bridge.mcp_proxy import McpProxyManager
    from fleet_bridge.memory import Memory
    from fleet_bridge.skills import SkillRegistry

    async def _run() -> tuple[list[str], dict[str, Any], dict[str, Any], dict[str, Any]]:
        memory = Memory(tmp_path / "mem.db")
        skills = SkillRegistry((("test", tmp_path / "skills"),))
        mcp_proxy = McpProxyManager({}, tmp_path)

        async def _noop(_msg: dict[str, Any]) -> None:
            return None

        jobs = JobManager({}, _noop, 10)
        tools_resp = await server_mod._handle_rpc_request(
            msg_id=1,
            method="tools/list",
            params={},
            jobs=jobs,
            skills=skills,
            mcp_proxy=mcp_proxy,
            session_id="sess-1",
            memory=memory,
            namespace="test",
            private=True,
            origins={},
            updater=updater,
        )
        tool_names = [t["name"] for t in tools_resp["result"]["tools"]]

        chk_resp = await server_mod._handle_rpc_request(
            msg_id=2,
            method="tools/call",
            params={"name": "check_bridge_updates", "arguments": {"refresh": True}},
            jobs=jobs,
            skills=skills,
            mcp_proxy=mcp_proxy,
            session_id="sess-1",
            memory=memory,
            namespace="test",
            private=True,
            origins={},
            updater=updater,
        )
        chk_payload = json.loads(chk_resp["result"]["content"][0]["text"])

        gate_resp = await server_mod._handle_rpc_request(
            msg_id=3,
            method="tools/call",
            params={"name": "update_bridge", "arguments": {}},
            jobs=jobs,
            skills=skills,
            mcp_proxy=mcp_proxy,
            session_id="sess-1",
            memory=memory,
            namespace="test",
            private=True,
            origins={},
            updater=updater,
        )
        gate_payload = json.loads(gate_resp["result"]["content"][0]["text"])

        apply_resp = await server_mod._handle_rpc_request(
            msg_id=4,
            method="tools/call",
            params={"name": "update_bridge", "arguments": {"confirmed": True}},
            jobs=jobs,
            skills=skills,
            mcp_proxy=mcp_proxy,
            session_id="sess-1",
            memory=memory,
            namespace="test",
            private=True,
            origins={},
            updater=updater,
        )
        apply_payload = json.loads(apply_resp["result"]["content"][0]["text"])
        return tool_names, chk_payload, gate_payload, apply_payload

    tool_names, chk_payload, gate_payload, apply_payload = asyncio.run(_run())
    assert "check_bridge_updates" in tool_names
    assert "update_bridge" in tool_names
    assert chk_payload["update_available"] is True
    assert gate_payload["confirmation_required"] is True
    assert apply_payload["applied"] is True
    assert apply_payload["status"] == "restarting"


def test_cli_update_parser_arguments() -> None:
    parser = build_parser()
    args = parser.parse_args(
        ["update", "--check", "--channel", "stable", "--target", "v0.4.0", "--force", "--json"]
    )
    assert args.command == "update"
    assert args.check is True
    assert args.channel == "stable"
    assert args.target == "v0.4.0"
    assert args.force is True
    assert args.json is True
