"""Configurable Hermes task dispatch pump for Pax / Voicerr.

Runs bounded dispatcher cycles for configured Hermes profiles (and optionally
the canonical default queue) and periodically invokes a fleet supervisor
watchdog. Owns no queue state itself; all state transitions stay in the
configured dispatcher script and trigger runtime.

Configuration is loaded from YAML (``bridge/hermes-dispatch-pump.yaml`` by
default, or ``HERMES_DISPATCH_PUMP_CONFIG``) with ``HERMES_DISPATCH_PUMP_*``
environment variable overrides.
"""

from __future__ import annotations

import argparse
import json
import os
import shlex
import signal
import subprocess
import sys
import time
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, TextIO

import yaml

from .config import _load_dotenv_if_present, validate_remote_identifier

DEFAULT_CONFIG_FILENAME = "hermes-dispatch-pump.yaml"
EXAMPLE_CONFIG_FILENAME = "hermes-dispatch-pump.example.yaml"

# Allowlisted top-level JSON keys emitted in pump cycle logs so raw prompts,
# serialized envelopes, or secrets from downstream tools are never leaked.
SAFE_SUMMARY_KEYS: frozenset[str] = frozenset(
    {
        "action",
        "status",
        "detail",
        "error",
        "dispatched_count",
        "slots_used",
        "slots_remaining",
        "reclaimed_stale",
        "reaped",
        "ensured",
        "cascade",
        "blocked_self_heal",
    }
)


def _expand_path(raw: str | Path, *, base_dir: Path | None = None) -> Path:
    text = os.path.expandvars(str(raw).strip())
    path = Path(text).expanduser()
    if not path.is_absolute() and base_dir is not None:
        path = (base_dir / path).resolve()
    return path


def _parse_bool(value: Any, *, default: bool) -> bool:
    if value is None:
        return default
    if isinstance(value, bool):
        return value
    text = str(value).strip().lower()
    if text in ("1", "true", "yes", "on"):
        return True
    if text in ("0", "false", "no", "off"):
        return False
    raise ValueError(f"Invalid boolean value: {value!r}")


def _parse_positive_int(value: Any, *, name: str, minimum: int = 1) -> int:
    try:
        parsed = int(value)
    except (TypeError, ValueError) as exc:
        raise ValueError(f"{name} must be an integer, got {value!r}") from exc
    if parsed < minimum:
        raise ValueError(f"{name} must be >= {minimum}, got {parsed}")
    return parsed


def _parse_positive_float(value: Any, *, name: str, minimum: float = 0.0) -> float:
    try:
        parsed = float(value)
    except (TypeError, ValueError) as exc:
        raise ValueError(f"{name} must be a number, got {value!r}") from exc
    if parsed < minimum:
        raise ValueError(f"{name} must be >= {minimum}, got {parsed}")
    return parsed


def _parse_identifier_tuple(value: Any, *, kind: str) -> tuple[str, ...]:
    if value is None or value == "":
        return ()
    if isinstance(value, str):
        items = [part.strip() for part in value.split(",") if part.strip()]
    elif isinstance(value, (list, tuple)):
        items = [str(part).strip() for part in value if str(part).strip()]
    else:
        raise ValueError(f"{kind} must be a list or comma-separated string")
    return tuple(dict.fromkeys(validate_remote_identifier(item, kind=kind) for item in items))


def _parse_string_tuple(value: Any, *, name: str) -> tuple[str, ...]:
    if value is None or value == "":
        return ()
    if isinstance(value, str):
        return tuple(shlex.split(value))
    if isinstance(value, (list, tuple)):
        return tuple(str(item) for item in value if str(item))
    raise ValueError(f"{name} must be a list of strings or shell-style string")


def default_config_path() -> Path:
    bridge_root = Path(__file__).resolve().parents[2]
    local_cfg = bridge_root / DEFAULT_CONFIG_FILENAME
    if local_cfg.is_file():
        return local_cfg
    return bridge_root / EXAMPLE_CONFIG_FILENAME


