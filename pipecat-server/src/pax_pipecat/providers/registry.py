"""Config-driven registry for Lane 2 primary native S2S providers."""

from __future__ import annotations

from collections import OrderedDict
from typing import Any

from pax_pipecat.config import ServerConfig
from pax_pipecat.providers.base import PrimaryS2SProvider
from pax_pipecat.providers.capabilities import ProviderNotFoundError
from pax_pipecat.providers.gemini_live import GeminiLiveProvider
from pax_pipecat.providers.vllm_omni import MiniCpmOProvider, RealtimeVenusProvider


class ProviderRegistry:
    """Registry enforcing explicit provider discovery and session-start resolution."""

    def __init__(self, default_provider_id: str = "gemini_live") -> None:
        self._providers: OrderedDict[str, PrimaryS2SProvider] = OrderedDict()
        self.default_provider_id = default_provider_id

    def register(self, provider: PrimaryS2SProvider) -> None:
        self._providers[provider.provider_id] = provider

    def get(self, provider_id: str) -> PrimaryS2SProvider:
        provider = self._providers.get(provider_id)
        if provider is None:
            raise ProviderNotFoundError(
                f"Unknown Lane 2 provider '{provider_id}'",
                details={"provider_id": provider_id, "available": list(self._providers.keys())},
            )
        return provider

    def resolve(self, provider_id: str | None = None) -> PrimaryS2SProvider:
        target = (provider_id or self.default_provider_id).strip()
        return self.get(target)

    def list_providers(self) -> list[dict[str, Any]]:
        return [provider.describe() for provider in self._providers.values()]

    def provider_ids(self) -> list[str]:
        return list(self._providers.keys())


def build_default_registry(config: ServerConfig) -> ProviderRegistry:
    """Build the default Lane 2 provider registry from ServerConfig (Venus-first order)."""
    registry = ProviderRegistry(default_provider_id=config.default_provider)
    registry.register(RealtimeVenusProvider(config))
    registry.register(MiniCpmOProvider(config))
    registry.register(GeminiLiveProvider(config))
    return registry
