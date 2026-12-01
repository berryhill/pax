from __future__ import annotations

import base64
import json
import threading
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient

from fleet_bridge.config import BridgeConfig
from fleet_bridge.server import _handle_rpc_request, create_app


def _make_cfg(tmp_path: Path, *, bearer_token: str = "test-secret", host: str = "0.0.0.0") -> BridgeConfig:
    return BridgeConfig(
        host=host,
        port=8765,
        bearer_token=bearer_token,
        workdir=str(tmp_path),
        data_dir=tmp_path / "data",
        enable_agy=False,
        enable_doer=False,
    )


def test_browser_ws_and_rest_auth_enforcement(tmp_path: Path) -> None:
    app = create_app(_make_cfg(tmp_path, bearer_token="fleet-secret"))
    with TestClient(app) as client:
        # REST routes fail closed without matching Bearer token
        for method, path in [
            ("GET", "/api/v1/browser/clients"),
            ("GET", "/api/v1/browser/events"),
            ("POST", "/api/v1/browser/command"),
        ]:
            assert client.request(method, path).status_code == 401
            assert (
                client.request(method, path, headers={"Authorization": "Bearer wrong"}).status_code == 401
            )

        # Extension WS rejects bad token with UNAUTHORIZED + close 4001
        with client.websocket_connect("/ws/extension") as ws:
            ws.send_json({"type": "hello", "clientId": "bad-ext", "token": "wrong"})
            err = ws.receive_json()
            assert err["type"] == "error"
            assert err["error"]["code"] == "UNAUTHORIZED"

        # Controller WS rejects bad token
        with client.websocket_connect("/ws/controller") as ws:
            ws.send_json({"type": "hello", "clientId": "bad-ctrl", "token": "wrong"})
            err = ws.receive_json()
            assert err["type"] == "error"
            assert err["error"]["code"] == "UNAUTHORIZED"


def test_browser_extension_rest_and_controller_roundtrip(tmp_path: Path) -> None:
    token = "fleet-secret"
    hdr = {"Authorization": f"Bearer {token}"}
    app = create_app(_make_cfg(tmp_path, bearer_token=token))

    with TestClient(app) as client:
        with client.websocket_connect("/ws/extension") as ext_ws:
            ext_ws.send_json(
                {
                    "type": "hello",
                    "protocolVersion": "1.0",
                    "role": "extension",
                    "clientId": "pax-ext-test1",
                    "token": token,
                    "meta": {"extensionVersion": "0.1.0", "capabilities": ["tabs", "cdp"]},
                }
            )
            ack = ext_ws.receive_json()
            assert ack["type"] == "hello.ack"
            assert ack["clientId"] == "pax-ext-test1"

            # Heartbeat ping/pong
            ext_ws.send_json({"type": "ping", "ts": 12345})
            pong = ext_ws.receive_json()
            assert pong == {"type": "pong", "ts": 12345}

            # Health & clients listing reflect connected browser
            health = client.get("/health").json()
            assert health["connected_browsers"] == 1
            clients_resp = client.get("/api/v1/browser/clients", headers=hdr)
            assert clients_resp.status_code == 200
            clients = clients_resp.json()["clients"]
            assert len(clients) == 1
            assert clients[0]["clientId"] == "pax-ext-test1"

            # Emit an event from extension and confirm REST event log captures it
            ext_ws.send_json({"type": "event", "event": "tabs.updated", "ts": 999, "data": {"tabId": 7}})

            # Execute REST /api/v1/browser/command concurrently while handling the WS frame
            rest_box: dict[str, Any] = {}

            def call_rest() -> None:
                rest_box["resp"] = client.post(
                    "/api/v1/browser/command",
                    headers=hdr,
                    json={"method": "tabs.list", "params": {"active": True}},
                )

            t = threading.Thread(target=call_rest)
            t.start()

            cmd_msg = ext_ws.receive_json()
            assert cmd_msg["type"] == "command"
            assert cmd_msg["method"] == "tabs.list"
            assert cmd_msg["params"] == {"active": True}
            ext_ws.send_json(
                {
                    "type": "response",
                    "id": cmd_msg["id"],
                    "ok": True,
                    "result": [{"id": 7, "title": "Example", "url": "https://example.com"}],
                }
            )
            t.join(timeout=5)
            assert rest_box["resp"].status_code == 200
            assert rest_box["resp"].json()["result"][0]["id"] == 7

            # Controller WS can list clients, run commands, and receive live events
            with client.websocket_connect("/ws/controller") as ctrl_ws:
                ctrl_ws.send_json({"type": "hello", "clientId": "cli-1", "token": token, "subscribeEvents": True})
                ctrl_ack = ctrl_ws.receive_json()
                assert ctrl_ack["type"] == "hello.ack"

                ctrl_ws.send_json({"type": "command", "id": "c-1", "method": "bridge.clients"})
                c_list = ctrl_ws.receive_json()
                assert c_list["ok"] is True
                assert c_list["result"]["clients"][0]["clientId"] == "pax-ext-test1"

                ctrl_ws.send_json(
                    {"type": "command", "id": "c-2", "method": "page.eval", "params": {"expression": "1+1"}}
                )
                ext_cmd = ext_ws.receive_json()
                assert ext_cmd["method"] == "page.eval"
                ext_ws.send_json({"type": "response", "id": ext_cmd["id"], "ok": True, "result": {"value": 2}})
                c_eval = ctrl_ws.receive_json()
                assert c_eval["id"] == "c-2"
                assert c_eval["ok"] is True
                assert c_eval["result"] == {"value": 2}

                ext_ws.send_json({"type": "event", "event": "tabs.created", "data": {"tabId": 8}})
                streamed = ctrl_ws.receive_json()
                assert streamed["type"] == "event"
                assert streamed["event"] == "tabs.created"
                assert streamed["clientId"] == "pax-ext-test1"

            events = client.get("/api/v1/browser/events?limit=10", headers=hdr).json()["events"]
            assert any(e["event"] == "tabs.updated" for e in events)
            assert any(e["event"] == "tabs.created" for e in events)

        # After extension disconnects, health drops back to 0 and commands return 503
        assert client.get("/health").json()["connected_browsers"] == 0
        no_client = client.post("/api/v1/browser/command", headers=hdr, json={"method": "tabs.list"})
        assert no_client.status_code == 503
        assert no_client.json()["error"]["code"] == "NO_CLIENT_CONNECTED"


