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
_SAFE_CONVO_ID_RE = re.compile(r"^[A-Za-z0-9_-]{6,80}$")
_SAFE_REMOTE_DIR_RE = re.compile(r"^[A-Za-z0-9._/~-]{1,200}$")


def _sanitize_skills(skills: list[str] | None) -> list[str]:
    if not skills:
        return []
    clean: list[str] = []
    for s in skills:
        val = str(s).strip()
        if val and _SAFE_SKILL_RE.match(val):
            clean.append(val)
    return clean


def _sanitize_conversation_id(conversation_id: str | None) -> str | None:
    if not conversation_id:
        return None
    val = str(conversation_id).strip()
    return val if _SAFE_CONVO_ID_RE.match(val) else None


def _resolve_local_workdir(requested: str | None, fallback: str | None) -> str | None:
    if requested:
        raw = str(requested).strip()
        home = os.path.realpath(os.path.expanduser("~"))
        candidates = [
            os.path.expanduser(raw),
            os.path.join(home, "code", raw),
            os.path.join(home, raw),
        ]
        for cand in candidates:
            real = os.path.realpath(cand)
            if (real == home or real.startswith(home + os.sep)) and os.path.isdir(real):
                return real
    if fallback and os.path.isdir(fallback):
        return fallback
    return None


def _format_skills_context(
    skills: list[str] | None,
    skill_loader: Callable[[str], dict] | None,
) -> str:
    safe_skills = _sanitize_skills(skills)
    if not safe_skills:
        return ""
    if skill_loader is None:
        return f"Requested skills to follow if available: {', '.join(safe_skills)}"
    blocks: list[str] = []
    for skill_name in safe_skills[:3]:
        try:
            loaded = skill_loader(skill_name)
        except Exception:
            loaded = {}
        if loaded.get("found") and loaded.get("instructions"):
            instr = str(loaded["instructions"]).strip()[:3200]
            blocks.append(f"### Skill: {loaded.get('name', skill_name)}\n{instr}")
        else:
            blocks.append(f"### Skill requested: {skill_name} (not found locally)")
    return "\n\n".join(blocks)


def _parse_agy_json_output(raw: str, rc: int, stderr: str) -> str:
    stripped = raw.strip()
    if stripped:
        try:
            payload = json.loads(stripped)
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
        detail = (stderr or stripped).strip()
        raise RuntimeError(f"agy exited with code {rc}: {detail[:300]}")

    return stripped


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
        workdir: str | None = None,
        conversation_id: str | None = None,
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
        workdir: str | None = None,
        conversation_id: str | None = None,
    ) -> str:
        if not self.info.available:
            raise RuntimeError(f"Hermes binary not found: {self._bin}")

        session_name = self._effective_session_name()
        safe_skills = _sanitize_skills(skills)
        effective_workdir = _resolve_local_workdir(workdir, self._workdir)
        cmd: list[str] = [self._bin]
        if self._profile:
            cmd.extend(["-p", self._profile])
        cmd.extend(["chat", "-Q", "--query-file", "-", "--format", "stream-json"])
        if effective_workdir:
            cmd.extend(["--in", effective_workdir])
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
                cwd=effective_workdir,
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
        workdir: str | None = None,
        conversation_id: str | None = None,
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
        skill_loader: Callable[[str], dict] | None = None,
    ) -> None:
        resolved = shutil.which(agy_bin)
        self._bin = resolved or agy_bin
        self._workdir = workdir
        self._timeout_sec = timeout_sec
        self._effort = effort
        self._skip_permissions = skip_permissions
        self._skill_loader = skill_loader
        self.info = AgentInfo(
            name=name,
            kind="agy",
            description=description,
            available=resolved is not None,
        )

    async def run(
        self,
        prompt: str,
        on_progress: ProgressCallback | None = None,
        skills: list[str] | None = None,
        workdir: str | None = None,
        conversation_id: str | None = None,
    ) -> str:
        if not self.info.available:
            raise RuntimeError(f"agy binary not found: {self._bin}")

        if on_progress:
            on_progress("loading Antigravity context")

        effective_workdir = _resolve_local_workdir(workdir, self._workdir)
        safe_conv_id = _sanitize_conversation_id(conversation_id)
        skills_ctx = _format_skills_context(skills, self._skill_loader)

        if self._skip_permissions:
            context_parts = [
                "You are executing a live voice-dispatched task via Antigravity CLI on this machine. "
                "You have full tool, shell, git, gh, and file-edit permissions: actually carry out "
                "the requested task (don't just describe a plan unless asked for a plan). "
                "When finished, reply concisely in 2-5 plain spoken sentences (no markdown, code fences, "
                "or raw paths) summarizing exactly what you did, verification results, and any PR/commit/issue status."
            ]
        else:
            context_parts = [
                "You are answering a live voice request via headless CLI. "
                "Respond quickly and concisely in 2-4 plain spoken sentences (no markdown).",
                "Note: Shell/Bash commands require interactive approval and will be denied in this "
                "headless mode — never call Bash; only use read-only file tools if truly needed.",
            ]

        if skills_ctx:
            context_parts.append(f"Preloaded skills:\n{skills_ctx}")

        context_parts.append(f"User request: {prompt}")
        full_prompt = "\n\n".join(context_parts)

        cmd = [
            self._bin,
            "--output-format",
            "json",
            "--print-timeout",
            f"{self._timeout_sec}s",
        ]
        if not self._skip_permissions:
            cmd.append("--disable-slash-commands")
        if self._effort:
            cmd.extend(["--effort", self._effort])
        if self._skip_permissions:
            cmd.append("--dangerously-skip-permissions")
        if safe_conv_id:
            cmd.extend(["--resume", safe_conv_id])
        cmd.append(f"-p={full_prompt}")

        if on_progress:
            on_progress("running agy")
        logger.info(
            "Running agy adapter %s (cwd=%s, skip_permissions=%s, resume=%s)",
            self.info.name,
            effective_workdir,
            self._skip_permissions,
            bool(safe_conv_id),
        )
        rc, stdout, stderr = await _run_subprocess(
            cmd,
            cwd=effective_workdir,
            stdin_text=None,
            timeout_sec=self._timeout_sec + 30,
        )
        return _parse_agy_json_output(stdout, rc, stderr)


