"""Abstract base interface for Lane 2 primary native S2S providers."""

from __future__ import annotations

from abc import ABC, abstractmethod
from typing import Any

from pipecat.frames.frames import InterruptionFrame, LLMMessagesAppendFrame
from pipecat.processors.frame_processor import FrameProcessor

from pax_pipecat.providers.capabilities import (
    ProviderCapabilities,
    SessionProviderSpec,
    UnsupportedCapabilityError,
)


class PrimaryS2SProvider(ABC):
    """Capability-aware contract for a Lane 2 primary native S2S conversational owner."""

    provider_id: str
    display_name: str

    @abstractmethod
    def is_configured(self) -> bool:
        """Return whether required credentials / endpoints are configured."""

    @abstractmethod
    def default_model(self) -> str:
        """Return default model identifier for this provider."""

    @abstractmethod
    def default_voice(self) -> str:
        """Return default voice identifier for this provider."""

    @abstractmethod
    def supported_models(self) -> list[str]:
        """Return documented/recommended model IDs supported by this provider."""

    @abstractmethod
    def capabilities(self, model: str | None = None) -> ProviderCapabilities:
        """Advertise explicit capabilities for the selected (or default) model."""

    @abstractmethod
    def build_llm_service(self, spec: SessionProviderSpec) -> FrameProcessor:
        """Construct the underlying Pipecat native S2S LLMService for one session."""

    def build_context_injection_frame(
        self,
        text: str,
        *,
        model: str | None = None,
        role: str = "developer",
        run_llm: bool = True,
        provenance: dict[str, Any] | None = None,
    ) -> LLMMessagesAppendFrame:
        """Build an uninterruptible context-injection frame for async/specialist results."""
        caps = self.capabilities(model)
        if not caps.supports_context_injection:
            raise UnsupportedCapabilityError(
                f"Provider '{self.provider_id}' does not support asynchronous context injection",
                details={"provider_id": self.provider_id, "capability": "supports_context_injection"},
            )

        content = text.strip()
        if provenance:
            tags = ", ".join(f"{k}={v}" for k, v in sorted(provenance.items()) if v is not None)
            if tags:
                content = f"[Async update | {tags}]\n{content}"

        frame = LLMMessagesAppendFrame(
            messages=[{"role": role, "content": content}],
            run_llm=run_llm,
        )
        # Preserve background/specialist deliveries across user speech interruptions.
        frame.interruptible = False
        return frame

    def build_speech_interruption_frame(self) -> InterruptionFrame:
        """Build a canonical Pipecat 1.17.0 speech-only interruption frame."""
        return InterruptionFrame()

    def describe(self) -> dict[str, Any]:
        """Return redacted provider discovery metadata safe for /health and /api/v1/providers."""
        model = self.default_model()
        return {
            "provider_id": self.provider_id,
            "display_name": self.display_name,
            "configured": self.is_configured(),
            "default_model": model,
            "default_voice": self.default_voice(),
            "supported_models": self.supported_models(),
            "capabilities": self.capabilities(model).model_dump(mode="json"),
        }
