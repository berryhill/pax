"""Unit and end-to-end tests for live multi-agent group conversation rooms (issue #7)."""
from __future__ import annotations

import asyncio
import contextlib
import json
import socket
import time
from typing import Any

import httpx
import pytest
import uvicorn

from fleet_bridge import server
from fleet_bridge.adapters import AgentAdapter, AgentInfo
from fleet_bridge.config import BridgeConfig
from fleet_bridge.jobs import JobManager
from fleet_bridge.rooms import RoomManager


class _FakeAdapter(AgentAdapter):
    def __init__(
        self,
        name: str,
        handler,
        *,
        aliases: tuple[str, ...] = (),
        available: bool = True,
    ) -> None:
        self._handler = handler
        self.prompts: list[str] = []
        self.info = AgentInfo(
            name=name,
            kind="fake",
            description=f"Fake adapter {name}",
            available=available,
            aliases=aliases,
        )

    async def run(
        self,
        prompt: str,
        on_progress=None,
        skills=None,
        workdir=None,
        conversation_id=None,
    ) -> str:
        self.prompts.append(prompt)
        return await self._handler(prompt)


async def _wait_for(predicate, timeout: float = 3.0) -> None:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return
        await asyncio.sleep(0.01)
    raise AssertionError("Timed out waiting for condition")


@pytest.mark.asyncio
async def test_peer_to_peer_exchange_and_ordered_attributed_turns():
    """agy asks @hermes about the user's proposal; hermes answers agy's specific point without another user prompt."""
    events: list[dict[str, Any]] = []

    async def on_event(msg: dict[str, Any]) -> None:
        events.append(msg)

    async def agy_handler(prompt: str) -> str:
        assert "split the bridge into rooms" in prompt
        return "@hermes can your SSH session keep up with the room delta?"

    async def hermes_handler(prompt: str) -> str:
        # Must see both the user's original proposal AND agy's specific question in order
        assert "split the bridge into rooms" in prompt
        assert "can your SSH session keep up" in prompt
        return "Yes agy, the SSH delta stays small and fast."

    agy = _FakeAdapter("agy", agy_handler)
    hermes = _FakeAdapter("hermes", hermes_handler)
    jobs = JobManager({"agy": agy, "hermes": hermes}, on_event)
    rooms = RoomManager(jobs, on_event)

    try:
        created = rooms.create_room(owner_session_id="sess-1", agents=["agy", "hermes"], title="Architecture")
        room_id = created["room_id"]
        assert set(created["joined"]) == {"agy", "hermes"}

        posted = rooms.post_turn(
            room_id,
            speaker="user",
            text="Let's split the bridge into rooms. agy, what do you think?",
            addressee="agy",
            owner_session_id="sess-1",
        )
        assert posted["triggered"] == ["agy"]

        await _wait_for(
            lambda: len([e for e in events if e.get("method") == "notifications/room_turn"]) >= 2
        )

        turn_events = [e["params"] for e in events if e.get("method") == "notifications/room_turn"]
        assert [t["speaker"] for t in turn_events] == ["agy", "hermes"]
        assert turn_events[0]["addressee"] == "hermes"
        assert turn_events[0]["reply_to"] == posted["turn"]["seq"]
        assert turn_events[1]["reply_to"] == turn_events[0]["seq"]
        assert turn_events[0]["seq"] < turn_events[1]["seq"]
        assert turn_events[0]["latency_ms"] >= 0
        assert "agy to hermes" in turn_events[0]["spoken_prompt"]
    finally:
        await rooms.shutdown()
        await jobs.shutdown()


@pytest.mark.asyncio
async def test_bounded_auto_hops_prevent_infinite_agent_loop():
    """Agents pinging each other stop automatically at max_auto_hops and reset on human turn."""
    events: list[dict[str, Any]] = []

    async def on_event(msg: dict[str, Any]) -> None:
        events.append(msg)

    async def agy_handler(_prompt: str) -> str:
        return "@hermes ping from agy."

    async def hermes_handler(_prompt: str) -> str:
        return "@agy pong from hermes."

    jobs = JobManager(
        {"agy": _FakeAdapter("agy", agy_handler), "hermes": _FakeAdapter("hermes", hermes_handler)},
        on_event,
    )
    rooms = RoomManager(jobs, on_event)

    try:
        created = rooms.create_room(
            owner_session_id="sess-1",
            agents=["agy", "hermes"],
            max_auto_hops=2,
        )
        room_id = created["room_id"]
        rooms.post_turn(room_id, speaker="user", text="Start debating", addressee="agy", owner_session_id="sess-1")

        # Initial agy turn (hop 0 -> triggers hermes hop 1 -> triggers agy hop 2 -> stops!)
        await _wait_for(
            lambda: len([e for e in events if e.get("method") == "notifications/room_turn"]) >= 3
        )
        await asyncio.sleep(0.1)
        turn_events = [e["params"] for e in events if e.get("method") == "notifications/room_turn"]
        assert len(turn_events) == 3
        assert [t["speaker"] for t in turn_events] == ["agy", "hermes", "agy"]

        # Human turn resets auto_hops
        rooms.post_turn(room_id, speaker="user", text="Thanks, wrap up.", request_reply=False, owner_session_id="sess-1")
        room = rooms.get_room(room_id, owner_session_id="sess-1")
        assert room.auto_hops == 0
    finally:
        await rooms.shutdown()
        await jobs.shutdown()


