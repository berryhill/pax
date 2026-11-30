from __future__ import annotations

import asyncio
import json
import logging
import os
import shutil
import signal
from abc import ABC, abstractmethod
from dataclasses import dataclass

from .config import BridgeConfig

logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class AgentInfo:
    name: str
    kind: str
    description: str
    available: bool


class AgentAdapter(ABC):
    info: AgentInfo

    @abstractmethod
    async def run(self, prompt: str) -> str:
        """Execute a prompt asynchronously and return raw text output."""


async def _run_subprocess(
    cmd: list[str],
    *,
    cwd: str | None = None,
    stdin_text: str | None = None,
    timeout_sec: int = 240,
) -> tuple[int, str, str]:
    """Run a child process in its own process group with clean cancellation."""
    proc = await asyncio.create_subprocess_exec(
        *cmd,
        cwd=cwd if cwd and os.path.isdir(cwd) else None,
        stdin=asyncio.subprocess.PIPE if stdin_text is not None else asyncio.subprocess.DEVNULL,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
        start_new_session=True,
    )

    try:
        input_bytes = stdin_text.encode("utf-8") if stdin_text is not None else None
        stdout_b, stderr_b = await asyncio.wait_for(
            proc.communicate(input=input_bytes),
            timeout=timeout_sec,
        )
        return (
            proc.returncode or 0,
            stdout_b.decode("utf-8", errors="replace"),
            stderr_b.decode("utf-8", errors="replace"),
        )
    except (asyncio.CancelledError, asyncio.TimeoutError):
        await _terminate_process_group(proc)
        raise


async def _terminate_process_group(proc: asyncio.subprocess.Process) -> None:
    if proc.returncode is not None:
        return
    try:
        os.killpg(proc.pid, signal.SIGTERM)
    except ProcessLookupError:
        return
    except Exception:
        try:
            proc.terminate()
        except ProcessLookupError:
            return
    try:
        await asyncio.wait_for(proc.wait(), timeout=2.0)
    except asyncio.TimeoutError:
        try:
            os.killpg(proc.pid, signal.SIGKILL)
        except ProcessLookupError:
            pass
        except Exception:
            try:
                proc.kill()
            except ProcessLookupError:
                pass
        try:
            await asyncio.wait_for(proc.wait(), timeout=2.0)
        except asyncio.TimeoutError:
            pass


class HermesAdapter(AgentAdapter):
    """Runs Hermes Agent non-interactively against a persistent or one-shot session."""

    def __init__(
        self,
        *,
        name: str,
        description: str,
        hermes_bin: str,
        profile: str | None = None,
        session_name: str | None = None,
        workdir: str | None = None,
        run_budget_sec: int = 240,
    ) -> None:
        resolved = shutil.which(hermes_bin)
        self._bin = resolved or hermes_bin
        self._profile = profile
        self._session_name = session_name
        self._workdir = workdir
        self._run_budget_sec = run_budget_sec
        # Serialize turns on the same persistent Hermes session to prevent state races
        self._session_lock = asyncio.Lock() if session_name else None
        self.info = AgentInfo(
            name=name,
            kind="hermes",
            description=description,
            available=resolved is not None,
        )

    async def run(self, prompt: str) -> str:
        if not self.info.available:
            raise RuntimeError(f"Hermes binary not found: {self._bin}")

        cmd: list[str] = [self._bin]
        if self._profile:
            cmd.extend(["-p", self._profile])
        cmd.extend(
            [
                "chat",
                "-Q",
                "--query-file",
                "-",
                "--format",
                "text",
                "--no-restore-cwd",
            ]
        )
        if self._session_name:
            cmd.extend(["--continue", self._session_name, "--create-if-missing"])
        else:
            cmd.extend(["--source", "tool", "--run-budget", str(self._run_budget_sec)])

        async def _exec() -> str:
            logger.info("Running Hermes adapter %s: %s", self.info.name, " ".join(cmd))
            rc, stdout, stderr = await _run_subprocess(
                cmd,
                cwd=self._workdir,
                stdin_text=prompt,
                timeout_sec=self._run_budget_sec + 30,
            )
            if rc != 0:
                detail = (stderr or stdout).strip()
                raise RuntimeError(f"Hermes exited with code {rc}: {detail[:300]}")
            return stdout.strip()

        if self._session_lock is not None:
            async with self._session_lock:
                return await _exec()
        return await _exec()


