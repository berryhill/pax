from __future__ import annotations

import asyncio
import base64
import hashlib
import io
import logging
import os
import re
import uuid
import wave
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Awaitable, Callable

import httpx

logger = logging.getLogger(__name__)

DEFAULT_VOICE = "Aoede"
DEFAULT_TTS_MODEL = "gemini-2.5-flash-preview-tts"
DEFAULT_SAMPLE_RATE = 24000
MAX_PREVIEW_TEXT_CHARS = 240
GEMINI_API_BASE = "https://generativelanguage.googleapis.com/v1beta"

_RATE_RE = re.compile(r"rate=(\d+)", re.IGNORECASE)


@dataclass(frozen=True)
class VoiceInfo:
    name: str
    description: str


# Canonical Gemini Live / TTS prebuilt voices (kept in sync with Android ProfileEditorActivity)
PREBUILT_VOICES: tuple[VoiceInfo, ...] = (
    VoiceInfo("Achernar", "Soft"),
    VoiceInfo("Achird", "Friendly"),
    VoiceInfo("Algenib", "Gravelly"),
    VoiceInfo("Algieba", "Smooth"),
    VoiceInfo("Alnilam", "Firm"),
    VoiceInfo("Aoede", "Breezy"),
    VoiceInfo("Autonoe", "Bright"),
    VoiceInfo("Callirrhoe", "Easy-going"),
    VoiceInfo("Charon", "Informative"),
    VoiceInfo("Despina", "Smooth"),
    VoiceInfo("Enceladus", "Breathy"),
    VoiceInfo("Erinome", "Clear"),
    VoiceInfo("Fenrir", "Excitable"),
    VoiceInfo("Gacrux", "Mature"),
    VoiceInfo("Iapetus", "Clear"),
    VoiceInfo("Kore", "Firm"),
    VoiceInfo("Laomedeia", "Upbeat"),
    VoiceInfo("Leda", "Youthful"),
    VoiceInfo("Orus", "Firm"),
    VoiceInfo("Pulcherrima", "Forward"),
    VoiceInfo("Puck", "Upbeat"),
    VoiceInfo("Rasalgethi", "Informative"),
    VoiceInfo("Sadachbia", "Lively"),
    VoiceInfo("Sadaltager", "Knowledgeable"),
    VoiceInfo("Schedar", "Even"),
    VoiceInfo("Sulafat", "Warm"),
    VoiceInfo("Umbriel", "Easy-going"),
    VoiceInfo("Vindemiatrix", "Gentle"),
    VoiceInfo("Zephyr", "Bright"),
    VoiceInfo("Zubenelgenubi", "Casual"),
)

_VOICES_BY_LOWER: dict[str, VoiceInfo] = {v.name.lower(): v for v in PREBUILT_VOICES}


class VoiceNotFoundError(KeyError):
    """Raised when a requested voice name is not in the supported catalog."""


class VoicePreviewNotConfiguredError(RuntimeError):
    """Raised when voice synthesis is requested without a Gemini API key."""


class VoiceSynthesisError(RuntimeError):
    """Raised when upstream TTS synthesis fails or returns invalid audio."""


def resolve_voice(voice_name: str) -> VoiceInfo | None:
    cleaned = (voice_name or "").strip().lower()
    return _VOICES_BY_LOWER.get(cleaned)


def default_preview_text(voice: VoiceInfo, template: str = "") -> str:
    if template.strip():
        try:
            return template.strip().format(voice=voice.name, description=voice.description)
        except (KeyError, IndexError, ValueError):
            return template.strip()
    return f"Hi, I'm {voice.name}. This is a preview of how I sound in your voice settings."


def pcm16_to_wav(
    pcm_bytes: bytes,
    *,
    sample_rate: int = DEFAULT_SAMPLE_RATE,
    channels: int = 1,
) -> bytes:
    """Wrap raw 16-bit signed little-endian PCM bytes in a standard RIFF WAV container."""
    buf = io.BytesIO()
    with wave.open(buf, "wb") as wf:
        wf.setnchannels(channels)
        wf.setsampwidth(2)
        wf.setframerate(sample_rate)
        wf.writeframes(pcm_bytes)
    return buf.getvalue()


