from __future__ import annotations

import asyncio
import inspect
import logging
import re
import time
import uuid
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from typing import Any, Literal

from .adapters import AgentAdapter
from .jobs import JobManager
from .summarizer import extract_links, format_links_for_tools, summarize_for_speech

logger = logging.getLogger(__name__)

RoomStatus = Literal["active", "muted", "ended"]
TurnKind = Literal["human", "voice", "agent", "system"]
RoomNotificationCallback = Callable[[dict[str, Any]], Awaitable[None]]

_AT_MENTION_RE = re.compile(r"(?<![A-Za-z0-9_.-])@([A-Za-z0-9][A-Za-z0-9._-]{0,63})")
_LEADING_TO_RE = re.compile(
    r"^\s*(?:to|for)\s+([A-Za-z0-9][A-Za-z0-9._-]{0,63})\s*[:,]\s*",
    re.IGNORECASE,
)
_LEADING_NAME_RE = re.compile(
    r"^\s*([A-Za-z0-9][A-Za-z0-9._-]{0,63})\s*[:,]\s*",
)
_ALL_KEYWORDS_RE = re.compile(
    r"\b(?:everyone|all\s+agents|both\s+of\s+you|you\s+both|all\s+of\s+you)\b",
    re.IGNORECASE,
)


@dataclass(frozen=True)
class _PendingTrigger:
    trigger_seq: int
    trigger_speaker: str
    generation: int
    enqueued_at: float = field(default_factory=time.monotonic)


@dataclass
class RoomTurn:
    room_id: str
    seq: int
    speaker: str
    text: str
    kind: TurnKind
    addressee: str | None = None
    reply_to: int | None = None
    ts: float = field(default_factory=time.time)
    latency_ms: float | None = None

    def to_dict(self) -> dict[str, Any]:
        data: dict[str, Any] = {
            "room_id": self.room_id,
            "seq": self.seq,
            "speaker": self.speaker,
            "text": self.text,
            "kind": self.kind,
            "ts": round(self.ts, 3),
        }
        if self.addressee is not None:
            data["addressee"] = self.addressee
        if self.reply_to is not None:
            data["reply_to"] = self.reply_to
        if self.latency_ms is not None:
            data["latency_ms"] = round(self.latency_ms, 1)
        return data


@dataclass
class RoomParticipant:
    name: str
    kind: Literal["human", "voice", "agent"]
    joined_at: float = field(default_factory=time.time)
    joined_seq: int = 0
    last_seen_seq: int = 0
    aliases: tuple[str, ...] = ()
    conversation_id: str | None = None
    session_name: str | None = None
    busy: bool = False
    muted: bool = False
    generation: int = 0
    _own_seqs: set[int] = field(default_factory=set, repr=False)
    _queue: asyncio.Queue[_PendingTrigger] = field(default_factory=asyncio.Queue, repr=False)
    _worker_task: asyncio.Task[None] | None = field(default=None, repr=False)
    _active_run_task: asyncio.Task[None] | None = field(default=None, repr=False)

    def to_dict(self) -> dict[str, Any]:
        data: dict[str, Any] = {
            "name": self.name,
            "kind": self.kind,
            "joined_seq": self.joined_seq,
            "last_seen_seq": self.last_seen_seq,
            "busy": self.busy,
            "muted": self.muted,
        }
        if self.aliases:
            data["aliases"] = list(self.aliases)
        return data


@dataclass
class Room:
    room_id: str
    title: str
    owner_session_id: str
    private: bool
    owner_source: str = "phone"
    max_auto_hops: int = 3
    status: RoomStatus = "active"
    created_at: float = field(default_factory=time.time)
    last_activity_at: float = field(default_factory=time.time)
    detached_at: float | None = None
    ended_at: float | None = None
    next_seq: int = 1
    auto_hops: int = 0
    room_generation: int = 0
    last_explicit_send_at: float = 0.0
    turns: list[RoomTurn] = field(default_factory=list)
    participants: dict[str, RoomParticipant] = field(default_factory=dict)
    seen_external_ids: set[str] = field(default_factory=set)
    _disconnect_timer: asyncio.Task[None] | None = field(default=None, repr=False)

    @property
    def latest_seq(self) -> int:
        return self.turns[-1].seq if self.turns else 0

    def joined_agents(self) -> list[RoomParticipant]:
        return [p for p in self.participants.values() if p.kind == "agent"]

    def to_status_dict(self, include_recent_turns: int = 0) -> dict[str, Any]:
        data: dict[str, Any] = {
            "room_id": self.room_id,
            "title": self.title,
            "status": self.status,
            "private": self.private,
            "latest_seq": self.latest_seq,
            "turn_count": len(self.turns),
            "auto_hops": self.auto_hops,
            "max_auto_hops": self.max_auto_hops,
            "participants": [p.to_dict() for p in self.participants.values()],
        }
        if self.detached_at is not None and self.status != "ended":
            data["detached"] = True
        if include_recent_turns > 0:
            data["recent_turns"] = [t.to_dict() for t in self.turns[-include_recent_turns:]]
        return data


