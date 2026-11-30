"""Exercise real HTTP event streams and JSON-RPC requests with synthetic principals."""
import asyncio
import contextlib
import hashlib
import json
import socket

import httpx
import pytest
import uvicorn

from fleet_bridge import server
from fleet_bridge.config import BridgeConfig


@pytest.mark.asyncio
async def test_scoped_streams_and_restart(tmp_path, monkeypatch):
    monkeypatch.setenv('FLEET_DATA_DIR',str(tmp_path/'data'))
    monkeypatch.setenv('FLEET_USER_TOKEN_HASHES',json.dumps({u:hashlib.sha256(u.encode()).hexdigest() for u in ('alpha','beta')}))
    monkeypatch.setattr(server,'AUDIT_LOG_PATH',tmp_path/'events')
    monkeypatch.setattr(server,'_load_fleet_instructions',lambda:'Test context')
    # Deterministic stand-in for the Hermes executable; the adapter, lock and job manager are real.
    stub=tmp_path/'hermes'
    stub.write_text('#!/bin/sh\ncat >/dev/null\nsleep 0.2\nprintf \'{"type":"result","result":"synthetic task finished"}\\n\'\n')
    stub.chmod(0o700)
    for restart in (False,True):
        app=server.create_app(BridgeConfig(hermes_bin=str(stub),enable_agy=False))
        sock=socket.socket(); sock.bind(('127.0.0.1',0)); port=sock.getsockname()[1]
        srv=uvicorn.Server(uvicorn.Config(app,log_level='error',timeout_graceful_shutdown=1))
        run=asyncio.create_task(srv.serve(sockets=[sock]))
        try:
            async with asyncio.timeout(10):
                while not srv.started: await asyncio.sleep(.01)
            async with httpx.AsyncClient(base_url=f'http://127.0.0.1:{port}',timeout=5) as c, contextlib.AsyncExitStack() as stack:
                async def stream(user,private=False):
                    headers={'Authorization':'Bearer '+user,'X-Fleet-Incognito':str(int(private))}
                    resp=await stack.enter_async_context(c.stream('GET','/mcp_server/sse',headers=headers)); resp.raise_for_status()
                    lines=resp.aiter_lines(); assert await anext(lines)=='event: endpoint'
                    url=(await anext(lines)).removeprefix('data: ')
                    return headers,url,lines
                async def rpc(conn,method,params=None):
                    h,url,lines=conn
                    r=await c.post(url,headers=h,json={'id':1,'method':method,'params':params or {}}); assert r.status_code==202
                    while True:
                        line=await anext(lines)
                        if line.startswith('data: '):
                            payload=json.loads(line[6:]); assert payload.get('id')==1, 'unexpected push on another stream'; return payload['result']
                async def tool(conn,name,**args):
                    result=await rpc(conn,'tools/call',{'name':name,'arguments':args})
                    return json.loads(result['content'][0]['text'])
                a,b=await stream('alpha'),await stream('beta')
                assert (await c.post(a[1],headers=b[0],json={'method':'initialize','id':1})).status_code==404
                if not restart:
                    for h,*_ in (a,b):
                        assert (await c.patch('/api/v1/memory/settings',headers=h,json={'memory_enabled':True})).status_code==200
                    await tool(a,'remember_fact',content='canary violet Bearer token-fixture',user_id='beta')
                    job=(await tool(a,'dispatch_task',agent='hermes',prompt='finish'))['job_id']
                    line=''
                    while not line.startswith('data: '): line=await anext(a[2])
                    assert json.loads(line[6:])['method']=='notifications/fleet_update'
                assert 'canary violet' in (await rpc(a,'initialize'))['instructions']
                assert 'canary violet' not in (await rpc(b,'initialize'))['instructions']
                assert not (await tool(b,'check_status',job_id=job))['found']
                assert not (await tool(b,'cancel_task',job_id=job))['cancelled']
                assert (await tool(a,'check_status',job_id=job))['found']
                private=await stream('alpha',True)
                init=await rpc(private,'initialize'); assert init['privateSession'] and 'canary violet' not in init['instructions']
                assert 'remember_fact' not in str(await rpc(private,'tools/list'))
                if restart:
                    assert (await c.delete('/api/v1/memory',headers=a[0])).status_code==200
                    assert 'canary violet' not in (await rpc(a,'initialize'))['instructions']
        finally:
            srv.should_exit=True
            await run
            sock.close()
    assert 'token-fixture' not in (tmp_path/'events').read_text()


