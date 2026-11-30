import hashlib
import json
import time
import pytest
import httpx
from fleet_bridge.config import BridgeConfig
from fleet_bridge.memory import Memory
from fleet_bridge.server import create_app


def test_persistence_redaction_forget_and_expiry(tmp_path):
    m = Memory(tmp_path)
    assert m.put('a','one','fact','private') is None
    m.enable('a',True)
    ident = m.put('a','one','fact','orange Bearer secret-test')
    m.db.close()
    m = Memory(tmp_path)
    assert m.briefing('a') == 'orange [redacted]'
    assert not m.briefing('b') and not m.rows('b',identifier=ident)
    epoch = m.settings('a')[1]
    m.forget('a',identifier=ident)
    assert m.settings('a')[1] > epoch and not m.rows('a')
    m.put('a','two','fact','expired')
    m.db.execute('update records set expires=?',(time.time()-1,))
    assert not m.rows('a')
    m.sweep()
    assert not m.db.execute('select * from records').fetchall()
    m.db.close()

@pytest.mark.asyncio
async def test_http_identity_and_export(tmp_path,monkeypatch):
    monkeypatch.setenv('FLEET_DATA_DIR',str(tmp_path))
    monkeypatch.delenv('FLEET_DEV_SINGLE_USER_ID',raising=False)
    monkeypatch.setenv('FLEET_USER_TOKEN_HASHES', json.dumps({u:hashlib.sha256(u.encode()).hexdigest() for u in ['a','b']}))
    app = create_app(BridgeConfig())
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app),base_url='http://test') as c:
        for method,url in [('GET','/mcp_server/sse'),('POST','/mcp_server/messages?session_id=x'),('GET','/api/v1/memory')]:
            assert (await c.request(method,url)).status_code==401
        hdr = {'Authorization':'Bearer a'}
        assert (await c.patch('/api/v1/memory/settings',headers=hdr,json={'memory_enabled':True,'user_id':'b'})).status_code==200
        app.state.memory.put('a','one','fact','isolated')
        assert 'isolated' in (await c.get('/api/v1/memory/export',headers=hdr)).text
        assert 'isolated' not in (await c.get('/api/v1/memory/export?user_id=a',headers={'Authorization':'Bearer b'})).text
        assert (await c.delete('/api/v1/memory',headers=hdr)).status_code==200
        assert not app.state.memory.rows('a')
    app.state.memory.db.close()
