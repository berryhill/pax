"""Lane 2-only RoutingPolicy seam (deterministic config today; clean plug-in point for future Laya)."""

from __future__ import annotations

from abc import ABC, abstractmethod
from typing import Mapping

from pax_pipecat.delegation.models import (
    DelegationRequest,
    RoutingDecision,
    SpecialistEndpointConfig,
)


class SpecialistNotFoundError(LookupError):
    """Raised when no registered specialist satisfies the routing request."""


class RoutingPolicy(ABC):
    """Lane 2-only lightweight model selection and specialist delegation policy seam.

    Design boundary (Epic #79):
    - Operates exclusively inside Lane 2 (never selects between Lane 1 and Lane 2,
      and never becomes a dependency of commercial Lane 1 Gemini Direct).
    - Focuses on lightweight model selection and intelligent delegation only;
      never duplicates autonomous agent planning or execution handled by Hermes / agy.
    """

    policy_name: str = "base"

    @abstractmethod
    def select_specialist(
        self,
        request: DelegationRequest,
        available: Mapping[str, SpecialistEndpointConfig],
        active_counts: Mapping[str, int],
    ) -> RoutingDecision:
        """Choose the target specialist and ordered fallback chain for a delegation request."""

    def select_primary_provider(
        self,
        requested_provider: str | None,
        default_provider: str,
        available_providers: list[str],
    ) -> str:
        """Resolve session-start primary S2S provider (manual selection in initial release)."""
        if requested_provider and requested_provider.strip():
            return requested_provider.strip()
        if default_provider in available_providers:
            return default_provider
        return available_providers[0] if available_providers else default_provider


class StaticConfigRoutingPolicy(RoutingPolicy):
    """Deterministic initial Lane 2 policy honoring explicit selection & configured fallbacks."""

    policy_name: str = "static_config"

    def select_specialist(
        self,
        request: DelegationRequest,
        available: Mapping[str, SpecialistEndpointConfig],
        active_counts: Mapping[str, int],
    ) -> RoutingDecision:
        if not available:
            raise SpecialistNotFoundError("No specialists are configured on pax-pipecat-server")

        requested = (request.specialist or "").strip()
        if requested:
            if requested not in available:
                raise SpecialistNotFoundError(
                    f"Unknown specialist '{requested}' (available: {list(available.keys())})"
                )
            chosen_name = requested
            reason = "explicit_request"
        else:
            # Deterministic default: if an image is attached, prefer first vision-capable specialist
            chosen_name = self._choose_default(request, available, active_counts)
            reason = "default_capability_match"

        fallbacks: list[str] = []
        seen = {chosen_name}
        cursor = available[chosen_name].fallback_specialist
        while cursor and cursor in available and cursor not in seen:
            fallbacks.append(cursor)
            seen.add(cursor)
            cursor = available[cursor].fallback_specialist

        return RoutingDecision(
            policy_name=self.policy_name,
            selected_specialist=chosen_name,
            fallback_chain=fallbacks,
            reason=reason,
        )

    @staticmethod
    def _choose_default(
        request: DelegationRequest,
        available: Mapping[str, SpecialistEndpointConfig],
        active_counts: Mapping[str, int],
    ) -> str:
        candidates = list(available.values())
        if request.image_base64:
            vision_candidates = [c for c in candidates if c.supports_vision]
            if vision_candidates:
                candidates = vision_candidates
        # Prefer specialists with spare concurrency capacity, preserving registration order
        for cfg in candidates:
            if active_counts.get(cfg.name, 0) < cfg.max_concurrency:
                return cfg.name
        return candidates[0].name
