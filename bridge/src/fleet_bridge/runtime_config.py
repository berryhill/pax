from __future__ import annotations

import json
import logging
import math
import os
import re
import threading
import uuid
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Any, Literal

from .config import (
    BridgeConfig,
    RemoteAgentSpec,
    _attach_unambiguous_short_aliases,
    validate_remote_identifier,
)

logger = logging.getLogger(__name__)

RUNTIME_CONFIG_FILENAME = "runtime_config.json"
RUNTIME_CONFIG_VERSION = 1

# Strict hostname / SSH alias validator: no whitespace, no shell metacharacters, cannot start with '-'
SAFE_SSH_HOST_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9@._-]{0,127}$")
SAFE_MODEL_NAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._:/-]{0,127}$")
CONTROL_CHAR_RE = re.compile(r"[\x00-\x1f\x7f]")

# Tier 0 keys are immutable/bootstrap/secret and must NEVER be read in plaintext or written via voice/MCP/REST.
TIER_0_KEYS: frozenset[str] = frozenset(
    {
        "bearer_token",
        "allow_legacy_bearer",
        "gemini_api_key",
        "host",
        "port",
        "data_dir",
        "workdir",
        "hermes_bin",
        "agy_bin",
        "remote_hermes_bin",
        "remote_agy_bin",
        "skill_dirs",
        "mcp_servers_file",
        "fleet_agents_file",
    }
)


class ConfigValidationError(ValueError):
    """Raised when a dynamic configuration read/write violates schema or security boundaries."""


@dataclass(frozen=True)
class ConfigFieldSpec:
    key: str
    value_type: Literal["int", "float", "bool", "enum", "str"]
    tier: Literal[1, 2]
    description: str
    min_value: int | float | None = None
    max_value: int | float | None = None
    choices: tuple[str, ...] = ()
    max_length: int | None = None
    allow_empty: bool = True
    pattern: re.Pattern[str] | None = None

    def validate(self, value: Any) -> Any:
        if self.value_type == "bool":
            if not isinstance(value, bool):
                raise ConfigValidationError(f"'{self.key}' must be a boolean.")
            return value

        if self.value_type == "int":
            if isinstance(value, bool) or not isinstance(value, int):
                raise ConfigValidationError(f"'{self.key}' must be an integer.")
            if self.min_value is not None and value < self.min_value:
                raise ConfigValidationError(
                    f"'{self.key}' must be >= {self.min_value} (got {value})."
                )
            if self.max_value is not None and value > self.max_value:
                raise ConfigValidationError(
                    f"'{self.key}' must be <= {self.max_value} (got {value})."
                )
            return value

        if self.value_type == "float":
            if isinstance(value, bool) or not isinstance(value, (int, float)):
                raise ConfigValidationError(f"'{self.key}' must be a number.")
            fval = float(value)
            if not math.isfinite(fval):
                raise ConfigValidationError(f"'{self.key}' must be a finite number.")
            if self.min_value is not None and fval < float(self.min_value):
                raise ConfigValidationError(
                    f"'{self.key}' must be >= {self.min_value} (got {fval})."
                )
            if self.max_value is not None and fval > float(self.max_value):
                raise ConfigValidationError(
                    f"'{self.key}' must be <= {self.max_value} (got {fval})."
                )
            return fval

        if self.value_type == "enum":
            if not isinstance(value, str):
                raise ConfigValidationError(
                    f"'{self.key}' must be one of {list(self.choices)}."
                )
            cleaned = value.strip().lower()
            if cleaned not in self.choices:
                raise ConfigValidationError(
                    f"'{self.key}' must be one of {list(self.choices)} (got {value!r})."
                )
            return cleaned

        if self.value_type == "str":
            if not isinstance(value, str):
                raise ConfigValidationError(f"'{self.key}' must be a string.")
            cleaned = value.strip()
            if CONTROL_CHAR_RE.search(cleaned):
                raise ConfigValidationError(
                    f"'{self.key}' must not contain control characters."
                )
            if not cleaned:
                if not self.allow_empty:
                    raise ConfigValidationError(f"'{self.key}' cannot be empty.")
                return ""
            if self.max_length is not None and len(cleaned) > self.max_length:
                raise ConfigValidationError(
                    f"'{self.key}' must be at most {self.max_length} characters."
                )
            if self.pattern is not None and not self.pattern.match(cleaned):
                raise ConfigValidationError(
                    f"'{self.key}' contains invalid characters: {value!r}."
                )
            return cleaned

        raise ConfigValidationError(f"Unsupported type for '{self.key}'.")

    def to_schema_dict(self) -> dict[str, Any]:
        info: dict[str, Any] = {
            "type": self.value_type,
            "tier": self.tier,
            "requires_confirmation": self.tier == 2,
            "description": self.description,
        }
        if self.min_value is not None:
            info["min"] = self.min_value
        if self.max_value is not None:
            info["max"] = self.max_value
        if self.choices:
            info["choices"] = list(self.choices)
        if self.max_length is not None:
            info["max_length"] = self.max_length
        return info

    def to_json_schema_property(self) -> dict[str, Any]:
        """Return a JSON Schema / Gemini OpenAPI property descriptor for MCP tool schemas."""
        type_map = {
            "int": "integer",
            "float": "number",
            "bool": "boolean",
            "enum": "string",
            "str": "string",
        }
        prop: dict[str, Any] = {
            "type": type_map[self.value_type],
            "description": (
                f"{self.description} (Tier 2: requires confirmed=true.)"
                if self.tier == 2
                else self.description
            ),
        }
        if self.min_value is not None:
            prop["minimum"] = self.min_value
        if self.max_value is not None:
            prop["maximum"] = self.max_value
        if self.choices:
            prop["enum"] = list(self.choices)
        return prop


