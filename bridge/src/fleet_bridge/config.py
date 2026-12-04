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
SAFE_AGENT_IDENTIFIER_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$")

LEGACY_SSH_ENV_VARS: tuple[str, ...] = (
    "FLEET_REMOTE_SSH_HOST",
    "FLEET_REMOTE_AGENT_NAME",
    "FLEET_REMOTE_HERMES_BIN",
    "FLEET_REMOTE_AGY_NAME",
    "FLEET_REMOTE_AGY_BIN",
    "FLEET_REMOTE_AGY_WORKDIR",
    "FLEET_REMOTE_AGY_SKIP_PERMISSIONS",
    "FLEET_REMOTE_AGY_AGENT",
    "FLEET_REMOTE_PROFILES",
    "FLEET_REMOTE_DISCOVER_PROFILES",
)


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


def validate_agent_identifier(value: str, *, kind: str = "identifier") -> str:
    """Validate a safe agent or Hermes profile identifier."""
    cleaned = str(value).strip()
    if not cleaned or not SAFE_AGENT_IDENTIFIER_RE.match(cleaned):
        raise ValueError(f"Invalid {kind}: {value!r}")
    return cleaned


@dataclass(frozen=True)
class LocalAgentSpec:
    """Definition for a local specialist agent (Hermes profile or local agy profile)."""

    name: str
    kind: str = "hermes"
    profile: str | None = None
    aliases: tuple[str, ...] = ()
    description: str = ""
    workdir: str = ""
    session_prefix: str | None = None
    rotate_daily: bool = True
    requires_approval: bool = False
    gateway_only: bool = False
    timeout_sec: int | None = None
    effort: str = ""
    skip_permissions: bool | None = None
    agy_agent: str = ""


_RESERVED_SHORT_ALIASES: frozenset[str] = frozenset(
    {"hermes", "agy", "doer", "worker", "default"}
)


def _attach_unambiguous_short_aliases(
    specs: list[LocalAgentSpec],
) -> tuple[LocalAgentSpec, ...]:
    """Add unambiguous first-segment short aliases (e.g. 'alice' -> 'alice-ops')."""
    canonical_names = {s.name.lower() for s in specs} | _RESERVED_SHORT_ALIASES
    explicit_aliases = {a.lower() for s in specs for a in s.aliases}
    first_token_counts: dict[str, int] = {}
    candidates: dict[int, str] = {}

    for idx, spec in enumerate(specs):
        parts = re.split(r"[-_]", spec.name)
        if len(parts) < 2:
            continue
        short = parts[0].strip().lower()
        if len(short) < 2 or not SAFE_AGENT_IDENTIFIER_RE.match(short):
            continue
        first_token_counts[short] = first_token_counts.get(short, 0) + 1
        candidates[idx] = short

    result: list[LocalAgentSpec] = []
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
                LocalAgentSpec(
                    name=spec.name,
                    kind=spec.kind,
                    profile=spec.profile,
                    aliases=merged_aliases,
                    description=spec.description,
                    workdir=spec.workdir,
                    session_prefix=spec.session_prefix,
                    rotate_daily=spec.rotate_daily,
                    requires_approval=spec.requires_approval,
                    gateway_only=spec.gateway_only,
                    timeout_sec=spec.timeout_sec,
                    effort=spec.effort,
                    skip_permissions=spec.skip_permissions,
                    agy_agent=spec.agy_agent,
                )
            )
        else:
            result.append(spec)
    return tuple(result)


