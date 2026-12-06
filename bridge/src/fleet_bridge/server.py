from __future__ import annotations

import asyncio
import datetime
import hashlib
import hmac
import json
import logging
import os
import re
import time
import uuid
from contextlib import asynccontextmanager
from dataclasses import replace
from pathlib import Path
from typing import Any

from urllib.parse import parse_qs, unquote, urlparse

from fastapi import FastAPI, HTTPException, Query, Request, Response, WebSocket
from fastapi.responses import HTMLResponse, JSONResponse, RedirectResponse, StreamingResponse

from . import REPO_ROOT, get_bridge_version
from .adapters import (
    build_default_registry,
    discover_local_hermes_profiles,
    list_local_agy_conversations,
)
from .attachments import (
    AttachmentError,
    AttachmentStore,
    format_attachments_prompt_block,
)
from .auth import BridgeAuthVerifier, is_loopback_host
from .browser_hub import BrowserHub, BrowserHubError
from .chat_stream import (
    ChatRuntimeUnavailableError,
    ChatValidationError,
    parse_chat_stream_payload,
    select_chat_adapter,
    stream_chat_events,
)
from .chatgpt_archive import ChatGptArchive, MAX_BATCH_CONVERSATIONS
from .config import (
    BridgeConfig,
    TERMUX_DEPRECATION_WARNING,
    is_termux,
    resolve_default_data_dir,
)
from .device_registry import DeviceRegistry, PairedDevice
from .identity import load_or_create_bridge_identity
from .jobs import JobManager, WorkdirConflictError
from .mcp_proxy import McpProxyManager
from .memory import DEFAULT_SOURCE, Memory, normalize_source
from .oauth import (
    DEFAULT_OAUTH_SCOPES,
    OAUTH_SCOPES,
    OAuthError,
    OAuthStore,
    OAuthTokenPrincipal,
    allowed_tools_for_scopes,
    append_query_params,
    build_authorization_server_metadata,
    build_protected_resource_metadata,
    parse_scope_list,
    render_consent_html,
    resolve_oauth_public_url,
)
from .pairing import (
    error_status_for_code,
    format_protocol_error,
    handle_pair_complete,
    resolve_bridge_name,
    resolve_enabled_runtimes,
)
from .protocol import ErrorCode, ProtocolError
from .rooms import RoomManager
from .runtime_config import (
    ConfigValidationError,
    RuntimeConfigStore,
    build_update_bridge_config_properties,
)
from .skills import SkillRegistry
from .updater import BridgeUpdater, UpdateValidationError
from .voices import (
    DEFAULT_VOICE,
    VoiceNotFoundError,
    VoicePreviewNotConfiguredError,
    VoicePreviewService,
    VoiceSynthesisError,
)

logger = logging.getLogger(__name__)

PROTOCOL_VERSION = "2024-11-05"
STREAMABLE_DEFAULT_PROTOCOL_VERSION = "2025-06-18"
SUPPORTED_MCP_PROTOCOL_VERSIONS = ("2025-11-25", "2025-06-18", "2025-03-26", "2024-11-05")
SERVER_INFO = {"name": "pax-fleet-bridge", "version": get_bridge_version()}
BRIDGE_ROOT = Path(__file__).resolve().parents[2]
FLEET_CONTEXT_PATH = BRIDGE_ROOT / "fleet_context.md"
AUDIT_LOG_PATH = BRIDGE_ROOT / "logs" / "events.jsonl"

TOOL_DEFINITIONS: list[dict[str, Any]] = [
    {
        "name": "list_agents",
        "description": (
            "List all dispatchable agents configured in the bridge along with their capabilities "
            "and availability. Usually not needed if you already have the fleet briefing."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {},
        },
    },
    {
        "name": "dispatch_task",
        "description": (
            "Asynchronously start or resume a tracked background session on the exact local agent requested "
            "by the user (e.g. 'agy', 'hermes', 'hermes_worker', 'hermes_doer', or a local specialist profile). "
            "Ground the prompt strictly in the CURRENT active topic (never copy stale prior-call tasks unless explicitly asked), "
            "and if the user hasn't stated what to ask yet, clarify briefly instead of guessing. "
            "Returns a short handle (e.g. 'S4') plus all currently active sessions; an automatic fleet "
            "update arrives when finished. Pass session='S4' to resume a prior session, or worktree=true "
            "for coding/editing tasks on agy to run in an isolated git worktree."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "agent": {
                    "type": "string",
                    "description": "Exact target agent name matching what the user asked for (optional when resuming via session).",
                },
                "prompt": {
                    "type": "string",
                    "description": "Direct, self-contained instructions for the agent (include repo, issue number, and host when relevant).",
                },
                "session": {
                    "type": "string",
                    "description": "Optional short session handle (e.g. 'S4') or job_id to resume/continue an existing session.",
                },
                "title": {
                    "type": "string",
                    "description": "Optional short human-readable title for organizing this session.",
                },
                "worktree": {
                    "type": "boolean",
                    "description": "Set true for coding/editing tasks on local agy to create an isolated git worktree + branch automatically.",
                },
                "allow_concurrent": {
                    "type": "boolean",
                    "description": "Set true for read-only agy checks when another agy session is already running in the same directory.",
                },
                "skills": {
                    "type": "array",
                    "items": {"type": "string"},
                    "description": "Optional skill names (from manage_skills) to preload into the target agent for this task.",
                },
                "workdir": {
                    "type": "string",
                    "description": "Optional project/repo directory name or path (e.g. 'voicerr' or '~/code/voicerr') to run the agent in.",
                },
                "conversation_id": {
                    "type": "string",
                    "description": "Optional Antigravity conversation ID to resume an earlier agy task.",
                },
            },
            "required": ["prompt"],
        },
    },
    {
        "name": "list_sessions",
        "description": (
            "List and search tracked agent sessions across conversations (running, undelivered, completed, "
            "failed, cancelled, or interrupted) with short handles (S1, S2...), titles, branches, and resumable "
            "conversation IDs. Use whenever the user asks what sessions exist, what was opened earlier, or which "
            "session to resume or cancel."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "status": {
                    "type": "string",
                    "enum": ["all", "running", "undelivered", "completed", "failed", "cancelled", "interrupted"],
                    "description": "Optional status filter (default 'all').",
                },
                "agent": {
                    "type": "string",
                    "description": "Optional agent filter (e.g. 'agy', 'hermes', or a local specialist profile).",
                },
                "workdir": {
                    "type": "string",
                    "description": "Optional repo/workdir substring filter (e.g. 'voicerr').",
                },
                "query": {
                    "type": "string",
                    "description": "Optional keyword or issue/handle search (e.g. 'epic', 'issue-14', 'S4').",
                },
                "include_local_agy": {
                    "type": "boolean",
                    "description": "If true, also list saved local Antigravity CLI conversations on this machine.",
                },
                "limit": {
                    "type": "integer",
                    "description": "Optional max sessions to return (1-30, default 12).",
                },
            },
        },
    },
    {
        "name": "manage_skills",
        "description": (
            "Discover and load local SKILL.md workflows (voice, Antigravity, and Hermes skills) "
            "into your active session context. Use action='search' with a query to find relevant "
            "skills, action='list' to browse categories, or action='load' with an exact skill name."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "action": {
                    "type": "string",
                    "enum": ["search", "load", "list"],
                    "description": "Operation: 'search' by topic, 'load' full skill instructions, or 'list' categories.",
                },
                "query": {
                    "type": "string",
                    "description": "Search keywords (for action='search') or optional category filter (for action='list').",
                },
                "name": {
                    "type": "string",
                    "description": "Exact skill name to load (required for action='load').",
                },
            },
            "required": ["action"],
        },
    },
    {
        "name": "check_status",
        "description": (
            "Check authoritative live status of background sessions. Do not poll on a timer unprompted, "
            "but ALWAYS call check_status or list_sessions before claiming an agent is idle, before "
            "reporting what is currently running, or before cancelling when multiple sessions exist."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "session": {
                    "type": "string",
                    "description": "Optional short session handle (e.g. 'S4') or conversation ID.",
                },
                "job_id": {
                    "type": "string",
                    "description": "Optional internal job_id. Omit both to check all running, undelivered, and recent sessions.",
                },
                "include_raw": {
                    "type": "boolean",
                    "description": "Optional: set true with a specific session/job_id to include raw agent output when available in memory.",
                },
            },
        },
    },
    {
        "name": "cancel_task",
        "description": (
            "Cancel one or more running background sessions safely by short handle (e.g. session='S4'), "
            "job_id, agent, or all=true. Refuses to guess if multiple sessions match and always returns "
            "which session was cancelled plus which sessions are still running."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "session": {
                    "type": "string",
                    "description": "Short session handle (e.g. 'S4') to cancel.",
                },
                "job_id": {
                    "type": "string",
                    "description": "Optional internal job_id to cancel.",
                },
                "agent": {
                    "type": "string",
                    "description": "Optional agent name (cancels if exactly one session is running for that agent; otherwise lists matches).",
                },
                "all": {
                    "type": "boolean",
                    "description": "Set true to cancel all currently running sessions.",
                },
            },
        },
    },
    {
        "name": "room_manage",
        "description": (
            "Manage a live group conversation room during the voice call with ONE or MORE agents "
            "(e.g., action='create' with agents=['agy'] for just you, the user, and agy, or agents=['agy','hermes']). "
            "NEVER add unrequested agents to a room. Use 'join'/'leave' to add or remove agents, "
            "'interrupt' when the user redirects or cuts off agents, 'mute'/'unmute' to pause/resume agent replies, "
            "'status' or 'sync' (with after_seq) to check turns, or 'end' to close the room."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "action": {
                    "type": "string",
                    "enum": ["create", "join", "leave", "status", "mute", "unmute", "interrupt", "end", "sync", "list"],
                    "description": "Room lifecycle operation.",
                },
                "room_id": {
                    "type": "string",
                    "description": "Optional room ID; omit to target the active room for this call.",
                },
                "agents": {
                    "type": "array",
                    "items": {"type": "string"},
                    "description": "Agent names or aliases to invite (for create/join) or remove (for leave).",
                },
                "title": {
                    "type": "string",
                    "description": "Optional short topic title when creating a room.",
                },
                "after_seq": {
                    "type": "integer",
                    "description": "Sequence number to resume from (for action='sync').",
                },
                "max_auto_hops": {
                    "type": "integer",
                    "description": "Optional max consecutive agent-to-agent turns without human input (default 3).",
                },
            },
            "required": ["action"],
        },
    },
    {
        "name": "room_send",
        "description": (
            "Post a turn into the active live group conversation room. All joined agents receive the turn "
            "as shared context; specify addressee (e.g. 'agy', 'hermes', or 'all') or use @mentions to "
            "trigger replies concurrently."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "message": {
                    "type": "string",
                    "description": "The message or question to post to the room.",
                },
                "addressee": {
                    "type": "string",
                    "description": "Optional target agent name/alias, 'all', or comma-separated list (e.g. 'agy,hermes').",
                },
                "room_id": {
                    "type": "string",
                    "description": "Optional room ID; omit to target the active room.",
                },
                "request_reply": {
                    "type": "boolean",
                    "description": "Whether addressed agents should compose a reply (default true; false for context-only).",
                },
                "reply_to": {
                    "type": "integer",
                    "description": "Optional sequence number of the turn being replied to.",
                },
            },
            "required": ["message"],
        },
    },
    {
        "name": "get_bridge_config",
        "description": (
            "Inspect the bridge's current effective operational configuration (timeouts, effort, "
            "room TTLs, feature flags, local fleet agents), active runtime overrides vs startup defaults, "
            "and allowed bounds. Protected Tier-0 secrets and bootstrap paths are never exposed."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "keys": {
                    "type": "array",
                    "items": {"type": "string"},
                    "description": "Optional list of specific setting keys to inspect (e.g. ['agy_timeout_sec', 'hermes_run_budget_sec']).",
                },
            },
        },
    },
    {
        "name": "update_bridge_config",
        "description": (
            "Hot-apply one or more bounded bridge runtime settings (such as agy_timeout_sec, "
            "hermes_run_budget_sec, agy_effort, heartbeat_interval_sec, max_job_history, "
            "room_disconnect_grace_sec, room_idle_ttl_sec, memory_chars, enable_agy, enable_doer) "
            "without restarting the bridge. Changes persist atomically across restarts. "
            "Privileged Tier-2 settings (agy_skip_permissions) require confirmed=true after explicit user confirmation."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "updates": {
                    "type": "object",
                    "description": "Map of setting keys to new values (e.g. {'agy_timeout_sec': 1800}).",
                    "properties": build_update_bridge_config_properties(),
                },
                "confirmed": {
                    "type": "boolean",
                    "description": "Must be true after explicit user confirmation when modifying Tier-2 settings.",
                },
            },
            "required": ["updates"],
        },
    },
    {
        "name": "reset_bridge_config",
        "description": (
            "Revert one or more bridge runtime config overrides (or all overrides if keys is omitted) "
            "back to startup .env defaults and hot-apply immediately."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "keys": {
                    "type": "array",
                    "items": {"type": "string"},
                    "description": "Optional list of setting keys to reset. Omit to reset all runtime overrides.",
                },
            },
        },
    },
    {
        "name": "manage_fleet_agents",
        "description": (
            "List, update, enable, disable, add, or remove local fleet agent profiles on this bridge. "
            "Operational updates (timeout_sec, description, aliases, requires_approval, enable/disable) "
            "hot-apply immediately. Adding or removing agents requires confirmed=true."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "action": {
                    "type": "string",
                    "enum": ["list", "update", "enable", "disable", "add", "remove"],
                    "description": "Action to perform on local fleet agent profiles.",
                },
                "name": {
                    "type": "string",
                    "description": "Target local agent name (required for all actions except 'list').",
                },
                "updates": {
                    "type": "object",
                    "description": "Fields for 'update' or 'add' (timeout_sec, description, aliases, requires_approval, kind, profile, enabled).",
                    "properties": {
                        "timeout_sec": {
                            "type": "integer",
                            "minimum": 30,
                            "maximum": 7200,
                            "description": "Execution timeout in seconds (30-7200).",
                        },
                        "description": {
                            "type": "string",
                            "description": "Human-readable agent description (max 500 chars).",
                        },
                        "aliases": {
                            "type": "array",
                            "items": {"type": "string"},
                            "description": "Voice alias identifiers for this agent.",
                        },
                        "requires_approval": {
                            "type": "boolean",
                            "description": "Whether dispatching to this agent requires explicit user approval.",
                        },
                        "kind": {
                            "type": "string",
                            "enum": ["hermes", "agy"],
                            "description": "Local agent adapter type ('hermes' or 'agy', for 'add').",
                        },
                        "profile": {
                            "type": "string",
                            "description": "Optional local Hermes profile name (for 'add').",
                        },
                        "enabled": {
                            "type": "boolean",
                            "description": "Enable or disable the local agent.",
                        },
                        "rotate_daily": {
                            "type": "boolean",
                            "description": "Rotate local session daily (for 'add').",
                        },
                        "gateway_only": {
                            "type": "boolean",
                            "description": "Restrict agent to gateway-only mode (for 'add').",
                        },
                    },
                },
                "confirmed": {
                    "type": "boolean",
                    "description": "Must be true after explicit user confirmation for 'add' or 'remove'.",
                },
            },
            "required": ["action"],
        },
    },
    {
        "name": "check_bridge_updates",
        "description": (
            "Check whether this Pax bridge has updates available on its configured update channel "
            "('main' or 'stable'), report current vs latest version/SHA, commits behind, pre-flight "
            "readiness blockers (dirty tree, non-main branch, active jobs/rooms), and whether any "
            "connected Chrome browser extension is stale."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "refresh": {
                    "type": "boolean",
                    "description": "Set true to bypass the short update-check cache and fetch immediately from origin.",
                },
                "channel": {
                    "type": "string",
                    "enum": ["main", "stable"],
                    "description": "Optional channel override ('main' for origin/main, 'stable' for v*.*.* tags).",
                },
            },
        },
    },
    {
        "name": "update_bridge",
        "description": (
            "Tier-2 privileged action: safely update this Pax bridge from configured origin "
            "(origin/main or a validated v*.*.* release tag), sync dependencies if lockfiles changed, "
            "run a pre-restart import smoke test with automatic rollback on failure, optionally reload "
            "connected unpacked Chrome extensions, and restart the bridge service cleanly. "
            "ALWAYS get explicit verbal confirmation from the user before passing confirmed=true."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "target": {
                    "type": "string",
                    "description": "Optional target ref: 'main', 'origin/main', or a release tag like 'v0.4.1'. Omit for channel default.",
                },
                "force": {
                    "type": "boolean",
                    "description": "Set true to proceed even if background jobs or rooms are currently active (never bypasses dirty tree).",
                },
                "reload_extensions": {
                    "type": "boolean",
                    "description": "Whether to hot-reload connected unpacked Chrome extensions after updating (default true).",
                },
                "confirmed": {
                    "type": "boolean",
                    "description": "Must be true after explicit verbal confirmation from the user; otherwise returns confirmation_required=true.",
                },
            },
        },
    },
]


MEMORY_TOOLS = [
    {'name': name, 'description': description, 'inputSchema': {'type':'object','properties':fields,'required':required}}
    for name, description, fields, required in [
        (
            'remember_fact',
            (
                'Save a durable long-term fact or user preference to persistent voice memory. '
                'ONLY call when the user explicitly asks to save/store something long-term; '
                'do NOT call for casual conversational "remember that..." framing during a design discussion. '
                'If the user says "don\'t take a note" or rejects a saved fact, immediately call forget_memory with the returned id.'
            ),
            {'content': {'type': 'string', 'description': 'Accurate, concise durable fact to save.'}},
            ['content'],
        ),
        (
            'recall_memory',
            (
                'Search shared Pax memory or read turns from this or another device\'s conversation (phone, chrome, or chatgpt). '
                'Pass session_id="current" with order="asc" to read THIS ongoing session from turn 1, '
                'source="phone", source="chrome", or source="chatgpt" to inspect another channel\'s separate conversation, '
                'or query="..." to keyword-search across all channels and saved facts.'
            ),
            {
                'query': {'type': 'string', 'description': 'Optional keyword substring filter.'},
                'session_id': {'type': 'string', 'description': 'Optional session_id, or "current" for THIS active session.'},
                'source': {
                    'type': 'string',
                    'enum': ['all', 'phone', 'chrome', 'chatgpt'],
                    'description': 'Optional channel filter: "all" (default), "phone", "chrome", or "chatgpt".',
                },
                'order': {'type': 'string', 'enum': ['asc', 'desc'], 'description': 'Chronological order: "asc" (oldest first, best for reading a session from turn 1) or "desc" (newest first).'},
                'limit': {'type': 'integer', 'description': 'Max records to return (1-80, default 25).'},
            },
            [],
        ),
        (
            'forget_memory',
            'Forget specified memory records (pass id from remember_fact to undo a single mistaken note). Only omit all filters when explicitly asked to forget everything.',
            {'id': {'type': 'string'}, 'session_id': {'type': 'string'}, 'since': {'type': 'number'}},
            [],
        ),
    ]
]

CHATGPT_ARCHIVE_TOOLS: list[dict[str, Any]] = [
    {
        "name": "search_chatgpt_history",
        "description": (
            "BM25 full-text search across the user's locally imported ChatGPT conversation archive "
            "(OpenAI data exports and Chrome-synced threads). Returns ranked conversation matches "
            "with titles, dates, turn indices, and highlighted snippets. Follow up with "
            "get_chatgpt_conversation(conversation_id=...) to read full turns."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "query": {
                    "type": "string",
                    "description": "Search keywords or phrase (leave empty to list most recent archived conversations).",
                },
                "title": {
                    "type": "string",
                    "description": "Optional case-insensitive title substring filter.",
                },
                "gizmo_id": {
                    "type": "string",
                    "description": "Optional Custom GPT / Project gizmo_id filter.",
                },
                "after": {
                    "type": "string",
                    "description": "Optional lower bound date/timestamp (ISO YYYY-MM-DD or Unix seconds).",
                },
                "before": {
                    "type": "string",
                    "description": "Optional upper bound date/timestamp (ISO YYYY-MM-DD or Unix seconds).",
                },
                "limit": {
                    "type": "integer",
                    "description": "Max matches to return (1-50, default 12).",
                },
            },
            "required": [],
        },
        "annotations": {
            "readOnlyHint": True,
            "destructiveHint": False,
            "idempotentHint": True,
            "openWorldHint": False,
        },
    },
    {
        "name": "get_chatgpt_conversation",
        "description": (
            "Read paginated chronological turns from a specific imported ChatGPT conversation "
            "using its conversation_id from search_chatgpt_history."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "conversation_id": {
                    "type": "string",
                    "description": "ChatGPT conversation_id to fetch.",
                },
                "offset": {
                    "type": "integer",
                    "description": "Turn offset for pagination (default 0).",
                },
                "limit": {
                    "type": "integer",
                    "description": "Max turns to return (1-200, default 50).",
                },
            },
            "required": ["conversation_id"],
        },
        "annotations": {
            "readOnlyHint": True,
            "destructiveHint": False,
            "idempotentHint": True,
            "openWorldHint": False,
        },
    },
]

CHATGPT_CONNECTOR_TOOLS: list[dict[str, Any]] = [
    {
        "name": "search",
        "description": (
            "Search the user's personal Pax memory, saved facts, and imported ChatGPT archive. "
            "Returns ranked items with id, title, text snippet, and url; follow up with fetch(id) "
            "to retrieve full details."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "query": {
                    "type": "string",
                    "description": "Search query across Pax memory, facts, and archived ChatGPT threads.",
                },
                "limit": {
                    "type": "integer",
                    "description": "Max results to return (1-20, default 10).",
                },
            },
            "required": ["query"],
        },
        "annotations": {
            "readOnlyHint": True,
            "destructiveHint": False,
            "idempotentHint": True,
            "openWorldHint": False,
        },
    },
    {
        "name": "fetch",
        "description": (
            "Fetch the full content of a Pax memory record, saved fact, or archived ChatGPT "
            "conversation using an id returned by search."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "id": {
                    "type": "string",
                    "description": "Item identifier returned by search (e.g. 'fact:<id>', 'mem:<id>', or 'chatgpt:<conversation_id>').",
                },
            },
            "required": ["id"],
        },
        "annotations": {
            "readOnlyHint": True,
            "destructiveHint": False,
            "idempotentHint": True,
            "openWorldHint": False,
        },
    },
    {
        "name": "log_chatgpt_summary",
        "description": (
            "Save a concise summary or decision from the current ChatGPT conversation into Pax "
            "shared memory (tagged source='chatgpt') so Pax on phone, glasses, and Chrome can recall it."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "title": {
                    "type": "string",
                    "description": "Short topic title for this summary.",
                },
                "summary": {
                    "type": "string",
                    "description": "Concise summary of key decisions, conclusions, or next steps.",
                },
            },
            "required": ["title", "summary"],
        },
        "annotations": {
            "readOnlyHint": False,
            "destructiveHint": False,
            "idempotentHint": False,
            "openWorldHint": False,
        },
    },
]

