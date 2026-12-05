from __future__ import annotations

import base64
import json
from pathlib import Path
from typing import Any

import pytest

from fleet_bridge.config import BridgeConfig
from fleet_bridge.server import _handle_rpc_request, create_app
from fleet_bridge.skills import SkillRegistry


def _make_cfg(tmp_path: Path) -> BridgeConfig:
    return BridgeConfig(
        host="127.0.0.1",
        port=8765,
        bearer_token="",
        workdir=str(tmp_path),
        data_dir=tmp_path / "data",
        enable_agy=False,
        enable_doer=False,
    )


@pytest.mark.asyncio
async def test_piton_mcp_tools_end_to_end_with_image_blocks_and_skill(tmp_path: Path) -> None:
    app = create_app(_make_cfg(tmp_path))
    hub = app.state.browser_hub
    jobs, origins, _ = app.state.get_manager("sess-piton", False)

    async def rpc(req_id: int, method: str, params: dict[str, Any]) -> dict[str, Any]:
        return await _handle_rpc_request(
            req_id,
            method,
            params,
            jobs,
            app.state.skills,
            app.state.mcp_proxy,
            "sess-piton",
            app.state.memory,
            "default",
            False,
            origins,
            browser_hub=hub,
        )

    # 1. tools/list advertises all 6 piton_* tools
    listed = await rpc(1, "tools/list", {})
    names = {t["name"] for t in listed["result"]["tools"]}
    assert {
        "piton_inspect",
        "piton_create_part",
        "piton_preview",
        "piton_commit",
        "piton_cancel",
        "piton_camera",
    }.issubset(names)

    # 2. piton-cad skill is registered and loadable from bundled bridge/skills
    skills_reg = SkillRegistry([("voice", Path(__file__).resolve().parents[1] / "skills")])
    loaded_skill = skills_reg.load("piton-cad")
    assert loaded_skill["found"] is True
    assert "piton_preview" in loaded_skill["instructions"]
    assert "active_manual_draft" in loaded_skill["instructions"]

    # 3. Mock extension bridge responses (zero CDP commands!)
    jpeg_bytes = b"\xff\xd8\xff\xe0" + b"\x11" * 48 + b"\xff\xd9"
    b64_jpeg = base64.b64encode(jpeg_bytes).decode("ascii")
    dispatched: list[tuple[str, dict[str, Any]]] = []
    tab_found = True
    manual_draft_blocked = False

    async def fake_send(method: str, params: dict[str, Any] | None = None, **_kwargs: Any) -> Any:
        p = params or {}
        dispatched.append((method, p))
        if method == "piton.resolveTab":
            if not tab_found:
                return {
                    "found": False,
                    "code": "no_piton_tab",
                    "defaultUrl": "https://silas-workstation.taild7c550.ts.net:8445/projects",
                    "chromeFocused": False,
                    "message": "No open Piton tab found and Chrome is not focused.",
                }
            return {
                "found": True,
                "tabId": 77,
                "url": "https://silas-workstation.taild7c550.ts.net:8445/projects",
                "title": "Piton",
                "opened": False,
                "bridgeVersion": "piton-browser-bridge/v1",
            }
        if method == "page.call":
            path = p["path"]
            args = p.get("args") or []
            if path == "pitonBridge.createPart":
                return {
                    "tabId": 77,
                    "path": path,
                    "value": {
                        "ok": True,
                        "version": "piton-browser-bridge/v1",
                        "data": {"projectId": "proj-1", "partId": "part-1", "name": args[0], "url": "/projects/proj-1/documents/part-1"},
                    },
                }
            if path == "pitonBridge.preview":
                if manual_draft_blocked:
                    return {
                        "tabId": 77,
                        "path": path,
                        "value": {
                            "ok": False,
                            "version": "piton-browser-bridge/v1",
                            "code": "active_manual_draft",
                            "error": "Active unsaved manual draft in progress",
                        },
                    }
                return {
                    "tabId": 77,
                    "path": path,
                    "value": {
                        "ok": True,
                        "version": "piton-browser-bridge/v1",
                        "data": {
                            "proposalKey": "prop-plate-1",
                            "candidateId": "rev-abc",
                            "bounds": {"min": [0, 0, 0], "max": [80, 40, 6]},
                            "volumeMm3": 18964.4,
                            "triangleCount": 240,
                            "featureIds": ["sketchProfile1", "extrude1", "hole1", "hole2"],
                            "safety": {"reviewState": "needs_human_review", "fabricationRelease": False, "machineActuation": False},
                        },
                    },
                }
            if path == "pitonBridge.captureViewport":
                return {
                    "tabId": 77,
                    "path": path,
                    "value": {
                        "ok": True,
                        "version": "piton-browser-bridge/v1",
                        "data": {
                            "mode": "3d",
                            "captured": True,
                            "mimeType": "image/jpeg",
                            "width": 640,
                            "height": 480,
                            "dataUrl": f"data:image/jpeg;base64,{b64_jpeg}",
                        },
                    },
                }
            if path == "pitonBridge.commit":
                return {
                    "tabId": 77,
                    "path": path,
                    "value": {
                        "ok": True,
                        "version": "piton-browser-bridge/v1",
                        "data": {
                            "revisionId": "ptr-1",
                            "contentRevisionId": "rev-abc",
                            "parentRevisionId": None,
                            "safety": {"reviewState": "needs_human_review", "fabricationRelease": False, "machineActuation": False},
                        },
                    },
                }
            if path == "pitonBridge.inspect":
                return {
                    "tabId": 77,
                    "path": path,
                    "value": {
                        "ok": True,
                        "version": "piton-browser-bridge/v1",
                        "data": {"route": "document", "part": {"id": "part-1", "revisionCount": 1}},
                    },
                }
            if path == "pitonBridge.cancel":
                return {
                    "tabId": 77,
                    "path": path,
                    "value": {"ok": True, "version": "piton-browser-bridge/v1", "data": {"cancelled": True}},
                }
        raise AssertionError(f"Unexpected browser command: {method} {p}")

    hub.send_command = fake_send  # type: ignore[method-assign]

    # 4. piton_create_part with JSON-string action stages preview, saves JPEG to disk, emits MCP image block
    create_resp = await rpc(
        2,
        "tools/call",
        {
            "name": "piton_create_part",
            "arguments": {
                "name": "Mounting Plate",
                "project_name": "Pax Test",
                "action": json.dumps({"type": "plate", "width": 80, "height": 40, "thickness": 6}),
            },
        },
    )
    assert create_resp["result"]["isError"] is False
    content = create_resp["result"]["content"]
    assert len(content) == 2
    assert content[0]["type"] == "text"
    assert content[1] == {"type": "image", "mimeType": "image/jpeg", "data": b64_jpeg}
    create_data = json.loads(content[0]["text"])
    assert create_data["ok"] is True
    assert create_data["created"]["name"] == "Mounting Plate"
    assert create_data["preview"]["data"]["proposalKey"] == "prop-plate-1"
    assert "dataUrl" not in create_data["screenshot"]
    assert b64_jpeg not in content[0]["text"]
    saved_shot = Path(create_data["screenshot"]["saved_path"])
    assert saved_shot.is_file()
    assert saved_shot.read_bytes() == jpeg_bytes

    # 5. piton_commit commits by proposal_key
    commit_resp = await rpc(3, "tools/call", {"name": "piton_commit", "arguments": {"proposal_key": "prop-plate-1"}})
    assert commit_resp["result"]["isError"] is False
    commit_data = json.loads(commit_resp["result"]["content"][0]["text"])
    assert commit_data["data"]["revisionId"] == "ptr-1"
    assert commit_data["data"]["safety"]["fabricationRelease"] is False

    # 6. piton_camera moves camera and attaches MCP image block
    cam_resp = await rpc(4, "tools/call", {"name": "piton_camera", "arguments": {"preset": "front"}})
    assert cam_resp["result"]["isError"] is False
    assert cam_resp["result"]["content"][1]["type"] == "image"

    # 7. piton_inspect and piton_cancel work cleanly
    insp_resp = await rpc(5, "tools/call", {"name": "piton_inspect", "arguments": {}})
    assert insp_resp["result"]["isError"] is False
    cancel_resp = await rpc(6, "tools/call", {"name": "piton_cancel", "arguments": {}})
    assert cancel_resp["result"]["isError"] is False

    # 8. active_manual_draft surfaces as error with exact code
    manual_draft_blocked = True
    blocked_resp = await rpc(
        7,
        "tools/call",
        {"name": "piton_preview", "arguments": {"action": {"type": "deleteFeature", "featureId": "hole2"}}},
    )
    assert blocked_resp["result"]["isError"] is True
    blocked_data = json.loads(blocked_resp["result"]["content"][0]["text"])
    assert blocked_data["code"] == "active_manual_draft"

    # 9. no_piton_tab when Chrome is unfocused returns clean structured error
    tab_found = False
    no_tab_resp = await rpc(8, "tools/call", {"name": "piton_inspect", "arguments": {}})
    assert no_tab_resp["result"]["isError"] is True
    no_tab_data = json.loads(no_tab_resp["result"]["content"][0]["text"])
    assert no_tab_data["code"] == "no_piton_tab"
    assert no_tab_data["chromeFocused"] is False

    # 10. Zero CDP commands were ever issued!
    assert all(not m.startswith("cdp.") and m != "page.eval" for m, _ in dispatched)
