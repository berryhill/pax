from __future__ import annotations

import asyncio
import datetime
import json
import logging
import os
import re
import shutil
import signal
import subprocess
from abc import ABC, abstractmethod
from collections.abc import Callable
from dataclasses import dataclass

from .config import (
    BridgeConfig,
    LocalAgentSpec,
    SAFE_AGENT_IDENTIFIER_RE,
    merge_local_agent_specs,
    validate_agent_identifier,
)

logger = logging.getLogger(__name__)

ProgressCallback = Callable[[str], None]
ConversationIdCallback = Callable[[str], None]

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
    real_fallback = os.path.realpath(fallback) if fallback and os.path.isdir(fallback) else None
    if requested:
        raw = str(requested).strip()
        home = os.path.realpath(os.path.expanduser("~"))
        allowed_roots = [home]
        if real_fallback and real_fallback not in allowed_roots:
            allowed_roots.append(real_fallback)
        candidates = [
            os.path.expanduser(raw),
            os.path.join(home, "code", raw),
            os.path.join(home, raw),
        ]
        if real_fallback:
            candidates.append(os.path.join(real_fallback, raw))
        for cand in candidates:
            real = os.path.realpath(cand)
            if os.path.isdir(real) and any(
                real == root or real.startswith(root + os.sep) for root in allowed_roots
            ):
                return real
    if real_fallback:
        return real_fallback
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


def derive_task_title(prompt: str, max_chars: int = 72) -> str:
    """Extract a short, clean human-readable task title from a raw dispatch prompt."""
    base = (prompt or "").split("Prior conversation context", 1)[0]
    flat = " ".join(base.split()).strip()
    if not flat:
        return "Untitled session"
    if len(flat) <= max_chars:
        return flat
    cut = flat[: max_chars - 3].rsplit(" ", 1)[0].rstrip(" ,;:-")
    return f"{cut or flat[: max_chars - 3]}..."


def _extract_agy_result_payload(
    payload: dict,
    *,
    on_conversation_id: ConversationIdCallback | None = None,
    step_responses: dict[int, list[str]] | None = None,
) -> str:
    conv_id = payload.get("conversation_id") or payload.get("session_id")
    if isinstance(conv_id, str) and conv_id.strip() and on_conversation_id:
        safe_cid = _sanitize_conversation_id(conv_id)
        if safe_cid:
            on_conversation_id(safe_cid)
    if payload.get("error"):
        raise RuntimeError(f"agy error: {str(payload['error'])[:300]}")

    resp = payload.get("response")
    resp_text = resp.strip() if isinstance(resp, str) else ""

    # If stream-json captured multiple agent_response steps (e.g. an earlier
    # intermediate "Waiting for..." turn followed by the true final answer),
    # prefer the final non-empty response turn so callers don't mistake a
    # finished job for still-waiting.
    if step_responses:
        ordered = [
            "".join(chunks).strip()
            for _, chunks in sorted(step_responses.items())
            if "".join(chunks).strip()
        ]
        if len(ordered) >= 2:
            last_turn = ordered[-1]
            if len(last_turn) >= 40 or (resp_text and len(last_turn) >= len(resp_text) * 0.35):
                return last_turn

    if resp_text:
        return resp_text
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


def _parse_agy_json_output(
    raw: str,
    rc: int,
    stderr: str,
    *,
    on_conversation_id: ConversationIdCallback | None = None,
) -> str:
    stripped = raw.strip()
    if stripped:
        try:
            payload = json.loads(stripped)
            if isinstance(payload, dict):
                if payload.get("event") == "result" and isinstance(payload.get("result"), dict):
                    return _extract_agy_result_payload(
                        payload["result"],
                        on_conversation_id=on_conversation_id,
                    )
                return _extract_agy_result_payload(
                    payload,
                    on_conversation_id=on_conversation_id,
                )
        except json.JSONDecodeError:
            pass

    if rc != 0:
        detail = (stderr or stripped).strip()
        raise RuntimeError(f"agy exited with code {rc}: {detail[:300]}")

    return stripped