_TOOL_ANNOTATION_DEFAULTS: dict[str, dict[str, bool]] = {
    "list_agents": {"readOnlyHint": True, "destructiveHint": False, "idempotentHint": True, "openWorldHint": False},
    "list_sessions": {"readOnlyHint": True, "destructiveHint": False, "idempotentHint": True, "openWorldHint": False},
    "check_status": {"readOnlyHint": True, "destructiveHint": False, "idempotentHint": True, "openWorldHint": False},
    "get_bridge_config": {"readOnlyHint": True, "destructiveHint": False, "idempotentHint": True, "openWorldHint": False},
    "check_bridge_updates": {"readOnlyHint": True, "destructiveHint": False, "idempotentHint": True, "openWorldHint": True},
    "browser_status": {"readOnlyHint": True, "destructiveHint": False, "idempotentHint": True, "openWorldHint": False},
    "browser_inspect": {"readOnlyHint": True, "destructiveHint": False, "idempotentHint": True, "openWorldHint": False},
    "recall_memory": {"readOnlyHint": True, "destructiveHint": False, "idempotentHint": True, "openWorldHint": False},
    "web_search": {"readOnlyHint": True, "destructiveHint": False, "idempotentHint": True, "openWorldHint": True},
    "web_fetch": {"readOnlyHint": True, "destructiveHint": False, "idempotentHint": True, "openWorldHint": True},
    "reddit_search": {"readOnlyHint": True, "destructiveHint": False, "idempotentHint": True, "openWorldHint": True},
    "reddit_browse": {"readOnlyHint": True, "destructiveHint": False, "idempotentHint": True, "openWorldHint": True},
    "reddit_fetch_post": {"readOnlyHint": True, "destructiveHint": False, "idempotentHint": True, "openWorldHint": True},
    "remember_fact": {"readOnlyHint": False, "destructiveHint": False, "idempotentHint": False, "openWorldHint": False},
    "dispatch_task": {"readOnlyHint": False, "destructiveHint": False, "idempotentHint": False, "openWorldHint": False},
    "manage_skills": {"readOnlyHint": False, "destructiveHint": False, "idempotentHint": False, "openWorldHint": False},
    "room_manage": {"readOnlyHint": False, "destructiveHint": False, "idempotentHint": False, "openWorldHint": False},
    "room_send": {"readOnlyHint": False, "destructiveHint": False, "idempotentHint": False, "openWorldHint": False},
    "update_bridge_config": {"readOnlyHint": False, "destructiveHint": False, "idempotentHint": True, "openWorldHint": False},
    "manage_fleet_agents": {"readOnlyHint": False, "destructiveHint": False, "idempotentHint": False, "openWorldHint": False},
    "forget_memory": {"readOnlyHint": False, "destructiveHint": True, "idempotentHint": True, "openWorldHint": False},
    "cancel_task": {"readOnlyHint": False, "destructiveHint": True, "idempotentHint": True, "openWorldHint": False},
    "reset_bridge_config": {"readOnlyHint": False, "destructiveHint": True, "idempotentHint": True, "openWorldHint": False},
    "update_bridge": {"readOnlyHint": False, "destructiveHint": True, "idempotentHint": False, "openWorldHint": True},
    "browser_command": {"readOnlyHint": False, "destructiveHint": True, "idempotentHint": False, "openWorldHint": False},
}


def _with_tool_annotations(tool: dict[str, Any]) -> dict[str, Any]:
    if "annotations" in tool:
        return tool
    defaults = _TOOL_ANNOTATION_DEFAULTS.get(
        tool.get("name", ""),
        {"readOnlyHint": False, "destructiveHint": False, "idempotentHint": False, "openWorldHint": False},
    )
    copy = dict(tool)
    copy["annotations"] = dict(defaults)
    return copy


def _negotiate_protocol_version(requested: Any, *, default_version: str = PROTOCOL_VERSION) -> str:
    if isinstance(requested, str) and requested.strip() in SUPPORTED_MCP_PROTOCOL_VERSIONS:
        return requested.strip()
    return default_version

WEB_TOOLS: list[dict[str, Any]] = [
    {
        "name": "web_search",
        "description": (
            "Search the web directly on-device (DuckDuckGo with automatic resilient fallback). "
            "Use for up-to-date facts, documentation, news, and quick research before escalating to remote agents."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "query": {
                    "type": "string",
                    "description": "Focused web search query.",
                },
                "max_results": {
                    "type": "integer",
                    "description": "Optional maximum number of results (1-10, default 5).",
                },
                "region": {
                    "type": "string",
                    "description": "Optional DuckDuckGo region code (e.g. 'us-en', 'wt-wt').",
                },
                "safesearch": {
                    "type": "string",
                    "enum": ["strict", "moderate", "off"],
                    "description": "Optional SafeSearch level.",
                },
            },
            "required": ["query"],
        },
    },
    {
        "name": "web_fetch",
        "description": (
            "Fetch and extract readable page text from a public http(s) URL (with direct HTTP readability "
            "and Reddit-aware fallbacks). Use after web_search to verify details from primary sources."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "url": {
                    "type": "string",
                    "description": "Public http:// or https:// URL to fetch.",
                },
            },
            "required": ["url"],
        },
    },
]

REDDIT_TOOLS: list[dict[str, Any]] = [
    {
        "name": "reddit_search",
        "description": (
            "Search Reddit posts directly by keyword, optionally scoped to a subreddit. "
            "Use for community discussions, hardware/software feedback, troubleshooting, or breaking news on Reddit."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "query": {
                    "type": "string",
                    "description": "Search keywords (e.g. 'Pixel 9 battery life' or 'Tailscale split DNS').",
                },
                "subreddit": {
                    "type": "string",
                    "description": "Optional subreddit name without r/ (e.g. 'LocalLLaMA', 'selfhosted', 'android').",
                },
                "sort": {
                    "type": "string",
                    "enum": ["relevance", "hot", "top", "new", "comments"],
                    "description": "Optional sort order (default 'relevance').",
                },
                "time_filter": {
                    "type": "string",
                    "enum": ["hour", "day", "week", "month", "year", "all"],
                    "description": "Optional time window (default 'all').",
                },
                "limit": {
                    "type": "integer",
                    "description": "Optional maximum posts to return (1-10, default 5).",
                },
            },
            "required": ["query"],
        },
    },
    {
        "name": "reddit_browse",
        "description": (
            "Browse a subreddit's post feed directly (hot, new, top, or rising). "
            "Returns concise post titles, scores, comment counts, and post IDs for voice summaries."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "subreddit": {
                    "type": "string",
                    "description": "Subreddit name with or without r/ (e.g. 'LocalLLaMA', 'worldnews').",
                },
                "sort": {
                    "type": "string",
                    "enum": ["hot", "new", "top", "rising"],
                    "description": "Optional feed sort (default 'hot').",
                },
                "time_filter": {
                    "type": "string",
                    "enum": ["hour", "day", "week", "month", "year", "all"],
                    "description": "Optional time window for sort='top' (default 'day').",
                },
                "limit": {
                    "type": "integer",
                    "description": "Optional maximum posts to return (1-10, default 5).",
                },
            },
            "required": ["subreddit"],
        },
    },
    {
        "name": "reddit_fetch_post",
        "description": (
            "Read a Reddit post and its top comments directly by Reddit post URL or post ID "
            "(from reddit_search or reddit_browse)."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "url_or_id": {
                    "type": "string",
                    "description": "Public Reddit post URL (https://www.reddit.com/r/.../comments/...) or post ID.",
                },
                "comment_limit": {
                    "type": "integer",
                    "description": "Optional maximum top comments to include (1-12, default 5).",
                },
            },
            "required": ["url_or_id"],
        },
    },
]

BROWSER_TOOLS: list[dict[str, Any]] = [
    {
        "name": "browser_status",
        "description": (
            "Check whether a Pax Chrome browser extension is connected to the bridge and list "
            "connected browsers and open tabs."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "client_id": {
                    "type": "string",
                    "description": "Optional specific browser clientId to inspect.",
                },
                "include_tabs": {
                    "type": "boolean",
                    "description": "If true (default), also fetch the open tabs list from the connected browser.",
                },
            },
        },
    },
    {
        "name": "browser_inspect",
        "description": (
            "Read the active (or specified) browser tab in one call: returns title, URL, "
            "visible text excerpt, and interactive DOM elements with selectors for clicking or typing."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "tab_id": {
                    "type": "integer",
                    "description": "Optional numeric Chrome tab ID; omit to inspect the active tab.",
                },
                "client_id": {
                    "type": "string",
                    "description": "Optional browser clientId when multiple browsers are connected.",
                },
                "max_elements": {
                    "type": "integer",
                    "description": "Optional max interactive DOM elements to include (default 60).",
                },
                "max_text_chars": {
                    "type": "integer",
                    "description": "Optional max visible text characters to include (default 6000).",
                },
            },
        },
    },
    {
        "name": "browser_command",
        "description": (
            "Execute any full-control command on a connected Pax Chrome browser extension. "
            "Supports tabs.* (list, active, create, navigate, reload, back, forward, focus, close, screenshot), "
            "windows.* (list, create, update, close), page.* (call, content, snapshot, eval), "
            "piton.resolveTab, dom.* (query, click, type, press, scroll, waitFor), cdp.* (attach, detach, targets, send), "
            "cookies.* (getAll, set, remove), history.search, bookmarks.*, downloads.*, and browser.methods."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "method": {
                    "type": "string",
                    "description": "Extension command method (e.g. 'tabs.create', 'tabs.navigate', 'dom.click', 'dom.type', 'page.call', 'page.eval', 'tabs.screenshot', 'cdp.send').",
                },
                "params": {
                    "type": "object",
                    "description": "Method parameters object (e.g. {'url': 'https://example.com', 'waitForLoad': true}).",
                },
                "client_id": {
                    "type": "string",
                    "description": "Optional browser clientId when multiple browsers are connected.",
                },
                "timeout_sec": {
                    "type": "number",
                    "description": "Optional command timeout in seconds (default 30).",
                },
            },
            "required": ["method"],
        },
    },
]

_PITON_ACTION_DESC = (
    'Piton CAD modeling action object (mm). Supports {"type":"steps","steps":[...]}, '
    '{"type":"feature","profiles":[...],"command":{...}}, {"type":"editProfile","profile":{...}}, '
    '{"type":"editFeature","command":{...}}, {"type":"deleteFeature","featureId":"..."}, '
    '{"type":"plate",...}, {"type":"editExtrude",...}. Load skill "piton-cad" for full schema.'
)

PITON_TOOLS: list[dict[str, Any]] = [
    {
        "name": "piton_inspect",
        "description": (
            "Inspect the active Piton CAD workspace/part via zero-banner window.pitonBridge: "
            "returns route, project, active part, revision history, feature tree, resolved hole centers, "
            "cap/side face supports, manual draft status, and pending preview. Optionally captures a 3D viewport screenshot."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "tab_id": {
                    "type": "integer",
                    "description": "Optional Chrome tab ID hosting Piton.",
                },
                "auto_open": {
                    "type": "boolean",
                    "description": "If true (default) and no Piton tab exists while Chrome is the active focused window, open Piton in the active window.",
                },
                "include_screenshot": {
                    "type": "boolean",
                    "description": "If true, capture a 3D viewport JPEG screenshot (default false).",
                },
                "camera_preset": {
                    "type": "string",
                    "enum": ["iso", "front", "top", "fit", "reset"],
                    "description": "Optional camera preset before capturing a screenshot.",
                },
                "client_id": {
                    "type": "string",
                    "description": "Optional browser clientId when multiple browsers are connected.",
                },
            },
        },
    },
    {
        "name": "piton_create_part",
        "description": (
            "Create a new Piton CAD Part (reusing or creating a Project if needed) via zero-banner window.pitonBridge. "
            "Optionally supply an initial modeling action to immediately stage a live 3D preview and capture a viewport screenshot."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "name": {
                    "type": "string",
                    "description": "Name for the new Part (e.g. 'Mounting Plate').",
                },
                "project_name": {
                    "type": "string",
                    "description": "Optional project name to reuse or create when starting from /projects.",
                },
                "project_id": {
                    "type": "string",
                    "description": "Optional existing project UUID.",
                },
                "action": {
                    "type": "object",
                    "description": f"Optional initial modeling action to immediately preview on the new Part. {_PITON_ACTION_DESC}",
                },
                "include_screenshot": {
                    "type": "boolean",
                    "description": "When action is supplied, capture an isometric 3D viewport screenshot (default true).",
                },
                "tab_id": {
                    "type": "integer",
                    "description": "Optional Chrome tab ID hosting Piton.",
                },
                "auto_open": {
                    "type": "boolean",
                    "description": "Auto-open Piton in the active focused Chrome window if no Piton tab exists (default true).",
                },
                "client_id": {
                    "type": "string",
                    "description": "Optional browser clientId when multiple browsers are connected.",
                },
            },
            "required": ["name"],
        },
    },
    {
        "name": "piton_preview",
        "description": (
            "Evaluate a typed Piton CAD modeling action off-screen and stage a live uncommitted 3D preview "
            "in Piton with zero debugger banner. Returns bounding box, volume, triangle count, feature IDs, "
            "proposalKey, and a 3D viewport screenshot. Never silently commits."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "action": {
                    "type": "object",
                    "description": _PITON_ACTION_DESC,
                },
                "expected_revision_id": {
                    "type": "string",
                    "description": "Optional expected current revision pointer for optimistic concurrency check.",
                },
                "include_screenshot": {
                    "type": "boolean",
                    "description": "Capture a 3D viewport screenshot after staging the preview (default true).",
                },
                "camera_preset": {
                    "type": "string",
                    "enum": ["iso", "front", "top", "fit", "reset"],
                    "description": "Camera preset before capturing screenshot (default 'iso').",
                },
                "tab_id": {
                    "type": "integer",
                    "description": "Optional Chrome tab ID hosting Piton.",
                },
                "client_id": {
                    "type": "string",
                    "description": "Optional browser clientId when multiple browsers are connected.",
                },
            },
            "required": ["action"],
        },
    },
    {
        "name": "piton_commit",
        "description": (
            "Explicitly commit a previously previewed Piton CAD candidate into immutable SQLite/OPFS revision history "
            "using the exact proposal_key returned by piton_preview or piton_create_part."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "proposal_key": {
                    "type": "string",
                    "description": "Exact proposalKey returned by piton_preview or piton_create_part.",
                },
                "tab_id": {
                    "type": "integer",
                    "description": "Optional Chrome tab ID hosting Piton.",
                },
                "client_id": {
                    "type": "string",
                    "description": "Optional browser clientId when multiple browsers are connected.",
                },
            },
            "required": ["proposal_key"],
        },
    },
    {
        "name": "piton_cancel",
        "description": (
            "Discard the current uncommitted Piton CAD preview and restore the committed revision without mutating history."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "proposal_key": {
                    "type": "string",
                    "description": "Optional proposalKey to verify before cancelling.",
                },
                "tab_id": {
                    "type": "integer",
                    "description": "Optional Chrome tab ID hosting Piton.",
                },
                "client_id": {
                    "type": "string",
                    "description": "Optional browser clientId when multiple browsers are connected.",
                },
            },
        },
    },
    {
        "name": "piton_camera",
        "description": (
            "Adjust the Piton 3D viewport camera (iso, front, top, fit, reset, roll) and optionally capture "
            "a viewport screenshot with zero Chrome debugger banner."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "preset": {
                    "type": "string",
                    "enum": ["iso", "front", "top", "fit", "reset", "roll"],
                    "description": "Camera preset or action.",
                },
                "capture": {
                    "type": "boolean",
                    "description": "Capture a JPEG viewport screenshot after moving the camera (default true).",
                },
                "tab_id": {
                    "type": "integer",
                    "description": "Optional Chrome tab ID hosting Piton.",
                },
                "client_id": {
                    "type": "string",
                    "description": "Optional browser clientId when multiple browsers are connected.",
                },
            },
            "required": ["preset"],
        },
    },
]

PITON_TOOL_NAMES = frozenset(t["name"] for t in PITON_TOOLS)


_MAX_MEDIA_UPLOAD_BYTES = 25 * 1024 * 1024
_SAFE_MEDIA_FILENAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,127}$")
_SAFE_MEDIA_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$")
_SHA256_HEX_RE = re.compile(r"^[0-9a-fA-F]{64}$")
_CONTENT_TYPE_EXT: dict[str, str] = {
    "image/jpeg": ".jpg",
    "image/jpg": ".jpg",
    "image/png": ".png",
    "image/webp": ".webp",
    "image/heic": ".heic",
    "image/heif": ".heif",
}


def _load_fleet_instructions() -> str:
    if FLEET_CONTEXT_PATH.is_file():
        try:
            return FLEET_CONTEXT_PATH.read_text(encoding="utf-8").strip()
        except Exception as exc:
            logger.warning("Failed to read %s: %s", FLEET_CONTEXT_PATH, exc)
    return (
        "This bridge exposes only its own local agents (default 'hermes'). "
        "Confirm dispatches briefly without speaking job IDs aloud, "
        "and wait for [Fleet update] push-back notifications."
    )


def _build_bridge_scope_header(
    *,
    bridge_id: str,
    bridge_name: str,
    agents: list[dict[str, Any]],
) -> str:
    label = bridge_name.strip() or "pax-fleet-bridge"
    id_part = f" ({bridge_id})" if bridge_id else ""
    available_agents = [
        a["name"]
        for a in agents
        if a.get("available") and not a.get("gateway_only")
    ]
    roster = ", ".join(available_agents) if available_agents else "none"
    return (
        f"Bridge: {label}{id_part} — local agents: [{roster}]\n"
        "Scope: This bridge executes only its own locally registered agents directly on this host "
        "(no SSH relays). Dispatch to agents on other machines directly through their paired bridges."
    )


def _validate_media_filename(raw: str) -> str:
    cleaned = raw.strip()
    if (
        not cleaned
        or ".." in cleaned
        or "/" in cleaned
        or "\\" in cleaned
        or "\x00" in cleaned
        or not _SAFE_MEDIA_FILENAME_RE.match(cleaned)
        or Path(cleaned).name != cleaned
    ):
        raise HTTPException(
            status_code=400,
            detail=f"Invalid filename {raw!r}: must be a simple filename without path traversal.",
        )
    return cleaned


def _validate_media_id(raw: str) -> str:
    cleaned = raw.strip()
    if not cleaned or ".." in cleaned or not _SAFE_MEDIA_ID_RE.match(cleaned):
        raise HTTPException(
            status_code=400,
            detail=f"Invalid capture id {raw!r}.",
        )
    return cleaned


def _audit_event(event_type: str, data: dict[str, Any]) -> None:
    try:
        AUDIT_LOG_PATH.parent.mkdir(parents=True, exist_ok=True)
        safe_fields: dict[str, Any] = {}
        for k in (
            "active_sessions",
            "elapsed_ms",
            "is_error",
            "tool",
            "job_id",
            "handle",
            "agent",
            "status",
            "room_id",
            "caller",
            "action",
            "changes",
            "reset_keys",
            "confirmed",
            "from_version",
            "to_version",
            "from_sha",
            "to_sha",
            "target_ref",
            "rolled_back",
            "blocking_reasons",
            "extensions_reloaded",
            "force",
            "media_id",
            "attachment_id",
            "filename",
            "size_bytes",
        ):
            if k in data and data[k] is not None:
                safe_fields[k] = data[k]
        if data.get("session_id"):
            safe_fields["session"] = str(data["session_id"])[:8]
        record = {
            "ts": round(time.time(), 3),
            "iso": time.strftime("%Y-%m-%dT%H:%M:%S%z"),
            "event": event_type,
            **safe_fields,
        }
        if AUDIT_LOG_PATH.exists() and AUDIT_LOG_PATH.stat().st_size > 1024 * 1024:
            AUDIT_LOG_PATH.replace(AUDIT_LOG_PATH.with_suffix('.old'))
        with open(AUDIT_LOG_PATH, 'a', encoding='utf-8', opener=lambda p,f: os.open(p,f,0o600)) as fh:
            fh.write(json.dumps(record, ensure_ascii=False) + "\n")
    except Exception:
        logger.debug("Failed writing audit event", exc_info=True)


class SseSessionRegistry:
    def __init__(self) -> None:
        self._sessions: dict[str, asyncio.Queue[dict[str, Any]]] = {}

    def create(self) -> tuple[str, asyncio.Queue[dict[str, Any]]]:
        session_id = uuid.uuid4().hex
        queue: asyncio.Queue[dict[str, Any]] = asyncio.Queue()
        self._sessions[session_id] = queue
        logger.info("SSE session opened: %s (total=%d)", session_id, len(self._sessions))
        _audit_event("sse_open", {"session_id": session_id, "active_sessions": len(self._sessions)})
        return session_id, queue

    def remove(self, session_id: str) -> None:
        if session_id in self._sessions:
            del self._sessions[session_id]
            logger.info("SSE session closed: %s (total=%d)", session_id, len(self._sessions))
            _audit_event("sse_close", {"session_id": session_id, "active_sessions": len(self._sessions)})

    def get(self, session_id: str) -> asyncio.Queue[dict[str, Any]] | None:
        return self._sessions.get(session_id)

    async def broadcast(self, message: dict[str, Any]) -> None:
        method = message.get("method")
        params = message.get("params") or {}
        _audit_event(
            "sse_push",
            {
                "method": method,
                "active_sessions": len(self._sessions),
                "job_id": params.get("job_id"),
                "agent": params.get("agent"),
                "status": params.get("status"),
                "summary": params.get("summary"),
            },
        )
        if not self._sessions:
            logger.info("No active SSE clients to receive notification: %s", method)
            return
        logger.info(
            "Pushing %s to %d SSE client(s)",
            method,
            len(self._sessions),

        )
        for sid, queue in list(self._sessions.items()):
            await queue.put(message)
            logger.debug("Queued server notification for SSE session %s", sid)

    def count(self) -> int:
        return len(self._sessions)


