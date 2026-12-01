"""Regression tests for live voice awareness, room targeting, memory chronology,
current-session recall, and check_status room/delivered-state reporting."""
from __future__ import annotations

import asyncio
import json
import time
from typing import Any

import pytest

from fleet_bridge import server
from fleet_bridge.adapters import AgentAdapter, AgentInfo, AgyCliAdapter
from fleet_bridge.config import BridgeConfig
from fleet_bridge.jobs import JobManager
from fleet_bridge.memory import Memory
from fleet_bridge.rooms import RoomManager, RoomTurn, _format_spoken_prompt


class _StubAdapter(AgentAdapter):
    def __init__(self, name: str, handler, *, aliases: tuple[str, ...] = ()) -> None:
        self._handler = handler
        self.calls: list[str] = []
        self.info = AgentInfo(
            name=name,
            kind="fake",
            description=f"Stub {name}",
            available=True,
            aliases=aliases,
        )

    async def run(self, prompt: str, **kwargs) -> str:
        self.calls.append(prompt)
        return await self._handler(prompt)


@pytest.mark.asyncio
async def test_room_negated_mention_and_asr_alias_targeting():
    """Negated mentions like 'I never said include Hermes' must NOT trigger hermes,
    while phonetic ASR alias 'Okay, Adji.' must target agy."""
    events: list[dict[str, Any]] = []

    async def on_event(msg: dict[str, Any]) -> None:
        events.append(msg)

    async def agy_handler(_prompt: str) -> str:
        return "Confirmed on port 8765."

    async def hermes_handler(_prompt: str) -> str:
        return "Hermes should not have been called."

    agy = _StubAdapter("agy", agy_handler, aliases=("antigravity", "aggy", "adji", "aji", "edgy"))
    hermes = _StubAdapter("hermes", hermes_handler)
    jobs = JobManager({"agy": agy, "hermes": hermes}, on_event)
    rooms = RoomManager(jobs, on_event)

    try:
        rooms.create_room(owner_session_id="s1", agents=["agy", "hermes"], title="Bridge")
        res = rooms.ingest_voice_turn(
            session_id="s1",
            role="user",
            text=(
                "I never said include Hermes, but whatever. You need to follow instructions. "
                "Okay, Adji. Um, we have the Pax browser extension. Should it already connect to the bridge?"
            ),
            external_id="turn-neg-1",
        )
        assert res is not None
        assert res["triggered"] == ["agy"]
        assert res["turn"]["addressee"] == "agy"

        # Wait briefly and verify hermes was never invoked
        await asyncio.sleep(0.08)
        assert len(agy.calls) == 1
        assert len(hermes.calls) == 0
    finally:
        await rooms.shutdown()
        await jobs.shutdown()


@pytest.mark.asyncio
async def test_room_passive_fanout_skips_pre_room_turns_and_deduplicates_after_explicit_send():
    """Delayed flushes from before room creation are ignored, and passive ASR flushes
    immediately after an explicit room_send are context-only (never double-trigger)."""
    events: list[dict[str, Any]] = []

    async def on_event(msg: dict[str, Any]) -> None:
        events.append(msg)

    agy = _StubAdapter("agy", lambda _p: asyncio.sleep(0, result="Agy once."))
    hermes = _StubAdapter("hermes", lambda _p: asyncio.sleep(0, result="Hermes should stay quiet."))
    jobs = JobManager({"agy": agy, "hermes": hermes}, on_event)
    rooms = RoomManager(jobs, on_event)

    try:
        before_room = time.time() - 3.0
        room_id = rooms.create_room(owner_session_id="s1", agents=["agy", "hermes"], title="Design")["room_id"]

        # 1. Pre-room turn flush is skipped completely
        skipped = rooms.ingest_voice_turn(
            session_id="s1",
            role="user",
            text="Don't ask me questions, hermes",
            external_id="pre-room-turn",
            turn_ts=before_room,
        )
        assert skipped is None

        # 2. Explicit room_send triggers agy
        sent = rooms.post_turn(
            room_id,
            speaker="user",
            text="Verify which bridge the extension uses.",
            addressee="agy",
            owner_session_id="s1",
        )
        assert sent["triggered"] == ["agy"]

        # 3. Passive voice turn flush arriving right after explicit room_send is context-only
        passive = rooms.ingest_voice_turn(
            session_id="s1",
            role="user",
            text="Hermes and agy check this",
            external_id="dup-turn",
            turn_ts=time.time(),
        )
        assert passive is not None
        assert passive["triggered"] == []

        await asyncio.sleep(0.08)
        assert len(agy.calls) == 1
        assert len(hermes.calls) == 0
    finally:
        await rooms.shutdown()
        await jobs.shutdown()


def test_room_spoken_prompt_avoids_bracket_prefixes():
    t1 = RoomTurn(room_id="room-1", seq=12, speaker="agy", text="Bridge is live on 8765.", kind="agent")
    p1 = _format_spoken_prompt(t1)
    assert not p1.startswith("[")
    assert "Room update from agy:" in p1
    assert "Bridge is live on 8765." in p1

    t2 = RoomTurn(
        room_id="room-1",
        seq=13,
        speaker="agy",
        addressee="hermes",
        text="Can you check SSH?",
        kind="agent",
    )
    p2 = _format_spoken_prompt(t2)
    assert not p2.startswith("[")
    assert "agy to hermes" in p2


