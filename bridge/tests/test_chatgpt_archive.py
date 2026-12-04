"""Tests for Issue #140 (WS1): ChatGPT SQLite FTS5 archive, importer, batch API, MCP tools & CLI."""
from __future__ import annotations

import json
import time
import zipfile
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient

from fleet_bridge import cli
from fleet_bridge.chatgpt_archive import (
    MAX_BATCH_CONVERSATIONS,
    ChatGptArchive,
    parse_chatgpt_conversation_dag,
    parse_chatgpt_export,
    redact_archive_text,
)
from fleet_bridge.config import BridgeConfig
from fleet_bridge.memory import Memory, normalize_source
from fleet_bridge.server import _handle_rpc_request, create_app


def _sample_branching_export() -> list[dict[str, Any]]:
    """Build a realistic multi-branch OpenAI conversations.json fixture."""
    return [
        {
            "id": "conv-branch-1",
            "title": "Kubernetes Ingress & OAuth Design",
            "gizmo_id": "g-architect-42",
            "create_time": 1700000000.0,
            "update_time": 1700003600.0,
            "current_node": "n4-active",
            "mapping": {
                "root": {"id": "root", "parent": None, "children": ["sys-hidden"], "message": None},
                "sys-hidden": {
                    "id": "sys-hidden",
                    "parent": "root",
                    "children": ["n1"],
                    "message": {
                        "id": "sys-hidden",
                        "author": {"role": "system"},
                        "create_time": 1700000001.0,
                        "content": {"content_type": "user_editable_context", "parts": ["secret profile"]},
                        "metadata": {"is_visually_hidden_from_conversation": True},
                    },
                },
                "n1": {
                    "id": "n1",
                    "parent": "sys-hidden",
                    "children": ["n2-old", "n2-active"],
                    "message": {
                        "id": "n1",
                        "author": {"role": "user"},
                        "create_time": 1700000100.0,
                        "content": {
                            "content_type": "multimodal_text",
                            "parts": [
                                "Check this ingress diagram for our OAuth token refresh flow.",
                                {"content_type": "image_asset_pointer", "asset_pointer": "file-service://img1"},
                            ],
                        },
                        "metadata": {},
                    },
                },
                "n2-old": {
                    "id": "n2-old",
                    "parent": "n1",
                    "children": [],
                    "message": {
                        "id": "n2-old",
                        "author": {"role": "assistant"},
                        "create_time": 1700000150.0,
                        "content": {"content_type": "text", "parts": ["ABANDONED REGENERATED BRANCH DO NOT INDEX"]},
                        "metadata": {},
                    },
                },
                "n2-active": {
                    "id": "n2-active",
                    "parent": "n1",
                    "children": ["n3-thoughts"],
                    "message": {
                        "id": "n2-active",
                        "author": {"role": "assistant"},
                        "create_time": 1700000200.0,
                        "content": {"content_type": "text", "parts": ["Use nginx ingress with cert-manager letsencrypt-http and PKCE S256."]},
                        "metadata": {
                            "thoughts": [{"content": "INTERNAL REASONING TRACE XYZ"}]
                        },
                    },
                },
                "n3-thoughts": {
                    "id": "n3-thoughts",
                    "parent": "n2-active",
                    "children": ["n4-active"],
                    "message": {
                        "id": "n3-thoughts",
                        "author": {"role": "assistant"},
                        "create_time": 1700000250.0,
                        "content": {"content_type": "thoughts", "thoughts": [{"content": "THINKING BLOCK ONLY"}]},
                        "metadata": {},
                    },
                },
                "n4-active": {
                    "id": "n4-active",
                    "parent": "n3-thoughts",
                    "children": [],
                    "message": {
                        "id": "n4-active",
                        "author": {"role": "user"},
                        "create_time": 1700003600.0,
                        "content": {"content_type": "text", "parts": ["Great, let's lock in nginx + PKCE S256."]},
                        "metadata": {},
                    },
                },
            },
        }
    ]


