"""Exercise real HTTP event streams and JSON-RPC requests for bridge-scoped always-on context."""
import asyncio
import contextlib
import datetime as real_datetime
import json
import logging
import socket

import httpx
import pytest
import uvicorn

from fleet_bridge import adapters, server
from fleet_bridge.config import BridgeConfig


@pytest.mark.asyncio
async def test_always_on_voice_turns_and_restart_continuity(tmp_path, monkeypatch):
    """Verify immediate out-of-the-box context (no PATCH required), spoken turn sync,
    bridge restart continuity, incognito isolation, and forget + epoch rotation."""
    monkeypatch.setenv("FLEET_DATA_DIR", str(tmp_path / "data"))
    for var in ("FLEET_USER_TOKEN_HASHES", "FLEET_BEARER_USER_ID", "FLEET_DEV_SINGLE_USER_ID"):
        monkeypatch.delenv(var, raising=False)
    monkeypatch.setattr(server, "AUDIT_LOG_PATH", tmp_path / "events.jsonl")
    monkeypatch.setattr(server, "_load_fleet_instructions", lambda: "Test context")

    stub = tmp_path / "hermes"
    stub.write_text(
        "#!/usr/bin/env python3\n"
        "import json, sys, time\n"
        "prompt = sys.stdin.read()\n"
        'with open(sys.argv[0] + ".trace", "a", encoding="utf-8") as fh:\n'
        '    fh.write(json.dumps({"argv": sys.argv[1:], "prompt": prompt}) + "\\n")\n'
        "time.sleep(0.1)\n"
        'print(json.dumps({"type": "result", "text": "synthetic task finished"}))\n'
    )
    stub.chmod(0o700)
    trace_file = tmp_path / "hermes.trace"
    token = "single-bridge-token"
    job_id = None

    for restart in (False, True):
        app = server.create_app(
            BridgeConfig(host="127.0.0.1", bearer_token=token, hermes_bin=str(stub), enable_agy=False)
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
                base_url=f"http://127.0.0.1:{port}", timeout=5
            ) as c, contextlib.AsyncExitStack() as stack:

                async def stream(private=False):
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

                async def rpc(conn, method, params=None):
                    h, url, lines = conn
                    r = await c.post(
                        url, headers=h, json={"id": 1, "method": method, "params": params or {}}
                    )
                    assert r.status_code == 202
                    while True:
                        line = await anext(lines)
                        if line.startswith("data: "):
                            payload = json.loads(line[6:])
                            if payload.get("id") == 1:
                                return payload["result"]

                async def wait_update(conn):
                    _, _, lines = conn
                    while True:
                        line = await anext(lines)
                        if line.startswith("data: "):
                            payload = json.loads(line[6:])
                            if payload.get("method") == "notifications/fleet_update":
                                return payload["params"]

                async def tool(conn, name, **args):
                    result = await rpc(conn, "tools/call", {"name": name, "arguments": args})
                    return json.loads(result["content"][0]["text"])

                main_conn = await stream()
                if not restart:
                    # Immediately enabled without calling PATCH /api/v1/memory/settings
                    tools_res = await rpc(main_conn, "tools/list")
                    tool_names = {t["name"] for t in tools_res["tools"]}
                    assert {"remember_fact", "recall_memory", "forget_memory"} <= tool_names

                    # Sync spoken turns via POST /api/v1/context/turns
                    r_turns = await c.post(
                        "/api/v1/context/turns",
                        headers=main_conn[0],
                        json={
                            "session_id": "voice-sess-1",
                            "turns": [
                                {
                                    "id": "turn-1",
                                    "role": "user",
                                    "text": "Remember we are shipping voicerr v2 Bearer token-fixture",
                                    "ts": 1764548400.0,
                                },
                                {
                                    "id": "turn-2",
                                    "role": "assistant",
                                    "text": "Got it, tracking voicerr v2 release.",
                                    "ts": 1764548403.0,
                                },
                            ],
                        },
                    )
                    assert r_turns.status_code == 200 and r_turns.json()["stored"] == 2

                    await tool(main_conn, "remember_fact", content="canary violet fact")
                    job_id = (
                        await tool(main_conn, "dispatch_task", agent="hermes", prompt="first dispatch")
                    )["job_id"]
                    update = await wait_update(main_conn)
                    assert update["agent"] == "hermes"
                else:
                    # After bridge restart, initialize immediately carries prior facts & spoken turns
                    init = await rpc(main_conn, "initialize")
                    assert not init["privateSession"]
                    assert "canary violet fact" in init["instructions"]
                    assert "shipping voicerr v2" in init["instructions"]
                    assert "token-fixture" not in init["instructions"]
                    assert (await tool(main_conn, "check_status", job_id=job_id))["found"]

                    # First post-restart dispatch carries full briefing to Hermes
                    await tool(main_conn, "dispatch_task", agent="hermes", prompt="post restart task")
                    await wait_update(main_conn)

                    # Incognito stream gets no prior context and hides memory tools
                    private_conn = await stream(private=True)
                    priv_init = await rpc(private_conn, "initialize")
                    assert priv_init["privateSession"]
                    assert "canary violet fact" not in priv_init["instructions"]
                    assert "shipping voicerr v2" not in priv_init["instructions"]
                    assert "remember_fact" not in str(await rpc(private_conn, "tools/list"))

                    # Forget clears stored memory
                    assert (await c.delete("/api/v1/memory", headers=main_conn[0])).status_code == 200
                    post_forget_init = await rpc(main_conn, "initialize")
                    assert "canary violet fact" not in post_forget_init["instructions"]
                    assert "shipping voicerr v2" not in post_forget_init["instructions"]
        finally:
            srv.should_exit = True
            await run
            sock.close()

    traces = [json.loads(line) for line in trace_file.read_text().splitlines() if line.strip()]
    first_trace = next(t for t in traces if "first dispatch" in t["prompt"])
    restart_trace = next(t for t in traces if "post restart task" in t["prompt"])
    assert "shipping voicerr v2" in first_trace["prompt"]
    assert "shipping voicerr v2" in restart_trace["prompt"]
    assert "token-fixture" not in (tmp_path / "events.jsonl").read_text()


