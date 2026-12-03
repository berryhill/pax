"""Shared vLLM-Omni full-duplex adapter and native S2S providers (Realtime-Venus Omni & MiniCPM-o 4.5).

Implements:
- VllmOmniDuplexLLMService: Pipecat LLMService speaking vLLM-Omni's `/v1/realtime?duplex=1`
  WebSocket protocol (16 kHz PCM16 in / 24 kHz PCM16 out, `overlap_policy="listen_only"`,
  `playback_commit_policy="ack_only"`, `playback.ack` commitment tracking, >=1 FPS video
  and single-still image frames, mid-session uninterruptible context injection, and direct
  bridging of Venus `<delegate>` / realtime `delegate` tool calls into Pax's shipped WS7
  SpecialistDelegationCoordinator and WS6 MultiBridgeExecutionPlane — without duplicating
  Realtime-Venus-Harness's standalone planner).
- RealtimeVenusProvider (Priority 1 local native S2S, Refs #85).
- MiniCpmOProvider (Priority 2 local native S2S, Refs #86).
"""

from __future__ import annotations

import asyncio
import base64
import io
import json
import logging
import re
import time
from typing import Any, Awaitable, Callable
from urllib.parse import urlsplit, urlunsplit

from PIL import Image
from pipecat.frames.frames import (
    CancelFrame,
    EndFrame,
    Frame,
    InputAudioRawFrame,
    InputImageRawFrame,
    InterruptionFrame,
    LLMFullResponseEndFrame,
    LLMFullResponseStartFrame,
    LLMMessagesAppendFrame,
    OutputAudioRawFrame,
    StartFrame,
    TranscriptionFrame,
    TTSTextFrame,
    UserImageRawFrame,
)
from pipecat.processors.frame_processor import FrameDirection
from pipecat.services.llm_service import LLMService
from pipecat.services.settings import LLMSettings

from pax_pipecat.config import VllmOmniEndpointConfig
from pax_pipecat.providers.base import PrimaryS2SProvider
from pax_pipecat.providers.capabilities import (
    ProviderCapabilities,
    ProviderNotConfiguredError,
    SessionProviderSpec,
)

logger = logging.getLogger(__name__)

_DELEGATE_TAG_RE = re.compile(r"<delegate>(.*?)</delegate>", flags=re.S | re.I)

DelegateCallback = Callable[[str, str | None], Awaitable[dict[str, Any] | str | None]]
WsConnector = Callable[[str, dict[str, str]], Awaitable[Any]]


async def _default_ws_connect(url: str, headers: dict[str, str]) -> Any:
    import websockets

    return await websockets.connect(
        url,
        additional_headers=headers or None,
        max_size=16 * 1024 * 1024,
        ping_interval=20.0,
        ping_timeout=20.0,
    )


def _encode_rgb_to_jpeg_b64(raw_bytes: bytes, size: tuple[int, int], fmt: str | None) -> str:
    mode = (fmt or "RGB").upper()
    if mode not in {"RGB", "RGBA", "L"}:
        mode = "RGB"
    img = Image.frombytes(mode, size, raw_bytes)
    if img.mode != "RGB":
        img = img.convert("RGB")
    buf = io.BytesIO()
    img.save(buf, format="JPEG", quality=80)
    return base64.b64encode(buf.getvalue()).decode("ascii")


