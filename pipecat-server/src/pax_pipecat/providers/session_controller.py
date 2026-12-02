"""Per-session controller normalizing S2S interruption, context injection, and errors."""

from __future__ import annotations

import io
import time
from dataclasses import dataclass, field
from typing import Any

from PIL import Image
from pipecat.frames.frames import InputImageRawFrame, UserImageRawFrame
from pipecat.pipeline.worker import PipelineWorker

from pax_pipecat.observability import SessionMetricsCollector
from pax_pipecat.providers.base import PrimaryS2SProvider
from pax_pipecat.providers.capabilities import (
    CapabilityValidationResult,
    ProviderCapabilities,
    ProviderLifecycleError,
    UnsupportedCapabilityError,
)


@dataclass
class SessionErrorRecord:
    ts: float
    code: str
    message: str
    fatal: bool = False


@dataclass
class Lane2SessionController:
    """Owns the single primary S2S provider lifecycle for an active Lane 2 session."""

    session_id: str
    provider: PrimaryS2SProvider
    model: str
    voice: str
    capabilities: ProviderCapabilities
    validation: CapabilityValidationResult
    worker: PipelineWorker
    metrics: SessionMetricsCollector
    errors: list[SessionErrorRecord] = field(default_factory=list)
    context_injections: int = 0
    image_injections: int = 0
    speech_interruptions: int = 0

    @property
    def active(self) -> bool:
        return self.metrics.ended_at is None and not self.worker.has_finished()

    async def inject_context(
        self,
        text: str,
        *,
        role: str = "developer",
        run_llm: bool = True,
        provenance: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        """Inject asynchronous context into an active session without losing it on barge-in."""
        if not self.active:
            raise ProviderLifecycleError(
                f"Session '{self.session_id}' is not active",
                code="SESSION_INACTIVE",
                details={"session_id": self.session_id},
            )
        frame = self.provider.build_context_injection_frame(
            text,
            model=self.model,
            role=role,
            run_llm=run_llm,
            provenance=provenance,
        )
        await self.worker.queue_frame(frame)
        self.context_injections += 1
        return {
            "session_id": self.session_id,
            "injected": True,
            "interruptible": frame.interruptible,
            "run_llm": run_llm,
            "count": self.context_injections,
        }

    async def inject_image(
        self,
        image_bytes: bytes,
        *,
        caption: str | None = None,
        run_llm: bool = True,
        mode: str = "still",
        user_id: str = "",
    ) -> dict[str, Any]:
        """Inject a decoded RGB image frame (Meta glasses still or camera snapshot) into the session."""
        if not self.active:
            raise ProviderLifecycleError(
                f"Session '{self.session_id}' is not active",
                code="SESSION_INACTIVE",
                details={"session_id": self.session_id},
            )
        if mode == "stream":
            if not self.capabilities.supports_video_stream:
                raise UnsupportedCapabilityError(
                    f"Provider '{self.provider.provider_id}' model '{self.model}' does not support video streaming",
                    code="VISION_UNSUPPORTED",
                    details={"provider_id": self.provider.provider_id, "model": self.model, "mode": mode},
                )
        else:
            if not (self.capabilities.supports_single_image or self.capabilities.supports_video_stream):
                raise UnsupportedCapabilityError(
                    f"Provider '{self.provider.provider_id}' model '{self.model}' does not support single image input",
                    code="VISION_UNSUPPORTED",
                    details={"provider_id": self.provider.provider_id, "model": self.model, "mode": mode},
                )
        try:
            with Image.open(io.BytesIO(image_bytes)) as img:
                rgb = img.convert("RGB")
                size = rgb.size
                raw_rgb = rgb.tobytes()
        except Exception as exc:
            raise ValueError(f"Invalid image payload: {exc}") from exc

        if mode == "stream":
            frame: InputImageRawFrame | UserImageRawFrame = InputImageRawFrame(
                image=raw_rgb,
                size=size,
                format="RGB",
            )
        else:
            frame = UserImageRawFrame(
                image=raw_rgb,
                size=size,
                format="RGB",
                user_id=user_id,
                text=caption.strip() if caption and caption.strip() else None,
                append_to_context=True,
                run_llm=run_llm,
            )

        await self.worker.queue_frame(frame)
        self.image_injections += 1
        return {
            "session_id": self.session_id,
            "injected": True,
            "mode": mode,
            "width": size[0],
            "height": size[1],
            "run_llm": run_llm if mode != "stream" else False,
            "count": self.image_injections,
        }

    async def interrupt_speech(self) -> dict[str, Any]:
        """Cancel active spoken output only (background tasks continue unaffected)."""
        if not self.active:
            raise ProviderLifecycleError(
                f"Session '{self.session_id}' is not active",
                code="SESSION_INACTIVE",
                details={"session_id": self.session_id},
            )
        frame = self.provider.build_speech_interruption_frame()
        await self.worker.queue_frame(frame)
        self.speech_interruptions += 1
        return {
            "session_id": self.session_id,
            "interrupted": True,
            "scope": "speech_only",
            "count": self.speech_interruptions,
        }

    def record_error(self, code: str, message: str, *, fatal: bool = False) -> None:
        self.errors.append(SessionErrorRecord(ts=time.time(), code=code, message=message, fatal=fatal))
        if len(self.errors) > 50:
            del self.errors[: len(self.errors) - 50]

    def summary(self) -> dict[str, Any]:
        base = self.metrics.summary()
        base.update(
            {
                "voice": self.voice,
                "capabilities": self.capabilities.model_dump(mode="json"),
                "effective_media": self.validation.model_dump(mode="json"),
                "context_injections": self.context_injections,
                "image_injections": self.image_injections,
                "speech_interruptions": self.speech_interruptions,
                "error_count": len(self.errors),
                "recent_errors": [
                    {"ts": e.ts, "code": e.code, "message": e.message, "fatal": e.fatal}
                    for e in self.errors[-5:]
                ],
            }
        )
        return base
