from __future__ import annotations

import json
import logging
import os
import re
import shutil
from dataclasses import dataclass, field
from pathlib import Path

logger = logging.getLogger(__name__)

TERMUX_PREFIX = "/data/data/com.termux/files/usr"
TERMUX_DEPRECATION_WARNING = (
    "DEPRECATION WARNING: Termux-on-Android bridge hosting is deprecated and no longer "
    "actively maintained. Migrate to a per-workstation / server pax-fleet-bridge paired "
    "over Ed25519 QR onboarding; standard Linux/macOS loopback (127.0.0.1:8765) remains "
    "supported for local development and tests."
)
SAFE_REMOTE_IDENTIFIER_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$")


def is_termux() -> bool:
    """Return True when running inside a Termux Android environment."""
    if os.environ.get("TERMUX_VERSION"):
        return True
    prefix = os.environ.get("PREFIX", "")
    return prefix == TERMUX_PREFIX or prefix.startswith(TERMUX_PREFIX + "/")


def warn_if_termux_deprecated(termux_mode: bool | None = None) -> bool:
    """Emit a deprecation warning when Termux-on-Android hosting is detected."""
    detected = is_termux() if termux_mode is None else (bool(termux_mode) or is_termux())
    if detected:
        logger.warning("%s", TERMUX_DEPRECATION_WARNING)
    return detected


def validate_remote_identifier(value: str, *, kind: str = "identifier") -> str:
    """Validate a safe agent or Hermes profile identifier."""
    cleaned = str(value).strip()
    if not cleaned or not SAFE_REMOTE_IDENTIFIER_RE.match(cleaned):
        raise ValueError(f"Invalid {kind}: {value!r}")
    return cleaned


@dataclass(frozen=True)
class RemoteAgentSpec:
    name: str
    profile: str | None = None
    ssh_host: str = ""
    remote_bin: str = ""
    aliases: tuple[str, ...] = ()
    description: str = ""
    workdir: str = ""
    session_prefix: str | None = None
    rotate_daily: bool = True
    requires_approval: bool = False
    gateway_only: bool = False
    timeout_sec: int | None = None


def _attach_unambiguous_short_aliases(
    specs: list[RemoteAgentSpec],
) -> tuple[RemoteAgentSpec, ...]:
    """Add unambiguous first-segment short aliases (e.g. 'alice' -> 'alice-ops')."""
    canonical_names = {s.name.lower() for s in specs}
    explicit_aliases = {a.lower() for s in specs for a in s.aliases}
    first_token_counts: dict[str, int] = {}
    candidates: dict[int, str] = {}

    for idx, spec in enumerate(specs):
        parts = re.split(r"[-_]", spec.name)
        if len(parts) < 2:
            continue
        short = parts[0].strip().lower()
        if len(short) < 2 or not SAFE_REMOTE_IDENTIFIER_RE.match(short):
            continue
        first_token_counts[short] = first_token_counts.get(short, 0) + 1
        candidates[idx] = short

    result: list[RemoteAgentSpec] = []
    for idx, spec in enumerate(specs):
        short = candidates.get(idx)
        if (
            short
            and first_token_counts.get(short, 0) == 1
            and short not in canonical_names
            and short not in explicit_aliases
        ):
            merged_aliases = tuple(dict.fromkeys([*spec.aliases, short]))
            result.append(
                RemoteAgentSpec(
                    name=spec.name,
                    profile=spec.profile,
                    ssh_host=spec.ssh_host,
                    remote_bin=spec.remote_bin,
                    aliases=merged_aliases,
                    description=spec.description,
                    workdir=spec.workdir,
                    session_prefix=spec.session_prefix,
                    rotate_daily=spec.rotate_daily,
                    requires_approval=spec.requires_approval,
                    gateway_only=spec.gateway_only,
                    timeout_sec=spec.timeout_sec,
                )
            )
        else:
            result.append(spec)
    return tuple(result)