def test_parse_chatgpt_dag_walks_active_branch_and_handles_multimodal_and_thoughts(tmp_path: Path):
    export_data = _sample_branching_export()
    zip_path = tmp_path / "chatgpt-export.zip"
    with zipfile.ZipFile(zip_path, "w") as zf:
        zf.writestr("nested/conversations.json", json.dumps(export_data))

    convs = parse_chatgpt_export(zip_path, include_thoughts=False)
    assert len(convs) == 1
    conv = convs[0]
    assert conv["conversation_id"] == "conv-branch-1"
    assert conv["title"] == "Kubernetes Ingress & OAuth Design"
    assert conv["gizmo_id"] == "g-architect-42"
    assert conv["created_at"] == 1700000000.0
    assert conv["updated_at"] == 1700003600.0
    assert len(conv["turns"]) == 3
    assert [t["role"] for t in conv["turns"]] == ["user", "assistant", "user"]
    assert "[image]" in conv["turns"][0]["content"]
    assert "OAuth token refresh flow" in conv["turns"][0]["content"]
    full_text = "\n".join(t["content"] for t in conv["turns"])
    assert "ABANDONED REGENERATED BRANCH" not in full_text
    assert "INTERNAL REASONING TRACE" not in full_text
    assert "THINKING BLOCK ONLY" not in full_text

    # Opt-in include_thoughts surfaces reasoning traces
    convs_with_thoughts = parse_chatgpt_export(zip_path, include_thoughts=True)
    full_with_thoughts = "\n".join(t["content"] for t in convs_with_thoughts[0]["turns"])
    assert "INTERNAL REASONING TRACE XYZ" in full_with_thoughts
    assert "THINKING BLOCK ONLY" in full_with_thoughts


def test_parse_chatgpt_dag_handles_cycles_without_hanging():
    cyclic = {
        "id": "conv-cycle",
        "title": "Cyclic",
        "current_node": "a",
        "mapping": {
            "a": {
                "id": "a",
                "parent": "b",
                "children": [],
                "message": {
                    "author": {"role": "user"},
                    "content": {"content_type": "text", "parts": ["hello"]},
                },
            },
            "b": {
                "id": "b",
                "parent": "a",
                "children": ["a"],
                "message": {
                    "author": {"role": "assistant"},
                    "content": {"content_type": "text", "parts": ["world"]},
                },
            },
        },
    }
    parsed = parse_chatgpt_conversation_dag(cyclic)
    assert parsed is not None
    assert len(parsed["turns"]) == 2


def test_conservative_archive_redaction_preserves_technical_prose():
    sample = (
        "Discuss OAuth token refresh and password hashing algorithms. "
        "Leak1: sk-proj1234567890abcdef123456 "
        "Leak2: Bearer eyJhbGciOiJIUzI1NiIsInR5cCI6IkpXVCJ9.payload.sig "
        "Leak3: api_key=supersecretvalue123456 "
        "Leak4: https://admin:topsecret@db.internal:27017/app"
    )
    redacted = redact_archive_text(sample)
    assert "OAuth token refresh and password hashing algorithms." in redacted
    assert "sk-proj1234567890" not in redacted
    assert "eyJhbGciOiJIUzI1Ni" not in redacted
    assert "supersecretvalue123456" not in redacted
    assert "admin:topsecret@" not in redacted


