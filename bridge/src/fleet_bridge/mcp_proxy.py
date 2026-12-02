from __future__ import annotations

import asyncio
import ipaddress
import json
import logging
import os
import re
import shutil
import signal
import socket
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable
from urllib.parse import urlparse

from . import get_bridge_version
from .web_retrieval import (
    DirectWebRetriever,
    RedditRetriever,
    is_empty_ddg_result,
    is_relevant_search_text,
    parse_reddit_target,
)

logger = logging.getLogger(__name__)

PROTOCOL_VERSION = "2024-11-05"
CLIENT_INFO = {"name": "pax-fleet-bridge", "version": get_bridge_version()}

_CGNAT_NETWORK = ipaddress.IPv4Network("100.64.0.0/10")
_HTML_TAG_RE = re.compile(r"<[^>]+>")
_MULTI_SPACE_RE = re.compile(r"[ \t]+")
_MULTI_NEWLINE_RE = re.compile(r"\n{3,}")


class McpProxyError(RuntimeError):
    """Error raised when an upstream stdio MCP server fails or times out."""


@dataclass(frozen=True)
class McpServerSpec:
    name: str
    command: str
    args: tuple[str, ...] = field(default_factory=tuple)
    fallback_command: str = ""
    fallback_args: tuple[str, ...] = field(default_factory=tuple)
    enabled: bool = True
    timeout_sec: float = 20.0
    max_concurrent: int = 2
    max_output_chars: int = 2800
    env: dict[str, str] = field(default_factory=dict)


def _is_blocked_ip(ip: ipaddress.IPv4Address | ipaddress.IPv6Address) -> bool:
    if isinstance(ip, ipaddress.IPv6Address) and ip.ipv4_mapped is not None:
        return _is_blocked_ip(ip.ipv4_mapped)
    if (
        ip.is_loopback
        or ip.is_link_local
        or ip.is_private
        or ip.is_reserved
        or ip.is_multicast
        or ip.is_unspecified
    ):
        return True
    if isinstance(ip, ipaddress.IPv4Address) and ip in _CGNAT_NETWORK:
        return True
    return False


def validate_fetch_url(
    url: str,
    *,
    resolver: Callable[[str, int], list[Any]] | None = None,
) -> str:
    """Validate that a URL is public http(s) and does not target private/loopback/CGNAT hosts."""
    raw = (url or "").strip()
    if not raw:
        raise ValueError("URL is required.")

    parsed = urlparse(raw)
    if parsed.scheme.lower() not in ("http", "https"):
        raise ValueError("Only http:// and https:// URLs are allowed.")
    if not parsed.hostname:
        raise ValueError("URL must include a valid hostname.")

    hostname = parsed.hostname.strip().lower().rstrip(".")
    if hostname in ("localhost", "localhost.localdomain") or hostname.endswith(".localhost") or hostname.endswith(".local"):
        raise ValueError(f"Blocked local hostname: {hostname}")

    # Direct IP literal check
    try:
        literal_ip = ipaddress.ip_address(hostname)
    except ValueError:
        literal_ip = None

    if literal_ip is not None:
        if _is_blocked_ip(literal_ip):
            raise ValueError(f"Blocked non-public IP address: {hostname}")
        return raw

    # DNS resolution check to prevent DNS rebinding / private hostnames
    port = parsed.port or (443 if parsed.scheme.lower() == "https" else 80)
    resolve_fn = resolver or (lambda h, p: socket.getaddrinfo(h, p, type=socket.SOCK_STREAM))
    try:
        infos = resolve_fn(hostname, port)
    except OSError as exc:
        raise ValueError(f"Could not resolve hostname '{hostname}': {exc}") from exc

    if not infos:
        raise ValueError(f"Hostname '{hostname}' resolved to no addresses.")

    for info in infos:
        sockaddr = info[4]
        if not sockaddr:
            continue
        addr_str = str(sockaddr[0]).split("%", 1)[0]
        try:
            resolved_ip = ipaddress.ip_address(addr_str)
        except ValueError:
            continue
        if _is_blocked_ip(resolved_ip):
            raise ValueError(f"Blocked non-public address for '{hostname}': {addr_str}")

    return raw