async def _exec_agy_stream(
    cmd: list[str],
    *,
    cwd: str | None = None,
    stdin_text: str | None = None,
    timeout_sec: int = 240,
    on_progress: ProgressCallback | None = None,
    on_conversation_id: ConversationIdCallback | None = None,
) -> str:
    """Execute `agy` with `--output-format stream-json` (falling back to plain JSON/text).

    Captures `conversation_id` immediately from the `init` event, streams real step
    progress updates, and isolates the final agent_response turn when intermediate
    progress text was emitted earlier in the run.
    """
    proc = await asyncio.create_subprocess_exec(
        *cmd,
        cwd=cwd if cwd and os.path.isdir(cwd) else None,
        stdin=asyncio.subprocess.PIPE if stdin_text is not None else asyncio.subprocess.DEVNULL,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
        start_new_session=True,
    )

    assert proc.stdout is not None
    assert proc.stderr is not None

    try:
        if stdin_text is not None and proc.stdin is not None:
            proc.stdin.write(stdin_text.encode("utf-8"))
            await proc.stdin.drain()
            proc.stdin.close()

        raw_lines: list[str] = []
        stream_events_seen = False
        final_result_payload: dict | None = None
        step_responses: dict[int, list[str]] = {}
        seen_conv_id: str | None = None
        last_step_label: tuple[int, str] | None = None

        def _record_conv(cid: object) -> None:
            nonlocal seen_conv_id
            if not isinstance(cid, str) or not cid.strip():
                return
            safe = _sanitize_conversation_id(cid)
            if safe and safe != seen_conv_id:
                seen_conv_id = safe
                if on_conversation_id:
                    on_conversation_id(safe)

        async def _read_stream() -> None:
            nonlocal stream_events_seen, final_result_payload, last_step_label
            while True:
                line_b = await proc.stdout.readline()
                if not line_b:
                    break
                line = line_b.decode("utf-8", errors="replace").strip()
                if not line:
                    continue
                raw_lines.append(line)
                try:
                    ev = json.loads(line)
                except json.JSONDecodeError:
                    continue
                if not isinstance(ev, dict):
                    continue
                ev_name = ev.get("event")
                if not ev_name:
                    _record_conv(ev.get("conversation_id") or ev.get("session_id"))
                    continue
                stream_events_seen = True
                if ev_name == "init":
                    _record_conv(ev.get("conversation_id"))
                    if on_progress:
                        on_progress("agy session started")
                elif ev_name == "step_update":
                    su = ev.get("step_update")
                    if not isinstance(su, dict):
                        continue
                    _record_conv(su.get("conversation_id"))
                    step_idx = su.get("step_index")
                    idx = int(step_idx) if isinstance(step_idx, int) else 0
                    step_type = str(su.get("step_type") or "").strip().lower()
                    delta = su.get("text_delta")
                    if step_type == "agent_response":
                        if isinstance(delta, str) and delta:
                            step_responses.setdefault(idx, []).append(delta)
                        label = (idx, "composing response")
                        if on_progress and label != last_step_label:
                            last_step_label = label
                            on_progress(f"step {idx}: composing response")
                    elif step_type and step_type != "user_input":
                        readable = step_type.replace("_", " ")
                        label = (idx, readable)
                        if on_progress and label != last_step_label:
                            last_step_label = label
                            on_progress(f"step {idx}: {readable}")
                elif ev_name == "result":
                    res = ev.get("result")
                    if isinstance(res, dict):
                        _record_conv(res.get("conversation_id"))
                        final_result_payload = res

        await asyncio.wait_for(_read_stream(), timeout=timeout_sec)
        stderr_b = await asyncio.wait_for(proc.stderr.read(), timeout=10)
        rc = await asyncio.wait_for(proc.wait(), timeout=10)
        stderr_txt = stderr_b.decode("utf-8", errors="replace")

        if final_result_payload is not None:
            return _extract_agy_result_payload(
                final_result_payload,
                on_conversation_id=on_conversation_id,
                step_responses=step_responses,
            )

        if stream_events_seen:
            if rc != 0:
                detail = (stderr_txt or "\n".join(raw_lines)).strip()
                raise RuntimeError(f"agy exited with code {rc}: {detail[:300]}")
            ordered = [
                "".join(chunks).strip()
                for _, chunks in sorted(step_responses.items())
                if "".join(chunks).strip()
            ]
            if ordered:
                return ordered[-1]
            return "Antigravity finished without returning a text response."

        return _parse_agy_json_output(
            "\n".join(raw_lines),
            rc,
            stderr_txt,
            on_conversation_id=on_conversation_id,
        )
    except (asyncio.CancelledError, asyncio.TimeoutError):
        await _terminate_process_group(proc)
        raise


