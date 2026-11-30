from __future__ import annotations

import asyncio
import datetime
import json
import logging
import os
import re
import shlex
import shutil
import signal
from abc import ABC, abstractmethod
from collections.abc import Callable
from dataclasses import dataclass

from .config import BridgeConfig

logger = logging.getLogger(__name__)

ProgressCallback = Callable[[str], None]

_VOICE_HERMES_PREAMBLE = (
    "[Voice request: reply concisely in 3-5 clear spoken sentences with key findings first. "
    "Avoid markdown/tables/long paths, and aim to answer within ~25 seconds rather than "
    "exhaustively scanning dozens of files unless explicitly asked.]\n\n"
)

_TOOL_PROGRESS_LABELS: dict[str, str] = {
    "terminal": "running shell check",
    "session_search": "searching past sessions",
    "search_files": "searching files",
    "read_file": "reading files",
    "write_file": "updating files",
    "patch": "editing code",
    "skill_view": "loading skill context",
    "delegate_task": "checking subagents",
    "web_search": "searching the web",
}


_SAFE_SKILL_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._/-]{0,120}$")


def _sanitize_skills(skills: list[str] | None) -> list[str]:
    if not skills:
        return []
    clean: list[str] = []
    for s in skills:
        val = str(s).strip()
        if val and _SAFE_SKILL_RE.match(val):
            clean.append(val)
    return clean


@dataclass(frozen=True)
class AgentInfo:
    name: str
    kind: str
    description: str
    available: bool