def normalize_voice_text(text: str, max_chars: int = 2800) -> str:
    """Strip noisy markup/whitespace and cap length so Gemini Live stays fast and concise."""
    cleaned = _HTML_TAG_RE.sub(" ", text or "")
    cleaned = cleaned.replace("\r\n", "\n").replace("\r", "\n")
    cleaned = _MULTI_SPACE_RE.sub(" ", cleaned)
    cleaned = "\n".join(line.strip() for line in cleaned.splitlines())
    cleaned = _MULTI_NEWLINE_RE.sub("\n\n", cleaned).strip()
    if len(cleaned) <= max_chars:
        return cleaned
    cutoff = max(0, max_chars - 32)
    trimmed = cleaned[:cutoff].rsplit(" ", 1)[0].rstrip(" ,;:-")
    return f"{trimmed}... [truncated for voice]"


def load_mcp_server_specs(config_path: Path | None, base_dir: Path) -> dict[str, McpServerSpec]:
    if config_path is None or not config_path.is_file():
        return {}
    try:
        raw = json.loads(config_path.read_text(encoding="utf-8"))
    except Exception as exc:
        logger.warning("Failed reading MCP server config %s: %s", config_path, exc)
        return {}

    servers_raw = raw.get("mcpServers") if isinstance(raw, dict) else None
    if not isinstance(servers_raw, dict):
        return {}

    specs: dict[str, McpServerSpec] = {}
    for name, cfg in servers_raw.items():
        if not isinstance(name, str) or not isinstance(cfg, dict):
            continue
        command = str(cfg.get("command") or "").strip()
        if not command:
            continue
        args = tuple(str(a) for a in (cfg.get("args") or []))
        fallback_command = str(cfg.get("fallbackCommand") or "").strip()
        fallback_args = tuple(str(a) for a in (cfg.get("fallbackArgs") or []))
        enabled = bool(cfg.get("enabled", True))
        timeout_sec = float(cfg.get("timeoutSec", 20.0))
        max_concurrent = max(1, int(cfg.get("maxConcurrent", 2)))
        max_output_chars = max(200, int(cfg.get("maxOutputChars", 2800)))
        env = {
            str(k): str(v)
            for k, v in (cfg.get("env") or {}).items()
            if isinstance(k, str)
        }
        specs[name] = McpServerSpec(
            name=name,
            command=command,
            args=args,
            fallback_command=fallback_command,
            fallback_args=fallback_args,
            enabled=enabled,
            timeout_sec=timeout_sec,
            max_concurrent=max_concurrent,
            max_output_chars=max_output_chars,
            env=env,
        )
    return specs