def _is_loopback_host(host: str | None) -> bool:
    return is_loopback_host(host)


async def verify_bridge_auth(request: Request, cfg: BridgeConfig) -> PairedDevice | None:
    """Enforce bridge-level Ed25519 request authentication with replay protection.

    - Always verifies X-Pax-* Ed25519 request signatures against the SQLite paired_devices
      registry with ±60s timestamp skew enforcement and bounded TTL nonce replay protection.
    - When no X-Pax-* headers are sent and legacy transition mode is enabled
      (FLEET_ALLOW_LEGACY_BEARER=1 with FLEET_BEARER_TOKEN set), allows matching
      `Authorization: Bearer <token>` with a deprecation warning.
    - When FLEET_BEARER_TOKEN is unset and both bridge bind host and client peer are
      loopback (local loopback dev/test mode), allows loopback requests without headers.
    """
    verifier: BridgeAuthVerifier | None = getattr(request.app.state, "auth_verifier", None)
    if verifier is not None:
        return await verifier.verify(request)

    # Fallback if called outside create_app() without app.state.auth_verifier attached.
    if cfg.allow_legacy_bearer and cfg.bearer_token:
        scheme, _, token = request.headers.get("authorization", "").partition(" ")
        if (
            scheme.lower() == "bearer"
            and token
            and hmac.compare_digest(token.encode(), cfg.bearer_token.encode())
        ):
            return None
        raise ProtocolError(ErrorCode.AUTH_HEADERS_MISSING, "Missing X-Pax-* authentication headers.")

    peer_host = request.client.host if request.client else None
    has_fwd = any(
        (request.headers.get(h) or "").strip()
        for h in ("x-forwarded-for", "x-forwarded-proto", "x-forwarded-host", "forwarded", "x-real-ip", "cf-connecting-ip")
    )
    if (
        not cfg.bearer_token
        and not cfg.oauth_enabled
        and not has_fwd
        and _is_loopback_host(cfg.host)
        and _is_loopback_host(peer_host)
    ):
        return None
    raise ProtocolError(
        ErrorCode.AUTH_HEADERS_MISSING,
        "Missing X-Pax-* authentication headers.",
    )


def _resolve_client_source(
    raw: str | None = None,
    *,
    client_name: str | None = None,
    session_id: str | None = None,
) -> str:
    if raw and str(raw).strip():
        return normalize_source(raw)
    if client_name and str(client_name).strip():
        return normalize_source(client_name)
    if session_id and str(session_id).startswith("browser-"):
        return "chrome"
    return DEFAULT_SOURCE


def _format_caller_identity(
    device: PairedDevice | None,
    *,
    transport: str,
    session_id: str | None = None,
) -> str:
    if device is not None:
        return f"device:{device.device_id}"
    if session_id:
        return f"{transport}:{session_id[:8]}"
    return transport


