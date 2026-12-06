"""Tests for local file/image attachments across Bridge REST, chat stream, and jobs (#157)."""

from __future__ import annotations

import hashlib
import json
import os
import time
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient

from fleet_bridge.adapters import AgentAdapter, AgentInfo
from fleet_bridge.attachments import (
    AttachmentError,
    AttachmentStore,
    format_attachments_prompt_block,
    sanitize_attachment_filename,
)
from fleet_bridge.config import BridgeConfig
from fleet_bridge.server import create_app


class _CapturingAdapter(AgentAdapter):
    def __init__(self, name: str = "hermes") -> None:
        self.info = AgentInfo(name=name, kind=name, description="Capturing test adapter", available=True)
        self.prompts: list[str] = []

    async def run(
        self,
        prompt: str,
        on_progress=None,
        skills=None,
        workdir=None,
        conversation_id=None,
        on_conversation_id=None,
        on_delta=None,
    ) -> str:
        self.prompts.append(prompt)
        return "Inspected attachment."


def _make_app(tmp_path: Path, adapter: _CapturingAdapter) -> Any:
    cfg = BridgeConfig(
        host="127.0.0.1",
        port=8765,
        bearer_token="test-tok",
        allow_legacy_bearer=True,
        data_dir=tmp_path,
        mcp_servers_file=tmp_path / "no-mcp.json",
        discover_local_profiles=False,
    )
    app = create_app(cfg)
    pool_jobs, _, _ = app.state.get_manager("att-test", False)
    pool_jobs.refresh_adapters({adapter.info.name: adapter})
    incog_jobs, _, _ = app.state.get_manager("incog-thread", True)
    incog_jobs.refresh_adapters({adapter.info.name: adapter})
    return app


def test_sanitize_attachment_filename_prevents_traversal_and_infers_ext() -> None:
    assert sanitize_attachment_filename("../../etc/passwd", "text/plain") == "passwd.txt"
    assert sanitize_attachment_filename("C:\\Users\\test\\my screenshot (1).png", "image/png") == "my_screenshot__1_.png"
    assert sanitize_attachment_filename("", "image/png") == "attachment.png"
    assert sanitize_attachment_filename("...", "application/pdf") == "attachment.pdf"
    long_name = "a" * 160 + ".json"
    safe = sanitize_attachment_filename(long_name, "application/json")
    assert len(safe) <= 120
    assert safe.endswith(".json")


def test_attachment_store_lifecycle_checksum_limits_and_pruning(tmp_path: Path) -> None:
    store = AttachmentStore(tmp_path / "attachments", max_bytes=2048, ttl_seconds=60)
    payload = b"hello pax attachment"
    sha = hashlib.sha256(payload).hexdigest()

    rec = store.save(payload, filename="notes.txt", mime_type="text/plain", expected_sha256=sha)
    assert rec.id.startswith("att_")
    assert rec.filename == "notes.txt"
    assert Path(rec.path).read_bytes() == payload
    assert store.resolve(rec.id) == rec

    # Forged / unknown IDs never resolve
    assert store.resolve("../etc/passwd") is None
    assert store.resolve("att_000000000000") is None
    assert store.resolve_refs([{"id": rec.id}, {"id": "att_deadbeef0000"}, "../bad"]) == [rec]

    # Checksum mismatch rejected
    with pytest.raises(AttachmentError) as exc_info:
        store.save(payload, filename="bad.txt", expected_sha256="0" * 64)
    assert exc_info.value.status_code == 400

    # Size limit returns 413
    with pytest.raises(AttachmentError) as exc_size:
        store.save(b"x" * 4096, filename="huge.bin")
    assert exc_size.value.status_code == 413

    # TTL pruning removes expired directories
    meta_path = Path(rec.path).parent / ".meta.json"
    meta = json.loads(meta_path.read_text(encoding="utf-8"))
    meta["created_ts"] = time.time() - 3600
    meta_path.write_text(json.dumps(meta), encoding="utf-8")
    assert store.prune_expired(force=True) == 1
    assert store.resolve(rec.id) is None

    # Prompt formatting includes filename, mime, size, and path
    rec2 = store.save(b"\x89PNG\r\n\x1a\n", filename="shot.png", mime_type="image/png")
    block = format_attachments_prompt_block([rec2])
    assert "shot.png" in block
    assert rec2.path in block