def test_archive_idempotency_bm25_performance_and_memory_isolation(tmp_path: Path):
    archive = ChatGptArchive(tmp_path)
    memory = Memory(tmp_path)
    try:
        # Seed 1,000 synthetic conversations plus 1 distinctive target conversation
        batch: list[dict[str, Any]] = []
        base_ts = 1700000000.0
        for i in range(1000):
            batch.append(
                {
                    "conversation_id": f"conv-{i:04d}",
                    "title": f"General Topic {i}",
                    "created_at": base_ts + i * 60,
                    "updated_at": base_ts + i * 60 + 30,
                    "turns": [
                        {"role": "user", "content": f"Question about project alpha item {i}", "created_at": base_ts + i * 60},
                        {"role": "assistant", "content": f"Detailed answer discussing general workflow step {i}", "created_at": base_ts + i * 60 + 15},
                    ],
                }
            )
        batch.append(
            {
                "conversation_id": "conv-needle",
                "title": "Quasar Telemetry Calibration",
                "gizmo_id": "g-telemetry",
                "created_at": 1715000000.0,
                "updated_at": 1715000500.0,
                "turns": [
                    {"role": "user", "content": "How should we calibrate the quasar flux capacitor?", "created_at": 1715000000.0},
                    {"role": "assistant", "content": "Set harmonic damping to 42.7 Hz and verify phase lock.", "created_at": 1715000100.0},
                    {"role": "user", "content": "Confirmed 42.7 Hz lock achieved.", "created_at": 1715000500.0},
                ],
            }
        )

        first = archive.upsert_conversations(batch, default_origin="export")
        assert first["imported"] == 1001
        assert first["updated"] == 0
        assert first["skipped"] == 0

        # Re-importing identical data is a complete no-op
        second = archive.upsert_conversations(batch[:10], default_origin="export")
        assert second["imported"] == 0
        assert second["updated"] == 0
        assert second["skipped"] == 10

        # Advancing updated_at updates the thread cleanly
        updated_needle = dict(batch[-1])
        updated_needle["updated_at"] = 1715000900.0
        updated_needle["turns"] = [
            *batch[-1]["turns"],
            {"role": "assistant", "content": "Logged final calibration drift: 0.002%.", "created_at": 1715000900.0},
        ]
        third = archive.upsert_conversations([updated_needle], default_origin="export")
        assert third["updated"] == 1

        # BM25 FTS5 search over 1,001 conversations must be fast (< 50ms) and handle punctuation safely
        t0 = time.perf_counter()
        hits = archive.search("quasar: harmonic damping (42.7)?", gizmo_id="g-telemetry", after="2024-01-01")
        elapsed_ms = (time.perf_counter() - t0) * 1000.0
        assert elapsed_ms < 50.0, f"FTS5 search took {elapsed_ms:.2f}ms (expected < 50ms)"
        assert len(hits) >= 1
        assert hits[0]["conversation_id"] == "conv-needle"
        assert "«" in hits[0]["snippet"]

        # Paginated fetch
        page1 = archive.get_conversation("conv-needle", offset=0, limit=2)
        assert page1 is not None
        assert page1["total_messages"] == 4
        assert page1["has_more"] is True
        assert len(page1["turns"]) == 2
        page2 = archive.get_conversation("conv-needle", offset=2, limit=2)
        assert page2 is not None
        assert page2["has_more"] is False
        assert "0.002%" in page2["turns"][1]["content"]

        # Memory isolation: sweep(), forget(), briefing(), other_channels_summary() stay unaffected
        memory.put("default", "voice-1", "fact", "User prefers dark mode", source="phone")
        assert memory.other_channels_summary("default", "phone") == []
        brief = memory.briefing("default", source="phone")
        assert "General Topic" not in brief
        assert "Quasar Telemetry" not in brief
        memory.sweep()
        memory.forget("default")  # wipes live memory only
        assert archive.status()["conversation_count"] == 1001
        assert normalize_source("ChatGPT Web") == "chatgpt"
        assert normalize_source("openai-mcp") == "chatgpt"
    finally:
        archive.close()
        memory.db.close()


