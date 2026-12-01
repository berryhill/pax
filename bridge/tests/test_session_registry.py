"""End-to-end tests for persistent session registry, agy stream-json continuity,
worktree isolation, ambiguity-safe cancellation, undelivered inbox, REST routes,
and zombie-room auto-detach/cleanup."""
from __future__ import annotations

import asyncio
import contextlib
import json
import os
import socket
import subprocess

import httpx
import pytest
import uvicorn

from fleet_bridge import server
from fleet_bridge.config import BridgeConfig
from fleet_bridge.memory import Memory


def _init_temp_git_repo(repo_dir):
    repo_dir.mkdir(parents=True, exist_ok=True)
    subprocess.run(["git", "init", "-b", "main"], cwd=repo_dir, check=True, capture_output=True)
    subprocess.run(["git", "config", "user.email", "test@example.com"], cwd=repo_dir, check=True)
    subprocess.run(["git", "config", "user.name", "Test User"], cwd=repo_dir, check=True)
    (repo_dir / "README.md").write_text("# Demo\n", encoding="utf-8")
    subprocess.run(["git", "add", "README.md"], cwd=repo_dir, check=True)
    subprocess.run(["git", "commit", "-m", "Initial commit"], cwd=repo_dir, check=True, capture_output=True)


def test_memory_session_registry_schema_v3_and_board(tmp_path):
    m = Memory(tmp_path)
    versions = {r[0] for r in m.db.execute("SELECT version FROM schema_migrations").fetchall()}
    assert {1, 2, 3} <= versions

    h1 = m.next_session_handle("default")
    assert h1 == "S1"
    m.upsert_session(
        "default",
        job_id="job-aaa111",
        handle=h1,
        agent="agy",
        title="Audit issue 11 Bearer secret-abc",
        prompt="Check issue 11",
        workdir="/tmp/demo-repo",
        conversation_id="conv-111111",
        status="running",
        tags=("demo-repo", "issue-11"),
    )
    h2 = m.next_session_handle("default")
    assert h2 == "S2"
    m.upsert_session(
        "default",
        job_id="job-bbb222",
        handle=h2,
        agent="hermes",
        title="Check audio status",
        prompt="Check audio",
        status="completed",
        summary="Audio is green",
        delivered=None,
    )

    # Secret redaction & flexible resolution (handle, #N, conversation_id, prefix)
    s1 = m.get_session("default", "s1")
    assert s1 is not None
    assert "secret-abc" not in s1["title"]
    assert "[redacted]" in s1["title"]
    assert m.get_session("default", "#1")["job_id"] == "job-aaa111"
    assert m.get_session("default", "conv-111111")["handle"] == "S1"
    assert m.get_session("default", "job-aaa")["handle"] == "S1"

    # Restart marks stale running rows interrupted
    assert m.mark_interrupted_running("default") == 1
    assert m.get_session("default", "S1")["status"] == "interrupted"

    # Session board surfaces undelivered + interrupted sessions
    board, undelivered = m.session_board_briefing("default")
    assert "Live Fleet Session Board" in board
    assert "S2" in board and "Audio is green" in board
    assert "job-bbb222" in undelivered
    m.mark_sessions_delivered("default", undelivered)
    assert m.undelivered_sessions("default") == []

    # Filtering & forget
    assert len(m.list_sessions("default", agent="agy", query="issue-11")) == 1
    m.forget("default")
    assert m.list_sessions("default") == []
    m.db.close()