def _slugify_branch_part(text: str, max_len: int = 32) -> str:
    cleaned = re.sub(r"[^a-z0-9]+", "-", (text or "").lower()).strip("-")
    if not cleaned:
        return "task"
    return cleaned[:max_len].rstrip("-") or "task"


async def create_git_worktree(
    repo_dir: str,
    handle: str,
    title: str,
) -> tuple[str, str]:
    """Create an isolated git worktree under `<repo>/.worktrees/` on branch `pax/<handle>-<slug>`.

    Returns (worktree_path, branch_name). Raises RuntimeError if `repo_dir` is not a git repo
    or worktree creation fails.
    """
    git_bin = shutil.which("git")
    if not git_bin:
        raise RuntimeError("git binary not found; cannot create isolated worktree.")

    rc, top_out, top_err = await _run_subprocess(
        [git_bin, "-C", repo_dir, "rev-parse", "--show-toplevel"],
        timeout_sec=10,
    )
    if rc != 0 or not top_out.strip():
        raise RuntimeError(
            f"Directory '{repo_dir}' is not a git repository: {(top_err or top_out).strip()[:200]}"
        )
    toplevel = os.path.realpath(top_out.strip())

    # If repo_dir is already inside a worktree under .worktrees/, resolve the main git common dir parent
    rc_common, common_out, _ = await _run_subprocess(
        [git_bin, "-C", toplevel, "rev-parse", "--git-common-dir"],
        timeout_sec=10,
    )
    if rc_common == 0 and common_out.strip():
        common_dir = common_out.strip()
        if not os.path.isabs(common_dir):
            common_dir = os.path.normpath(os.path.join(toplevel, common_dir))
        if os.path.basename(common_dir) == ".git":
            toplevel = os.path.realpath(os.path.dirname(common_dir))

    slug = f"{handle.lower()}-{_slugify_branch_part(title)}"
    worktrees_root = os.path.join(toplevel, ".worktrees")
    os.makedirs(worktrees_root, exist_ok=True)
    wt_path = os.path.join(worktrees_root, slug)
    branch = f"pax/{slug}"

    # Ensure unique path/branch if a prior worktree with the same slug exists
    suffix = 1
    while os.path.exists(wt_path):
        suffix += 1
        wt_path = os.path.join(worktrees_root, f"{slug}-{suffix}")
        branch = f"pax/{slug}-{suffix}"

    # Ensure .worktrees/ is excluded locally even in repos without it in .gitignore
    exclude_path = os.path.join(toplevel, ".git", "info", "exclude")
    try:
        if os.path.isfile(exclude_path):
            with open(exclude_path, "r+", encoding="utf-8") as fh:
                existing = fh.read()
                if ".worktrees/" not in existing.splitlines():
                    if existing and not existing.endswith("\n"):
                        fh.write("\n")
                    fh.write(".worktrees/\n")
    except OSError:
        pass

    rc_add, add_out, add_err = await _run_subprocess(
        [git_bin, "-C", toplevel, "worktree", "add", "-b", branch, wt_path, "HEAD"],
        timeout_sec=20,
    )
    if rc_add != 0:
        detail = (add_err or add_out).strip()
        raise RuntimeError(f"Failed to create git worktree: {detail[:240]}")
    return wt_path, branch