class AgentAdapter(ABC):
    info: AgentInfo

    @property
    def is_busy(self) -> bool:
        return False

    @abstractmethod
    async def run(
        self,
        prompt: str,
        on_progress: ProgressCallback | None = None,
        skills: list[str] | None = None,
    ) -> str:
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
    """Runs Hermes Agent non-interactively with stream-json live step progress."""

    def __init__(
        self,
        *,
        name: str,
        description: str,
        hermes_bin: str,
        profile: str | None = None,
        session_prefix: str | None = None,
        rotate_daily: bool = True,
        workdir: str | None = None,
        run_budget_sec: int = 240,
    ) -> None:
        resolved = shutil.which(hermes_bin)
        self._bin = resolved or hermes_bin
        self._profile = profile
        self._session_prefix = session_prefix
        self._rotate_daily = rotate_daily
        self._workdir = workdir
        self._run_budget_sec = run_budget_sec
        self._session_lock = asyncio.Lock() if session_prefix else None
        self.info = AgentInfo(
            name=name,
            kind="hermes",
            description=description,
            available=resolved is not None,
        )

    @property
    def is_busy(self) -> bool:
        return self._session_lock is not None and self._session_lock.locked()

    def _effective_session_name(self) -> str | None:
        if not self._session_prefix:
            return None
        if self._rotate_daily:
            return f"{self._session_prefix}-{datetime.date.today().isoformat()}"
        return self._session_prefix

    async def run(
        self,
        prompt: str,
        on_progress: ProgressCallback | None = None,
        skills: list[str] | None = None,
    ) -> str:
        if not self.info.available:
            raise RuntimeError(f"Hermes binary not found: {self._bin}")

        session_name = self._effective_session_name()
        safe_skills = _sanitize_skills(skills)
        cmd: list[str] = [self._bin]
        if self._profile:
            cmd.extend(["-p", self._profile])
        cmd.extend(["chat", "-Q", "--query-file", "-", "--format", "stream-json"])
        if self._workdir and os.path.isdir(self._workdir):
            cmd.extend(["--in", self._workdir])
        if session_name:
            cmd.extend(["--continue", session_name, "--create-if-missing"])
        else:
            cmd.extend(["--source", "tool"])
        if safe_skills:
            cmd.extend(["-s", ",".join(safe_skills)])

        voice_prompt = _VOICE_HERMES_PREAMBLE + prompt

        async def _exec_stream() -> str:
            logger.info("Running Hermes adapter %s (session=%s)", self.info.name, session_name or "oneshot")
            if on_progress:
                on_progress("starting Hermes")

            proc = await asyncio.create_subprocess_exec(
                *cmd,
                cwd=self._workdir if self._workdir and os.path.isdir(self._workdir) else None,
                stdin=asyncio.subprocess.PIPE,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
                start_new_session=True,
            )

            assert proc.stdin is not None
            assert proc.stdout is not None
            assert proc.stderr is not None

            try:
                proc.stdin.write(voice_prompt.encode("utf-8"))
                await proc.stdin.drain()
                proc.stdin.close()

                text_parts: list[str] = []
                result_text: str | None = None
                result_error: str | None = None
                raw_fallback_lines: list[str] = []

                async def _read_stream() -> None:
                    nonlocal result_text, result_error
                    while True:
                        line_b = await proc.stdout.readline()
                        if not line_b:
                            break
                        line = line_b.decode("utf-8", errors="replace").strip()
                        if not line:
                            continue
                        try:
                            ev = json.loads(line)
                        except json.JSONDecodeError:
                            raw_fallback_lines.append(line)
                            continue
                        if not isinstance(ev, dict):
                            continue
                        ev_type = ev.get("type")
                        if ev_type == "tool_use":
                            tool_name = str(ev.get("name") or "tool")
                            label = _TOOL_PROGRESS_LABELS.get(tool_name, f"using {tool_name}")
                            if on_progress:
                                on_progress(label)
                        elif ev_type == "text":
                            chunk = ev.get("text")
                            if isinstance(chunk, str):
                                text_parts.append(chunk)
                        elif ev_type == "result":
                            if isinstance(ev.get("text"), str) and ev["text"].strip():
                                result_text = ev["text"].strip()
                            if ev.get("error"):
                                result_error = str(ev["error"])

                await asyncio.wait_for(_read_stream(), timeout=self._run_budget_sec + 30)
                stderr_b = await asyncio.wait_for(proc.stderr.read(), timeout=10)
                rc = await asyncio.wait_for(proc.wait(), timeout=10)

                if result_error:
                    raise RuntimeError(f"Hermes error: {result_error[:300]}")
                if rc != 0:
                    stderr_txt = stderr_b.decode("utf-8", errors="replace").strip()
                    detail = stderr_txt or " ".join(raw_fallback_lines)
                    raise RuntimeError(f"Hermes exited with code {rc}: {detail[:300]}")

                if result_text:
                    return result_text
                joined = "".join(text_parts).strip()
                if joined:
                    return joined
                return "\n".join(raw_fallback_lines).strip()
            except (asyncio.CancelledError, asyncio.TimeoutError):
                await _terminate_process_group(proc)
                raise

        if self._session_lock is not None:
            async with self._session_lock:
                return await _exec_stream()
        return await _exec_stream()