@pytest.mark.asyncio
async def test_concurrent_composition_busy_queueing_and_matt_interrupt():
    """Two agents compose concurrently; busy agent queues follow-up; interrupt cancels in-flight and lets the user redirect."""
    events: list[dict[str, Any]] = []

    async def on_event(msg: dict[str, Any]) -> None:
        events.append(msg)

    async def agy_handler(prompt: str) -> str:
        if "SLOW" in prompt:
            await asyncio.sleep(2.0)
            return "STALE AGY REPLY"
        await asyncio.sleep(0.12)
        if "SECOND_FOR_AGY" in prompt:
            return "Agy handled second turn."
        return "Agy concurrent reply."

    async def hermes_handler(prompt: str) -> str:
        if "Quick redirect now" in prompt:
            return "Hermes redirected cleanly."
        if "SLOW" in prompt:
            await asyncio.sleep(2.0)
            return "STALE HERMES REPLY"
        await asyncio.sleep(0.12)
        return "Hermes concurrent reply."

    jobs = JobManager(
        {"agy": _FakeAdapter("agy", agy_handler), "hermes": _FakeAdapter("hermes", hermes_handler)},
        on_event,
    )
    rooms = RoomManager(jobs, on_event)

    try:
        room_id = rooms.create_room(owner_session_id="s1", agents=["agy", "hermes"])["room_id"]

        # 1. Concurrent composition across both agents (each sleeps 0.12s; total should be < 0.22s)
        t0 = time.monotonic()
        rooms.post_turn(room_id, speaker="user", text="Both weigh in.", addressee="all", owner_session_id="s1")
        await _wait_for(lambda: len([e for e in events if e.get("method") == "notifications/room_turn"]) >= 2)
        elapsed = time.monotonic() - t0
        assert elapsed < 0.35
        speakers = {e["params"]["speaker"] for e in events if e.get("method") == "notifications/room_turn"}
        assert speakers == {"agy", "hermes"}

        # 2. Busy-agent queueing: send two turns to agy back-to-back, ensure second is NOT dropped
        events.clear()
        rooms.post_turn(room_id, speaker="user", text="FIRST_FOR_AGY", addressee="agy", owner_session_id="s1")
        await asyncio.sleep(0.03)  # agy is now busy
        rooms.post_turn(room_id, speaker="user", text="SECOND_FOR_AGY", addressee="agy", owner_session_id="s1")
        await _wait_for(
            lambda: any(
                "Agy handled second turn" in e["params"].get("text", "")
                for e in events
                if e.get("method") == "notifications/room_turn"
            )
        )

        # 3. Interrupt during two slow concurrent replies -> suppresses stale output, allows immediate redirect
        events.clear()
        rooms.post_turn(room_id, speaker="user", text="SLOW task for both", addressee="all", owner_session_id="s1")
        await asyncio.sleep(0.05)
        interrupted = rooms.interrupt_room(room_id, owner_session_id="s1")
        assert interrupted["interrupted"] is True
        assert set(interrupted["cancelled_agents"]) == {"agy", "hermes"}

        # Redirect immediately to hermes
        rooms.post_turn(room_id, speaker="user", text="Quick redirect now", addressee="hermes", owner_session_id="s1")
        await _wait_for(
            lambda: any(
                e.get("method") == "notifications/room_turn" and e["params"]["speaker"] == "hermes"
                for e in events
            )
        )
        turn_texts = [e["params"]["text"] for e in events if e.get("method") == "notifications/room_turn"]
        assert all("STALE" not in txt for txt in turn_texts)
    finally:
        await rooms.shutdown()
        await jobs.shutdown()


