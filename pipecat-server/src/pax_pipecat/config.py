"""Configuration loading and validation for pax-pipecat-server."""

from __future__ import annotations

import json
import os
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit, urlunsplit

from dotenv import load_dotenv
from pipecat.transports.smallwebrtc.connection import IceServer
from pydantic import BaseModel, Field, field_validator

from pax_pipecat.auth import load_allowed_devices
from pax_pipecat.delegation.models import SpecialistEndpointConfig
from pax_pipecat.execution.bridge_client import BridgeEndpointConfig

DEFAULT_SYSTEM_INSTRUCTION = (
    "You are Pax running on Lane 2 (Pipecat Multi-Model). "
    "Respond naturally, concisely, and conversationally."
)
DEFAULT_ICE_SERVERS: list[dict[str, Any]] = [
    {"urls": "stun:stun.l.google.com:19302"},
]


def _env_bool(name: str, default: bool) -> bool:
    raw = os.environ.get(name)
    if raw is None or raw.strip() == "":
        return default
    return raw.strip().lower() in {"1", "true", "yes", "on"}


def _env_int(name: str, default: int) -> int:
    raw = os.environ.get(name)
    if raw is None or raw.strip() == "":
        return default
    return int(raw.strip())


class IceServerConfig(BaseModel):
    """Serializable ICE server configuration (STUN / TURN)."""

    urls: str | list[str]
    username: str | None = None
    credential: str | None = None

    def to_pipecat(self) -> IceServer:
        kwargs: dict[str, Any] = {"urls": self.urls}
        if self.username is not None:
            kwargs["username"] = self.username
        if self.credential is not None:
            kwargs["credential"] = self.credential
        return IceServer(**kwargs)

    def redacted(self) -> dict[str, Any]:
        return {
            "urls": self.urls,
            "has_credentials": bool(self.username or self.credential),
        }


class VllmOmniEndpointConfig(BaseModel):
    """Configurable vLLM-Omni full-duplex inference endpoint settings."""

    base_url: str = ""
    model: str
    voice: str = "native"
    api_key: str = Field(default="", repr=False)
    gpu_device: str | None = None
    quantization: str | None = None
    gpu_memory_utilization: float = Field(default=0.85, ge=0.1, le=0.98)
    max_concurrency: int = Field(default=2, ge=1, le=32)
    deploy_config: str | None = None
    overlap_policy: str = "listen_only"
    playback_commit_policy: str = "ack_only"
    reference_audio_path: str | None = None
    input_sample_rate: int = Field(default=16000, ge=8000, le=48000)
    output_sample_rate: int = Field(default=24000, ge=8000, le=48000)
    max_recommended_fps: int = Field(default=2, ge=1, le=15)

    @property
    def is_configured(self) -> bool:
        return bool(self.base_url.strip())

    def build_realtime_ws_url(self) -> str:
        """Normalize an http(s)/ws(s) endpoint into `/v1/realtime?duplex=1`."""
        raw = self.base_url.strip()
        if not raw:
            raise ValueError("vLLM-Omni base_url is empty")
        parts = urlsplit(raw)
        scheme = parts.scheme.lower()
        if scheme == "http":
            ws_scheme = "ws"
        elif scheme == "https":
            ws_scheme = "wss"
        elif scheme in {"ws", "wss"}:
            ws_scheme = scheme
        else:
            raise ValueError(f"Unsupported vLLM-Omni endpoint scheme: {parts.scheme!r}")

        path = parts.path.rstrip("/")
        if not path.endswith("/v1/realtime"):
            path = f"{path}/v1/realtime" if path else "/v1/realtime"
        query = parts.query
        if "duplex=" not in query:
            query = f"{query}&duplex=1" if query else "duplex=1"
        return urlunsplit((ws_scheme, parts.netloc, path, query, ""))

    def redacted(self) -> dict[str, Any]:
        return {
            "configured": self.is_configured,
            "base_url": self.base_url.strip().rstrip("/") if self.is_configured else "",
            "model": self.model,
            "voice": self.voice,
            "gpu_device": self.gpu_device,
            "quantization": self.quantization,
            "gpu_memory_utilization": self.gpu_memory_utilization,
            "max_concurrency": self.max_concurrency,
            "deploy_config": self.deploy_config,
            "overlap_policy": self.overlap_policy,
            "playback_commit_policy": self.playback_commit_policy,
            "has_reference_audio": bool(self.reference_audio_path),
            "has_api_key": bool(self.api_key),
        }