def test_http_attachments_chat_stream_jobs_and_incognito_cleanup(tmp_path: Path) -> None:
    adapter = _CapturingAdapter()
    app = _make_app(tmp_path, adapter)
    headers = {"Authorization": "Bearer test-tok"}

    with TestClient(app) as client:
        # /health advertises attachments capability
        health = client.get("/health").json()
        assert health["attachments_enabled"] is True
        assert health["max_attachment_bytes"] >= 1024

        # Upload a PNG screenshot
        png_bytes = b"\x89PNG\r\n\x1a\nfake-png-body"
        up = client.post(
            "/api/v1/attachments",
            content=png_bytes,
            headers={
                **headers,
                "Content-Type": "image/png",
                "X-Pax-Filename": "bug screenshot.png",
            },
        )
        assert up.status_code == 201
        att = up.json()
        assert att["id"].startswith("att_")
        assert att["filename"] == "bug_screenshot.png"
        assert att["ephemeral"] is False
        assert Path(att["path"]).is_file()

        # Metadata + raw download
        meta_resp = client.get(f"/api/v1/attachments/{att['id']}", headers=headers)
        assert meta_resp.status_code == 200
        assert meta_resp.json()["sha256"] == hashlib.sha256(png_bytes).hexdigest()

        dl_resp = client.get(f"/api/v1/attachments/{att['id']}?download=1", headers=headers)
        assert dl_resp.status_code == 200
        assert dl_resp.content == png_bytes

        # /api/v1/chat/stream accepts attachments even with empty message and injects exact local path
        stream_resp = client.post(
            "/api/v1/chat/stream",
            headers=headers,
            json={"message": "", "attachments": [{"id": att["id"]}]},
        )
        assert stream_resp.status_code == 200
        assert len(adapter.prompts) == 1
        assert att["path"] in adapter.prompts[0]
        assert "bug_screenshot.png" in adapter.prompts[0]
        # Non-ephemeral attachment stays on disk
        assert Path(att["path"]).is_file()

        # Incognito upload is ephemeral and auto-deleted after /api/v1/chat/stream finishes
        incog_up = client.post(
            "/api/v1/attachments",
            content=b"secret log line",
            headers={
                **headers,
                "Content-Type": "text/plain",
                "X-Pax-Filename": "secret.log",
                "X-Fleet-Incognito": "1",
            },
        )
        assert incog_up.status_code == 201
        incog_att = incog_up.json()
        assert incog_att["ephemeral"] is True
        assert Path(incog_att["path"]).is_file()

        incog_stream = client.post(
            "/api/v1/chat/stream",
            headers={**headers, "X-Fleet-Incognito": "1"},
            json={"thread_id": "incog-thread", "message": "Check this log", "attachments": [incog_att["id"]]},
        )
        assert incog_stream.status_code == 200
        assert incog_att["path"] in adapter.prompts[-1]
        assert not Path(incog_att["path"]).exists()

        # /api/v1/jobs supports attachments with empty prompt
        job_resp = client.post(
            "/api/v1/jobs",
            headers=headers,
            json={"agent": "hermes", "prompt": "", "attachments": [{"id": att["id"]}]},
        )
        assert job_resp.status_code == 202
        # Give background task a moment to start and capture prompt
        time.sleep(0.05)
        assert any(att["path"] in p for p in adapter.prompts[1:])

        # Manual DELETE cleans up attachment
        del_resp = client.delete(f"/api/v1/attachments/{att['id']}", headers=headers)
        assert del_resp.status_code == 200
        assert not Path(att["path"]).exists()
        assert client.get(f"/api/v1/attachments/{att['id']}", headers=headers).status_code == 404