class RemoteAgyAdapter(AgentAdapter):
    """Direct SSH adapter to run Antigravity CLI (`agy`) on a remote workstation without a Hermes hop."""

    def __init__(
        self,
        *,
        name: str = "agy_workstation",
        ssh_host: str,
        remote_agy_bin: str = "~/.local/bin/agy",
        default_workdir: str = "",
        timeout_sec: int = 300,
        effort: str = "medium",
        skip_permissions: bool = False,
        skill_loader: Callable[[str], dict] | None = None,
    ) -> None:
        ssh_bin = shutil.which("ssh")
        self._ssh_bin = ssh_bin or "ssh"
        self._ssh_host = ssh_host
        self._remote_bin = remote_agy_bin
        self._default_workdir = default_workdir.strip()
        self._timeout_sec = timeout_sec
        self._effort = effort
        self._skip_permissions = skip_permissions
        self._skill_loader = skill_loader
        mode_note = (
            "full autonomous coding, git/gh, and shell execution"
            if skip_permissions
            else "read-only codebase analysis"
        )
        self.info = AgentInfo(
            name=name,
            kind="remote_agy",
            description=(
                f"Direct remote Antigravity (`agy` CLI) over SSH ({mode_note}, "
                "no Hermes middleman)."
            ),
            available=bool(ssh_bin and ssh_host and remote_agy_bin),
        )

    def _safe_cd_prefix(self, requested: str | None) -> str:
        raw = (requested or self._default_workdir or "").strip()
        if not raw or not _SAFE_REMOTE_DIR_RE.match(raw):
            return ""
        if raw == "~":
            return 'cd "$HOME" && '
        if raw.startswith("~/"):
            target = f'"$HOME"/{shlex.quote(raw[2:])}'
            return f'if [ -d {target} ]; then cd {target}; fi && '
        quoted = shlex.quote(raw)
        return f'if [ -d {quoted} ]; then cd {quoted}; fi && '

    async def run(
        self,
        prompt: str,
        on_progress: ProgressCallback | None = None,
        skills: list[str] | None = None,
        workdir: str | None = None,
        conversation_id: str | None = None,
    ) -> str:
        if not self.info.available:
            raise RuntimeError("Remote SSH agy adapter is not configured")
        if on_progress:
            on_progress(f"connecting to {self.info.name}")

        safe_conv_id = _sanitize_conversation_id(conversation_id)
        skills_ctx = _format_skills_context(skills, self._skill_loader)

        if self._skip_permissions:
            context_parts = [
                "You are executing a live voice-dispatched task via Antigravity CLI on this workstation. "
                "You have full tool, shell, git, gh, and file-edit permissions: actually carry out "
                "the requested task (don't just describe a plan unless asked for a plan). "
                "When finished, reply concisely in 2-5 plain spoken sentences (no markdown, code fences, "
                "or raw paths) summarizing exactly what you did and any PR/commit/issue status."
            ]
        else:
            context_parts = [
                "You are answering a live voice request via headless CLI on this workstation. "
                "Respond concisely in 2-4 plain spoken sentences (no markdown)."
            ]

        if skills_ctx:
            context_parts.append(f"Preloaded skills:\n{skills_ctx}")
        context_parts.append(f"User request: {prompt}")
        full_prompt = "\n\n".join(context_parts)

        flags = [
            "--output-format",
            "json",
            "--print-timeout",
            f"{self._timeout_sec}s",
        ]
        if not self._skip_permissions:
            flags.append("--disable-slash-commands")
        if self._effort:
            flags.extend(["--effort", shlex.quote(self._effort)])
        if self._skip_permissions:
            flags.append("--dangerously-skip-permissions")
        if safe_conv_id:
            flags.extend(["--resume", shlex.quote(safe_conv_id)])

        cd_prefix = self._safe_cd_prefix(workdir)
        remote_script = (
            f'{cd_prefix}PROMPT="$(cat)" && '
            f'{self._remote_bin} {" ".join(flags)} -p="$PROMPT"'
        )
        cmd = [
            self._ssh_bin,
            "-o",
            "BatchMode=yes",
            "-o",
            "ConnectTimeout=10",
            self._ssh_host,
            remote_script,
        ]
        logger.info("Running RemoteAgyAdapter %s via SSH (skip_permissions=%s)", self.info.name, self._skip_permissions)
        rc, stdout, stderr = await _run_subprocess(
            cmd,
            stdin_text=full_prompt,
            timeout_sec=self._timeout_sec + 30,
        )
        return _parse_agy_json_output(stdout, rc, stderr)