class ServerConfig(BaseModel):
    """Runtime settings for the Lane 2 Pipecat PoC server."""

    host: str = "0.0.0.0"
    port: int = Field(default=8766, ge=1, le=65535)
    default_provider: str = "gemini_live"
    gemini_api_key: str = Field(default="", repr=False)
    gemini_model: str = "models/gemini-3.1-flash-live-preview"
    gemini_voice: str = "Kore"
    gemini_language: str = "en-US"
    realtime_venus: VllmOmniEndpointConfig = Field(
        default_factory=lambda: VllmOmniEndpointConfig(
            base_url="",
            model="inclusionAI/Realtime-Venus-Omni",
            voice="native",
            deploy_config="vllm_omni/deploy/realtime_venus_omni.yaml",
        )
    )
    minicpm_o: VllmOmniEndpointConfig = Field(
        default_factory=lambda: VllmOmniEndpointConfig(
            base_url="",
            model="openbmb/MiniCPM-o-4_5",
            voice="native",
            deploy_config="vllm_omni/deploy/minicpmo_4_5_duplex.yaml",
        )
    )
    system_instruction: str = DEFAULT_SYSTEM_INSTRUCTION
    camera_fps: int = Field(default=1, ge=1, le=30)
    audio_in_sample_rate: int = Field(default=16000, ge=8000, le=48000)
    audio_out_sample_rate: int = Field(default=24000, ge=8000, le=48000)
    enable_silero_vad: bool = True
    enable_context_compression: bool = True
    sctp_max_chunk_size: int = Field(default=1100, ge=512, le=1200)
    ice_servers: list[IceServerConfig] = Field(
        default_factory=lambda: [IceServerConfig(**item) for item in DEFAULT_ICE_SERVERS]
    )
    mount_prebuilt_ui: bool = True
    enable_tracing: bool = False
    metrics_path: str | None = None
    max_session_history: int = Field(default=50, ge=1, le=1000)
    bridges: list[BridgeEndpointConfig] = Field(default_factory=list)
    specialists: list[SpecialistEndpointConfig] = Field(default_factory=list)
    max_concurrent_delegations: int = Field(default=8, ge=1, le=64)
    max_delegations_per_session: int = Field(default=4, ge=1, le=32)
    routing_telemetry_path: str | None = None
    state_db_path: str | None = None
    state_ttl_days: int = Field(default=30, ge=0, le=3650)
    default_incognito: bool = False
    retain_visual_summaries: bool = True
    bridge_sync_enabled: bool = True
    require_auth: bool = False
    allowed_devices: dict[str, str] = Field(default_factory=dict, repr=False)
    signaling_token_secret: str = Field(default="", repr=False)
    signaling_token_ttl_seconds: int = Field(default=300, ge=30, le=3600)
    turn_urls: list[str] = Field(default_factory=list)
    turn_secret: str = Field(default="", repr=False)
    turn_ttl_seconds: int = Field(default=600, ge=60, le=86400)

    @field_validator("gemini_model")
    @classmethod
    def _normalize_model(cls, value: str) -> str:
        cleaned = value.strip()
        if not cleaned:
            raise ValueError("gemini_model must not be empty")
        return cleaned

    @classmethod
    def from_env(cls, env_file: Path | str | None = None) -> "ServerConfig":
        """Load configuration from optional .env file + process environment."""
        if env_file is not None:
            load_dotenv(env_file, override=False)
        else:
            default_env = Path(__file__).resolve().parents[2] / ".env"
            if default_env.is_file():
                load_dotenv(default_env, override=False)

        raw_ice = os.environ.get("PAX_PIPECAT_ICE_SERVERS_JSON", "").strip()
        if raw_ice:
            parsed = json.loads(raw_ice)
            if not isinstance(parsed, list):
                raise ValueError("PAX_PIPECAT_ICE_SERVERS_JSON must be a JSON array")
            ice_servers = [IceServerConfig(**entry) for entry in parsed]
        else:
            ice_servers = [IceServerConfig(**item) for item in DEFAULT_ICE_SERVERS]

        metrics_path = os.environ.get("PAX_PIPECAT_METRICS_PATH", "").strip() or None

        bridges: list[BridgeEndpointConfig] = []
        raw_bridges = os.environ.get("PAX_PIPECAT_BRIDGES_JSON", "").strip()
        if raw_bridges:
            parsed_bridges = json.loads(raw_bridges)
            if not isinstance(parsed_bridges, list):
                raise ValueError("PAX_PIPECAT_BRIDGES_JSON must be a JSON array")
            bridges = [BridgeEndpointConfig(**entry) for entry in parsed_bridges]
        else:
            single_url = os.environ.get("PAX_PIPECAT_BRIDGE_URL", "").strip()
            if single_url:
                bridges = [
                    BridgeEndpointConfig(
                        name=os.environ.get("PAX_PIPECAT_BRIDGE_NAME", "primary").strip() or "primary",
                        url=single_url,
                        device_id=os.environ.get("PAX_PIPECAT_BRIDGE_DEVICE_ID", "").strip() or None,
                        private_key_path=os.environ.get("PAX_PIPECAT_BRIDGE_KEY_PATH", "").strip() or None,
                        private_seed_b64url=os.environ.get("PAX_PIPECAT_BRIDGE_SEED_B64URL", "").strip() or None,
                        bearer_token=os.environ.get("PAX_PIPECAT_BRIDGE_BEARER_TOKEN", "").strip() or None,
                    )
                ]

        raw_turn_urls = os.environ.get("PAX_PIPECAT_TURN_URLS", "").strip()
        if raw_turn_urls.startswith("["):
            parsed_turn = json.loads(raw_turn_urls)
            if not isinstance(parsed_turn, list):
                raise ValueError("PAX_PIPECAT_TURN_URLS JSON must be an array")
            turn_urls = [str(u).strip() for u in parsed_turn if str(u).strip()]
        elif raw_turn_urls:
            turn_urls = [part.strip() for part in raw_turn_urls.split(",") if part.strip()]
        else:
            turn_urls = []

        specialists: list[SpecialistEndpointConfig] = []
        raw_specialists = os.environ.get("PAX_PIPECAT_SPECIALISTS_JSON", "").strip()
        if raw_specialists:
            parsed_specs = json.loads(raw_specialists)
            if not isinstance(parsed_specs, list):
                raise ValueError("PAX_PIPECAT_SPECIALISTS_JSON must be a JSON array")
            specialists = [SpecialistEndpointConfig(**entry) for entry in parsed_specs]
        else:
            cloud_url = os.environ.get("PAX_PIPECAT_CLOUD_SPECIALIST_URL", "").strip()
            if cloud_url:
                specialists.append(
                    SpecialistEndpointConfig(
                        name=os.environ.get("PAX_PIPECAT_CLOUD_SPECIALIST_NAME", "cloud_reasoning").strip()
                        or "cloud_reasoning",
                        kind="cloud_openai",
                        deployment_tier="cloud",
                        base_url=cloud_url,
                        model=os.environ.get("PAX_PIPECAT_CLOUD_SPECIALIST_MODEL", "gpt-4o-mini").strip(),
                        api_key=os.environ.get("PAX_PIPECAT_CLOUD_SPECIALIST_API_KEY", "").strip(),
                        description="Configurable cloud reasoning & multimodal specialist",
                    )
                )
            gemini_key = (
                os.environ.get("GEMINI_API_KEY") or os.environ.get("GOOGLE_API_KEY") or ""
            ).strip()
            if _env_bool("PAX_PIPECAT_ENABLE_GEMINI_SPECIALIST", False) and gemini_key:
                specialists.append(
                    SpecialistEndpointConfig(
                        name="gemini_specialist",
                        kind="gemini",
                        deployment_tier="cloud",
                        model=os.environ.get("PAX_PIPECAT_GEMINI_SPECIALIST_MODEL", "gemini-2.5-flash").strip(),
                        api_key=gemini_key,
                        description="Cloud Gemini reasoning & vision specialist",
                    )
                )
            gpu1_url = os.environ.get("PAX_PIPECAT_GPU1_SPECIALIST_URL", "").strip()
            if gpu1_url:
                specialists.append(
                    SpecialistEndpointConfig(
                        name=os.environ.get("PAX_PIPECAT_GPU1_SPECIALIST_NAME", "gpu1_specialist").strip()
                        or "gpu1_specialist",
                        kind=os.environ.get("PAX_PIPECAT_GPU1_SPECIALIST_KIND", "qwen3_8b").strip() or "qwen3_8b",
                        deployment_tier="fast_voice_gpu1",
                        base_url=gpu1_url,
                        model=os.environ.get("PAX_PIPECAT_GPU1_SPECIALIST_MODEL", "Qwen/Qwen3-8B").strip(),
                        fallback_specialist=specialists[0].name if specialists else None,
                        description="Fast Voice Box GPU 1 silent reasoning/vision specialist",
                    )
                )
            gb10_url = os.environ.get("PAX_PIPECAT_GB10_SPECIALIST_URL", "").strip()
            if gb10_url:
                specialists.append(
                    SpecialistEndpointConfig(
                        name=os.environ.get("PAX_PIPECAT_GB10_SPECIALIST_NAME", "gb10_specialist").strip()
                        or "gb10_specialist",
                        kind=os.environ.get("PAX_PIPECAT_GB10_SPECIALIST_KIND", "qwen3_omni").strip()
                        or "qwen3_omni",
                        deployment_tier="gb10_big_brain",
                        base_url=gb10_url,
                        model=os.environ.get(
                            "PAX_PIPECAT_GB10_SPECIALIST_MODEL", "Qwen/Qwen3-Omni-30B-A3B-Instruct"
                        ).strip(),
                        fallback_specialist=specialists[0].name if specialists else None,
                        description="Optional Vast.ai GB10 128 GB heavy async specialist",
                    )
                )

        routing_telemetry_path = os.environ.get("PAX_PIPECAT_ROUTING_TELEMETRY_PATH", "").strip() or None
        state_db_path = os.environ.get("PAX_PIPECAT_STATE_DB_PATH", "").strip() or None

        allowed_devices = load_allowed_devices(
            inline_json=os.environ.get("PAX_PIPECAT_ALLOWED_DEVICES_JSON"),
            paired_devices_path=os.environ.get("PAX_PIPECAT_PAIRED_DEVICES_PATH"),
        )

        def _env_float(name: str, default: float) -> float:
            raw = os.environ.get(name)
            if raw is None or raw.strip() == "":
                return default
            return float(raw.strip())

        realtime_venus = VllmOmniEndpointConfig(
            base_url=os.environ.get("PAX_PIPECAT_REALTIME_VENUS_URL", "").strip(),
            model=os.environ.get(
                "PAX_PIPECAT_REALTIME_VENUS_MODEL", "inclusionAI/Realtime-Venus-Omni"
            ).strip()
            or "inclusionAI/Realtime-Venus-Omni",
            voice=os.environ.get("PAX_PIPECAT_REALTIME_VENUS_VOICE", "native").strip() or "native",
            api_key=os.environ.get("PAX_PIPECAT_REALTIME_VENUS_API_KEY", "").strip(),
            gpu_device=os.environ.get("PAX_PIPECAT_REALTIME_VENUS_GPU", "").strip() or None,
            quantization=os.environ.get("PAX_PIPECAT_REALTIME_VENUS_QUANTIZATION", "").strip() or None,
            gpu_memory_utilization=_env_float("PAX_PIPECAT_REALTIME_VENUS_GPU_MEM", 0.85),
            max_concurrency=_env_int("PAX_PIPECAT_REALTIME_VENUS_MAX_CONCURRENCY", 2),
            deploy_config=os.environ.get(
                "PAX_PIPECAT_REALTIME_VENUS_DEPLOY_CONFIG",
                "vllm_omni/deploy/realtime_venus_omni.yaml",
            ).strip()
            or None,
            reference_audio_path=os.environ.get("PAX_PIPECAT_REALTIME_VENUS_REF_AUDIO", "").strip()
            or None,
        )

        minicpm_o = VllmOmniEndpointConfig(
            base_url=os.environ.get("PAX_PIPECAT_MINICPM_O_URL", "").strip(),
            model=os.environ.get("PAX_PIPECAT_MINICPM_O_MODEL", "openbmb/MiniCPM-o-4_5").strip()
            or "openbmb/MiniCPM-o-4_5",
            voice=os.environ.get("PAX_PIPECAT_MINICPM_O_VOICE", "native").strip() or "native",
            api_key=os.environ.get("PAX_PIPECAT_MINICPM_O_API_KEY", "").strip(),
            gpu_device=os.environ.get("PAX_PIPECAT_MINICPM_O_GPU", "").strip() or None,
            quantization=os.environ.get("PAX_PIPECAT_MINICPM_O_QUANTIZATION", "").strip() or None,
            gpu_memory_utilization=_env_float("PAX_PIPECAT_MINICPM_O_GPU_MEM", 0.85),
            max_concurrency=_env_int("PAX_PIPECAT_MINICPM_O_MAX_CONCURRENCY", 2),
            deploy_config=os.environ.get(
                "PAX_PIPECAT_MINICPM_O_DEPLOY_CONFIG",
                "vllm_omni/deploy/minicpmo_4_5_duplex.yaml",
            ).strip()
            or None,
            reference_audio_path=os.environ.get("PAX_PIPECAT_MINICPM_O_REF_AUDIO", "").strip() or None,
        )

        return cls(
            host=os.environ.get("PAX_PIPECAT_HOST", "0.0.0.0").strip() or "0.0.0.0",
            port=_env_int("PAX_PIPECAT_PORT", 8766),
            default_provider=os.environ.get("PAX_PIPECAT_PROVIDER", "gemini_live").strip()
            or "gemini_live",
            gemini_api_key=(
                os.environ.get("GEMINI_API_KEY") or os.environ.get("GOOGLE_API_KEY") or ""
            ).strip(),
            gemini_model=os.environ.get(
                "PAX_PIPECAT_GEMINI_MODEL", "models/gemini-3.1-flash-live-preview"
            ).strip(),
            gemini_voice=os.environ.get("PAX_PIPECAT_GEMINI_VOICE", "Kore").strip(),
            gemini_language=os.environ.get("PAX_PIPECAT_GEMINI_LANGUAGE", "en-US").strip(),
            realtime_venus=realtime_venus,
            minicpm_o=minicpm_o,
            system_instruction=os.environ.get(
                "PAX_PIPECAT_SYSTEM_INSTRUCTION", DEFAULT_SYSTEM_INSTRUCTION
            ).strip(),
            camera_fps=_env_int("PAX_PIPECAT_CAMERA_FPS", 1),
            audio_in_sample_rate=_env_int("PAX_PIPECAT_AUDIO_IN_SAMPLE_RATE", 16000),
            audio_out_sample_rate=_env_int("PAX_PIPECAT_AUDIO_OUT_SAMPLE_RATE", 24000),
            enable_silero_vad=_env_bool("PAX_PIPECAT_ENABLE_SILERO_VAD", True),
            enable_context_compression=_env_bool("PAX_PIPECAT_CONTEXT_COMPRESSION", True),
            sctp_max_chunk_size=_env_int("PIPECAT_SCTP_MAX_CHUNK_SIZE", 1100),
            ice_servers=ice_servers,
            mount_prebuilt_ui=_env_bool("PAX_PIPECAT_MOUNT_PREBUILT_UI", True),
            enable_tracing=_env_bool("PAX_PIPECAT_ENABLE_TRACING", False),
            metrics_path=metrics_path,
            max_session_history=_env_int("PAX_PIPECAT_MAX_SESSION_HISTORY", 50),
            bridges=bridges,
            specialists=specialists,
            max_concurrent_delegations=_env_int("PAX_PIPECAT_MAX_CONCURRENT_DELEGATIONS", 8),
            max_delegations_per_session=_env_int("PAX_PIPECAT_MAX_DELEGATIONS_PER_SESSION", 4),
            routing_telemetry_path=routing_telemetry_path,
            state_db_path=state_db_path,
            state_ttl_days=_env_int("PAX_PIPECAT_STATE_TTL_DAYS", 30),
            default_incognito=_env_bool("PAX_PIPECAT_INCOGNITO", False),
            retain_visual_summaries=_env_bool("PAX_PIPECAT_RETAIN_VISUAL_SUMMARIES", True),
            bridge_sync_enabled=_env_bool("PAX_PIPECAT_BRIDGE_SYNC_ENABLED", True),
            require_auth=_env_bool("PAX_PIPECAT_REQUIRE_AUTH", False),
            allowed_devices=allowed_devices,
            signaling_token_secret=os.environ.get("PAX_PIPECAT_SIGNALING_SECRET", "").strip(),
            signaling_token_ttl_seconds=_env_int("PAX_PIPECAT_SIGNALING_TOKEN_TTL", 300),
            turn_urls=turn_urls,
            turn_secret=os.environ.get("PAX_PIPECAT_TURN_SECRET", "").strip(),
            turn_ttl_seconds=_env_int("PAX_PIPECAT_TURN_TTL_SECONDS", 600),
        )

    def pipecat_ice_servers(self) -> list[IceServer]:
        return [item.to_pipecat() for item in self.ice_servers]

    def safe_summary(self) -> dict[str, Any]:
        """Return non-secret configuration metadata safe for /health responses."""
        return {
            "provider": self.default_provider,
            "default_provider": self.default_provider,
            "model": self.gemini_model,
            "voice": self.gemini_voice,
            "language": self.gemini_language,
            "gemini_configured": bool(self.gemini_api_key),
            "realtime_venus_configured": self.realtime_venus.is_configured,
            "minicpm_o_configured": self.minicpm_o.is_configured,
            "camera_fps": self.camera_fps,
            "audio_in_sample_rate": self.audio_in_sample_rate,
            "audio_out_sample_rate": self.audio_out_sample_rate,
            "silero_vad_enabled": self.enable_silero_vad,
            "context_compression_enabled": self.enable_context_compression,
            "sctp_max_chunk_size": self.sctp_max_chunk_size,
            "ice_servers": [item.redacted() for item in self.ice_servers],
            "tracing_enabled": self.enable_tracing,
            "metrics_export_enabled": bool(self.metrics_path),
            "configured_bridges": [b.redacted() for b in self.bridges],
            "configured_specialists": [s.redacted() for s in self.specialists],
            "routing_telemetry_enabled": bool(self.routing_telemetry_path),
            "state_storage": "sqlite" if self.state_db_path else "memory",
            "state_ttl_days": self.state_ttl_days,
            "default_incognito": self.default_incognito,
            "retain_visual_summaries": self.retain_visual_summaries,
            "bridge_sync_enabled": self.bridge_sync_enabled,
            "auth_required": self.require_auth,
            "allowed_devices_count": len(self.allowed_devices),
            "turn_ephemeral_enabled": bool(self.turn_urls and self.turn_secret),
        }