def parse_remote_profiles_env(
    raw: str,
    *,
    default_ssh_host: str = "",
    default_remote_bin: str = "~/.local/bin/hermes",
) -> tuple[RemoteAgentSpec, ...]:
    """Parse FLEET_REMOTE_PROFILES env var into RemoteAgentSpec entries.

    Supports comma-separated profile names or 'alias=profile' / 'alias:profile' pairs:
      FLEET_REMOTE_PROFILES="alice-ops,bob-research,dave"
      FLEET_REMOTE_PROFILES="alice=alice-ops,carol=carol-review"
    """
    specs: list[RemoteAgentSpec] = []
    for token in (raw or "").split(","):
        item = token.strip()
        if not item:
            continue
        explicit_alias: str | None = None
        if "=" in item:
            alias_part, profile_part = item.split("=", 1)
            explicit_alias = validate_remote_identifier(alias_part, kind="agent alias").lower()
            profile = validate_remote_identifier(profile_part, kind="Hermes profile")
        elif ":" in item:
            alias_part, profile_part = item.split(":", 1)
            explicit_alias = validate_remote_identifier(alias_part, kind="agent alias").lower()
            profile = validate_remote_identifier(profile_part, kind="Hermes profile")
        else:
            profile = validate_remote_identifier(item, kind="Hermes profile")

        aliases = (explicit_alias,) if explicit_alias and explicit_alias != profile.lower() else ()
        specs.append(
            RemoteAgentSpec(
                name=profile,
                profile=profile,
                ssh_host=default_ssh_host,
                remote_bin=default_remote_bin,
                aliases=aliases,
            )
        )
    return _attach_unambiguous_short_aliases(specs)


def load_remote_agents_file(
    path: Path,
    *,
    default_ssh_host: str = "",
    default_remote_bin: str = "~/.local/bin/hermes",
) -> tuple[RemoteAgentSpec, ...]:
    """Load structured remote fleet agent definitions from a JSON file."""
    payload = json.loads(path.read_text(encoding="utf-8"))
    if isinstance(payload, dict):
        raw_agents = payload.get("agents", [])
    elif isinstance(payload, list):
        raw_agents = payload
    else:
        raise ValueError(f"Expected JSON object with 'agents' list or JSON array in {path}")

    if not isinstance(raw_agents, list):
        raise ValueError(f"'agents' in {path} must be a JSON array")

    specs: list[RemoteAgentSpec] = []
    for entry in raw_agents:
        if not isinstance(entry, dict):
            raise ValueError(f"Each remote agent entry in {path} must be a JSON object")
        if entry.get("enabled", True) is False:
            continue

        raw_name = entry.get("name") or entry.get("profile")
        if not raw_name:
            raise ValueError(f"Remote agent entry in {path} requires 'name' or 'profile'")
        name = validate_remote_identifier(str(raw_name), kind="agent name")

        if "profile" in entry:
            raw_profile = entry["profile"]
            profile = (
                validate_remote_identifier(str(raw_profile), kind="Hermes profile")
                if raw_profile not in (None, "")
                else None
            )
        else:
            profile = name

        raw_aliases = entry.get("aliases") or []
        if isinstance(raw_aliases, str):
            raw_aliases = [raw_aliases]
        aliases_list: list[str] = []
        for a in raw_aliases:
            cleaned_alias = validate_remote_identifier(str(a), kind="agent alias").lower()
            if cleaned_alias != name.lower() and cleaned_alias not in aliases_list:
                aliases_list.append(cleaned_alias)

        ssh_host = str(entry.get("ssh_host") or default_ssh_host).strip()
        remote_bin = str(
            entry.get("remote_bin") or entry.get("remote_hermes_bin") or default_remote_bin
        ).strip()
        description = str(entry.get("description") or "").strip()
        workdir = str(entry.get("workdir") or "").strip()

        raw_session = entry.get("session_prefix")
        session_prefix = (
            validate_remote_identifier(str(raw_session), kind="session prefix")
            if raw_session not in (None, "")
            else None
        )
        rotate_daily = bool(entry.get("rotate_daily", True))
        requires_approval = bool(entry.get("requires_approval", False))
        gateway_only = bool(entry.get("gateway_only", False))
        raw_timeout = entry.get("timeout_sec")
        timeout_sec = int(raw_timeout) if raw_timeout is not None else None

        specs.append(
            RemoteAgentSpec(
                name=name,
                profile=profile,
                ssh_host=ssh_host,
                remote_bin=remote_bin,
                aliases=tuple(aliases_list),
                description=description,
                workdir=workdir,
                session_prefix=session_prefix,
                rotate_daily=rotate_daily,
                requires_approval=requires_approval,
                gateway_only=gateway_only,
                timeout_sec=timeout_sec,
            )
        )
    return _attach_unambiguous_short_aliases(specs)