@pytest.mark.asyncio
async def test_agy_stream_json_resume_worktree_cancel_and_undelivered_inbox(tmp_path, monkeypatch):
    monkeypatch.setenv("FLEET_DATA_DIR", str(tmp_path / "data"))
    monkeypatch.setattr(server, "AUDIT_LOG_PATH", tmp_path / "events.jsonl")
    monkeypatch.setattr(server, "_load_fleet_instructions", lambda: "Test fleet context")

    repo_dir = tmp_path / "demo-repo"
    _init_temp_git_repo(repo_dir)

    # Stub agy supporting --output-format stream-json, --resume, slow tasks, and intermediate waiting turns
    agy_stub = tmp_path / "agy"
    agy_stub.write_text(
        "#!/usr/bin/env python3\n"
        "import json, os, sys, time, uuid\n"
        "argv = sys.argv[1:]\n"
        "cwd = os.getcwd()\n"
        "prompt = ''\n"
        "resume_id = None\n"
        "for i, arg in enumerate(argv):\n"
        "    if arg.startswith('-p='):\n"
        "        prompt = arg[3:]\n"
        "    elif arg == '--resume' and i + 1 < len(argv):\n"
        "        resume_id = argv[i + 1]\n"
        "conv_id = resume_id or f'conv-{uuid.uuid4().hex[:12]}'\n"
        "current_req = prompt.split('Prior conversation context', 1)[0]\n"
        "with open(sys.argv[0] + '.trace', 'a', encoding='utf-8') as fh:\n"
        "    fh.write(json.dumps({'cwd': cwd, 'resume': resume_id, 'conv_id': conv_id, 'prompt': prompt}) + '\\n')\n"
        "print(json.dumps({'event': 'init', 'conversation_id': conv_id, 'init': {'cwd': cwd}}), flush=True)\n"
        "if 'SLOW_TASK' in current_req:\n"
        "    print(json.dumps({'event': 'step_update', 'step_update': {'conversation_id': conv_id, 'step_index': 1, 'state': 'ACTIVE', 'step_type': 'run_command'}}), flush=True)\n"
        "    time.sleep(2.5)\n"
        "if 'DELAY_UNDELIVERED' in current_req:\n"
        "    time.sleep(0.35)\n"
        "if 'MULTI_TURN' in current_req:\n"
        "    print(json.dumps({'event': 'step_update', 'step_update': {'conversation_id': conv_id, 'step_index': 1, 'state': 'DONE', 'step_type': 'agent_response', 'text_delta': 'Waiting for the test suite to finish running.'}}), flush=True)\n"
        "    print(json.dumps({'event': 'step_update', 'step_update': {'conversation_id': conv_id, 'step_index': 2, 'state': 'DONE', 'step_type': 'agent_response', 'text_delta': 'All 52 bridge tests passed and the implementation is fully complete.'}}), flush=True)\n"
        "    final_resp = 'Waiting for the test suite to finish running. All 52 bridge tests passed and the implementation is fully complete.'\n"
        "else:\n"
        "    final_resp = f'Completed in {os.path.basename(cwd)} (resumed={bool(resume_id)}).'\n"
        "    print(json.dumps({'event': 'step_update', 'step_update': {'conversation_id': conv_id, 'step_index': 1, 'state': 'DONE', 'step_type': 'agent_response', 'text_delta': final_resp}}), flush=True)\n"
        "print(json.dumps({'event': 'result', 'result': {'conversation_id': conv_id, 'status': 'SUCCESS', 'response': final_resp}}), flush=True)\n"
    )
    agy_stub.chmod(0o700)
    trace_file = tmp_path / "agy.trace"

    token = "session-registry-token"
    app = server.create_app(
        BridgeConfig(
            host="127.0.0.1",
            bearer_token=token,
            workdir=str(repo_dir),
            agy_bin=str(agy_stub),
            enable_agy=True,
            enable_doer=False,
            agy_skip_permissions=True,
            room_disconnect_grace_sec=0.25,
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

        async with httpx.AsyncClient(base_url=f"http://127.0.0.1:{port}", timeout=8) as c:
            req_counter = [0]

            async def open_sse(stack: contextlib.AsyncExitStack):
                headers = {"Authorization": f"Bearer {token}"}
                resp = await stack.enter_async_context(c.stream("GET", "/mcp_server/sse", headers=headers))
                resp.raise_for_status()
                lines = resp.aiter_lines()
                assert await anext(lines) == "event: endpoint"
                url = (await anext(lines)).removeprefix("data: ")
                return headers, url, lines

            async def rpc(conn, method: str, params: dict | None = None):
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

            async def call_tool(conn, name: str, expect_error: bool = False, **args):
                res = await rpc(conn, "tools/call", {"name": name, "arguments": args})
                assert bool(res.get("isError")) is expect_error, res
                return json.loads(res["content"][0]["text"])

            async def wait_fleet_update(conn):
                _, _, lines = conn
                async with asyncio.timeout(6):
                    while True:
                        line = await anext(lines)
                        if line.startswith("data: "):
                            payload = json.loads(line[6:])
                            if payload.get("method") == "notifications/fleet_update":
                                return payload["params"]

            async with contextlib.AsyncExitStack() as stack:
                conn = await open_sse(stack)

                # 1. Verify list_sessions is exposed and multi-turn stream-json isolates final answer
                tools_res = await rpc(conn, "tools/list")
                assert "list_sessions" in {t["name"] for t in tools_res["tools"]}

                d1 = await call_tool(
                    conn,
                    "dispatch_task",
                    agent="agy",
                    workdir=str(repo_dir),
                    prompt="MULTI_TURN audit issue #14",
                )
                assert d1["handle"] == "S1"
                u1 = await wait_fleet_update(conn)
                assert u1["handle"] == "S1"
                assert u1["conversation_id"].startswith("conv-")
                # Final turn isolated: no stale "Waiting for..." prefix!
                assert "All 52 bridge tests passed" in u1["summary"]
                assert "Waiting for the test suite" not in u1["summary"]

                # 2. Resume S1 by short handle without specifying agent or conversation_id
                d2 = await call_tool(
                    conn,
                    "dispatch_task",
                    session="S1",
                    prompt="Follow up on issue #14",
                )
                assert d2["handle"] == "S2"
                assert d2["resumed"] is True
                assert d2["conversation_id"] == u1["conversation_id"]
                u2 = await wait_fleet_update(conn)
                assert "resumed=True" in u2["summary"]

                # 3. Workdir collision guard + automatic git worktree isolation + ambiguity-safe cancel
                d3 = await call_tool(
                    conn,
                    "dispatch_task",
                    agent="agy",
                    workdir=str(repo_dir),
                    prompt="SLOW_TASK implement issue #15",
                )
                assert d3["handle"] == "S3"

                # Second agy dispatch in same dir without worktree/allow_concurrent is blocked with conflict
                conflict = await call_tool(
                    conn,
                    "dispatch_task",
                    expect_error=True,
                    agent="agy",
                    workdir=str(repo_dir),
                    prompt="Another edit in same dir",
                )
                assert conflict["conflict"] is True
                assert any(s["handle"] == "S3" for s in conflict["active_sessions_in_workdir"])

                # With worktree=True, succeeds in an isolated git worktree on branch pax/s4-...
                d4 = await call_tool(
                    conn,
                    "dispatch_task",
                    agent="agy",
                    workdir=str(repo_dir),
                    worktree=True,
                    prompt="SLOW_TASK polish issue #18",
                )
                assert d4["handle"] == "S4"
                assert d4["branch"].startswith("pax/s4-")
                await asyncio.sleep(0.15)

                # Ambiguous cancel by agent refuses and lists both S3 & S4
                amb = await call_tool(conn, "cancel_task", agent="agy")
                assert amb["cancelled"] is False
                assert amb["ambiguous"] is True
                assert {m["handle"] for m in amb["matching_running"]} == {"S3", "S4"}

                # Cancel S3 specifically by handle -> echoes S3 title and lists S4 as still_running
                c3 = await call_tool(conn, "cancel_task", session="S3")
                assert c3["cancelled"] is True
                assert c3["handle"] == "S3"
                assert "issue #15" in c3["cancelled_title"]
                assert [r["handle"] for r in c3["still_running"]] == ["S4"]

                # Cancel S4 via REST endpoint and verify REST /api/v1/sessions & /api/v1/jobs
                hdr = {"Authorization": f"Bearer {token}"}
                r_cancel = await c.post("/api/v1/sessions/S4/cancel", headers=hdr)
                assert r_cancel.status_code == 200 and r_cancel.json()["cancelled"] is True

                r_list = await c.get("/api/v1/sessions", headers=hdr, params={"status": "cancelled"})
                assert r_list.status_code == 200
                cancelled_handles = {s["handle"] for s in r_list.json()["sessions"]}
                assert {"S3", "S4"} <= cancelled_handles

                # 4. Dispatch a job that finishes AFTER SSE closes -> undelivered inbox on next call
                d5 = await call_tool(
                    conn,
                    "dispatch_task",
                    agent="agy",
                    workdir=str(repo_dir),
                    prompt="DELAY_UNDELIVERED check deployment",
                )
                assert d5["handle"] == "S5"

            # SSE connection #1 is now closed! Wait for S5 to finish while disconnected.
            await asyncio.sleep(0.55)

            # Open SSE connection #2 and verify initialize delivers S5 in Live Fleet Session Board
            async with contextlib.AsyncExitStack() as stack2:
                conn2 = await open_sse(stack2)
                init2 = await rpc(conn2, "initialize")
                assert "Live Fleet Session Board" in init2["instructions"]
                assert "Undelivered updates" in init2["instructions"]
                assert "S5" in init2["instructions"]

                # Subsequent initialize no longer repeats S5 as undelivered (now in Recent sessions)
                init3 = await rpc(conn2, "initialize")
                assert "Undelivered updates" not in init3["instructions"]
                assert "S5" in init3["instructions"]

                # list_sessions retrieval by keyword across conversations
                found = await call_tool(conn2, "list_sessions", query="issue-14")
                assert any(s["handle"] == "S1" for s in found["sessions"])

        # Verify audit log has tool names & handles without leaking prompts
        audit_text = (tmp_path / "events.jsonl").read_text(encoding="utf-8")
        assert '"tool": "dispatch_task"' in audit_text
        assert '"handle": "S1"' in audit_text
        assert "MULTI_TURN" not in audit_text

        # Verify agy trace confirmed real --resume and worktree isolation
        traces = [json.loads(line) for line in trace_file.read_text().splitlines() if line.strip()]
        assert traces[0]["prompt"].startswith("[Task: ")
        assert traces[1]["resume"] == traces[0]["conv_id"]
        assert any(".worktrees/s4-" in t["cwd"] for t in traces)
    finally:
        srv.should_exit = True
        await run
        sock.close()


@pytest.mark.asyncio
async def test_zombie_room_detaches_on_disconnect_and_auto_ends(tmp_path, monkeypatch):
    monkeypatch.setenv("FLEET_DATA_DIR", str(tmp_path / "data"))
    monkeypatch.setattr(server, "AUDIT_LOG_PATH", tmp_path / "events.jsonl")
    monkeypatch.setattr(server, "_load_fleet_instructions", lambda: "Test fleet context")

    agy_stub = tmp_path / "agy"
    agy_stub.write_text(
        "#!/usr/bin/env python3\n"
        "import json\n"
        "print(json.dumps({'response': 'Room reply ok.'}))\n"
    )
    agy_stub.chmod(0o700)

    token = "zombie-room-token"
    app = server.create_app(
        BridgeConfig(
            host="127.0.0.1",
            bearer_token=token,
            agy_bin=str(agy_stub),
            enable_agy=True,
            enable_doer=False,
            room_disconnect_grace_sec=0.35,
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

        async with httpx.AsyncClient(base_url=f"http://127.0.0.1:{port}", timeout=8) as c:
            headers = {"Authorization": f"Bearer {token}"}
            req_counter = [0]

            async def open_sse(stack: contextlib.AsyncExitStack):
                resp = await stack.enter_async_context(c.stream("GET", "/mcp_server/sse", headers=headers))
                resp.raise_for_status()
                lines = resp.aiter_lines()
                assert await anext(lines) == "event: endpoint"
                url = (await anext(lines)).removeprefix("data: ")
                return headers, url, lines

            async def rpc(conn, method: str, params: dict | None = None):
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

            # Call 1 creates a room and then disconnects
            async with contextlib.AsyncExitStack() as stack1:
                conn1 = await open_sse(stack1)
                res = await rpc(
                    conn1,
                    "tools/call",
                    {"name": "room_manage", "arguments": {"action": "create", "agents": ["agy"], "title": "Brief Room"}},
                )
                room_id = json.loads(res["content"][0]["text"])["room_id"]
                assert (await c.get("/health")).json()["active_rooms"] == 1

            # Wait briefly for SSE disconnect cleanup to detach the room
            await asyncio.sleep(0.08)

            # A new call's passive voice turns MUST NOT be hijacked by the detached room!
            r_turn = await c.post(
                "/api/v1/context/turns",
                headers=headers,
                json={
                    "session_id": "new-call-2",
                    "turns": [{"id": "t-new-1", "role": "user", "text": "agy, this is a separate call", "ts": 10.0}],
                },
            )
            assert r_turn.status_code == 200
            assert "room_routed" not in r_turn.json()

            # Call 2 initialize sees the detached room clearly flagged before grace expires
            async with contextlib.AsyncExitStack() as stack2:
                conn2 = await open_sse(stack2)
                init2 = await rpc(conn2, "initialize")
                assert room_id in init2["instructions"]
                assert "detached/paused" in init2["instructions"]

            # After disconnect grace window expires, room auto-ends cleanly -> active_rooms == 0
            await asyncio.sleep(0.45)
            health = (await c.get("/health")).json()
            assert health["active_rooms"] == 0
    finally:
        srv.should_exit = True
        await run
        sock.close()


def test_memory_next_session_handle_is_atomic_without_intervening_insert(tmp_path):
    from concurrent.futures import ThreadPoolExecutor

    m = Memory(tmp_path)
    try:
        # Sequential calls without persisting rows must still be strictly unique
        assert [m.next_session_handle("default") for _ in range(3)] == ["S1", "S2", "S3"]

        # Parallel threads allocating handles must never collide
        with ThreadPoolExecutor(max_workers=8) as pool:
            handles = list(pool.map(lambda _: m.next_session_handle("default"), range(20)))
        assert len(set(handles)) == 20
        assert sorted(int(h[1:]) for h in handles) == list(range(4, 24))

        # Explicit upsert with a higher handle advances the monotonic floor
        m.upsert_session(
            "default",
            job_id="job-jump-30",
            handle="S30",
            agent="agy",
            title="High water mark",
            prompt="Check",
        )
        assert m.next_session_handle("default") == "S31"
    finally:
        m.db.close()


@pytest.mark.asyncio
async def test_parallel_worktree_dispatch_allocates_distinct_handles(tmp_path, monkeypatch):
    from fleet_bridge import jobs as jobs_mod
    from fleet_bridge.adapters import AgentAdapter, AgentInfo

    class _FakeAgyAdapter(AgentAdapter):
        def __init__(self) -> None:
            self.info = AgentInfo(
                name="agy",
                kind="agy",
                available=True,
                description="Fake agy",
            )

        async def run(self, prompt: str, **kwargs) -> str:
            await asyncio.sleep(0.02)
            return "done"

    async def _slow_worktree(repo_dir: str, handle: str, title: str) -> tuple[str, str]:
        # Force event-loop yield between _allocate_handle() and _create_and_start_job()
        await asyncio.sleep(0.05)
        wt_path = str(tmp_path / "repo" / ".worktrees" / handle.lower())
        branch = f"pax/{handle.lower()}-task"
        return wt_path, branch

    monkeypatch.setattr(jobs_mod, "create_git_worktree", _slow_worktree)

    m = Memory(tmp_path / "mem")
    updates: list[dict] = []

    async def _on_update(msg: dict) -> None:
        updates.append(msg)

    try:
        jm = jobs_mod.JobManager(
            {"agy": _FakeAgyAdapter()},
            _on_update,
            memory=m,
            namespace="default",
        )
        repo_dir = str(tmp_path / "repo")
        records = await asyncio.gather(
            jm.dispatch_async("agy", "Task 1", workdir=repo_dir, worktree=True, title="Task 1"),
            jm.dispatch_async("agy", "Task 2", workdir=repo_dir, worktree=True, title="Task 2"),
            jm.dispatch_async("agy", "Task 3", workdir=repo_dir, worktree=True, title="Task 3"),
            jm.dispatch_async("agy", "Task 4", workdir=repo_dir, worktree=True, title="Task 4"),
        )
        handles = [r.handle for r in records]
        assert len(set(handles)) == 4
        assert sorted(handles) == ["S1", "S2", "S3", "S4"]
        assert len({r.branch for r in records}) == 4

        # Wait for background jobs to finish and verify all 4 persisted without overwriting
        await asyncio.gather(*(r._task for r in records if r._task is not None))
        persisted = m.list_sessions("default", limit=20)
        assert sorted(s["handle"] for s in persisted) == ["S1", "S2", "S3", "S4"]
    finally:
        m.db.close()