CONFIG_SCHEMA: dict[str, ConfigFieldSpec] = {
    # Tier 1 — Hot-Apply Operational Settings (Safe, Bounded, Immediate Effect)
    "agy_timeout_sec": ConfigFieldSpec(
        key="agy_timeout_sec",
        value_type="int",
        tier=1,
        min_value=60,
        max_value=7200,
        description="Timeout in seconds for local/remote agy CLI dispatches (1 min - 2 hours).",
    ),
    "hermes_run_budget_sec": ConfigFieldSpec(
        key="hermes_run_budget_sec",
        value_type="int",
        tier=1,
        min_value=30,
        max_value=3600,
        description="Execution budget in seconds for Hermes agent runs (30 sec - 1 hour).",
    ),
    "agy_effort": ConfigFieldSpec(
        key="agy_effort",
        value_type="enum",
        tier=1,
        choices=("low", "medium", "high"),
        description="Reasoning effort level for agy CLI dispatches.",
    ),
    "heartbeat_interval_sec": ConfigFieldSpec(
        key="heartbeat_interval_sec",
        value_type="int",
        tier=1,
        min_value=5,
        max_value=60,
        description="SSE heartbeat interval in seconds.",
    ),
    "max_job_history": ConfigFieldSpec(
        key="max_job_history",
        value_type="int",
        tier=1,
        min_value=10,
        max_value=200,
        description="Maximum number of completed jobs retained in memory per pool.",
    ),
    "room_disconnect_grace_sec": ConfigFieldSpec(
        key="room_disconnect_grace_sec",
        value_type="float",
        tier=1,
        min_value=0.0,
        max_value=600.0,
        description="Grace period in seconds before a detached room auto-ends after SSE disconnect.",
    ),
    "room_idle_ttl_sec": ConfigFieldSpec(
        key="room_idle_ttl_sec",
        value_type="float",
        tier=1,
        min_value=60.0,
        max_value=7200.0,
        description="Idle time-to-live in seconds before inactive rooms auto-end.",
    ),
    "memory_chars": ConfigFieldSpec(
        key="memory_chars",
        value_type="int",
        tier=1,
        min_value=500,
        max_value=16384,
        description="Maximum character budget for memory briefing injected into agent prompts.",
    ),
    "hermes_rotate_daily": ConfigFieldSpec(
        key="hermes_rotate_daily",
        value_type="bool",
        tier=1,
        description="Rotate Hermes default and doer sessions daily.",
    ),
    "enable_doer": ConfigFieldSpec(
        key="enable_doer",
        value_type="bool",
        tier=1,
        description="Enable the local hermes_doer agent adapter.",
    ),
    "enable_agy": ConfigFieldSpec(
        key="enable_agy",
        value_type="bool",
        tier=1,
        description="Enable the local agy CLI agent adapter.",
    ),
    "voice_preview_model": ConfigFieldSpec(
        key="voice_preview_model",
        value_type="str",
        tier=1,
        max_length=128,
        allow_empty=False,
        pattern=SAFE_MODEL_NAME_RE,
        description="Gemini TTS model identifier used for voice previews.",
    ),
    "voice_preview_text": ConfigFieldSpec(
        key="voice_preview_text",
        value_type="str",
        tier=1,
        max_length=240,
        allow_empty=True,
        description="Custom default preview text template for voice previews (max 240 chars).",
    ),
    "update_channel": ConfigFieldSpec(
        key="update_channel",
        value_type="enum",
        tier=1,
        choices=("main", "stable"),
        description="Bridge self-update channel ('main' tracks origin/main; 'stable' tracks v*.*.* release tags).",
    ),
    # Tier 2 — High-Impact / Privileged Settings (Explicit confirmed=True Gate)
    "agy_skip_permissions": ConfigFieldSpec(
        key="agy_skip_permissions",
        value_type="bool",
        tier=2,
        description="Allow local agy CLI to run with autonomous edit/shell permissions.",
    ),
    "remote_agy_skip_permissions": ConfigFieldSpec(
        key="remote_agy_skip_permissions",
        value_type="bool",
        tier=2,
        description="Allow remote agy CLI to run with autonomous edit/shell permissions.",
    ),
    "remote_ssh_host": ConfigFieldSpec(
        key="remote_ssh_host",
        value_type="str",
        tier=2,
        max_length=128,
        allow_empty=True,
        pattern=SAFE_SSH_HOST_RE,
        description="Default SSH host alias for remote Hermes/agy agents.",
    ),
}


