"""Typed provider capabilities, session specs, and strict capability gating."""

from __future__ import annotations

from typing import Any

from pydantic import BaseModel, Field


class ProviderLifecycleError(RuntimeError):
    """Base structured error for Lane 2 S2S provider lifecycle failures."""

    code: str = "PROVIDER_ERROR"

    def __init__(self, message: str, *, code: str | None = None, details: dict[str, Any] | None = None) -> None:
        super().__init__(message)
        if code is not None:
            self.code = code
        self.details = details or {}


class ProviderNotFoundError(ProviderLifecycleError):
    code = "PROVIDER_NOT_FOUND"


class ProviderNotConfiguredError(ProviderLifecycleError):
    code = "PROVIDER_NOT_CONFIGURED"


class UnsupportedCapabilityError(ProviderLifecycleError):
    code = "UNSUPPORTED_CAPABILITY"


class ProviderCapabilities(BaseModel):
    """Explicit capabilities advertised by a Lane 2 primary native S2S provider."""

    supports_audio_in: bool = True
    supports_audio_out: bool = True
    input_sample_rate: int = Field(default=16000, ge=8000, le=48000)
    output_sample_rate: int = Field(default=24000, ge=8000, le=48000)
    supports_full_duplex: bool = False
    supports_video_stream: bool = False
    max_recommended_fps: int = Field(default=0, ge=0, le=30)
    supports_single_image: bool = False
    supports_native_tools: bool = False
    supports_async_tool_streaming: bool = False
    supports_context_injection: bool = False
    supports_voice_selection: bool = False
    supports_voice_cloning_ref: bool = False
    supports_session_resumption: bool = False
    supports_server_vad: bool = False
    supports_user_transcription: bool = False
    max_session_duration_sec: int | None = None


class SessionProviderSpec(BaseModel):
    """Per-session primary S2S configuration selected at session start."""

    provider_id: str | None = None
    model: str | None = None
    voice: str | None = None
    language: str | None = None
    system_instruction: str | None = None
    enable_video: bool | None = None
    camera_fps: int | None = Field(default=None, ge=1, le=30)
    enable_tools: bool | None = None
    reference_voice_path: str | None = None
    resume_session_id: str | None = None
    user_id: str | None = None
    incognito: bool | None = None
    extra: dict[str, Any] = Field(default_factory=dict)


class CapabilityValidationResult(BaseModel):
    """Resolved effective session media/tool flags after capability gating."""

    effective_video_enabled: bool
    effective_camera_fps: int
    effective_tools_enabled: bool
    warnings: list[str] = Field(default_factory=list)


def validate_session_request(
    capabilities: ProviderCapabilities,
    spec: SessionProviderSpec,
    *,
    default_camera_fps: int = 1,
) -> CapabilityValidationResult:
    """Validate a session spec against provider capabilities.

    Explicitly requested unsupported capabilities raise ``UnsupportedCapabilityError``
    rather than failing silently; unspecified optional features degrade cleanly with
    structured warnings.
    """
    warnings: list[str] = []

    if not capabilities.supports_audio_in or not capabilities.supports_audio_out:
        raise UnsupportedCapabilityError(
            "Primary S2S provider must support bidirectional audio input and output",
            details={"provider_id": spec.provider_id},
        )

    if spec.reference_voice_path and not capabilities.supports_voice_cloning_ref:
        raise UnsupportedCapabilityError(
            "Provider does not support reference-audio voice cloning",
            details={"capability": "supports_voice_cloning_ref"},
        )

    if spec.voice and not capabilities.supports_voice_selection:
        raise UnsupportedCapabilityError(
            "Provider does not support configurable voice selection",
            details={"capability": "supports_voice_selection", "voice": spec.voice},
        )

    if spec.enable_video is True and not capabilities.supports_video_stream:
        raise UnsupportedCapabilityError(
            "Provider does not support continuous video streaming",
            details={"capability": "supports_video_stream"},
        )

    if spec.camera_fps is not None and not capabilities.supports_video_stream:
        raise UnsupportedCapabilityError(
            "Provider does not support camera frame-rate configuration without video streaming",
            details={"capability": "supports_video_stream", "camera_fps": spec.camera_fps},
        )

    if spec.enable_tools is True and not capabilities.supports_native_tools:
        raise UnsupportedCapabilityError(
            "Provider does not support native tool invocation",
            details={"capability": "supports_native_tools"},
        )

    if capabilities.supports_video_stream and spec.enable_video is not False:
        requested_fps = spec.camera_fps if spec.camera_fps is not None else default_camera_fps
        max_fps = capabilities.max_recommended_fps or requested_fps
        if spec.camera_fps is not None and capabilities.max_recommended_fps > 0 and requested_fps > max_fps:
            raise UnsupportedCapabilityError(
                f"Requested camera_fps={requested_fps} exceeds provider max_recommended_fps={max_fps}",
                details={"capability": "max_recommended_fps", "requested": requested_fps, "max": max_fps},
            )
        effective_video_enabled = True
        effective_camera_fps = min(requested_fps, max_fps) if capabilities.max_recommended_fps > 0 else requested_fps
        if effective_camera_fps < requested_fps:
            warnings.append(
                f"Clamped default camera_fps from {requested_fps} to provider max {effective_camera_fps}"
            )
    else:
        effective_video_enabled = False
        effective_camera_fps = 0
        if spec.enable_video is None and not capabilities.supports_video_stream:
            warnings.append("Video streaming disabled because provider is audio-only")

    if capabilities.supports_native_tools and spec.enable_tools is not False:
        effective_tools_enabled = True
    else:
        effective_tools_enabled = False
        if spec.enable_tools is None and not capabilities.supports_native_tools:
            warnings.append("Native tool invocation disabled because provider lacks tool support")

    return CapabilityValidationResult(
        effective_video_enabled=effective_video_enabled,
        effective_camera_fps=effective_camera_fps,
        effective_tools_enabled=effective_tools_enabled,
        warnings=warnings,
    )