@dataclass(frozen=True)
class DispatchPumpConfig:
    hermes_home: Path
    dispatch_script: Path
    supervisor_script: Path | None = None
    profile_root: Path | None = None
    python_bin: str = sys.executable
    concurrency: int = 6
    cycle_delay_seconds: float = 15.0
    supervisor_interval_seconds: float = 60.0
    command_timeout_seconds: float = 180.0
    reclaim_stale: bool = True
    include_default_agent: bool = True
    default_agent_name: str = "default"
    default_agent_label: str = "default"
    include_profiles: tuple[str, ...] = ()
    exclude_profiles: tuple[str, ...] = ()
    extra_dispatch_args: tuple[str, ...] = ()
    extra_path_entries: tuple[str, ...] = ()
    config_source: Path | None = None

    @property
    def resolved_profile_root(self) -> Path:
        return self.profile_root or (self.hermes_home / "profiles")

    @classmethod
    def from_file_and_env(
        cls,
        config_path: Path | str | None = None,
        *,
        env: dict[str, str] | None = None,
    ) -> "DispatchPumpConfig":
        if env is None:
            _load_dotenv_if_present()
            environ: dict[str, str] = dict(os.environ)
        else:
            environ = dict(env)

        raw_path = config_path or environ.get("HERMES_DISPATCH_PUMP_CONFIG", "").strip()
        resolved_path: Path | None = None
        if raw_path:
            resolved_path = _expand_path(raw_path)
            if not resolved_path.is_file():
                raise FileNotFoundError(f"Dispatch pump config not found: {resolved_path}")
        else:
            candidate = default_config_path()
            if candidate.is_file():
                resolved_path = candidate

        data: dict[str, Any] = {}
        if resolved_path is not None:
            loaded = yaml.safe_load(resolved_path.read_text(encoding="utf-8"))
            if loaded is not None:
                if not isinstance(loaded, dict):
                    raise ValueError(f"Expected YAML mapping in {resolved_path}")
                data = loaded

        base_dir = resolved_path.parent if resolved_path is not None else Path.cwd()

        raw_hermes_home = (
            environ.get("HERMES_DISPATCH_PUMP_HERMES_HOME")
            or data.get("hermes_home")
            or environ.get("HERMES_HOME")
            or "~/.hermes"
        )
        hermes_home = _expand_path(raw_hermes_home, base_dir=base_dir)

        raw_dispatch = (
            environ.get("HERMES_DISPATCH_PUMP_DISPATCH_SCRIPT")
            or data.get("dispatch_script")
            or str(hermes_home / "scripts" / "dispatch.py")
        )
        dispatch_script = _expand_path(raw_dispatch, base_dir=hermes_home)

        raw_supervisor = environ.get("HERMES_DISPATCH_PUMP_SUPERVISOR_SCRIPT")
        if raw_supervisor is None:
            raw_supervisor = data.get(
                "supervisor_script",
                str(hermes_home / "scripts" / "fleet_trigger_tick_watchdog.py"),
            )
        supervisor_script = (
            _expand_path(raw_supervisor, base_dir=hermes_home)
            if raw_supervisor not in (None, "", False)
            else None
        )

        raw_profile_root = (
            environ.get("HERMES_DISPATCH_PUMP_PROFILE_ROOT")
            or data.get("profile_root")
            or str(hermes_home / "profiles")
        )
        profile_root = _expand_path(raw_profile_root, base_dir=hermes_home)

        raw_python = (
            environ.get("HERMES_DISPATCH_PUMP_PYTHON_BIN")
            or data.get("python_bin")
            or ""
        )
        python_bin = str(_expand_path(raw_python)) if str(raw_python).strip() else sys.executable

        concurrency = _parse_positive_int(
            environ.get("HERMES_DISPATCH_PUMP_CONCURRENCY", data.get("concurrency", 6)),
            name="concurrency",
            minimum=1,
        )
        cycle_delay_seconds = _parse_positive_float(
            environ.get(
                "HERMES_DISPATCH_PUMP_CYCLE_DELAY_SECONDS",
                data.get("cycle_delay_seconds", 15.0),
            ),
            name="cycle_delay_seconds",
            minimum=0.1,
        )
        supervisor_interval_seconds = _parse_positive_float(
            environ.get(
                "HERMES_DISPATCH_PUMP_SUPERVISOR_INTERVAL_SECONDS",
                data.get("supervisor_interval_seconds", 60.0),
            ),
            name="supervisor_interval_seconds",
            minimum=0.0,
        )
        command_timeout_seconds = _parse_positive_float(
            environ.get(
                "HERMES_DISPATCH_PUMP_COMMAND_TIMEOUT_SECONDS",
                data.get("command_timeout_seconds", 180.0),
            ),
            name="command_timeout_seconds",
            minimum=1.0,
        )

        reclaim_stale = _parse_bool(
            environ.get("HERMES_DISPATCH_PUMP_RECLAIM_STALE", data.get("reclaim_stale")),
            default=True,
        )
        include_default_agent = _parse_bool(
            environ.get(
                "HERMES_DISPATCH_PUMP_INCLUDE_DEFAULT_AGENT",
                data.get("include_default_agent"),
            ),
            default=True,
        )
        default_agent_name = validate_remote_identifier(
            str(
                environ.get(
                    "HERMES_DISPATCH_PUMP_DEFAULT_AGENT_NAME",
                    data.get("default_agent_name", "default"),
                )
            ),
            kind="default_agent_name",
        )
        default_agent_label = validate_remote_identifier(
            str(
                environ.get(
                    "HERMES_DISPATCH_PUMP_DEFAULT_AGENT_LABEL",
                    data.get("default_agent_label", default_agent_name),
                )
            ),
            kind="default_agent_label",
        )

        include_profiles = _parse_identifier_tuple(
            environ.get("HERMES_DISPATCH_PUMP_INCLUDE_PROFILES", data.get("include_profiles")),
            kind="include_profiles",
        )
        exclude_profiles = _parse_identifier_tuple(
            environ.get("HERMES_DISPATCH_PUMP_EXCLUDE_PROFILES", data.get("exclude_profiles")),
            kind="exclude_profiles",
        )
        extra_dispatch_args = _parse_string_tuple(
            environ.get(
                "HERMES_DISPATCH_PUMP_EXTRA_DISPATCH_ARGS",
                data.get("extra_dispatch_args"),
            ),
            name="extra_dispatch_args",
        )
        raw_extra_paths = environ.get(
            "HERMES_DISPATCH_PUMP_EXTRA_PATH", data.get("extra_path_entries")
        )
        if isinstance(raw_extra_paths, str):
            extra_path_entries = tuple(
                str(_expand_path(p)) for p in raw_extra_paths.split(os.pathsep) if p.strip()
            )
        elif isinstance(raw_extra_paths, (list, tuple)):
            extra_path_entries = tuple(
                str(_expand_path(p)) for p in raw_extra_paths if str(p).strip()
            )
        else:
            extra_path_entries = ()

        return cls(
            hermes_home=hermes_home,
            dispatch_script=dispatch_script,
            supervisor_script=supervisor_script,
            profile_root=profile_root,
            python_bin=python_bin,
            concurrency=concurrency,
            cycle_delay_seconds=cycle_delay_seconds,
            supervisor_interval_seconds=supervisor_interval_seconds,
            command_timeout_seconds=command_timeout_seconds,
            reclaim_stale=reclaim_stale,
            include_default_agent=include_default_agent,
            default_agent_name=default_agent_name,
            default_agent_label=default_agent_label,
            include_profiles=include_profiles,
            exclude_profiles=exclude_profiles,
            extra_dispatch_args=extra_dispatch_args,
            extra_path_entries=extra_path_entries,
            config_source=resolved_path,
        )

    def discover_agents(self) -> list[str]:
        """Discover Hermes profiles to pump, applying include/exclude filters."""
        discovered: set[str] = set()
        if self.include_default_agent:
            discovered.add(self.default_agent_name)

        profile_root = self.resolved_profile_root
        if profile_root.is_dir():
            for entry in profile_root.iterdir():
                if not entry.is_dir() or entry.name.startswith("."):
                    continue
                if (entry / "config.yaml").is_file():
                    discovered.add(entry.name)

        if self.include_profiles:
            allowed = set(self.include_profiles)
            if self.include_default_agent and self.default_agent_name in allowed:
                pass
            discovered = {agent for agent in discovered if agent in allowed} | allowed

        if self.exclude_profiles:
            excluded = set(self.exclude_profiles)
            discovered = {agent for agent in discovered if agent not in excluded}

        return sorted(discovered)

    def agent_label(self, agent: str) -> str:
        if agent == self.default_agent_name:
            return self.default_agent_label
        return agent

    def build_dispatch_command(self, agent: str, *, dry_run: bool = False) -> list[str]:
        cmd = [
            self.python_bin,
            str(self.dispatch_script),
            "--agent",
            agent,
            "--concurrency",
            str(self.concurrency),
        ]
        if self.reclaim_stale:
            cmd.append("--reclaim-stale")
        if dry_run and "--dry-run" not in self.extra_dispatch_args:
            cmd.append("--dry-run")
        cmd.extend(self.extra_dispatch_args)
        return cmd

    def build_subprocess_env(self, base_env: dict[str, str] | None = None) -> dict[str, str]:
        env = dict(os.environ if base_env is None else base_env)
        env["HERMES_HOME"] = str(self.hermes_home)

        path_parts: list[str] = []
        python_dir = str(Path(self.python_bin).parent)
        if python_dir and python_dir != ".":
            path_parts.append(python_dir)
        path_parts.extend(self.extra_path_entries)
        existing_path = env.get("PATH", "")
        if existing_path:
            path_parts.extend(existing_path.split(os.pathsep))
        env["PATH"] = os.pathsep.join(dict.fromkeys(p for p in path_parts if p))
        return env

    def to_check_dict(self) -> dict[str, Any]:
        agents = self.discover_agents()
        return {
            "config_source": str(self.config_source) if self.config_source else None,
            "hermes_home": str(self.hermes_home),
            "hermes_home_exists": self.hermes_home.is_dir(),
            "profile_root": str(self.resolved_profile_root),
            "profile_root_exists": self.resolved_profile_root.is_dir(),
            "dispatch_script": str(self.dispatch_script),
            "dispatch_script_exists": self.dispatch_script.is_file(),
            "supervisor_script": str(self.supervisor_script) if self.supervisor_script else None,
            "supervisor_script_exists": bool(
                self.supervisor_script and self.supervisor_script.is_file()
            ),
            "python_bin": self.python_bin,
            "concurrency": self.concurrency,
            "cycle_delay_seconds": self.cycle_delay_seconds,
            "supervisor_interval_seconds": self.supervisor_interval_seconds,
            "command_timeout_seconds": self.command_timeout_seconds,
            "reclaim_stale": self.reclaim_stale,
            "default_agent_name": self.default_agent_name,
            "default_agent_label": self.default_agent_label,
            "discovered_agents": agents,
        }