@pytest.mark.asyncio
async def test_rollover_overflow_delta_incognito_and_epoch_rotation(tmp_path, monkeypatch, caplog):
    """Verify deterministic voice-router-e0-YYYY-MM-DD session key, warm same-day delta injection,
    busy-overflow context carryover, midnight rollover, incognito one-shot Hermes,
    epoch rotation on forget, and secret redaction."""
    monkeypatch.setenv("FLEET_DATA_DIR", str(tmp_path / "data"))
    for var in ("FLEET_USER_TOKEN_HASHES", "FLEET_BEARER_USER_ID", "FLEET_DEV_SINGLE_USER_ID"):
        monkeypatch.delenv(var, raising=False)
    monkeypatch.setattr(server, "AUDIT_LOG_PATH", tmp_path / "events.jsonl")
    monkeypatch.setattr(server, "_load_fleet_instructions", lambda: "Test context")

    current_day = [real_datetime.date(2026, 11, 30)]

    class FakeDate(real_datetime.date):
        @classmethod
        def today(cls):
            return current_day[0]

    class FakeDatetimeModule:
        date = FakeDate

    monkeypatch.setattr(adapters, "datetime", FakeDatetimeModule)

    stub = tmp_path / "hermes"
    stub.write_text(
        "#!/usr/bin/env python3\n"
        "import json, sys, time\n"
        "prompt = sys.stdin.read()\n"
        'with open(sys.argv[0] + ".trace", "a", encoding="utf-8") as fh:\n'
        '    fh.write(json.dumps({"argv": sys.argv[1:], "prompt": prompt}) + "\\n")\n'
        'if "HOLD_LOCK" in prompt:\n'
        "    time.sleep(0.45)\n"
        'print(json.dumps({"type": "result", "text": "done with sk-secret1234567890"}))\n'
    )
    stub.chmod(0o700)
    trace_file = tmp_path / "hermes.trace"
    token = "bridge-test-token"

    caplog.set_level(logging.INFO)
    app = server.create_app(
        BridgeConfig(host="127.0.0.1", bearer_token=token, hermes_bin=str(stub), enable_agy=False)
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
            base_url=f"http://127.0.0.1:{port}", timeout=10
        ) as c, contextlib.AsyncExitStack() as stack:

            async def stream(private=False):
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

            async def rpc(conn, method, params=None):
                h, url, lines = conn
                r = await c.post(
                    url, headers=h, json={"id": 1, "method": method, "params": params or {}}
                )
                assert r.status_code == 202
                while True:
                    line = await anext(lines)
                    if line.startswith("data: "):
                        payload = json.loads(line[6:])
                        if payload.get("id") == 1:
                            return payload["result"]

            async def wait_update(conn):
                _, _, lines = conn
                while True:
                    line = await anext(lines)
                    if line.startswith("data: "):
                        payload = json.loads(line[6:])
                        if payload.get("method") == "notifications/fleet_update":
                            return payload["params"]

            async def tool(conn, name, **args):
                res = await rpc(conn, "tools/call", {"name": name, "arguments": args})
                return json.loads(res["content"][0]["text"])

            main_conn = await stream()
            await tool(main_conn, "remember_fact", content="favorite tea is oolong")

            # 1. First turn of day + busy-overflow to hermes_worker
            d1 = await tool(
                main_conn,
                "dispatch_task",
                agent="hermes",
                prompt="HOLD_LOCK task one Bearer supersecret99",
            )
            assert d1["agent"] == "hermes"
            await asyncio.sleep(0.05)

            d2 = await tool(
                main_conn,
                "dispatch_task",
                agent="hermes",
                prompt="parallel overflow task",
            )
            assert d2["agent"] == "hermes_worker"

            u1 = await wait_update(main_conn)
            u2 = await wait_update(main_conn)
            assert {u1["agent"], u2["agent"]} == {"hermes", "hermes_worker"}

            # 2. Warm same-day follow-up: post a new spoken turn and dispatch again
            await asyncio.sleep(0.02)
            assert (
                await c.post(
                    "/api/v1/context/turns",
                    headers=main_conn[0],
                    json={
                        "session_id": "s-warm",
                        "turns": [{"role": "user", "text": "fresh spoken follow up"}],
                    },
                )
            ).status_code == 200
            d_warm = await tool(main_conn, "dispatch_task", agent="hermes", prompt="warm same day task")
            assert d_warm["agent"] == "hermes"
            await wait_update(main_conn)

            # 3. Midnight rollover changes Hermes session key while carrying full context
            current_day[0] = real_datetime.date(2026, 12, 1)
            d_next = await tool(main_conn, "dispatch_task", agent="hermes", prompt="after midnight task")
            assert d_next["agent"] == "hermes"
            await wait_update(main_conn)

            # 4. Incognito session writes zero rows and uses one-shot Hermes (--source tool)
            rows_before = len(app.state.memory.rows("default"))
            incog = await stream(private=True)
            d_priv = await tool(incog, "dispatch_task", agent="hermes", prompt="incognito secret query")
            assert d_priv["agent"] == "hermes"
            await wait_update(incog)
            assert len(app.state.memory.rows("default")) == rows_before

            # 5. Forget-all increments epoch (voice-router-e1-...)
            assert (await c.delete("/api/v1/memory", headers=main_conn[0])).status_code == 200
            d_post_forget = await tool(main_conn, "dispatch_task", agent="hermes", prompt="post forget task")
            assert d_post_forget["agent"] == "hermes"
            await wait_update(main_conn)
    finally:
        srv.should_exit = True
        await run
        sock.close()

    traces = [json.loads(line) for line in trace_file.read_text().splitlines() if line.strip()]
    by_tag = lambda tag: next(t for t in traces if tag in t["prompt"])

    def continue_key(trace):
        argv = trace["argv"]
        return argv[argv.index("--continue") + 1] if "--continue" in argv else None

    day1_key = continue_key(by_tag("HOLD_LOCK task one"))
    overflow_trace = by_tag("parallel overflow task")
    warm_trace = by_tag("warm same day task")
    day2_key = continue_key(by_tag("after midnight task"))
    incog_trace = by_tag("incognito secret query")
    post_forget_key = continue_key(by_tag("post forget task"))

    # Deterministic epoch-based session key (no user-ID SHA-256 suffix)
    assert day1_key == "voice-router-e0-2026-11-30"
    assert day2_key == "voice-router-e0-2026-12-01"
    assert post_forget_key == "voice-router-e1-2026-12-01"

    # Busy-overflow ran one-shot with full memory context
    assert "--source" in overflow_trace["argv"] and "--continue" not in overflow_trace["argv"]
    assert "favorite tea is oolong" in overflow_trace["prompt"]

    # Warm same-day session received new spoken delta without duplicating old facts
    assert continue_key(warm_trace) == "voice-router-e0-2026-11-30"
    assert "fresh spoken follow up" in warm_trace["prompt"]
    assert "favorite tea is oolong" not in warm_trace["prompt"]

    # Midnight rollover carried forward full context
    assert "favorite tea is oolong" in by_tag("after midnight task")["prompt"]
    assert "fresh spoken follow up" in by_tag("after midnight task")["prompt"]

    # Incognito ran one-shot with no --continue and no memory briefing
    assert "--source" in incog_trace["argv"] and "--continue" not in incog_trace["argv"]
    assert "favorite tea is oolong" not in incog_trace["prompt"]

    # Post-forget prompt has no old memory
    assert "favorite tea is oolong" not in by_tag("post forget task")["prompt"]

    # Secrets redacted from logs and audit file
    assert "supersecret99" not in (tmp_path / "events.jsonl").read_text()
    assert "sk-secret1234567890" not in (tmp_path / "events.jsonl").read_text()
    assert "supersecret99" not in caplog.text
    assert "sk-secret1234567890" not in caplog.text