def test_memory_preserves_recent_client_ts_clamps_stale_and_supports_asc_current_recall(tmp_path):
    m = Memory(tmp_path)
    now = time.time()

    # Spoken turn happened 8s ago; dispatch arrived now -> spoken turn stays earlier chronologically
    m.put("default", "sess-cur", "dispatch_prompt", "[Dispatch S1 -> agy] design bridge", created=now)
    m.put("default", "sess-cur", "voice_turn", "[User] Bridge per machine with QR onboarding", created=now - 8.0)

    asc_rows = m.rows("default", session_id="sess-cur", order="asc", limit=10)
    assert len(asc_rows) == 2
    assert "Bridge per machine" in asc_rows[0]["content"]
    assert "Dispatch S1" in asc_rows[1]["content"]

    # Stale/synthetic timestamp (e.g. ts=1.0) is clamped to now so it doesn't break ordering or expiry
    m.put("default", "sess-cur", "voice_turn", "[User] synthetic ts", created=1.0)
    synth = [r for r in m.rows("default", session_id="sess-cur") if "synthetic ts" in r["content"]]
    assert len(synth) == 1
    assert abs(synth[0]["created"] - now) < 10.0

    # Even after 30 more turns, session_id='sess-cur' + order='asc' still retrieves turn #1!
    for i in range(30):
        m.put("default", "sess-cur", "voice_turn", f"[User] filler turn {i}")
    from_start = m.rows("default", session_id="sess-cur", order="asc", limit=5)
    assert "Bridge per machine" in from_start[0]["content"]

    # Compact startup briefing trims oversized verbose entries cleanly
    m.put("default", "sess-prev", "agent_summary", "[Result <- agy] " + ("verbose " * 120))
    compact = m.briefing("default", max_chars=1600, max_entry_chars=240)
    assert len(compact) <= 1600
    assert "..." in compact
    m.db.close()


@pytest.mark.asyncio
async def test_recall_memory_current_session_and_check_status_room_awareness(tmp_path, monkeypatch):
    monkeypatch.setenv("FLEET_DATA_DIR", str(tmp_path / "data"))
    monkeypatch.setattr(server, "AUDIT_LOG_PATH", tmp_path / "events.jsonl")

    m = Memory(tmp_path / "data")
    events: list[dict[str, Any]] = []

    async def on_event(msg: dict[str, Any]) -> None:
        events.append(msg)

    slow_gate = asyncio.Event()

    async def agy_slow(_prompt: str) -> str:
        await slow_gate.wait()
        return "Done checking."

    agy = _StubAdapter("agy", agy_slow, aliases=("antigravity", "aggy", "adji", "aji", "edgy"))
    jobs = JobManager({"agy": agy}, on_event, memory=m, namespace="default")
    rooms = RoomManager(jobs, on_event)

    # Phonetic ASR aliases resolve cleanly on JobManager too
    assert jobs.resolve_agent("Adji").info.name == "agy"
    assert jobs.resolve_agent("aji").info.name == "agy"
    assert jobs.resolve_agent("edgy").info.name == "agy"

    # AgyCliAdapter registers phonetic ASR aliases by default
    cli_adapter = AgyCliAdapter(agy_bin="/nonexistent/agy")
    assert {"adji", "aggy", "antigravity"}.issubset(set(cli_adapter.info.aliases))

    try:
        # Populate 25 turns in current session -> recall_memory(session_id="current") must see turn #1
        m.put("default", "live-sess-1", "voice_turn", "[User] Opening monologue: decentralized bridge per machine with QR code.")
        for i in range(25):
            m.put("default", "live-sess-1", "voice_turn", f"[User] follow-up {i}")

        from fleet_bridge.skills import SkillRegistry
        from fleet_bridge.mcp_proxy import McpProxyManager

        skills = SkillRegistry([])
        proxy = McpProxyManager({}, tmp_path)

        recall_resp = await server._handle_rpc_request(
            1,
            "tools/call",
            {"name": "recall_memory", "arguments": {"session_id": "current", "order": "asc", "limit": 5}},
            jobs,
            skills,
            proxy,
            "live-sess-1",
            m,
            "default",
            False,
            {},
            rooms=rooms,
        )
        recall_payload = json.loads(recall_resp["result"]["content"][0]["text"])
        assert recall_payload["session_id"] == "live-sess-1"
        assert recall_payload["order"] == "asc"
        assert "Opening monologue" in recall_payload["records"][0]["content"]

        # Create a 1-agent room, trigger slow agy reply, and verify check_status surfaces active_room_agents
        rooms.create_room(owner_session_id="live-sess-1", agents=["agy"], title="Bridge Design")
        rooms.post_turn(None, speaker="user", text="Check bridge", addressee="agy", owner_session_id="live-sess-1")
        await asyncio.sleep(0.05)

        status_resp = await server._handle_rpc_request(
            2,
            "tools/call",
            {"name": "check_status", "arguments": {}},
            jobs,
            skills,
            proxy,
            "live-sess-1",
            m,
            "default",
            False,
            {},
            rooms=rooms,
        )
        status_payload = json.loads(status_resp["result"]["content"][0]["text"])
        assert any(a["agent"] == "agy" for a in status_payload.get("active_room_agents", []))
        assert "agy" in status_payload.get("status_note", "")

        slow_gate.set()
        await asyncio.sleep(0.05)

        # Once idle, check_status warns not to re-announce already-delivered recent completions
        idle_resp = await server._handle_rpc_request(
            3,
            "tools/call",
            {"name": "check_status", "arguments": {}},
            jobs,
            skills,
            proxy,
            "live-sess-1",
            m,
            "default",
            False,
            {},
            rooms=rooms,
        )
        idle_payload = json.loads(idle_resp["result"]["content"][0]["text"])
        assert "active_room_agents" not in idle_payload
        assert "do NOT re-announce" in idle_payload.get("status_note", "")
    finally:
        slow_gate.set()
        await rooms.shutdown()
        await jobs.shutdown()
        m.db.close()
