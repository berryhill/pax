"""Tests for Issue #128: Channel-scoped mutually exclusive conversations with shared Pax memory."""
from __future__ import annotations

import asyncio
import contextlib
import json
import socket
import sqlite3
import time
from typing import Any

import httpx
import pytest
import uvicorn

from fleet_bridge.adapters import AgentAdapter, AgentInfo
from fleet_bridge.config import BridgeConfig
from fleet_bridge.jobs import JobManager
from fleet_bridge.memory import Memory
from fleet_bridge.rooms import RoomManager
from fleet_bridge.server import create_app


class _FastStubAdapter(AgentAdapter):
    def __init__(self, name: str, reply: str, delay: float = 0.03) -> None:
        self._reply = reply
        self._delay = delay
        self.prompts: list[str] = []
        self.info = AgentInfo(
            name=name,
            kind="fake",
            description=f"Stub {name}",
            available=True,
        )

    async def run(self, prompt: str, **kwargs) -> str:
        self.prompts.append(prompt)
        await asyncio.sleep(self._delay)
        return self._reply


def test_schema_v5_migration_backfills_browser_rows_without_data_loss(tmp_path):
    """Upgrading an existing v4 memory.sqlite3 preserves all rows and tags browser-* as chrome."""
    db_path = tmp_path / "memory.sqlite3"
    con = sqlite3.connect(db_path)
    now = time.time()
    con.executescript(
        """
        CREATE TABLE schema_migrations(version INTEGER PRIMARY KEY);
        CREATE TABLE users(user_id TEXT PRIMARY KEY, memory_enabled INTEGER NOT NULL DEFAULT 1, epoch INTEGER NOT NULL DEFAULT 0);
        CREATE TABLE records(user_id TEXT, id TEXT, session_id TEXT, kind TEXT, content TEXT, created REAL, expires REAL, PRIMARY KEY(user_id, id));
        CREATE TABLE sessions(
            user_id TEXT, job_id TEXT NOT NULL, handle TEXT NOT NULL, agent TEXT NOT NULL,
            title TEXT NOT NULL, prompt TEXT NOT NULL, workdir TEXT, worktree_path TEXT,
            branch TEXT, conversation_id TEXT, origin_voice_session TEXT, status TEXT NOT NULL,
            current_step TEXT NOT NULL DEFAULT '', summary TEXT NOT NULL DEFAULT '',
            error TEXT NOT NULL DEFAULT '', tags TEXT NOT NULL DEFAULT '', links TEXT NOT NULL DEFAULT '[]',
            created REAL NOT NULL, updated REAL NOT NULL, finished REAL, delivered REAL,
            expires REAL NOT NULL, PRIMARY KEY(user_id, job_id)
        );
        INSERT INTO schema_migrations VALUES (1), (2), (3), (4);
        INSERT INTO users VALUES ('default', 1, 0);
        """
    )
    con.execute(
        "INSERT INTO records VALUES (?, ?, ?, ?, ?, ?, ?)",
        ("default", "r-phone", "a6280b08e231", "voice_turn", "[User] Phone turn", now - 60, now + 3600),
    )
    con.execute(
        "INSERT INTO records VALUES (?, ?, ?, ?, ?, ?, ?)",
        ("default", "r-chrome", "browser-mx7rxvpv", "voice_turn", "[User] Chrome turn", now - 30, now + 3600),
    )
    con.commit()
    con.close()

    m = Memory(tmp_path)
    try:
        versions = {int(r[0]) for r in m.db.execute("SELECT version FROM schema_migrations").fetchall()}
        assert 5 in versions

        phone_rows = m.rows("default", source="phone")
        chrome_rows = m.rows("default", source="chrome")
        all_rows = m.rows("default", source="all")

        assert len(all_rows) == 2
        assert [r["id"] for r in phone_rows] == ["r-phone"]
        assert phone_rows[0]["source"] == "phone"
        assert [r["id"] for r in chrome_rows] == ["r-chrome"]
        assert chrome_rows[0]["source"] == "chrome"
    finally:
        m.db.close()