def extract_safe_summary(text: str) -> str:
    """Extract an allowlisted JSON-line summary from dispatcher stdout/stderr.

    Only top-level keys in ``SAFE_SUMMARY_KEYS`` are retained so long prompts,
    task payloads, or secret-bearing execution envelopes are never re-emitted.
    """
    for raw_line in reversed((text or "").splitlines()):
        line = raw_line.strip()
        if not line:
            continue
        try:
            parsed = json.loads(line)
        except json.JSONDecodeError:
            continue
        if isinstance(parsed, dict):
            filtered = {k: v for k, v in parsed.items() if k in SAFE_SUMMARY_KEYS}
            if filtered:
                return json.dumps(filtered, separators=(", ", ": "))
            return json.dumps({"action": "dispatch_cycle", "detail": "filtered_json_output"})
    return json.dumps({"action": "dispatch_cycle", "detail": "no_json_output"})


class DispatchPumpRunner:
    """Stateless cycle runner for ``hermes-dispatch-pump``."""

    def __init__(
        self,
        config: DispatchPumpConfig,
        *,
        dry_run: bool = False,
        stdout: TextIO | None = None,
        stderr: TextIO | None = None,
        run_cmd: Callable[..., subprocess.CompletedProcess[str]] = subprocess.run,
        monotonic: Callable[[], float] = time.monotonic,
        sleep: Callable[[float], None] = time.sleep,
    ) -> None:
        self.config = config
        self.dry_run = dry_run
        self.stdout = stdout or sys.stdout
        self.stderr = stderr or sys.stderr
        self._run_cmd = run_cmd
        self._monotonic = monotonic
        self._sleep = sleep
        self._stop_requested = False

    def request_stop(self) -> None:
        self._stop_requested = True

    def _timestamp(self) -> str:
        return datetime.now(timezone.utc).isoformat()

    def run_dispatch(self, agent: str) -> bool:
        label = self.config.agent_label(agent)
        if not self.config.dispatch_script.is_file():
            payload = json.dumps(
                {
                    "action": "dispatch_skipped",
                    "detail": "dispatch_script_missing",
                }
            )
            print(f"[{self._timestamp()}] {label}: {payload}", file=self.stdout, flush=True)
            return False

        cmd = self.config.build_dispatch_command(agent, dry_run=self.dry_run)
        env = self.config.build_subprocess_env()
        try:
            completed = self._run_cmd(
                cmd,
                cwd=str(self.config.hermes_home),
                env=env,
                capture_output=True,
                text=True,
                timeout=self.config.command_timeout_seconds,
                check=False,
            )
        except subprocess.TimeoutExpired:
            print(f"[{self._timestamp()}] {label}: dispatcher_timeout", file=self.stderr, flush=True)
            return False
        except Exception as exc:
            print(
                f"[{self._timestamp()}] {label}: dispatcher_error={exc.__class__.__name__}",
                file=self.stderr,
                flush=True,
            )
            return False

        payload = extract_safe_summary(completed.stdout or completed.stderr)
        print(f"[{self._timestamp()}] {label}: {payload}", file=self.stdout, flush=True)
        if completed.returncode != 0:
            print(
                f"[{self._timestamp()}] {label}: dispatcher_exit={completed.returncode}",
                file=self.stderr,
                flush=True,
            )
            return False
        return True

    def run_supervisor(self) -> bool:
        script = self.config.supervisor_script
        if script is None or not script.is_file():
            return True
        if self.dry_run:
            return True

        env = self.config.build_subprocess_env()
        try:
            completed = self._run_cmd(
                [self.config.python_bin, str(script)],
                cwd=str(self.config.hermes_home),
                env=env,
                capture_output=True,
                text=True,
                timeout=self.config.command_timeout_seconds,
                check=False,
            )
        except subprocess.TimeoutExpired:
            print(
                f"[{self._timestamp()}] fleet-supervisor: timeout",
                file=self.stderr,
                flush=True,
            )
            return False
        except Exception as exc:
            print(
                f"[{self._timestamp()}] fleet-supervisor: error={exc.__class__.__name__}",
                file=self.stderr,
                flush=True,
            )
            return False

        if completed.returncode != 0:
            print(
                f"[{self._timestamp()}] fleet-supervisor: exit={completed.returncode}",
                file=self.stderr,
                flush=True,
            )
            return False
        return True

    def run_once(self, *, run_supervisor_now: bool = True) -> dict[str, Any]:
        agents = self.config.discover_agents()
        results: dict[str, bool] = {}
        for agent in agents:
            if self._stop_requested:
                break
            results[agent] = self.run_dispatch(agent)

        supervisor_ok = True
        if run_supervisor_now and not self._stop_requested:
            supervisor_ok = self.run_supervisor()

        return {
            "agents": agents,
            "results": results,
            "supervisor_ok": supervisor_ok,
        }

    def run_forever(self) -> None:
        next_supervisor = 0.0
        while not self._stop_requested:
            cycle_started = self._monotonic()
            now = cycle_started
            should_supervise = (
                self.config.supervisor_interval_seconds > 0 and now >= next_supervisor
            )
            self.run_once(run_supervisor_now=should_supervise)
            if should_supervise:
                next_supervisor = self._monotonic() + self.config.supervisor_interval_seconds

            if self._stop_requested:
                break
            elapsed = self._monotonic() - cycle_started
            delay = max(1.0, self.config.cycle_delay_seconds - elapsed)
            self._sleep(delay)


