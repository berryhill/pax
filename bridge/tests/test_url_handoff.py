from __future__ import annotations

import asyncio
import sqlite3
import time
from pathlib import Path

import pytest

from fleet_bridge.adapters import AgentInfo
from fleet_bridge.jobs import JobManager
from fleet_bridge.memory import Memory
from fleet_bridge.summarizer import extract_links, format_links_for_tools, summarize_for_speech


class _FakeAdapter:
    is_busy = False

    def __init__(self, output: str) -> None:
        self.info = AgentInfo(
            name="hermes",
            kind="local",
            available=True,
            description="Fake adapter for URL handoff tests",
        )
        self._output = output

    async def run(self, prompt: str, **kwargs) -> str:
        return self._output


def test_extract_links_markdown_bare_and_tailscale():
    text = (
        "Created the [Design Spec](https://docs.example.com/spec/v2?tab=overview) "
        "and deployed preview at https://devbox.tail1234.ts.net:8443/preview/index.html. "
        "Duplicate bare link: https://docs.example.com/spec/v2?tab=overview, "
        "and paren-wrapped (http://localhost:3000/dashboard)."
    )
    links = extract_links(text)
    assert links == [
        {"url": "https://docs.example.com/spec/v2?tab=overview", "label": "Design Spec"},
        {"url": "https://devbox.tail1234.ts.net:8443/preview/index.html", "label": ""},
        {"url": "http://localhost:3000/dashboard", "label": ""},
    ]


def test_extract_links_enriches_label_when_markdown_follows_bare():
    text = (
        "Preview: https://example.ts.net/app/123 and open [Live App](https://example.ts.net/app/123)."
    )
    links = extract_links(text)
    assert links == [{"url": "https://example.ts.net/app/123", "label": "Live App"}]


def test_summarize_for_speech_stays_tts_safe_while_tools_block_preserves_exact_url():
    raw = "Done! View the page at https://preview.tail1234.ts.net/docs/architecture-report-2026.html"
    spoken = summarize_for_speech(raw)
    assert "https://" not in spoken
    assert "a link" in spoken

    links = extract_links(raw)
    tools_block = format_links_for_tools(links)
    assert "https://preview.tail1234.ts.net/docs/architecture-report-2026.html" in tools_block
    assert "do not read URLs aloud" in tools_block


def test_memory_migrates_legacy_sessions_table_without_links_column(tmp_path: Path):
    db_path = tmp_path / "memory.sqlite3"
    conn = sqlite3.connect(db_path)
    conn.executescript(
        """
        CREATE TABLE schema_migrations(version INTEGER PRIMARY KEY);
        CREATE TABLE users(user_id TEXT PRIMARY KEY, memory_enabled INTEGER NOT NULL DEFAULT 1, epoch INTEGER NOT NULL DEFAULT 0);
        CREATE TABLE records(user_id TEXT, id TEXT, session_id TEXT, kind TEXT, content TEXT, created REAL, expires REAL, PRIMARY KEY(user_id, id));
        CREATE TABLE sessions(
            user_id TEXT, job_id TEXT NOT NULL, handle TEXT NOT NULL, agent TEXT NOT NULL,
            title TEXT NOT NULL, prompt TEXT NOT NULL, workdir TEXT, worktree_path TEXT,
            branch TEXT, conversation_id TEXT, origin_voice_session TEXT, status TEXT NOT NULL,
            current_step TEXT NOT NULL DEFAULT '', summary TEXT NOT NULL DEFAULT '',
            error TEXT NOT NULL DEFAULT '', tags TEXT NOT NULL DEFAULT '',
            created REAL NOT NULL, updated REAL NOT NULL, finished REAL, delivered REAL,
            expires REAL NOT NULL, PRIMARY KEY(user_id, job_id)
        );
        INSERT INTO schema_migrations VALUES(1),(2),(3);
        """
    )
    conn.close()

    mem = Memory(tmp_path)
    saved = mem.upsert_session(
        "default",
        job_id="job-1",
        handle="S1",
        agent="hermes",
        title="Share preview",
        prompt="Share link",
        status="completed",
        summary="Shared a link.",
        links=[{"url": "https://demo.ts.net/page", "label": "Demo Page"}],
        created=time.time(),
    )
    assert saved is not None
    assert saved["links"] == [{"url": "https://demo.ts.net/page", "label": "Demo Page"}]


@pytest.mark.asyncio
async def test_job_manager_preserves_links_in_status_persistence_and_sse(tmp_path: Path):
    mem = Memory(tmp_path)
    emitted: list[dict] = []

    async def on_update(payload: dict) -> None:
        emitted.append(payload)

    url = "https://preview.tail1234.ts.net/reports/design-review-42?view=full"
    jobs = JobManager(
        adapters={"hermes": _FakeAdapter(f"Published [Design Review]({url}) successfully.")},
        on_update=on_update,
        memory=mem,
        namespace="default",
    )

    rec = jobs.dispatch("hermes", "Publish design review")
    assert rec._task is not None
    await rec._task

    # Spoken summary remains TTS-safe
    assert "https://" not in rec.spoken_summary
    assert rec.links == [{"url": url, "label": "Design Review"}]

    # SSE notification carries both structured links and tool handoff block
    assert len(emitted) == 1
    params = emitted[0]["params"]
    assert params["links"] == [{"url": url, "label": "Design Review"}]
    assert url in params["summary"]
    assert "Links for tools" in params["summary"]

    # check_status returns structured links and optional raw_output
    status = jobs.check_status(session=rec.handle, include_raw=True)
    assert status["found"] is True
    assert status["job"]["links"] == [{"url": url, "label": "Design Review"}]
    assert "https://" not in status["job"]["summary"]
    assert url in status["job"]["raw_output"]

    # Durable SQLite persistence survives JobManager restart
    jobs2 = JobManager(adapters={}, on_update=on_update, memory=mem, namespace="default")
    persisted = jobs2.check_status(session=rec.handle)
    assert persisted["found"] is True
    assert persisted["job"]["links"] == [{"url": url, "label": "Design Review"}]