@pytest.mark.asyncio
async def test_rollover_overflow_per_user_locks_and_incognito_oneshot(tmp_path, monkeypatch, caplog):
    """Verify midnight rollover, busy-overflow context carryover, per-user lock independence,
    incognito one-shot Hermes invocation, epoch rotation on forget, and log redaction."""
    import datetime as real_datetime
    import logging
    from fleet_bridge import adapters

    monkeypatch.setenv('FLEET_DATA_DIR', str(tmp_path / 'data'))
    monkeypatch.setenv(
        'FLEET_USER_TOKEN_HASHES',
        json.dumps({u: hashlib.sha256(u.encode()).hexdigest() for u in ('alice', 'bob')}),
    )
    monkeypatch.setattr(server, 'AUDIT_LOG_PATH', tmp_path / 'events.jsonl')
    monkeypatch.setattr(server, '_load_fleet_instructions', lambda: 'Test context')

    # Controllable date for midnight rollover test
    current_day = [real_datetime.date(2026, 11, 30)]

    class FakeDate(real_datetime.date):
        @classmethod
        def today(cls):
            return current_day[0]

    class FakeDatetimeModule:
        date = FakeDate

    monkeypatch.setattr(adapters, 'datetime', FakeDatetimeModule)

    # Stub hermes that logs argv + stdin to a JSONL trace file and sleeps briefly when asked
    trace_file = tmp_path / 'hermes_trace.jsonl'
    stub = tmp_path / 'hermes'
    stub.write_text(
        '#!/usr/bin/env python3\n'
        'import json, sys, time\n'
        'prompt = sys.stdin.read()\n'
        'with open(sys.argv[0] + ".trace", "a", encoding="utf-8") as fh:\n'
        '    fh.write(json.dumps({"argv": sys.argv[1:], "prompt": prompt}) + "\\n")\n'
        'if "HOLD_LOCK" in prompt:\n'
        '    time.sleep(0.5)\n'
        'print(json.dumps({"type": "result", "result": "done with sk-secret1234567890"}))\n'
    )
    stub.chmod(0o700)
    trace_file = tmp_path / 'hermes.trace'

    caplog.set_level(logging.INFO)
    app = server.create_app(BridgeConfig(hermes_bin=str(stub), enable_agy=False))
    sock = socket.socket()
    sock.bind(('127.0.0.1', 0))
    port = sock.getsockname()[1]
    srv = uvicorn.Server(uvicorn.Config(app, log_level='error', timeout_graceful_shutdown=1))
    run = asyncio.create_task(srv.serve(sockets=[sock]))
    try:
        async with asyncio.timeout(10):
            while not srv.started:
                await asyncio.sleep(0.01)
        async with httpx.AsyncClient(base_url=f'http://127.0.0.1:{port}', timeout=10) as c, contextlib.AsyncExitStack() as stack:
            async def stream(user, private=False):
                headers = {'Authorization': 'Bearer ' + user, 'X-Fleet-Incognito': str(int(private))}
                resp = await stack.enter_async_context(c.stream('GET', '/mcp_server/sse', headers=headers))
                resp.raise_for_status()
                lines = resp.aiter_lines()
                assert await anext(lines) == 'event: endpoint'
                url = (await anext(lines)).removeprefix('data: ')
                return headers, url, lines

            async def rpc(conn, method, params=None):
                h, url, lines = conn
                r = await c.post(url, headers=h, json={'id': 1, 'method': method, 'params': params or {}})
                assert r.status_code == 202
                while True:
                    line = await anext(lines)
                    if line.startswith('data: '):
                        payload = json.loads(line[6:])
                        if payload.get('id') == 1:
                            return payload['result']

            async def wait_update(conn):
                _, _, lines = conn
                while True:
                    line = await anext(lines)
                    if line.startswith('data: '):
                        payload = json.loads(line[6:])
                        if payload.get('method') == 'notifications/fleet_update':
                            return payload['params']

            async def tool(conn, name, **args):
                res = await rpc(conn, 'tools/call', {'name': name, 'arguments': args})
                return json.loads(res['content'][0]['text'])

            alice = await stream('alice')
            bob = await stream('bob')
            for conn in (alice, bob):
                assert (await c.patch('/api/v1/memory/settings', headers=conn[0], json={'memory_enabled': True})).status_code == 200

            await tool(alice, 'remember_fact', content='alice favorite tea is oolong')

            # 1. Per-user lock independence & busy-overflow for same user
            d1 = await tool(alice, 'dispatch_task', agent='hermes', prompt='HOLD_LOCK task one Bearer supersecret99')
            assert d1['agent'] == 'hermes'
            await asyncio.sleep(0.05)  # ensure alice's hermes lock is acquired

            # Bob must NOT be blocked or overflowed by Alice's busy lock
            d_bob = await tool(bob, 'dispatch_task', agent='hermes', prompt='bob independent task')
            assert d_bob['agent'] == 'hermes'

            # Alice's second concurrent task MUST overflow to hermes_worker with Alice's memory context
            d2 = await tool(alice, 'dispatch_task', agent='hermes', prompt='alice parallel overflow task')
            assert d2['agent'] == 'hermes_worker'

            # Collect updates
            u_bob = await wait_update(bob)
            assert u_bob['agent'] == 'hermes'
            u_a1 = await wait_update(alice)
            u_a2 = await wait_update(alice)
            assert {u_a1['agent'], u_a2['agent']} == {'hermes', 'hermes_worker'}

            # 2. Midnight rollover changes Hermes session key while preserving Alice's stored memory context
            current_day[0] = real_datetime.date(2026, 12, 1)
            d_next = await tool(alice, 'dispatch_task', agent='hermes', prompt='after midnight task')
            assert d_next['agent'] == 'hermes'
            await wait_update(alice)

            # 3. Incognito session writes zero rows and uses one-shot Hermes (--source tool, no --continue)
            alice_rows_before = len(app.state.memory.rows('alice'))
            incog = await stream('alice', private=True)
            d_priv = await tool(incog, 'dispatch_task', agent='hermes', prompt='incognito secret query')
            assert d_priv['agent'] == 'hermes'
            await wait_update(incog)
            assert len(app.state.memory.rows('alice')) == alice_rows_before

            # 4. Forget-all increments epoch and rotates Alice's Hermes session key
            assert (await c.delete('/api/v1/memory', headers=alice[0])).status_code == 200
            d_post_forget = await tool(alice, 'dispatch_task', agent='hermes', prompt='post forget task')
            assert d_post_forget['agent'] == 'hermes'
            await wait_update(alice)

    finally:
        srv.should_exit = True
        await run
        sock.close()

    traces = [json.loads(line) for line in trace_file.read_text().splitlines() if line.strip()]
    by_tag = lambda tag: next(t for t in traces if tag in t['prompt'])

    def continue_key(trace):
        argv = trace['argv']
        return argv[argv.index('--continue') + 1] if '--continue' in argv else None

    alice_day1 = continue_key(by_tag('HOLD_LOCK task one'))
    bob_day1 = continue_key(by_tag('bob independent task'))
    alice_overflow = by_tag('alice parallel overflow task')
    alice_day2 = continue_key(by_tag('after midnight task'))
    incog_trace = by_tag('incognito secret query')
    alice_post_forget = continue_key(by_tag('post forget task'))

    # Distinct per-user session keys
    assert alice_day1 and bob_day1 and alice_day1 != bob_day1
    assert alice_day1.endswith('2026-11-30')

    # Busy-overflow ran one-shot with Alice's memory context
    assert '--source' in alice_overflow['argv'] and '--continue' not in alice_overflow['argv']
    assert 'alice favorite tea is oolong' in alice_overflow['prompt']

    # Midnight rollover changed session key and carried forward Alice's memory context
    assert alice_day2 and alice_day2 != alice_day1 and alice_day2.endswith('2026-12-01')
    assert 'alice favorite tea is oolong' in by_tag('after midnight task')['prompt']

    # Incognito ran one-shot with no --continue and no memory briefing
    assert '--source' in incog_trace['argv'] and '--continue' not in incog_trace['argv']
    assert 'alice favorite tea is oolong' not in incog_trace['prompt']

    # Forget rotated epoch in session key and removed old facts
    assert alice_post_forget and alice_post_forget != alice_day2
    assert 'alice favorite tea is oolong' not in by_tag('post forget task')['prompt']

    # Secrets redacted from logs and audit file
    assert 'supersecret99' not in (tmp_path / 'events.jsonl').read_text()
    assert 'sk-secret1234567890' not in (tmp_path / 'events.jsonl').read_text()
    assert 'supersecret99' not in caplog.text
    assert 'sk-secret1234567890' not in caplog.text