def build_update_bridge_config_properties() -> dict[str, dict[str, Any]]:
    """Build explicit JSON Schema properties for update_bridge_config.updates.

    Gemini Live's FunctionDeclaration schema requires nested object parameters
    to declare explicit properties; an untyped `{"type": "object"}` causes
    Gemini to reject keys like `agy_timeout_sec` as not in the schema.
    """
    return {key: spec.to_json_schema_property() for key, spec in CONFIG_SCHEMA.items()}


def validate_ssh_host(value: Any, *, allow_empty: bool = False) -> str:
    if not isinstance(value, str):
        raise ConfigValidationError("ssh_host must be a string.")
    cleaned = value.strip()
    if not cleaned:
        if allow_empty:
            return ""
        raise ConfigValidationError("ssh_host cannot be empty.")
    if CONTROL_CHAR_RE.search(cleaned) or not SAFE_SSH_HOST_RE.match(cleaned):
        raise ConfigValidationError(f"Invalid ssh_host: {value!r}")
    return cleaned


def _validate_agent_aliases(raw_aliases: Any, agent_name: str) -> list[str]:
    if raw_aliases is None:
        return []
    if isinstance(raw_aliases, str):
        raw_list = [a.strip() for a in raw_aliases.split(",") if a.strip()]
    elif isinstance(raw_aliases, list):
        raw_list = raw_aliases
    else:
        raise ConfigValidationError("aliases must be a list of identifier strings.")
    if len(raw_list) > 12:
        raise ConfigValidationError("aliases may contain at most 12 entries.")
    result: list[str] = []
    for item in raw_list:
        if not isinstance(item, str):
            raise ConfigValidationError("Each alias must be a string.")
        cleaned = validate_remote_identifier(item, kind="agent alias").lower()
        if cleaned != agent_name.lower() and cleaned not in result:
            result.append(cleaned)
    return result


def _validate_agent_timeout(raw_timeout: Any) -> int | None:
    if raw_timeout is None:
        return None
    if isinstance(raw_timeout, bool) or not isinstance(raw_timeout, int):
        raise ConfigValidationError("timeout_sec must be an integer or null.")
    if raw_timeout < 30 or raw_timeout > 7200:
        raise ConfigValidationError(
            f"timeout_sec must be between 30 and 7200 seconds (got {raw_timeout})."
        )
    return raw_timeout


def _validate_agent_description(raw_desc: Any) -> str:
    if not isinstance(raw_desc, str):
        raise ConfigValidationError("description must be a string.")
    cleaned = raw_desc.strip()
    if CONTROL_CHAR_RE.search(cleaned):
        raise ConfigValidationError("description must not contain control characters.")
    if len(cleaned) > 500:
        raise ConfigValidationError("description must be at most 500 characters.")
    return cleaned


def _validate_config_key(key: str) -> ConfigFieldSpec:
    if key in TIER_0_KEYS:
        raise ConfigValidationError(
            f"Setting '{key}' is a protected Tier-0 secret/bootstrap setting and cannot be accessed or modified dynamically."
        )
    spec = CONFIG_SCHEMA.get(key)
    if spec is None:
        raise ConfigValidationError(f"Unknown or unsupported config setting: '{key}'.")
    return spec


def _spec_to_public_dict(
    spec: RemoteAgentSpec,
    *,
    enabled: bool = True,
    source: str = "base",
    overridden_fields: list[str] | None = None,
) -> dict[str, Any]:
    return {
        "name": spec.name,
        "profile": spec.profile,
        "ssh_host": spec.ssh_host,
        "aliases": list(spec.aliases),
        "description": spec.description,
        "rotate_daily": spec.rotate_daily,
        "requires_approval": spec.requires_approval,
        "gateway_only": spec.gateway_only,
        "timeout_sec": spec.timeout_sec,
        "enabled": enabled,
        "source": source,
        "overridden_fields": overridden_fields or [],
    }


