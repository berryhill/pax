"""Safe self-update engine, version/git metadata, and extension reload coordination for Pax Bridge."""

from __future__ import annotations

import asyncio
import json
import logging
import os
import re
import shutil
import signal
import subprocess
import sys
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Awaitable, Callable, Literal

from . import REPO_ROOT, get_bridge_version
from .config import is_termux

logger = logging.getLogger(__name__)

DEFAULT_CACHE_TTL_SEC = 300.0
DEFAULT_RESTART_DELAY_SEC = 0.3
GIT_CMD_TIMEOUT_SEC = 60.0
DEP_SYNC_TIMEOUT_SEC = 300.0
SMOKE_TEST_TIMEOUT_SEC = 30.0
LOCAL_META_CACHE_TTL_SEC = 2.0

RELEASE_TAG_RE = re.compile(r"^v([0-9]+)\.([0-9]+)\.([0-9]+)$")
SEMVER_RE = re.compile(r"^v?([0-9]+)\.([0-9]+)\.([0-9]+)$")
VALID_CHANNELS = ("main", "stable")


class UpdateValidationError(ValueError):
    """Raised when update parameters (target ref or channel) fail strict validation."""


@dataclass(frozen=True)
class CommandResult:
    returncode: int
    stdout: str
    stderr: str


CommandRunner = Callable[[list[str], Path, float], Awaitable[CommandResult]]


def parse_semver(raw: str | None) -> tuple[int, int, int] | None:
    if not raw:
        return None
    m = SEMVER_RE.match(str(raw).strip())
    if not m:
        return None
    return int(m.group(1)), int(m.group(2)), int(m.group(3))


def validate_channel(channel: str | None, *, default: str = "main") -> Literal["main", "stable"]:
    raw = (channel or default or "main").strip().lower()
    if raw not in VALID_CHANNELS:
        raise UpdateValidationError(
            f"Invalid update channel {channel!r}. Expected one of {list(VALID_CHANNELS)}."
        )
    return raw  # type: ignore[return-value]


def validate_update_target(
    target: str | None,
    channel: str = "main",
) -> tuple[Literal["main", "stable", "tag"], str | None]:
    """Strictly validate an update target.

    Permits only:
    - None / blank -> defaults to configured channel ('origin/main' or latest 'v*.*.*' tag)
    - 'main' or 'origin/main'
    - Validated release tags matching ^v\\d+\\.\\d+\\.\\d+$

    Rejects arbitrary URLs, commit SHAs, branch paths, or shell metacharacters.
    """
    eff_channel = validate_channel(channel)
    if target is None or not str(target).strip():
        if eff_channel == "main":
            return "main", "origin/main"
        return "stable", None

    cleaned = str(target).strip()
    if cleaned in ("main", "origin/main"):
        return "main", "origin/main"

    if RELEASE_TAG_RE.match(cleaned):
        return "tag", cleaned

    raise UpdateValidationError(
        f"Invalid update target {target!r}. Only 'main', 'origin/main', or validated release tags "
        "matching vMAJOR.MINOR.PATCH are allowed."
    )


def detect_install_mode(repo_root: Path | None = None) -> Literal["git", "package"]:
    root = repo_root or REPO_ROOT
    return "git" if (root / ".git").exists() else "package"


def detect_supervisor(termux_mode: bool | None = None) -> Literal["systemd", "termux-runit", "standalone"]:
    in_termux = is_termux() if termux_mode is None else bool(termux_mode)
    if in_termux:
        if os.environ.get("SVDIR"):
            return "termux-runit"
        prefix = os.environ.get("PREFIX", "")
        if prefix and (Path(prefix) / "var" / "service" / "pax-bridge").is_dir():
            return "termux-runit"
        try:
            ppid = os.getppid()
            comm = Path(f"/proc/{ppid}/comm").read_text(encoding="utf-8").strip()
            if comm == "runsv":
                return "termux-runit"
        except OSError:
            pass
    if (
        os.environ.get("INVOCATION_ID")
        or os.environ.get("SYSTEMD_EXEC_PID")
        or os.environ.get("NOTIFY_SOCKET")
    ):
        return "systemd"
    return "standalone"


