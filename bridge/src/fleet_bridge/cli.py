from __future__ import annotations

import argparse
import asyncio
import datetime
import json
import logging
import sys
from pathlib import Path
from typing import Sequence

import uvicorn

from .chatgpt_archive import ChatGptArchive, parse_chatgpt_export
from .config import BridgeConfig, resolve_default_data_dir
from .device_registry import DeviceRegistry
from .identity import load_or_create_bridge_identity
from .oauth import (
    DEFAULT_APPROVAL_TTL_SEC,
    DEFAULT_OAUTH_SCOPES,
    OAuthStore,
    parse_scope_list,
    resolve_oauth_public_url,
)
from .pairing import (
    create_pairing_session,
    resolve_bridge_name,
    resolve_bridge_url,
)
from .protocol import DEFAULT_PAIRING_TTL_SECONDS, ProtocolError
from .runtime_config import RuntimeConfigStore
from .updater import BridgeUpdater, UpdateValidationError


def _resolve_data_dir(config: BridgeConfig) -> Path:
    return config.data_dir or resolve_default_data_dir()


def _cmd_serve(config: BridgeConfig) -> int:
    from .server import create_app

    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s %(levelname)s [%(name)s] %(message)s",
    )
    app = create_app(config)
    uvicorn.run(
        app,
        host=config.host,
        port=config.port,
        log_level="info",
        timeout_graceful_shutdown=3,
        ws_max_size=32 * 1024 * 1024,
    )
    return 0


def _cmd_pair(config: BridgeConfig, args: argparse.Namespace) -> int:
    data_dir = _resolve_data_dir(config)
    identity = load_or_create_bridge_identity(data_dir)
    registry = DeviceRegistry(data_dir)
    try:
        bridge_name = resolve_bridge_name(config, override_name=args.name)
        bridge_url = resolve_bridge_url(config, override_url=args.url)
        session = create_pairing_session(
            identity=identity,
            registry=registry,
            bridge_name=bridge_name,
            bridge_url=bridge_url,
            ttl_seconds=args.ttl,
            invert_qr=args.invert,
        )
    except (ProtocolError, ValueError) as exc:
        print(f"Error: {exc}", file=sys.stderr)
        return 1
    finally:
        registry.close()

    if args.json:
        print(
            json.dumps(
                {
                    "bridge_id": identity.bridge_id,
                    "bridge_name": bridge_name,
                    "url": bridge_url,
                    "pubkey": identity.pubkey_b64url,
                    "exp": session.payload.exp,
                    "uri": session.uri,
                },
                indent=2,
            )
        )
        return 0

    exp_iso = datetime.datetime.fromtimestamp(
        session.payload.exp, tz=datetime.timezone.utc
    ).strftime("%Y-%m-%d %H:%M:%S UTC")

    print(f"Pax Bridge Pairing — {bridge_name} ({identity.bridge_id})")
    print(f"URL:     {bridge_url}")
    print(f"Expires: {exp_iso} ({args.ttl}s)")
    if not args.no_qr:
        print()
        print(session.qr_text)
    print()
    print("Fallback pairing URI (paste into Pax app if QR scan is unavailable):")
    print(session.uri)
    return 0


def _format_epoch(ts: int | None) -> str:
    if ts is None:
        return "-"
    return datetime.datetime.fromtimestamp(ts, tz=datetime.timezone.utc).strftime(
        "%Y-%m-%d %H:%M:%SZ"
    )


def _cmd_devices_list(config: BridgeConfig, args: argparse.Namespace) -> int:
    registry = DeviceRegistry(_resolve_data_dir(config))
    try:
        devices = registry.list_devices(include_revoked=not args.active_only)
    finally:
        registry.close()

    if args.json:
        print(json.dumps({"devices": [d.to_dict() for d in devices]}, indent=2))
        return 0

    if not devices:
        print("No paired devices found.")
        return 0

    header = f"{'DEVICE ID':<22} {'NAME':<24} {'TYPE':<12} {'STATUS':<9} {'PAIRED AT':<20} {'LAST SEEN':<20}"
    print(header)
    print("-" * len(header))
    for d in devices:
        status = "revoked" if d.is_revoked else "active"
        print(
            f"{d.device_id:<22} {d.name[:24]:<24} {d.client_type[:12]:<12} "
            f"{status:<9} {_format_epoch(d.paired_at):<20} {_format_epoch(d.last_seen_at):<20}"
        )
    return 0


