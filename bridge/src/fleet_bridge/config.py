from __future__ import annotations

import os
from dataclasses import dataclass, field
from pathlib import Path


@dataclass(frozen=True)
class BridgeConfig:
    host: str = "0.0.0.0"
    port: int = 8765
    bearer_token: str = ""
    workdir: str = ""
    hermes_bin: str = "hermes"
    hermes_session: str = "voice-router"
    hermes_doer_session: str = "voice-doer"
    hermes_run_budget_sec: int = 240
    agy_bin: str = "agy"
    agy_timeout_sec: int = 240
    agy_effort: str = "low"
    agy_skip_permissions: bool = False
    remote_ssh_host: str = ""
    remote_agent_name: str = "remote_hermes"
    remote_hermes_bin: str = "~/.local/bin/hermes"
    remote_agy_name: str = "agy_workstation"
    remote_agy_bin: str = ""
    remote_agy_workdir: str = ""
    remote_agy_skip_permissions: bool = False
    skill_dirs: tuple[tuple[str, Path], ...] = field(default_factory=tuple)
    heartbeat_interval_sec: int = 15
    max_job_history: int = 50
    enable_doer: bool = True
    enable_agy: bool = True
    extra_env_paths: tuple[str, ...] = field(default_factory=tuple)

    @classmethod
    def from_env(cls) -> "BridgeConfig":
        # Load local .env if present (without overriding existing env vars)
        _load_dotenv_if_present()

        default_workdir = str(Path(__file__).resolve().parents[3])
        bridge_root = Path(__file__).resolve().parents[2]
        hermes_profiles_dir = Path.home() / ".hermes" / "profiles" / "doer"

        raw_skill_dirs = os.environ.get("FLEET_SKILL_DIRS", "").strip()
        if raw_skill_dirs:
            parsed_skill_dirs = tuple(
                (Path(p).expanduser().parent.name or "custom", Path(p).expanduser())
                for p in raw_skill_dirs.split(":")
                if p.strip()
            )
        else:
            parsed_skill_dirs = (
                ("voice", bridge_root / "skills"),
                ("agents", Path.home() / ".agents" / "skills"),
                ("hermes", Path.home() / ".hermes" / "skills"),
            )

        return cls(
            host=os.environ.get("FLEET_BRIDGE_HOST", "0.0.0.0"),
            port=int(os.environ.get("FLEET_BRIDGE_PORT", "8765")),
            bearer_token=os.environ.get("FLEET_BEARER_TOKEN", "").strip(),
            workdir=os.environ.get("FLEET_WORKDIR", default_workdir),
            hermes_bin=os.environ.get("HERMES_BIN", "hermes"),
            hermes_session=os.environ.get("HERMES_VOICE_SESSION", "voice-router"),
            hermes_doer_session=os.environ.get("HERMES_DOER_SESSION", "voice-doer"),
            hermes_run_budget_sec=int(os.environ.get("HERMES_RUN_BUDGET_SEC", "240")),
            agy_bin=os.environ.get("AGY_BIN", "agy"),
            agy_timeout_sec=int(os.environ.get("AGY_TIMEOUT_SEC", "240")),
            agy_effort=os.environ.get("AGY_EFFORT", "low").strip(),
            agy_skip_permissions=os.environ.get("AGY_SKIP_PERMISSIONS", "0").lower()
            in ("1", "true", "yes"),
            remote_ssh_host=os.environ.get("FLEET_REMOTE_SSH_HOST", "").strip(),
            remote_agent_name=os.environ.get("FLEET_REMOTE_AGENT_NAME", "remote_hermes").strip()
            or "remote_hermes",
            remote_hermes_bin=os.environ.get(
                "FLEET_REMOTE_HERMES_BIN", "~/.local/bin/hermes"
            ).strip(),
            remote_agy_name=os.environ.get("FLEET_REMOTE_AGY_NAME", "agy_workstation").strip()
            or "agy_workstation",
            remote_agy_bin=os.environ.get("FLEET_REMOTE_AGY_BIN", "").strip(),
            remote_agy_workdir=os.environ.get("FLEET_REMOTE_AGY_WORKDIR", "").strip(),
            remote_agy_skip_permissions=os.environ.get(
                "FLEET_REMOTE_AGY_SKIP_PERMISSIONS",
                os.environ.get("AGY_SKIP_PERMISSIONS", "0"),
            ).lower()
            in ("1", "true", "yes"),
            skill_dirs=parsed_skill_dirs,
            heartbeat_interval_sec=int(os.environ.get("FLEET_HEARTBEAT_SEC", "15")),
            max_job_history=int(os.environ.get("FLEET_MAX_JOB_HISTORY", "50")),
            enable_doer=os.environ.get(
                "FLEET_ENABLE_DOER", "1" if hermes_profiles_dir.is_dir() else "0"
            ).lower()
            in ("1", "true", "yes"),
            enable_agy=os.environ.get("FLEET_ENABLE_AGY", "1").lower()
            in ("1", "true", "yes"),
        )


def _load_dotenv_if_present() -> None:
    candidates = [
        Path.cwd() / ".env",
        Path(__file__).resolve().parents[2] / ".env",
    ]
    for path in candidates:
        if not path.is_file():
            continue
        for raw_line in path.read_text(encoding="utf-8").splitlines():
            line = raw_line.strip()
            if not line or line.startswith("#") or "=" not in line:
                continue
            key, val = line.split("=", 1)
            key = key.strip()
            val = val.strip().strip('"').strip("'")
            if key and key not in os.environ:
                os.environ[key] = val
        break
