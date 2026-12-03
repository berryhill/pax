"""Gemini Live native S2S provider conforming to PrimaryS2SProvider."""

from __future__ import annotations

import re

from pipecat.services.google.gemini_live.llm import (
    ContextWindowCompressionParams,
    GeminiLiveLLMService,
    GeminiModalities,
)

from pax_pipecat.config import ServerConfig
from pax_pipecat.providers.base import PrimaryS2SProvider
from pax_pipecat.providers.capabilities import (
    ProviderCapabilities,
    ProviderNotConfiguredError,
    SessionProviderSpec,
)

RECOMMENDED_GEMINI_LIVE_MODELS: tuple[str, ...] = (
    "models/gemini-4-live",
    "models/gemini-3.1-flash-live-preview",
    "models/gemini-2.5-flash-native-audio-preview-12-2025",
    "models/gemini-3.8-live",
)


def _supports_non_blocking_tools(model: str) -> bool:
    """Mirror pipecat-ai 1.17.0 GeminiLiveLLMService version gating for NON_BLOCKING tools."""
    match = re.search(r"gemini(?:-[a-z]+)*-(\d+)(?:\.(\d+))?", model)
    if not match:
        return True
    version = (int(match.group(1)), int(match.group(2) or 0))
    return version < (3, 0) or version >= (3, 8)


class GeminiLiveProvider(PrimaryS2SProvider):
    """Controlled reference Lane 2 provider backed by Google Gemini Live API."""

    provider_id = "gemini_live"
    display_name = "Google Gemini Live (Pipecat Reference)"

    def __init__(self, config: ServerConfig) -> None:
        self._config = config

    def is_configured(self) -> bool:
        return bool(self._config.gemini_api_key)

    def default_model(self) -> str:
        return self._config.gemini_model

    def default_voice(self) -> str:
        return self._config.gemini_voice

    def supported_models(self) -> list[str]:
        models = list(RECOMMENDED_GEMINI_LIVE_MODELS)
        if self._config.gemini_model not in models:
            models.insert(0, self._config.gemini_model)
        return models

    def capabilities(self, model: str | None = None) -> ProviderCapabilities:
        target_model = (model or self._config.gemini_model).strip()
        return ProviderCapabilities(
            supports_audio_in=True,
            supports_audio_out=True,
            input_sample_rate=self._config.audio_in_sample_rate,
            output_sample_rate=self._config.audio_out_sample_rate,
            supports_full_duplex=False,
            supports_video_stream=True,
            max_recommended_fps=2,
            supports_single_image=True,
            supports_native_tools=True,
            supports_async_tool_streaming=_supports_non_blocking_tools(target_model),
            supports_context_injection=True,
            supports_voice_selection=True,
            supports_voice_cloning_ref=False,
            supports_session_resumption=True,
            supports_server_vad=True,
            supports_user_transcription=True,
            max_session_duration_sec=None,
        )

    def build_llm_service(self, spec: SessionProviderSpec) -> GeminiLiveLLMService:
        if not self.is_configured():
            raise ProviderNotConfiguredError(
                "GEMINI_API_KEY is required to start a Gemini Live Lane 2 session",
                details={"provider_id": self.provider_id},
            )

        model = (spec.model or self._config.gemini_model).strip()
        voice = (spec.voice or self._config.gemini_voice).strip()
        language = (spec.language or self._config.gemini_language).strip()
        system_instruction = (
            spec.system_instruction
            if spec.system_instruction is not None
            else self._config.system_instruction
        )

        settings = GeminiLiveLLMService.Settings(
            model=model,
            voice=voice,
            language=language,
            modalities=GeminiModalities.AUDIO,
            system_instruction=system_instruction,
            context_window_compression=ContextWindowCompressionParams(
                enabled=self._config.enable_context_compression,
            ),
        )
        return GeminiLiveLLMService(
            api_key=self._config.gemini_api_key,
            settings=settings,
            inference_on_context_initialization=False,
        )