def _cmd_devices_rename(config: BridgeConfig, args: argparse.Namespace) -> int:
    registry = DeviceRegistry(_resolve_data_dir(config))
    try:
        updated = registry.rename_device(args.device_id, args.name)
    except ProtocolError as exc:
        print(f"Error: {exc}", file=sys.stderr)
        return 1
    finally:
        registry.close()

    if updated is None:
        print(f"Error: device '{args.device_id}' not found.", file=sys.stderr)
        return 1

    print(f"Renamed device {updated.device_id} -> {updated.name}")
    return 0


def _cmd_devices_revoke(config: BridgeConfig, args: argparse.Namespace) -> int:
    registry = DeviceRegistry(_resolve_data_dir(config))
    try:
        revoked = registry.revoke_device(args.device_id)
    finally:
        registry.close()

    if revoked is None:
        print(f"Error: device '{args.device_id}' not found.", file=sys.stderr)
        return 1

    print(f"Revoked device {revoked.device_id} ({revoked.name})")
    return 0


def _cmd_update(config: BridgeConfig, args: argparse.Namespace) -> int:
    data_dir = _resolve_data_dir(config)
    config_store = RuntimeConfigStore(config, data_dir)
    effective_channel = args.channel or config_store.effective_config.update_channel
    updater = BridgeUpdater(
        get_channel=lambda: effective_channel,
        termux_mode=config.termux_mode,
    )

    try:
        if args.check:
            result = asyncio.run(updater.check_updates(refresh=True, channel=args.channel))
            if args.json:
                print(json.dumps(result, indent=2))
                return 0
            sha = result.get("current_sha") or "unknown"
            print(
                f"Pax Bridge v{result.get('current_version')} ({sha}) "
                f"[channel={result.get('update_channel')}, branch={result.get('git_branch') or '-'}, "
                f"install={result.get('install_mode')}, supervisor={result.get('supervisor')}]"
            )
            if result.get("update_available"):
                print(
                    f"Update available: v{result.get('latest_version')} "
                    f"({result.get('latest_sha')}) · {result.get('commits_behind')} commit(s) behind "
                    f"{result.get('target_ref')}"
                )
            else:
                print(result.get("summary") or "Up to date.")
            if result.get("recent_commits"):
                print("Recent commits:")
                for commit in result["recent_commits"]:
                    print(f"  - {commit}")
            if result.get("blocking_reasons"):
                print(f"Pre-flight blockers: {', '.join(result['blocking_reasons'])}")
            if result.get("fetch_warning"):
                print(f"Warning: {result['fetch_warning']}", file=sys.stderr)
            return 0

        result = asyncio.run(
            updater.apply_update(
                target=args.target,
                force=args.force,
                reload_extensions=not args.no_reload_extensions,
                confirmed=True,
                channel=args.channel,
                schedule_restart=False,
            )
        )
    except UpdateValidationError as exc:
        print(f"Error: {exc}", file=sys.stderr)
        return 2

    if args.json:
        print(json.dumps(result, indent=2))
        return 0 if result.get("status") in ("updated", "up_to_date") else 1

    status = result.get("status")
    if status == "up_to_date":
        print(
            f"Already up to date: v{result.get('to_version')} ({result.get('to_sha')}) "
            f"on {result.get('target_ref')}."
        )
        return 0
    if status == "updated":
        print(
            f"Updated Pax Bridge: v{result.get('from_version')} ({result.get('from_sha')}) -> "
            f"v{result.get('to_version')} ({result.get('to_sha')})."
        )
        if result.get("deps_synced"):
            print(f"Dependencies synced: {', '.join(result['deps_synced'])}")
        print("Restart your bridge service (e.g. 'systemctl --user restart pax-fleet-bridge.service') to apply.")
        return 0

    print(f"Update failed ({status}): {result.get('error') or 'unknown error'}", file=sys.stderr)
    return 1