class VllmOmniDuplexLLMService(LLMService):
    """Pipecat LLMService bridging SmallWebRTC pipelines to vLLM-Omni `/v1/realtime?duplex=1`."""

    def __init__(
        self,
        *,
        endpoint: VllmOmniEndpointConfig,
        provider_id: str,
        model: str,
        system_instruction: str,
        voice: str = "native",
        reference_audio_path: str | None = None,
        enable_delegate_tool: bool = True,
        ws_connector: WsConnector | None = None,
        delegate_callback: DelegateCallback | None = None,
        **kwargs: Any,
    ) -> None:
        super().__init__(
            settings=LLMSettings(
                model=model,
                system_instruction=system_instruction,
                temperature=None,
                max_tokens=None,
                top_p=None,
                top_k=None,
                frequency_penalty=None,
                presence_penalty=None,
                seed=None,
                filter_incomplete_user_turns=False,
                user_turn_completion_config=None,
            ),
            **kwargs,
        )
        self._endpoint = endpoint
        self.provider_id = provider_id
        self.model = model
        self.system_instruction = system_instruction
        self.voice = voice
        self.reference_audio_path = reference_audio_path or endpoint.reference_audio_path
        self.enable_delegate_tool = enable_delegate_tool
        self._ws_connector: WsConnector = ws_connector or _default_ws_connect
        self._delegate_callback: DelegateCallback | None = delegate_callback

        self._ws: Any = None
        self._recv_task: asyncio.Task[None] | None = None
        self._send_lock = asyncio.Lock()
        self._connected = False
        self._closing = False

        # Duplex protocol & real-time telemetry state
        self._audio_unit_seq = 0
        self._current_epoch = 0
        self._in_response = False
        self._inline_delegate_buf = ""
        self._playback_acks_sent = 0
        self._delegations_dispatched = 0
        self._interruptions_sent = 0
        self._semantic_interruptions_received = 0
        self._last_interrupt_sent_ts: float | None = None
        self._control_event_latencies_ms: list[float] = []
        self._barge_in_confirm_latencies_ms: list[float] = []
        self._active_delegate_tasks: set[asyncio.Task[Any]] = set()

    def set_delegate_callback(self, callback: DelegateCallback) -> None:
        """Bind direct asynchronous delegation (WS7 SpecialistDelegationCoordinator / Pax Bridge)."""
        self._delegate_callback = callback

    def runtime_stats(self) -> dict[str, Any]:
        return {
            "provider_id": self.provider_id,
            "model": self.model,
            "connected": self._connected,
            "audio_units_sent": self._audio_unit_seq,
            "playback_acks_sent": self._playback_acks_sent,
            "delegations_dispatched": self._delegations_dispatched,
            "interruptions_sent": self._interruptions_sent,
            "semantic_interruptions_received": self._semantic_interruptions_received,
            "control_event_samples": len(self._control_event_latencies_ms),
            "barge_in_confirm_samples": len(self._barge_in_confirm_latencies_ms),
        }

    def _build_session_update_payload(self) -> dict[str, Any]:
        tools: list[dict[str, Any]] = []
        if self.enable_delegate_tool:
            tools.append(
                {
                    "type": "function",
                    "name": "delegate",
                    "description": (
                        "Asynchronously delegate heavy reasoning, research, coding, browser automation, "
                        "or Pax Bridge / Hermes / agy agent execution without interrupting live speech."
                    ),
                    "parameters": {
                        "type": "object",
                        "properties": {
                            "question": {
                                "type": "string",
                                "description": "Natural-language task or question to execute asynchronously.",
                            }
                        },
                        "required": ["question"],
                    },
                }
            )

        session_cfg: dict[str, Any] = {
            "model": self.model,
            "instructions": self.system_instruction,
            "modalities": ["audio", "text"],
            "input_audio_format": "pcm16",
            "output_audio_format": "pcm16",
            "input_audio_sample_rate": self._endpoint.input_sample_rate,
            "output_audio_sample_rate": self._endpoint.output_sample_rate,
            "duplex": {
                "overlap_policy": self._endpoint.overlap_policy,
                "playback_commit_policy": self._endpoint.playback_commit_policy,
            },
            "tools": tools,
        }
        if self.reference_audio_path:
            session_cfg["audio_params"] = {
                "voice_cloning": {"reference_audio_path": self.reference_audio_path}
            }
        return {"type": "session.update", "session": session_cfg}

    async def connect(self) -> None:
        if self._connected:
            return
        url = self._endpoint.build_realtime_ws_url()
        headers: dict[str, str] = {}
        if self._endpoint.api_key:
            headers["Authorization"] = f"Bearer {self._endpoint.api_key}"
        self._closing = False
        self._ws = await self._ws_connector(url, headers)
        self._connected = True
        await self._send_json(self._build_session_update_payload())
        self._recv_task = asyncio.create_task(
            self._receive_loop(),
            name=f"pax-vllm-omni-recv-{self.provider_id}",
        )

    async def disconnect(self) -> None:
        self._closing = True
        self._connected = False
        for task in list(self._active_delegate_tasks):
            if not task.done():
                task.cancel()
        if self._active_delegate_tasks:
            await asyncio.gather(*self._active_delegate_tasks, return_exceptions=True)
        self._active_delegate_tasks.clear()

        if self._recv_task is not None and not self._recv_task.done():
            self._recv_task.cancel()
            try:
                await self._recv_task
            except asyncio.CancelledError:
                pass
        self._recv_task = None

        ws = self._ws
        self._ws = None
        if ws is not None:
            try:
                await ws.close()
            except Exception:
                pass

    async def _send_json(self, payload: dict[str, Any]) -> None:
        ws = self._ws
        if ws is None or not self._connected:
            return
        raw = json.dumps(payload, separators=(",", ":"))
        async with self._send_lock:
            await ws.send(raw)

    async def process_frame(self, frame: Frame, direction: FrameDirection) -> None:
        await super().process_frame(frame, direction)

        if isinstance(frame, StartFrame):
            await self.connect()
            await self.push_frame(frame, direction)
            return

        if isinstance(frame, (EndFrame, CancelFrame)):
            await self.disconnect()
            await self.push_frame(frame, direction)
            return

        if isinstance(frame, InterruptionFrame):
            t0 = time.perf_counter()
            self._last_interrupt_sent_ts = t0
            self._current_epoch += 1
            self._in_response = False
            self._inline_delegate_buf = ""
            await self._send_json(
                {
                    "type": "response.cancel",
                    "epoch": self._current_epoch,
                    "scope": "speech_only",
                }
            )
            self._interruptions_sent += 1
            self._control_event_latencies_ms.append(round((time.perf_counter() - t0) * 1000.0, 3))
            await self.push_frame(frame, direction)
            return

        if isinstance(frame, InputAudioRawFrame):
            self._audio_unit_seq += 1
            b64_audio = base64.b64encode(frame.audio).decode("ascii")
            await self._send_json(
                {
                    "type": "input_audio_buffer.append",
                    "audio": b64_audio,
                    "unit_id": self._audio_unit_seq,
                    "sample_rate": frame.sample_rate,
                }
            )
            return

        if isinstance(frame, UserImageRawFrame):
            b64_jpeg = _encode_rgb_to_jpeg_b64(frame.image, frame.size, frame.format)
            content: list[dict[str, Any]] = [
                {"type": "input_image", "image_base64": b64_jpeg, "mime_type": "image/jpeg"}
            ]
            if frame.text:
                content.append({"type": "input_text", "text": frame.text})
            await self._send_json(
                {
                    "type": "conversation.item.create",
                    "item": {
                        "type": "message",
                        "role": "user",
                        "content": content,
                    },
                    "audio_unit_id": self._audio_unit_seq,
                }
            )
            if frame.run_llm:
                await self._send_json({"type": "response.create"})
            return

        if isinstance(frame, InputImageRawFrame):
            b64_jpeg = _encode_rgb_to_jpeg_b64(frame.image, frame.size, frame.format)
            await self._send_json(
                {
                    "type": "input_video_frame.append",
                    "image_base64": b64_jpeg,
                    "mime_type": "image/jpeg",
                    "audio_unit_id": self._audio_unit_seq,
                }
            )
            return

        if isinstance(frame, LLMMessagesAppendFrame):
            t0 = time.perf_counter()
            for msg in frame.messages:
                role = str(msg.get("role") or "developer")
                content_text = str(msg.get("content") or "").strip()
                if not content_text:
                    continue
                await self._send_json(
                    {
                        "type": "conversation.item.create",
                        "item": {
                            "type": "message",
                            "role": role,
                            "content": [{"type": "input_text", "text": content_text}],
                        },
                        "interruptible": False,
                    }
                )
            if frame.run_llm and not self._in_response:
                await self._send_json({"type": "response.create"})
            self._control_event_latencies_ms.append(round((time.perf_counter() - t0) * 1000.0, 3))
            return

        await self.push_frame(frame, direction)

    async def _receive_loop(self) -> None:
        ws = self._ws
        if ws is None:
            return
        try:
            async for raw in ws:
                if self._closing:
                    break
                if isinstance(raw, bytes):
                    raw = raw.decode("utf-8", errors="replace")
                try:
                    event = json.loads(raw)
                except json.JSONDecodeError:
                    logger.debug("Ignoring non-JSON message from vLLM-Omni (%s)", self.provider_id)
                    continue
                if isinstance(event, dict):
                    await self._handle_server_event(event)
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            if not self._closing:
                logger.warning("vLLM-Omni duplex WS loop ended (%s): %s", self.provider_id, exc)
        finally:
            self._connected = False

    async def _handle_server_event(self, event: dict[str, Any]) -> None:
        ev_type = str(event.get("type") or "")

        if ev_type == "response.created":
            self._in_response = True
            self._inline_delegate_buf = ""
            await self.push_frame(LLMFullResponseStartFrame())
            return

        if ev_type in {"response.audio.delta", "output_audio.delta"}:
            b64 = event.get("delta") or event.get("audio") or ""
            if isinstance(b64, str) and b64:
                pcm_bytes = base64.b64decode(b64)
                await self.push_frame(
                    OutputAudioRawFrame(
                        audio=pcm_bytes,
                        sample_rate=self._endpoint.output_sample_rate,
                        num_channels=1,
                    )
                )
                self._playback_acks_sent += 1
                await self._send_json(
                    {
                        "type": "playback.ack",
                        "item_id": event.get("item_id"),
                        "chunk_id": event.get("chunk_id") or self._playback_acks_sent,
                        "epoch": event.get("epoch", self._current_epoch),
                        "bytes_played": len(pcm_bytes),
                    }
                )
            return

        if ev_type in {"response.audio_transcript.delta", "response.text.delta"}:
            delta = str(event.get("delta") or "")
            if not delta:
                return
            spoken = await self._consume_text_and_extract_delegates(delta)
            if spoken:
                await self.push_frame(TTSTextFrame(text=spoken, text_type="word"))
            return

        if ev_type == "response.function_call_arguments.done":
            fn_name = str(event.get("name") or "")
            call_id = str(event.get("call_id") or "") or None
            raw_args = event.get("arguments") or "{}"
            try:
                args = json.loads(raw_args) if isinstance(raw_args, str) else dict(raw_args)
            except Exception:
                args = {"question": str(raw_args)}

            if fn_name == "delegate":
                prompt = str(args.get("question") or args.get("prompt") or "").strip()
                if prompt:
                    self._schedule_delegation(prompt, call_id=call_id)
            return

        if ev_type == "conversation.item.input_audio_transcription.completed":
            transcript = str(event.get("transcript") or "").strip()
            if transcript:
                await self.push_frame(
                    TranscriptionFrame(
                        text=transcript,
                        user_id=str(event.get("user_id") or ""),
                        timestamp=str(time.time()),
                    )
                )
            return

        if ev_type in {"input_audio_buffer.speech_started", "duplex.semantic_interruption"}:
            self._semantic_interruptions_received += 1
            if self._last_interrupt_sent_ts is not None:
                delta_ms = round((time.perf_counter() - self._last_interrupt_sent_ts) * 1000.0, 2)
                self._barge_in_confirm_latencies_ms.append(delta_ms)
                self._last_interrupt_sent_ts = None
            return

        if ev_type == "response.done":
            leftover = self._inline_delegate_buf
            self._inline_delegate_buf = ""
            if leftover and "<delegate" not in leftover.lower():
                await self.push_frame(TTSTextFrame(text=leftover, text_type="word"))
            self._in_response = False
            await self.push_frame(LLMFullResponseEndFrame())
            return

    async def _consume_text_and_extract_delegates(self, delta: str) -> str:
        """Intercept inline `<delegate>...</delegate>` blocks so raw XML is never spoken aloud."""
        combined = self._inline_delegate_buf + delta
        lowered = combined.lower()

        if "<delegate" not in lowered:
            # Hold back trailing partial `<` prefix that might be starting `<delegate>`
            lt_idx = combined.rfind("<")
            if lt_idx != -1 and "<delegate>".startswith(lowered[lt_idx:]):
                self._inline_delegate_buf = combined[lt_idx:]
                return combined[:lt_idx]
            self._inline_delegate_buf = ""
            return combined

        spoken_parts: list[str] = []
        cursor = 0
        for match in _DELEGATE_TAG_RE.finditer(combined):
            spoken_parts.append(combined[cursor : match.start()])
            prompt = match.group(1).strip()
            if prompt:
                self._schedule_delegation(prompt, call_id=None)
            cursor = match.end()

        tail = combined[cursor:]
        if "<delegate" in tail.lower():
            # Incomplete closing tag; buffer until `</delegate>` arrives
            start_tag = tail.lower().find("<delegate")
            spoken_parts.append(tail[:start_tag])
            self._inline_delegate_buf = tail[start_tag:]
        else:
            spoken_parts.append(tail)
            self._inline_delegate_buf = ""
        return "".join(spoken_parts)

    def _schedule_delegation(self, prompt: str, *, call_id: str | None) -> None:
        self._delegations_dispatched += 1
        cb = self._delegate_callback
        if cb is None:
            logger.info("No delegation callback bound for %s prompt=%r", self.provider_id, prompt[:80])
            return

        async def _run() -> None:
            try:
                outcome = await cb(prompt, call_id)
                if call_id and outcome is not None and self._connected:
                    output_str = (
                        outcome if isinstance(outcome, str) else json.dumps(outcome, default=str)
                    )
                    await self._send_json(
                        {
                            "type": "conversation.item.create",
                            "item": {
                                "type": "function_call_output",
                                "call_id": call_id,
                                "output": output_str,
                            },
                        }
                    )
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                logger.warning("Async delegation callback error (%s): %s", self.provider_id, exc)

        task = asyncio.create_task(_run(), name=f"pax-venus-delegate-{self._delegations_dispatched}")
        self._active_delegate_tasks.add(task)
        task.add_done_callback(self._active_delegate_tasks.discard)