@pytest.mark.asyncio
async def test_mcp_browser_tools_list_and_execution(tmp_path: Path) -> None:
    app = create_app(_make_cfg(tmp_path, bearer_token=""))
    hub = app.state.browser_hub
    jobs, origins, _ = app.state.get_manager("sess-1", False)

    # 1. tools/list advertises the browser tools
    listed = await _handle_rpc_request(
        1,
        "tools/list",
        {},
        jobs,
        app.state.skills,
        app.state.mcp_proxy,
        "sess-1",
        app.state.memory,
        "default",
        False,
        origins,
        browser_hub=hub,
    )
    tool_names = {t["name"] for t in listed["result"]["tools"]}
    assert {"browser_status", "browser_inspect", "browser_command"}.issubset(tool_names)

    # 2. Without a connected extension, browser_status reports connected=False cleanly
    status_resp = await _handle_rpc_request(
        2,
        "tools/call",
        {"name": "browser_status", "arguments": {}},
        jobs,
        app.state.skills,
        app.state.mcp_proxy,
        "sess-1",
        app.state.memory,
        "default",
        False,
        origins,
        browser_hub=hub,
    )
    assert status_resp["result"]["isError"] is False
    status_data = json.loads(status_resp["result"]["content"][0]["text"])
    assert status_data["connected"] is False

    # 3. Mock send_command to verify browser_inspect & screenshot persistence
    png_bytes = b"\x89PNG\r\n\x1a\n" + b"0" * 64
    b64_png = base64.b64encode(png_bytes).decode("ascii")

    async def fake_send(method: str, params: dict[str, Any] | None = None, **_kwargs: Any) -> Any:
        if method == "page.snapshot":
            return {
                "title": "Demo Page",
                "url": "https://example.com/",
                "viewport": {"width": 1280, "height": 800},
                "elementCount": 1,
                "elements": [{"selector": "#go", "tag": "button", "text": "Go"}],
            }
        if method == "page.content":
            return {"title": "Demo Page", "url": "https://example.com/", "text": "Welcome to Demo"}
        if method == "tabs.screenshot":
            return {
                "tabId": 5,
                "format": "png",
                "fullPage": False,
                "via": "cdp",
                "dataUrl": f"data:image/png;base64,{b64_png}",
            }
        raise AssertionError(f"Unexpected method {method}")

    hub.send_command = fake_send  # type: ignore[method-assign]

    inspect_resp = await _handle_rpc_request(
        3,
        "tools/call",
        {"name": "browser_inspect", "arguments": {"tab_id": 5}},
        jobs,
        app.state.skills,
        app.state.mcp_proxy,
        "sess-1",
        app.state.memory,
        "default",
        False,
        origins,
        browser_hub=hub,
    )
    assert inspect_resp["result"]["isError"] is False
    inspect_data = json.loads(inspect_resp["result"]["content"][0]["text"])
    assert inspect_data["title"] == "Demo Page"
    assert inspect_data["text"] == "Welcome to Demo"
    assert inspect_data["elements"][0]["selector"] == "#go"

    shot_resp = await _handle_rpc_request(
        4,
        "tools/call",
        {"name": "browser_command", "arguments": {"method": "tabs.screenshot", "params": {"tabId": 5}}},
        jobs,
        app.state.skills,
        app.state.mcp_proxy,
        "sess-1",
        app.state.memory,
        "default",
        False,
        origins,
        browser_hub=hub,
    )
    assert shot_resp["result"]["isError"] is False
    shot_data = json.loads(shot_resp["result"]["content"][0]["text"])
    saved = Path(shot_data["result"]["saved_path"])
    assert saved.is_file()
    assert saved.read_bytes() == png_bytes
    assert "dataUrl" not in shot_data["result"]