def _cmd_import_chatgpt(config: BridgeConfig, args: argparse.Namespace) -> int:
    try:
        conversations = parse_chatgpt_export(
            args.path,
            include_thoughts=bool(args.include_thoughts),
        )
    except (FileNotFoundError, ValueError, json.JSONDecodeError) as exc:
        print(f"Import failed: {exc}", file=sys.stderr)
        return 1

    total_messages = sum(len(c["turns"]) for c in conversations)
    if args.dry_run:
        payload = {
            "dry_run": True,
            "path": str(Path(args.path).expanduser()),
            "conversations_parsed": len(conversations),
            "messages_parsed": total_messages,
        }
        if args.json:
            print(json.dumps(payload, indent=2))
        else:
            print(
                f"Dry run: parsed {len(conversations)} ChatGPT conversations "
                f"({total_messages} messages) from {args.path}."
            )
        return 0

    data_dir = _resolve_data_dir(config)
    archive = ChatGptArchive(data_dir)
    try:
        result = archive.upsert_conversations(
            conversations,
            default_origin="export",
            force=bool(args.force),
        )
        status = archive.status()
    finally:
        archive.close()

    payload = {
        "dry_run": False,
        "path": str(Path(args.path).expanduser()),
        **result,
        "status": status,
    }
    if args.json:
        print(json.dumps(payload, indent=2))
    else:
        print(
            f"Imported ChatGPT archive into {data_dir / 'chatgpt_archive.sqlite3'}: "
            f"{result['imported']} new, {result['updated']} updated, {result['skipped']} unchanged "
            f"({status['conversation_count']} total conversations, {status['message_count']} messages)."
        )
    return 0


def _open_oauth_store(config: BridgeConfig) -> OAuthStore:
    import hashlib

    data_dir = _resolve_data_dir(config)
    identity = load_or_create_bridge_identity(data_dir)
    return OAuthStore(
        data_dir,
        signing_secret=hashlib.sha256(b"pax-oauth-csrf-v1:" + identity.seed).digest(),
        access_ttl_sec=config.oauth_access_ttl_sec,
        refresh_ttl_sec=config.oauth_refresh_ttl_sec,
    )


def _cmd_oauth_connect(config: BridgeConfig, args: argparse.Namespace) -> int:
    scopes = parse_scope_list(args.scopes, default=DEFAULT_OAUTH_SCOPES)
    store = _open_oauth_store(config)
    try:
        minted = store.mint_approval_code(
            scopes=scopes,
            label=args.label,
            ttl_sec=args.ttl,
        )
    finally:
        store.close()

    try:
        public_url = resolve_oauth_public_url(config)
    except ValueError:
        public_url = ""
    mcp_url = f"{public_url}/mcp" if public_url else "(set FLEET_OAUTH_PUBLIC_URL=https://...)"
    payload = {
        **minted,
        "mcp_url": mcp_url,
        "oauth_enabled": config.oauth_enabled,
    }
    if args.json:
        print(json.dumps(payload, indent=2))
        return 0

    print("\nPax Bridge OAuth 2.1 Approval Code (single-use):")
    print(f"  Approval Code : {minted['approval_code']}")
    print(f"  Allowed Scopes: {', '.join(minted['scopes'])}")
    print(f"  Expires In    : {minted['ttl_sec']}s")
    print(f"  MCP Endpoint  : {mcp_url}")
    if not config.oauth_enabled:
        print("  Note          : Set FLEET_OAUTH_ENABLED=1 and FLEET_OAUTH_PUBLIC_URL=https://... and restart the bridge.")
    print("\nEnter this approval code on the bridge consent page when ChatGPT connects.\n")
    return 0


def _cmd_oauth_list(config: BridgeConfig, args: argparse.Namespace) -> int:
    store = _open_oauth_store(config)
    try:
        tokens = store.list_tokens(active_only=bool(args.active_only))
    finally:
        store.close()

    if args.json:
        print(json.dumps({"tokens": tokens}, indent=2))
        return 0

    if not tokens:
        print("No OAuth connector tokens issued.")
        return 0

    print(f"{'TOKEN ID':<22} {'STATUS':<9} {'SCOPES':<24} {'CLIENT'}")
    print("-" * 80)
    for tok in tokens:
        scopes_str = ",".join(tok["scopes"])
        print(f"{tok['token_id']:<22} {tok['status']:<9} {scopes_str:<24} {tok['client_name']}")
    return 0