async def list_local_agy_conversations(
    agy_bin: str = "agy",
    limit: int = 12,
) -> list[dict]:
    """Read local saved Antigravity CLI conversations via `agy conversations list`."""
    resolved = shutil.which(agy_bin)
    if not resolved:
        return []
    try:
        rc, stdout, _ = await _run_subprocess(
            [resolved, "conversations", "list", "--limit", str(max(1, min(50, limit)))],
            timeout_sec=5,
        )
    except Exception:
        return []
    if rc != 0 or not stdout.strip():
        return []

    rows: list[dict] = []
    line_re = re.compile(
        r"^([0-9a-fA-F-]{8,})\s+(\S+\s+\S+)\s+(\d{4}-\d{2}-\d{2}\s+\d{2}:\d{2})\s+(\S+)\s+(.*)$"
    )
    for line in stdout.splitlines():
        m = line_re.match(line.strip())
        if not m:
            continue
        rows.append(
            {
                "conversation_id": m.group(1),
                "size": m.group(2),
                "modified": m.group(3),
                "status": m.group(4),
                "title": m.group(5).strip(),
            }
        )
    return rows


@dataclass(frozen=True)
class AgentInfo:
    name: str
    kind: str
    description: str
    available: bool
    aliases: tuple[str, ...] = ()
    profile: str | None = None
    requires_approval: bool = False
    gateway_only: bool = False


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
        on_conversation_id: ConversationIdCallback | None = None,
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


async def _exec_hermes_stream(
    cmd: list[str],
    *,
    stdin_text: str,
    cwd: str | None = None,
    timeout_sec: int = 240,
    on_progress: ProgressCallback | None = None,
    error_prefix: str = "Hermes",
) -> str:
    """Execute a local Hermes CLI command with stream-json progress parsing."""
    proc = await asyncio.create_subprocess_exec(
        *cmd,
        cwd=cwd if cwd and os.path.isdir(cwd) else None,
        stdin=asyncio.subprocess.PIPE,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
        start_new_session=True,
    )

    assert proc.stdin is not None
    assert proc.stdout is not None
    assert proc.stderr is not None

    try:
        proc.stdin.write(stdin_text.encode("utf-8"))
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

        await asyncio.wait_for(_read_stream(), timeout=timeout_sec)
        stderr_b = await asyncio.wait_for(proc.stderr.read(), timeout=10)
        rc = await asyncio.wait_for(proc.wait(), timeout=10)

        if result_error:
            raise RuntimeError(f"{error_prefix} error: {result_error[:300]}")
        if rc != 0:
            stderr_txt = stderr_b.decode("utf-8", errors="replace").strip()
            detail = stderr_txt or " ".join(raw_fallback_lines)
            raise RuntimeError(f"{error_prefix} exited with code {rc}: {detail[:300]}")

        if result_text:
            return result_text
        joined = "".join(text_parts).strip()
        if joined:
            return joined
        return "\n".join(raw_fallback_lines).strip()
    except (asyncio.CancelledError, asyncio.TimeoutError):
        await _terminate_process_group(proc)
        raise


