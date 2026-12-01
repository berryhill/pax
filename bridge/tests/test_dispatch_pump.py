from __future__ import annotations

import io
import json
import subprocess
from pathlib import Path

import pytest

from fleet_bridge.dispatch_pump import (
    DispatchPumpConfig,
    DispatchPumpRunner,
    extract_safe_summary,
    main,
    render_systemd_unit,
)


def _create_profile(root: Path, name: str, *, with_config: bool = True) -> Path:
    profile_dir = root / name
    profile_dir.mkdir(parents=True, exist_ok=True)
    if with_config:
        (profile_dir / "config.yaml").write_text("model: test\n", encoding="utf-8")
    return profile_dir


def test_load_yaml_and_env_overrides(tmp_path: Path) -> None:
    hermes_home = tmp_path / "hermes"
    hermes_home.mkdir()
    cfg_path = tmp_path / "pump.yaml"
    cfg_path.write_text(
        "\n".join(
            [
                f"hermes_home: {hermes_home}",
                "concurrency: 4",
                "cycle_delay_seconds: 12",
                "supervisor_interval_seconds: 45",
                "command_timeout_seconds: 90",
                "default_agent_label: silas",
                "exclude_profiles:",
                "  - fixture-agent-v1",
                "extra_dispatch_args:",
                "  - --verbose",
            ]
        )
        + "\n",
        encoding="utf-8",
    )

    cfg = DispatchPumpConfig.from_file_and_env(
        cfg_path,
        env={
            "HERMES_DISPATCH_PUMP_CONCURRENCY": "8",
            "HERMES_DISPATCH_PUMP_RECLAIM_STALE": "false",
        },
    )

    assert cfg.hermes_home == hermes_home
    assert cfg.dispatch_script == hermes_home / "scripts" / "dispatch.py"
    assert cfg.supervisor_script == hermes_home / "scripts" / "fleet_trigger_tick_watchdog.py"
    assert cfg.concurrency == 8
    assert cfg.cycle_delay_seconds == 12.0
    assert cfg.supervisor_interval_seconds == 45.0
    assert cfg.command_timeout_seconds == 90.0
    assert cfg.reclaim_stale is False
    assert cfg.default_agent_label == "silas"
    assert cfg.exclude_profiles == ("fixture-agent-v1",)
    assert cfg.extra_dispatch_args == ("--verbose",)


def test_discover_agents_filters_profiles(tmp_path: Path) -> None:
    hermes_home = tmp_path / "hermes"
    profiles = hermes_home / "profiles"
    _create_profile(profiles, "doer", with_config=True)
    _create_profile(profiles, "wren-ashford", with_config=True)
    _create_profile(profiles, "fixture-agent-v1", with_config=True)
    _create_profile(profiles, ".deleted", with_config=True)
    _create_profile(profiles, "incomplete-profile", with_config=False)

    cfg = DispatchPumpConfig(
        hermes_home=hermes_home,
        dispatch_script=hermes_home / "scripts" / "dispatch.py",
        profile_root=profiles,
        include_default_agent=True,
        exclude_profiles=("fixture-agent-v1",),
    )
    assert cfg.discover_agents() == ["default", "doer", "wren-ashford"]

    allowlisted = DispatchPumpConfig(
        hermes_home=hermes_home,
        dispatch_script=hermes_home / "scripts" / "dispatch.py",
        profile_root=profiles,
        include_profiles=("wren-ashford", "doer"),
        exclude_profiles=("doer",),
    )
    assert allowlisted.discover_agents() == ["wren-ashford"]


def test_extract_safe_summary_strips_prompts_and_secrets() -> None:
    noisy_output = "\n".join(
        [
            "debug line",
            json.dumps(
                {
                    "action": "dispatch_complete",
                    "dispatched_count": 2,
                    "slots_used": 2,
                    "slots_remaining": 4,
                    "prompt": "SECRET PROMPT DO NOT LOG",
                    "bearer_token": "super-secret-token",
                    "envelope": {"raw": "sensitive"},
                }
            ),
        ]
    )
    summary = json.loads(extract_safe_summary(noisy_output))
    assert summary == {
        "action": "dispatch_complete",
        "dispatched_count": 2,
        "slots_used": 2,
        "slots_remaining": 4,
    }
    assert "SECRET" not in json.dumps(summary)
    assert "super-secret-token" not in json.dumps(summary)


def test_extract_safe_summary_fallback_on_non_json() -> None:
    summary = json.loads(extract_safe_summary("plain text only\nno json here"))
    assert summary == {"action": "dispatch_cycle", "detail": "no_json_output"}