class RealtimeVenusProvider(PrimaryS2SProvider):
    """Priority 1 local native S2S provider: Realtime-Venus Omni via vLLM-Omni."""

    provider_id = "realtime_venus"
    display_name = "Realtime-Venus Omni (1st Native S2S)"

    RECOMMENDED_MODELS: tuple[str, ...] = (
        "inclusionAI/Realtime-Venus-Omni",
        "inclusionAI/Realtime-Venus-Audio",
    )

    def __init__(self, config: Any, *, ws_connector: WsConnector | None = None) -> None:
        self._config = config
        self._ws_connector = ws_connector

    def _endpoint(self) -> VllmOmniEndpointConfig:
        ep = getattr(self._config, "realtime_venus", None)
        if ep is not None:
            return ep
        return VllmOmniEndpointConfig(
            base_url="",
            model=self.RECOMMENDED_MODELS[0],
            voice="native",
            deploy_config="vllm_omni/deploy/realtime_venus_omni.yaml",
        )

    def is_configured(self) -> bool:
        return self._endpoint().is_configured

    def default_model(self) -> str:
        return self._endpoint().model

    def default_voice(self) -> str:
        return self._endpoint().voice

    def supported_models(self) -> list[str]:
        models = list(self.RECOMMENDED_MODELS)
        cur = self.default_model()
        if cur and cur not in models:
            models.insert(0, cur)
        return models

    def capabilities(self, model: str | None = None) -> ProviderCapabilities:
        target = (model or self.default_model()).strip().lower()
        is_audio_only = "audio" in target and "omni" not in target
        ep = self._endpoint()
        return ProviderCapabilities(
            supports_audio_in=True,
            supports_audio_out=True,
            input_sample_rate=ep.input_sample_rate,
            output_sample_rate=ep.output_sample_rate,
            supports_full_duplex=True,
            supports_video_stream=not is_audio_only,
            max_recommended_fps=0 if is_audio_only else ep.max_recommended_fps,
            supports_single_image=not is_audio_only,
            supports_native_tools=True,
            supports_async_tool_streaming=True,
            supports_context_injection=True,
            supports_voice_selection=False,
            supports_voice_cloning_ref=True,
            supports_session_resumption=False,
            supports_server_vad=True,
            supports_user_transcription=True,
            max_session_duration_sec=None,
        )

    def build_llm_service(self, spec: SessionProviderSpec) -> VllmOmniDuplexLLMService:
        ep = self._endpoint()
        if not ep.is_configured:
            raise ProviderNotConfiguredError(
                "PAX_PIPECAT_REALTIME_VENUS_URL is required to start a Realtime-Venus Omni session",
                details={"provider_id": self.provider_id},
            )
        model = (spec.model or ep.model).strip()
        instruction = (
            spec.system_instruction
            if spec.system_instruction is not None
            else self._config.system_instruction
        )
        return VllmOmniDuplexLLMService(
            endpoint=ep,
            provider_id=self.provider_id,
            model=model,
            system_instruction=instruction,
            voice=spec.voice or ep.voice,
            reference_audio_path=spec.reference_voice_path or ep.reference_audio_path,
            enable_delegate_tool=True,
            ws_connector=self._ws_connector,
        )

    def describe(self) -> dict[str, Any]:
        base = super().describe()
        base["priority_rank"] = 1
        base["runtime"] = "vllm-omni"
        base["endpoint"] = self._endpoint().redacted()
        return base