def build_default_registry(
    config: BridgeConfig,
    skill_loader: Callable[[str], dict] | None = None,
) -> dict[str, AgentAdapter]:
    adapters: dict[str, AgentAdapter] = {}

    hermes_default = HermesAdapter(
        name="hermes",
        description=(
            f"Primary local Hermes agent (default profile, daily-rotated '{config.hermes_session}' "
            "session). Great for local shell/system checks, GitHub CLI, and Hermes workflows."
        ),
        hermes_bin=config.hermes_bin,
        profile=None,
        session_prefix=config.hermes_session,
        rotate_daily=config.hermes_rotate_daily,
        workdir=config.workdir,
        run_budget_sec=config.hermes_run_budget_sec,
    )
    adapters[hermes_default.info.name] = hermes_default

    hermes_worker = HermesAdapter(
        name="hermes_worker",
        description=(
            "Fresh parallel local Hermes agent (one-shot session). Used automatically when "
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
                f"Local Hermes 'doer' profile (daily-rotated '{config.hermes_doer_session}' session)."
            ),
            hermes_bin=config.hermes_bin,
            profile="doer",
            session_prefix=config.hermes_doer_session,
            rotate_daily=config.hermes_rotate_daily,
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
        agy_desc = (
            "Local Antigravity coding agent (`agy` CLI) with full autonomous execution "
            "(code edits, GitHub issues/PRs via gh, tests, git, and session history)."
            if config.agy_skip_permissions
            else "Local Antigravity agent (`agy` CLI) for read-only codebase analysis."
        )
        agy = AgyCliAdapter(
            name="agy",
            description=agy_desc,
            agy_bin=config.agy_bin,
            workdir=config.workdir,
            timeout_sec=config.agy_timeout_sec,
            effort=config.agy_effort,
            skip_permissions=config.agy_skip_permissions,
            skill_loader=skill_loader,
        )
        adapters[agy.info.name] = agy

    if config.remote_ssh_host and config.remote_agy_bin:
        remote_agy_name = shlex.quote(config.remote_agy_name).strip("'")
        remote_agy = RemoteAgyAdapter(
            name=remote_agy_name,
            ssh_host=config.remote_ssh_host,
            remote_agy_bin=config.remote_agy_bin,
            default_workdir=config.remote_agy_workdir,
            timeout_sec=config.agy_timeout_sec,
            effort=config.agy_effort,
            skip_permissions=config.remote_agy_skip_permissions,
            skill_loader=skill_loader,
        )
        adapters[remote_agy.info.name] = remote_agy

    return adapters