class RemoteHermesAdapter(AgentAdapter):
    """Optional fast-path SSH adapter for a remote Hermes host (configured via env vars)."""

    def __init__(
        self,
        *,
        name: str,
        ssh_host: str,
        remote_hermes_bin: str = "~/.local/bin/hermes",
        timeout_sec: int = 180,
    ) -> None:
        ssh_bin = shutil.which("ssh")
        self._ssh_bin = ssh_bin or "ssh"
        self._ssh_host = ssh_host
        self._remote_bin = remote_hermes_bin
        self._timeout_sec = timeout_sec
        self.info = AgentInfo(
            name=name,
            kind="remote_hermes",
            description=(
                "Direct fast-path remote Hermes host over SSH (skips local Hermes hop "
                "for faster remote workstation status and fleet checks)."
            ),
            available=bool(ssh_bin and ssh_host),
        )

    async def run(
        self,
        prompt: str,
        on_progress: ProgressCallback | None = None,
        skills: list[str] | None = None,
    ) -> str:
        if not self.info.available:
            raise RuntimeError("Remote SSH Hermes adapter is not configured")
        if on_progress:
            on_progress(f"connecting to {self.info.name}")

        safe_skills = _sanitize_skills(skills)
        skills_flag = f" -s {shlex.quote(','.join(safe_skills))}" if safe_skills else ""
        remote_cmd = (
            f"{self._remote_bin} chat -Q --query-file - --format text --source tool{skills_flag}"
        )
        cmd = [
            self._ssh_bin,
            "-o",
            "BatchMode=yes",
            "-o",
            "ConnectTimeout=10",
            self._ssh_host,
            remote_cmd,
        ]
        voice_prompt = _VOICE_HERMES_PREAMBLE + prompt
        logger.info("Running RemoteHermesAdapter %s via SSH", self.info.name)
        rc, stdout, stderr = await _run_subprocess(
            cmd,
            stdin_text=voice_prompt,
            timeout_sec=self._timeout_sec,
        )
        if rc != 0:
            detail = (stderr or stdout).strip()
            raise RuntimeError(f"Remote Hermes ({self.info.name}) failed (rc={rc}): {detail[:300]}")
        return stdout.strip()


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

    async def run(
        self,
        prompt: str,
        on_progress: ProgressCallback | None = None,
        skills: list[str] | None = None,
    ) -> str:
        if not self.info.available:
            raise RuntimeError(f"agy binary not found: {self._bin}")

        if on_progress:
            on_progress("loading Antigravity context")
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

        if on_progress:
            on_progress("running agy")
        logger.info("Running agy adapter %s (skip_permissions=%s)", self.info.name, self._skip_permissions)
        rc, stdout, stderr = await _run_subprocess(
            cmd,
            cwd=self._workdir,
            stdin_text=None,
            timeout_sec=self._timeout_sec + 30,
        )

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
            f"Primary Hermes agent (default profile, daily-rotated '{config.hermes_session}' "
            "session). Best for shell/GitHub/network tasks, system checks, and remote fleet ops."
        ),
        hermes_bin=config.hermes_bin,
        profile=None,
        session_prefix=config.hermes_session,
        rotate_daily=True,
        workdir=config.workdir,
        run_budget_sec=config.hermes_run_budget_sec,
    )
    adapters[hermes_default.info.name] = hermes_default

    hermes_worker = HermesAdapter(
        name="hermes_worker",
        description=(
            "Fresh parallel Hermes agent (one-shot session). Used automatically when "
            "'hermes' is busy or for concurrent independent tasks."
        ),
        hermes_bin=config.hermes_bin,
        profile=None,
        session_prefix=None,
        rotate_daily=False,
        workdir=config.workdir,
        run_budget_sec=config.hermes_run_budget_sec,
    )
    adapters[hermes_worker.info.name] = hermes_worker

    if config.enable_doer:
        hermes_doer = HermesAdapter(
            name="hermes_doer",
            description=(
                f"Hermes 'doer' profile (daily-rotated '{config.hermes_doer_session}' session)."
            ),
            hermes_bin=config.hermes_bin,
            profile="doer",
            session_prefix=config.hermes_doer_session,
            rotate_daily=True,
            workdir=config.workdir,
            run_budget_sec=config.hermes_run_budget_sec,
        )
        adapters[hermes_doer.info.name] = hermes_doer

    if config.remote_ssh_host:
        remote_name = shlex.quote(config.remote_agent_name).strip("'")
        remote = RemoteHermesAdapter(
            name=remote_name,
            ssh_host=config.remote_ssh_host,
            remote_hermes_bin=config.remote_hermes_bin,
            timeout_sec=config.hermes_run_budget_sec,
        )
        adapters[remote.info.name] = remote

    if config.enable_agy:
        agy = AgyCliAdapter(
            name="agy",
            description="Antigravity agent (`agy` CLI) for local codebase analysis and Antigravity session history.",
            agy_bin=config.agy_bin,
            workdir=config.workdir,
            timeout_sec=config.agy_timeout_sec,
            effort=config.agy_effort,
            skip_permissions=config.agy_skip_permissions,
        )
        adapters[agy.info.name] = agy

    return adapters