@pytest.mark.asyncio
async def test_failure_isolation_leave_mute_and_end_suppress_late_output():
    """Failing agent does not block peers; leave, mute, and end strictly suppress late output."""
    events: list[dict[str, Any]] = []

    async def on_event(msg: dict[str, Any]) -> None:
        events.append(msg)

    async def flaky_handler(_prompt: str) -> str:
        raise RuntimeError("SSH connection timed out")

    async def slow_handler(_prompt: str) -> str:
        await asyncio.sleep(0.25)
        return "LATE_OUTPUT_SHOULD_BE_SUPPRESSED"

    async def fast_handler(_prompt: str) -> str:
        return "Healthy agent answered fine."

    jobs = JobManager(
        {
            "flaky": _FakeAdapter("flaky", flaky_handler),
            "slow": _FakeAdapter("slow", slow_handler),
            "fast": _FakeAdapter("fast", fast_handler),
        },
        on_event,
    )
    rooms = RoomManager(jobs, on_event)

    try:
        room_id = rooms.create_room(owner_session_id="s1", agents=["flaky", "fast"])["room_id"]
        rooms.post_turn(room_id, speaker="user", text="Check status", addressee="all", owner_session_id="s1")
        await _wait_for(lambda: len([e for e in events if e.get("method") == "notifications/room_turn"]) >= 2)
        kinds = {e["params"]["kind"] for e in events if e.get("method") == "notifications/room_turn"}
        assert kinds == {"system", "agent"}

        # Join slow agent, trigger it, then remove it mid-reply -> late output suppressed
        events.clear()
        rooms.join_agents(room_id, ["slow"], owner_session_id="s1")
        rooms.post_turn(room_id, speaker="user", text="Run slow check", addressee="slow", owner_session_id="s1")
        await asyncio.sleep(0.03)
        left = rooms.leave_agents(room_id, ["slow"], owner_session_id="s1")
        assert left["removed"] == ["slow"]
        await asyncio.sleep(0.32)
        assert not any(
            "LATE_OUTPUT_SHOULD_BE_SUPPRESSED" in e["params"].get("text", "")
            for e in events
            if e.get("method") == "notifications/room_turn"
        )

        # Mute blocks triggering; unmute allows again
        rooms.set_muted(room_id, True, owner_session_id="s1")
        muted_post = rooms.post_turn(room_id, speaker="user", text="Muted check", addressee="fast", owner_session_id="s1")
        assert muted_post["triggered"] == []
        rooms.set_muted(room_id, False, owner_session_id="s1")

        # End room while slow agent is running -> late output suppressed
        rooms.join_agents(room_id, ["slow"], owner_session_id="s1")
        rooms.post_turn(room_id, speaker="user", text="Another slow run", addressee="slow", owner_session_id="s1")
        await asyncio.sleep(0.03)
        ended = rooms.end_room(room_id, owner_session_id="s1")
        assert ended["status"] == "ended"
        await asyncio.sleep(0.32)
        assert not any(
            "LATE_OUTPUT_SHOULD_BE_SUPPRESSED" in e["params"].get("text", "")
            for e in events
            if e.get("method") == "notifications/room_turn"
        )
    finally:
        await rooms.shutdown()
        await jobs.shutdown()