class HermesAdapter(AgentAdapter):
    """Runs local Hermes Agent non-interactively with stream-json live step progress."""

    def __init__(
        self,
        *,
        name: str,
        description: str | None = None,
        hermes_bin: str = "hermes",
        profile: str | None = None,
        aliases: tuple[str, ...] = (),
        session_prefix: str | None = None,
        rotate_daily: bool = True,
        workdir: str | None = None,
        run_budget_sec: int = 240,
        timeout_sec: int | None = None,
        requires_approval: bool = False,
        gateway_only: bool = False,
    ) -> None:
        clean_name = validate_agent_identifier(name, kind="agent name")
        clean_profile = (
            validate_agent_identifier(profile, kind="Hermes profile")
            if profile not in (None, "")
            else None
        )
        clean_session = (
            validate_agent_identifier(session_prefix, kind="session prefix")
            if session_prefix not in (None, "")
            else None
        )
        clean_aliases = tuple(
            dict.fromkeys(
                validate_agent_identifier(a, kind="agent alias").lower()
                for a in aliases
                if str(a).strip() and str(a).strip().lower() != clean_name.lower()
            )
        )

        resolved = shutil.which(hermes_bin)
        self._bin = resolved or hermes_bin
        self._profile = clean_profile
        self._session_prefix = clean_session
        self._rotate_daily = rotate_daily
        self._workdir = (workdir or "").strip() or None
        effective_budget = timeout_sec if timeout_sec is not None else run_budget_sec
        self._run_budget_sec = effective_budget
        self._timeout_sec = effective_budget
        self._session_lock = asyncio.Lock() if clean_session else None

        if description:
            desc = description.strip()
        elif clean_profile:
            desc = f"Local Hermes specialist profile '{clean_profile}'."
        else:
            desc = "Local Hermes agent."
        if requires_approval and "approval" not in desc.lower():
            desc += " (manual approval mode)"
        if gateway_only and "gateway" not in desc.lower():
            desc += " (gateway-only)"

        self.info = AgentInfo(
            name=clean_name,
            kind="hermes",
            description=desc,
            available=bool(resolved is not None and not gateway_only),
            aliases=clean_aliases,
            profile=clean_profile,
            requires_approval=requires_approval,
            gateway_only=gateway_only,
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

    def build_local_cmd(
        self,
        *,
        skills: list[str] | None = None,
        workdir: str | None = None,
    ) -> tuple[list[str], str | None]:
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
        return cmd, effective_workdir

    async def run(
        self,
        prompt: str,
        on_progress: ProgressCallback | None = None,
        skills: list[str] | None = None,
        workdir: str | None = None,
        conversation_id: str | None = None,
        on_conversation_id: ConversationIdCallback | None = None,
    ) -> str:
        if self.info.gateway_only:
            raise RuntimeError(
                f"Agent '{self.info.name}' is marked gateway_only; route through the gateway agent instead."
            )
        if not self.info.available:
            raise RuntimeError(f"Hermes binary not found: {self._bin}")

        session_name = self._effective_session_name()
        if session_name and on_conversation_id:
            on_conversation_id(session_name)
        cmd, effective_workdir = self.build_local_cmd(skills=skills, workdir=workdir)
        voice_prompt = _VOICE_HERMES_PREAMBLE + prompt

        async def _exec_stream() -> str:
            logger.info(
                "Running local Hermes adapter %s (profile=%s, session=%s)",
                self.info.name,
                self._profile or "default",
                session_name or "oneshot",
            )
            if on_progress:
                on_progress(f"starting {self.info.name}")
            return await _exec_hermes_stream(
                cmd,
                stdin_text=voice_prompt,
                cwd=effective_workdir,
                timeout_sec=self._run_budget_sec + 30,
                on_progress=on_progress,
                error_prefix=f"Hermes ({self.info.name})",
            )

        if self._session_lock is not None:
            async with self._session_lock:
                return await _exec_stream()
        return await _exec_stream()


_SAFE_AGY_AGENT_RE = re.compile(r"^[A-Za-z0-9._-]{1,64}$")


def _sanitize_agy_agent(agent: str | None) -> str:
    val = (agent or "").strip()
    if val and _SAFE_AGY_AGENT_RE.match(val):
        return val
    return ""


class AgyCliAdapter(AgentAdapter):
    """Runs local Antigravity CLI (`agy -p`) non-interactively with stream-json progress and session capture."""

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
        agent: str = "",
        aliases: tuple[str, ...] = (),
        requires_approval: bool = False,
        skill_loader: Callable[[str], dict] | None = None,
    ) -> None:
        clean_name = validate_agent_identifier(name, kind="agent name")
        default_aliases = ("antigravity", "aggy", "adji", "aji", "edgy") if clean_name.lower() == "agy" else ()
        clean_aliases = tuple(
            dict.fromkeys(
                [
                    *default_aliases,
                    *(
                        validate_agent_identifier(a, kind="agent alias").lower()
                        for a in aliases
                        if str(a).strip() and str(a).strip().lower() != clean_name.lower()
                    ),
                ]
            )
        )
        resolved = shutil.which(agy_bin)
        self._bin = resolved or agy_bin
        self._workdir = workdir
        self._timeout_sec = timeout_sec
        self._effort = effort
        self._skip_permissions = skip_permissions
        self._agent = _sanitize_agy_agent(agent)
        self._skill_loader = skill_loader
        self._active_runs = 0
        desc = description.strip() or "Local Antigravity coding and research agent (`agy` CLI)."
        if requires_approval and "approval" not in desc.lower():
            desc += " (manual approval mode)"
        self.info = AgentInfo(
            name=clean_name,
            kind="agy",
            description=desc,
            available=resolved is not None,
            aliases=clean_aliases,
            requires_approval=requires_approval,
        )

    @property
    def is_busy(self) -> bool:
        return self._active_runs > 0

    def resolve_workdir(self, workdir: str | None = None) -> str | None:
        return _resolve_local_workdir(workdir, self._workdir)

    async def run(
        self,
        prompt: str,
        on_progress: ProgressCallback | None = None,
        skills: list[str] | None = None,
        workdir: str | None = None,
        conversation_id: str | None = None,
        on_conversation_id: ConversationIdCallback | None = None,
    ) -> str:
        if not self.info.available:
            raise RuntimeError(f"agy binary not found: {self._bin}")

        if on_progress:
            on_progress("loading Antigravity context")

        effective_workdir = _resolve_local_workdir(workdir, self._workdir)
        safe_conv_id = _sanitize_conversation_id(conversation_id)
        skills_ctx = _format_skills_context(skills, self._skill_loader)
        task_title = derive_task_title(prompt, max_chars=72)

        context_parts = [f"[Task: {task_title}]"]
        if self._skip_permissions:
            context_parts.append(
                "You are executing a live voice-dispatched task via Antigravity CLI on this machine. "
                "You have full tool, shell, git, gh, and file-edit permissions: actually carry out "
                "the requested task (don't just describe a plan unless asked for a plan). "
                "For any code change, ship end-to-end: run tests, commit in your worktree, push, "
                "open a Pull Request with a concise verification report, merge to main once clean/green, "
                "clean up the worktree, and verify live service or build state — never stop at an unpushed branch. "
                "Complete all tool calls, subagents, and verification before emitting your final answer — "
                "never end your turn early saying you are waiting for background work. "
                "When finished, reply concisely in 2-5 plain spoken sentences (no markdown, code fences, "
                "or raw paths) summarizing exactly what you did, verification results, and any PR/merge/issue status."
            )
        else:
            context_parts.extend(
                [
                    "You are answering a live voice request via headless CLI. "
                    "Respond quickly and concisely in 2-4 plain spoken sentences (no markdown).",
                    "Note: Shell/Bash commands require interactive approval and will be denied in this "
                    "headless mode — never call Bash; only use read-only file tools if truly needed.",
                ]
            )

        if skills_ctx:
            context_parts.append(f"Preloaded skills:\n{skills_ctx}")

        context_parts.append(f"User request: {prompt}")
        full_prompt = "\n\n".join(context_parts)

        cmd = [
            self._bin,
            "--output-format",
            "stream-json",
            "--print-timeout",
            f"{self._timeout_sec}s",
        ]
        if not self._skip_permissions:
            cmd.append("--disable-slash-commands")
        if self._effort:
            cmd.extend(["--effort", self._effort])
        if self._agent:
            cmd.extend(["--agent", self._agent])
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
        self._active_runs += 1
        try:
            return await _exec_agy_stream(
                cmd,
                cwd=effective_workdir,
                stdin_text=None,
                timeout_sec=self._timeout_sec + 30,
                on_progress=on_progress,
                on_conversation_id=on_conversation_id,
            )
        finally:
            self._active_runs = max(0, self._active_runs - 1)


