"""Pipecat BaseObserver committing spoken user & assistant turns into Lane2SessionStateRepository."""

from __future__ import annotations

import logging
from typing import Any

from pipecat.frames.frames import (
    CancelFrame,
    EndFrame,
    InterruptionFrame,
    LLMFullResponseEndFrame,
    LLMFullResponseStartFrame,
    LLMTextFrame,
    TranscriptionFrame,
    TTSTextFrame,
)
from pipecat.observers.base_observer import BaseObserver, FramePushed

from pax_pipecat.state.bridge_sync import BridgeMemorySyncClient
from pax_pipecat.state.repository import DEFAULT_USER_ID, Lane2SessionStateRepository

logger = logging.getLogger(__name__)


class SessionStateObserver(BaseObserver):
    """Observes finalized user transcripts and assistant text chunks without blocking media."""

    def __init__(
        self,
        *,
        session_id: str,
        user_id: str = DEFAULT_USER_ID,
        repository: Lane2SessionStateRepository,
        bridge_sync: BridgeMemorySyncClient | None = None,
    ) -> None:
        super().__init__()
        self._session_id = session_id
        self._user_id = user_id
        self._repo = repository
        self._bridge_sync = bridge_sync
        self._assistant_chunks: list[str] = []
        self._seen_tts_in_turn = False

    def _flush_assistant(self, *, interrupted: bool = False) -> None:
        if not self._assistant_chunks:
            self._seen_tts_in_turn = False
            return
        joined = "".join(self._assistant_chunks).strip()
        self._assistant_chunks.clear()
        self._seen_tts_in_turn = False
        if not joined:
            return
        try:
            self._repo.append_turn(
                self._session_id,
                role="assistant",
                text=joined,
                user_id=self._user_id,
                source="speech",
                provenance={"interrupted": interrupted} if interrupted else None,
            )
            if self._bridge_sync is not None:
                self._bridge_sync.schedule_sync_session(self._session_id)
        except Exception as exc:
            logger.warning("Failed persisting assistant turn for session %s: %s", self._session_id, exc)

    async def on_push_frame(self, data: FramePushed) -> None:
        if not data.first_push:
            return
        frame: Any = data.frame

        if isinstance(frame, TranscriptionFrame):
            text = str(getattr(frame, "text", "") or "").strip()
            if text:
                try:
                    self._repo.append_turn(
                        self._session_id,
                        role="user",
                        text=text,
                        user_id=self._user_id,
                        source="speech",
                    )
                    if self._bridge_sync is not None:
                        self._bridge_sync.schedule_sync_session(self._session_id)
                except Exception as exc:
                    logger.warning("Failed persisting user turn for session %s: %s", self._session_id, exc)
            return

        if isinstance(frame, LLMFullResponseStartFrame):
            if self._assistant_chunks:
                self._flush_assistant()
            return

        if isinstance(frame, TTSTextFrame):
            text = str(getattr(frame, "text", "") or "")
            if text:
                if not self._seen_tts_in_turn:
                    self._assistant_chunks.clear()
                    self._seen_tts_in_turn = True
                self._assistant_chunks.append(text)
            return

        if isinstance(frame, LLMTextFrame):
            if not self._seen_tts_in_turn:
                text = str(getattr(frame, "text", "") or "")
                if text:
                    self._assistant_chunks.append(text)
            return

        if isinstance(frame, LLMFullResponseEndFrame):
            self._flush_assistant(interrupted=False)
            return

        if isinstance(frame, InterruptionFrame):
            self._flush_assistant(interrupted=True)
            return

        if isinstance(frame, (EndFrame, CancelFrame)):
            self._flush_assistant(interrupted=False)
            self._repo.mark_session_ended(self._session_id)