def test_channel_scoped_briefings_share_facts_and_isolate_recent_turns(tmp_path):
    """Saved facts are global; recent turns are channel-scoped with a cross-channel recall hint."""
    m = Memory(tmp_path)
    try:
        m.put("default", "s-phone", "fact", "User prefers dark mode", source="phone")
        m.put("default", "s-phone", "voice_turn", "[User] Pick up groceries on the way home", source="phone")
        m.put("default", "s-chrome", "voice_turn", "[User] Debug the CSS flex layout on tab 3", source="chrome")

        phone_brief = m.briefing("default", source="phone")
        chrome_brief = m.briefing("default", source="chrome")

        # Both channels see global saved facts
        assert "User prefers dark mode" in phone_brief
        assert "User prefers dark mode" in chrome_brief

        # Active conversation turns do NOT bleed across channels
        assert "Pick up groceries" in phone_brief
        assert "Debug the CSS flex layout" not in phone_brief
        assert "Other channels" in phone_brief
        assert "- chrome: 1 recent entries" in phone_brief

        assert "Debug the CSS flex layout" in chrome_brief
        assert "Pick up groceries" not in chrome_brief
        assert "Other channels" in chrome_brief
        assert "- phone: 1 recent entries" in chrome_brief

        # Delta briefing scopes turns by channel while keeping new global facts
        since_ts = time.time()
        time.sleep(0.01)
        m.put("default", "s-chrome", "fact", "Project codename is Helios", source="chrome")
        m.put("default", "s-chrome", "voice_turn", "[User] Open PR 128", source="chrome")
        m.put("default", "s-phone", "voice_turn", "[User] Call mom at 5", source="phone")

        phone_delta = m.delta_briefing("default", since=since_ts, source="phone")
        assert "Project codename is Helios" in phone_delta
        assert "Call mom at 5" in phone_delta
        assert "Open PR 128" not in phone_delta
    finally:
        m.db.close()


@pytest.mark.asyncio
async def test_room_passive_fanout_does_not_leak_across_channels():
    """Chrome turns posted while a phone group room is active must NOT trigger the phone room."""
    events: list[dict[str, Any]] = []

    async def on_event(msg: dict[str, Any]) -> None:
        events.append(msg)

    agy = _FastStubAdapter("agy", "Agy reply", delay=0.01)
    jobs = JobManager({"agy": agy}, on_event)
    rooms = RoomManager(jobs, on_event)

    try:
        rooms.create_room(
            owner_session_id="phone-sess-1",
            owner_source="phone",
            agents=["agy"],
            title="Phone Room",
        )

        # Passive turn from Chrome (different channel) must NOT match phone's active room
        leaked = rooms.ingest_voice_turn(
            session_id="chrome-sess-1",
            role="user",
            text="Hey agy check this browser tab",
            external_id="chrome-t1",
            source="chrome",
        )
        assert leaked is None

        # Same-channel phone turn still matches normally
        ok = rooms.ingest_voice_turn(
            session_id="phone-sess-1",
            role="user",
            text="Hey agy confirm phone room",
            external_id="phone-t1",
            source="phone",
        )
        assert ok is not None
        assert ok["triggered"] == ["agy"]
        await asyncio.sleep(0.05)
        assert len(agy.prompts) == 1
    finally:
        await rooms.shutdown()
        await jobs.shutdown()