def parse_local_profiles_env(raw: str) -> tuple[LocalAgentSpec, ...]:
    """Parse FLEET_LOCAL_PROFILES env var into LocalAgentSpec entries.

    Supports comma-separated local Hermes profile names or 'alias=profile' / 'alias:profile' pairs:
      FLEET_LOCAL_PROFILES="alice-ops,bob-research,dave"
      FLEET_LOCAL_PROFILES="alice=alice-ops,carol=carol-review"
    """
    specs: list[LocalAgentSpec] = []
    for token in (raw or "").split(","):
        item = token.strip()
        if not item:
            continue
        explicit_alias: str | None = None
        if "=" in item:
            alias_part, profile_part = item.split("=", 1)
            explicit_alias = validate_agent_identifier(alias_part, kind="agent alias").lower()
            profile = validate_agent_identifier(profile_part, kind="Hermes profile")
        elif ":" in item:
            alias_part, profile_part = item.split(":", 1)
            explicit_alias = validate_agent_identifier(alias_part, kind="agent alias").lower()
            profile = validate_agent_identifier(profile_part, kind="Hermes profile")
        else:
            profile = validate_agent_identifier(item, kind="Hermes profile")

        aliases = (explicit_alias,) if explicit_alias and explicit_alias != profile.lower() else ()
        specs.append(
            LocalAgentSpec(
                name=profile,
                kind="hermes",
                profile=profile,
                aliases=aliases,
            )
        )
    return _attach_unambiguous_short_aliases(specs)


def load_local_agents_file(path: Path) -> tuple[LocalAgentSpec, ...]:
    """Load structured local fleet agent definitions from a JSON file (zero SSH).

    Legacy entries specifying ``ssh_host`` (or ``kind`` set to ``remote_hermes`` /
    ``remote_agy``) are skipped with a clear deprecation warning instead of failing startup.
    """
    payload = json.loads(path.read_text(encoding="utf-8"))
    if isinstance(payload, dict):
        raw_agents = payload.get("agents", [])
    elif isinstance(payload, list):
        raw_agents = payload
    else:
        raise ValueError(f"Expected JSON object with 'agents' list or JSON array in {path}")

    if not isinstance(raw_agents, list):
        raise ValueError(f"'agents' in {path} must be a JSON array")

    specs: list[LocalAgentSpec] = []
    for entry in raw_agents:
        if not isinstance(entry, dict):
            raise ValueError(f"Each local agent entry in {path} must be a JSON object")
        if entry.get("enabled", True) is False:
            continue

        raw_kind = str(entry.get("kind") or "hermes").strip().lower()
        legacy_ssh_host = str(entry.get("ssh_host") or "").strip()
        if legacy_ssh_host or raw_kind in ("remote_hermes", "remote_agy"):
            entry_label = entry.get("name") or entry.get("profile") or "<unnamed>"
            logger.warning(
                "Skipping deprecated SSH relay agent %r in %s (ssh_host=%r, kind=%r). "
                "SSH relay routing has been removed — run `pax-fleet-bridge` directly on that "
                "workstation and pair it with Pax via `pax-bridge pair`.",
                entry_label,
                path,
                legacy_ssh_host,
                raw_kind,
            )
            continue

        if raw_kind not in ("hermes", "agy"):
            raise ValueError(f"Unsupported local agent kind {raw_kind!r} in {path}; expected 'hermes' or 'agy'")

        raw_name = entry.get("name") or entry.get("profile")
        if not raw_name:
            raise ValueError(f"Local agent entry in {path} requires 'name' or 'profile'")
        name = validate_agent_identifier(str(raw_name), kind="agent name")

        if raw_kind == "hermes":
            if "profile" in entry:
                raw_profile = entry["profile"]
                profile = (
                    validate_agent_identifier(str(raw_profile), kind="Hermes profile")
                    if raw_profile not in (None, "")
                    else None
                )
            else:
                profile = name
        else:
            raw_profile = entry.get("profile")
            profile = (
                validate_agent_identifier(str(raw_profile), kind="agent profile")
                if raw_profile not in (None, "")
                else None
            )

        raw_aliases = entry.get("aliases") or []
        if isinstance(raw_aliases, str):
            raw_aliases = [raw_aliases]
        aliases_list: list[str] = []
        for a in raw_aliases:
            cleaned_alias = validate_agent_identifier(str(a), kind="agent alias").lower()
            if cleaned_alias != name.lower() and cleaned_alias not in aliases_list:
                aliases_list.append(cleaned_alias)

        if entry.get("remote_bin") or entry.get("remote_hermes_bin"):
            logger.warning(
                "Ignoring deprecated remote_bin/remote_hermes_bin field on local agent %r in %s.",
                name,
                path,
            )

        description = str(entry.get("description") or "").strip()
        workdir = str(entry.get("workdir") or "").strip()

        raw_session = entry.get("session_prefix")
        session_prefix = (
            validate_agent_identifier(str(raw_session), kind="session prefix")
            if raw_session not in (None, "")
            else None
        )
        rotate_daily = bool(entry.get("rotate_daily", True))
        requires_approval = bool(entry.get("requires_approval", False))
        gateway_only = bool(entry.get("gateway_only", False))
        raw_timeout = entry.get("timeout_sec")
        timeout_sec = int(raw_timeout) if raw_timeout is not None else None
        effort = str(entry.get("effort") or "").strip().lower()
        raw_skip_perms = entry.get("skip_permissions")
        skip_permissions = bool(raw_skip_perms) if isinstance(raw_skip_perms, bool) else None
        agy_agent = str(entry.get("agent") or entry.get("agy_agent") or "").strip()

        specs.append(
            LocalAgentSpec(
                name=name,
                kind=raw_kind,
                profile=profile,
                aliases=tuple(aliases_list),
                description=description,
                workdir=workdir,
                session_prefix=session_prefix,
                rotate_daily=rotate_daily,
                requires_approval=requires_approval,
                gateway_only=gateway_only,
                timeout_sec=timeout_sec,
                effort=effort,
                skip_permissions=skip_permissions,
                agy_agent=agy_agent,
            )
        )
    return _attach_unambiguous_short_aliases(specs)