_PROFILE_LIST_IGNORED = frozenset({"default", "name", "profile", "profiles", "active", "none"})


def parse_hermes_profile_list(output: str) -> list[str]:
    """Parse profile names from `hermes profile list` (JSON or plain text output)."""
    text = (output or "").strip()
    if not text:
        return []

    raw_names: list[str] = []
    try:
        parsed = json.loads(text)
    except json.JSONDecodeError:
        parsed = None

    if isinstance(parsed, list):
        for item in parsed:
            if isinstance(item, str):
                raw_names.append(item)
            elif isinstance(item, dict):
                val = item.get("name") or item.get("profile")
                if isinstance(val, str):
                    raw_names.append(val)
    elif isinstance(parsed, dict) and isinstance(parsed.get("profiles"), list):
        for item in parsed["profiles"]:
            if isinstance(item, str):
                raw_names.append(item)
            elif isinstance(item, dict):
                val = item.get("name") or item.get("profile")
                if isinstance(val, str):
                    raw_names.append(val)
    else:
        for line in text.splitlines():
            cleaned = line.strip().lstrip("*-•>").strip()
            if not cleaned or cleaned.startswith(("#", "-", "=", "─")):
                continue
            token = cleaned.split()[0].strip(",:")
            raw_names.append(token)

    result: list[str] = []
    seen: set[str] = set()
    for candidate in raw_names:
        val = candidate.strip()
        lower = val.lower()
        if not val or lower in _PROFILE_LIST_IGNORED or lower in seen:
            continue
        if SAFE_AGENT_IDENTIFIER_RE.match(val):
            seen.add(lower)
            result.append(val)
    return result