class StdioMcpClient:
    """Lazy, auto-restarting JSON-RPC 2.0 stdio client for a single upstream MCP server."""

    def __init__(self, spec: McpServerSpec, base_dir: Path) -> None:
        self.spec = spec
        self._base_dir = base_dir
        self._proc: asyncio.subprocess.Process | None = None
        self._initialized: bool = False
        self._next_id: int = 1
        self._io_lock = asyncio.Lock()
        self._start_lock = asyncio.Lock()
        self._sem = asyncio.Semaphore(spec.max_concurrent)
        self._last_error: str | None = None
        self._consecutive_failures: int = 0

    @property
    def is_running(self) -> bool:
        return self._proc is not None and self._proc.returncode is None and self._initialized

    def resolve_command(self) -> list[str]:
        """Resolve primary command/args against base_dir, falling back when local script/bin is missing."""
        resolved_args: list[str] = []
        primary_missing = False

        cmd_path = shutil.which(self.spec.command)
        if cmd_path is None and not Path(self.spec.command).is_file():
            primary_missing = True

        for arg in self.spec.args:
            if not arg.startswith("-") and (arg.endswith(".js") or arg.endswith(".mjs") or arg.endswith(".py")):
                candidate = Path(arg)
                if not candidate.is_absolute():
                    candidate = self._base_dir / candidate
                if candidate.is_file():
                    resolved_args.append(str(candidate))
                else:
                    primary_missing = True
                    resolved_args.append(str(candidate))
            else:
                resolved_args.append(arg)

        if not primary_missing:
            return [cmd_path or self.spec.command, *resolved_args]

        if self.spec.fallback_command:
            fb_cmd = shutil.which(self.spec.fallback_command) or self.spec.fallback_command
            return [fb_cmd, *self.spec.fallback_args]

        return [cmd_path or self.spec.command, *resolved_args]

    async def _ensure_started(self) -> None:
        if self.is_running:
            return
        async with self._start_lock:
            if self.is_running:
                return
            await self._stop_locked()

            cmd = self.resolve_command()
            env = os.environ.copy()
            env.update(self.spec.env)
            logger.info("Starting upstream MCP server '%s': %s", self.spec.name, cmd[0])
            try:
                self._proc = await asyncio.create_subprocess_exec(
                    *cmd,
                    cwd=str(self._base_dir) if self._base_dir.is_dir() else None,
                    stdin=asyncio.subprocess.PIPE,
                    stdout=asyncio.subprocess.PIPE,
                    stderr=asyncio.subprocess.PIPE,
                    env=env,
                    start_new_session=True,
                )
            except OSError as exc:
                self._last_error = f"Failed to launch {self.spec.name}: {exc}"
                raise McpProxyError(self._last_error) from exc

            try:
                await self._rpc_locked(
                    "initialize",
                    {
                        "protocolVersion": PROTOCOL_VERSION,
                        "capabilities": {},
                        "clientInfo": CLIENT_INFO,
                    },
                    timeout_sec=min(self.spec.timeout_sec, 15.0),
                )
                await self._notify_locked("notifications/initialized", {})
                self._initialized = True
                self._last_error = None
                self._consecutive_failures = 0
            except Exception as exc:
                self._last_error = str(exc)
                await self._stop_locked()
                raise McpProxyError(f"Failed initializing MCP server '{self.spec.name}': {exc}") from exc

    async def _notify_locked(self, method: str, params: dict[str, Any]) -> None:
        if self._proc is None or self._proc.stdin is None:
            raise McpProxyError(f"MCP server '{self.spec.name}' is not running")
        payload = {"jsonrpc": "2.0", "method": method, "params": params}
        line = json.dumps(payload, separators=(",", ":")) + "\n"
        self._proc.stdin.write(line.encode("utf-8"))
        await self._proc.stdin.drain()

    async def _rpc_locked(
        self,
        method: str,
        params: dict[str, Any],
        *,
        timeout_sec: float,
    ) -> Any:
        if self._proc is None or self._proc.stdin is None or self._proc.stdout is None:
            raise McpProxyError(f"MCP server '{self.spec.name}' process is not running")

        req_id = self._next_id
        self._next_id += 1
        payload = {"jsonrpc": "2.0", "id": req_id, "method": method, "params": params}
        line = json.dumps(payload, separators=(",", ":")) + "\n"

        async def _exchange() -> Any:
            assert self._proc is not None and self._proc.stdin is not None and self._proc.stdout is not None
            self._proc.stdin.write(line.encode("utf-8"))
            await self._proc.stdin.drain()
            while True:
                raw_line = await self._proc.stdout.readline()
                if not raw_line:
                    rc = self._proc.returncode
                    raise McpProxyError(f"MCP server '{self.spec.name}' exited unexpectedly (rc={rc})")
                text = raw_line.decode("utf-8", errors="replace").strip()
                if not text:
                    continue
                try:
                    msg = json.loads(text)
                except json.JSONDecodeError:
                    # Ignore non-JSON log lines emitted to stdout
                    continue
                if not isinstance(msg, dict):
                    continue
                if msg.get("id") != req_id:
                    # Server notification or unrelated message
                    continue
                if "error" in msg and msg["error"] is not None:
                    err = msg["error"]
                    err_msg = err.get("message") if isinstance(err, dict) else str(err)
                    raise McpProxyError(f"MCP error from '{self.spec.name}': {err_msg}")
                return msg.get("result")

        try:
            return await asyncio.wait_for(_exchange(), timeout=timeout_sec)
        except asyncio.TimeoutError as exc:
            raise McpProxyError(
                f"MCP server '{self.spec.name}' timed out after {timeout_sec:.0f}s."
            ) from exc

    async def _request(self, method: str, params: dict[str, Any], timeout_sec: float | None = None) -> Any:
        if not self.spec.enabled:
            raise McpProxyError(f"MCP server '{self.spec.name}' is disabled.")

        effective_timeout = timeout_sec if timeout_sec is not None else self.spec.timeout_sec
        max_attempts = 2
        last_exc: Exception | None = None

        async with self._sem:
            for attempt in range(max_attempts):
                try:
                    await self._ensure_started()
                    async with self._io_lock:
                        return await self._rpc_locked(method, params, timeout_sec=effective_timeout)
                except McpProxyError as exc:
                    last_exc = exc
                    self._last_error = str(exc)
                    self._consecutive_failures += 1
                    is_timeout = "timed out" in str(exc).lower()
                    await self.close()
                    if is_timeout or attempt + 1 >= max_attempts:
                        raise
                    backoff = min(1.5, 0.2 * (2 ** min(self._consecutive_failures, 3)))
                    logger.warning(
                        "Restarting MCP server '%s' after failure (attempt %d/%d, backoff=%.2fs): %s",
                        self.spec.name,
                        attempt + 1,
                        max_attempts,
                        backoff,
                        exc,
                    )
                    await asyncio.sleep(backoff)

        assert last_exc is not None
        raise last_exc

    async def list_tools(self) -> list[dict[str, Any]]:
        result = await self._request("tools/list", {})
        if isinstance(result, dict) and isinstance(result.get("tools"), list):
            return [t for t in result["tools"] if isinstance(t, dict)]
        return []

    async def call_tool(
        self,
        tool_name: str,
        arguments: dict[str, Any],
        *,
        timeout_sec: float | None = None,
    ) -> dict[str, Any]:
        result = await self._request(
            "tools/call",
            {"name": tool_name, "arguments": arguments},
            timeout_sec=timeout_sec,
        )
        return _extract_tool_result(result, max_chars=self.spec.max_output_chars)

    async def _stop_locked(self) -> None:
        proc = self._proc
        self._proc = None
        self._initialized = False
        if proc is None:
            return
        if proc.returncode is not None:
            return
        try:
            if proc.stdin and not proc.stdin.is_closing():
                proc.stdin.close()
        except Exception:
            pass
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
            except Exception:
                try:
                    proc.kill()
                except Exception:
                    pass
            try:
                await asyncio.wait_for(proc.wait(), timeout=1.0)
            except asyncio.TimeoutError:
                pass

    async def close(self) -> None:
        async with self._start_lock:
            await self._stop_locked()

    def health_snapshot(self) -> dict[str, Any]:
        if not self.spec.enabled:
            return {"status": "disabled", "enabled": False, "running": False}
        if self._last_error and not self.is_running:
            return {
                "status": "error",
                "enabled": True,
                "running": False,
                "error": self._last_error,
            }
        return {
            "status": "ok",
            "enabled": True,
            "running": self.is_running,
        }