def _parse_sample_rate(mime_type: str, default: int = DEFAULT_SAMPLE_RATE) -> int:
    match = _RATE_RE.search(mime_type or "")
    if not match:
        return default
    try:
        rate = int(match.group(1))
        return rate if 8000 <= rate <= 96000 else default
    except ValueError:
        return default


SynthesizerFn = Callable[[VoiceInfo, str, str], Awaitable[bytes]]


class VoicePreviewService:
    """Catalog and disk-cached audio preview generator for Gemini prebuilt voices."""

    def __init__(
        self,
        cache_dir: Path,
        *,
        api_key: str = "",
        model: str = DEFAULT_TTS_MODEL,
        default_text: str = "",
        timeout_sec: float = 30.0,
        synthesizer: SynthesizerFn | None = None,
    ) -> None:
        self.cache_dir = Path(cache_dir)
        self.api_key = (api_key or "").strip()
        self.model = (model or DEFAULT_TTS_MODEL).strip() or DEFAULT_TTS_MODEL
        self.default_text = (default_text or "").strip()
        self.timeout_sec = timeout_sec
        self._synthesizer = synthesizer
        self._locks: dict[str, asyncio.Lock] = {}

    def update_settings(
        self,
        *,
        model: str | None = None,
        default_text: str | None = None,
    ) -> None:
        if model is not None:
            cleaned_model = model.strip()
            if cleaned_model:
                self.model = cleaned_model
        if default_text is not None:
            self.default_text = default_text.strip()

    def is_configured(self, request_api_key: str = "") -> bool:
        return bool((request_api_key or self.api_key).strip() or self._synthesizer is not None)

    def _cache_key(self, voice: VoiceInfo, custom_text: str | None) -> str:
        base = voice.name.lower()
        if custom_text:
            digest = hashlib.sha256(f"{self.model}:{custom_text}".encode("utf-8")).hexdigest()[:12]
            return f"{base}-{digest}"
        return base

    def cache_path(self, voice: VoiceInfo, custom_text: str | None = None) -> Path:
        return self.cache_dir / f"{self._cache_key(voice, custom_text)}.wav"

    def list_voices(self) -> list[dict[str, Any]]:
        result: list[dict[str, Any]] = []
        for voice in PREBUILT_VOICES:
            result.append(
                {
                    "name": voice.name,
                    "description": voice.description,
                    "preview_url": f"/api/v1/voices/{voice.name}/preview",
                    "cached": self.cache_path(voice).is_file(),
                }
            )
        return result

    async def get_preview(
        self,
        voice_name: str,
        *,
        text: str | None = None,
        api_key: str = "",
        refresh: bool = False,
    ) -> tuple[VoiceInfo, bytes, bool]:
        """Return (VoiceInfo, wav_bytes, cache_hit) for the requested voice."""
        voice = resolve_voice(voice_name)
        if voice is None:
            raise VoiceNotFoundError(f"Unknown voice: {voice_name}")

        cleaned_custom = (text or "").strip()
        if len(cleaned_custom) > MAX_PREVIEW_TEXT_CHARS:
            cleaned_custom = cleaned_custom[:MAX_PREVIEW_TEXT_CHARS].strip()
        custom_for_key = cleaned_custom or None
        prompt_text = cleaned_custom or default_preview_text(voice, self.default_text)

        path = self.cache_path(voice, custom_for_key)
        if not refresh and path.is_file():
            return voice, path.read_bytes(), True

        key = self._cache_key(voice, custom_for_key)
        lock = self._locks.setdefault(key, asyncio.Lock())
        async with lock:
            if not refresh and path.is_file():
                return voice, path.read_bytes(), True

            effective_key = (api_key or "").strip() or self.api_key
            if not effective_key and self._synthesizer is None:
                raise VoicePreviewNotConfiguredError(
                    "Voice preview synthesis requires GEMINI_API_KEY on the bridge "
                    "or an X-Gemini-Api-Key request header."
                )

            if self._synthesizer is not None:
                wav_bytes = await self._synthesizer(voice, prompt_text, effective_key)
            else:
                wav_bytes = await self._synthesize_gemini_tts(voice, prompt_text, effective_key)

            self._write_atomic(path, wav_bytes)
            return voice, wav_bytes, False

    def clear_cache(self, voice_name: str | None = None) -> int:
        if not self.cache_dir.is_dir():
            return 0
        removed = 0
        if voice_name is not None:
            voice = resolve_voice(voice_name)
            if voice is None:
                raise VoiceNotFoundError(f"Unknown voice: {voice_name}")
            prefix = voice.name.lower()
            for item in self.cache_dir.glob(f"{prefix}*.wav"):
                if item.name == f"{prefix}.wav" or item.name.startswith(f"{prefix}-"):
                    item.unlink(missing_ok=True)
                    removed += 1
            return removed

        for item in self.cache_dir.glob("*.wav"):
            item.unlink(missing_ok=True)
            removed += 1
        return removed

    def _write_atomic(self, path: Path, data: bytes) -> None:
        self.cache_dir.mkdir(parents=True, exist_ok=True)
        tmp = path.with_name(f".{path.name}.{uuid.uuid4().hex}.tmp")
        try:
            tmp.write_bytes(data)
            os.replace(tmp, path)
        finally:
            if tmp.exists():
                tmp.unlink(missing_ok=True)

    async def _synthesize_gemini_tts(
        self,
        voice: VoiceInfo,
        prompt_text: str,
        api_key: str,
    ) -> bytes:
        url = f"{GEMINI_API_BASE}/models/{self.model}:generateContent"
        payload = {
            "contents": [{"parts": [{"text": prompt_text}]}],
            "generationConfig": {
                "responseModalities": ["AUDIO"],
                "speechConfig": {
                    "voiceConfig": {
                        "prebuiltVoiceConfig": {
                            "voiceName": voice.name,
                        }
                    }
                },
            },
        }
        try:
            async with httpx.AsyncClient(timeout=self.timeout_sec) as client:
                resp = await client.post(
                    url,
                    headers={"x-goog-api-key": api_key, "Content-Type": "application/json"},
                    json=payload,
                )
        except httpx.HTTPError as exc:
            logger.warning("Gemini TTS request failed for voice=%s: %s", voice.name, exc)
            raise VoiceSynthesisError(f"Gemini TTS network error: {exc}") from exc

        if resp.status_code >= 400:
            detail = resp.text[:300]
            logger.warning(
                "Gemini TTS returned HTTP %d for voice=%s: %s",
                resp.status_code,
                voice.name,
                detail,
            )
            raise VoiceSynthesisError(f"Gemini TTS returned HTTP {resp.status_code}")

        try:
            body = resp.json()
        except ValueError as exc:
            raise VoiceSynthesisError("Gemini TTS returned invalid JSON") from exc

        candidates = body.get("candidates") or []
        for candidate in candidates:
            parts = ((candidate.get("content") or {}).get("parts")) or []
            for part in parts:
                inline = part.get("inlineData") or part.get("inline_data")
                if not isinstance(inline, dict):
                    continue
                b64_data = inline.get("data")
                if not b64_data:
                    continue
                try:
                    raw = base64.b64decode(b64_data)
                except Exception as exc:
                    raise VoiceSynthesisError("Failed to decode Gemini TTS audio payload") from exc
                mime_type = str(inline.get("mimeType") or inline.get("mime_type") or "")
                if raw[:4] == b"RIFF" or "wav" in mime_type.lower():
                    return raw
                sample_rate = _parse_sample_rate(mime_type, default=DEFAULT_SAMPLE_RATE)
                return pcm16_to_wav(raw, sample_rate=sample_rate)

        raise VoiceSynthesisError("Gemini TTS response did not contain audio data")
