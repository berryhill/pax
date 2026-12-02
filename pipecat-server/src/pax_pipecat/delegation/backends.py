"""Pluggable silent specialist backends (Cloud APIs, Gemini REST, Hermes/agy bridge agents, optional local GPUs)."""

from __future__ import annotations

import re
from abc import ABC, abstractmethod
from typing import Any

import httpx

from pax_pipecat.delegation.models import (
    DelegationRequest,
    SpecialistEndpointConfig,
    SpecialistOutput,
)
from pax_pipecat.execution.plane import MultiBridgeExecutionPlane

_THINK_TAG_RE = re.compile(r"<think>(.*?)</think>", re.DOTALL | re.IGNORECASE)

DEFAULT_SPECIALIST_SYSTEM_PROMPT = (
    "You are an asynchronous backend specialist supporting Pax's primary voice model. "
    "Never address the user directly with markdown formatting or lists. Return concise, "
    "accurate, factual findings that the primary conversational model can relay naturally."
)


def split_thinking(content: str) -> tuple[str, str | None]:
    """Separate optional <think>...</think> reasoning traces (e.g. Qwen3 / Qwen3-Omni-Thinking)."""
    matches = _THINK_TAG_RE.findall(content)
    cleaned = _THINK_TAG_RE.sub("", content).strip()
    reasoning = "\n".join(m.strip() for m in matches if m.strip()) or None
    return cleaned or content.strip(), reasoning


class SpecialistBackend(ABC):
    """Abstract silent specialist backend (never emits user-facing audio)."""

    def __init__(self, config: SpecialistEndpointConfig) -> None:
        self.config = config

    @property
    def name(self) -> str:
        return self.config.name

    @property
    def kind(self) -> str:
        return self.config.kind

    @abstractmethod
    async def execute(self, request: DelegationRequest) -> SpecialistOutput:
        """Execute a specialist reasoning, vision, or agent task asynchronously."""

    async def close(self) -> None:
        """Release persistent transport resources."""


class OpenAICompatibleSpecialistBackend(SpecialistBackend):
    """HTTP specialist backend for Cloud OpenAI-compatible APIs, GPU 1 (Qwen3 8B / Qwen3-VL 8B), or GB10 (Qwen3-Omni)."""

    def __init__(
        self,
        config: SpecialistEndpointConfig,
        *,
        http_client: httpx.AsyncClient | None = None,
    ) -> None:
        super().__init__(config)
        if not config.base_url:
            raise ValueError(f"Specialist '{config.name}' requires base_url")
        self._base_url = config.base_url.rstrip("/")
        self._owns_client = http_client is None
        self._client = http_client or httpx.AsyncClient(
            timeout=httpx.Timeout(config.default_timeout_sec)
        )

    async def close(self) -> None:
        if self._owns_client:
            await self._client.aclose()

    def _default_model(self) -> str:
        return {
            "qwen3_8b": "Qwen/Qwen3-8B",
            "qwen3_vl_8b": "Qwen/Qwen3-VL-8B-Instruct",
            "qwen3_omni": "Qwen/Qwen3-Omni-30B-A3B-Instruct",
        }.get(self.config.kind, "gpt-4o-mini")

    async def execute(self, request: DelegationRequest) -> SpecialistOutput:
        if self._base_url.endswith("/chat/completions"):
            endpoint = self._base_url
        elif self._base_url.endswith("/v1"):
            endpoint = f"{self._base_url}/chat/completions"
        else:
            endpoint = f"{self._base_url}/v1/chat/completions"

        model = self.config.model or self._default_model()
        messages: list[dict[str, Any]] = [
            {"role": "system", "content": DEFAULT_SPECIALIST_SYSTEM_PROMPT}
        ]
        if request.context_summary:
            messages.append(
                {
                    "role": "system",
                    "content": f"Session context summary:\n{request.context_summary}",
                }
            )

        if request.image_base64 and self.config.supports_vision:
            user_content: Any = [
                {"type": "text", "text": request.prompt},
                {
                    "type": "image_url",
                    "image_url": {"url": f"data:image/jpeg;base64,{request.image_base64}"},
                },
            ]
        else:
            user_content = request.prompt
        messages.append({"role": "user", "content": user_content})

        headers = {"Content-Type": "application/json"}
        if self.config.api_key:
            headers["Authorization"] = f"Bearer {self.config.api_key}"

        timeout_sec = request.timeout_sec or self.config.default_timeout_sec
        resp = await self._client.post(
            endpoint,
            json={"model": model, "messages": messages, "stream": False},
            headers=headers,
            timeout=timeout_sec,
        )
        resp.raise_for_status()
        data = resp.json()

        choices = data.get("choices") or []
        if not choices:
            raise RuntimeError(f"Specialist '{self.name}' returned empty choices")
        msg = choices[0].get("message") or {}
        raw_content = msg.get("content")
        if isinstance(raw_content, list):
            parts = [
                str(part.get("text", ""))
                for part in raw_content
                if isinstance(part, dict) and part.get("type") == "text"
            ]
            raw_text = "\n".join(p for p in parts if p).strip()
        else:
            raw_text = str(raw_content or "").strip()

        cleaned_text, reasoning = split_thinking(raw_text)
        return SpecialistOutput(
            text=cleaned_text,
            structured={
                "finish_reason": choices[0].get("finish_reason"),
                "specialist_kind": self.config.kind,
                "deployment_tier": self.config.deployment_tier,
                "used_vision": bool(request.image_base64 and self.config.supports_vision),
            },
            model=str(data.get("model") or model),
            reasoning_summary=reasoning,
            usage=data.get("usage") if isinstance(data.get("usage"), dict) else {},
        )