def test_runner_once_invokes_dispatcher_and_supervisor(tmp_path: Path) -> None:
    hermes_home = tmp_path / "hermes"
    scripts = hermes_home / "scripts"
    scripts.mkdir(parents=True)
    dispatch_script = scripts / "dispatch.py"
    supervisor_script = scripts / "fleet_trigger_tick_watchdog.py"
    dispatch_script.write_text("# stub\n", encoding="utf-8")
    supervisor_script.write_text("# stub\n", encoding="utf-8")
    _create_profile(hermes_home / "profiles", "doer", with_config=True)

    cfg = DispatchPumpConfig(
        hermes_home=hermes_home,
        dispatch_script=dispatch_script,
        supervisor_script=supervisor_script,
        profile_root=hermes_home / "profiles",
        concurrency=3,
        default_agent_label="silas",
    )

    calls: list[list[str]] = []

    def fake_run(cmd: list[str], **_kwargs: object) -> subprocess.CompletedProcess[str]:
        calls.append(cmd)
        if str(dispatch_script) in cmd:
            return subprocess.CompletedProcess(
                cmd,
                0,
                stdout=json.dumps({"action": "dispatch_complete", "dispatched_count": 1}),
                stderr="",
            )
        return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")

    stdout = io.StringIO()
    stderr = io.StringIO()
    runner = DispatchPumpRunner(cfg, stdout=stdout, stderr=stderr, run_cmd=fake_run)
    outcome = runner.run_once(run_supervisor_now=True)

    assert outcome["agents"] == ["default", "doer"]
    assert outcome["results"] == {"default": True, "doer": True}
    assert outcome["supervisor_ok"] is True
    assert len(calls) == 3
    assert "--agent" in calls[0] and "default" in calls[0]
    assert "--concurrency" in calls[0] and "3" in calls[0]
    assert "--reclaim-stale" in calls[0]
    assert str(supervisor_script) in calls[2]
    assert "silas:" in stdout.getvalue()
    assert "doer:" in stdout.getvalue()
    assert stderr.getvalue() == ""


def test_runner_handles_timeout_and_missing_script(tmp_path: Path) -> None:
    hermes_home = tmp_path / "hermes"
    hermes_home.mkdir()
    missing_cfg = DispatchPumpConfig(
        hermes_home=hermes_home,
        dispatch_script=hermes_home / "scripts" / "dispatch.py",
        supervisor_script=None,
    )
    stdout = io.StringIO()
    stderr = io.StringIO()
    missing_runner = DispatchPumpRunner(missing_cfg, stdout=stdout, stderr=stderr)
    outcome = missing_runner.run_once(run_supervisor_now=True)
    assert outcome["results"] == {"default": False}
    assert "dispatch_script_missing" in stdout.getvalue()

    dispatch_script = hermes_home / "scripts" / "dispatch.py"
    dispatch_script.parent.mkdir(parents=True)
    dispatch_script.write_text("# stub\n", encoding="utf-8")

    def fake_timeout(cmd: list[str], **_kwargs: object) -> subprocess.CompletedProcess[str]:
        raise subprocess.TimeoutExpired(cmd=cmd, timeout=5)

    timeout_stderr = io.StringIO()
    timeout_runner = DispatchPumpRunner(
        missing_cfg,
        stdout=io.StringIO(),
        stderr=timeout_stderr,
        run_cmd=fake_timeout,
    )
    assert timeout_runner.run_dispatch("default") is False
    assert "dispatcher_timeout" in timeout_stderr.getvalue()


def test_cli_check_and_print_systemd(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    hermes_home = tmp_path / "hermes"
    _create_profile(hermes_home / "profiles", "doer", with_config=True)
    cfg_path = tmp_path / "pump.yaml"
    cfg_path.write_text(f"hermes_home: {hermes_home}\nconcurrency: 5\n", encoding="utf-8")

    assert main(["--config", str(cfg_path), "--check"]) == 0
    check_payload = json.loads(capsys.readouterr().out)
    assert check_payload["concurrency"] == 5
    assert check_payload["discovered_agents"] == ["default", "doer"]
    assert check_payload["dispatch_script_exists"] is False

    assert main(["--config", str(cfg_path), "--print-systemd"]) == 0
    unit_text = capsys.readouterr().out
    assert "[Unit]" in unit_text
    assert "ExecStart=" in unit_text
    assert "dispatch-pump.sh" in unit_text
    assert f"HERMES_DISPATCH_PUMP_CONFIG={cfg_path.resolve()}" in unit_text


def test_render_systemd_unit(tmp_path: Path) -> None:
    unit = render_systemd_unit(bridge_dir=tmp_path, config_path=tmp_path / "custom.yaml")
    assert f"WorkingDirectory={tmp_path.resolve()}" in unit
    assert f"ExecStart={(tmp_path / 'dispatch-pump.sh').resolve()}" in unit
    assert f"Environment=HERMES_DISPATCH_PUMP_CONFIG={(tmp_path / 'custom.yaml').resolve()}" in unit