def discover_local_hermes_profiles(
    hermes_bin: str = "hermes",
    *,
    timeout_sec: int = 8,
) -> tuple[LocalAgentSpec, ...]:
    """Discover local Hermes profiles via `<hermes_bin> profile list` (zero SSH)."""
    resolved = shutil.which(hermes_bin)
    if not resolved:
        return ()

    cmd = [resolved, "profile", "list"]
    try:
        proc = subprocess.run(
            cmd,
            capture_output=True,
            text=True,
            timeout=timeout_sec,
            check=False,
        )
    except Exception as exc:
        logger.warning("Local Hermes profile discovery failed: %s", exc)
        return ()

    if proc.returncode != 0:
        logger.warning(
            "Local Hermes profile discovery exited %d: %s",
            proc.returncode,
            (proc.stderr or proc.stdout).strip()[:200],
        )
        return ()

    profiles = parse_hermes_profile_list(proc.stdout)
    specs = tuple(
        LocalAgentSpec(
            name=prof,
            kind="hermes",
            profile=prof,
        )
        for prof in profiles
    )
    return merge_local_agent_specs(specs)


def build_default_registry(
    config: BridgeConfig,
    skill_loader: Callable[[str], dict] | None = None,
    discovered_local_agents: tuple[LocalAgentSpec, ...] = (),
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
            agent=config.agy_agent,
            skill_loader=skill_loader,
        )
        adapters[agy.info.name] = agy

    explicit_local_names = {spec.name.lower() for spec in config.local_agents}
    existing_names = {k.lower() for k in adapters}
    existing_profiles = {
        a.info.profile.lower() for a in adapters.values() if a.info.profile
    }
    local_specs = merge_local_agent_specs(config.local_agents, discovered_local_agents)

    for spec in local_specs:
        key = spec.name.lower()
        if key in existing_names:
            continue
        if (
            key not in explicit_local_names
            and spec.profile
            and spec.profile.lower() in existing_profiles
        ):
            continue
        try:
            if spec.kind == "agy":
                skip_perms = (
                    config.agy_skip_permissions
                    if spec.skip_permissions is None
                    else spec.skip_permissions
                )
                specialist_agy = AgyCliAdapter(
                    name=spec.name,
                    description=spec.description
                    or (
                        f"Local Antigravity specialist agent '{spec.name}' (`agy` CLI)."
                    ),
                    agy_bin=config.agy_bin,
                    workdir=spec.workdir or config.workdir,
                    timeout_sec=spec.timeout_sec or config.agy_timeout_sec,
                    effort=spec.effort or config.agy_effort,
                    skip_permissions=skip_perms,
                    agent=spec.agy_agent or config.agy_agent,
                    aliases=spec.aliases,
                    requires_approval=spec.requires_approval,
                    skill_loader=skill_loader,
                )
                adapters[specialist_agy.info.name] = specialist_agy
            else:
                specialist_hermes = HermesAdapter(
                    name=spec.name,
                    description=spec.description or None,
                    hermes_bin=config.hermes_bin,
                    profile=spec.profile,
                    aliases=spec.aliases,
                    workdir=spec.workdir or config.workdir,
                    session_prefix=spec.session_prefix,
                    rotate_daily=spec.rotate_daily,
                    requires_approval=spec.requires_approval,
                    gateway_only=spec.gateway_only,
                    run_budget_sec=spec.timeout_sec or config.hermes_run_budget_sec,
                )
                adapters[specialist_hermes.info.name] = specialist_hermes
            existing_names.add(key)
        except ValueError as exc:
            logger.warning("Skipping invalid local agent spec %r: %s", spec.name, exc)
            continue

    return adapters
