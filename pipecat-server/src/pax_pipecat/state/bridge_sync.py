"""Durable Ed25519-authenticated sync between Lane 2 session state and pax-fleet-bridge memory."""

from __future__ import annotations

import asyncio
import json
import logging
from typing import Any

import httpx

from pax_pipecat.execution.bridge_client import BridgeEndpointConfig
from pax_pipecat.state.redaction import redact_text
from pax_pipecat.state.repository import Lane2SessionStateRepository

logger = logging.getLogger(__name__)


class BridgeMemorySyncClient:
    """Syncs committed Lane 2 turns to existing pax-fleet-bridge /api/v1/context/turns and /api/v1/memory."""

    def __init__(
        self,
        bridges: list[BridgeEndpointConfig],
        repository: Lane2SessionStateRepository,
        *,
        enabled: bool = True,
        http_client: httpx.AsyncClient | None = None,
        timeout_sec: float = 15.0,
    ) -> None:
        self._bridges = [b for b in bridges if b.enabled]
        self._repo = repository
        self.enabled = bool(enabled and self._bridges)
        self._timeout_sec = max(1.0, float(timeout_sec))
        self._external_http = http_client is not None
        self._http = http_client or httpx.AsyncClient(
            timeout=httpx.Timeout(self._timeout_sec),
            follow_redirects=False,
        )
        self._bg_tasks: set[asyncio.Task[Any]] = set()
        self.synced_turns_total = 0
        self.sync_errors_total = 0
        self.last_error: str | None = None

    @property
    def configured(self) -> bool:
        return bool(self._bridges)

    def _auth_headers(
        self,
        cfg: BridgeEndpointConfig,
        method: str,
        url: str,
        body: bytes | None = None,
        *,
        incognito: bool = False,
    ) -> dict[str, str]:
        headers: dict[str, str] = {"X-Fleet-Incognito": "1" if incognito else "0"}
        signer = cfg.build_signer()
        if signer is not None:
            headers.update(signer.sign_request(method=method, url_or_path=url, body=body))
        elif cfg.bearer_token:
            headers["Authorization"] = f"Bearer {cfg.bearer_token}"
        return headers

    def schedule_sync_session(self, session_id: str) -> None:
        """Fire-and-forget durable sync of pending committed turns for one session."""
        if not self.enabled or self._repo.is_incognito(session_id):
            return
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            return
        task = loop.create_task(
            self.sync_pending(session_id=session_id),
            name=f"pax-bridge-sync-{session_id}",
        )
        self._bg_tasks.add(task)
        task.add_done_callback(self._bg_tasks.discard)

    async def sync_pending(self, *, session_id: str | None = None) -> dict[str, Any]:
        """Push all unsynced committed turns to the primary pax-fleet-bridge."""
        if not self.enabled or not self._bridges:
            return {"synced": 0, "skipped": True, "reason": "bridge_sync_disabled_or_unconfigured"}

        if session_id and self._repo.is_incognito(session_id):
            return {"synced": 0, "skipped": True, "reason": "incognito"}

        pending = self._repo.get_unsynced_turns(session_id=session_id)
        if not pending:
            return {"synced": 0, "skipped": False}

        grouped: dict[str, list[dict[str, Any]]] = {}
        for turn in pending:
            sid = turn["session_id"]
            if self._repo.is_incognito(sid):
                continue
            grouped.setdefault(sid, []).append(turn)

        total_synced = 0
        errors: list[str] = []
        primary = self._bridges[0]

        for sid, turns in grouped.items():
            payload_turns = [
                {
                    "id": t["id"],
                    "role": "user" if t["role"] == "user" else "assistant",
                    "text": redact_text(t["text"]),
                    "ts": t["created_at"],
                }
                for t in turns
                if t["role"] in {"user", "assistant"}
            ]
            non_voice_ids = [t["id"] for t in turns if t["role"] not in {"user", "assistant"}]
            if non_voice_ids:
                self._repo.mark_turns_synced(non_voice_ids)
            if not payload_turns:
                continue

            url = f"{primary.url.rstrip('/')}/api/v1/context/turns"
            body = json.dumps(
                {"session_id": sid, "turns": payload_turns},
                separators=(",", ":"),
            ).encode("utf-8")
            headers = {
                "Content-Type": "application/json",
                **self._auth_headers(primary, "POST", url, body, incognito=False),
            }
            try:
                resp = await self._http.post(url, content=body, headers=headers)
                if resp.status_code in {200, 201, 204}:
                    voice_ids = [t["id"] for t in turns if t["role"] in {"user", "assistant"}]
                    self._repo.mark_turns_synced(voice_ids)
                    total_synced += len(voice_ids)
                    self.synced_turns_total += len(voice_ids)
                    self.last_error = None
                else:
                    err = f"Bridge '{primary.name}' HTTP {resp.status_code}: {resp.text[:160]}"
                    self.sync_errors_total += 1
                    self.last_error = err
                    errors.append(err)
                    logger.warning("Bridge turn sync failed for session %s: %s", sid, err)
            except Exception as exc:
                err = f"Bridge '{primary.name}' sync error: {exc}"
                self.sync_errors_total += 1
                self.last_error = err
                errors.append(err)
                logger.warning("Bridge turn sync error for session %s: %s", sid, exc)

        return {"synced": total_synced, "errors": errors}

    async def fetch_session_turns(self, session_id: str) -> list[dict[str, Any]]:
        """Rehydrate committed turns for a session from pax-fleet-bridge /api/v1/memory."""
        if not self._bridges:
            return []

        primary = self._bridges[0]
        url = f"{primary.url.rstrip('/')}/api/v1/memory"
        headers = self._auth_headers(primary, "GET", url, None, incognito=False)
        try:
            resp = await self._http.get(url, headers=headers)
            if resp.status_code >= 400:
                self.last_error = f"Bridge '{primary.name}' memory GET HTTP {resp.status_code}"
                logger.warning(self.last_error)
                return []
            data = resp.json()
        except Exception as exc:
            self.last_error = f"Bridge '{primary.name}' memory fetch error: {exc}"
            logger.warning(self.last_error)
            return []

        records = data.get("records") if isinstance(data, dict) else None
        if not isinstance(records, list):
            return []

        recovered: list[dict[str, Any]] = []
        for rec in records:
            if not isinstance(rec, dict):
                continue
            if str(rec.get("session_id") or "") != session_id:
                continue
            if str(rec.get("kind") or "") != "voice_turn":
                continue
            raw_content = str(rec.get("content") or "").strip()
            if not raw_content:
                continue
            role = "assistant"
            text = raw_content
            if raw_content.startswith("[User] "):
                role = "user"
                text = raw_content[len("[User] ") :].strip()
            elif raw_content.startswith("[Voice] "):
                role = "assistant"
                text = raw_content[len("[Voice] ") :].strip()
            recovered.append(
                {
                    "id": str(rec.get("id") or ""),
                    "role": role,
                    "text": redact_text(text),
                    "created_at": float(rec.get("created") or 0.0),
                }
            )

        recovered.sort(key=lambda item: (item["created_at"], item["id"]))
        return recovered

    async def close(self) -> None:
        for task in list(self._bg_tasks):
            if not task.done():
                task.cancel()
        if self._bg_tasks:
            await asyncio.gather(*self._bg_tasks, return_exceptions=True)
        self._bg_tasks.clear()
        if not self._external_http:
            await self._http.aclose()

    def status_summary(self) -> dict[str, Any]:
        return {
            "enabled": self.enabled,
            "configured_bridges": len(self._bridges),
            "synced_turns_total": self.synced_turns_total,
            "sync_errors_total": self.sync_errors_total,
            "last_error": self.last_error,
        }