def _format_spoken_prompt(turn: RoomTurn) -> str:
    if turn.kind == "system":
        return f"Room notice: {turn.text}"
    if turn.addressee and turn.addressee not in ("user", "gemini", "all"):
        return (
            f"Room update from {turn.speaker} to {turn.addressee}: {turn.text} "
            f"(Relay this aloud concisely as {turn.speaker} speaking to {turn.addressee} "
            "using plain natural speech with no brackets, labels, or colon prefixes.)"
        )
    return (
        f"Room update from {turn.speaker}: {turn.text} "
        f"(Speak this update aloud concisely as {turn.speaker} in plain natural speech, "
        "starting directly with their message — never read brackets, labels, or prefixes like '[From ...]:' aloud.)"
    )


class RoomManager:
    """Bridge-owned live group conversation rooms with ordered, attributed turns.

    Supports concurrent agent composition, per-agent turn queueing, peer-to-peer
    addressing with bounded automatic hops, user/human priority interruption,
    late-output suppression after leave/mute/end, and sequence-based resume.
    """

    def __init__(
        self,
        jobs: JobManager,
        on_event: RoomNotificationCallback,
        *,
        max_rooms: int = 20,
        max_turns_per_room: int = 400,
        default_max_auto_hops: int = 3,
        disconnect_grace_sec: float = 120.0,
        idle_ttl_sec: float = 900.0,
    ) -> None:
        self._jobs = jobs
        self._on_event = on_event
        self._max_rooms = max_rooms
        self._max_turns_per_room = max_turns_per_room
        self._default_max_auto_hops = default_max_auto_hops
        self._disconnect_grace_sec = max(0.0, float(disconnect_grace_sec))
        self._idle_ttl_sec = max(0.0, float(idle_ttl_sec))
        self._rooms: dict[str, Room] = {}
        self._active_room_by_session: dict[str, str] = {}

    def update_timers(
        self,
        *,
        disconnect_grace_sec: float | None = None,
        idle_ttl_sec: float | None = None,
    ) -> None:
        if disconnect_grace_sec is not None:
            self._disconnect_grace_sec = max(0.0, float(disconnect_grace_sec))
        if idle_ttl_sec is not None:
            self._idle_ttl_sec = max(0.0, float(idle_ttl_sec))

    def _cancel_disconnect_timer(self, room: Room) -> None:
        timer = room._disconnect_timer
        room._disconnect_timer = None
        if timer is not None and not timer.done():
            timer.cancel()

    def _reattach_room(self, room: Room, session_id: str | None) -> None:
        self._cancel_disconnect_timer(room)
        room.detached_at = None
        room.last_activity_at = time.time()
        if session_id and session_id not in ("rest", "mcp"):
            room.owner_session_id = session_id
            self._active_room_by_session[session_id] = room.room_id

    def expire_idle_rooms(self) -> list[str]:
        if self._idle_ttl_sec <= 0:
            return []
        now = time.time()
        expired: list[str] = []
        for room in list(self._rooms.values()):
            if room.status == "ended":
                continue
            if any(p.busy for p in room.joined_agents()):
                continue
            if (now - room.last_activity_at) > self._idle_ttl_sec:
                logger.info("Auto-ending idle room %s after %.0fs", room.room_id, now - room.last_activity_at)
                self.end_room(room.room_id, owner_session_id=room.owner_session_id, private=room.private)
                expired.append(room.room_id)
        return expired

    def on_session_disconnected(self, session_id: str) -> list[str]:
        """Detach rooms owned by a disconnected SSE call and schedule auto-end after grace window.

        Detached rooms stop receiving passive voice-turn fan-out immediately so they can never
        silently hijack a future voice call, while still allowing intentional reconnect/rejoin
        within `disconnect_grace_sec`.
        """
        if not session_id:
            return []
        self._active_room_by_session.pop(session_id, None)
        detached_ids: list[str] = []
        now = time.time()
        for room in list(self._rooms.values()):
            if room.status == "ended" or room.owner_session_id != session_id:
                continue
            room.detached_at = now
            detached_ids.append(room.room_id)
            self._cancel_disconnect_timer(room)
            if self._disconnect_grace_sec <= 0:
                self.end_room(room.room_id, owner_session_id=session_id, private=room.private)
                continue
            try:
                loop = asyncio.get_running_loop()
            except RuntimeError:
                continue

            async def _auto_end_after_grace(rid: str, expected_detached_at: float) -> None:
                try:
                    await asyncio.sleep(self._disconnect_grace_sec)
                except asyncio.CancelledError:
                    return
                target = self._rooms.get(rid)
                if (
                    target is not None
                    and target.status != "ended"
                    and target.detached_at == expected_detached_at
                ):
                    logger.info(
                        "Auto-ending detached room %s after %.0fs disconnect grace",
                        rid,
                        self._disconnect_grace_sec,
                    )
                    self.end_room(rid, owner_session_id=target.owner_session_id, private=target.private)

            room._disconnect_timer = loop.create_task(
                _auto_end_after_grace(room.room_id, now),
                name=f"room-grace-{room.room_id}",
            )
        return detached_ids

    def create_room(
        self,
        *,
        owner_session_id: str,
        owner_source: str = "phone",
        private: bool = False,
        agents: list[str] | None = None,
        title: str = "",
        max_auto_hops: int | None = None,
    ) -> dict[str, Any]:
        room_id = f"room-{uuid.uuid4().hex[:10]}"
        hops = self._default_max_auto_hops if max_auto_hops is None else max(0, min(10, int(max_auto_hops)))
        room = Room(
            room_id=room_id,
            title=title.strip() or "Live Group Room",
            owner_session_id=owner_session_id,
            owner_source=owner_source or "phone",
            private=private,
            max_auto_hops=hops,
        )
        room.participants["user"] = RoomParticipant(name="user", kind="human", joined_seq=0)
        room.participants["gemini"] = RoomParticipant(name="gemini", kind="voice", joined_seq=0)
        self._rooms[room_id] = room
        self._active_room_by_session[owner_session_id] = room_id
        self._trim_ended_rooms()

        joined: list[str] = []
        errors: list[str] = []
        if agents:
            res = self.join_agents(room_id, agents, owner_session_id=owner_session_id, private=private)
            joined = res.get("joined", [])
            errors = res.get("errors", [])

        return {
            "room_id": room.room_id,
            "title": room.title,
            "status": room.status,
            "participants": [p.to_dict() for p in room.participants.values()],
            "joined": joined,
            "errors": errors,
            "latest_seq": room.latest_seq,
        }

    def get_room(
        self,
        room_id: str | None = None,
        *,
        owner_session_id: str | None = None,
        private: bool = False,
    ) -> Room:
        self.expire_idle_rooms()
        target_id = (room_id or "").strip()
        if not target_id and owner_session_id:
            target_id = self._active_room_by_session.get(owner_session_id, "")
        if not target_id and not private:
            # Fall back to the most recent active non-private room (supports explicit reconnects)
            for candidate in reversed(list(self._rooms.values())):
                if not candidate.private and candidate.status != "ended":
                    target_id = candidate.room_id
                    break
        if not target_id or target_id not in self._rooms:
            raise KeyError(f"Unknown or inactive room '{room_id or ''}'.")
        room = self._rooms[target_id]
        if room.private and owner_session_id and room.owner_session_id != owner_session_id:
            raise PermissionError("Private room is isolated to its originating session.")
        return room

    def get_active_room_for_session(
        self,
        session_id: str,
        *,
        private: bool = False,
        source: str | None = None,
    ) -> Room | None:
        self.expire_idle_rooms()
        rid = self._active_room_by_session.get(session_id)
        if rid and rid in self._rooms:
            room = self._rooms[rid]
            if room.status != "ended" and room.detached_at is None:
                if room.private and room.owner_session_id != session_id:
                    return None
                return room
        if not private:
            # Only route passive turns to a non-detached room from the SAME channel
            # so turns from Chrome never leak into an active phone group room (and vice versa).
            for candidate in reversed(list(self._rooms.values())):
                if (
                    not candidate.private
                    and candidate.status != "ended"
                    and candidate.detached_at is None
                    and (source is None or candidate.owner_source == source)
                ):
                    return candidate
        return None

    def list_rooms(
        self,
        *,
        owner_session_id: str | None = None,
        private: bool = False,
        include_recent_turns: int = 0,
    ) -> list[dict[str, Any]]:
        self.expire_idle_rooms()
        result: list[dict[str, Any]] = []
        for room in self._rooms.values():
            if room.private and room.owner_session_id != owner_session_id:
                continue
            if private and not room.private:
                continue
            result.append(room.to_status_dict(include_recent_turns=include_recent_turns))
        return result

    def join_agents(
        self,
        room_id: str | None,
        agents: list[str],
        *,
        owner_session_id: str | None = None,
        private: bool = False,
    ) -> dict[str, Any]:
        room = self.get_room(room_id, owner_session_id=owner_session_id, private=private)
        if room.status == "ended":
            raise RuntimeError(f"Room '{room.room_id}' has already ended.")
        if room.detached_at is not None:
            self._reattach_room(room, owner_session_id)

        joined: list[str] = []
        already_joined: list[str] = []
        errors: list[str] = []

        for raw_name in agents:
            cleaned = str(raw_name).strip()
            if not cleaned:
                continue
            try:
                adapter = self._jobs.resolve_agent(cleaned)
            except KeyError as exc:
                errors.append(str(exc))
                continue
            if adapter.info.gateway_only:
                errors.append(f"Agent '{adapter.info.name}' is gateway_only and cannot join directly.")
                continue
            if not adapter.info.available:
                errors.append(f"Agent '{adapter.info.name}' is currently unavailable.")
                continue

            canonical = adapter.info.name
            if canonical in room.participants:
                already_joined.append(canonical)
                continue

            participant = RoomParticipant(
                name=canonical,
                kind="agent",
                joined_seq=room.latest_seq,
                last_seen_seq=0,
                aliases=adapter.info.aliases,
                session_name=f"{room.room_id}-{canonical}",
            )
            room.participants[canonical] = participant
            self._ensure_agent_worker(room, participant, adapter)
            joined.append(canonical)

        if joined:
            self._append_turn(
                room,
                speaker="system",
                text=f"Joined the room: {', '.join(joined)}.",
                kind="system",
                emit=False,
            )

        return {
            "room_id": room.room_id,
            "status": room.status,
            "joined": joined,
            "already_joined": already_joined,
            "errors": errors,
            "participants": [p.to_dict() for p in room.participants.values()],
            "latest_seq": room.latest_seq,
        }

    def leave_agents(
        self,
        room_id: str | None,
        agents: list[str],
        *,
        owner_session_id: str | None = None,
        private: bool = False,
    ) -> dict[str, Any]:
        room = self.get_room(room_id, owner_session_id=owner_session_id, private=private)
        removed: list[str] = []
        not_found: list[str] = []

        for raw_name in agents:
            target = self._resolve_room_agent_name(room, str(raw_name))
            if not target:
                not_found.append(str(raw_name).strip())
                continue
            participant = room.participants.pop(target, None)
            if participant is None:
                not_found.append(str(raw_name).strip())
                continue
            self._stop_participant(participant)
            removed.append(target)

        if removed and room.status != "ended":
            self._append_turn(
                room,
                speaker="system",
                text=f"Left the room: {', '.join(removed)}.",
                kind="system",
                emit=False,
            )

        return {
            "room_id": room.room_id,
            "status": room.status,
            "removed": removed,
            "not_found": not_found,
            "participants": [p.to_dict() for p in room.participants.values()],
            "latest_seq": room.latest_seq,
        }

    def set_muted(
        self,
        room_id: str | None,
        muted: bool,
        *,
        owner_session_id: str | None = None,
        private: bool = False,
    ) -> dict[str, Any]:
        room = self.get_room(room_id, owner_session_id=owner_session_id, private=private)
        if room.status == "ended":
            raise RuntimeError(f"Room '{room.room_id}' has already ended.")

        if muted:
            room.status = "muted"
            self._cancel_pending_agent_work(room)
        else:
            room.status = "active"
            room.auto_hops = 0
            self._reattach_room(room, owner_session_id)

        return {
            "room_id": room.room_id,
            "status": room.status,
            "muted": muted,
            "latest_seq": room.latest_seq,
        }

    def interrupt_room(
        self,
        room_id: str | None = None,
        *,
        owner_session_id: str | None = None,
        private: bool = False,
    ) -> dict[str, Any]:
        """Give user/human immediate priority: cancel in-flight agent turns and drain queues."""
        room = self.get_room(room_id, owner_session_id=owner_session_id, private=private)
        cancelled = self._cancel_pending_agent_work(room)
        room.auto_hops = 0
        self._schedule_event(
            {
                "jsonrpc": "2.0",
                "method": "notifications/room_event",
                "params": {
                    "room_id": room.room_id,
                    "event": "interrupted",
                    "seq": room.latest_seq,
                    "cancelled_agents": cancelled,
                    "private": room.private,
                    "owner_session_id": room.owner_session_id,
                },
            }
        )
        return {
            "room_id": room.room_id,
            "status": room.status,
            "interrupted": True,
            "cancelled_agents": cancelled,
            "latest_seq": room.latest_seq,
        }

    def end_room(
        self,
        room_id: str | None = None,
        *,
        owner_session_id: str | None = None,
        private: bool = False,
    ) -> dict[str, Any]:
        room = self.get_room(room_id, owner_session_id=owner_session_id, private=private)
        self._cancel_disconnect_timer(room)
        room.detached_at = None
        room.status = "ended"
        room.ended_at = time.time()
        room.room_generation += 1
        for participant in list(room.participants.values()):
            if participant.kind == "agent":
                self._stop_participant(participant)
        for sid, rid in list(self._active_room_by_session.items()):
            if rid == room.room_id:
                self._active_room_by_session.pop(sid, None)
        self._schedule_event(
            {
                "jsonrpc": "2.0",
                "method": "notifications/room_event",
                "params": {
                    "room_id": room.room_id,
                    "event": "ended",
                    "seq": room.latest_seq,
                    "private": room.private,
                    "owner_session_id": room.owner_session_id,
                },
            }
        )
        return {
            "room_id": room.room_id,
            "status": room.status,
            "latest_seq": room.latest_seq,
        }

    def post_turn(
        self,
        room_id: str | None,
        *,
        speaker: str,
        text: str,
        addressee: str | list[str] | None = None,
        reply_to: int | None = None,
        request_reply: bool = True,
        external_id: str | None = None,
        owner_session_id: str | None = None,
        private: bool = False,
    ) -> dict[str, Any]:
        room = self.get_room(room_id, owner_session_id=owner_session_id, private=private)
        if room.status == "ended":
            raise RuntimeError(f"Room '{room.room_id}' has already ended.")
        if room.detached_at is not None and external_id is None:
            # Explicit room_send reattaches a detached room to the calling voice session.
            self._reattach_room(room, owner_session_id)

        cleaned_text = str(text or "").strip()
        if not cleaned_text:
            raise ValueError("Turn text cannot be empty.")

        if external_id:
            if external_id in room.seen_external_ids:
                return {
                    "room_id": room.room_id,
                    "duplicate": True,
                    "latest_seq": room.latest_seq,
                    "triggered": [],
                }
            room.seen_external_ids.add(external_id)

        norm_speaker = speaker.strip().lower()
        if norm_speaker in ("user", "operator", "human"):
            canonical_speaker = "user"
            turn_kind: TurnKind = "human"
            room.auto_hops = 0
        elif norm_speaker in ("gemini", "voice", "assistant"):
            canonical_speaker = "gemini"
            turn_kind = "voice"
        else:
            resolved = self._resolve_room_agent_name(room, speaker)
            canonical_speaker = resolved or speaker.strip()
            turn_kind = "agent"

        target_agents, addressee_label = self._resolve_targets(
            room,
            text=cleaned_text,
            explicit_addressee=addressee,
            exclude_speaker=canonical_speaker,
            allow_all_keywords=(turn_kind == "human"),
        )

        turn = self._append_turn(
            room,
            speaker=canonical_speaker,
            text=cleaned_text,
            kind=turn_kind,
            addressee=addressee_label,
            reply_to=reply_to,
            emit=False,
        )

        triggered: list[str] = []
        if request_reply and room.status == "active":
            if external_id is None and turn_kind == "human":
                room.last_explicit_send_at = time.monotonic()
            for agent_name in target_agents:
                if self._enqueue_agent_trigger(room, agent_name, turn.seq, canonical_speaker):
                    triggered.append(agent_name)

        return {
            "room_id": room.room_id,
            "turn": turn.to_dict(),
            "triggered": triggered,
            "latest_seq": room.latest_seq,
            "status": room.status,
        }

    def ingest_voice_turn(
        self,
        *,
        session_id: str,
        role: str,
        text: str,
        external_id: str | None = None,
        private: bool = False,
        turn_ts: float | None = None,
        source: str | None = None,
    ) -> dict[str, Any] | None:
        """Fan out a finalized user/Gemini voice turn into the session's active room, if any."""
        room = self.get_active_room_for_session(session_id, private=private, source=source)
        if room is None or room.status == "ended":
            return None

        # Ignore spoken turns whose real client timestamp predates the room creation
        # (e.g. a delayed turn flush from before room_manage(create) ran).
        if isinstance(turn_ts, (int, float)):
            now = time.time()
            if abs(now - float(turn_ts)) <= 300.0 and float(turn_ts) < (room.created_at - 0.25):
                return None

        norm_role = role.strip().lower()
        is_user = norm_role == "user"
        speaker = "user" if is_user else "gemini"
        # Gemini's own voice turns are context-only (request_reply=False) so Gemini
        # narrating an agent reply doesn't accidentally re-trigger agents in a loop.
        # Likewise, if the voice model JUST sent an explicit room_send within the last
        # 4 seconds, treat the passive ASR turn flush as context-only so the same user
        # utterance never double-triggers agents (or triggers an excluded agent).
        recent_explicit = (
            room.last_explicit_send_at > 0.0
            and (time.monotonic() - room.last_explicit_send_at) <= 4.0
        )
        should_trigger = is_user and not recent_explicit
        return self.post_turn(
            room.room_id,
            speaker=speaker,
            text=text,
            addressee=None,
            request_reply=should_trigger,
            external_id=external_id,
            owner_session_id=session_id,
            private=private,
        )

    def get_turns_since(
        self,
        room_id: str | None = None,
        *,
        after_seq: int = 0,
        owner_session_id: str | None = None,
        private: bool = False,
    ) -> dict[str, Any]:
        room = self.get_room(room_id, owner_session_id=owner_session_id, private=private)
        since = max(0, int(after_seq))
        turns = [t.to_dict() for t in room.turns if t.seq > since]
        return {
            "room_id": room.room_id,
            "status": room.status,
            "after_seq": since,
            "latest_seq": room.latest_seq,
            "participants": [p.to_dict() for p in room.participants.values()],
            "turns": turns,
        }

    async def shutdown(self) -> None:
        tasks: list[asyncio.Task[None]] = []
        for room in self._rooms.values():
            if room._disconnect_timer is not None and not room._disconnect_timer.done():
                room._disconnect_timer.cancel()
                tasks.append(room._disconnect_timer)
            room._disconnect_timer = None
            room.status = "ended"
            room.room_generation += 1
            for participant in room.participants.values():
                if participant._active_run_task and not participant._active_run_task.done():
                    participant._active_run_task.cancel()
                    tasks.append(participant._active_run_task)
                if participant._worker_task and not participant._worker_task.done():
                    participant._worker_task.cancel()
                    tasks.append(participant._worker_task)
        if tasks:
            await asyncio.gather(*tasks, return_exceptions=True)

    # ------------------------------------------------------------------
    # Internal helpers
    # ------------------------------------------------------------------

    def _append_turn(
        self,
        room: Room,
        *,
        speaker: str,
        text: str,
        kind: TurnKind,
        addressee: str | None = None,
        reply_to: int | None = None,
        latency_ms: float | None = None,
        emit: bool = True,
    ) -> RoomTurn:
        turn = RoomTurn(
            room_id=room.room_id,
            seq=room.next_seq,
            speaker=speaker,
            text=text,
            kind=kind,
            addressee=addressee,
            reply_to=reply_to,
            latency_ms=latency_ms,
        )
        room.next_seq += 1
        room.last_activity_at = time.time()
        room.turns.append(turn)
        if len(room.turns) > self._max_turns_per_room:
            del room.turns[: len(room.turns) - self._max_turns_per_room]

        if emit:
            payload = {
                "jsonrpc": "2.0",
                "method": "notifications/room_turn",
                "params": {
                    **turn.to_dict(),
                    "spoken_prompt": _format_spoken_prompt(turn),
                    "participants": [p.name for p in room.participants.values()],
                    "private": room.private,
                    "owner_session_id": room.owner_session_id,
                },
            }
            self._schedule_event(payload)
        return turn

    def _schedule_event(self, payload: dict[str, Any]) -> None:
        async def _emit() -> None:
            try:
                await self._on_event(payload)
            except Exception:
                logger.exception("Failed to emit room notification")

        try:
            loop = asyncio.get_running_loop()
            loop.create_task(_emit())
        except RuntimeError:
            pass

    def _resolve_room_agent_name(self, room: Room, raw: str) -> str | None:
        key = raw.strip().lstrip("@").lower()
        if not key:
            return None
        for p in room.joined_agents():
            if p.name.lower() == key or any(a.lower() == key for a in p.aliases):
                return p.name
        try:
            adapter = self._jobs.resolve_agent(key)
            if adapter.info.name in room.participants and room.participants[adapter.info.name].kind == "agent":
                return adapter.info.name
        except KeyError:
            pass
        return None

    def _resolve_targets(
        self,
        room: Room,
        *,
        text: str,
        explicit_addressee: str | list[str] | None,
        exclude_speaker: str,
        allow_all_keywords: bool = False,
    ) -> tuple[list[str], str | None]:
        joined_agents = [p.name for p in room.joined_agents() if p.name != exclude_speaker and not p.muted]
        if not joined_agents:
            return [], None

        targets: list[str] = []
        label: str | None = None

        if explicit_addressee is not None:
            raw_list = [explicit_addressee] if isinstance(explicit_addressee, str) else list(explicit_addressee)
            for item in raw_list:
                cleaned = str(item).strip().lstrip("@").lower()
                if not cleaned:
                    continue
                if cleaned in ("all", "everyone", "both"):
                    return joined_agents, "all"
                resolved = self._resolve_room_agent_name(room, cleaned)
                if resolved and resolved != exclude_speaker and resolved not in targets:
                    targets.append(resolved)
            if targets:
                label = targets[0] if len(targets) == 1 else ", ".join(targets)
            return targets, label

        # 1. Explicit @mentions anywhere in text
        for match in _AT_MENTION_RE.finditer(text):
            token = match.group(1)
            if token.lower() in ("all", "everyone") and allow_all_keywords:
                return joined_agents, "all"
            resolved = self._resolve_room_agent_name(room, token)
            if resolved and resolved != exclude_speaker and resolved not in targets:
                targets.append(resolved)

        # 2. Leading "To <name>:" or "<name>," / "<name>:"
        if not targets:
            for pattern in (_LEADING_TO_RE, _LEADING_NAME_RE):
                m = pattern.match(text)
                if m:
                    resolved = self._resolve_room_agent_name(room, m.group(1))
                    if resolved and resolved != exclude_speaker:
                        targets.append(resolved)
                        break

        # 3. For human voice turns, allow natural direct addressing like "Okay, agy." or
        # "ask agy and hermes", while ignoring negated/exclusionary mentions like
        # "I never said include hermes" or "don't ask hermes".
        if not targets and allow_all_keywords:
            if _ALL_KEYWORDS_RE.search(text):
                return joined_agents, "all"
            lowered = text.lower()
            direct_targets: list[str] = []
            fallback_targets: list[str] = []
            for p in room.joined_agents():
                if p.name == exclude_speaker or p.muted:
                    continue
                names_to_check = [p.name, *p.aliases]
                matched_direct = False
                matched_non_negated = False
                for cand in names_to_check:
                    esc = re.escape(cand.lower())
                    if not re.search(rf"\b{esc}\b", lowered):
                        continue
                    negated_pat = (
                        rf"\b(?:never\s+(?:said|asked|told|meant|wanted)\s+(?:to\s+)?"
                        rf"(?:include|add|invite|bring|ask|ping|call)?\s*"
                        rf"|didn'?t\s+(?:say|ask|mean|want|tell|invite)\s+(?:to\s+)?"
                        rf"(?:include|add|invite|bring|ask|ping|call)?\s*"
                        rf"|don'?t\s+(?:include|add|invite|bring|ask|ping|call)\s+"
                        rf"|not\s+(?:talking\s+to\s+|asking\s+)?|without\s+|remove\s+|kick\s+|drop\s+)"
                        rf"{esc}\b"
                    )
                    stripped = re.sub(negated_pat, " ", lowered)
                    if not re.search(rf"\b{esc}\b", stripped):
                        # Only appeared in a negated/exclusionary phrase — skip completely
                        continue
                    direct_pats = (
                        rf"(?:^|[.!?;]\s+)(?:hey\s+|ok(?:ay)?[,\s]+|alright[,\s]+|yo\s+|so[,\s]+)?{esc}\s*[,:.!?]",
                        rf"\b(?:ask|tell|have|let|ping|check\s+with|talk\s+to)\s+{esc}\b",
                    )
                    if any(re.search(pat, stripped) for pat in direct_pats):
                        matched_direct = True
                        break
                    matched_non_negated = True
                if matched_direct and p.name not in direct_targets:
                    direct_targets.append(p.name)
                elif matched_non_negated and p.name not in fallback_targets:
                    fallback_targets.append(p.name)
            targets = direct_targets if direct_targets else fallback_targets

        if targets:
            label = targets[0] if len(targets) == 1 else ", ".join(targets)
        return targets, label

    def _enqueue_agent_trigger(
        self,
        room: Room,
        agent_name: str,
        trigger_seq: int,
        trigger_speaker: str,
    ) -> bool:
        participant = room.participants.get(agent_name)
        if participant is None or participant.kind != "agent" or participant.muted:
            return False
        if room.status != "active":
            return False
        trigger = _PendingTrigger(
            trigger_seq=trigger_seq,
            trigger_speaker=trigger_speaker,
            generation=max(room.room_generation, participant.generation),
        )
        participant._queue.put_nowait(trigger)
        return True

    def _ensure_agent_worker(
        self,
        room: Room,
        participant: RoomParticipant,
        adapter: AgentAdapter,
    ) -> None:
        if participant._worker_task is not None and not participant._worker_task.done():
            return
        participant._worker_task = asyncio.create_task(
            self._agent_worker_loop(room, participant, adapter),
            name=f"room-{room.room_id}-{participant.name}",
        )

    def _stop_participant(self, participant: RoomParticipant) -> None:
        participant.generation += 1
        while not participant._queue.empty():
            try:
                participant._queue.get_nowait()
                participant._queue.task_done()
            except asyncio.QueueEmpty:
                break
        if participant._active_run_task and not participant._active_run_task.done():
            participant._active_run_task.cancel()
        if participant._worker_task and not participant._worker_task.done():
            participant._worker_task.cancel()
        participant.busy = False

    def _cancel_pending_agent_work(self, room: Room) -> list[str]:
        room.room_generation += 1
        cancelled: list[str] = []
        for participant in room.joined_agents():
            had_work = participant.busy or not participant._queue.empty()
            while not participant._queue.empty():
                try:
                    participant._queue.get_nowait()
                    participant._queue.task_done()
                except asyncio.QueueEmpty:
                    break
            if participant._active_run_task and not participant._active_run_task.done():
                participant._active_run_task.cancel()
                had_work = True
            if had_work:
                cancelled.append(participant.name)
        return cancelled

    def _build_agent_prompt(
        self,
        room: Room,
        participant: RoomParticipant,
        unseen_turns: list[RoomTurn],
        trigger: _PendingTrigger,
    ) -> str:
        peers = [p.name for p in room.participants.values() if p.name != participant.name]
        peer_list = ", ".join(peers)
        lines = [
            f"[Live Group Room: {room.title} ({room.room_id})]",
            f"You are '{participant.name}' in a shared live voice conversation with: {peer_list}.",
            "Rules:",
            "- Reply concisely in 1-3 clear spoken sentences (no markdown, tables, or raw paths).",
            "- Address the specific point raised in the latest turn.",
            "- To ask or address another agent directly so they answer next, mention them with @agent_name (e.g. @hermes or @agy).",
            "- Do not repeat or echo previous turns.",
            "",
            "Room transcript since your last turn:",
        ]
        for turn in unseen_turns:
            target_part = f" -> {turn.addressee}" if turn.addressee else ""
            lines.append(f"#{turn.seq} [{turn.speaker}{target_part}]: {turn.text}")
        lines.append("")
        lines.append(
            f"Respond now as {participant.name} (replying to #{trigger.trigger_seq} from {trigger.trigger_speaker})."
        )
        return "\n".join(lines)

    async def _agent_worker_loop(
        self,
        room: Room,
        participant: RoomParticipant,
        adapter: AgentAdapter,
    ) -> None:
        try:
            while True:
                trigger = await participant._queue.get()
                try:
                    if not self._is_trigger_valid(room, participant, trigger):
                        continue

                    # Coalesce any additional triggers that arrived while we were idle
                    latest_trigger = trigger
                    while not participant._queue.empty():
                        nxt = participant._queue.get_nowait()
                        participant._queue.task_done()
                        if self._is_trigger_valid(room, participant, nxt):
                            latest_trigger = nxt

                    unseen = [
                        t
                        for t in room.turns
                        if t.seq > participant.last_seen_seq and t.seq not in participant._own_seqs
                    ]
                    if not unseen:
                        continue
                    snapshot_seq = unseen[-1].seq
                    prompt = self._build_agent_prompt(room, participant, unseen[-25:], latest_trigger)

                    participant.busy = True
                    t0 = time.monotonic()

                    def _capture_conv_id(cid: str) -> None:
                        if cid:
                            participant.conversation_id = cid

                    run_kwargs: dict[str, Any] = {
                        "conversation_id": participant.conversation_id,
                    }
                    try:
                        sig = inspect.signature(adapter.run)
                        if "on_conversation_id" in sig.parameters or any(
                            p.kind == inspect.Parameter.VAR_KEYWORD for p in sig.parameters.values()
                        ):
                            run_kwargs["on_conversation_id"] = _capture_conv_id
                    except (TypeError, ValueError):
                        pass

                    run_task = asyncio.create_task(
                        adapter.run(prompt, **run_kwargs),
                        name=f"room-run-{room.room_id}-{participant.name}",
                    )
                    participant._active_run_task = run_task
                    try:
                        raw_output = await run_task
                    except asyncio.CancelledError:
                        # Cancelled by interrupt/leave/mute/end: suppress output and keep worker alive unless cancelled itself
                        if participant._worker_task and participant._worker_task.cancelled():
                            raise
                        continue
                    except Exception as exc:
                        if not self._is_trigger_valid(room, participant, latest_trigger):
                            continue
                        short_err = summarize_for_speech(f"{participant.name} could not reply: {exc}", max_chars=220)
                        self._append_turn(
                            room,
                            speaker="system",
                            text=short_err,
                            kind="system",
                            reply_to=latest_trigger.trigger_seq,
                            emit=True,
                        )
                        continue
                    finally:
                        participant._active_run_task = None
                        participant.busy = False

                    # Strict late-output suppression check after adapter returns
                    if not self._is_trigger_valid(room, participant, latest_trigger):
                        logger.info(
                            "Suppressing late output from %s in %s (status=%s)",
                            participant.name,
                            room.room_id,
                            room.status,
                        )
                        continue

                    elapsed_ms = (time.monotonic() - t0) * 1000.0
                    peer_targets, addressee_label = self._resolve_targets(
                        room,
                        text=raw_output,
                        explicit_addressee=None,
                        exclude_speaker=participant.name,
                        allow_all_keywords=False,
                    )
                    links = extract_links(raw_output)
                    spoken = summarize_for_speech(raw_output, max_chars=1200)
                    links_note = format_links_for_tools(links)
                    turn_text = f"{spoken} {links_note}" if links_note else spoken

                    reply_turn = self._append_turn(
                        room,
                        speaker=participant.name,
                        text=turn_text,
                        kind="agent",
                        addressee=addressee_label,
                        reply_to=latest_trigger.trigger_seq,
                        latency_ms=elapsed_ms,
                        emit=True,
                    )
                    participant._own_seqs.add(reply_turn.seq)
                    participant.last_seen_seq = max(participant.last_seen_seq, snapshot_seq)

                    # Bounded automatic peer-to-peer exchange
                    if peer_targets and room.status == "active":
                        for peer_name in peer_targets:
                            if room.auto_hops >= room.max_auto_hops:
                                logger.info(
                                    "Auto-hop limit (%d) reached in %s; pausing automatic agent exchange",
                                    room.max_auto_hops,
                                    room.room_id,
                                )
                                break
                            if self._enqueue_agent_trigger(room, peer_name, reply_turn.seq, participant.name):
                                room.auto_hops += 1
                finally:
                    participant._queue.task_done()
        except asyncio.CancelledError:
            return

    def _is_trigger_valid(
        self,
        room: Room,
        participant: RoomParticipant,
        trigger: _PendingTrigger,
    ) -> bool:
        if room.status != "active":
            return False
        if participant.name not in room.participants:
            return False
        if participant.muted:
            return False
        if trigger.generation < room.room_generation or trigger.generation < participant.generation:
            return False
        return True

    def _trim_ended_rooms(self) -> None:
        while len(self._rooms) > self._max_rooms:
            ended_id = next((rid for rid, r in self._rooms.items() if r.status == "ended"), None)
            if not ended_id:
                break
            self._rooms.pop(ended_id, None)