class MiniCpmOProvider(PrimaryS2SProvider):
    """Priority 2 local native S2S provider: MiniCPM-o 4.5 via shared vLLM-Omni duplex adapter."""

    provider_id = "minicpm_o"
    display_name = "MiniCPM-o 4.5 (2nd Native S2S)"

    RECOMMENDED_MODELS: tuple[str, ...] = (
        "openbmb/MiniCPM-o-4_5",
        "openbmb/MiniCPM-o-4_5-awq",
    )

    def __init__(self, config: Any, *, ws_connector: WsConnector | None = None) -> None:
        self._config = config
        self._ws_connector = ws_connector

    def _endpoint(self) -> VllmOmniEndpointConfig:
        ep = getattr(self._config, "minicpm_o", None)
        if ep is not None:
            return ep
        return VllmOmniEndpointConfig(
            base_url="",
            model=self.RECOMMENDED_MODELS[0],
            voice="native",
            deploy_config="vllm_omni/deploy/minicpmo_4_5_duplex.yaml",
        )

    def is_configured(self) -> bool:
        return self._endpoint().is_configured

    def default_model(self) -> str:
        return self._endpoint().model

    def default_voice(self) -> str:
        return self._endpoint().voice

    def supported_models(self) -> list[str]:
        models = list(self.RECOMMENDED_MODELS)
        cur = self.default_model()
        if cur and cur not in models:
            models.insert(0, cur)
        return models

    def capabilities(self, model: str | None = None) -> ProviderCapabilities:
        ep = self._endpoint()
        return ProviderCapabilities(
            supports_audio_in=True,
            supports_audio_out=True,
            input_sample_rate=ep.input_sample_rate,
            output_sample_rate=ep.output_sample_rate,
            supports_full_duplex=True,
            supports_video_stream=True,
            max_recommended_fps=ep.max_recommended_fps,
            supports_single_image=True,
            supports_native_tools=True,
            supports_async_tool_streaming=False,
            supports_context_injection=True,
            supports_voice_selection=False,
            supports_voice_cloning_ref=True,
            supports_session_resumption=False,
            supports_server_vad=True,
            supports_user_transcription=True,
            max_session_duration_sec=None,
        )

    def build_llm_service(self, spec: SessionProviderSpec) -> VllmOmniDuplexLLMService:
        ep = self._endpoint()
        if not ep.is_configured:
            raise ProviderNotConfiguredError(
                "PAX_PIPECAT_MINICPM_O_URL is required to start a MiniCPM-o 4.5 session",
                details={"provider_id": self.provider_id},
            )
        model = (spec.model or ep.model).strip()
        instruction = (
            spec.system_instruction
            if spec.system_instruction is not None
            else self._config.system_instruction
        )
        return VllmOmniDuplexLLMService(
            endpoint=ep,
            provider_id=self.provider_id,
            model=model,
            system_instruction=instruction,
            voice=spec.voice or ep.voice,
            reference_audio_path=spec.reference_voice_path or ep.reference_audio_path,
            enable_delegate_tool=True,
            ws_connector=self._ws_connector,
        )

    def describe(self) -> dict[str, Any]:
        base = super().describe()
        base["priority_rank"] = 2
        base["runtime"] = "vllm-omni"
        base["endpoint"] = self._endpoint().redacted()
        return base