class RuntimeConfigStore:
    """Thread-safe layered runtime configuration store with atomic persistence.

    Layers validated overrides from `<data_dir>/runtime_config.json` on top of the
    immutable startup `BridgeConfig` loaded from environment / `.env`.
    """

    def __init__(self, base_config: BridgeConfig, data_dir: Path) -> None:
        self._lock = threading.RLock()
        self._base_config = base_config
        self._data_dir = Path(data_dir)
        self._path = self._data_dir / RUNTIME_CONFIG_FILENAME
        self._overrides: dict[str, Any] = {}
        self._remote_agent_overrides: dict[str, dict[str, Any]] = {}
        self._added_remote_agents: dict[str, dict[str, Any]] = {}
        self._effective_config: BridgeConfig = base_config
        self._load_persisted()
        self._rebuild_effective()

    @property
    def path(self) -> Path:
        return self._path

    @property
    def base_config(self) -> BridgeConfig:
        return self._base_config

    @property
    def effective_config(self) -> BridgeConfig:
        with self._lock:
            return self._effective_config

    def _load_persisted(self) -> None:
        if not self._path.is_file():
            return
        try:
            raw = json.loads(self._path.read_text(encoding="utf-8"))
        except Exception as exc:
            logger.warning("Failed to read %s: %s", self._path, exc)
            return
        if not isinstance(raw, dict):
            logger.warning("Ignoring non-object runtime config at %s", self._path)
            return

        raw_overrides = raw.get("overrides")
        if isinstance(raw_overrides, dict):
            for key, value in raw_overrides.items():
                if key in TIER_0_KEYS or key not in CONFIG_SCHEMA:
                    logger.warning("Ignoring disallowed persisted config key %r", key)
                    continue
                try:
                    self._overrides[key] = CONFIG_SCHEMA[key].validate(value)
                except ConfigValidationError as exc:
                    logger.warning("Ignoring invalid persisted override %r: %s", key, exc)

        raw_agent_overrides = raw.get("remote_agent_overrides")
        if isinstance(raw_agent_overrides, dict):
            for agent_key, fields in raw_agent_overrides.items():
                if not isinstance(fields, dict):
                    continue
                try:
                    norm_key = validate_remote_identifier(str(agent_key), kind="agent name").lower()
                except ValueError:
                    continue
                cleaned = self._sanitize_agent_override_dict(norm_key, fields)
                if cleaned:
                    self._remote_agent_overrides[norm_key] = cleaned

        raw_added = raw.get("added_remote_agents")
        if isinstance(raw_added, dict):
            for agent_key, entry in raw_added.items():
                if not isinstance(entry, dict):
                    continue
                try:
                    cleaned_entry = self._validate_new_remote_agent_entry(entry)
                except (ConfigValidationError, ValueError) as exc:
                    logger.warning("Ignoring invalid persisted remote agent %r: %s", agent_key, exc)
                    continue
                self._added_remote_agents[cleaned_entry["name"].lower()] = cleaned_entry

    def _sanitize_agent_override_dict(self, agent_name: str, fields: dict[str, Any]) -> dict[str, Any]:
        cleaned: dict[str, Any] = {}
        for k, v in fields.items():
            try:
                if k == "timeout_sec":
                    cleaned[k] = _validate_agent_timeout(v)
                elif k == "description":
                    cleaned[k] = _validate_agent_description(v)
                elif k == "aliases":
                    cleaned[k] = _validate_agent_aliases(v, agent_name)
                elif k == "requires_approval":
                    if isinstance(v, bool):
                        cleaned[k] = v
                elif k == "enabled":
                    if isinstance(v, bool):
                        cleaned[k] = v
                elif k == "ssh_host":
                    cleaned[k] = validate_ssh_host(v, allow_empty=False)
            except (ConfigValidationError, ValueError) as exc:
                logger.warning("Ignoring invalid persisted agent override %s.%s: %s", agent_name, k, exc)
        return cleaned

    def _validate_new_remote_agent_entry(self, entry: dict[str, Any]) -> dict[str, Any]:
        raw_name = entry.get("name")
        if not isinstance(raw_name, str) or not raw_name.strip():
            raise ConfigValidationError("Remote agent 'name' is required.")
        try:
            name = validate_remote_identifier(raw_name, kind="agent name")
        except ValueError as exc:
            raise ConfigValidationError(str(exc)) from exc

        if "profile" in entry:
            raw_profile = entry["profile"]
            if raw_profile in (None, ""):
                profile = None
            elif isinstance(raw_profile, str):
                try:
                    profile = validate_remote_identifier(raw_profile, kind="Hermes profile")
                except ValueError as exc:
                    raise ConfigValidationError(str(exc)) from exc
            else:
                raise ConfigValidationError("profile must be a string or null.")
        else:
            profile = name

        ssh_host = validate_ssh_host(
            entry.get("ssh_host") or self._overrides.get("remote_ssh_host", self._base_config.remote_ssh_host),
            allow_empty=False,
        )
        description = _validate_agent_description(entry.get("description") or "")
        aliases = _validate_agent_aliases(entry.get("aliases"), name)
        requires_approval = entry.get("requires_approval", False)
        if not isinstance(requires_approval, bool):
            raise ConfigValidationError("requires_approval must be a boolean.")
        rotate_daily = entry.get("rotate_daily", True)
        if not isinstance(rotate_daily, bool):
            raise ConfigValidationError("rotate_daily must be a boolean.")
        gateway_only = entry.get("gateway_only", False)
        if not isinstance(gateway_only, bool):
            raise ConfigValidationError("gateway_only must be a boolean.")
        enabled = entry.get("enabled", True)
        if not isinstance(enabled, bool):
            raise ConfigValidationError("enabled must be a boolean.")
        timeout_sec = _validate_agent_timeout(entry.get("timeout_sec"))

        # Security: reject arbitrary binary paths or workdir overrides via dynamic config
        for forbidden in ("remote_bin", "remote_hermes_bin", "workdir"):
            if forbidden in entry and entry[forbidden] not in (None, ""):
                raise ConfigValidationError(
                    f"Setting '{forbidden}' on remote agents is not allowed dynamically."
                )

        return {
            "name": name,
            "profile": profile,
            "ssh_host": ssh_host,
            "description": description,
            "aliases": aliases,
            "requires_approval": requires_approval,
            "rotate_daily": rotate_daily,
            "gateway_only": gateway_only,
            "timeout_sec": timeout_sec,
            "enabled": enabled,
        }

    def _persist_atomic(self) -> None:
        self._data_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
        payload = {
            "version": RUNTIME_CONFIG_VERSION,
            "overrides": self._overrides,
            "remote_agent_overrides": self._remote_agent_overrides,
            "added_remote_agents": self._added_remote_agents,
        }
        encoded = (json.dumps(payload, indent=2, sort_keys=True) + "\n").encode("utf-8")
        tmp_path = self._data_dir / f".{RUNTIME_CONFIG_FILENAME}.{uuid.uuid4().hex}.tmp"
        fd = os.open(tmp_path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        try:
            with os.fdopen(fd, "wb") as fh:
                fh.write(encoded)
                fh.flush()
                os.fsync(fh.fileno())
            os.replace(tmp_path, self._path)
            os.chmod(self._path, 0o600)
        except Exception:
            try:
                tmp_path.unlink(missing_ok=True)
            except OSError:
                pass
            raise

    def _compute_effective_remote_agents(self) -> tuple[RemoteAgentSpec, ...]:
        specs: list[RemoteAgentSpec] = []
        seen: set[str] = set()
        default_bin = self._base_config.remote_hermes_bin

        for base_spec in self._base_config.remote_agents:
            key = base_spec.name.lower()
            seen.add(key)
            ov = self._remote_agent_overrides.get(key) or {}
            if ov.get("enabled") is False:
                continue
            specs.append(
                RemoteAgentSpec(
                    name=base_spec.name,
                    profile=base_spec.profile,
                    ssh_host=ov.get("ssh_host", base_spec.ssh_host),
                    remote_bin=base_spec.remote_bin,
                    aliases=tuple(ov["aliases"]) if "aliases" in ov else base_spec.aliases,
                    description=ov.get("description", base_spec.description),
                    workdir=base_spec.workdir,
                    session_prefix=base_spec.session_prefix,
                    rotate_daily=base_spec.rotate_daily,
                    requires_approval=ov.get("requires_approval", base_spec.requires_approval),
                    gateway_only=base_spec.gateway_only,
                    timeout_sec=ov["timeout_sec"] if "timeout_sec" in ov else base_spec.timeout_sec,
                )
            )

        for key, entry in self._added_remote_agents.items():
            if key in seen:
                continue
            seen.add(key)
            if not entry.get("enabled", True):
                continue
            specs.append(
                RemoteAgentSpec(
                    name=entry["name"],
                    profile=entry.get("profile"),
                    ssh_host=entry["ssh_host"],
                    remote_bin=default_bin,
                    aliases=tuple(entry.get("aliases") or ()),
                    description=entry.get("description") or "",
                    workdir="",
                    session_prefix=None,
                    rotate_daily=bool(entry.get("rotate_daily", True)),
                    requires_approval=bool(entry.get("requires_approval", False)),
                    gateway_only=bool(entry.get("gateway_only", False)),
                    timeout_sec=entry.get("timeout_sec"),
                )
            )

        return _attach_unambiguous_short_aliases(specs)

    def _rebuild_effective(self) -> None:
        replace_kwargs: dict[str, Any] = dict(self._overrides)
        replace_kwargs["remote_agents"] = self._compute_effective_remote_agents()
        self._effective_config = replace(self._base_config, **replace_kwargs)

    def get_defaults(self, keys: list[str] | None = None) -> dict[str, Any]:
        with self._lock:
            target_keys = list(CONFIG_SCHEMA.keys()) if keys is None else keys
            result: dict[str, Any] = {}
            for key in target_keys:
                _validate_config_key(key)
                result[key] = getattr(self._base_config, key)
            return result

    def get_effective(self, keys: list[str] | None = None) -> dict[str, Any]:
        with self._lock:
            target_keys = list(CONFIG_SCHEMA.keys()) if keys is None else keys
            result: dict[str, Any] = {}
            for key in target_keys:
                _validate_config_key(key)
                result[key] = getattr(self._effective_config, key)
            return result

    def get_overrides(self, keys: list[str] | None = None) -> dict[str, Any]:
        with self._lock:
            if keys is None:
                return dict(self._overrides)
            result: dict[str, Any] = {}
            for key in keys:
                _validate_config_key(key)
                if key in self._overrides:
                    result[key] = self._overrides[key]
            return result

    def get_schema(self, keys: list[str] | None = None) -> dict[str, Any]:
        target_keys = list(CONFIG_SCHEMA.keys()) if keys is None else keys
        result: dict[str, Any] = {}
        for key in target_keys:
            spec = _validate_config_key(key)
            result[key] = spec.to_schema_dict()
        return result

    def snapshot(self, keys: list[str] | None = None) -> dict[str, Any]:
        with self._lock:
            return {
                "effective": self.get_effective(keys),
                "defaults": self.get_defaults(keys),
                "overrides": self.get_overrides(keys),
                "schema": self.get_schema(keys),
                "remote_agents": self.list_remote_agents(),
            }

    def apply_updates(
        self,
        updates: dict[str, Any],
        *,
        confirmed: bool = False,
    ) -> dict[str, Any]:
        if not isinstance(updates, dict) or not updates:
            raise ConfigValidationError("'updates' must be a non-empty JSON object.")

        validated: dict[str, Any] = {}
        tier2_keys: list[str] = []
        for key, raw_val in updates.items():
            spec = _validate_config_key(str(key))
            validated[spec.key] = spec.validate(raw_val)
            if spec.tier == 2:
                tier2_keys.append(spec.key)

        if tier2_keys and not confirmed:
            return {
                "applied": False,
                "confirmation_required": True,
                "tier2_keys": tier2_keys,
                "pending_updates": validated,
                "message": (
                    f"Updating privileged Tier-2 setting(s) {', '.join(tier2_keys)} requires "
                    "explicit user confirmation (confirmed=true)."
                ),
            }

        with self._lock:
            changes: dict[str, dict[str, Any]] = {}
            for key, new_val in validated.items():
                old_val = getattr(self._effective_config, key)
                base_val = getattr(self._base_config, key)
                if new_val == base_val:
                    self._overrides.pop(key, None)
                else:
                    self._overrides[key] = new_val
                if old_val != new_val:
                    changes[key] = {"old": old_val, "new": new_val}

            self._rebuild_effective()
            self._persist_atomic()

            return {
                "applied": True,
                "apply_mode": "hot_apply",
                "changes": changes,
                "effective": self.get_effective(list(validated.keys())),
                "overrides": self.get_overrides(),
            }

    def reset(self, keys: list[str] | None = None) -> dict[str, Any]:
        with self._lock:
            if keys is not None:
                if not isinstance(keys, list):
                    raise ConfigValidationError("'keys' must be a list of setting names.")
                target_keys = [str(k) for k in keys]
                for key in target_keys:
                    _validate_config_key(key)
            else:
                target_keys = list(self._overrides.keys())

            changes: dict[str, dict[str, Any]] = {}
            reset_keys: list[str] = []
            for key in target_keys:
                if key in self._overrides:
                    old_val = getattr(self._effective_config, key)
                    new_val = getattr(self._base_config, key)
                    self._overrides.pop(key, None)
                    reset_keys.append(key)
                    if old_val != new_val:
                        changes[key] = {"old": old_val, "new": new_val}

            if keys is None and (self._remote_agent_overrides or self._added_remote_agents):
                self._remote_agent_overrides.clear()
                self._added_remote_agents.clear()
                reset_keys.append("remote_agents")

            self._rebuild_effective()
            self._persist_atomic()

            return {
                "applied": True,
                "apply_mode": "hot_apply",
                "reset_keys": reset_keys,
                "changes": changes,
                "effective": self.get_effective(),
                "overrides": self.get_overrides(),
            }

    def list_remote_agents(self) -> list[dict[str, Any]]:
        with self._lock:
            result: list[dict[str, Any]] = []
            seen: set[str] = set()
            for base_spec in self._base_config.remote_agents:
                key = base_spec.name.lower()
                seen.add(key)
                ov = self._remote_agent_overrides.get(key) or {}
                enabled = bool(ov.get("enabled", True))
                eff_spec = RemoteAgentSpec(
                    name=base_spec.name,
                    profile=base_spec.profile,
                    ssh_host=ov.get("ssh_host", base_spec.ssh_host),
                    remote_bin=base_spec.remote_bin,
                    aliases=tuple(ov["aliases"]) if "aliases" in ov else base_spec.aliases,
                    description=ov.get("description", base_spec.description),
                    workdir=base_spec.workdir,
                    session_prefix=base_spec.session_prefix,
                    rotate_daily=base_spec.rotate_daily,
                    requires_approval=ov.get("requires_approval", base_spec.requires_approval),
                    gateway_only=base_spec.gateway_only,
                    timeout_sec=ov["timeout_sec"] if "timeout_sec" in ov else base_spec.timeout_sec,
                )
                result.append(
                    _spec_to_public_dict(
                        eff_spec,
                        enabled=enabled,
                        source="base",
                        overridden_fields=sorted(ov.keys()),
                    )
                )
            for key, entry in self._added_remote_agents.items():
                if key in seen:
                    continue
                seen.add(key)
                eff_spec = RemoteAgentSpec(
                    name=entry["name"],
                    profile=entry.get("profile"),
                    ssh_host=entry["ssh_host"],
                    remote_bin=self._base_config.remote_hermes_bin,
                    aliases=tuple(entry.get("aliases") or ()),
                    description=entry.get("description") or "",
                    rotate_daily=bool(entry.get("rotate_daily", True)),
                    requires_approval=bool(entry.get("requires_approval", False)),
                    gateway_only=bool(entry.get("gateway_only", False)),
                    timeout_sec=entry.get("timeout_sec"),
                )
                result.append(
                    _spec_to_public_dict(
                        eff_spec,
                        enabled=bool(entry.get("enabled", True)),
                        source="runtime",
                    )
                )
            return result

    def manage_remote_agent(
        self,
        action: str,
        *,
        name: str | None = None,
        updates: dict[str, Any] | None = None,
        confirmed: bool = False,
    ) -> dict[str, Any]:
        act = str(action or "").strip().lower()
        if act == "list":
            return {"action": "list", "remote_agents": self.list_remote_agents()}

        if act not in ("update", "enable", "disable", "add", "remove"):
            raise ConfigValidationError(
                f"Unknown manage_fleet_agents action '{action}'. "
                "Expected one of: list, update, enable, disable, add, remove."
            )

        if not name or not str(name).strip():
            raise ConfigValidationError(f"'name' is required for action='{act}'.")
        try:
            cleaned_name = validate_remote_identifier(str(name), kind="agent name")
        except ValueError as exc:
            raise ConfigValidationError(str(exc)) from exc
        key = cleaned_name.lower()

        with self._lock:
            base_map = {s.name.lower(): s for s in self._base_config.remote_agents}
            in_base = key in base_map
            in_added = key in self._added_remote_agents

            if act == "add":
                if in_base or in_added:
                    raise ConfigValidationError(f"Remote agent '{cleaned_name}' already exists.")
                payload = dict(updates or {})
                payload["name"] = cleaned_name
                validated_entry = self._validate_new_remote_agent_entry(payload)
                if not confirmed:
                    return {
                        "applied": False,
                        "confirmation_required": True,
                        "action": "add",
                        "agent": validated_entry,
                        "message": (
                            f"Adding remote agent '{cleaned_name}' (ssh_host={validated_entry['ssh_host']}) "
                            "requires explicit user confirmation (confirmed=true)."
                        ),
                    }
                self._added_remote_agents[key] = validated_entry
                self._rebuild_effective()
                self._persist_atomic()
                return {
                    "applied": True,
                    "apply_mode": "hot_apply",
                    "action": "add",
                    "agent": cleaned_name,
                    "changes": {cleaned_name: {"old": None, "new": validated_entry}},
                    "remote_agents": self.list_remote_agents(),
                }

            if not in_base and not in_added:
                raise ConfigValidationError(f"Remote agent '{cleaned_name}' not found.")

            if act == "remove":
                if not confirmed:
                    return {
                        "applied": False,
                        "confirmation_required": True,
                        "action": "remove",
                        "agent": cleaned_name,
                        "message": (
                            f"Removing remote agent '{cleaned_name}' requires explicit user "
                            "confirmation (confirmed=true)."
                        ),
                    }
                if in_added:
                    old_entry = self._added_remote_agents.pop(key)
                    change = {"old": old_entry, "new": None}
                else:
                    ov = dict(self._remote_agent_overrides.get(key) or {})
                    old_enabled = bool(ov.get("enabled", True))
                    ov["enabled"] = False
                    self._remote_agent_overrides[key] = ov
                    change = {"old": {"enabled": old_enabled}, "new": {"enabled": False}}
                self._rebuild_effective()
                self._persist_atomic()
                return {
                    "applied": True,
                    "apply_mode": "hot_apply",
                    "action": "remove",
                    "agent": cleaned_name,
                    "changes": {cleaned_name: change},
                    "remote_agents": self.list_remote_agents(),
                }

            if act in ("enable", "disable"):
                new_enabled = act == "enable"
                if in_added:
                    old_enabled = bool(self._added_remote_agents[key].get("enabled", True))
                    self._added_remote_agents[key]["enabled"] = new_enabled
                else:
                    ov = dict(self._remote_agent_overrides.get(key) or {})
                    old_enabled = bool(ov.get("enabled", True))
                    if new_enabled:
                        ov.pop("enabled", None)
                    else:
                        ov["enabled"] = False
                    if ov:
                        self._remote_agent_overrides[key] = ov
                    else:
                        self._remote_agent_overrides.pop(key, None)
                self._rebuild_effective()
                self._persist_atomic()
                return {
                    "applied": True,
                    "apply_mode": "hot_apply",
                    "action": act,
                    "agent": cleaned_name,
                    "changes": {f"{cleaned_name}.enabled": {"old": old_enabled, "new": new_enabled}},
                    "remote_agents": self.list_remote_agents(),
                }

            # act == "update"
            raw_updates = dict(updates or {})
            if not raw_updates:
                raise ConfigValidationError("'updates' is required for action='update'.")

            allowed_tier1 = {"timeout_sec", "description", "aliases", "requires_approval", "enabled"}
            allowed_tier2 = {"ssh_host"}
            validated_fields: dict[str, Any] = {}
            needs_confirm = False

            for field_name, raw_val in raw_updates.items():
                if field_name not in allowed_tier1 and field_name not in allowed_tier2:
                    raise ConfigValidationError(
                        f"Field '{field_name}' cannot be updated on remote agents."
                    )
                if field_name == "timeout_sec":
                    validated_fields[field_name] = _validate_agent_timeout(raw_val)
                elif field_name == "description":
                    validated_fields[field_name] = _validate_agent_description(raw_val)
                elif field_name == "aliases":
                    validated_fields[field_name] = _validate_agent_aliases(raw_val, cleaned_name)
                elif field_name in ("requires_approval", "enabled"):
                    if not isinstance(raw_val, bool):
                        raise ConfigValidationError(f"'{field_name}' must be a boolean.")
                    validated_fields[field_name] = raw_val
                elif field_name == "ssh_host":
                    validated_fields[field_name] = validate_ssh_host(raw_val, allow_empty=False)
                    needs_confirm = True

            if needs_confirm and not confirmed:
                return {
                    "applied": False,
                    "confirmation_required": True,
                    "action": "update",
                    "agent": cleaned_name,
                    "pending_updates": validated_fields,
                    "message": (
                        f"Changing ssh_host on remote agent '{cleaned_name}' requires explicit "
                        "user confirmation (confirmed=true)."
                    ),
                }

            changes: dict[str, dict[str, Any]] = {}
            if in_added:
                entry = self._added_remote_agents[key]
                for field_name, new_val in validated_fields.items():
                    old_val = entry.get(field_name)
                    entry[field_name] = new_val
                    if old_val != new_val:
                        changes[f"{cleaned_name}.{field_name}"] = {"old": old_val, "new": new_val}
            else:
                base_spec = base_map[key]
                ov = dict(self._remote_agent_overrides.get(key) or {})
                for field_name, new_val in validated_fields.items():
                    if field_name == "enabled":
                        old_val = bool(ov.get("enabled", True))
                        base_val: Any = True
                    elif field_name == "aliases":
                        old_val = list(ov["aliases"]) if "aliases" in ov else list(base_spec.aliases)
                        base_val = list(base_spec.aliases)
                    else:
                        old_val = ov.get(field_name, getattr(base_spec, field_name))
                        base_val = getattr(base_spec, field_name)
                    if new_val == base_val:
                        ov.pop(field_name, None)
                    else:
                        ov[field_name] = new_val
                    if old_val != new_val:
                        changes[f"{cleaned_name}.{field_name}"] = {"old": old_val, "new": new_val}
                if ov:
                    self._remote_agent_overrides[key] = ov
                else:
                    self._remote_agent_overrides.pop(key, None)

            self._rebuild_effective()
            self._persist_atomic()
            return {
                "applied": True,
                "apply_mode": "hot_apply",
                "action": "update",
                "agent": cleaned_name,
                "changes": changes,
                "remote_agents": self.list_remote_agents(),
            }