class GeminiRestSpecialistBackend(SpecialistBackend):
    """Cloud reasoning/multimodal specialist calling Google Gemini REST generateContent directly."""

    DEFAULT_BASE_URL = "https://generativelanguage.googleapis.com/v1beta"

    def __init__(
        self,
        config: SpecialistEndpointConfig,
        *,
        http_client: httpx.AsyncClient | None = None,
    ) -> None:
        super().__init__(config)
        if not config.api_key:
            raise ValueError(f"Gemini specialist '{config.name}' requires api_key")
        self._base_url = (config.base_url or self.DEFAULT_BASE_URL).rstrip("/")
        self._owns_client = http_client is None
        self._client = http_client or httpx.AsyncClient(
            timeout=httpx.Timeout(config.default_timeout_sec)
        )

    async def close(self) -> None:
        if self._owns_client:
            await self._client.aclose()

    async def execute(self, request: DelegationRequest) -> SpecialistOutput:
        model = (self.config.model or "gemini-2.5-flash").removeprefix("models/")
        endpoint = f"{self._base_url}/models/{model}:generateContent"

        parts: list[dict[str, Any]] = []
        if request.context_summary:
            parts.append({"text": f"Session context:\n{request.context_summary}\n\nTask:\n{request.prompt}"})
        else:
            parts.append({"text": request.prompt})
        if request.image_base64 and self.config.supports_vision:
            parts.append(
                {
                    "inline_data": {
                        "mime_type": "image/jpeg",
                        "data": request.image_base64,
                    }
                }
            )

        payload = {
            "system_instruction": {"parts": [{"text": DEFAULT_SPECIALIST_SYSTEM_PROMPT}]},
            "contents": [{"role": "user", "parts": parts}],
        }
        timeout_sec = request.timeout_sec or self.config.default_timeout_sec
        resp = await self._client.post(
            endpoint,
            params={"key": self.config.api_key},
            json=payload,
            timeout=timeout_sec,
        )
        resp.raise_for_status()
        data = resp.json()

        candidates = data.get("candidates") or []
        if not candidates:
            raise RuntimeError(f"Gemini specialist '{self.name}' returned no candidates")
        out_parts = ((candidates[0].get("content") or {}).get("parts")) or []
        text = "\n".join(str(p.get("text", "")) for p in out_parts if isinstance(p, dict) and p.get("text")).strip()
        usage = data.get("usageMetadata") if isinstance(data.get("usageMetadata"), dict) else {}
        return SpecialistOutput(
            text=text,
            structured={
                "specialist_kind": "gemini",
                "deployment_tier": self.config.deployment_tier,
                "used_vision": bool(request.image_base64 and self.config.supports_vision),
            },
            model=model,
            usage=usage,
        )


class BridgeAgentSpecialistBackend(SpecialistBackend):
    """Reuses existing Pax Fleet Bridge execution agents (Hermes / agy) without duplicating agent runtimes."""

    def __init__(
        self,
        config: SpecialistEndpointConfig,
        execution_plane: MultiBridgeExecutionPlane,
    ) -> None:
        super().__init__(config)
        self._plane = execution_plane

    async def execute(self, request: DelegationRequest) -> SpecialistOutput:
        agent = self.config.agent_name or self.config.name
        args: dict[str, Any] = {
            "agent": agent,
            "prompt": request.prompt,
        }
        if self.config.bridge_name:
            args["bridge"] = self.config.bridge_name
        result = await self._plane.call_tool("dispatch_agent", args)
        text = str(result.get("summary") or result.get("text") or result)
        return SpecialistOutput(
            text=text,
            structured=result if isinstance(result, dict) else {"raw": text},
            model=f"bridge-agent:{agent}",
        )