def read_extension_manifest(repo_root: Path | None = None) -> dict[str, Any]:
    root = repo_root or REPO_ROOT
    manifest_path = root / "browser-extension" / "extension" / "manifest.json"
    if not manifest_path.is_file():
        return {}
    try:
        data = json.loads(manifest_path.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else {}
    except Exception:
        return {}


def _manifest_permissions(manifest: dict[str, Any]) -> tuple[set[str], set[str]]:
    perms = {str(p) for p in (manifest.get("permissions") or []) if isinstance(p, str)}
    host_perms = {str(p) for p in (manifest.get("host_permissions") or []) if isinstance(p, str)}
    return perms, host_perms


def extract_connected_extensions(browser_hub: Any | None) -> list[dict[str, Any]]:
    if browser_hub is None:
        return []
    try:
        clients = browser_hub.list_clients()
    except Exception:
        return []
    result: list[dict[str, Any]] = []
    for client in clients:
        if not isinstance(client, dict):
            continue
        meta = client.get("meta") if isinstance(client.get("meta"), dict) else {}
        result.append(
            {
                "clientId": str(client.get("clientId") or ""),
                "extensionVersion": str(meta.get("extensionVersion") or "unknown"),
            }
        )
    return result


async def default_run_cmd(argv: list[str], cwd: Path, timeout_sec: float) -> CommandResult:
    proc = await asyncio.create_subprocess_exec(
        *argv,
        cwd=str(cwd),
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
    )
    try:
        stdout_b, stderr_b = await asyncio.wait_for(proc.communicate(), timeout=timeout_sec)
    except asyncio.TimeoutError:
        proc.kill()
        await proc.communicate()
        return CommandResult(
            returncode=124,
            stdout="",
            stderr=f"Command timed out after {timeout_sec:.0f}s: {' '.join(argv)}",
        )
    return CommandResult(
        returncode=proc.returncode if proc.returncode is not None else 1,
        stdout=stdout_b.decode("utf-8", errors="replace").strip(),
        stderr=stderr_b.decode("utf-8", errors="replace").strip(),
    )


def _sync_git_probe(argv: list[str], cwd: Path) -> str | None:
    try:
        proc = subprocess.run(
            argv,
            cwd=str(cwd),
            capture_output=True,
            text=True,
            timeout=2.0,
            check=False,
        )
        if proc.returncode != 0:
            return None
        return proc.stdout.strip()
    except Exception:
        return None


def _default_restart_process(supervisor: str) -> None:
    if supervisor in ("systemd", "termux-runit"):
        logger.info("Triggering graceful self-exit for %s supervisor restart", supervisor)
        os.kill(os.getpid(), signal.SIGTERM)
        return
    logger.info("Re-execing standalone bridge process via os.execv")
    os.execv(sys.executable, [sys.executable, *sys.argv])


class BridgeUpdater:
    """Safe git-backed self-updater for Pax Fleet Bridge with rollback protection."""

    def __init__(
        self,
        *,
        repo_root: Path | None = None,
        bridge_root: Path | None = None,
        get_channel: Callable[[], str] | None = None,
        get_active_jobs: Callable[[], int] | None = None,
        get_active_rooms: Callable[[], int] | None = None,
        browser_hub: Any | None = None,
        termux_mode: bool | None = None,
        cache_ttl_sec: float = DEFAULT_CACHE_TTL_SEC,
        restart_delay_sec: float = DEFAULT_RESTART_DELAY_SEC,
        restart_fn: Callable[[str], None] | None = None,
        cmd_runner: CommandRunner | None = None,
    ) -> None:
        self.repo_root = Path(repo_root or REPO_ROOT).resolve()
        self.bridge_root = Path(bridge_root or (self.repo_root / "bridge")).resolve()
        self._get_channel = get_channel or (lambda: "main")
        self._get_active_jobs = get_active_jobs or (lambda: 0)
        self._get_active_rooms = get_active_rooms or (lambda: 0)
        self._browser_hub = browser_hub
        self._termux_mode = termux_mode
        self._cache_ttl_sec = max(0.0, float(cache_ttl_sec))
        self._restart_delay_sec = max(0.0, float(restart_delay_sec))
        self._restart_fn = restart_fn or _default_restart_process
        self._run_cmd: CommandRunner = cmd_runner or default_run_cmd

        self._apply_lock = asyncio.Lock()
        self._remote_cache: dict[str, tuple[float, dict[str, Any]]] = {}
        self._local_meta_cache: tuple[float, dict[str, Any]] | None = None
        self._restart_task: asyncio.Task[None] | None = None

    def invalidate_cache(self) -> None:
        self._remote_cache.clear()
        self._local_meta_cache = None

    def _resolve_channel(self, override: str | None = None) -> Literal["main", "stable"]:
        base = self._get_channel() if override is None else override
        return validate_channel(base)

    def _is_termux(self) -> bool:
        return is_termux() if self._termux_mode is None else bool(self._termux_mode)

    def get_health_metadata(self) -> dict[str, Any]:
        """Return live version, git, update channel, supervisor, and extension metadata for /health."""
        now = time.monotonic()
        cached_git: dict[str, Any] | None = None
        if self._local_meta_cache is not None and (now - self._local_meta_cache[0]) < LOCAL_META_CACHE_TTL_SEC:
            cached_git = self._local_meta_cache[1]

        if cached_git is None:
            install_mode = detect_install_mode(self.repo_root)
            git_sha: str | None = None
            git_branch: str | None = None
            git_dirty = False
            if install_mode == "git":
                git_sha = _sync_git_probe(["git", "rev-parse", "--short", "HEAD"], self.repo_root)
                git_branch = _sync_git_probe(["git", "rev-parse", "--abbrev-ref", "HEAD"], self.repo_root)
                porcelain = _sync_git_probe(["git", "status", "--porcelain"], self.repo_root)
                git_dirty = bool(porcelain)
            cached_git = {
                "version": get_bridge_version(self.repo_root),
                "git_sha": git_sha,
                "git_branch": git_branch,
                "git_dirty": git_dirty,
                "install_mode": install_mode,
            }
            self._local_meta_cache = (now, cached_git)

        return {
            **cached_git,
            "update_channel": self._resolve_channel(),
            "supervisor": detect_supervisor(self._termux_mode),
            "browser_extensions": extract_connected_extensions(self._browser_hub),
        }

    async def _git(self, *args: str, timeout_sec: float = GIT_CMD_TIMEOUT_SEC) -> CommandResult:
        return await self._run_cmd(["git", *args], self.repo_root, timeout_sec)

    async def _local_git_state(self) -> dict[str, Any]:
        install_mode = detect_install_mode(self.repo_root)
        version = get_bridge_version(self.repo_root)
        if install_mode != "git":
            return {
                "install_mode": install_mode,
                "current_version": version,
                "current_sha": None,
                "current_sha_full": None,
                "git_branch": None,
                "git_dirty": False,
            }

        sha_short_res = await self._git("rev-parse", "--short", "HEAD")
        sha_full_res = await self._git("rev-parse", "HEAD")
        branch_res = await self._git("rev-parse", "--abbrev-ref", "HEAD")
        status_res = await self._git("status", "--porcelain")

        return {
            "install_mode": install_mode,
            "current_version": version,
            "current_sha": sha_short_res.stdout if sha_short_res.returncode == 0 else None,
            "current_sha_full": sha_full_res.stdout if sha_full_res.returncode == 0 else None,
            "git_branch": branch_res.stdout if branch_res.returncode == 0 else None,
            "git_dirty": bool(status_res.stdout) if status_res.returncode == 0 else True,
        }

    async def _latest_stable_tag(self) -> str | None:
        tags_res = await self._git("tag", "-l", "v*.*.*")
        if tags_res.returncode != 0 or not tags_res.stdout:
            return None
        valid_tags: list[tuple[tuple[int, int, int], str]] = []
        for line in tags_res.stdout.splitlines():
            tag = line.strip()
            m = RELEASE_TAG_RE.match(tag)
            if not m:
                continue
            valid_tags.append(((int(m.group(1)), int(m.group(2)), int(m.group(3))), tag))
        if not valid_tags:
            return None
        valid_tags.sort(key=lambda item: item[0])
        return valid_tags[-1][1]

    def _compute_extension_status(self) -> tuple[str | None, list[dict[str, Any]], bool]:
        manifest = read_extension_manifest(self.repo_root)
        repo_ext_version = str(manifest.get("version") or "").strip() or None
        connected = extract_connected_extensions(self._browser_hub)
        items: list[dict[str, Any]] = []
        any_stale = False
        for ext in connected:
            ext_ver = ext["extensionVersion"]
            stale = bool(repo_ext_version and ext_ver != repo_ext_version)
            if stale:
                any_stale = True
            items.append(
                {
                    "clientId": ext["clientId"],
                    "extensionVersion": ext_ver,
                    "repoVersion": repo_ext_version,
                    "stale": stale,
                }
            )
        return repo_ext_version, items, any_stale

    def _compute_blocking_reasons(
        self,
        *,
        install_mode: str,
        git_dirty: bool,
        git_branch: str | None,
        require_main_branch: bool,
        active_jobs: int,
        active_rooms: int,
        force: bool = False,
    ) -> list[str]:
        reasons: list[str] = []
        if install_mode != "git":
            reasons.append("not_a_git_repo")
        else:
            if git_dirty:
                reasons.append("git_dirty")
            if require_main_branch and git_branch != "main":
                reasons.append("non_main_branch")
        if not force:
            if active_jobs > 0:
                reasons.append("active_jobs")
            if active_rooms > 0:
                reasons.append("active_rooms")
        return reasons

    async def _fetch_remote_state(
        self,
        *,
        channel: Literal["main", "stable"],
        current_version: str,
        current_sha: str | None,
        refresh: bool,
    ) -> tuple[dict[str, Any], bool]:
        now = time.monotonic()
        cached_entry = self._remote_cache.get(channel)
        if (
            not refresh
            and self._cache_ttl_sec > 0
            and cached_entry is not None
            and (now - cached_entry[0]) < self._cache_ttl_sec
            and cached_entry[1].get("_base_sha") == current_sha
        ):
            data = {k: v for k, v in cached_entry[1].items() if not k.startswith("_")}
            return data, True

        fetch_warning: str | None = None
        fetch_res = await self._git("fetch", "origin", "--tags")
        if fetch_res.returncode != 0:
            fetch_warning = fetch_res.stderr or fetch_res.stdout or "git fetch origin --tags failed"

        latest_version = current_version
        latest_sha = current_sha
        target_ref = "origin/main" if channel == "main" else None
        commits_behind = 0
        update_available = False
        recent_commits: list[str] = []
        summary = "Up to date."

        if channel == "main":
            rev_res = await self._git("rev-parse", "--short", "origin/main")
            if rev_res.returncode == 0 and rev_res.stdout:
                latest_sha = rev_res.stdout
                ver_res = await self._git("show", "origin/main:VERSION")
                if ver_res.returncode == 0 and ver_res.stdout.strip():
                    latest_version = ver_res.stdout.strip().splitlines()[0].strip()
                count_res = await self._git("rev-list", "--count", "HEAD..origin/main")
                if count_res.returncode == 0 and count_res.stdout.isdigit():
                    commits_behind = int(count_res.stdout)
                update_available = commits_behind > 0
                if update_available:
                    log_res = await self._git("log", "--format=%h %s", "-n", "8", "HEAD..origin/main")
                    if log_res.returncode == 0 and log_res.stdout:
                        recent_commits = [ln.strip() for ln in log_res.stdout.splitlines() if ln.strip()]
                    summary = (
                        f"{commits_behind} commit{'s' if commits_behind != 1 else ''} behind origin/main"
                        + (f": {recent_commits[0]}" if recent_commits else "")
                    )
                else:
                    summary = f"Up to date with origin/main ({current_sha or 'unknown'})."
            else:
                summary = fetch_warning or "Could not resolve origin/main."
        else:
            latest_tag = await self._latest_stable_tag()
            if latest_tag is None:
                summary = "No stable v*.*.* release tags found on origin."
            else:
                target_ref = latest_tag
                latest_version = latest_tag.lstrip("v")
                tag_sha_res = await self._git("rev-parse", "--short", f"{latest_tag}^{{commit}}")
                if tag_sha_res.returncode == 0 and tag_sha_res.stdout:
                    latest_sha = tag_sha_res.stdout
                count_res = await self._git("rev-list", "--count", f"HEAD..{latest_tag}^{{commit}}")
                if count_res.returncode == 0 and count_res.stdout.isdigit():
                    commits_behind = int(count_res.stdout)
                cur_sv = parse_semver(current_version)
                lat_sv = parse_semver(latest_version)
                if cur_sv is not None and lat_sv is not None:
                    update_available = (lat_sv > cur_sv) or (
                        lat_sv == cur_sv and commits_behind > 0 and latest_sha != current_sha
                    )
                else:
                    update_available = commits_behind > 0
                if update_available:
                    log_res = await self._git("log", "--format=%h %s", "-n", "8", f"HEAD..{latest_tag}^{{commit}}")
                    if log_res.returncode == 0 and log_res.stdout:
                        recent_commits = [ln.strip() for ln in log_res.stdout.splitlines() if ln.strip()]
                    summary = f"Release {latest_tag} available (current v{current_version})."
                else:
                    summary = f"Up to date with latest stable release {latest_tag}."

        result: dict[str, Any] = {
            "latest_version": latest_version,
            "latest_sha": latest_sha,
            "target_ref": target_ref,
            "commits_behind": commits_behind,
            "update_available": update_available,
            "summary": summary,
            "recent_commits": recent_commits,
            "checked_at": round(time.time(), 3),
        }
        if fetch_warning:
            result["fetch_warning"] = fetch_warning

        self._remote_cache[channel] = (now, {**result, "_base_sha": current_sha})
        return result, False

    async def check_updates(
        self,
        *,
        refresh: bool = False,
        channel: str | None = None,
    ) -> dict[str, Any]:
        eff_channel = self._resolve_channel(channel)
        local = await self._local_git_state()
        active_jobs = max(0, int(self._get_active_jobs()))
        active_rooms = max(0, int(self._get_active_rooms()))
        supervisor = detect_supervisor(self._termux_mode)
        repo_ext_version, ext_items, ext_stale = self._compute_extension_status()

        blocking_reasons = self._compute_blocking_reasons(
            install_mode=local["install_mode"],
            git_dirty=local["git_dirty"],
            git_branch=local["git_branch"],
            require_main_branch=(eff_channel == "main"),
            active_jobs=active_jobs,
            active_rooms=active_rooms,
            force=False,
        )

        if local["install_mode"] != "git":
            return {
                "update_channel": eff_channel,
                "install_mode": local["install_mode"],
                "supervisor": supervisor,
                "current_version": local["current_version"],
                "current_sha": None,
                "git_branch": None,
                "git_dirty": False,
                "latest_version": local["current_version"],
                "latest_sha": None,
                "target_ref": None,
                "commits_behind": 0,
                "update_available": False,
                "summary": "Self-update requires a git checkout (install_mode='package').",
                "recent_commits": [],
                "can_update": False,
                "blocking_reasons": blocking_reasons,
                "active_jobs": active_jobs,
                "active_rooms": active_rooms,
                "repo_extension_version": repo_ext_version,
                "browser_extensions": ext_items,
                "extensions_stale": ext_stale,
                "checked_at": round(time.time(), 3),
                "cached": False,
            }

        remote, from_cache = await self._fetch_remote_state(
            channel=eff_channel,
            current_version=local["current_version"],
            current_sha=local["current_sha"],
            refresh=refresh,
        )

        return {
            "update_channel": eff_channel,
            "install_mode": local["install_mode"],
            "supervisor": supervisor,
            "current_version": local["current_version"],
            "current_sha": local["current_sha"],
            "git_branch": local["git_branch"],
            "git_dirty": local["git_dirty"],
            **remote,
            "can_update": len(blocking_reasons) == 0,
            "blocking_reasons": blocking_reasons,
            "active_jobs": active_jobs,
            "active_rooms": active_rooms,
            "repo_extension_version": repo_ext_version,
            "browser_extensions": ext_items,
            "extensions_stale": ext_stale,
            "cached": from_cache,
        }

    async def _rollback(self, previous_sha_full: str, previous_branch: str | None) -> bool:
        if previous_branch and previous_branch != "HEAD":
            co = await self._git("checkout", previous_branch)
            if co.returncode != 0:
                await self._git("checkout", "--detach", previous_sha_full)
                return False
            reset = await self._git("reset", "--hard", previous_sha_full)
            self.invalidate_cache()
            return reset.returncode == 0
        co = await self._git("checkout", "--detach", previous_sha_full)
        self.invalidate_cache()
        return co.returncode == 0

    async def _sync_dependencies(self, changed_files: list[str]) -> tuple[list[str], str | None]:
        synced: list[str] = []
        py_triggers = {"bridge/pyproject.toml", "bridge/uv.lock"}
        if any(f in py_triggers for f in changed_files):
            if self._is_termux():
                pip_bin = self.bridge_root / ".venv" / "bin" / "pip"
                argv = [str(pip_bin), "install", "--no-build-isolation", "-e", "."]
                label = "termux-pip"
            elif shutil.which("uv"):
                argv = ["uv", "sync"]
                label = "uv-sync"
            else:
                pip_bin = self.bridge_root / ".venv" / "bin" / "pip"
                argv = [str(pip_bin), "install", "--no-build-isolation", "-e", "."]
                label = "pip-editable"
            res = await self._run_cmd(argv, self.bridge_root, DEP_SYNC_TIMEOUT_SEC)
            if res.returncode != 0:
                return synced, f"Python dependency sync ({label}) failed: {res.stderr or res.stdout}"
            synced.append(label)

        node_tools_dir = self.bridge_root / "node_tools"
        if (
            "bridge/node_tools/package-lock.json" in changed_files
            and (node_tools_dir / "package-lock.json").is_file()
        ):
            res = await self._run_cmd(["npm", "ci", "--omit=dev"], node_tools_dir, DEP_SYNC_TIMEOUT_SEC)
            if res.returncode != 0:
                return synced, f"Node tools dependency sync failed: {res.stderr or res.stdout}"
            synced.append("npm-ci")

        return synced, None

    async def _run_smoke_test(self) -> tuple[bool, str]:
        venv_python = self.bridge_root / ".venv" / "bin" / "python"
        python_exe = str(venv_python) if venv_python.is_file() and os.access(venv_python, os.X_OK) else sys.executable
        res = await self._run_cmd(
            [python_exe, "-c", "import fleet_bridge.server"],
            self.bridge_root,
            SMOKE_TEST_TIMEOUT_SEC,
        )
        if res.returncode != 0:
            detail = (res.stderr or res.stdout or f"exit code {res.returncode}")[:400]
            return False, detail
        return True, "ok"

    async def _reload_connected_extensions(
        self,
        *,
        prior_manifest: dict[str, Any],
        new_manifest: dict[str, Any],
        only_client_ids: set[str] | None = None,
    ) -> tuple[list[dict[str, Any]], list[str]]:
        reloaded: list[dict[str, Any]] = []
        warnings: list[str] = []
        if self._browser_hub is None:
            return reloaded, warnings

        prior_perms, prior_hosts = _manifest_permissions(prior_manifest)
        new_perms, new_hosts = _manifest_permissions(new_manifest)
        added_perms = sorted(new_perms - prior_perms)
        added_hosts = sorted(new_hosts - prior_hosts)
        if added_perms or added_hosts:
            added = ", ".join(added_perms + added_hosts)
            warnings.append(
                f"Extension manifest added new Chrome permissions ({added}); "
                "Chrome may require manual re-approval in chrome://extensions (and non-unpacked installs must be updated manually)."
            )

        clients = extract_connected_extensions(self._browser_hub)
        for ext in clients:
            cid = ext["clientId"]
            if only_client_ids is not None and cid not in only_client_ids:
                continue
            try:
                resp = await self._browser_hub.send_command(
                    "browser.reload",
                    {},
                    client_id=cid,
                    timeout_sec=5.0,
                )
                reloaded.append(
                    {
                        "clientId": cid,
                        "ok": True,
                        "previousVersion": ext["extensionVersion"],
                        "result": resp,
                    }
                )
            except Exception as exc:
                msg = str(exc)
                reloaded.append({"clientId": cid, "ok": False, "error": msg})
                warnings.append(
                    f"Extension '{cid}' could not auto-reload ({msg}); reload manually in chrome://extensions."
                )
        return reloaded, warnings

    def _schedule_restart(self, supervisor: str) -> None:
        async def _delayed() -> None:
            if self._restart_delay_sec > 0:
                await asyncio.sleep(self._restart_delay_sec)
            self._restart_fn(supervisor)

        self._restart_task = asyncio.create_task(_delayed())

    async def apply_update(
        self,
        *,
        target: str | None = None,
        force: bool = False,
        reload_extensions: bool = True,
        confirmed: bool = False,
        channel: str | None = None,
        schedule_restart: bool = True,
    ) -> dict[str, Any]:
        eff_channel = self._resolve_channel(channel)
        mode, validated_ref = validate_update_target(target, eff_channel)

        async with self._apply_lock:
            local = await self._local_git_state()
            active_jobs = max(0, int(self._get_active_jobs()))
            active_rooms = max(0, int(self._get_active_rooms()))
            supervisor = detect_supervisor(self._termux_mode)

            blocking_reasons = self._compute_blocking_reasons(
                install_mode=local["install_mode"],
                git_dirty=local["git_dirty"],
                git_branch=local["git_branch"],
                require_main_branch=(mode == "main"),
                active_jobs=active_jobs,
                active_rooms=active_rooms,
                force=force,
            )

            if not confirmed:
                return {
                    "applied": False,
                    "confirmation_required": True,
                    "status": "confirmation_required",
                    "target_ref": validated_ref or f"latest {eff_channel}",
                    "update_channel": eff_channel,
                    "current_version": local["current_version"],
                    "current_sha": local["current_sha"],
                    "active_jobs": active_jobs,
                    "active_rooms": active_rooms,
                    "blocking_reasons": blocking_reasons,
                    "message": (
                        "Updating the Pax bridge pulls new code, syncs dependencies if needed, and restarts the service. "
                        "Explicit confirmation (confirmed=true) is required."
                    ),
                }

            if blocking_reasons:
                return {
                    "applied": False,
                    "status": "blocked",
                    "blocking_reasons": blocking_reasons,
                    "active_jobs": active_jobs,
                    "active_rooms": active_rooms,
                    "current_version": local["current_version"],
                    "current_sha": local["current_sha"],
                    "error": f"Update blocked by pre-flight checks: {', '.join(blocking_reasons)}.",
                }

            previous_sha_full = local["current_sha_full"]
            previous_sha_short = local["current_sha"]
            previous_branch = local["git_branch"]
            previous_version = local["current_version"]
            prior_manifest = read_extension_manifest(self.repo_root)

            if not previous_sha_full:
                return {
                    "applied": False,
                    "status": "error",
                    "error": "Unable to determine current HEAD SHA before updating.",
                }

            fetch_res = await self._git("fetch", "origin", "--tags")
            if fetch_res.returncode != 0:
                return {
                    "applied": False,
                    "status": "error",
                    "from_version": previous_version,
                    "from_sha": previous_sha_short,
                    "error": f"git fetch origin --tags failed: {fetch_res.stderr or fetch_res.stdout}",
                }

            resolved_ref = validated_ref
            if mode == "main":
                resolved_ref = "origin/main"
                merge_res = await self._git("merge", "--ff-only", "origin/main")
                if merge_res.returncode != 0:
                    return {
                        "applied": False,
                        "status": "error",
                        "from_version": previous_version,
                        "from_sha": previous_sha_short,
                        "target_ref": resolved_ref,
                        "error": f"Fast-forward merge to origin/main failed: {merge_res.stderr or merge_res.stdout}",
                    }
            else:
                if mode == "stable":
                    resolved_ref = await self._latest_stable_tag()
                    if not resolved_ref:
                        return {
                            "applied": False,
                            "status": "error",
                            "from_version": previous_version,
                            "from_sha": previous_sha_short,
                            "error": "No stable v*.*.* release tags found on origin.",
                        }
                assert resolved_ref is not None
                verify_res = await self._git("rev-parse", "--verify", f"refs/tags/{resolved_ref}^{{commit}}")
                if verify_res.returncode != 0:
                    return {
                        "applied": False,
                        "status": "error",
                        "from_version": previous_version,
                        "from_sha": previous_sha_short,
                        "target_ref": resolved_ref,
                        "error": f"Release tag '{resolved_ref}' not found on origin.",
                    }
                co_res = await self._git("checkout", "--detach", f"refs/tags/{resolved_ref}")
                if co_res.returncode != 0:
                    return {
                        "applied": False,
                        "status": "error",
                        "from_version": previous_version,
                        "from_sha": previous_sha_short,
                        "target_ref": resolved_ref,
                        "error": f"Checkout of tag '{resolved_ref}' failed: {co_res.stderr or co_res.stdout}",
                    }

            self.invalidate_cache()
            post_local = await self._local_git_state()
            new_sha_full = post_local["current_sha_full"] or previous_sha_full
            new_sha_short = post_local["current_sha"] or previous_sha_short
            new_version = post_local["current_version"]
            new_manifest = read_extension_manifest(self.repo_root)

            if new_sha_full == previous_sha_full:
                reloaded: list[dict[str, Any]] = []
                ext_warnings: list[str] = []
                if reload_extensions and self._browser_hub is not None:
                    _, ext_items, _ = self._compute_extension_status()
                    stale_ids = {item["clientId"] for item in ext_items if item["stale"]}
                    if stale_ids:
                        reloaded, ext_warnings = await self._reload_connected_extensions(
                            prior_manifest=prior_manifest,
                            new_manifest=new_manifest,
                            only_client_ids=stale_ids,
                        )
                return {
                    "applied": False,
                    "status": "up_to_date",
                    "from_version": previous_version,
                    "to_version": new_version,
                    "from_sha": previous_sha_short,
                    "to_sha": new_sha_short,
                    "target_ref": resolved_ref,
                    "extensions_reloaded": reloaded,
                    "extension_warnings": ext_warnings,
                    "restarting": False,
                    "message": "Bridge is already up to date.",
                }

            diff_res = await self._git("diff", "--name-only", previous_sha_full, new_sha_full)
            changed_files = [
                ln.strip() for ln in diff_res.stdout.splitlines() if ln.strip()
            ] if diff_res.returncode == 0 else []

            deps_synced, dep_error = await self._sync_dependencies(changed_files)
            if dep_error is not None:
                rolled_back = await self._rollback(previous_sha_full, previous_branch)
                return {
                    "applied": False,
                    "status": "rolled_back",
                    "rolled_back": rolled_back,
                    "from_version": previous_version,
                    "from_sha": previous_sha_short,
                    "failed_sha": new_sha_short,
                    "target_ref": resolved_ref,
                    "restarting": False,
                    "error": f"{dep_error}; rolled back to {previous_sha_short}.",
                }

            smoke_ok, smoke_detail = await self._run_smoke_test()
            if not smoke_ok:
                rolled_back = await self._rollback(previous_sha_full, previous_branch)
                return {
                    "applied": False,
                    "status": "rolled_back",
                    "rolled_back": rolled_back,
                    "from_version": previous_version,
                    "from_sha": previous_sha_short,
                    "failed_sha": new_sha_short,
                    "target_ref": resolved_ref,
                    "restarting": False,
                    "error": f"Pre-restart smoke test failed ({smoke_detail}); rolled back to {previous_sha_short}.",
                }

            reloaded = []
            ext_warnings = []
            if reload_extensions and self._browser_hub is not None and self._browser_hub.count() > 0:
                reloaded, ext_warnings = await self._reload_connected_extensions(
                    prior_manifest=prior_manifest,
                    new_manifest=new_manifest,
                )

            self.invalidate_cache()
            if schedule_restart:
                self._schedule_restart(supervisor)

            return {
                "applied": True,
                "status": "restarting" if schedule_restart else "updated",
                "from_version": previous_version,
                "to_version": new_version,
                "from_sha": previous_sha_short,
                "to_sha": new_sha_short,
                "target_ref": resolved_ref,
                "supervisor": supervisor,
                "deps_synced": deps_synced,
                "changed_files_count": len(changed_files),
                "extensions_reloaded": reloaded,
                "extension_warnings": ext_warnings,
                "restarting": schedule_restart,
            }