def merge_local_agent_specs(*groups: tuple[LocalAgentSpec, ...]) -> tuple[LocalAgentSpec, ...]:
    """Merge multiple LocalAgentSpec groups, keeping the first definition per lowercase name."""
    merged: list[LocalAgentSpec] = []
    seen: set[str] = set()
    for group in groups:
        for spec in group:
            key = spec.name.lower()
            if key in seen:
                continue
            seen.add(key)
            merged.append(spec)
    return _attach_unambiguous_short_aliases(merged)


def _warn_legacy_ssh_env_vars() -> list[str]:
    """Detect and warn on deprecated FLEET_REMOTE_* SSH relay environment variables."""
    present = [var for var in LEGACY_SSH_ENV_VARS if os.environ.get(var, "").strip()]
    if present:
        logger.warning(
            "Deprecated SSH relay environment variable(s) detected and ignored: %s. "
            "Pax now uses direct multi-bridge connections with zero SSH relays. "
            "Run `pax-fleet-bridge` directly on each workstation and pair it via `pax-bridge pair`, "
            "and use `FLEET_LOCAL_PROFILES`, `FLEET_DISCOVER_LOCAL_PROFILES=1`, or local `fleet_agents.json` "
            "for local specialist profiles.",
            ", ".join(present),
        )
    return present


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
    fleet_agents_file: Path | None = None
    local_agents: tuple[LocalAgentSpec, ...] = field(default_factory=tuple)
    discover_local_profiles: bool = False
    skill_dirs: tuple[tuple[str, Path], ...] = field(default_factory=tuple)
    mcp_servers_file: Path | None = None
    data_dir: Path | None = None
    captures_dir: Path | None = None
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
    oauth_enabled: bool = False
    oauth_public_url: str = ""
    oauth_access_ttl_sec: int = 3600
    oauth_refresh_ttl_sec: int = 2592000
    oauth_allow_dcr: bool = True
    oauth_allow_cimd: bool = True
    extra_env_paths: tuple[str, ...] = field(default_factory=tuple)

    @classmethod
    def from_env(cls, *, load_dotenv: bool = True) -> "BridgeConfig":
        # Load local .env if present (without overriding existing env vars)
        if load_dotenv:
            _load_dotenv_if_present()

        _warn_legacy_ssh_env_vars()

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

        raw_captures_dir = os.environ.get("FLEET_CAPTURES_DIR", "").strip()
        captures_dir: Path | None = (
            Path(raw_captures_dir).expanduser() if raw_captures_dir else None
        )

        default_host = "127.0.0.1" if termux else "0.0.0.0"
        agy_bin = os.environ.get("AGY_BIN", "agy")
        default_enable_agy = "1" if (not termux or shutil.which(agy_bin)) else "0"

        raw_agents_file = os.environ.get("FLEET_AGENTS_FILE", "").strip()
        if raw_agents_file:
            fleet_agents_file: Path | None = Path(raw_agents_file).expanduser()
        else:
            default_agents_file = bridge_root / "fleet_agents.json"
            fleet_agents_file = default_agents_file if default_agents_file.is_file() else None

        file_specs: tuple[LocalAgentSpec, ...] = ()
        if fleet_agents_file is not None and fleet_agents_file.is_file():
            try:
                file_specs = load_local_agents_file(fleet_agents_file)
            except Exception as exc:
                logger.warning("Failed to load %s: %s", fleet_agents_file, exc)

        env_profiles_raw = os.environ.get("FLEET_LOCAL_PROFILES", "").strip()
        env_specs: tuple[LocalAgentSpec, ...] = ()
        if env_profiles_raw:
            try:
                env_specs = parse_local_profiles_env(env_profiles_raw)
            except Exception as exc:
                logger.warning("Failed to parse FLEET_LOCAL_PROFILES: %s", exc)

        local_agents = merge_local_agent_specs(file_specs, env_specs)
        raw_discover_local = (
            os.environ.get("FLEET_DISCOVER_LOCAL_PROFILES")
            if "FLEET_DISCOVER_LOCAL_PROFILES" in os.environ
            else os.environ.get("FLEET_LOCAL_DISCOVER_PROFILES", "0")
        )
        discover_local_profiles = (raw_discover_local or "0").strip().lower() in (
            "1",
            "true",
            "yes",
        )

        bearer_token = os.environ.get("FLEET_BEARER_TOKEN", "").strip()
        raw_update_channel = os.environ.get("FLEET_UPDATE_CHANNEL", "main").strip().lower()
        update_channel = raw_update_channel if raw_update_channel in ("main", "stable") else "main"
        raw_allow_legacy = os.environ.get("FLEET_ALLOW_LEGACY_BEARER", "").strip().lower()
        if raw_allow_legacy:
            allow_legacy_bearer = raw_allow_legacy in ("1", "true", "yes")
        else:
            allow_legacy_bearer = bool(bearer_token)

        raw_oauth_enabled = (
            os.environ.get("FLEET_OAUTH_ENABLED")
            or os.environ.get("PAX_OAUTH_ENABLED")
            or "0"
        ).strip().lower()
        oauth_enabled = raw_oauth_enabled in ("1", "true", "yes")
        oauth_public_url = (
            os.environ.get("FLEET_OAUTH_PUBLIC_URL")
            or os.environ.get("PAX_OAUTH_PUBLIC_URL")
            or ""
        ).strip()
        oauth_access_ttl_sec = max(
            300, min(86400, int(os.environ.get("FLEET_OAUTH_ACCESS_TTL_SEC", "3600")))
        )
        oauth_refresh_ttl_sec = max(
            3600, min(7776000, int(os.environ.get("FLEET_OAUTH_REFRESH_TTL_SEC", "2592000")))
        )
        oauth_allow_dcr = os.environ.get("FLEET_OAUTH_ALLOW_DCR", "1").strip().lower() in (
            "1",
            "true",
            "yes",
        )
        oauth_allow_cimd = os.environ.get("FLEET_OAUTH_ALLOW_CIMD", "1").strip().lower() in (
            "1",
            "true",
            "yes",
        )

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
            fleet_agents_file=fleet_agents_file,
            local_agents=local_agents,
            discover_local_profiles=discover_local_profiles,
            skill_dirs=parsed_skill_dirs,
            mcp_servers_file=mcp_servers_file,
            data_dir=data_dir,
            captures_dir=captures_dir,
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
            oauth_enabled=oauth_enabled,
            oauth_public_url=oauth_public_url,
            oauth_access_ttl_sec=oauth_access_ttl_sec,
            oauth_refresh_ttl_sec=oauth_refresh_ttl_sec,
            oauth_allow_dcr=oauth_allow_dcr,
            oauth_allow_cimd=oauth_allow_cimd,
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