def _cmd_oauth_revoke(config: BridgeConfig, args: argparse.Namespace) -> int:
    store = _open_oauth_store(config)
    try:
        count = store.revoke(args.identifier)
    finally:
        store.close()

    if count == 0:
        print(f"No active OAuth token matched '{args.identifier}'.", file=sys.stderr)
        return 1
    print(f"Revoked {count} OAuth token(s) matching '{args.identifier}'.")
    return 0


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="pax-bridge",
        description="Pax Fleet MCP Bridge server and secure QR device pairing CLI.",
    )
    subparsers = parser.add_subparsers(dest="command")

    subparsers.add_parser("serve", help="Run the Pax Fleet MCP Bridge HTTP/SSE server (default).")

    pair_parser = subparsers.add_parser(
        "pair",
        help="Mint a single-use pairing token and render a terminal QR code + fallback URI.",
    )
    pair_parser.add_argument(
        "--url",
        default=None,
        help="Bridge base URL to embed in the QR code (defaults to FLEET_PUBLIC_URL or http://<host>:<port>).",
    )
    pair_parser.add_argument(
        "--name",
        default=None,
        help="Human-readable bridge display name (defaults to FLEET_BRIDGE_NAME or hostname).",
    )
    pair_parser.add_argument(
        "--ttl",
        type=int,
        default=DEFAULT_PAIRING_TTL_SECONDS,
        help=f"Pairing token TTL in seconds (default: {DEFAULT_PAIRING_TTL_SECONDS}).",
    )
    pair_parser.add_argument(
        "--invert",
        action="store_true",
        help="Invert QR foreground/background colors (use on light-background terminals).",
    )
    pair_parser.add_argument(
        "--no-qr",
        action="store_true",
        help="Omit the terminal QR code and print only metadata and the fallback URI.",
    )
    pair_parser.add_argument(
        "--json",
        action="store_true",
        help="Output pairing payload metadata and URI as JSON.",
    )

    devices_parser = subparsers.add_parser(
        "devices",
        help="Manage paired client devices (list, rename, revoke).",
    )
    devices_sub = devices_parser.add_subparsers(dest="devices_command", required=True)

    list_parser = devices_sub.add_parser("list", help="List paired devices.")
    list_parser.add_argument(
        "--active-only",
        action="store_true",
        help="Exclude revoked devices from output.",
    )
    list_parser.add_argument(
        "--json",
        action="store_true",
        help="Output device list as JSON.",
    )

    rename_parser = devices_sub.add_parser("rename", help="Rename a paired device.")
    rename_parser.add_argument("device_id", help="Paired device ID.")
    rename_parser.add_argument("name", help="New display name (1-64 chars).")

    revoke_parser = devices_sub.add_parser("revoke", help="Revoke a paired device immediately.")
    revoke_parser.add_argument("device_id", help="Paired device ID to revoke.")

    update_parser = subparsers.add_parser(
        "update",
        help="Check for or apply Pax Bridge updates safely with smoke test and rollback protection.",
    )
    update_parser.add_argument(
        "--check",
        action="store_true",
        help="Check for available updates without modifying the working tree.",
    )
    update_parser.add_argument(
        "--channel",
        choices=("main", "stable"),
        default=None,
        help="Override configured update channel ('main' or 'stable').",
    )
    update_parser.add_argument(
        "--target",
        default=None,
        help="Explicit target ref ('main', 'origin/main', or a release tag like 'v0.4.1').",
    )
    update_parser.add_argument(
        "--force",
        action="store_true",
        help="Proceed even if active jobs/rooms are present (never bypasses a dirty working tree).",
    )
    update_parser.add_argument(
        "--no-reload-extensions",
        action="store_true",
        help="Skip browser extension hot-reload signal.",
    )
    update_parser.add_argument(
        "--json",
        action="store_true",
        help="Output update check/apply result as JSON.",
    )

    import_chatgpt_parser = subparsers.add_parser(
        "import-chatgpt",
        help="Import an official OpenAI ChatGPT data export (.zip or conversations.json) into the local bridge archive.",
    )
    import_chatgpt_parser.add_argument(
        "path",
        help="Path to ChatGPT export .zip or conversations.json file.",
    )
    import_chatgpt_parser.add_argument(
        "--dry-run",
        action="store_true",
        help="Parse and count conversations without writing to the archive database.",
    )
    import_chatgpt_parser.add_argument(
        "--include-thoughts",
        action="store_true",
        help="Include reasoning/thought blocks when present in the export.",
    )
    import_chatgpt_parser.add_argument(
        "--force",
        action="store_true",
        help="Re-index existing conversations even when timestamps and turn counts are unchanged.",
    )
    import_chatgpt_parser.add_argument(
        "--json",
        action="store_true",
        help="Output import summary as JSON.",
    )

    oauth_parser = subparsers.add_parser(
        "oauth",
        help="Manage self-hosted OAuth 2.1 MCP connectors (connect, list, revoke).",
    )
    oauth_sub = oauth_parser.add_subparsers(dest="oauth_command", required=True)

    oauth_connect = oauth_sub.add_parser(
        "connect",
        help="Mint a single-use approval code for authorizing ChatGPT or another remote MCP client.",
    )
    oauth_connect.add_argument(
        "--scopes",
        default="pax:read,pax:write",
        help="Comma- or space-separated scopes to authorize (pax:read, pax:write, pax:agents).",
    )
    oauth_connect.add_argument(
        "--label",
        default="chatgpt",
        help="Optional label for this connection approval (default: chatgpt).",
    )
    oauth_connect.add_argument(
        "--ttl",
        type=int,
        default=DEFAULT_APPROVAL_TTL_SEC,
        help=f"Approval code TTL in seconds (default: {DEFAULT_APPROVAL_TTL_SEC}).",
    )
    oauth_connect.add_argument(
        "--json",
        action="store_true",
        help="Output approval code metadata as JSON.",
    )

    oauth_list = oauth_sub.add_parser("list", help="List OAuth connector tokens.")
    oauth_list.add_argument("--active-only", action="store_true", help="Show only active tokens.")
    oauth_list.add_argument("--json", action="store_true", help="Output token list as JSON.")

    oauth_revoke = oauth_sub.add_parser("revoke", help="Revoke an OAuth token or client immediately.")
    oauth_revoke.add_argument("identifier", help="token_id, client_id, or raw token to revoke.")

    return parser