def _extract_tool_result(result: Any, *, max_chars: int) -> dict[str, Any]:
    if not isinstance(result, dict):
        return {"text": normalize_voice_text(str(result), max_chars=max_chars), "is_error": False}
    is_error = bool(result.get("isError", False))
    content = result.get("content")
    texts: list[str] = []
    if isinstance(content, list):
        for item in content:
            if isinstance(item, dict) and item.get("type") == "text" and isinstance(item.get("text"), str):
                texts.append(item["text"])
    elif isinstance(content, str):
        texts.append(content)
    joined = "\n\n".join(t for t in texts if t.strip())
    return {
        "text": normalize_voice_text(joined, max_chars=max_chars),
        "is_error": is_error,
    }


class McpProxyManager:
    """Manages configured upstream stdio MCP servers and exposes voice-safe retrieval helpers."""

    def __init__(
        self,
        specs: dict[str, McpServerSpec],
        base_dir: Path,
        *,
        web_retriever: DirectWebRetriever | None = None,
        reddit_retriever: RedditRetriever | None = None,
    ) -> None:
        self._clients: dict[str, StdioMcpClient] = {
            name: StdioMcpClient(spec, base_dir) for name, spec in specs.items()
        }
        self._web_retriever = web_retriever or DirectWebRetriever()
        self._reddit_retriever = reddit_retriever or RedditRetriever(
            web_retriever=self._web_retriever
        )
        self._ddg_fetch_supported: bool = True

    @classmethod
    def from_file(cls, config_path: Path | None, base_dir: Path) -> "McpProxyManager":
        specs = load_mcp_server_specs(config_path, base_dir)
        return cls(specs, base_dir)

    def has_enabled_server(self, name: str) -> bool:
        client = self._clients.get(name)
        return client is not None and client.spec.enabled

    def get_client(self, name: str) -> StdioMcpClient | None:
        return self._clients.get(name)

    async def web_search(
        self,
        *,
        query: str,
        max_results: int | None = None,
        region: str | None = None,
        safesearch: str | None = None,
    ) -> tuple[dict[str, Any], bool]:
        q = (query or "").strip()
        if not q:
            return {"error": "query is required for web_search."}, True

        eff_max = max(1, min(10, int(max_results))) if max_results is not None else 5
        ddg_error: str | None = None
        client = self._clients.get("ddg-search")

        if client is not None and client.spec.enabled:
            args: dict[str, Any] = {"query": q, "maxResults": eff_max}
            if region:
                args["region"] = str(region).strip()
            if safesearch:
                args["safeSearch"] = str(safesearch).strip()
            try:
                res = await client.call_tool("search", args)
                if (
                    not res["is_error"]
                    and not is_empty_ddg_result(res["text"])
                    and is_relevant_search_text(q, res["text"])
                ):
                    return {
                        "query": q,
                        "provider": "ddg-search",
                        "results": res["text"],
                    }, False
                ddg_error = res["text"] or "DuckDuckGo returned no results."
                logger.info("ddg-search returned empty/irrelevant response; trying fallback for %r", q)
            except McpProxyError as exc:
                ddg_error = str(exc)
                logger.warning("ddg-search failed (%s); trying fallback for %r", exc, q)

        try:
            fb_text, fb_items, fb_provider = await self._web_retriever.search_with_provider(
                q,
                max_results=eff_max,
                normalizer=normalize_voice_text,
            )
            if fb_text and fb_items:
                return {
                    "query": q,
                    "provider": fb_provider or "web-search-fallback",
                    "results": fb_text,
                    "items": fb_items,
                }, False
        except Exception as exc:
            logger.warning("web_search fallback failed: %s", exc)
            if not ddg_error:
                ddg_error = str(exc)

        return {
            "query": q,
            "error": ddg_error or "Web search returned no results.",
            "spoken_hint": "Let the user know the web search came back empty or rate-limited and offer to retry or narrow the query.",
        }, True

    async def web_fetch(
        self,
        *,
        url: str,
        resolver: Callable[[str, int], list[Any]] | None = None,
    ) -> tuple[dict[str, Any], bool]:
        try:
            safe_url = validate_fetch_url(url, resolver=resolver)
        except ValueError as exc:
            return {
                "url": url,
                "error": f"Blocked URL: {exc}",
                "spoken_hint": "Explain briefly that fetching local or private network addresses is not permitted.",
            }, True

        # Reddit-aware routing: avoid JS/bot-blocked HTML scraping on Reddit pages
        reddit_target = parse_reddit_target(safe_url)
        if reddit_target is not None:
            if reddit_target.get("kind") == "post":
                payload, is_err = await self._reddit_retriever.fetch_post(
                    url_or_id=reddit_target["post_id"],
                    validator=lambda u: validate_fetch_url(u, resolver=resolver),
                    normalizer=normalize_voice_text,
                )
                payload["url"] = safe_url
                return payload, is_err
            if reddit_target.get("kind") == "subreddit":
                payload, is_err = await self._reddit_retriever.browse_subreddit(
                    subreddit=reddit_target["subreddit"],
                    sort=reddit_target.get("sort", "hot"),
                    normalizer=normalize_voice_text,
                )
                payload["url"] = safe_url
                if not is_err and "results" in payload:
                    payload["content"] = payload["results"]
                return payload, is_err

        ddg_error: str | None = None
        client = self._clients.get("ddg-search")
        if client is not None and client.spec.enabled and self._ddg_fetch_supported:
            try:
                res = await client.call_tool("fetchcontent", {"url": safe_url})
                if not res["is_error"] and not is_empty_ddg_result(res["text"]):
                    return {
                        "url": safe_url,
                        "provider": "ddg-search",
                        "content": res["text"],
                    }, False
                ddg_error = res["text"] or "Could not extract readable text from that page."
                logger.info("ddg-search fetchcontent empty/errored for %s; trying direct HTTP fallback", safe_url)
            except McpProxyError as exc:
                ddg_error = str(exc)
                if "未知工具" in ddg_error or "unknown tool" in ddg_error.lower():
                    self._ddg_fetch_supported = False
                logger.warning("ddg-search fetchcontent failed (%s); trying direct HTTP fallback", exc)

        try:
            direct = await self._web_retriever.direct_fetch(
                safe_url,
                validator=lambda u: validate_fetch_url(u, resolver=resolver),
                normalizer=normalize_voice_text,
            )
            if direct.get("content"):
                return {
                    "url": direct["url"],
                    "title": direct.get("title") or "",
                    "provider": "direct-http-fallback",
                    "content": direct["content"],
                }, False
        except ValueError as exc:
            return {
                "url": safe_url,
                "error": f"Blocked redirect URL: {exc}",
                "spoken_hint": "Explain briefly that the page redirected to a private or blocked network address.",
            }, True
        except Exception as exc:
            logger.warning("web_fetch direct HTTP fallback failed for %s: %s", safe_url, exc)
            if not ddg_error:
                ddg_error = str(exc)

        return {
            "url": safe_url,
            "error": ddg_error or "Could not extract readable text from that page.",
            "spoken_hint": "Let the user know that page could not be fetched or had no readable text.",
        }, True

    async def reddit_search(
        self,
        *,
        query: str,
        subreddit: str | None = None,
        sort: str = "relevance",
        time_filter: str = "all",
        limit: int = 5,
    ) -> tuple[dict[str, Any], bool]:
        return await self._reddit_retriever.search(
            query=query,
            subreddit=subreddit,
            sort=sort,
            time_filter=time_filter,
            limit=limit,
            normalizer=normalize_voice_text,
        )

    async def reddit_browse(
        self,
        *,
        subreddit: str,
        sort: str = "hot",
        time_filter: str = "day",
        limit: int = 5,
    ) -> tuple[dict[str, Any], bool]:
        return await self._reddit_retriever.browse_subreddit(
            subreddit=subreddit,
            sort=sort,
            time_filter=time_filter,
            limit=limit,
            normalizer=normalize_voice_text,
        )

    async def reddit_fetch_post(
        self,
        *,
        url_or_id: str,
        comment_limit: int = 5,
        resolver: Callable[[str, int], list[Any]] | None = None,
    ) -> tuple[dict[str, Any], bool]:
        return await self._reddit_retriever.fetch_post(
            url_or_id=url_or_id,
            comment_limit=comment_limit,
            validator=lambda u: validate_fetch_url(u, resolver=resolver),
            normalizer=normalize_voice_text,
        )

    def health(self) -> dict[str, Any]:
        return {name: client.health_snapshot() for name, client in self._clients.items()}

    async def shutdown(self) -> None:
        for client in self._clients.values():
            await client.close()