def test_rest_batch_api_auth_bounds_and_archive_only_delete(tmp_path: Path):
    cfg = BridgeConfig(
        host="127.0.0.1",
        port=8765,
        bearer_token="test-bridge-secret-token",
        allow_legacy_bearer=True,
        workdir=str(tmp_path),
        data_dir=tmp_path,
        discover_local_profiles=False,
        enable_doer=False,
        enable_agy=False,
    )
    app = create_app(cfg)
    headers = {"Authorization": "Bearer test-bridge-secret-token", "X-Pax-Client": "chrome"}

    with TestClient(app) as client:
        # Unauthenticated request rejected with 401
        unauth = client.get("/api/v1/imports/chatgpt/status")
        assert unauth.status_code == 401

        # Seed a live memory fact to verify archive delete never touches live memory
        app.state.memory.put("default", "s1", "fact", "Keep this live fact", source="phone")

        # Batch bounds enforced (> MAX_BATCH_CONVERSATIONS -> 422)
        oversized = {
            "conversations": [
                {"conversation_id": f"c-{i}", "title": "T", "turns": [{"role": "user", "content": "hi"}]}
                for i in range(MAX_BATCH_CONVERSATIONS + 1)
            ]
        }
        assert client.post("/api/v1/imports/chatgpt/batch", json=oversized, headers=headers).status_code == 422

        # Valid Chrome single-thread batch upload
        payload = {
            "conversations": [
                {
                    "conversation_id": "674f-chrome-thread",
                    "title": "Pax Voice Architecture Notes",
                    "source_url": "https://chatgpt.com/c/674f-chrome-thread",
                    "turns": [
                        {"role": "user", "content": "How should we separate Pax platform and bridge?"},
                        {"role": "assistant", "content": "Keep user chats strictly on the user's bridge and phone."},
                    ],
                }
            ]
        }
        res = client.post("/api/v1/imports/chatgpt/batch", json=payload, headers=headers)
        assert res.status_code == 200
        data = res.json()
        assert data["imported"] == 1
        assert data["status"]["conversation_count"] == 1
        assert data["status"]["origins"]["chrome"] == 1

        # Status & conversation listing/search
        st = client.get("/api/v1/imports/chatgpt/status", headers=headers).json()
        assert st["conversation_count"] == 1
        assert st["message_count"] == 2

        listed = client.get("/api/v1/imports/chatgpt/conversations?q=bridge+phone", headers=headers).json()
        assert listed["total"] == 1
        assert listed["conversations"][0]["conversation_id"] == "674f-chrome-thread"

        fetched = client.get("/api/v1/imports/chatgpt/conversations/674f-chrome-thread", headers=headers)
        assert fetched.status_code == 200
        assert len(fetched.json()["turns"]) == 2

        # Delete archive clears ChatGPT archive without wiping live memory.sqlite3
        cleared = client.delete("/api/v1/imports/chatgpt", headers=headers)
        assert cleared.status_code == 200
        assert cleared.json()["deleted_conversations"] == 1
        assert client.get("/api/v1/imports/chatgpt/status", headers=headers).json()["conversation_count"] == 0
        mem_rows = app.state.memory.rows("default", kind="fact")
        assert len(mem_rows) == 1
        assert "Keep this live fact" in mem_rows[0]["content"]