@pytest.mark.asyncio
async def test_concurrent_phone_and_chrome_sse_isolation_and_cross_channel_recall(tmp_path, monkeypatch):
    """End-to-end ASGI test: concurrent phone & Chrome SSE sessions stay mutually exclusive
    for briefings and fleet notifications, while sharing facts and cross-channel recall_memory."""
    monkeypatch.setenv("FLEET_DATA_DIR", str(tmp_path / "data"))
    token = "channel-test-token"
    stub_hermes = _FastStubAdapter("hermes", "Completed chrome task cleanly.", delay=0.04)

    import fleet_bridge.server as srv

    monkeypatch.setattr(
        srv,
        "build_default_registry",
        lambda *_a, **_kw: {"hermes": stub_hermes},
    )

    app = create_app(
        BridgeConfig(
            host="127.0.0.1",
            bearer_token=token,
            enable_agy=False,
            enable_doer=False,
            discover_local_profiles=False,
        )
    )

    sock = socket.socket()
    sock.bind(("127.0.0.1", 0))
    port = sock.getsockname()[1]
    uvi = uvicorn.Server(uvicorn.Config(app, log_level="error", timeout_graceful_shutdown=1))
    run_task = asyncio.create_task(uvi.serve(sockets=[sock]))
    try:
        async with asyncio.timeout(10):
            while not uvi.started:
                await asyncio.sleep(0.01)

        async with httpx.AsyncClient(
            base_url=f"http://127.0.0.1:{port}", timeout=5
        ) as client, contextlib.AsyncExitStack() as stack:
            async def open_sse(client_header: str | None = None):
                hdrs = {"Authorization": f"Bearer {token}"}
                if client_header:
                    hdrs["X-Pax-Client"] = client_header
                resp = await stack.enter_async_context(
                    client.stream("GET", "/mcp_server/sse", headers=hdrs)
                )
                resp.raise_for_status()
                lines = resp.aiter_lines()
                assert await anext(lines) == "event: endpoint"
                endpoint = (await anext(lines)).removeprefix("data: ").strip()
                sid = endpoint.split("session_id=")[-1]
                return {"headers": hdrs, "endpoint": endpoint, "sid": sid, "lines": lines, "queue": []}

            async def rpc(conn, method: str, params: dict | None = None, req_id: int = 1):
                r = await client.post(
                    conn["endpoint"],
                    headers=conn["headers"],
                    json={"jsonrpc": "2.0", "id": req_id, "method": method, "params": params or {}},
                )
                assert r.status_code == 202
                while True:
                    line = await anext(conn["lines"])
                    if line.startswith("data: "):
                        payload = json.loads(line[6:])
                        if payload.get("id") == req_id:
                            return payload["result"]
                        conn["queue"].append(payload)

            async def call_tool(conn, name: str, args: dict | None = None, req_id: int = 2):
                res = await rpc(conn, "tools/call", {"name": name, "arguments": args or {}}, req_id=req_id)
                return json.loads(res["content"][0]["text"])

            phone = await open_sse(None)
            chrome = await open_sse("chrome")

            phone_init = await rpc(phone, "initialize", {"clientInfo": {"name": "pax-android"}})
            chrome_init = await rpc(chrome, "initialize", {"clientInfo": {"name": "pax-chrome-sidepanel"}})
            assert phone_init["serverInfo"]["channel"] == "phone"
            assert chrome_init["serverInfo"]["channel"] == "chrome"

            # Save a shared fact + separate turns on each channel
            await call_tool(phone, "remember_fact", {"content": "Primary repo is pax"}, req_id=10)
            r_p = await client.post(
                "/api/v1/context/turns",
                headers={"Authorization": f"Bearer {token}"},
                json={
                    "session_id": phone["sid"],
                    "turns": [{"id": "p1", "role": "user", "text": "Phone topic: schedule dentist"}],
                },
            )
            assert r_p.status_code == 200

            r_c = await client.post(
                "/api/v1/context/turns",
                headers={"Authorization": f"Bearer {token}", "X-Pax-Client": "chrome"},
                json={
                    "session_id": chrome["sid"],
                    "source": "chrome",
                    "turns": [{"id": "c1", "role": "user", "text": "Chrome topic: inspect GitHub PR"}],
                },
            )
            assert r_c.status_code == 200

            # Cross-channel recall_memory works from either side while current session stays scoped
            chrome_sees_phone = await call_tool(chrome, "recall_memory", {"source": "phone"}, req_id=11)
            assert any("schedule dentist" in r["content"] for r in chrome_sees_phone["records"])
            assert all("inspect GitHub PR" not in r["content"] for r in chrome_sees_phone["records"])

            chrome_sees_current = await call_tool(chrome, "recall_memory", {"session_id": "current"}, req_id=12)
            assert any("inspect GitHub PR" in r["content"] for r in chrome_sees_current["records"])
            assert all("schedule dentist" not in r["content"] for r in chrome_sees_current["records"])

            phone_sees_chrome = await call_tool(phone, "recall_memory", {"source": "chrome"}, req_id=13)
            assert any("inspect GitHub PR" in r["content"] for r in phone_sees_chrome["records"])

            phone_sees_all = await call_tool(phone, "recall_memory", {"source": "all"}, req_id=14)
            all_text = " ".join(r["content"] for r in phone_sees_all["records"])
            assert "schedule dentist" in all_text
            assert "inspect GitHub PR" in all_text
            assert "Primary repo is pax" in all_text

            # Dispatching from Chrome must push fleet_update ONLY to Chrome, not interrupt active phone call
            await call_tool(chrome, "dispatch_task", {"agent": "hermes", "prompt": "Check CI logs"}, req_id=15)

            chrome_update = None
            while chrome_update is None:
                if chrome["queue"]:
                    cand = chrome["queue"].pop(0)
                    if cand.get("method") == "notifications/fleet_update":
                        chrome_update = cand
                        break
                line = await asyncio.wait_for(anext(chrome["lines"]), timeout=3.0)
                if line.startswith("data: "):
                    cand = json.loads(line[6:])
                    if cand.get("method") == "notifications/fleet_update":
                        chrome_update = cand

            assert chrome_update["params"]["source"] == "chrome"
            assert "Completed chrome task" in chrome_update["params"]["summary"]

            # Verify phone SSE session received NO unsolicited Chrome fleet_update
            ping_res = await rpc(phone, "ping", {}, req_id=16)
            assert ping_res == {}
            assert not any(m.get("method") == "notifications/fleet_update" for m in phone["queue"])

            # Verify agent prompt dispatched from Chrome carried Chrome context, NOT phone dentist chatter
            assert len(stub_hermes.prompts) == 1
            assert "inspect GitHub PR" in stub_hermes.prompts[0]
            assert "schedule dentist" not in stub_hermes.prompts[0]

            # A fresh phone initialize sees phone context + shared fact + chrome awareness hint (no raw chrome leak)
            phone2 = await open_sse(None)
            phone2_init = await rpc(phone2, "initialize", {"clientInfo": {"name": "pax-android"}}, req_id=17)
            instr = phone2_init["instructions"]
            assert "Primary repo is pax" in instr
            assert "schedule dentist" in instr
            assert "inspect GitHub PR" not in instr
            assert "recall_memory" in instr
            assert "- chrome:" in instr
    finally:
        uvi.should_exit = True
        with contextlib.suppress(Exception):
            await asyncio.wait_for(run_task, timeout=3)
        sock.close()
        app.state.memory.db.close()