def create_app(
    config: BridgeConfig | None = None,
    *,
    updater: BridgeUpdater | None = None,
    oauth_store: OAuthStore | None = None,
) -> FastAPI:
    base_cfg = config or BridgeConfig.from_env()
    namespace = base_cfg.context_namespace
    raw_env_data_dir = os.getenv("FLEET_DATA_DIR", "").strip()
    data_dir = base_cfg.data_dir or (
        Path(raw_env_data_dir).expanduser() if raw_env_data_dir else resolve_default_data_dir()
    )
    config_store = RuntimeConfigStore(base_cfg, data_dir)

    def current_cfg() -> BridgeConfig:
        return config_store.effective_config

    cfg = current_cfg()
    memory = Memory(data_dir, memory_chars=cfg.memory_chars)
    chatgpt_archive = ChatGptArchive(data_dir)
    identity = load_or_create_bridge_identity(data_dir)
    oauth = oauth_store or OAuthStore(
        data_dir,
        signing_secret=hashlib.sha256(b"pax-oauth-csrf-v1:" + identity.seed).digest(),
        access_ttl_sec=base_cfg.oauth_access_ttl_sec,
        refresh_ttl_sec=base_cfg.oauth_refresh_ttl_sec,
    )
    device_registry = DeviceRegistry(data_dir)
    auth_verifier = BridgeAuthVerifier(cfg=base_cfg, registry=device_registry)
    bridge_display_name = resolve_bridge_name(base_cfg)
    session_incognito: dict[str, bool] = {}
    session_source: dict[str, str] = {}
    streamable_sessions: dict[str, dict[str, Any]] = {}
    pools: dict[tuple[str, int, str | None], tuple[JobManager, dict[str, tuple[str, str] | str], RoomManager]] = {}
    warm_sessions: dict[tuple[str, int, str], tuple[str, float]] = {}

    sessions = SseSessionRegistry()
    skills = SkillRegistry(list(cfg.skill_dirs))
    mcp_proxy = McpProxyManager.from_file(cfg.mcp_servers_file, BRIDGE_ROOT)
    browser_hub = BrowserHub(
        bearer_token=cfg.bearer_token,
        bind_host=cfg.host,
        screenshots_dir=data_dir / "browser_screenshots",
    )
    voice_previews = VoicePreviewService(
        data_dir / "voice_previews",
        api_key=cfg.gemini_api_key,
        model=cfg.voice_preview_model,
        default_text=cfg.voice_preview_text,
    )
    bridge_updater = updater or BridgeUpdater(
        repo_root=REPO_ROOT,
        bridge_root=BRIDGE_ROOT,
        get_channel=lambda: current_cfg().update_channel,
        get_active_jobs=lambda: sum(pool.active_job_count() for pool, _, _ in pools.values()),
        get_active_rooms=lambda: sum(
            sum(1 for r in pool_rooms.list_rooms() if r.get("status") != "ended")
            for _, _, pool_rooms in pools.values()
        ),
        browser_hub=browser_hub,
        termux_mode=base_cfg.termux_mode,
    )
    captures_dir = base_cfg.captures_dir or (data_dir / "captures")
    attachment_store = AttachmentStore(data_dir / "attachments")
    discovered_local_agents = (
        discover_local_hermes_profiles(cfg.hermes_bin)
        if cfg.discover_local_profiles
        else ()
    )

    def _agent_metadata() -> list[dict[str, Any]]:
        if pools:
            return next(iter(pools.values()))[0].list_agents()
        registry = build_default_registry(
            current_cfg(),
            skill_loader=skills.load,
            discovered_local_agents=discovered_local_agents,
        )
        result: list[dict[str, Any]] = []
        for adapter in registry.values():
            entry: dict[str, Any] = {
                "name": adapter.info.name,
                "kind": adapter.info.kind,
                "available": adapter.info.available,
                "busy": adapter.is_busy,
                "description": adapter.info.description,
            }
            if adapter.info.aliases:
                entry["aliases"] = list(adapter.info.aliases)
            if adapter.info.profile:
                entry["profile"] = adapter.info.profile
            if adapter.info.requires_approval:
                entry["requires_approval"] = True
            if adapter.info.gateway_only:
                entry["gateway_only"] = True
            result.append(entry)
        return result

    def _get_pool(sid: str, private: bool) -> tuple[JobManager, dict[str, tuple[str, str] | str], RoomManager, int]:
        eff = current_cfg()
        enabled, epoch = memory.settings(namespace)
        ephemeral = private or not enabled
        key = (namespace, epoch, sid if ephemeral else None)
        if key not in pools:
            scoped = replace(
                eff,
                hermes_session=None if ephemeral else f"{eff.hermes_session}-e{epoch}",
                hermes_doer_session=None if ephemeral else f"{eff.hermes_doer_session}-e{epoch}",
            )
            origins: dict[str, tuple[str, str] | str] = {}

            async def _deliver_to_targets(
                message: dict[str, Any],
                *,
                target_sid: str,
                target_source: str,
                strict_owner: bool,
                allow_cross_channel_fallback: bool,
            ) -> int:
                if strict_owner:
                    q = sessions.get(target_sid)
                    if q is not None:
                        await q.put(message)
                        return 1
                    return 0

                # 1. Deliver strictly to the originating SSE session when it is still live
                # so concurrent phone and Chrome conversations never interrupt each other.
                if (
                    target_sid
                    and target_sid in session_incognito
                    and not session_incognito[target_sid]
                ):
                    q = sessions.get(target_sid)
                    if q is not None:
                        await q.put(message)
                        return 1

                # 2. Origin disconnected/reconnected: prefer active non-incognito sessions on the same channel
                delivered = 0
                same_channel_targets = [
                    t
                    for t, is_incog in list(session_incognito.items())
                    if not is_incog and session_source.get(t, DEFAULT_SOURCE) == target_source
                ]
                for t in same_channel_targets:
                    q = sessions.get(t)
                    if q is not None:
                        await q.put(message)
                        delivered += 1
                if delivered > 0 or not allow_cross_channel_fallback:
                    return delivered

                # 3. Last-resort fallback: deliver to any active non-incognito session so completed jobs aren't lost
                for t, is_incog in list(session_incognito.items()):
                    if not is_incog:
                        q = sessions.get(t)
                        if q is not None:
                            await q.put(message)
                            delivered += 1
                return delivered

            async def notify(message: dict[str, Any]) -> None:
                if memory.settings(namespace)[1] != epoch:
                    return
                data = message["params"]
                raw_origin = origins.pop(data["job_id"], ("", DEFAULT_SOURCE))
                if isinstance(raw_origin, tuple):
                    origin_sid, origin_source = raw_origin
                else:
                    origin_sid = str(raw_origin or "")
                    origin_source = session_source.get(origin_sid, DEFAULT_SOURCE)
                if not ephemeral:
                    memory.put(
                        namespace,
                        origin_sid,
                        "agent_summary",
                        f"[Result {data.get('handle', '')} <- {data['agent']}] {data['summary']}".replace("  ", " "),
                        source=origin_source,
                    )
                    memory.put(
                        namespace,
                        origin_sid,
                        "job",
                        json.dumps(
                            {
                                "handle": data.get("handle"),
                                "agent": data["agent"],
                                "title": data.get("title"),
                                "status": data["status"],
                                "conversation_id": data.get("conversation_id"),
                                "branch": data.get("branch"),
                                "links": data.get("links", []),
                                "summary": data["summary"][:2000],
                            }
                        ),
                        data["job_id"],
                        source=origin_source,
                    )
                outgoing_params = dict(data)
                outgoing_params.setdefault("bridge_id", identity.bridge_id)
                outgoing_params.setdefault("bridge_name", bridge_display_name)
                outgoing_params.setdefault("source", origin_source)
                outgoing_message = {
                    **message,
                    "params": outgoing_params,
                }
                delivered_count = await _deliver_to_targets(
                    outgoing_message,
                    target_sid=sid if ephemeral else origin_sid,
                    target_source=origin_source,
                    strict_owner=ephemeral,
                    allow_cross_channel_fallback=not ephemeral,
                )
                if delivered_count > 0:
                    pool_entry = pools.get(key)
                    if pool_entry is not None:
                        pool_entry[0].mark_delivered(data["job_id"])
                    if not ephemeral:
                        memory.mark_sessions_delivered(namespace, [data["job_id"]])

            async def notify_room(message: dict[str, Any]) -> None:
                if memory.settings(namespace)[1] != epoch:
                    return
                raw_params = dict(message.get("params") or {})
                is_private_room = bool(raw_params.pop("private", ephemeral))
                owner_sid = str(raw_params.pop("owner_session_id", sid) or sid)
                owner_source = session_source.get(owner_sid, DEFAULT_SOURCE)
                raw_params.setdefault("bridge_id", identity.bridge_id)
                raw_params.setdefault("bridge_name", bridge_display_name)
                raw_params.setdefault("source", owner_source)
                outgoing = {
                    "jsonrpc": "2.0",
                    "method": message.get("method"),
                    "params": raw_params,
                }
                if (
                    not ephemeral
                    and not is_private_room
                    and message.get("method") == "notifications/room_turn"
                    and raw_params.get("kind") == "agent"
                ):
                    memory.put(
                        namespace,
                        owner_sid,
                        "agent_summary",
                        f"[Room {raw_params.get('room_id')} #{raw_params.get('seq')} <- {raw_params.get('speaker')}] {raw_params.get('text', '')}",
                        source=owner_source,
                    )
                await _deliver_to_targets(
                    outgoing,
                    target_sid=owner_sid,
                    target_source=owner_source,
                    strict_owner=ephemeral or is_private_room,
                    allow_cross_channel_fallback=False,
                )

            pool_jobs_inst = JobManager(
                build_default_registry(
                    scoped,
                    skill_loader=skills.load,
                    discovered_local_agents=discovered_local_agents,
                ),
                notify,
                eff.max_job_history,
                memory=memory,
                namespace=namespace,
                ephemeral=ephemeral,
            )
            pool_rooms_inst = RoomManager(
                pool_jobs_inst,
                notify_room,
                disconnect_grace_sec=eff.room_disconnect_grace_sec,
                idle_ttl_sec=eff.room_idle_ttl_sec,
            )
            pools[key] = (pool_jobs_inst, origins, pool_rooms_inst)
        pool_jobs, pool_origins, pool_rooms = pools[key]
        return pool_jobs, pool_origins, pool_rooms, epoch

    def _apply_live_config() -> BridgeConfig:
        eff = current_cfg()
        app.state.config = eff
        memory.set_memory_chars(eff.memory_chars)
        voice_previews.update_settings(
            model=eff.voice_preview_model,
            default_text=eff.voice_preview_text,
        )
        for (_pool_ns, pool_epoch, pool_sid), (pool_jobs, _, pool_rooms) in list(pools.items()):
            ephemeral = pool_sid is not None
            scoped = replace(
                eff,
                hermes_session=None if ephemeral else f"{eff.hermes_session}-e{pool_epoch}",
                hermes_doer_session=None if ephemeral else f"{eff.hermes_doer_session}-e{pool_epoch}",
            )
            pool_jobs.refresh_adapters(
                build_default_registry(
                    scoped,
                    skill_loader=skills.load,
                    discovered_local_agents=discovered_local_agents,
                )
            )
            pool_jobs.set_max_history(eff.max_job_history)
            pool_rooms.update_timers(
                disconnect_grace_sec=eff.room_disconnect_grace_sec,
                idle_ttl_sec=eff.room_idle_ttl_sec,
            )
        return eff

    def manager(sid: str, private: bool) -> tuple[JobManager, dict[str, str], int]:
        pool_jobs, pool_origins, _, epoch = _get_pool(sid, private)
        return pool_jobs, pool_origins, epoch

    def room_manager(sid: str, private: bool) -> RoomManager:
        _, _, pool_rooms, _ = _get_pool(sid, private)
        return pool_rooms

    @asynccontextmanager
    async def lifespan(_app: FastAPI):
        async def sweep():
            while True:
                await asyncio.sleep(3600)
                memory.sweep()
                device_registry.prune_expired_tokens()
                oauth.prune_expired()

        cleaner = asyncio.create_task(sweep())
        if cfg.termux_mode or is_termux():
            logger.warning("%s", TERMUX_DEPRECATION_WARNING)
        agents_meta = _agent_metadata()
        logger.info(
            "Fleet MCP bridge v%s ready (bridge_id=%s, context=%s, skills=%d, mcp=%s, agents=%s)",
            SERVER_INFO["version"],
            identity.bridge_id,
            FLEET_CONTEXT_PATH.name if FLEET_CONTEXT_PATH.is_file() else "fallback",
            skills.count(),
            ", ".join(
                f"{name}({info.get('status')})" for name, info in mcp_proxy.health().items()
            )
            or "none",
            ", ".join(
                f"{a['name']}({'ok' if a['available'] else 'missing'})"
                for a in agents_meta
            ),
        )
        try:
            yield
        finally:
            cleaner.cancel()
            await asyncio.gather(cleaner, return_exceptions=True)
            for pool, _, pool_rooms in pools.values():
                await pool_rooms.shutdown()
                await pool.shutdown()
            await browser_hub.shutdown()
            await mcp_proxy.shutdown()
            await auth_verifier.shutdown()
            device_registry.close()
            if oauth_store is None:
                oauth.close()
            chatgpt_archive.close()
            memory.db.close()

    app = FastAPI(title="Pax Fleet MCP SSE Bridge", version=SERVER_INFO["version"], lifespan=lifespan)

    @app.middleware("http")
    async def mcp_oauth_cors_middleware(request: Request, call_next):
        path = request.url.path
        is_public_mcp_surface = (
            path == "/mcp"
            or path.startswith("/.well-known/")
            or path.startswith("/oauth/")
        )
        if not is_public_mcp_surface:
            return await call_next(request)

        cors_headers = {
            "Access-Control-Allow-Origin": "*",
            "Access-Control-Allow-Methods": "GET, POST, DELETE, OPTIONS",
            "Access-Control-Allow-Headers": "Authorization, Content-Type, Accept, Mcp-Session-Id, Mcp-Protocol-Version, X-Pax-Client",
            "Access-Control-Expose-Headers": "Mcp-Session-Id, WWW-Authenticate",
        }
        if request.method == "OPTIONS":
            return Response(status_code=204, headers=cors_headers)

        response = await call_next(request)
        for k, v in cors_headers.items():
            response.headers.setdefault(k, v)
        return response

    @app.exception_handler(ProtocolError)
    async def handle_protocol_error(_request: Request, exc: ProtocolError) -> JSONResponse:
        return JSONResponse(
            format_protocol_error(exc.code, exc.message),
            status_code=error_status_for_code(exc.code),
        )

    app.state.config = current_cfg()
    app.state.runtime_config = config_store
    app.state.apply_live_config = _apply_live_config
    app.state.identity = identity
    app.state.device_registry = device_registry
    app.state.auth_verifier = auth_verifier
    app.state.sessions = sessions
    app.state.skills = skills
    app.state.mcp_proxy = mcp_proxy
    app.state.browser_hub = browser_hub
    app.state.memory = memory
    app.state.chatgpt_archive = chatgpt_archive
    app.state.oauth_store = oauth
    app.state.voice_previews = voice_previews
    app.state.captures_dir = captures_dir
    app.state.attachment_store = attachment_store
    app.state.updater = bridge_updater
    app.state.get_manager = manager
    app.state.get_room_manager = room_manager

    @app.post("/api/v1/media/upload")
    @app.post("/api/v1/glasses/captures")
    async def api_upload_media(
        request: Request,
        filename: str | None = Query(default=None),
        id: str | None = Query(default=None),
        capture_id: str | None = Query(default=None),
        sha256: str | None = Query(default=None),
        caption: str | None = Query(default=None),
    ) -> JSONResponse:
        device = await verify_bridge_auth(request, current_cfg())
        raw_body = await request.body()
        if not raw_body:
            raise HTTPException(status_code=400, detail="Media upload body must not be empty.")
        if len(raw_body) > _MAX_MEDIA_UPLOAD_BYTES:
            raise HTTPException(
                status_code=413,
                detail=f"Media upload exceeds maximum size of {_MAX_MEDIA_UPLOAD_BYTES} bytes.",
            )

        raw_id = (
            id
            or capture_id
            or request.headers.get("x-pax-capture-id")
            or f"cap_{uuid.uuid4().hex[:12]}"
        )
        media_id = _validate_media_id(raw_id)

        raw_filename = filename or request.headers.get("x-pax-filename")
        if raw_filename:
            safe_filename = _validate_media_filename(raw_filename)
        else:
            content_type = (request.headers.get("content-type") or "").split(";", 1)[0].strip().lower()
            ext = _CONTENT_TYPE_EXT.get(content_type, ".jpg")
            safe_filename = _validate_media_filename(f"{media_id}{ext}")

        actual_sha256 = hashlib.sha256(raw_body).hexdigest()
        raw_expected_sha = (sha256 or request.headers.get("x-pax-sha256") or "").strip()
        if raw_expected_sha:
            if not _SHA256_HEX_RE.match(raw_expected_sha):
                raise HTTPException(
                    status_code=400,
                    detail="Expected sha256 must be a 64-character hexadecimal string.",
                )
            if not hmac.compare_digest(actual_sha256, raw_expected_sha.lower()):
                raise HTTPException(
                    status_code=400,
                    detail="SHA-256 checksum mismatch between uploaded bytes and expected digest.",
                )

        raw_caption = caption if caption is not None else request.headers.get("x-pax-caption")
        cleaned_caption = raw_caption.strip() if isinstance(raw_caption, str) and raw_caption.strip() else None

        captures_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
        os.chmod(captures_dir, 0o700)
        resolved_root = captures_dir.resolve()
        target_path = (captures_dir / safe_filename).resolve()
        if target_path.parent != resolved_root:
            raise HTTPException(status_code=400, detail="Invalid filename path.")

        caption_filename: str | None = None
        caption_target: Path | None = None
        if cleaned_caption is not None:
            stem = Path(safe_filename).stem
            caption_filename = _validate_media_filename(f"{stem}.txt")
            caption_target = (captures_dir / caption_filename).resolve()
            if caption_target.parent != resolved_root or caption_target == target_path:
                raise HTTPException(status_code=400, detail="Invalid caption filename path.")

        tmp_img = captures_dir / f".{safe_filename}.{uuid.uuid4().hex}.tmp"
        tmp_cap = (
            captures_dir / f".{caption_filename}.{uuid.uuid4().hex}.tmp"
            if caption_filename
            else None
        )
        replaced_img = False
        try:
            fd_img = os.open(tmp_img, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
            with os.fdopen(fd_img, "wb") as fh:
                fh.write(raw_body)
                fh.flush()
                os.fsync(fh.fileno())

            if tmp_cap is not None and cleaned_caption is not None:
                fd_cap = os.open(tmp_cap, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
                with os.fdopen(fd_cap, "wb") as fh:
                    fh.write(cleaned_caption.encode("utf-8"))
                    fh.flush()
                    os.fsync(fh.fileno())

            os.replace(tmp_img, target_path)
            os.chmod(target_path, 0o600)
            replaced_img = True

            if tmp_cap is not None and caption_target is not None:
                os.replace(tmp_cap, caption_target)
                os.chmod(caption_target, 0o600)
        except Exception:
            for leftover in (tmp_img, tmp_cap):
                if leftover is not None:
                    try:
                        leftover.unlink(missing_ok=True)
                    except OSError:
                        pass
            if replaced_img and caption_target is not None and not caption_target.exists():
                try:
                    target_path.unlink(missing_ok=True)
                except OSError:
                    pass
            raise

        stored_at = datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
        _audit_event(
            "media_upload",
            {
                "caller": _format_caller_identity(device, transport="rest"),
                "media_id": media_id,
                "filename": safe_filename,
                "size_bytes": len(raw_body),
            },
        )
        resp_body: dict[str, Any] = {
            "id": media_id,
            "filename": safe_filename,
            "sha256": actual_sha256,
            "size_bytes": len(raw_body),
            "stored_at": stored_at,
            "bridge_id": identity.bridge_id,
            "bridge_name": bridge_display_name,
        }
        if caption_filename is not None:
            resp_body["caption_filename"] = caption_filename
        return JSONResponse(resp_body, status_code=201)

    @app.post("/api/v1/attachments")
    async def api_upload_attachment(
        request: Request,
        filename: str | None = Query(default=None),
        sha256: str | None = Query(default=None),
        ephemeral: bool = Query(default=False),
    ) -> JSONResponse:
        device = await verify_bridge_auth(request, current_cfg())
        raw_body = await request.body()
        incognito = request.headers.get("x-fleet-incognito") == "1"
        raw_filename = filename or request.headers.get("x-pax-filename")
        if isinstance(raw_filename, str) and "%" in raw_filename:
            raw_filename = unquote(raw_filename)
        expected_sha = sha256 or request.headers.get("x-pax-sha256")
        mime_type = request.headers.get("content-type") or "application/octet-stream"
        try:
            rec = attachment_store.save(
                raw_body,
                filename=raw_filename,
                mime_type=mime_type,
                expected_sha256=expected_sha,
                ephemeral=bool(ephemeral or incognito),
            )
        except AttachmentError as exc:
            raise HTTPException(status_code=exc.status_code, detail=str(exc)) from exc

        _audit_event(
            "attachment_upload",
            {
                "caller": _format_caller_identity(device, transport="rest"),
                "attachment_id": rec.id,
                "filename": rec.filename,
                "size_bytes": rec.size_bytes,
            },
        )
        return JSONResponse(
            {
                **rec.to_api_dict(),
                "bridge_id": identity.bridge_id,
                "bridge_name": bridge_display_name,
            },
            status_code=201,
        )

    @app.get("/api/v1/attachments/{attachment_id}")
    async def api_get_attachment(
        request: Request,
        attachment_id: str,
        download: bool = Query(default=False),
    ) -> Response:
        await verify_bridge_auth(request, current_cfg())
        rec = attachment_store.resolve(attachment_id)
        if rec is None:
            raise HTTPException(status_code=404, detail=f"Attachment '{attachment_id}' not found.")
        if download:
            data = Path(rec.path).read_bytes()
            return Response(
                content=data,
                media_type=rec.mime_type,
                headers={
                    "Content-Disposition": f'attachment; filename="{rec.filename}"',
                    "Cache-Control": "no-store",
                },
            )
        return JSONResponse(rec.to_api_dict())

    @app.delete("/api/v1/attachments/{attachment_id}")
    async def api_delete_attachment(
        request: Request,
        attachment_id: str,
    ) -> JSONResponse:
        await verify_bridge_auth(request, current_cfg())
        if not attachment_store.delete(attachment_id):
            raise HTTPException(status_code=404, detail=f"Attachment '{attachment_id}' not found.")
        return JSONResponse({"deleted": True, "id": attachment_id})

    @app.get("/api/v1/voices")
    async def list_voices(request: Request) -> JSONResponse:
        await verify_bridge_auth(request, cfg)
        req_key = request.headers.get("x-gemini-api-key", "")
        return JSONResponse(
            {
                "voices": voice_previews.list_voices(),
                "default_voice": DEFAULT_VOICE,
                "model": voice_previews.model,
                "synthesis_configured": voice_previews.is_configured(req_key),
            }
        )

    @app.get("/api/v1/voices/{voice_name}/preview")
    async def voice_preview(
        request: Request,
        voice_name: str,
        text: str | None = None,
        refresh: bool = False,
    ) -> Response:
        await verify_bridge_auth(request, cfg)
        req_key = request.headers.get("x-gemini-api-key", "")
        try:
            voice, wav_bytes, cache_hit = await voice_previews.get_preview(
                voice_name,
                text=text,
                api_key=req_key,
                refresh=refresh,
            )
        except VoiceNotFoundError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc
        except VoicePreviewNotConfiguredError as exc:
            raise HTTPException(status_code=503, detail=str(exc)) from exc
        except VoiceSynthesisError as exc:
            raise HTTPException(status_code=502, detail=str(exc)) from exc

        return Response(
            content=wav_bytes,
            media_type="audio/wav",
            headers={
                "Cache-Control": "public, max-age=86400",
                "X-Voice-Name": voice.name,
                "X-Voice-Cache": "hit" if cache_hit else "miss",
            },
        )

    @app.delete("/api/v1/voices/cache")
    async def clear_voice_preview_cache(
        request: Request,
        voice: str | None = None,
    ) -> JSONResponse:
        await verify_bridge_auth(request, cfg)
        try:
            cleared = voice_previews.clear_cache(voice)
        except VoiceNotFoundError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc
        return JSONResponse({"cleared": cleared})

    @app.get("/api/v1/config")
    async def get_runtime_config(
        request: Request,
        keys: str | None = Query(default=None, description="Optional comma-separated config keys"),
    ) -> JSONResponse:
        await verify_bridge_auth(request, current_cfg())
        key_list: list[str] | None = None
        if keys is not None and keys.strip():
            key_list = [k.strip() for k in keys.split(",") if k.strip()]
        try:
            return JSONResponse(config_store.snapshot(key_list))
        except ConfigValidationError as exc:
            raise HTTPException(status_code=422, detail=str(exc)) from exc

    @app.patch("/api/v1/config")
    async def patch_runtime_config(request: Request) -> JSONResponse:
        device = await verify_bridge_auth(request, current_cfg())
        try:
            body = await request.json()
        except Exception as exc:
            raise HTTPException(status_code=400, detail=f"Invalid JSON: {exc}") from exc
        if not isinstance(body, dict):
            raise HTTPException(status_code=400, detail="Request body must be a JSON object")
        updates = body.get("updates")
        if not isinstance(updates, dict) or not updates:
            raise HTTPException(status_code=422, detail="'updates' must be a non-empty object")
        confirmed = bool(body.get("confirmed", False))
        try:
            result = config_store.apply_updates(updates, confirmed=confirmed)
        except ConfigValidationError as exc:
            raise HTTPException(status_code=422, detail=str(exc)) from exc
        if result.get("applied"):
            _apply_live_config()
            _audit_event(
                "config_change",
                {
                    "caller": _format_caller_identity(device, transport="rest"),
                    "action": "update",
                    "changes": result.get("changes", {}),
                    "confirmed": confirmed,
                },
            )
        return JSONResponse(result)

    @app.post("/api/v1/config/reset")
    async def reset_runtime_config(request: Request) -> JSONResponse:
        device = await verify_bridge_auth(request, current_cfg())
        raw_body = await request.body()
        keys: list[str] | None = None
        if raw_body.strip():
            try:
                body = json.loads(raw_body.decode("utf-8"))
            except Exception as exc:
                raise HTTPException(status_code=400, detail=f"Invalid JSON: {exc}") from exc
            if not isinstance(body, dict):
                raise HTTPException(status_code=400, detail="Request body must be a JSON object")
            if "keys" in body and body["keys"] is not None:
                if not isinstance(body["keys"], list):
                    raise HTTPException(status_code=422, detail="'keys' must be a list of strings")
                keys = [str(k) for k in body["keys"]]
        try:
            result = config_store.reset(keys)
        except ConfigValidationError as exc:
            raise HTTPException(status_code=422, detail=str(exc)) from exc
        _apply_live_config()
        _audit_event(
            "config_change",
            {
                "caller": _format_caller_identity(device, transport="rest"),
                "action": "reset",
                "reset_keys": result.get("reset_keys", []),
                "changes": result.get("changes", {}),
            },
        )
        return JSONResponse(result)

    @app.get("/api/v1/update/status")
    async def get_update_status(
        request: Request,
        refresh: bool = Query(default=False, description="Bypass short TTL cache and fetch from origin"),
        channel: str | None = Query(default=None, description="Optional channel override ('main' or 'stable')"),
    ) -> JSONResponse:
        await verify_bridge_auth(request, current_cfg())
        try:
            payload = await bridge_updater.check_updates(refresh=refresh, channel=channel)
        except UpdateValidationError as exc:
            raise HTTPException(status_code=422, detail=str(exc)) from exc
        return JSONResponse(payload)

    @app.post("/api/v1/update/apply")
    async def post_update_apply(request: Request) -> JSONResponse:
        device = await verify_bridge_auth(request, current_cfg())
        raw_body = await request.body()
        body: dict[str, Any] = {}
        if raw_body.strip():
            try:
                parsed = json.loads(raw_body.decode("utf-8"))
            except Exception as exc:
                raise HTTPException(status_code=400, detail=f"Invalid JSON: {exc}") from exc
            if not isinstance(parsed, dict):
                raise HTTPException(status_code=400, detail="Request body must be a JSON object")
            body = parsed

        target = body.get("target")
        if target is not None and not isinstance(target, str):
            raise HTTPException(status_code=422, detail="'target' must be a string")
        force = bool(body.get("force", False))
        reload_extensions = bool(body.get("reload_extensions", True))
        confirmed = bool(body.get("confirmed", False))
        channel = body.get("channel")
        if channel is not None and not isinstance(channel, str):
            raise HTTPException(status_code=422, detail="'channel' must be a string")

        try:
            result = await bridge_updater.apply_update(
                target=target,
                force=force,
                reload_extensions=reload_extensions,
                confirmed=confirmed,
                channel=channel,
            )
        except UpdateValidationError as exc:
            raise HTTPException(status_code=422, detail=str(exc)) from exc

        _audit_event(
            "bridge_update",
            {
                "caller": _format_caller_identity(device, transport="rest"),
                "action": "apply",
                "status": result.get("status"),
                "confirmed": confirmed,
                "force": force,
                "from_version": result.get("from_version") or result.get("current_version"),
                "to_version": result.get("to_version"),
                "from_sha": result.get("from_sha") or result.get("current_sha"),
                "to_sha": result.get("to_sha"),
                "target_ref": result.get("target_ref"),
                "rolled_back": result.get("rolled_back"),
                "blocking_reasons": result.get("blocking_reasons"),
                "extensions_reloaded": len(result.get("extensions_reloaded") or []),
            },
        )

        status = result.get("status")
        if status == "restarting":
            status_code = 202
        elif status in ("confirmation_required", "up_to_date", "updated"):
            status_code = 200
        elif status == "blocked":
            status_code = 409
        else:
            status_code = 500
        return JSONResponse(result, status_code=status_code)

    @app.get("/api/v1/memory/settings")
    async def settings(request: Request):
        await verify_bridge_auth(request, cfg)
        return {"memory_enabled": memory.settings(namespace)[0]}

    @app.patch("/api/v1/memory/settings")
    async def change_settings(request: Request):
        await verify_bridge_auth(request, cfg)
        on = (await request.json()).get("memory_enabled")
        if type(on) is not bool:
            raise HTTPException(422, "Expected boolean memory_enabled")
        memory.enable(namespace, on)
        return {"memory_enabled": on}

    @app.get("/api/v1/memory")
    @app.get("/api/v1/memory/export")
    async def inspect(request: Request, q: str = "", source: str | None = None):
        await verify_bridge_auth(request, cfg)
        return {"records": memory.rows(namespace, q, limit=-1, source=source)}

    @app.delete("/api/v1/memory")
    async def forget(
        request: Request,
        id: str | None = None,
        since: float | None = None,
        session_id: str | None = None,
    ):
        await verify_bridge_auth(request, cfg)
        memory.forget(namespace, id, since, session_id)
        return {"forgotten": True}

    @app.post("/api/v1/imports/chatgpt/batch")
    async def import_chatgpt_batch(request: Request) -> JSONResponse:
        await verify_bridge_auth(request, current_cfg())
        raw_body = await request.body()
        if len(raw_body) > 10 * 1024 * 1024:
            raise HTTPException(
                status_code=413,
                detail="Batch payload exceeds 10 MiB limit; split into smaller conversation chunks.",
            )
        try:
            body = json.loads(raw_body.decode("utf-8"))
        except Exception as exc:
            raise HTTPException(status_code=400, detail=f"Invalid JSON: {exc}") from exc

        if not isinstance(body, dict):
            raise HTTPException(status_code=400, detail="Payload must be a JSON object")

        raw_conversations = body.get("conversations")
        if not isinstance(raw_conversations, list) or not raw_conversations:
            raise HTTPException(
                status_code=422,
                detail="'conversations' must be a non-empty list of conversation objects",
            )
        if len(raw_conversations) > MAX_BATCH_CONVERSATIONS:
            raise HTTPException(
                status_code=422,
                detail=f"Batch exceeds maximum of {MAX_BATCH_CONVERSATIONS} conversations per request",
            )

        hdr_client = (request.headers.get("x-pax-client") or "").strip().lower()
        body_origin = str(body.get("origin") or "").strip().lower()
        if body_origin:
            default_origin = body_origin
        elif "chrome" in hdr_client or "browser" in hdr_client or "extension" in hdr_client:
            default_origin = "chrome"
        elif "android" in hdr_client or "ios" in hdr_client or "mobile" in hdr_client:
            default_origin = "mobile"
        else:
            default_origin = "api"

        force = bool(body.get("force", False))
        try:
            result = chatgpt_archive.upsert_conversations(
                raw_conversations,
                default_origin=default_origin,
                force=force,
            )
        except ValueError as exc:
            raise HTTPException(status_code=422, detail=str(exc)) from exc

        return JSONResponse({**result, "status": chatgpt_archive.status()})

    @app.get("/api/v1/imports/chatgpt/status")
    async def chatgpt_import_status(request: Request):
        await verify_bridge_auth(request, current_cfg())
        return chatgpt_archive.status()

    @app.get("/api/v1/imports/chatgpt/conversations")
    async def list_chatgpt_archive_conversations(
        request: Request,
        q: str = "",
        gizmo_id: str | None = None,
        limit: int = Query(25, ge=1, le=100),
        offset: int = Query(0, ge=0),
    ):
        await verify_bridge_auth(request, current_cfg())
        return chatgpt_archive.list_conversations(
            query=q,
            gizmo_id=gizmo_id,
            limit=limit,
            offset=offset,
        )

    @app.get("/api/v1/imports/chatgpt/conversations/{conversation_id}")
    async def get_chatgpt_archive_conversation(
        request: Request,
        conversation_id: str,
        offset: int = Query(0, ge=0),
        limit: int = Query(50, ge=1, le=200),
    ):
        await verify_bridge_auth(request, current_cfg())
        conv = chatgpt_archive.get_conversation(conversation_id, offset=offset, limit=limit)
        if conv is None:
            raise HTTPException(status_code=404, detail="ChatGPT conversation not found")
        return conv

    @app.delete("/api/v1/imports/chatgpt")
    async def delete_chatgpt_archive(
        request: Request,
        conversation_id: str | None = None,
    ):
        await verify_bridge_auth(request, current_cfg())
        if conversation_id:
            deleted = chatgpt_archive.delete_conversation(conversation_id)
            return {"deleted": deleted, "conversation_id": conversation_id}
        return chatgpt_archive.clear()

    @app.post("/api/v1/context/turns")
    async def ingest_context_turns(request: Request) -> Response:
        await verify_bridge_auth(request, cfg)
        if request.headers.get("x-fleet-incognito") == "1" or not memory.settings(namespace)[0]:
            return Response(status_code=204)

        try:
            body = await request.json()
        except Exception as exc:
            raise HTTPException(status_code=400, detail=f"Invalid JSON: {exc}") from exc

        if not isinstance(body, dict):
            raise HTTPException(status_code=400, detail="Payload must be a JSON object")

        raw_turns = body.get("turns")
        if not isinstance(raw_turns, list):
            raise HTTPException(status_code=422, detail="'turns' must be a list")

        session_id = str(body.get("session_id") or "").strip() or "voice"
        turn_source = _resolve_client_source(
            str(body.get("source") or "").strip()
            or request.headers.get("x-pax-client")
            or session_source.get(session_id),
            session_id=session_id,
        )
        stored = 0
        routed_to_room = 0
        enabled, epoch = memory.settings(namespace)
        active_rooms: RoomManager | None = None
        if enabled:
            pool_entry = pools.get((namespace, epoch, None))
            if pool_entry is not None:
                active_rooms = pool_entry[2]

        for item in raw_turns:
            if not isinstance(item, dict):
                continue
            text = str(item.get("text") or "").strip()
            if not text:
                continue
            role = str(item.get("role") or "user").strip().lower()
            tag = "[User]" if role == "user" else "[Voice]"
            raw_id = item.get("id") or item.get("identifier")
            identifier = str(raw_id).strip() if raw_id is not None else None
            if identifier == "":
                identifier = None
            raw_ts = item.get("ts")
            client_ts: float | None = None
            if isinstance(raw_ts, (int, float)):
                client_ts = float(raw_ts)
            if memory.put(
                namespace,
                session_id,
                "voice_turn",
                f"{tag} {text}",
                identifier=identifier,
                created=client_ts,
                source=turn_source,
            ):
                stored += 1
            if active_rooms is not None:
                try:
                    routed = active_rooms.ingest_voice_turn(
                        session_id=session_id,
                        role=role,
                        text=text,
                        external_id=identifier,
                        private=False,
                        turn_ts=client_ts,
                        source=turn_source,
                    )
                    if routed is not None and not routed.get("duplicate"):
                        routed_to_room += 1
                except Exception:
                    logger.debug("Room turn fan-out skipped", exc_info=True)
        payload: dict[str, Any] = {"stored": stored}
        if routed_to_room > 0:
            payload["room_routed"] = routed_to_room
        return JSONResponse(payload)

    @app.get("/api/v1/rooms")
    async def api_list_rooms(request: Request, session_id: str | None = None) -> JSONResponse:
        await verify_bridge_auth(request, cfg)
        private = request.headers.get("x-fleet-incognito") == "1"
        if private and not session_id:
            return JSONResponse({"rooms": []})
        pool_rooms = room_manager(session_id or "rest", private)
        return JSONResponse({"rooms": pool_rooms.list_rooms(owner_session_id=session_id, private=private)})

    @app.get("/api/v1/rooms/{room_id}/turns")
    async def api_room_turns(
        request: Request,
        room_id: str,
        after_seq: int = Query(0, ge=0),
        session_id: str | None = None,
    ) -> JSONResponse:
        await verify_bridge_auth(request, cfg)
        private = request.headers.get("x-fleet-incognito") == "1"
        pool_rooms = room_manager(session_id or "rest", private)
        try:
            data = pool_rooms.get_turns_since(
                room_id,
                after_seq=after_seq,
                owner_session_id=session_id,
                private=private,
            )
            return JSONResponse(data)
        except KeyError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc
        except PermissionError as exc:
            raise HTTPException(status_code=403, detail=str(exc)) from exc

    @app.post("/api/v1/rooms/{room_id}/turns")
    async def api_post_room_turn(
        request: Request,
        room_id: str,
        session_id: str | None = None,
    ) -> JSONResponse:
        await verify_bridge_auth(request, cfg)
        private = request.headers.get("x-fleet-incognito") == "1"
        body = await request.json()
        text = str(body.get("text") or "").strip()
        if not text:
            raise HTTPException(status_code=422, detail="text is required")
        addressee = body.get("addressee")
        pool_rooms = room_manager(session_id or "rest", private)
        try:
            data = pool_rooms.post_turn(
                room_id,
                speaker="user",
                text=text,
                addressee=addressee,
                request_reply=True,
                owner_session_id=session_id,
                private=private,
            )
            return JSONResponse(data)
        except KeyError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc
        except PermissionError as exc:
            raise HTTPException(status_code=403, detail=str(exc)) from exc
        except (RuntimeError, ValueError) as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

    @app.post("/api/v1/rooms/{room_id}/interrupt")
    async def api_room_interrupt(
        request: Request,
        room_id: str,
        session_id: str | None = None,
    ) -> JSONResponse:
        await verify_bridge_auth(request, cfg)
        private = request.headers.get("x-fleet-incognito") == "1"
        pool_rooms = room_manager(session_id or "rest", private)
        try:
            data = pool_rooms.interrupt_room(
                room_id,
                owner_session_id=session_id,
                private=private,
            )
            return JSONResponse(data)
        except KeyError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc
        except PermissionError as exc:
            raise HTTPException(status_code=403, detail=str(exc)) from exc

    @app.get("/api/v1/agents")
    async def api_list_agents(request: Request, session_id: str | None = None) -> JSONResponse:
        await verify_bridge_auth(request, cfg)
        private = request.headers.get("x-fleet-incognito") == "1"
        pool_jobs, _, _ = manager(session_id or "rest", private)
        agents_list = pool_jobs.list_agents()
        return JSONResponse({"agents": agents_list, "count": len(agents_list)})

    @app.get("/api/v1/sessions")
    @app.get("/api/v1/jobs")
    async def api_list_sessions(
        request: Request,
        status: str | None = None,
        agent: str | None = None,
        workdir: str | None = None,
        q: str = "",
        limit: int = Query(20, ge=1, le=50),
        session_id: str | None = None,
    ) -> JSONResponse:
        await verify_bridge_auth(request, cfg)
        private = request.headers.get("x-fleet-incognito") == "1"
        if private and not session_id:
            return JSONResponse({"sessions": [], "jobs": [], "active_count": 0, "undelivered_count": 0})
        pool_jobs, _, _ = manager(session_id or "rest", private)
        items = pool_jobs.list_sessions(
            status=status,
            agent=agent,
            workdir=workdir,
            query=q,
            limit=limit,
        )
        active_count = sum(1 for item in items if item.get("status") == "running")
        undelivered_count = sum(1 for item in items if item.get("undelivered"))
        return JSONResponse(
            {
                "sessions": items,
                "jobs": items,
                "active_count": active_count,
                "undelivered_count": undelivered_count,
            }
        )

    @app.post("/api/v1/jobs")
    async def api_dispatch_job(
        request: Request,
        session_id: str | None = None,
    ) -> JSONResponse:
        await verify_bridge_auth(request, cfg)
        private = request.headers.get("x-fleet-incognito") == "1"
        body = await request.json()
        agent = str(body.get("agent") or "hermes").strip()
        resolved_attachments = attachment_store.resolve_refs(body.get("attachments"))
        prompt = str(body.get("prompt") or "").strip()
        if not prompt and resolved_attachments:
            prompt = "Please inspect the attached file(s)."
        if not prompt:
            raise HTTPException(status_code=422, detail="prompt is required")
        attachments_block = format_attachments_prompt_block(resolved_attachments)
        effective_prompt = f"{attachments_block}\n\n{prompt}" if attachments_block else prompt
        req_skills = body.get("skills")
        skills_list = [str(s) for s in req_skills] if isinstance(req_skills, list) else None
        workdir = str(body.get("workdir")).strip() if body.get("workdir") else None
        pool_jobs, _, _ = manager(session_id or "rest", private)
        try:
            rec = pool_jobs.dispatch(
                agent,
                effective_prompt,
                skills=skills_list,
                workdir=workdir,
                origin_voice_session=session_id,
            )
            if resolved_attachments and any(a.ephemeral for a in resolved_attachments):
                job_task = getattr(rec, "task", None)
                if job_task is not None:
                    job_task.add_done_callback(
                        lambda _t, recs=resolved_attachments: attachment_store.cleanup_ephemeral(recs)
                    )
            job_dict = rec.to_status_dict(include_output=True)
            return JSONResponse({"job": job_dict, "session": job_dict}, status_code=202)
        except KeyError as exc:
            attachment_store.cleanup_ephemeral(resolved_attachments)
            raise HTTPException(status_code=404, detail=str(exc)) from exc
        except (RuntimeError, ValueError) as exc:
            attachment_store.cleanup_ephemeral(resolved_attachments)
            raise HTTPException(status_code=400, detail=str(exc)) from exc

    @app.post("/api/v1/chat/stream")
    async def api_chat_stream(request: Request) -> StreamingResponse:
        eff_cfg = current_cfg()
        await verify_bridge_auth(request, eff_cfg)
        incognito = request.headers.get("x-fleet-incognito") == "1"
        try:
            body = await request.json()
        except Exception as exc:
            raise HTTPException(status_code=400, detail=f"Invalid JSON: {exc}") from exc

        try:
            chat_req = parse_chat_stream_payload(body)
        except ChatValidationError as exc:
            raise HTTPException(status_code=422, detail=str(exc)) from exc

        resolved_attachments = attachment_store.resolve_refs(list(chat_req.attachments))
        attachments_block = format_attachments_prompt_block(resolved_attachments)

        turn_source = _resolve_client_source(
            chat_req.source or request.headers.get("x-pax-client"),
            session_id=chat_req.thread_id,
        )
        pool_jobs, _, _ = manager(chat_req.thread_id, incognito)
        try:
            adapter = select_chat_adapter(pool_jobs, chat_req.agent)
        except KeyError as exc:
            attachment_store.cleanup_ephemeral(resolved_attachments)
            raise HTTPException(status_code=404, detail=str(exc)) from exc
        except ChatRuntimeUnavailableError as exc:
            attachment_store.cleanup_ephemeral(resolved_attachments)
            raise HTTPException(status_code=503, detail=str(exc)) from exc

        def _cleanup_attachments() -> None:
            if resolved_attachments:
                attachment_store.cleanup_ephemeral(resolved_attachments)

        return StreamingResponse(
            stream_chat_events(
                req=chat_req,
                adapter=adapter,
                cfg=eff_cfg,
                memory=memory,
                namespace=namespace,
                turn_source=turn_source,
                incognito=incognito,
                bridge_id=identity.bridge_id,
                bridge_name=bridge_display_name,
                is_disconnected=request.is_disconnected,
                attachments_block=attachments_block,
                on_cleanup=_cleanup_attachments,
            ),
            media_type="text/event-stream",
            headers={
                "Cache-Control": "no-cache",
                "Connection": "keep-alive",
                "X-Accel-Buffering": "no",
            },
        )

    @app.get("/api/v1/sessions/{ref}")
    @app.get("/api/v1/jobs/{ref}")
    async def api_get_session(
        request: Request,
        ref: str,
        session_id: str | None = None,
    ) -> JSONResponse:
        await verify_bridge_auth(request, cfg)
        private = request.headers.get("x-fleet-incognito") == "1"
        pool_jobs, _, _ = manager(session_id or "rest", private)
        res = pool_jobs.check_status(session=ref)
        if not res.get("found"):
            raise HTTPException(status_code=404, detail=f"Session '{ref}' not found")
        return JSONResponse(
            {
                "session": res["job"],
                "job": res["job"],
                "active_sessions": res.get("active_sessions", []),
            }
        )

    @app.post("/api/v1/sessions/{ref}/cancel")
    @app.post("/api/v1/jobs/{ref}/cancel")
    async def api_cancel_session(
        request: Request,
        ref: str,
        session_id: str | None = None,
    ) -> JSONResponse:
        await verify_bridge_auth(request, cfg)
        private = request.headers.get("x-fleet-incognito") == "1"
        pool_jobs, _, _ = manager(session_id or "rest", private)
        return JSONResponse(pool_jobs.cancel(session=ref))

    @app.get("/api/v1/skills")
    @app.get("/skills")
    async def api_list_skills(
        request: Request,
        q: str | None = None,
        locality: str | None = None,
        category: str | None = None,
        local_tools: str | None = None,
    ) -> JSONResponse:
        await verify_bridge_auth(request, cfg)
        available_mcp = {
            name
            for name, info in mcp_proxy.health().items()
            if info.get("status") not in {"error", "disabled"}
        }
        available_local = (
            {t.strip() for t in local_tools.split(",") if t.strip()}
            if local_tools is not None
            else None
        )
        items = skills.list_skills_metadata(
            available_mcp_servers=available_mcp,
            available_local_tools=available_local,
        )
        if locality:
            loc = locality.strip().lower()
            items = [s for s in items if str(s.get("locality", "")).lower() == loc]
        if category:
            cat = category.strip().lower()
            items = [s for s in items if str(s.get("category", "")).lower() == cat]
        if q:
            needle = q.strip().lower()
            items = [
                s
                for s in items
                if needle in str(s.get("name", "")).lower()
                or needle in str(s.get("description", "")).lower()
                or any(needle in str(t).lower() for t in s.get("tags", ()))
            ]
        return JSONResponse({"skills": items, "count": len(items)})

    @app.get("/api/v1/skills/{skill_name}")
    @app.get("/skills/{skill_name}")
    async def api_get_skill_detail(
        request: Request,
        skill_name: str,
        local_tools: str | None = None,
    ) -> JSONResponse:
        await verify_bridge_auth(request, cfg)
        available_mcp = {
            name
            for name, info in mcp_proxy.health().items()
            if info.get("status") not in {"error", "disabled"}
        }
        available_local = (
            {t.strip() for t in local_tools.split(",") if t.strip()}
            if local_tools is not None
            else None
        )
        detail = skills.get_skill_detail(
            skill_name,
            available_mcp_servers=available_mcp,
            available_local_tools=available_local,
        )
        if detail is None:
            raise HTTPException(status_code=404, detail=f"Skill '{skill_name}' not found")
        return JSONResponse(detail)

    @app.get("/api/v1/browser/clients")
    async def api_browser_clients(request: Request) -> JSONResponse:
        await verify_bridge_auth(request, cfg)
        return JSONResponse({"ok": True, "clients": browser_hub.list_clients()})

    @app.get("/api/v1/browser/events")
    async def api_browser_events(request: Request, limit: int = 50) -> JSONResponse:
        await verify_bridge_auth(request, cfg)
        return JSONResponse({"ok": True, "events": browser_hub.recent_events(limit=limit)})

    @app.post("/api/v1/browser/command")
    async def api_browser_command(request: Request) -> JSONResponse:
        await verify_bridge_auth(request, cfg)
        try:
            body = await request.json()
        except Exception as exc:
            raise HTTPException(status_code=400, detail=f"Invalid JSON: {exc}") from exc
        if not isinstance(body, dict):
            raise HTTPException(status_code=400, detail="Request body must be a JSON object")

        method = str(body.get("method") or "").strip()
        params = body.get("params") if isinstance(body.get("params"), dict) else {}
        client_id = str(body.get("clientId") or body.get("client_id") or "").strip() or None
        raw_timeout_ms = body.get("timeoutMs")
        raw_timeout_sec = body.get("timeout_sec")
        timeout_sec: float | None = None
        if raw_timeout_sec is not None:
            timeout_sec = float(raw_timeout_sec)
        elif raw_timeout_ms is not None:
            timeout_sec = float(raw_timeout_ms) / 1000.0

        if method == "bridge.clients":
            return JSONResponse({"ok": True, "result": {"clients": browser_hub.list_clients()}})

        try:
            result = await browser_hub.send_command(
                method,
                params,
                client_id=client_id,
                timeout_sec=timeout_sec,
            )
            return JSONResponse({"ok": True, "result": result})
        except BrowserHubError as exc:
            return JSONResponse(
                {"ok": False, "error": exc.to_dict()},
                status_code=exc.status_code,
            )

    @app.websocket("/ws/extension")
    async def ws_browser_extension(websocket: WebSocket) -> None:
        await browser_hub.handle_extension_ws(websocket)

    @app.websocket("/ws/controller")
    async def ws_browser_controller(websocket: WebSocket) -> None:
        await browser_hub.handle_controller_ws(websocket)

    @app.post("/pair/complete")
    async def pair_complete(request: Request) -> JSONResponse:
        try:
            body = await request.json()
        except Exception:
            return JSONResponse(
                format_protocol_error(ErrorCode.MALFORMED_PAYLOAD, "Request body must be valid JSON."),
                status_code=400,
            )
        try:
            confirmation = handle_pair_complete(
                body=body,
                identity=identity,
                registry=device_registry,
                bridge_name=bridge_display_name,
                bridge_version=SERVER_INFO["version"],
                runtimes=resolve_enabled_runtimes(current_cfg()),
            )
        except ProtocolError as exc:
            return JSONResponse(
                format_protocol_error(exc.code, exc.message),
                status_code=error_status_for_code(exc.code),
            )
        return JSONResponse(confirmation, status_code=200)

    @app.get("/api/v1/devices")
    async def list_paired_devices(
        request: Request,
        include_revoked: bool = Query(default=True),
    ) -> JSONResponse:
        await verify_bridge_auth(request, cfg)
        devices = device_registry.list_devices(include_revoked=include_revoked)
        return JSONResponse(
            {
                "bridge_id": identity.bridge_id,
                "bridge_name": bridge_display_name,
                "devices": [d.to_dict() for d in devices],
            }
        )

    @app.patch("/api/v1/devices/{device_id}")
    async def rename_paired_device(request: Request, device_id: str) -> JSONResponse:
        await verify_bridge_auth(request, cfg)
        try:
            body = await request.json()
        except Exception:
            raise HTTPException(status_code=400, detail="Invalid JSON body")
        if not isinstance(body, dict) or "name" not in body:
            raise HTTPException(status_code=400, detail="Missing required field 'name'")
        try:
            updated = device_registry.rename_device(device_id, body["name"])
        except ProtocolError as exc:
            return JSONResponse(
                format_protocol_error(exc.code, exc.message),
                status_code=error_status_for_code(exc.code),
            )
        if updated is None:
            raise HTTPException(status_code=404, detail=f"Device '{device_id}' not found")
        return JSONResponse({"device": updated.to_dict()})

    @app.post("/api/v1/devices/{device_id}/revoke")
    @app.delete("/api/v1/devices/{device_id}")
    async def revoke_paired_device(request: Request, device_id: str) -> JSONResponse:
        await verify_bridge_auth(request, cfg)
        revoked = device_registry.revoke_device(device_id)
        if revoked is None:
            raise HTTPException(status_code=404, detail=f"Device '{device_id}' not found")
        return JSONResponse({"device": revoked.to_dict(), "revoked": True})

    @app.get("/health")
    async def health() -> JSONResponse:
        paired_count = len(device_registry.list_devices(include_revoked=False))
        meta = bridge_updater.get_health_metadata()
        server_meta = {"name": SERVER_INFO["name"], "version": meta["version"]}
        return JSONResponse(
            {
                "status": "ok",
                "server": server_meta,
                "git_sha": meta["git_sha"],
                "git_branch": meta["git_branch"],
                "git_dirty": meta["git_dirty"],
                "update_channel": meta["update_channel"],
                "install_mode": meta["install_mode"],
                "supervisor": meta["supervisor"],
                "browser_extensions": meta["browser_extensions"],
                "bridge_id": identity.bridge_id,
                "bridge_name": bridge_display_name,
                "paired_devices": paired_count,
                "termux_mode": cfg.termux_mode,
                "auth_enabled": bool(
                    cfg.bearer_token or not _is_loopback_host(cfg.host) or paired_count > 0
                ),
                "ed25519_auth_enabled": True,
                "chat_stream_enabled": True,
                "attachments_enabled": True,
                "max_attachment_bytes": attachment_store.max_bytes,
                "legacy_bearer_enabled": bool(cfg.allow_legacy_bearer and cfg.bearer_token),
                "memory_enabled": memory.settings(namespace)[0],
                "fleet_context_chars": len(_load_fleet_instructions()),
                "skills_indexed": skills.count(),
                "active_sse_sessions": sessions.count(),
                "connected_browsers": browser_hub.count(),
                "active_jobs": sum(pool.active_job_count() for pool, _, _ in pools.values()),
                "active_rooms": sum(
                    sum(1 for r in pool_rooms.list_rooms() if r.get("status") != "ended")
                    for _, _, pool_rooms in pools.values()
                ),
                "mcp_servers": mcp_proxy.health(),
                "agents": _agent_metadata(),
            }
        )

    @app.get("/mcp_server/sse")
    async def mcp_sse(request: Request) -> StreamingResponse:
        await verify_bridge_auth(request, cfg)
        session_id, queue = sessions.create()
        session_incognito[session_id] = request.headers.get("x-fleet-incognito") == "1"
        session_source[session_id] = _resolve_client_source(request.headers.get("x-pax-client"))

        async def event_stream():
            try:
                endpoint_path = f"/mcp_server/messages?session_id={session_id}"
                yield f"event: endpoint\ndata: {endpoint_path}\n\n"

                while True:
                    if await request.is_disconnected():
                        break
                    try:
                        payload = await asyncio.wait_for(
                            queue.get(), timeout=current_cfg().heartbeat_interval_sec
                        )
                        encoded = json.dumps(payload, separators=(",", ":"))
                        yield f"event: message\ndata: {encoded}\n\n"
                    except asyncio.TimeoutError:
                        yield ": heartbeat\n\n"
            except asyncio.CancelledError:
                pass
            finally:
                sessions.remove(session_id)
                session_incognito.pop(session_id, None)
                session_source.pop(session_id, None)
                for _, _, pool_rooms in list(pools.values()):
                    detached = pool_rooms.on_session_disconnected(session_id)
                    if detached:
                        logger.info(
                            "Detached room(s) %s after SSE session %s closed (grace=%.0fs)",
                            ", ".join(detached),
                            session_id[:8],
                            current_cfg().room_disconnect_grace_sec,
                        )

        return StreamingResponse(
            event_stream(),
            media_type="text/event-stream",
            headers={
                "Cache-Control": "no-cache",
                "Connection": "keep-alive",
                "X-Accel-Buffering": "no",
            },
        )

    @app.post("/mcp_server/messages")
    async def mcp_messages(
        request: Request,
        session_id: str = Query(..., description="SSE session_id from endpoint event"),
    ) -> Response:
        device = await verify_bridge_auth(request, current_cfg())
        if session_id not in session_incognito:
            raise HTTPException(404, "Unknown or expired MCP SSE session")
        queue = sessions.get(session_id)
        if queue is None:
            raise HTTPException(status_code=404, detail="Unknown or expired MCP SSE session")

        try:
            body = await request.json()
        except Exception as exc:
            raise HTTPException(status_code=400, detail=f"Invalid JSON: {exc}") from exc

        if not isinstance(body, dict):
            raise HTTPException(status_code=400, detail="JSON-RPC payload must be an object")

        msg_id = body.get("id")
        method = body.get("method")
        params = body.get("params") or {}

        if msg_id is None:
            logger.debug("Received MCP notification: %s", method)
            return Response(status_code=202)

        private = session_incognito[session_id] or (not memory.settings(namespace)[0])
        if method == "initialize" and isinstance(params, dict):
            hdr_client = request.headers.get("x-pax-client")
            client_info = params.get("clientInfo") if isinstance(params.get("clientInfo"), dict) else {}
            inferred = _resolve_client_source(
                hdr_client,
                client_name=str(client_info.get("name") or ""),
                session_id=session_id,
            )
            if hdr_client or session_source.get(session_id, DEFAULT_SOURCE) == DEFAULT_SOURCE:
                session_source[session_id] = inferred
        current_source = session_source.get(session_id, DEFAULT_SOURCE)
        scoped_jobs, origins, scoped_rooms, epoch = _get_pool(session_id, private)
        response_payload = await _handle_rpc_request(
            msg_id,
            method,
            params,
            scoped_jobs,
            skills,
            mcp_proxy,
            session_id,
            memory,
            namespace,
            private,
            origins,
            epoch,
            warm_sessions,
            rooms=scoped_rooms,
            agy_bin=current_cfg().agy_bin,
            browser_hub=browser_hub,
            bridge_id=identity.bridge_id,
            bridge_name=bridge_display_name,
            config_store=config_store,
            on_config_change=_apply_live_config,
            updater=bridge_updater,
            caller=_format_caller_identity(device, transport="mcp", session_id=session_id),
            session_source=current_source,
            chatgpt_archive=chatgpt_archive,
        )
        await queue.put(response_payload)
        return Response(status_code=202)

    def _require_oauth_issuer() -> str:
        c = current_cfg()
        if not c.oauth_enabled:
            raise HTTPException(status_code=404, detail="OAuth 2.1 MCP connector is disabled on this bridge.")
        try:
            issuer = resolve_oauth_public_url(c)
        except ValueError as exc:
            raise HTTPException(status_code=503, detail=str(exc)) from exc
        if not issuer:
            raise HTTPException(
                status_code=503,
                detail="FLEET_OAUTH_PUBLIC_URL (or https:// FLEET_PUBLIC_URL) must be configured for OAuth.",
            )
        return issuer

    async def _parse_form_or_json(request: Request) -> tuple[dict[str, str], dict[str, list[str]]]:
        raw = await request.body()
        ctype = (request.headers.get("content-type") or "").lower()
        if "application/json" in ctype:
            try:
                parsed = json.loads(raw.decode("utf-8") or "{}")
            except Exception as exc:
                raise OAuthError("invalid_request", f"Invalid JSON body: {exc}", 400) from exc
            if not isinstance(parsed, dict):
                raise OAuthError("invalid_request", "JSON body must be an object.", 400)
            multi: dict[str, list[str]] = {}
            single: dict[str, str] = {}
            for k, v in parsed.items():
                if isinstance(v, list):
                    vals = [str(item) for item in v]
                    multi[str(k)] = vals
                    single[str(k)] = vals[0] if vals else ""
                elif v is not None:
                    s = str(v)
                    multi[str(k)] = [s]
                    single[str(k)] = s
            return single, multi
        qs = parse_qs(raw.decode("utf-8", errors="replace"), keep_blank_values=True)
        single = {k: (v[0] if v else "") for k, v in qs.items()}
        return single, qs

    @app.get("/.well-known/oauth-protected-resource")
    @app.get("/.well-known/oauth-protected-resource/mcp")
    async def oauth_protected_resource_metadata() -> JSONResponse:
        issuer = _require_oauth_issuer()
        return JSONResponse(
            build_protected_resource_metadata(issuer),
            headers={"Cache-Control": "public, max-age=300"},
        )

    @app.get("/.well-known/oauth-authorization-server")
    async def oauth_authorization_server_metadata() -> JSONResponse:
        issuer = _require_oauth_issuer()
        c = current_cfg()
        return JSONResponse(
            build_authorization_server_metadata(
                issuer,
                allow_dcr=c.oauth_allow_dcr,
                allow_cimd=c.oauth_allow_cimd,
            ),
            headers={"Cache-Control": "public, max-age=300"},
        )

    @app.post("/oauth/register")
    async def oauth_register(request: Request) -> JSONResponse:
        _require_oauth_issuer()
        if not current_cfg().oauth_allow_dcr:
            raise HTTPException(status_code=404, detail="Dynamic client registration is disabled.")
        try:
            body = await request.json()
        except Exception as exc:
            return JSONResponse(
                {"error": "invalid_client_metadata", "error_description": f"Invalid JSON: {exc}"},
                status_code=400,
            )
        if not isinstance(body, dict):
            return JSONResponse(
                {"error": "invalid_client_metadata", "error_description": "Payload must be a JSON object."},
                status_code=400,
            )
        client_ip = (
            (request.headers.get("x-forwarded-for") or "").split(",")[0].strip()
            or (request.client.host if request.client else "unknown")
        )
        try:
            client = oauth.register_dcr_client(body, client_ip=client_ip)
        except OAuthError as exc:
            return JSONResponse(exc.to_dict(), status_code=exc.status_code)

        return JSONResponse(
            {
                "client_id": client.client_id,
                "client_name": client.client_name,
                "redirect_uris": list(client.redirect_uris),
                "grant_types": ["authorization_code", "refresh_token"],
                "response_types": ["code"],
                "token_endpoint_auth_method": "none",
            },
            status_code=201,
            headers={"Cache-Control": "no-store"},
        )

    async def _validate_authorize_request(params: dict[str, str], issuer: str) -> tuple[Any, dict[str, str], tuple[str, ...]]:
        response_type = (params.get("response_type") or "").strip()
        if response_type != "code":
            raise OAuthError("unsupported_response_type", "Only response_type=code is supported.", 400)
        client_id = (params.get("client_id") or "").strip()
        redirect_uri = (params.get("redirect_uri") or "").strip()
        code_challenge = (params.get("code_challenge") or "").strip()
        code_challenge_method = (params.get("code_challenge_method") or "").strip()
        state = (params.get("state") or "").strip()
        canonical_resource = f"{issuer.rstrip('/')}/mcp"
        raw_resource = (params.get("resource") or "").strip()
        if raw_resource and raw_resource.rstrip("/") != canonical_resource:
            raise OAuthError("invalid_target", "Requested resource does not match this bridge's /mcp endpoint.", 400)
        resource = canonical_resource

        client = await oauth.resolve_client(client_id, allow_cimd=current_cfg().oauth_allow_cimd)
        if redirect_uri not in client.redirect_uris:
            raise OAuthError("invalid_redirect_uri", "redirect_uri is not registered for this client.", 400)
        if code_challenge_method != "S256" or not code_challenge:
            raise OAuthError("invalid_request", "PKCE S256 (code_challenge + code_challenge_method=S256) is required.", 400)

        requested_scopes = parse_scope_list(params.get("scope"), default=DEFAULT_OAUTH_SCOPES)
        canonical_fields = {
            "response_type": "code",
            "client_id": client.client_id,
            "redirect_uri": redirect_uri,
            "code_challenge": code_challenge,
            "code_challenge_method": "S256",
            "state": state,
            "resource": resource,
        }
        return client, canonical_fields, requested_scopes

    _CONSENT_HEADERS = {
        "Cache-Control": "no-store",
        "Pragma": "no-cache",
        "Content-Security-Policy": "default-src 'none'; style-src 'unsafe-inline'; form-action 'self'; frame-ancestors 'none'",
        "X-Frame-Options": "DENY",
    }

    @app.get("/oauth/authorize")
    async def oauth_authorize_get(request: Request) -> Response:
        issuer = _require_oauth_issuer()
        params = {k: v for k, v in request.query_params.items()}
        try:
            client, fields, requested_scopes = await _validate_authorize_request(params, issuer)
        except OAuthError as exc:
            return JSONResponse(exc.to_dict(), status_code=exc.status_code)

        csrf = oauth.sign_consent_csrf(fields)
        redirect_host = urlparse(fields["redirect_uri"]).netloc
        page = render_consent_html(
            bridge_name=bridge_display_name,
            client_name=client.client_name,
            redirect_host=redirect_host,
            requested_scopes=requested_scopes,
            csrf_token=csrf,
            form_fields=fields,
        )
        return HTMLResponse(page, headers=_CONSENT_HEADERS)

    @app.post("/oauth/authorize")
    async def oauth_authorize_post(request: Request) -> Response:
        issuer = _require_oauth_issuer()
        try:
            single, multi = await _parse_form_or_json(request)
            client, fields, _ = await _validate_authorize_request(single, issuer)
        except OAuthError as exc:
            return JSONResponse(exc.to_dict(), status_code=exc.status_code)

        if not oauth.verify_consent_csrf(single.get("csrf_token", ""), fields):
            return JSONResponse(
                {"error": "invalid_request", "error_description": "Invalid or expired consent CSRF token."},
                status_code=400,
            )

        decision = (single.get("decision") or "approve").strip().lower()
        if decision == "deny":
            err_params = {"error": "access_denied", "error_description": "User denied authorization."}
            if fields["state"]:
                err_params["state"] = fields["state"]
            return RedirectResponse(append_query_params(fields["redirect_uri"], err_params), status_code=302)

        selected_scopes = multi.get("scope") or list(DEFAULT_OAUTH_SCOPES)
        approval_code = single.get("approval_code", "")
        try:
            auth_code, _granted = oauth.approve_and_issue_auth_code(
                approval_code=approval_code,
                client_id=client.client_id,
                redirect_uri=fields["redirect_uri"],
                requested_scopes=selected_scopes,
                code_challenge=fields["code_challenge"],
                resource=fields["resource"],
            )
        except OAuthError as exc:
            csrf = oauth.sign_consent_csrf(fields)
            redirect_host = urlparse(fields["redirect_uri"]).netloc
            page = render_consent_html(
                bridge_name=bridge_display_name,
                client_name=client.client_name,
                redirect_host=redirect_host,
                requested_scopes=parse_scope_list(selected_scopes, default=DEFAULT_OAUTH_SCOPES),
                csrf_token=csrf,
                form_fields=fields,
                error_message=exc.description,
            )
            return HTMLResponse(page, status_code=exc.status_code, headers=_CONSENT_HEADERS)

        ok_params = {"code": auth_code}
        if fields["state"]:
            ok_params["state"] = fields["state"]
        return RedirectResponse(append_query_params(fields["redirect_uri"], ok_params), status_code=302)

    @app.post("/oauth/token")
    async def oauth_token(request: Request) -> JSONResponse:
        issuer = _require_oauth_issuer()
        expected_resource = f"{issuer.rstrip('/')}/mcp"
        try:
            single, _ = await _parse_form_or_json(request)
            grant_type = (single.get("grant_type") or "").strip()
            if grant_type == "authorization_code":
                payload = oauth.exchange_authorization_code(
                    code=single.get("code", ""),
                    client_id=single.get("client_id", ""),
                    redirect_uri=single.get("redirect_uri", ""),
                    code_verifier=single.get("code_verifier", ""),
                    expected_resource=expected_resource,
                    requested_resource=single.get("resource", ""),
                )
            elif grant_type == "refresh_token":
                payload = oauth.refresh_access_token(
                    refresh_token=single.get("refresh_token", ""),
                    client_id=single.get("client_id", ""),
                    expected_resource=expected_resource,
                    requested_resource=single.get("resource", ""),
                )
            else:
                raise OAuthError(
                    "unsupported_grant_type",
                    f"Unsupported grant_type: {grant_type or '(missing)'}",
                    400,
                )
        except OAuthError as exc:
            return JSONResponse(
                exc.to_dict(),
                status_code=exc.status_code,
                headers={"Cache-Control": "no-store", "Pragma": "no-cache"},
            )
        return JSONResponse(
            payload,
            status_code=200,
            headers={"Cache-Control": "no-store", "Pragma": "no-cache"},
        )

    @app.post("/oauth/revoke")
    async def oauth_revoke(request: Request) -> JSONResponse:
        _require_oauth_issuer()
        try:
            single, _ = await _parse_form_or_json(request)
        except OAuthError as exc:
            return JSONResponse(exc.to_dict(), status_code=exc.status_code)
        revoked = oauth.revoke(single.get("token", ""))
        return JSONResponse({"revoked": revoked > 0}, status_code=200, headers={"Cache-Control": "no-store"})

    async def _authenticate_streamable_mcp(
        request: Request,
    ) -> tuple[PairedDevice | None, OAuthTokenPrincipal | None]:
        c = current_cfg()
        scheme, _, raw_token = request.headers.get("authorization", "").partition(" ")
        if c.oauth_enabled and scheme.lower() == "bearer" and raw_token.startswith("pax_oat_"):
            try:
                issuer = resolve_oauth_public_url(c)
            except ValueError:
                issuer = ""
            if issuer:
                principal = oauth.verify_access_token(
                    raw_token,
                    expected_resource=f"{issuer.rstrip('/')}/mcp",
                )
                if principal is not None:
                    return None, principal
            www_auth = (
                f'Bearer resource_metadata="{issuer.rstrip("/")}/.well-known/oauth-protected-resource/mcp", '
                f'error="invalid_token", scope="pax:read"'
                if issuer
                else 'Bearer error="invalid_token"'
            )
            raise HTTPException(
                status_code=401,
                detail="Invalid or expired OAuth access token.",
                headers={"WWW-Authenticate": www_auth},
            )

        try:
            device = await verify_bridge_auth(request, c)
            return device, None
        except ProtocolError as exc:
            if c.oauth_enabled:
                try:
                    issuer = resolve_oauth_public_url(c)
                except ValueError:
                    issuer = ""
                if issuer:
                    www_auth = (
                        f'Bearer resource_metadata="{issuer.rstrip("/")}/.well-known/oauth-protected-resource/mcp", '
                        f'scope="pax:read"'
                    )
                    raise HTTPException(
                        status_code=401,
                        detail="Authentication required.",
                        headers={"WWW-Authenticate": www_auth},
                    ) from exc
            raise

    @app.post("/mcp")
    async def mcp_streamable_post(request: Request) -> Response:
        device, oauth_principal = await _authenticate_streamable_mcp(request)

        try:
            body = await request.json()
        except Exception as exc:
            raise HTTPException(status_code=400, detail=f"Invalid JSON: {exc}") from exc

        if not isinstance(body, dict):
            raise HTTPException(status_code=400, detail="JSON-RPC payload must be an object")

        msg_id = body.get("id")
        method = body.get("method")
        params = body.get("params") or {}
        if not isinstance(params, dict):
            params = {}

        incoming_sid = (request.headers.get("mcp-session-id") or "").strip()
        if incoming_sid and incoming_sid in streamable_sessions:
            sid = incoming_sid
        else:
            sid = incoming_sid or f"mcp-{uuid.uuid4().hex}"
            streamable_sessions[sid] = {
                "created_at": time.time(),
                "source": "chatgpt" if oauth_principal is not None else _resolve_client_source(
                    request.headers.get("x-pax-client"),
                    session_id=sid,
                ),
            }
            if len(streamable_sessions) > 512:
                oldest = sorted(streamable_sessions.items(), key=lambda kv: kv[1]["created_at"])[:64]
                for old_sid, _ in oldest:
                    streamable_sessions.pop(old_sid, None)

        if msg_id is None:
            logger.debug("Received Streamable HTTP MCP notification: %s", method)
            return Response(status_code=202, headers={"Mcp-Session-Id": sid})

        if method == "initialize" and oauth_principal is None:
            hdr_client = request.headers.get("x-pax-client")
            client_info = params.get("clientInfo") if isinstance(params.get("clientInfo"), dict) else {}
            streamable_sessions[sid]["source"] = _resolve_client_source(
                hdr_client,
                client_name=str(client_info.get("name") or ""),
                session_id=sid,
            )

        current_source = "chatgpt" if oauth_principal is not None else streamable_sessions[sid]["source"]
        private = (
            (request.headers.get("x-fleet-incognito") == "1")
            or (not memory.settings(namespace)[0])
        )
        scoped_jobs, origins, scoped_rooms, epoch = _get_pool(sid, private)
        caller_id = (
            f"oauth:{oauth_principal.token_id}:{oauth_principal.client_id[:32]}"
            if oauth_principal is not None
            else _format_caller_identity(device, transport="mcp-http", session_id=sid)
        )
        response_payload = await _handle_rpc_request(
            msg_id,
            method,
            params,
            scoped_jobs,
            skills,
            mcp_proxy,
            sid,
            memory,
            namespace,
            private,
            origins,
            epoch,
            warm_sessions,
            rooms=scoped_rooms,
            agy_bin=current_cfg().agy_bin,
            browser_hub=browser_hub,
            bridge_id=identity.bridge_id,
            bridge_name=bridge_display_name,
            config_store=config_store,
            on_config_change=_apply_live_config,
            updater=bridge_updater,
            caller=caller_id,
            session_source=current_source,
            chatgpt_archive=chatgpt_archive,
            allowed_scopes=oauth_principal.scopes if oauth_principal is not None else None,
            external_client=oauth_principal is not None,
            default_protocol_version=STREAMABLE_DEFAULT_PROTOCOL_VERSION,
        )
        return JSONResponse(
            response_payload,
            status_code=200,
            headers={"Mcp-Session-Id": sid},
        )

    @app.get("/mcp")
    async def mcp_streamable_get(request: Request) -> Response:
        await _authenticate_streamable_mcp(request)
        accept = (request.headers.get("accept") or "").lower()
        if "text/event-stream" not in accept:
            return Response(status_code=405, headers={"Allow": "POST, DELETE, OPTIONS"})

        async def _heartbeat_stream():
            try:
                while not await request.is_disconnected():
                    yield ": heartbeat\n\n"
                    await asyncio.sleep(current_cfg().heartbeat_interval_sec)
            except asyncio.CancelledError:
                pass

        return StreamingResponse(
            _heartbeat_stream(),
            media_type="text/event-stream",
            headers={
                "Cache-Control": "no-cache",
                "Connection": "keep-alive",
                "X-Accel-Buffering": "no",
            },
        )

    @app.delete("/mcp")
    async def mcp_streamable_delete(request: Request) -> Response:
        await _authenticate_streamable_mcp(request)
        sid = (request.headers.get("mcp-session-id") or "").strip()
        if sid:
            streamable_sessions.pop(sid, None)
        return Response(status_code=204)

    return app


async def _handle_rpc_request(
    msg_id: Any,
    method: str | None,
    params: dict[str, Any],
    jobs: JobManager,
    skills: SkillRegistry,
    mcp_proxy: McpProxyManager,
    session_id: str,
    memory: Memory,
    namespace: str,
    private: bool,
    origins: dict[str, tuple[str, str] | str],
    epoch: int = 0,
    warm_sessions: dict[tuple[str, int, str], tuple[str, float]] | None = None,
    rooms: RoomManager | None = None,
    agy_bin: str = "agy",
    browser_hub: BrowserHub | None = None,
    bridge_id: str = "",
    bridge_name: str = "",
    config_store: RuntimeConfigStore | None = None,
    on_config_change: Any | None = None,
    updater: BridgeUpdater | None = None,
    caller: str = "",
    session_source: str = DEFAULT_SOURCE,
    chatgpt_archive: ChatGptArchive | None = None,
    allowed_scopes: frozenset[str] | None = None,
    external_client: bool = False,
    default_protocol_version: str = PROTOCOL_VERSION,
) -> dict[str, Any]:
    if warm_sessions is None:
        warm_sessions = {}
    current_source = normalize_source(session_source)
    permitted_tools = (
        allowed_tools_for_scopes(allowed_scopes) if allowed_scopes is not None else None
    )
    if method == "initialize":
        negotiated_version = _negotiate_protocol_version(
            params.get("protocolVersion") if isinstance(params, dict) else None,
            default_version=default_protocol_version,
        )
        agents_list = jobs.list_agents()
        if external_client:
            scope_list = sorted(allowed_scopes) if allowed_scopes else []
            ext_lines = [
                f"Connected to Pax Fleet Bridge '{bridge_name or bridge_id or 'local'}' as an external MCP client (channel: {current_source}).",
                f"Authorized scopes: {', '.join(scope_list) or 'none'}.",
                "Use search / fetch / recall_memory / search_chatgpt_history to look up the user's Pax memory and imported ChatGPT archive.",
            ]
            if allowed_scopes and "pax:write" in allowed_scopes:
                ext_lines.append(
                    "Use remember_fact for explicit durable facts and log_chatgpt_summary to share concise ChatGPT conversation summaries back to Pax on phone and Chrome."
                )
            if not private and chatgpt_archive is not None:
                archive_stat = chatgpt_archive.status()
                if archive_stat["conversation_count"] > 0:
                    ext_lines.append(
                        f"ChatGPT archive: {archive_stat['conversation_count']} conversations ({archive_stat['message_count']} messages)."
                    )
            instructions = "\n".join(ext_lines)
        else:
            base_instructions = _load_fleet_instructions()
            scope_header = _build_bridge_scope_header(
                bridge_id=bridge_id,
                bridge_name=bridge_name,
                agents=agents_list,
            )
            instructions = f"{scope_header}\n\n{base_instructions}" if base_instructions else scope_header
            if "open_url" not in instructions:
                instructions += (
                    "\n\n## Actionable Links & Cross-Agent URL Handoff\n"
                    "- Never read raw URLs aloud unless explicitly asked, but ALWAYS use exact URLs from structured `links` "
                    "or `[Links for tools ...]` blocks in fleet updates and `check_status`.\n"
                    "- To open a link on the user's laptop/computer, call `browser_command(method=\"tabs.create\", params={\"url\": \"<exact-url>\", \"active\": true})`.\n"
                    "- To open a link on the user's phone, call the local `open_url(url=\"<exact-url>\")` tool.\n"
                    "- When passing a link to another agent via `dispatch_task`, include the exact URL verbatim."
                )
            default_skills_prompt = skills.build_default_startup_prompt(max_chars=2600)
            if default_skills_prompt:
                instructions += "\n\n" + default_skills_prompt
            if not private:
                live_rooms = rooms.list_rooms(owner_session_id=session_id, private=private) if rooms else []
                session_board, undelivered_ids = memory.session_board_briefing(
                    namespace,
                    live_running=jobs.active_sessions_snapshot(),
                    active_rooms=live_rooms,
                    max_chars=2400,
                )
                if session_board:
                    instructions += "\n\n" + session_board
                if undelivered_ids:
                    memory.mark_sessions_delivered(namespace, undelivered_ids)
                if brief := memory.briefing(
                    namespace,
                    max_chars=1600,
                    max_entry_chars=240,
                    source=current_source,
                ):
                    instructions += "\n\n" + brief
                if chatgpt_archive is not None:
                    archive_stat = chatgpt_archive.status()
                    if archive_stat["conversation_count"] > 0:
                        instructions += (
                            f"\n\nChatGPT archive: {archive_stat['conversation_count']} imported "
                            f"conversations ({archive_stat['message_count']} messages) searchable "
                            f"via search_chatgpt_history and get_chatgpt_conversation."
                        )
        logger.info(
            "MCP initialize (session=%s, source=%s, external=%s, proto=%s, instructions=%d chars)",
            session_id[:8],
            current_source,
            external_client,
            negotiated_version,
            len(instructions),
        )
        server_info: dict[str, Any] = dict(SERVER_INFO)
        if bridge_id:
            server_info["bridge_id"] = bridge_id
        if bridge_name:
            server_info["bridge_name"] = bridge_name
        server_info["channel"] = current_source
        if not external_client or (allowed_scopes and "pax:agents" in allowed_scopes):
            server_info["agents"] = [
                a["name"] for a in agents_list if a.get("available") and not a.get("gateway_only")
            ]
        return {
            "jsonrpc": "2.0",
            "id": msg_id,
            "result": {
                "protocolVersion": negotiated_version,
                "capabilities": {
                    "tools": {"listChanged": False},
                },
                "serverInfo": server_info,
                "instructions": instructions,
                "privateSession": private,
            },
        }

    if method == "ping":
        return {"jsonrpc": "2.0", "id": msg_id, "result": {}}

    if method == "tools/list":
        agent_names = [
            a["name"]
            for a in jobs.list_agents()
            if a.get("available") and not a.get("gateway_only")
        ]
        max_schema_agents = 12
        if len(agent_names) <= max_schema_agents:
            joined = ", ".join(f"'{n}'" for n in agent_names)
        else:
            shown = ", ".join(f"'{n}'" for n in agent_names[:max_schema_agents])
            joined = (
                f"{shown}, ... (+{len(agent_names) - max_schema_agents} more; "
                "call list_agents to see all)"
            )
        tools_payload: list[dict[str, Any]] = []
        for t in TOOL_DEFINITIONS:
            if t["name"] == "dispatch_task" and agent_names:
                t_copy = json.loads(json.dumps(t))
                t_copy["description"] = (
                    f"Asynchronously dispatch a task directly to the exact agent requested by the user "
                    f"(available: {joined}). Ground the prompt strictly in the CURRENT active topic "
                    f"(never copy old prior-call tasks unless asked), clarify briefly if the user hasn't "
                    f"stated what to ask yet, and pass worktree=true for code edits on local agy. "
                    f"Returns immediately while the agent executes in the background; "
                    f"an automatic fleet update arrives when finished."
                )
                t_copy["inputSchema"]["properties"]["agent"]["description"] = (
                    f"Exact target agent name or alias ({joined}). "
                    "Match the exact agent and host the user asked for."
                )
                tools_payload.append(t_copy)
            else:
                tools_payload.append(t)
        tools_payload.extend(WEB_TOOLS)
        tools_payload.extend(REDDIT_TOOLS)
        if browser_hub is not None:
            tools_payload.extend(BROWSER_TOOLS)
            tools_payload.extend(PITON_TOOLS)
        archive_tools = CHATGPT_ARCHIVE_TOOLS if (not private and chatgpt_archive is not None) else []
        connector_tools = CHATGPT_CONNECTOR_TOOLS if (not private and external_client) else []
        all_tools = [
            _with_tool_annotations(t)
            for t in (tools_payload + ([] if private else MEMORY_TOOLS) + archive_tools + connector_tools)
        ]
        if permitted_tools is not None:
            all_tools = [t for t in all_tools if t["name"] in permitted_tools]
        return {
            "jsonrpc": "2.0",
            "id": msg_id,
            "result": {"tools": all_tools},
        }

    if method == "tools/call":
        t0 = time.monotonic()
        tool_name = params.get("name", "")
        arguments = params.get("arguments") or {}
        if not isinstance(arguments, dict):
            arguments = {}
        if permitted_tools is not None and tool_name not in permitted_tools:
            return {
                "jsonrpc": "2.0",
                "id": msg_id,
                "error": {
                    "code": -32003,
                    "message": f"Tool '{tool_name}' is not authorized for this OAuth token's scopes.",
                },
            }
        if tool_name == "search" and not private:
            q = str(arguments.get("query") or "").strip()
            raw_limit = arguments.get("limit")
            try:
                s_limit = max(1, min(20, int(raw_limit))) if raw_limit is not None else 10
            except (TypeError, ValueError):
                s_limit = 10
            results: list[dict[str, Any]] = []
            # 1. Pax saved facts & recent memory matches
            mem_rows = memory.rows(namespace, q, limit=min(s_limit, 10))
            for row in mem_rows:
                prefix = "fact" if row["kind"] == "fact" else "mem"
                item_id = f"{prefix}:{row['id']}"
                results.append(
                    {
                        "id": item_id,
                        "title": f"Pax {row['kind']} ({row.get('source', 'phone')})",
                        "text": str(row["content"])[:400],
                        "url": f"pax://memory/{item_id}",
                    }
                )
            # 2. Archived ChatGPT threads
            if chatgpt_archive is not None and len(results) < s_limit:
                archive_hits = chatgpt_archive.search(q, limit=s_limit - len(results), max_per_conversation=1)
                for hit in archive_hits:
                    results.append(
                        {
                            "id": f"chatgpt:{hit['conversation_id']}",
                            "title": hit["title"],
                            "text": str(hit.get("snippet") or "")[:400],
                            "url": hit.get("source_url") or f"https://chatgpt.com/c/{hit['conversation_id']}",
                        }
                    )
            result_obj, is_error = {"results": results[:s_limit]}, False
        elif tool_name == "fetch" and not private:
            item_id = str(arguments.get("id") or "").strip()
            if item_id.startswith(("fact:", "mem:")):
                rec_id = item_id.split(":", 1)[1]
                matched = [r for r in memory.rows(namespace, limit=200) if str(r["id"]) == rec_id]
                if not matched:
                    result_obj, is_error = {"error": f"Memory item not found: {item_id}"}, True
                else:
                    row = matched[0]
                    result_obj, is_error = {
                        "id": item_id,
                        "title": f"Pax {row['kind']} ({row.get('source', 'phone')})",
                        "text": str(row["content"]),
                        "url": f"pax://memory/{item_id}",
                        "metadata": {
                            "kind": row["kind"],
                            "source": row.get("source", "phone"),
                            "created": row.get("created"),
                            "session_id": row.get("session_id"),
                        },
                    }, False
            elif item_id.startswith("chatgpt:") and chatgpt_archive is not None:
                cid = item_id.split(":", 1)[1]
                conv = chatgpt_archive.get_conversation(cid, offset=0, limit=100)
                if conv is None:
                    result_obj, is_error = {"error": f"ChatGPT conversation not found: {item_id}"}, True
                else:
                    transcript = "\n\n".join(
                        f"[{t['role'].capitalize()}]: {t['content']}" for t in conv["turns"]
                    )
                    result_obj, is_error = {
                        "id": item_id,
                        "title": conv["title"],
                        "text": transcript,
                        "url": conv.get("source_url") or f"https://chatgpt.com/c/{cid}",
                        "metadata": {
                            "conversation_id": cid,
                            "gizmo_id": conv.get("gizmo_id"),
                            "origin": conv.get("origin"),
                            "total_messages": conv.get("total_messages"),
                            "has_more": conv.get("has_more"),
                        },
                    }, False
            else:
                result_obj, is_error = {"error": f"Unknown resource id format: {item_id}"}, True
        elif tool_name == "log_chatgpt_summary" and not private:
            raw_title = str(arguments.get("title") or "").strip()[:160]
            raw_summary = str(arguments.get("summary") or "").strip()
            if not raw_summary:
                result_obj, is_error = {"error": "summary is required"}, True
            else:
                label = f"[ChatGPT: {raw_title}] " if raw_title else "[ChatGPT] "
                rec_id = memory.put(
                    namespace,
                    session_id,
                    "agent_summary",
                    f"{label}{raw_summary}",
                    source="chatgpt",
                )
                result_obj, is_error = {"id": rec_id, "source": "chatgpt", "saved": bool(rec_id)}, False
        elif tool_name == "remember_fact" and not private and str(arguments.get("content", "")).strip():
            result_obj, is_error = {
                "id": memory.put(
                    namespace,
                    session_id,
                    "fact",
                    str(arguments["content"]),
                    source=current_source,
                )
            }, False
        elif tool_name == "recall_memory" and not private:
            raw_sid = str(arguments.get("session_id") or "").strip()
            target_sid: str | None = None
            if raw_sid:
                target_sid = session_id if raw_sid.lower() in ("current", "this", "active", "now") else raw_sid
            raw_source = str(arguments.get("source") or "").strip().lower()
            target_source: str | None = (
                None if raw_source in ("", "all", "*") else normalize_source(raw_source)
            )
            raw_order = str(arguments.get("order") or "").strip().lower()
            if raw_order not in ("asc", "desc"):
                raw_order = "asc" if target_sid is not None else "desc"
            raw_limit = arguments.get("limit")
            try:
                rec_limit = max(1, min(80, int(raw_limit))) if raw_limit is not None else (50 if target_sid else 25)
            except (TypeError, ValueError):
                rec_limit = 50 if target_sid else 25
            records = memory.rows(
                namespace,
                str(arguments.get("query", "")),
                session_id=target_sid,
                source=target_source,
                order=raw_order,
                limit=rec_limit,
            )
            result_obj, is_error = {
                "session_id": target_sid,
                "source": target_source or "all",
                "order": raw_order,
                "count": len(records),
                "records": records,
            }, False
        elif tool_name == "forget_memory" and not private:
            memory.forget(namespace, arguments.get("id"), arguments.get("since"), arguments.get("session_id"))
            result_obj, is_error = {"forgotten": True}, False
        elif tool_name == "search_chatgpt_history" and not private and chatgpt_archive is not None:
            raw_limit = arguments.get("limit")
            try:
                search_limit = max(1, min(50, int(raw_limit))) if raw_limit is not None else 12
            except (TypeError, ValueError):
                search_limit = 12
            try:
                matches = chatgpt_archive.search(
                    str(arguments.get("query") or ""),
                    title=str(arguments["title"]) if arguments.get("title") else None,
                    gizmo_id=str(arguments["gizmo_id"]) if arguments.get("gizmo_id") else None,
                    after=arguments.get("after"),
                    before=arguments.get("before"),
                    limit=search_limit,
                )
                result_obj, is_error = {
                    "query": str(arguments.get("query") or ""),
                    "count": len(matches),
                    "results": matches,
                }, False
            except ValueError as exc:
                result_obj, is_error = {"error": str(exc)}, True
        elif tool_name == "get_chatgpt_conversation" and not private and chatgpt_archive is not None:
            conv_id = str(arguments.get("conversation_id") or "").strip()
            raw_offset = arguments.get("offset")
            raw_limit = arguments.get("limit")
            try:
                conv_offset = max(0, int(raw_offset)) if raw_offset is not None else 0
            except (TypeError, ValueError):
                conv_offset = 0
            try:
                conv_limit = max(1, min(200, int(raw_limit))) if raw_limit is not None else 50
            except (TypeError, ValueError):
                conv_limit = 50
            conv = chatgpt_archive.get_conversation(conv_id, offset=conv_offset, limit=conv_limit)
            if conv is None:
                result_obj, is_error = {"error": f"ChatGPT conversation not found: {conv_id}"}, True
            else:
                result_obj, is_error = conv, False
        elif tool_name == "web_search":
            raw_max = arguments.get("max_results")
            try:
                max_results = int(raw_max) if raw_max is not None else None
            except (TypeError, ValueError):
                max_results = None
            result_obj, is_error = await mcp_proxy.web_search(
                query=str(arguments.get("query") or ""),
                max_results=max_results,
                region=str(arguments.get("region")) if arguments.get("region") else None,
                safesearch=str(arguments.get("safesearch")) if arguments.get("safesearch") else None,
            )
        elif tool_name == "web_fetch":
            result_obj, is_error = await mcp_proxy.web_fetch(
                url=str(arguments.get("url") or ""),
            )
        elif tool_name == "reddit_search":
            raw_limit = arguments.get("limit")
            try:
                limit = int(raw_limit) if raw_limit is not None else 5
            except (TypeError, ValueError):
                limit = 5
            result_obj, is_error = await mcp_proxy.reddit_search(
                query=str(arguments.get("query") or ""),
                subreddit=str(arguments.get("subreddit")) if arguments.get("subreddit") else None,
                sort=str(arguments.get("sort") or "relevance"),
                time_filter=str(arguments.get("time_filter") or "all"),
                limit=limit,
            )
        elif tool_name == "reddit_browse":
            raw_limit = arguments.get("limit")
            try:
                limit = int(raw_limit) if raw_limit is not None else 5
            except (TypeError, ValueError):
                limit = 5
            result_obj, is_error = await mcp_proxy.reddit_browse(
                subreddit=str(arguments.get("subreddit") or ""),
                sort=str(arguments.get("sort") or "hot"),
                time_filter=str(arguments.get("time_filter") or "day"),
                limit=limit,
            )
        elif tool_name == "reddit_fetch_post":
            raw_climit = arguments.get("comment_limit")
            try:
                comment_limit = int(raw_climit) if raw_climit is not None else 5
            except (TypeError, ValueError):
                comment_limit = 5
            result_obj, is_error = await mcp_proxy.reddit_fetch_post(
                url_or_id=str(arguments.get("url_or_id") or ""),
                comment_limit=comment_limit,
            )
        elif tool_name in ("browser_status", "browser_inspect", "browser_command"):
            result_obj, is_error = await _execute_browser_tool(tool_name, arguments, browser_hub)
        elif tool_name in PITON_TOOL_NAMES:
            result_obj, is_error = await _execute_piton_tool(tool_name, arguments, browser_hub)
        elif tool_name in ("check_bridge_updates", "update_bridge"):
            result_obj, is_error = await _execute_update_tool(
                tool_name,
                arguments,
                updater=updater,
                caller=caller or f"mcp:{session_id[:8]}",
                session_id=session_id,
            )
        elif tool_name in (
            "get_bridge_config",
            "update_bridge_config",
            "reset_bridge_config",
            "manage_fleet_agents",
        ):
            result_obj, is_error = _execute_config_tool(
                tool_name,
                arguments,
                config_store=config_store,
                on_config_change=on_config_change,
                caller=caller or f"mcp:{session_id[:8]}",
                session_id=session_id,
            )
        else:
            original = str(arguments.get("prompt", ""))
            effective_agent: str | None = None
            effective_session_key: str | None = None
            if tool_name == "dispatch_task" and not private and original.strip():
                requested_agent = str(arguments.get("agent") or "").strip()
                if not requested_agent and arguments.get("session"):
                    live_prev, db_prev = jobs.resolve_session_ref(str(arguments["session"]))
                    if live_prev is not None:
                        requested_agent = live_prev.agent
                    elif db_prev is not None:
                        requested_agent = str(db_prev.get("agent") or "")
                requested_agent = requested_agent or "hermes"
                try:
                    effective_agent, effective_session_key = jobs.resolve_effective_session(requested_agent)
                except KeyError:
                    effective_agent, effective_session_key = None, None
                warm = warm_sessions.get((namespace, epoch, current_source))
                if (
                    effective_agent == "hermes"
                    and effective_session_key is not None
                    and warm is not None
                    and warm[0] == effective_session_key
                ):
                    brief = memory.delta_briefing(
                        namespace,
                        since=warm[1],
                        source=current_source,
                    )
                else:
                    brief = memory.briefing(namespace, source=current_source)
                if brief:
                    arguments = {**arguments, "prompt": original + "\n\n" + brief}
            result_obj, is_error = await _execute_tool_call(
                tool_name,
                arguments,
                jobs,
                skills,
                rooms=rooms,
                session_id=session_id,
                session_source=current_source,
                private=private,
                agy_bin=agy_bin,
            )
            if tool_name == "dispatch_task" and not is_error and not private:
                origins[result_obj["job_id"]] = (session_id, current_source)
                handle_tag = f" {result_obj['handle']}" if result_obj.get("handle") else ""
                memory.put(
                    namespace,
                    session_id,
                    "dispatch_prompt",
                    f"[Dispatch{handle_tag} -> {result_obj['agent']}] {original}",
                    source=current_source,
                )
                if effective_agent == "hermes" and effective_session_key is not None:
                    warm_sessions[(namespace, epoch, current_source)] = (
                        effective_session_key,
                        time.time(),
                    )
            if tool_name == "check_status" and not private:
                jid = arguments.get("job_id")
                sess_ref = arguments.get("session")
                lookup_id = jid or sess_ref
                durable = memory.rows(namespace, kind="job", identifier=jid, limit=8)
                if lookup_id and durable and not result_obj.get("found"):
                    result_obj = {"found": True, "job": {"job_id": lookup_id, "summary": durable[0]["content"]}}
                elif not lookup_id:
                    already_listed = {
                        str(item.get("job_id") or "")
                        for key in ("running", "undelivered", "recent")
                        for item in (result_obj.get(key) or [])
                        if isinstance(item, dict)
                    }
                    extra_durable = [row for row in durable if str(row.get("id") or "") not in already_listed]
                    if extra_durable:
                        result_obj["stored"] = extra_durable
        elapsed_ms = round((time.monotonic() - t0) * 1000, 1)
        logger.info(
            "TOOL CALL %s -> err=%s in %.1fms",
            tool_name,
            is_error,
            elapsed_ms,
        )
        audit_payload: dict[str, Any] = {
            "session_id": session_id,
            "tool": tool_name,
            "is_error": is_error,
            "elapsed_ms": elapsed_ms,
        }
        if isinstance(result_obj, dict):
            for k in ("job_id", "handle", "agent", "status", "room_id"):
                if result_obj.get(k) is not None:
                    audit_payload[k] = result_obj[k]
        _audit_event("tool_call", audit_payload)
        mcp_images: list[dict[str, str]] = []
        if isinstance(result_obj, dict) and "_mcp_images" in result_obj:
            raw_imgs = result_obj.pop("_mcp_images")
            if isinstance(raw_imgs, list):
                for img in raw_imgs:
                    if (
                        isinstance(img, dict)
                        and isinstance(img.get("mimeType"), str)
                        and img["mimeType"].startswith("image/")
                        and isinstance(img.get("data"), str)
                        and img["data"]
                    ):
                        mcp_images.append({"mimeType": img["mimeType"], "data": img["data"]})
        content_blocks: list[dict[str, Any]] = [
            {
                "type": "text",
                "text": json.dumps(result_obj, separators=(",", ":")),
            }
        ]
        for img in mcp_images:
            content_blocks.append(
                {
                    "type": "image",
                    "data": img["data"],
                    "mimeType": img["mimeType"],
                }
            )
        return {
            "jsonrpc": "2.0",
            "id": msg_id,
            "result": {
                "content": content_blocks,
                "isError": is_error,
            },
        }

    return {
        "jsonrpc": "2.0",
        "id": msg_id,
        "error": {
            "code": -32601,
            "message": f"Method not found: {method}",
        },
    }


async def _execute_update_tool(
    tool_name: str,
    arguments: dict[str, Any],
    *,
    updater: BridgeUpdater | None,
    caller: str,
    session_id: str,
) -> tuple[dict[str, Any], bool]:
    if updater is None:
        return {"error": "Bridge updater is unavailable"}, True
    try:
        if tool_name == "check_bridge_updates":
            refresh = bool(arguments.get("refresh", False))
            raw_channel = arguments.get("channel")
            channel = str(raw_channel).strip() if raw_channel is not None else None
            return await updater.check_updates(refresh=refresh, channel=channel), False

        if tool_name == "update_bridge":
            raw_target = arguments.get("target")
            target = str(raw_target).strip() if raw_target is not None else None
            force = bool(arguments.get("force", False))
            reload_extensions = bool(arguments.get("reload_extensions", True))
            confirmed = bool(arguments.get("confirmed", False))
            result = await updater.apply_update(
                target=target,
                force=force,
                reload_extensions=reload_extensions,
                confirmed=confirmed,
            )
            _audit_event(
                "bridge_update",
                {
                    "session_id": session_id,
                    "caller": caller,
                    "action": "apply",
                    "status": result.get("status"),
                    "confirmed": confirmed,
                    "force": force,
                    "from_version": result.get("from_version") or result.get("current_version"),
                    "to_version": result.get("to_version"),
                    "from_sha": result.get("from_sha") or result.get("current_sha"),
                    "to_sha": result.get("to_sha"),
                    "target_ref": result.get("target_ref"),
                    "rolled_back": result.get("rolled_back"),
                    "blocking_reasons": result.get("blocking_reasons"),
                    "extensions_reloaded": len(result.get("extensions_reloaded") or []),
                },
            )
            is_err = result.get("status") in ("blocked", "rolled_back", "error")
            return result, is_err

        return {"error": f"Unknown update tool: {tool_name}"}, True
    except UpdateValidationError as exc:
        return {"error": str(exc)}, True


def _execute_config_tool(
    tool_name: str,
    arguments: dict[str, Any],
    *,
    config_store: RuntimeConfigStore | None,
    on_config_change: Any | None,
    caller: str,
    session_id: str,
) -> tuple[dict[str, Any], bool]:
    if config_store is None:
        return {"error": "Runtime config store is unavailable"}, True

    try:
        if tool_name == "get_bridge_config":
            raw_keys = arguments.get("keys")
            keys: list[str] | None = None
            if raw_keys is not None:
                if not isinstance(raw_keys, list):
                    return {"error": "'keys' must be a list of setting names."}, True
                keys = [str(k) for k in raw_keys]
            return config_store.snapshot(keys), False

        if tool_name == "update_bridge_config":
            updates = arguments.get("updates")
            confirmed = bool(arguments.get("confirmed", False))
            result = config_store.apply_updates(updates, confirmed=confirmed)
            if result.get("applied"):
                if on_config_change is not None:
                    on_config_change()
                _audit_event(
                    "config_change",
                    {
                        "session_id": session_id,
                        "caller": caller,
                        "action": "update",
                        "changes": result.get("changes", {}),
                        "confirmed": confirmed,
                    },
                )
            return result, False

        if tool_name == "reset_bridge_config":
            raw_keys = arguments.get("keys")
            keys = None
            if raw_keys is not None:
                if not isinstance(raw_keys, list):
                    return {"error": "'keys' must be a list of setting names."}, True
                keys = [str(k) for k in raw_keys]
            result = config_store.reset(keys)
            if on_config_change is not None:
                on_config_change()
            _audit_event(
                "config_change",
                {
                    "session_id": session_id,
                    "caller": caller,
                    "action": "reset",
                    "reset_keys": result.get("reset_keys", []),
                    "changes": result.get("changes", {}),
                },
            )
            return result, False

        if tool_name == "manage_fleet_agents":
            action = str(arguments.get("action") or "").strip().lower()
            name = arguments.get("name")
            updates = arguments.get("updates")
            if updates is not None and not isinstance(updates, dict):
                return {"error": "'updates' must be an object."}, True
            confirmed = bool(arguments.get("confirmed", False))
            result = config_store.manage_local_agent(
                action,
                name=str(name) if name is not None else None,
                updates=updates,
                confirmed=confirmed,
            )
            if result.get("applied"):
                if on_config_change is not None:
                    on_config_change()
                _audit_event(
                    "config_change",
                    {
                        "session_id": session_id,
                        "caller": caller,
                        "action": f"fleet_agent_{action}",
                        "agent": result.get("agent"),
                        "changes": result.get("changes", {}),
                        "confirmed": confirmed,
                    },
                )
            return result, False

        return {"error": f"Unknown config tool: {tool_name}"}, True
    except ConfigValidationError as exc:
        return {"error": str(exc)}, True


async def _execute_browser_tool(
    tool_name: str,
    arguments: dict[str, Any],
    browser_hub: BrowserHub | None,
) -> tuple[dict[str, Any], bool]:
    if browser_hub is None:
        return {"error": "Browser hub is unavailable"}, True

    client_id = str(arguments.get("client_id") or arguments.get("clientId") or "").strip() or None
    try:
        if tool_name == "browser_status":
            clients = browser_hub.list_clients()
            payload: dict[str, Any] = {
                "connected": len(clients) > 0,
                "clients": clients,
            }
            if clients and arguments.get("include_tabs", True):
                payload["tabs"] = await browser_hub.send_command("tabs.list", {}, client_id=client_id)
            return payload, False

        if tool_name == "browser_inspect":
            raw_tab_id = arguments.get("tab_id")
            tab_params: dict[str, Any] = {}
            if raw_tab_id is not None:
                tab_params["tabId"] = int(raw_tab_id)
            max_elements = int(arguments.get("max_elements") or 60)
            max_text_chars = int(arguments.get("max_text_chars") or 6000)

            snap = await browser_hub.send_command(
                "page.snapshot",
                {**tab_params, "maxElements": max_elements},
                client_id=client_id,
            )
            content = await browser_hub.send_command(
                "page.content",
                {**tab_params, "maxChars": max_text_chars},
                client_id=client_id,
            )
            return {
                "title": snap.get("title") or content.get("title"),
                "url": snap.get("url") or content.get("url"),
                "viewport": snap.get("viewport"),
                "text": str(content.get("text") or "")[:max_text_chars],
                "elementCount": snap.get("elementCount", 0),
                "elements": snap.get("elements") or [],
            }, False

        if tool_name == "browser_command":
            method = str(arguments.get("method") or "").strip()
            if not method:
                return {"error": "method is required"}, True
            params = arguments.get("params") if isinstance(arguments.get("params"), dict) else {}
            raw_timeout = arguments.get("timeout_sec")
            timeout_sec = float(raw_timeout) if raw_timeout is not None else None
            include_base64 = bool(params.get("include_base64", False))
            ext_params = {k: v for k, v in params.items() if k != "include_base64"}

            result = await browser_hub.send_command(
                method,
                ext_params,
                client_id=client_id,
                timeout_sec=timeout_sec,
            )
            if method == "tabs.screenshot" and isinstance(result, dict):
                result = browser_hub.persist_screenshot_result(result, include_base64=include_base64)
            return {"ok": True, "method": method, "result": result}, False

        return {"error": f"Unknown browser tool: {tool_name}"}, True
    except BrowserHubError as exc:
        return {"error": exc.message, "code": exc.code}, True
    except Exception as exc:
        return {"error": str(exc)}, True


def _coerce_json_object(raw: Any) -> dict[str, Any] | None:
    if isinstance(raw, dict):
        return raw
    if isinstance(raw, str):
        text = raw.strip()
        if not text:
            return None
        try:
            parsed = json.loads(text)
            if isinstance(parsed, dict):
                return parsed
        except Exception:
            return None
    return None


def _persist_piton_capture(
    cap_data: dict[str, Any],
    *,
    tab_id: int,
    browser_hub: BrowserHub,
    images_out: list[dict[str, str]],
) -> dict[str, Any]:
    data_url = str(cap_data.get("dataUrl") or "")
    mime = str(cap_data.get("mimeType") or "image/jpeg")
    fmt = "png" if "png" in mime.lower() else "jpeg"
    raw_b64 = ""
    if data_url.startswith("data:image/") and "," in data_url:
        header, _, raw_b64 = data_url.partition(",")
        mime = header[len("data:") :].split(";", 1)[0] or mime
        fmt = "png" if "png" in mime.lower() else "jpeg"

    compact: dict[str, Any] = {
        "mode": cap_data.get("mode"),
        "captured": bool(cap_data.get("captured")),
    }
    if cap_data.get("width") is not None:
        compact["width"] = cap_data["width"]
    if cap_data.get("height") is not None:
        compact["height"] = cap_data["height"]
    if cap_data.get("reason"):
        compact["reason"] = cap_data["reason"]

    if raw_b64:
        persisted = browser_hub.persist_screenshot_result(
            {
                "tabId": tab_id,
                "format": fmt,
                "fullPage": False,
                "via": "pitonBridge.captureViewport",
                "data": raw_b64,
            },
            include_base64=False,
        )
        compact["mimeType"] = mime
        compact["bytes"] = persisted.get("bytes")
        if persisted.get("saved_path"):
            compact["saved_path"] = persisted["saved_path"]
        compact["imageAttached"] = True
        images_out.append({"mimeType": mime, "data": raw_b64})

    return compact


async def _execute_piton_tool(
    tool_name: str,
    arguments: dict[str, Any],
    browser_hub: BrowserHub | None,
) -> tuple[dict[str, Any], bool]:
    if browser_hub is None:
        return {"error": "Browser hub is unavailable"}, True

    client_id = str(arguments.get("client_id") or arguments.get("clientId") or "").strip() or None
    default_url = os.environ.get(
        "PAX_PITON_URL", "https://silas-workstation.taild7c550.ts.net:8445/projects"
    ).strip()

    async def resolve_tab(*, auto_open: bool) -> tuple[int | None, dict[str, Any]]:
        resolve_params: dict[str, Any] = {
            "autoOpen": auto_open,
            "defaultUrl": default_url,
        }
        if arguments.get("tab_id") is not None:
            resolve_params["tabId"] = int(arguments["tab_id"])
        resolved = await browser_hub.send_command(
            "piton.resolveTab",
            resolve_params,
            client_id=client_id,
            timeout_sec=20.0,
        )
        if not isinstance(resolved, dict) or not resolved.get("found"):
            err_payload = dict(resolved) if isinstance(resolved, dict) else {"code": "no_piton_tab"}
            err_payload.setdefault("ok", False)
            err_payload.setdefault("error", err_payload.get("message") or "No open Piton tab found")
            return None, err_payload
        return int(resolved["tabId"]), resolved

    async def call_bridge(tab_id: int, method: str, args: list[Any], *, timeout_sec: float = 30.0) -> Any:
        call_res = await browser_hub.send_command(
            "page.call",
            {"tabId": tab_id, "path": f"pitonBridge.{method}", "args": args},
            client_id=client_id,
            timeout_sec=timeout_sec,
        )
        return call_res.get("value") if isinstance(call_res, dict) else None

    try:
        if tool_name == "piton_inspect":
            tab_id, meta = await resolve_tab(auto_open=bool(arguments.get("auto_open", True)))
            if tab_id is None:
                return meta, True
            inspected = await call_bridge(tab_id, "inspect", [])
            if not isinstance(inspected, dict):
                return {"ok": False, "tabId": tab_id, "error": "Empty inspect response"}, True
            payload: dict[str, Any] = {"tabId": tab_id, "opened": bool(meta.get("opened")), **inspected}
            images: list[dict[str, str]] = []
            if arguments.get("include_screenshot") is True and inspected.get("ok"):
                shot_opts: dict[str, Any] = {"format": "jpeg", "quality": 82}
                if arguments.get("camera_preset"):
                    shot_opts["preset"] = str(arguments["camera_preset"])
                cap = await call_bridge(tab_id, "captureViewport", [shot_opts])
                if isinstance(cap, dict) and cap.get("ok") and isinstance(cap.get("data"), dict):
                    payload["screenshot"] = _persist_piton_capture(
                        cap["data"], tab_id=tab_id, browser_hub=browser_hub, images_out=images
                    )
            if images:
                payload["_mcp_images"] = images
            return payload, not bool(inspected.get("ok"))

        if tool_name == "piton_create_part":
            name = str(arguments.get("name") or "").strip()
            if not name:
                return {"ok": False, "error": "piton_create_part requires a non-empty name"}, True
            tab_id, meta = await resolve_tab(auto_open=bool(arguments.get("auto_open", True)))
            if tab_id is None:
                return meta, True
            create_opts: dict[str, Any] = {}
            if arguments.get("project_id"):
                create_opts["projectId"] = str(arguments["project_id"])
            if arguments.get("project_name"):
                create_opts["projectName"] = str(arguments["project_name"])
            created = await call_bridge(tab_id, "createPart", [name, create_opts])
            if not isinstance(created, dict) or not created.get("ok"):
                err = created if isinstance(created, dict) else {"ok": False, "error": "createPart failed"}
                return {"tabId": tab_id, "opened": bool(meta.get("opened")), **err}, True

            payload = {
                "ok": True,
                "tabId": tab_id,
                "opened": bool(meta.get("opened")),
                "created": created.get("data"),
            }
            images = []
            raw_action = arguments.get("action")
            if raw_action is not None:
                action_obj = _coerce_json_object(raw_action)
                if action_obj is None:
                    return {"ok": False, "tabId": tab_id, "created": created.get("data"), "error": "Invalid action JSON object"}, True
                preview = await call_bridge(tab_id, "preview", [action_obj], timeout_sec=45.0)
                payload["preview"] = preview
                if not isinstance(preview, dict) or not preview.get("ok"):
                    payload["ok"] = False
                    return payload, True
                if arguments.get("include_screenshot", True) is not False:
                    cap = await call_bridge(
                        tab_id,
                        "captureViewport",
                        [{"preset": "iso", "format": "jpeg", "quality": 82}],
                    )
                    if isinstance(cap, dict) and cap.get("ok") and isinstance(cap.get("data"), dict):
                        payload["screenshot"] = _persist_piton_capture(
                            cap["data"], tab_id=tab_id, browser_hub=browser_hub, images_out=images
                        )
            if images:
                payload["_mcp_images"] = images
            return payload, False

        if tool_name == "piton_preview":
            action_obj = _coerce_json_object(arguments.get("action"))
            if action_obj is None:
                return {"ok": False, "error": "piton_preview requires an action object"}, True
            tab_id, meta = await resolve_tab(auto_open=True)
            if tab_id is None:
                return meta, True
            preview_opts: dict[str, Any] = {}
            if "expected_revision_id" in arguments and arguments["expected_revision_id"] is not None:
                preview_opts["expectedRevisionId"] = str(arguments["expected_revision_id"])
            preview = await call_bridge(tab_id, "preview", [action_obj, preview_opts], timeout_sec=45.0)
            if not isinstance(preview, dict):
                return {"ok": False, "tabId": tab_id, "error": "Empty preview response"}, True
            payload = {"tabId": tab_id, **preview}
            images = []
            if preview.get("ok") and arguments.get("include_screenshot", True) is not False:
                preset = str(arguments.get("camera_preset") or "iso")
                cap = await call_bridge(
                    tab_id,
                    "captureViewport",
                    [{"preset": preset, "format": "jpeg", "quality": 82}],
                )
                if isinstance(cap, dict) and cap.get("ok") and isinstance(cap.get("data"), dict):
                    payload["screenshot"] = _persist_piton_capture(
                        cap["data"], tab_id=tab_id, browser_hub=browser_hub, images_out=images
                    )
            if images:
                payload["_mcp_images"] = images
            return payload, not bool(preview.get("ok"))

        if tool_name == "piton_commit":
            proposal_key = str(arguments.get("proposal_key") or "").strip()
            if not proposal_key:
                return {"ok": False, "error": "piton_commit requires proposal_key"}, True
            tab_id, meta = await resolve_tab(auto_open=False)
            if tab_id is None:
                return meta, True
            committed = await call_bridge(tab_id, "commit", [proposal_key])
            if not isinstance(committed, dict):
                return {"ok": False, "tabId": tab_id, "error": "Empty commit response"}, True
            return {"tabId": tab_id, **committed}, not bool(committed.get("ok"))

        if tool_name == "piton_cancel":
            tab_id, meta = await resolve_tab(auto_open=False)
            if tab_id is None:
                return meta, True
            call_args = [str(arguments["proposal_key"])] if arguments.get("proposal_key") else []
            cancelled = await call_bridge(tab_id, "cancel", call_args)
            if not isinstance(cancelled, dict):
                return {"ok": False, "tabId": tab_id, "error": "Empty cancel response"}, True
            return {"tabId": tab_id, **cancelled}, not bool(cancelled.get("ok"))

        if tool_name == "piton_camera":
            preset = str(arguments.get("preset") or "").strip()
            if not preset:
                return {"ok": False, "error": "piton_camera requires preset"}, True
            tab_id, meta = await resolve_tab(auto_open=False)
            if tab_id is None:
                return meta, True
            images = []
            capture = arguments.get("capture", True) is not False
            if capture and preset != "roll":
                cap = await call_bridge(
                    tab_id,
                    "captureViewport",
                    [{"preset": preset, "format": "jpeg", "quality": 82}],
                )
                if not isinstance(cap, dict) or not cap.get("ok"):
                    err = cap if isinstance(cap, dict) else {"ok": False, "error": "captureViewport failed"}
                    return {"tabId": tab_id, **err}, True
                payload = {
                    "ok": True,
                    "tabId": tab_id,
                    "data": {"action": preset},
                    "screenshot": _persist_piton_capture(
                        cap.get("data") or {}, tab_id=tab_id, browser_hub=browser_hub, images_out=images
                    ),
                }
                if images:
                    payload["_mcp_images"] = images
                return payload, False

            cam = await call_bridge(tab_id, "setCamera", [preset])
            if not isinstance(cam, dict):
                return {"ok": False, "tabId": tab_id, "error": "Empty setCamera response"}, True
            payload = {"tabId": tab_id, **cam}
            if capture and cam.get("ok"):
                cap = await call_bridge(tab_id, "captureViewport", [{"format": "jpeg", "quality": 82}])
                if isinstance(cap, dict) and cap.get("ok") and isinstance(cap.get("data"), dict):
                    payload["screenshot"] = _persist_piton_capture(
                        cap["data"], tab_id=tab_id, browser_hub=browser_hub, images_out=images
                    )
            if images:
                payload["_mcp_images"] = images
            return payload, not bool(cam.get("ok"))

        return {"error": f"Unknown Piton tool: {tool_name}"}, True
    except BrowserHubError as exc:
        return {"ok": False, "error": exc.message, "code": exc.code}, True
    except Exception as exc:
        return {"ok": False, "error": str(exc)}, True


async def _execute_tool_call(
    tool_name: str,
    arguments: dict[str, Any],
    jobs: JobManager,
    skills: SkillRegistry,
    rooms: RoomManager | None = None,
    session_id: str = "",
    session_source: str = DEFAULT_SOURCE,
    private: bool = False,
    agy_bin: str = "agy",
) -> tuple[dict[str, Any], bool]:
    try:
        if tool_name == "list_agents":
            return {"agents": jobs.list_agents()}, False

        if tool_name == "list_sessions":
            status = arguments.get("status")
            agent = arguments.get("agent")
            workdir = arguments.get("workdir")
            query = str(arguments.get("query") or "")
            raw_limit = arguments.get("limit")
            try:
                limit = int(raw_limit) if raw_limit is not None else 12
            except (TypeError, ValueError):
                limit = 12
            include_local_agy = bool(arguments.get("include_local_agy", False))
            sessions_list = jobs.list_sessions(
                status=str(status) if status else None,
                agent=str(agent) if agent else None,
                workdir=str(workdir) if workdir else None,
                query=query,
                limit=limit,
            )
            payload: dict[str, Any] = {
                "sessions": sessions_list,
                "active_sessions": jobs.active_sessions_snapshot(),
                "count": len(sessions_list),
            }
            if rooms is not None:
                active_rooms = [
                    r
                    for r in rooms.list_rooms(owner_session_id=session_id, private=private)
                    if r.get("status") != "ended"
                ]
                if active_rooms:
                    payload["active_rooms"] = active_rooms
            if include_local_agy and not private:
                payload["local_agy_conversations"] = await list_local_agy_conversations(
                    agy_bin=agy_bin, limit=min(15, max(5, limit))
                )
            return payload, False

        if tool_name == "manage_skills":
            action = str(arguments.get("action") or "search").strip().lower()
            query = str(arguments.get("query") or "").strip()
            name = str(arguments.get("name") or "").strip()
            if action == "list":
                return skills.list_categories(category_filter=query or None), False
            if action == "search":
                return skills.search(query or name), False
            if action == "load":
                if not name:
                    return {"error": "name is required for action='load'"}, True
                res = skills.load(name)
                return res, not bool(res.get("found"))
            return {"error": f"Unknown manage_skills action '{action}'. Use search, load, or list."}, True

        if tool_name == "dispatch_task":
            raw_agent = arguments.get("agent")
            agent = str(raw_agent).strip() if raw_agent else None
            prompt = str(arguments.get("prompt") or "").strip()
            raw_skills = arguments.get("skills")
            skill_list = [str(s) for s in raw_skills] if isinstance(raw_skills, list) else None
            workdir = arguments.get("workdir")
            conversation_id = arguments.get("conversation_id")
            session_ref = arguments.get("session")
            title = arguments.get("title")
            worktree = bool(arguments.get("worktree", False))
            allow_concurrent = bool(arguments.get("allow_concurrent", False))
            if not prompt:
                return {"error": "prompt is required"}, True
            try:
                rec = await jobs.dispatch_async(
                    agent,
                    prompt,
                    skills=skill_list,
                    workdir=str(workdir) if workdir else None,
                    conversation_id=str(conversation_id) if conversation_id else None,
                    session_ref=str(session_ref) if session_ref else None,
                    title=str(title) if title else None,
                    worktree=worktree,
                    allow_concurrent=allow_concurrent,
                    origin_voice_session=session_id or None,
                )
            except WorkdirConflictError as exc:
                return {
                    "error": str(exc),
                    "conflict": True,
                    "active_sessions_in_workdir": exc.active_sessions,
                    "active_sessions": jobs.active_sessions_snapshot(),
                }, True
            overflow_note = (
                f" ({rec.overflowed_from} was busy, so routed in parallel to {rec.agent})"
                if rec.overflowed_from
                else ""
            )
            branch_note = f" in isolated worktree branch {rec.branch}" if rec.branch else ""
            resumed_note = " (resumed prior session)" if (session_ref or conversation_id) else ""
            resp_payload: dict[str, Any] = {
                "handle": rec.handle,
                "job_id": rec.job_id,
                "agent": rec.agent,
                "title": rec.title,
                "status": "dispatched",
                "resumed": bool(session_ref or conversation_id),
                "active_sessions": jobs.active_sessions_snapshot(),
                "message": (
                    f"Session {rec.handle} sent to {rec.agent}{overflow_note}{branch_note}{resumed_note}. "
                    "Briefly acknowledge to the user without reading the raw UUID aloud, keep chatting naturally, "
                    "and wait for the automatic fleet update."
                ),
            }
            if rec.workdir:
                resp_payload["workdir"] = rec.workdir
            if rec.branch:
                resp_payload["branch"] = rec.branch
            if rec.conversation_id:
                resp_payload["conversation_id"] = rec.conversation_id
            return resp_payload, False

        if tool_name == "check_status":
            job_id = arguments.get("job_id")
            session_ref = arguments.get("session")
            include_raw = bool(arguments.get("include_raw", False))
            res = jobs.check_status(
                str(job_id) if job_id else None,
                session=str(session_ref) if session_ref else None,
                include_raw=include_raw,
            )
            if rooms is not None and not job_id and not session_ref:
                active_rooms = []
                busy_room_agents: list[dict[str, Any]] = []
                for r in rooms.list_rooms(owner_session_id=session_id, private=private, include_recent_turns=3):
                    if r.get("status") == "ended":
                        continue
                    active_rooms.append(r)
                    for p in r.get("participants") or []:
                        if p.get("kind") == "agent" and p.get("busy"):
                            busy_room_agents.append(
                                {
                                    "room_id": r.get("room_id"),
                                    "title": r.get("title"),
                                    "agent": p.get("name"),
                                    "status": "replying_in_room",
                                }
                            )
                if active_rooms:
                    res["active_rooms"] = active_rooms
                if busy_room_agents:
                    res["active_room_agents"] = busy_room_agents
                running_jobs_count = int(res.get("running_count") or 0)
                undelivered_count = len(res.get("undelivered") or [])
                if running_jobs_count == 0 and not busy_room_agents and undelivered_count == 0:
                    res["status_note"] = (
                        "No background jobs or room agents are currently running. "
                        "Entries in 'recent' are already-delivered past completions; do NOT re-announce them as new."
                    )
                elif busy_room_agents:
                    busy_names = ", ".join(item["agent"] for item in busy_room_agents)
                    res["status_note"] = (
                        f"Room agent(s) currently composing a reply: {busy_names}. "
                        "Do not confuse older completed entries in 'recent' with this active room turn."
                    )
            return res, False

        if tool_name == "cancel_task":
            job_id = str(arguments.get("job_id") or "").strip() or None
            session_ref = str(arguments.get("session") or "").strip() or None
            agent = str(arguments.get("agent") or "").strip() or None
            cancel_all = bool(arguments.get("all", False))
            if not any((job_id, session_ref, agent, cancel_all)):
                return {
                    "cancelled": False,
                    "error": "Provide session (e.g. 'S2'), job_id, agent, or all=true.",
                    "still_running": jobs.active_sessions_snapshot(),
                }, True
            return jobs.cancel(
                job_id,
                session=session_ref,
                agent=agent,
                cancel_all=cancel_all,
            ), False

        if tool_name == "room_manage":
            if rooms is None:
                return {"error": "Room manager is unavailable"}, True
            action = str(arguments.get("action") or "status").strip().lower()
            room_id = arguments.get("room_id")
            rid = str(room_id).strip() if room_id is not None and str(room_id).strip() else None
            raw_agents = arguments.get("agents")
            agent_list = (
                [str(a).strip() for a in raw_agents if str(a).strip()]
                if isinstance(raw_agents, list)
                else ([str(raw_agents).strip()] if isinstance(raw_agents, str) and raw_agents.strip() else [])
            )
            if action == "create":
                raw_hops = arguments.get("max_auto_hops")
                max_hops = int(raw_hops) if raw_hops is not None else None
                return (
                    rooms.create_room(
                        owner_session_id=session_id or "mcp",
                        owner_source=session_source,
                        private=private,
                        agents=agent_list,
                        title=str(arguments.get("title") or ""),
                        max_auto_hops=max_hops,
                    ),
                    False,
                )
            if action == "join":
                if not agent_list:
                    return {"error": "agents list is required for action='join'"}, True
                return (
                    rooms.join_agents(
                        rid,
                        agent_list,
                        owner_session_id=session_id,
                        private=private,
                    ),
                    False,
                )
            if action == "leave":
                if not agent_list:
                    return {"error": "agents list is required for action='leave'"}, True
                return (
                    rooms.leave_agents(
                        rid,
                        agent_list,
                        owner_session_id=session_id,
                        private=private,
                    ),
                    False,
                )
            if action == "mute":
                return (
                    rooms.set_muted(rid, True, owner_session_id=session_id, private=private),
                    False,
                )
            if action == "unmute":
                return (
                    rooms.set_muted(rid, False, owner_session_id=session_id, private=private),
                    False,
                )
            if action == "interrupt":
                return (
                    rooms.interrupt_room(rid, owner_session_id=session_id, private=private),
                    False,
                )
            if action == "end":
                return (
                    rooms.end_room(rid, owner_session_id=session_id, private=private),
                    False,
                )
            if action == "sync":
                after_seq = int(arguments.get("after_seq") or 0)
                return (
                    rooms.get_turns_since(
                        rid,
                        after_seq=after_seq,
                        owner_session_id=session_id,
                        private=private,
                    ),
                    False,
                )
            if action == "list":
                return (
                    {"rooms": rooms.list_rooms(owner_session_id=session_id, private=private)},
                    False,
                )
            if action == "status":
                room = rooms.get_room(rid, owner_session_id=session_id, private=private)
                return room.to_status_dict(include_recent_turns=8), False
            return {"error": f"Unknown room_manage action '{action}'."}, True

        if tool_name == "room_send":
            if rooms is None:
                return {"error": "Room manager is unavailable"}, True
            message = str(arguments.get("message") or "").strip()
            if not message:
                return {"error": "message is required"}, True
            room_id = arguments.get("room_id")
            rid = str(room_id).strip() if room_id is not None and str(room_id).strip() else None
            raw_addr = arguments.get("addressee")
            addressee: str | list[str] | None = None
            if isinstance(raw_addr, list):
                addressee = [str(x).strip() for x in raw_addr if str(x).strip()]
            elif isinstance(raw_addr, str) and raw_addr.strip():
                if "," in raw_addr:
                    addressee = [x.strip() for x in raw_addr.split(",") if x.strip()]
                else:
                    addressee = raw_addr.strip()
            request_reply = arguments.get("request_reply")
            req_reply_bool = True if request_reply is None else bool(request_reply)
            raw_reply_to = arguments.get("reply_to")
            reply_to = int(raw_reply_to) if raw_reply_to is not None else None
            speaker = str(arguments.get("speaker") or "user").strip() or "user"
            return (
                rooms.post_turn(
                    rid,
                    speaker=speaker,
                    text=message,
                    addressee=addressee,
                    reply_to=reply_to,
                    request_reply=req_reply_bool,
                    owner_session_id=session_id,
                    private=private,
                ),
                False,
            )

        return {"error": f"Unknown tool: {tool_name}"}, True
    except Exception as exc:
        logger.warning("Tool call failed (%s)", type(exc).__name__)
        return {"error": str(exc)}, True