def merge_remote_agent_specs(*groups: tuple[RemoteAgentSpec, ...]) -> tuple[RemoteAgentSpec, ...]:
    """Merge multiple RemoteAgentSpec groups, keeping the first definition per lowercase name."""
    merged: list[RemoteAgentSpec] = []
    seen: set[str] = set()
    for group in groups:
        for spec in group:
            key = spec.name.lower()
            if key in seen:
                continue
            seen.add(key)
            merged.append(spec)
    return _attach_unambiguous_short_aliases(merged)


@dataclass(frozen=True)
class BridgeConfig:
    host: str = "0.0.0.0"
    port: int = 8765
    bearer_token: str = ""
    allow_legacy_bearer: bool = True
    bridge_name: str = ""
    public_url: str = ""
    workdir: str = ""
    hermes_bin: str = "hermes"
    hermes_session: str = "voice-router"
    hermes_doer_session: str = "voice-doer"
    hermes_rotate_daily: bool = True
    hermes_run_budget_sec: int = 240
    context_namespace: str = "default"
    memory_chars: int = 3200
    agy_bin: str = "agy"
    agy_timeout_sec: int = 240
    agy_effort: str = "low"
    agy_skip_permissions: bool = False
    agy_agent: str = ""
    remote_ssh_host: str = ""
    remote_agent_name: str = "remote_hermes"
    remote_hermes_bin: str = "~/.local/bin/hermes"
    remote_agy_name: str = "agy_workstation"
    remote_agy_bin: str = ""
    remote_agy_workdir: str = ""
    remote_agy_skip_permissions: bool = False
    remote_agy_agent: str = ""
    fleet_agents_file: Path | None = None
    remote_agents: tuple[RemoteAgentSpec, ...] = field(default_factory=tuple)
    remote_discover_profiles: bool = False
    skill_dirs: tuple[tuple[str, Path], ...] = field(default_factory=tuple)
    mcp_servers_file: Path | None = None
    data_dir: Path | None = None
    termux_mode: bool = False
    heartbeat_interval_sec: int = 15
    max_job_history: int = 50
    room_disconnect_grace_sec: float = 120.0
    room_idle_ttl_sec: float = 900.0
    enable_doer: bool = True
    enable_agy: bool = True
    gemini_api_key: str = ""
    voice_preview_model: str = "gemini-2.5-flash-preview-tts"
    voice_preview_text: str = ""
    update_channel: str = "main"
    extra_env_paths: tuple[str, ...] = field(default_factory=tuple)

    @classmethod
    def from_env(cls, *, load_dotenv: bool = True) -> "BridgeConfig":
        # Load local .env if present (without overriding existing env vars)
        if load_dotenv:
            _load_dotenv_if_present()

        termux = is_termux()
        if termux:
            warn_if_termux_deprecated(True)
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

        raw_mcp_file = os.environ.get("FLEET_MCP_SERVERS_FILE", "").strip()
        if raw_mcp_file:
            mcp_servers_file: Path | None = Path(raw_mcp_file).expanduser()
        else:
            default_mcp_file = bridge_root / "mcp_servers.json"
            mcp_servers_file = default_mcp_file if default_mcp_file.is_file() else None

        raw_data_dir = os.environ.get("FLEET_DATA_DIR", "").strip()
        data_dir = (
            Path(raw_data_dir).expanduser()
            if raw_data_dir
            else resolve_default_data_dir()
        )

        default_host = "127.0.0.1" if termux else "0.0.0.0"
        agy_bin = os.environ.get("AGY_BIN", "agy")
        default_enable_agy = "1" if (not termux or shutil.which(agy_bin)) else "0"

        remote_ssh_host = os.environ.get("FLEET_REMOTE_SSH_HOST", "").strip()
        remote_hermes_bin = os.environ.get(
            "FLEET_REMOTE_HERMES_BIN", "~/.local/bin/hermes"
        ).strip()

        raw_agents_file = os.environ.get("FLEET_AGENTS_FILE", "").strip()
        if raw_agents_file:
            fleet_agents_file: Path | None = Path(raw_agents_file).expanduser()
        else:
            default_agents_file = bridge_root / "fleet_agents.json"
            fleet_agents_file = default_agents_file if default_agents_file.is_file() else None

        file_specs: tuple[RemoteAgentSpec, ...] = ()
        if fleet_agents_file is not None and fleet_agents_file.is_file():
            try:
                file_specs = load_remote_agents_file(
                    fleet_agents_file,
                    default_ssh_host=remote_ssh_host,
                    default_remote_bin=remote_hermes_bin,
                )
            except Exception as exc:
                logger.warning("Failed to load %s: %s", fleet_agents_file, exc)

        env_profiles_raw = os.environ.get("FLEET_REMOTE_PROFILES", "").strip()
        env_specs: tuple[RemoteAgentSpec, ...] = ()
        if env_profiles_raw:
            try:
                env_specs = parse_remote_profiles_env(
                    env_profiles_raw,
                    default_ssh_host=remote_ssh_host,
                    default_remote_bin=remote_hermes_bin,
                )
            except Exception as exc:
                logger.warning("Failed to parse FLEET_REMOTE_PROFILES: %s", exc)

        remote_agents = merge_remote_agent_specs(file_specs, env_specs)
        remote_discover_profiles = os.environ.get(
            "FLEET_REMOTE_DISCOVER_PROFILES", "0"
        ).lower() in ("1", "true", "yes")

        bearer_token = os.environ.get("FLEET_BEARER_TOKEN", "").strip()
        raw_update_channel = os.environ.get("FLEET_UPDATE_CHANNEL", "main").strip().lower()
        update_channel = raw_update_channel if raw_update_channel in ("main", "stable") else "main"
        raw_allow_legacy = os.environ.get("FLEET_ALLOW_LEGACY_BEARER", "").strip().lower()
        if raw_allow_legacy:
            allow_legacy_bearer = raw_allow_legacy in ("1", "true", "yes")
        else:
            allow_legacy_bearer = bool(bearer_token)

        return cls(
            host=os.environ.get("FLEET_BRIDGE_HOST", default_host),
            port=int(os.environ.get("FLEET_BRIDGE_PORT", "8765")),
            bearer_token=bearer_token,
            allow_legacy_bearer=allow_legacy_bearer,
            bridge_name=(
                os.environ.get("FLEET_BRIDGE_NAME")
                or os.environ.get("PAX_BRIDGE_NAME")
                or ""
            ).strip(),
            public_url=(
                os.environ.get("FLEET_PUBLIC_URL")
                or os.environ.get("PAX_PUBLIC_URL")
                or ""
            ).strip(),
            workdir=os.environ.get("FLEET_WORKDIR", default_workdir),
            hermes_bin=os.environ.get("HERMES_BIN", "hermes"),
            hermes_session=os.environ.get("HERMES_VOICE_SESSION", "voice-router"),
            hermes_doer_session=os.environ.get("HERMES_DOER_SESSION", "voice-doer"),
            hermes_rotate_daily=os.environ.get("HERMES_ROTATE_DAILY", "1").lower()
            in ("1", "true", "yes"),
            hermes_run_budget_sec=int(os.environ.get("HERMES_RUN_BUDGET_SEC", "240")),
            context_namespace=os.environ.get("FLEET_CONTEXT_NAMESPACE", "default").strip()
            or "default",
            memory_chars=max(1, min(16384, int(os.environ.get("FLEET_MEMORY_CHARS", "3200")))),
            agy_bin=agy_bin,
            agy_timeout_sec=int(os.environ.get("AGY_TIMEOUT_SEC", "240")),
            agy_effort=os.environ.get("AGY_EFFORT", "low").strip(),
            agy_skip_permissions=os.environ.get("AGY_SKIP_PERMISSIONS", "0").lower()
            in ("1", "true", "yes"),
            agy_agent=os.environ.get("AGY_AGENT", "").strip(),
            remote_ssh_host=remote_ssh_host,
            remote_agent_name=os.environ.get("FLEET_REMOTE_AGENT_NAME", "remote_hermes").strip()
            or "remote_hermes",
            remote_hermes_bin=remote_hermes_bin,
            remote_agy_name=os.environ.get("FLEET_REMOTE_AGY_NAME", "agy_workstation").strip()
            or "agy_workstation",
            remote_agy_bin=os.environ.get("FLEET_REMOTE_AGY_BIN", "").strip(),
            remote_agy_workdir=os.environ.get("FLEET_REMOTE_AGY_WORKDIR", "").strip(),
            remote_agy_skip_permissions=os.environ.get(
                "FLEET_REMOTE_AGY_SKIP_PERMISSIONS",
                os.environ.get("AGY_SKIP_PERMISSIONS", "0"),
            ).lower()
            in ("1", "true", "yes"),
            remote_agy_agent=os.environ.get("FLEET_REMOTE_AGY_AGENT", "").strip(),
            fleet_agents_file=fleet_agents_file,
            remote_agents=remote_agents,
            remote_discover_profiles=remote_discover_profiles,
            skill_dirs=parsed_skill_dirs,
            mcp_servers_file=mcp_servers_file,
            data_dir=data_dir,
            termux_mode=termux,
            heartbeat_interval_sec=int(os.environ.get("FLEET_HEARTBEAT_SEC", "15")),
            max_job_history=int(os.environ.get("FLEET_MAX_JOB_HISTORY", "50")),
            room_disconnect_grace_sec=max(
                0.0, float(os.environ.get("FLEET_ROOM_DISCONNECT_GRACE_SEC", "120"))
            ),
            room_idle_ttl_sec=max(
                0.0, float(os.environ.get("FLEET_ROOM_IDLE_TTL_SEC", "900"))
            ),
            enable_doer=os.environ.get(
                "FLEET_ENABLE_DOER", "1" if hermes_profiles_dir.is_dir() else "0"
            ).lower()
            in ("1", "true", "yes"),
            enable_agy=os.environ.get("FLEET_ENABLE_AGY", default_enable_agy).lower()
            in ("1", "true", "yes"),
            gemini_api_key=(
                os.environ.get("GEMINI_API_KEY")
                or os.environ.get("GOOGLE_API_KEY")
                or ""
            ).strip(),
            voice_preview_model=os.environ.get(
                "FLEET_VOICE_PREVIEW_MODEL", "gemini-2.5-flash-preview-tts"
            ).strip()
            or "gemini-2.5-flash-preview-tts",
            voice_preview_text=os.environ.get("FLEET_VOICE_PREVIEW_TEXT", "").strip(),
            update_channel=update_channel,
        )


def resolve_default_data_dir(home: Path | None = None) -> Path:
    """Resolve default bridge data dir (`~/.local/share/pax`), preserving existing legacy `~/.local/share/voicerr`."""
    base = (home or Path.home()) / ".local" / "share"
    pax_dir = base / "pax"
    legacy_dir = base / "voicerr"
    if not pax_dir.exists() and legacy_dir.is_dir():
        try:
            if (legacy_dir / "memory.sqlite3").is_file() or any(legacy_dir.iterdir()):
                logger.info("Preserving existing legacy bridge data directory: %s", legacy_dir)
                return legacy_dir
        except OSError:
            pass
    return pax_dir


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