def render_systemd_unit(
    *,
    bridge_dir: Path,
    config_path: Path | None = None,
    description: str = "Hermes task dispatch pump (Pax / Voicerr)",
) -> str:
    launcher = (bridge_dir / "dispatch-pump.sh").resolve()
    env_lines = [
        f"Environment=PATH={Path.home() / '.local' / 'bin'}:/usr/local/bin:/usr/bin:/bin",
    ]
    if config_path is not None:
        env_lines.append(f"Environment=HERMES_DISPATCH_PUMP_CONFIG={config_path.resolve()}")
    env_block = "\n".join(env_lines)
    return (
        "[Unit]\n"
        f"Description={description}\n"
        "After=network-online.target\n"
        "\n"
        "[Service]\n"
        "Type=simple\n"
        f"WorkingDirectory={bridge_dir.resolve()}\n"
        f"{env_block}\n"
        f"ExecStart={launcher}\n"
        "Restart=always\n"
        "RestartSec=5\n"
        "TimeoutStopSec=10\n"
        "\n"
        "[Install]\n"
        "WantedBy=default.target\n"
    )


def _build_arg_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="hermes-dispatch-pump",
        description="Configurable Hermes task dispatch pump for Pax / Voicerr.",
    )
    parser.add_argument(
        "--config",
        type=str,
        default=None,
        help="Path to hermes-dispatch-pump YAML config file.",
    )
    parser.add_argument(
        "--once",
        action="store_true",
        help="Run a single bounded dispatch cycle and exit.",
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="Pass --dry-run to the dispatcher and skip mutating supervisor runs.",
    )
    parser.add_argument(
        "--check",
        action="store_true",
        help="Validate configuration, print resolved JSON summary, and exit.",
    )
    parser.add_argument(
        "--print-systemd",
        action="store_true",
        help="Print a rendered systemd user unit file for this installation and exit.",
    )
    return parser


def main(argv: list[str] | None = None) -> int:
    parser = _build_arg_parser()
    args = parser.parse_args(argv)

    config = DispatchPumpConfig.from_file_and_env(args.config)

    if args.print_systemd:
        bridge_dir = Path(__file__).resolve().parents[2]
        print(
            render_systemd_unit(
                bridge_dir=bridge_dir,
                config_path=config.config_source,
            ),
            end="",
        )
        return 0

    if args.check:
        print(json.dumps(config.to_check_dict(), indent=2))
        return 0

    runner = DispatchPumpRunner(config, dry_run=args.dry_run)

    def _handle_signal(_signum: int, _frame: Any) -> None:
        runner.request_stop()

    signal.signal(signal.SIGTERM, _handle_signal)
    signal.signal(signal.SIGINT, _handle_signal)

    if args.once:
        runner.run_once(run_supervisor_now=True)
        return 0

    runner.run_forever()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