@pytest.mark.asyncio
async def test_e2e_sse_room_voice_turn_fanout_reconnect_resume_and_solo_compat(tmp_path, monkeypatch):
    """Full HTTP/SSE integration: room MCP tools, /api/v1/context/turns fan-out, sequence resume,
    incognito isolation, and ordinary solo dispatch_task compatibility."""
    monkeypatch.setenv("FLEET_DATA_DIR", str(tmp_path / "data"))
    monkeypatch.setattr(server, "AUDIT_LOG_PATH", tmp_path / "events.jsonl")
    monkeypatch.setattr(server, "_load_fleet_instructions", lambda: "Test context")

    hermes_stub = tmp_path / "hermes"
    hermes_stub.write_text(
        "#!/usr/bin/env python3\n"
        "import json, sys\n"
        "prompt = sys.stdin.read()\n"
        'if "Live Group Room:" in prompt:\n'
        '    print(json.dumps({"type": "result", "text": "Hermes heard the room clearly."}))\n'
        "else:\n"
        '    print(json.dumps({"type": "result", "text": "Solo dispatch ok."}))\n'
    )
    hermes_stub.chmod(0o700)

    agy_stub = tmp_path / "agy"
    agy_stub.write_text(
        "#!/usr/bin/env python3\n"
        "import json, sys\n"
        'joined = " ".join(sys.argv[1:])\n'
        'if "Live Group Room:" in joined:\n'
        '    print(json.dumps({"response": "@hermes can you confirm the bridge test?"}))\n'
        "else:\n"
        '    print(json.dumps({"response": "Agy solo ok."}))\n'
    )
    agy_stub.chmod(0o700)

    token = "room-test-token"
    app = server.create_app(
        BridgeConfig(
            host="127.0.0.1",
            bearer_token=token,
            hermes_bin=str(hermes_stub),
            agy_bin=str(agy_stub),
            enable_agy=True,
            enable_doer=False,
        )
    )

    sock = socket.socket()
    sock.bind(("127.0.0.1", 0))
    port = sock.getsockname()[1]
    srv = uvicorn.Server(uvicorn.Config(app, log_level="error", timeout_graceful_shutdown=1))
    run = asyncio.create_task(srv.serve(sockets=[sock]))
    try:
        async with asyncio.timeout(10):
            while not srv.started:
                await asyncio.sleep(0.01)

        async with httpx.AsyncClient(
            base_url=f"http://127.0.0.1:{port}", timeout=8
        ) as c, contextlib.AsyncExitStack() as stack:

            async def open_sse(private: bool = False):
                headers = {
                    "Authorization": f"Bearer {token}",
                    "X-Fleet-Incognito": str(int(private)),
                }
                resp = await stack.enter_async_context(
                    c.stream("GET", "/mcp_server/sse", headers=headers)
                )
                resp.raise_for_status()
                lines = resp.aiter_lines()
                assert await anext(lines) == "event: endpoint"
                url = (await anext(lines)).removeprefix("data: ")
                return headers, url, lines

            req_counter = [0]

            async def rpc(conn, method: str, params: dict[str, Any] | None = None):
                h, url, lines = conn
                req_counter[0] += 1
                rid = req_counter[0]
                r = await c.post(url, headers=h, json={"id": rid, "method": method, "params": params or {}})
                assert r.status_code == 202
                while True:
                    line = await anext(lines)
                    if line.startswith("data: "):
                        payload = json.loads(line[6:])
                        if payload.get("id") == rid:
                            return payload["result"]

            async def call_tool(conn, name: str, **args):
                res = await rpc(conn, "tools/call", {"name": name, "arguments": args})
                assert not res.get("isError"), res
                return json.loads(res["content"][0]["text"])

            async def wait_notification(conn, method: str):
                _, _, lines = conn
                async with asyncio.timeout(6):
                    while True:
                        line = await anext(lines)
                        if line.startswith("data: "):
                            payload = json.loads(line[6:])
                            if payload.get("method") == method:
                                return payload["params"]

            main_conn = await open_sse(private=False)
            incog_conn = await open_sse(private=True)

            tools = await rpc(main_conn, "tools/list")
            tool_names = {t["name"] for t in tools["tools"]}
            assert {"room_manage", "room_send"} <= tool_names

            # Create room with agy and hermes
            created = await call_tool(
                main_conn,
                "room_manage",
                action="create",
                agents=["agy", "hermes"],
                title="Live Call",
            )
            room_id = created["room_id"]
            assert set(created["joined"]) == {"agy", "hermes"}

            # Finalized user voice turn via /api/v1/context/turns fans out & triggers agy -> @hermes!
            r_turns = await c.post(
                "/api/v1/context/turns",
                headers=main_conn[0],
                json={
                    "session_id": "android-call-1",
                    "turns": [
                        {"id": "v1", "role": "user", "text": "agy, check with hermes about the bridge test", "ts": 1.0},
                        {"id": "v2", "role": "assistant", "text": "Bringing agy in now.", "ts": 2.0},
                    ],
                },
            )
            assert r_turns.status_code == 200
            assert r_turns.json()["room_routed"] == 2

            first_turn = await wait_notification(main_conn, "notifications/room_turn")
            second_turn = await wait_notification(main_conn, "notifications/room_turn")
            assert [first_turn["speaker"], second_turn["speaker"]] == ["agy", "hermes"]
            assert first_turn["seq"] < second_turn["seq"]

            # Android reconnect resume by sequence without replaying old turns
            r_resume = await c.get(
                f"/api/v1/rooms/{room_id}/turns",
                headers=main_conn[0],
                params={"after_seq": first_turn["seq"]},
            )
            assert r_resume.status_code == 200
            resume_body = r_resume.json()
            assert [t["seq"] for t in resume_body["turns"]] == [second_turn["seq"]]
            assert resume_body["latest_seq"] == second_turn["seq"]

            # Incognito session cannot see non-private room and private room stays isolated
            incog_list = await call_tool(incog_conn, "room_manage", action="list")
            assert incog_list["rooms"] == []

            # Ordinary solo dispatch_task still works unchanged
            dispatched = await call_tool(main_conn, "dispatch_task", agent="hermes", prompt="Solo check")
            assert dispatched["status"] == "dispatched"
            solo_update = await wait_notification(main_conn, "notifications/fleet_update")
            assert "Solo dispatch ok." in solo_update["summary"]
    finally:
        srv.should_exit = True
        await run