@pytest.mark.asyncio
async def test_mcp_rpc_tools_initialize_and_private_mode(tmp_path: Path):
    cfg = BridgeConfig(
        host="127.0.0.1",
        port=8765,
        bearer_token="tok",
        allow_legacy_bearer=True,
        workdir=str(tmp_path),
        data_dir=tmp_path,
        discover_local_profiles=False,
        enable_doer=False,
        enable_agy=False,
    )
    app = create_app(cfg)
    archive: ChatGptArchive = app.state.chatgpt_archive
    memory: Memory = app.state.memory
    jobs, _origins, _epoch = app.state.get_manager("sess-1", False)
    skills = app.state.skills
    mcp_proxy = app.state.mcp_proxy

    try:
        archive.upsert_conversations(
            [
                {
                    "conversation_id": "mcp-conv-1",
                    "title": "Rust Async Channels",
                    "turns": [
                        {"role": "user", "content": "Compare tokio mpsc vs broadcast channels."},
                        {"role": "assistant", "content": "Use mpsc for single consumer and broadcast for fan-out."},
                    ],
                }
            ],
            default_origin="export",
        )

        # initialize includes concise 1-line archive summary (not full message content)
        init_resp = await _handle_rpc_request(
            1, "initialize", {}, jobs, skills, mcp_proxy, "sess-1", memory, "default", False, {},
            chatgpt_archive=archive,
        )
        instructions = init_resp["result"]["instructions"]
        assert "ChatGPT archive: 1 imported conversations" in instructions
        assert "tokio mpsc" not in instructions

        # tools/list includes archive tools with readOnlyHint annotations and expanded recall_memory enum
        list_resp = await _handle_rpc_request(
            2, "tools/list", {}, jobs, skills, mcp_proxy, "sess-1", memory, "default", False, {},
            chatgpt_archive=archive,
        )
        tools_by_name = {t["name"]: t for t in list_resp["result"]["tools"]}
        assert "search_chatgpt_history" in tools_by_name
        assert "get_chatgpt_conversation" in tools_by_name
        assert tools_by_name["search_chatgpt_history"]["annotations"]["readOnlyHint"] is True
        assert tools_by_name["search_chatgpt_history"]["annotations"]["destructiveHint"] is False
        assert "chatgpt" in tools_by_name["recall_memory"]["inputSchema"]["properties"]["source"]["enum"]

        # tools/call search_chatgpt_history & get_chatgpt_conversation
        search_resp = await _handle_rpc_request(
            3,
            "tools/call",
            {"name": "search_chatgpt_history", "arguments": {"query": "tokio broadcast"}},
            jobs, skills, mcp_proxy, "sess-1", memory, "default", False, {},
            chatgpt_archive=archive,
        )
        assert search_resp["result"]["isError"] is False
        search_payload = json.loads(search_resp["result"]["content"][0]["text"])
        assert search_payload["count"] == 1
        assert search_payload["results"][0]["conversation_id"] == "mcp-conv-1"

        get_resp = await _handle_rpc_request(
            4,
            "tools/call",
            {"name": "get_chatgpt_conversation", "arguments": {"conversation_id": "mcp-conv-1"}},
            jobs, skills, mcp_proxy, "sess-1", memory, "default", False, {},
            chatgpt_archive=archive,
        )
        assert get_resp["result"]["isError"] is False
        get_payload = json.loads(get_resp["result"]["content"][0]["text"])
        assert len(get_payload["turns"]) == 2

        # Private/incognito sessions hide archive tools and instructions
        priv_list = await _handle_rpc_request(
            5, "tools/list", {}, jobs, skills, mcp_proxy, "sess-priv", memory, "default", True, {},
            chatgpt_archive=archive,
        )
        priv_names = {t["name"] for t in priv_list["result"]["tools"]}
        assert "search_chatgpt_history" not in priv_names
        assert "get_chatgpt_conversation" not in priv_names
    finally:
        archive.close()
        memory.db.close()
        app.state.device_registry.close()


def test_cli_import_chatgpt_dry_run_and_real_import(tmp_path: Path, monkeypatch, capsys):
    export_json = tmp_path / "conversations.json"
    export_json.write_text(json.dumps(_sample_branching_export()), encoding="utf-8")
    data_dir = tmp_path / "data"
    monkeypatch.setenv("FLEET_DATA_DIR", str(data_dir))

    cli.main(["import-chatgpt", str(export_json), "--dry-run", "--json"])
    dry_out = json.loads(capsys.readouterr().out)
    assert dry_out["dry_run"] is True
    assert dry_out["conversations_parsed"] == 1
    assert dry_out["messages_parsed"] == 3
    assert not (data_dir / "chatgpt_archive.sqlite3").exists()

    cli.main(["import-chatgpt", str(export_json), "--json"])
    real_out = json.loads(capsys.readouterr().out)
    assert real_out["dry_run"] is False
    assert real_out["imported"] == 1
    assert real_out["status"]["conversation_count"] == 1
    assert (data_dir / "chatgpt_archive.sqlite3").exists()