class AgyCliAdapter(AgentAdapter):
    """Runs Antigravity CLI (`agy -p`) non-interactively with JSON output."""

    def __init__(
        self,
        *,
        name: str = "agy",
        description: str = "Antigravity coding and research agent (standalone CLI)",
        agy_bin: str = "agy",
        workdir: str | None = None,
        timeout_sec: int = 240,
        effort: str = "low",
        skip_permissions: bool = False,
    ) -> None:
        resolved = shutil.which(agy_bin)
        self._bin = resolved or agy_bin
        self._workdir = workdir
        self._timeout_sec = timeout_sec
        self._effort = effort
        self._skip_permissions = skip_permissions
        self.info = AgentInfo(
            name=name,
            kind="agy",
            description=description,
            available=resolved is not None,
        )

    async def _get_recent_conversations_context(self) -> str:
        """Fetch recent Antigravity conversation titles so headless agy can answer history questions without Bash."""
        try:
            rc, stdout, _ = await _run_subprocess(
                [self._bin, "conversations", "list"],
                cwd=self._workdir,
                timeout_sec=10,
            )
            if rc == 0 and stdout.strip():
                lines = stdout.strip().splitlines()[:18]
                return "\n".join(lines)
        except Exception:
            logger.debug("Could not fetch agy conversations list", exc_info=True)
        return ""

    async def run(self, prompt: str) -> str:
        if not self.info.available:
            raise RuntimeError(f"agy binary not found: {self._bin}")

        recent_convos = await self._get_recent_conversations_context()
        context_parts = [
            "You are answering a live voice request via headless CLI. "
            "Respond quickly and concisely in 2-4 plain spoken sentences (no markdown). "
            "If the recent conversations snapshot below already answers the question, reply immediately without running tools."
        ]
        if not self._skip_permissions:
            context_parts.append(
                "Note: Shell/Bash commands require interactive approval and will be denied in this "
                "headless mode — never call Bash; only use read-only file tools if truly needed."
            )
        if recent_convos:
            context_parts.append(
                f"Recent saved Antigravity conversations (local machine):\n{recent_convos}"
            )
        context_parts.append(f"User request: {prompt}")
        full_prompt = "\n\n".join(context_parts)

        cmd = [
            self._bin,
            "--output-format",
            "json",
            "--disable-slash-commands",
            "--print-timeout",
            f"{self._timeout_sec}s",
        ]
        if self._effort:
            cmd.extend(["--effort", self._effort])
        if self._skip_permissions:
            cmd.append("--dangerously-skip-permissions")
        cmd.append(f"-p={full_prompt}")

        logger.info("Running agy adapter %s (skip_permissions=%s)", self.info.name, self._skip_permissions)
        rc, stdout, stderr = await _run_subprocess(
            cmd,
            cwd=self._workdir,
            stdin_text=None,
            timeout_sec=self._timeout_sec + 30,
        )

        # agy returns structured JSON even on errors or denied actions; parse first
        raw = stdout.strip()
        if raw:
            try:
                payload = json.loads(raw)
                if isinstance(payload, dict):
                    if payload.get("error"):
                        raise RuntimeError(f"agy error: {str(payload['error'])[:300]}")
                    resp = payload.get("response")
                    if isinstance(resp, str) and resp.strip():
                        return resp.strip()
                    denied = payload.get("denied_actions") or []
                    if denied:
                        names = ", ".join(
                            str(d.get("display_name") or d.get("action") or "tool")
                            for d in denied
                            if isinstance(d, dict)
                        )
                        return (
                            f"Antigravity could not complete that automatically because a tool "
                            f"action ({names}) requires interactive approval in headless mode."
                        )
                    return "Antigravity finished without returning a text response."
            except json.JSONDecodeError:
                pass

        if rc != 0:
            detail = (stderr or stdout).strip()
            raise RuntimeError(f"agy exited with code {rc}: {detail[:300]}")

        return raw


def build_default_registry(config: BridgeConfig) -> dict[str, AgentAdapter]:
    adapters: dict[str, AgentAdapter] = {}

    hermes_default = HermesAdapter(
        name="hermes",
        description=(
            f"Primary Hermes agent (default profile, persistent '{config.hermes_session}' "
            "session). Best for general tasks, shell/files, research, and ongoing context."
        ),
        hermes_bin=config.hermes_bin,
        profile=None,
        session_name=config.hermes_session,
        workdir=config.workdir,
        run_budget_sec=config.hermes_run_budget_sec,
    )
    adapters[hermes_default.info.name] = hermes_default

    hermes_worker = HermesAdapter(
        name="hermes_worker",
        description=(
            "Fresh parallel Hermes agent (default profile, one-shot session). "
            "Best when dispatching multiple independent tasks in parallel."
        ),
        hermes_bin=config.hermes_bin,
        profile=None,
        session_name=None,
        workdir=config.workdir,
        run_budget_sec=config.hermes_run_budget_sec,
    )
    adapters[hermes_worker.info.name] = hermes_worker

    if config.enable_doer:
        hermes_doer = HermesAdapter(
            name="hermes_doer",
            description=(
                f"Hermes 'doer' profile (persistent '{config.hermes_doer_session}' session)."
            ),
            hermes_bin=config.hermes_bin,
            profile="doer",
            session_name=config.hermes_doer_session,
            workdir=config.workdir,
            run_budget_sec=config.hermes_run_budget_sec,
        )
        adapters[hermes_doer.info.name] = hermes_doer

    if config.enable_agy:
        agy = AgyCliAdapter(
            name="agy",
            description="Antigravity agent (`agy` CLI) for coding, repo analysis, and workflows.",
            agy_bin=config.agy_bin,
            workdir=config.workdir,
            timeout_sec=config.agy_timeout_sec,
            effort=config.agy_effort,
            skip_permissions=config.agy_skip_permissions,
        )
        adapters[agy.info.name] = agy

    return adapters