def main(argv: Sequence[str] | None = None) -> None:
    parser = build_parser()
    args = parser.parse_args(argv)
    config = BridgeConfig.from_env()

    if args.command in (None, "serve"):
        code = _cmd_serve(config)
    elif args.command == "pair":
        code = _cmd_pair(config, args)
    elif args.command == "devices":
        if args.devices_command == "list":
            code = _cmd_devices_list(config, args)
        elif args.devices_command == "rename":
            code = _cmd_devices_rename(config, args)
        elif args.devices_command == "revoke":
            code = _cmd_devices_revoke(config, args)
        else:
            parser.error(f"Unknown devices subcommand: {args.devices_command}")
            code = 2
    elif args.command == "update":
        code = _cmd_update(config, args)
    elif args.command == "import-chatgpt":
        code = _cmd_import_chatgpt(config, args)
    elif args.command == "oauth":
        if args.oauth_command == "connect":
            code = _cmd_oauth_connect(config, args)
        elif args.oauth_command == "list":
            code = _cmd_oauth_list(config, args)
        elif args.oauth_command == "revoke":
            code = _cmd_oauth_revoke(config, args)
        else:
            parser.error(f"Unknown oauth subcommand: {args.oauth_command}")
            code = 2
    else:
        parser.error(f"Unknown command: {args.command}")
        code = 2

    if code != 0:
        raise SystemExit(code)


if __name__ == "__main__":
    main()
