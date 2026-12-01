#!/usr/bin/env python3
"""Local Spotify playback controller for Pax running in Termux on Android.

Supports two backends:
- intent: Android Intents via Termux `am` (`am start`, `am broadcast`),
  `termux-volume`, and optional local `adb shell input keyevent`.
- web: Spotify Web API via `spotipy` (when installed and SPOTIPY_* env vars are set).
"""

from __future__ import annotations

import argparse
import json
import os
import shutil
import subprocess
import sys
import urllib.parse
from typing import Any

SPOTIFY_PACKAGE = "com.spotify.music"

WIDGET_ACTIONS = {
    "toggle": "com.spotify.mobile.android.ui.widget.PLAY",
    "play": "com.spotify.mobile.android.ui.widget.PLAY",
    "pause": "com.spotify.mobile.android.ui.widget.PLAY",
    "next": "com.spotify.mobile.android.ui.widget.NEXT",
    "previous": "com.spotify.mobile.android.ui.widget.PREVIOUS",
}

MEDIA_KEYCODES = {
    "toggle": "85",   # KEYCODE_MEDIA_PLAY_PAUSE
    "play": "126",    # KEYCODE_MEDIA_PLAY
    "pause": "127",   # KEYCODE_MEDIA_PAUSE
    "next": "87",     # KEYCODE_MEDIA_NEXT
    "previous": "88", # KEYCODE_MEDIA_PREVIOUS
}


def _spotipy_configured() -> bool:
    return bool(
        os.environ.get("SPOTIPY_CLIENT_ID")
        and os.environ.get("SPOTIPY_CLIENT_SECRET")
        and os.environ.get("SPOTIPY_REDIRECT_URI")
    )


def _load_spotipy_client() -> Any | None:
    if not _spotipy_configured():
        return None
    try:
        import spotipy  # type: ignore[import-not-found]
        from spotipy.oauth2 import SpotifyOAuth  # type: ignore[import-not-found]
    except ImportError:
        return None

    scope = "user-read-playback-state user-modify-playback-state"
    auth = SpotifyOAuth(scope=scope, open_browser=False)
    return spotipy.Spotify(auth_manager=auth)


def _run_cmd(cmd: list[str], dry_run: bool = False) -> dict[str, Any]:
    if dry_run:
        return {"ok": True, "dry_run": True, "command": cmd}
    exe = shutil.which(cmd[0])
    if exe is None:
        return {
            "ok": False,
            "error": f"Command not found: {cmd[0]}",
            "command": cmd,
        }
    proc = subprocess.run(cmd, capture_output=True, text=True, check=False)
    return {
        "ok": proc.returncode == 0,
        "returncode": proc.returncode,
        "command": cmd,
        "stdout": proc.stdout.strip(),
        "stderr": proc.stderr.strip(),
    }


def _intent_play_query(query: str, dry_run: bool = False) -> dict[str, Any]:
    cmd = [
        "am",
        "start",
        "-a",
        "android.media.action.MEDIA_PLAY_FROM_SEARCH",
        "-p",
        SPOTIFY_PACKAGE,
        "--es",
        "query",
        query,
        "--es",
        "android.intent.extra.focus",
        "vnd.android.cursor.item/audio",
    ]
    res = _run_cmd(cmd, dry_run=dry_run)
    if res["ok"] or dry_run:
        return {"backend": "intent", "action": "play-query", "query": query, **res}

    # Fallback: open Spotify search URI directly
    encoded = urllib.parse.quote(query)
    fallback_cmd = [
        "am",
        "start",
        "-a",
        "android.intent.action.VIEW",
        "-d",
        f"spotify:search:{encoded}",
    ]
    fb = _run_cmd(fallback_cmd, dry_run=dry_run)
    return {
        "backend": "intent",
        "action": "play-query",
        "query": query,
        "fallback": True,
        "primary_error": res.get("stderr") or res.get("error"),
        **fb,
    }


def _intent_open_uri(uri: str, dry_run: bool = False) -> dict[str, Any]:
    cmd = ["am", "start", "-a", "android.intent.action.VIEW", "-d", uri]
    res = _run_cmd(cmd, dry_run=dry_run)
    return {"backend": "intent", "action": "open-uri", "uri": uri, **res}


def _intent_transport(action: str, use_adb: bool = False, dry_run: bool = False) -> dict[str, Any]:
    if use_adb:
        keycode = MEDIA_KEYCODES[action]
        cmd = ["adb", "shell", "input", "keyevent", keycode]
        res = _run_cmd(cmd, dry_run=dry_run)
        return {"backend": "adb-keyevent", "action": action, **res}

    broadcast_action = WIDGET_ACTIONS[action]
    cmd = ["am", "broadcast", "-a", broadcast_action, "-p", SPOTIFY_PACKAGE]
    res = _run_cmd(cmd, dry_run=dry_run)
    return {
        "backend": "intent",
        "action": action,
        "note": (
            "On Android 14-15, implicit widget broadcasts may be ignored if Spotify is "
            "stopped; use --adb with wireless ADB or configure spotipy for reliable control."
        ),
        **res,
    }


def _query_termux_volumes() -> dict[str, dict[str, int]] | None:
    """Query current Android audio streams via `termux-volume` (returns JSON array)."""
    res = _run_cmd(["termux-volume"], dry_run=False)
    if not res.get("ok"):
        return None
    raw = res.get("stdout") or ""
    try:
        parsed = json.loads(raw)
    except json.JSONDecodeError:
        return None
    if not isinstance(parsed, list):
        return None
    streams: dict[str, dict[str, int]] = {}
    for entry in parsed:
        if not isinstance(entry, dict):
            continue
        name = entry.get("stream")
        vol = entry.get("volume")
        max_vol = entry.get("max_volume")
        if isinstance(name, str) and isinstance(vol, int) and isinstance(max_vol, int):
            streams[name] = {"volume": vol, "max_volume": max_vol}
    return streams or None


def _intent_volume(
    level: int | None = None,
    *,
    percent: int | None = None,
    step: int | None = None,
    dry_run: bool = False,
) -> dict[str, Any]:
    if level is None and percent is None and step is None:
        return {
            "ok": False,
            "backend": "termux-api",
            "action": "volume",
            "error": "Provide a target level, --percent (0-100), or --step (e.g. -1).",
        }

    if dry_run:
        target_desc = (
            f"{max(0, min(100, percent))}%"
            if percent is not None
            else (f"step:{step:+d}" if step is not None else str(level))
        )
        cmd = ["termux-volume", "music", str(level if level is not None else target_desc)]
        res = _run_cmd(cmd, dry_run=True)
        return {
            "backend": "termux-api",
            "action": "volume",
            "stream": "music",
            "level": level,
            "percent": percent,
            "step": step,
            **res,
        }

    before_streams = _query_termux_volumes()
    before_music = (before_streams or {}).get("music")
    before_call = (before_streams or {}).get("call")

    if percent is not None:
        clamped_pct = max(0, min(100, int(percent)))
        max_vol = before_music["max_volume"] if before_music else 15
        target_level = max(0, min(max_vol, round(max_vol * clamped_pct / 100.0)))
    elif step is not None:
        if before_music is None:
            return {
                "ok": False,
                "backend": "termux-api",
                "action": "volume",
                "stream": "music",
                "step": step,
                "error": "Could not read current STREAM_MUSIC volume via termux-volume to apply relative step.",
            }
        max_vol = before_music["max_volume"]
        target_level = max(0, min(max_vol, before_music["volume"] + int(step)))
    else:
        assert level is not None
        if before_music is not None:
            target_level = max(0, min(before_music["max_volume"], int(level)))
        else:
            target_level = max(0, int(level))

    cmd = ["termux-volume", "music", str(target_level)]
    res = _run_cmd(cmd, dry_run=False)
    payload: dict[str, Any] = {
        "backend": "termux-api",
        "action": "volume",
        "stream": "music",
        "target_level": target_level,
        **res,
    }
    if before_music is not None:
        payload["before_volume"] = before_music["volume"]
        payload["max_volume"] = before_music["max_volume"]
    if before_call is not None:
        payload["call_volume_before"] = before_call["volume"]

    if not res.get("ok"):
        return payload

    after_streams = _query_termux_volumes()
    after_music = (after_streams or {}).get("music")
    after_call = (after_streams or {}).get("call")
    if after_call is not None:
        payload["call_volume_after"] = after_call["volume"]
        if before_call is not None:
            payload["call_volume_unchanged"] = before_call["volume"] == after_call["volume"]

    if after_music is not None:
        after_vol = after_music["volume"]
        max_vol = after_music["max_volume"]
        payload["after_volume"] = after_vol
        payload["max_volume"] = max_vol
        payload["after_percent"] = round((after_vol / max_vol) * 100) if max_vol > 0 else 0
        if after_vol == target_level:
            payload["verified"] = True
        else:
            payload["verified"] = False
            payload["ok"] = False
            before_vol = before_music["volume"] if before_music is not None else None
            moved = before_vol is not None and after_vol != before_vol
            payload["partial"] = moved
            if not moved:
                payload["error"] = (
                    f"Android kept media volume (STREAM_MUSIC) stuck at {after_vol}/{max_vol} "
                    f"after requesting {target_level}/{max_vol}. During an active voice call "
                    f"(MODE_IN_COMMUNICATION / Bluetooth SCO) or Bluetooth Absolute Volume, "
                    f"Android may ignore background STREAM_MUSIC changes; use Pax's on-device "
                    f"set_media_volume tool or adjust volume on the headset."
                )
            else:
                payload["error"] = (
                    f"Android moved media volume (STREAM_MUSIC) from {before_vol}/{max_vol} "
                    f"to {after_vol}/{max_vol} instead of target {target_level}/{max_vol}."
                )

    return payload


def _web_action(args: argparse.Namespace) -> dict[str, Any]:
    if args.dry_run:
        return {"ok": True, "dry_run": True, "backend": "web", "action": args.command}

    sp = _load_spotipy_client()
    if sp is None:
        return {
            "ok": False,
            "backend": "web",
            "error": (
                "spotipy is not installed or SPOTIPY_CLIENT_ID / SPOTIPY_CLIENT_SECRET / "
                "SPOTIPY_REDIRECT_URI are not set."
            ),
        }

    cmd = args.command
    if cmd == "status":
        pb = sp.current_playback()
        if not pb or not pb.get("item"):
            return {"ok": True, "backend": "web", "playing": False, "item": None}
        item = pb["item"]
        artists = ", ".join(a.get("name", "") for a in item.get("artists", []))
        return {
            "ok": True,
            "backend": "web",
            "playing": bool(pb.get("is_playing")),
            "track": item.get("name"),
            "artists": artists,
            "device": (pb.get("device") or {}).get("name"),
        }
    if cmd == "play":
        sp.start_playback()
    elif cmd == "pause":
        sp.pause_playback()
    elif cmd == "toggle":
        pb = sp.current_playback()
        if pb and pb.get("is_playing"):
            sp.pause_playback()
        else:
            sp.start_playback()
    elif cmd == "next":
        sp.next_track()
    elif cmd == "previous":
        sp.previous_track()
    elif cmd == "volume":
        if args.percent is not None:
            target_pct = max(0, min(100, int(args.percent)))
        elif args.level is not None:
            target_pct = max(0, min(100, int(args.level)))
        elif args.step is not None:
            pb = sp.current_playback()
            current_pct = ((pb or {}).get("device") or {}).get("volume_percent")
            if current_pct is None:
                return {"ok": False, "backend": "web", "error": "Unable to read current Spotify device volume for --step."}
            target_pct = max(0, min(100, int(current_pct) + int(args.step)))
        else:
            return {"ok": False, "backend": "web", "error": "Provide a level, --percent, or --step."}
        sp.volume(target_pct)
    elif cmd == "open-uri":
        uri = args.uri
        if ":track:" in uri or ":episode:" in uri:
            sp.start_playback(uris=[uri])
        else:
            sp.start_playback(context_uri=uri)
    elif cmd == "play-query":
        results = sp.search(q=args.query, type="track", limit=1)
        items = (results.get("tracks") or {}).get("items") or []
        if not items:
            return {"ok": False, "backend": "web", "error": f"No track found for '{args.query}'"}
        track = items[0]
        sp.start_playback(uris=[track["uri"]])
        return {
            "ok": True,
            "backend": "web",
            "action": "play-query",
            "track": track.get("name"),
            "artists": ", ".join(a.get("name", "") for a in track.get("artists", [])),
        }
    return {"ok": True, "backend": "web", "action": cmd}


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="Control Spotify on Android from Termux.")
    parser.add_argument(
        "--backend",
        choices=("auto", "intent", "web"),
        default="auto",
        help="Control backend (default: auto).",
    )
    parser.add_argument(
        "--adb",
        action="store_true",
        help="Use `adb shell input keyevent` for transport controls in intent mode.",
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="Print the planned command/action as JSON without executing.",
    )

    sub = parser.add_subparsers(dest="command", required=True)
    p_query = sub.add_parser("play-query", help="Search and play a track, artist, or playlist.")
    p_query.add_argument("query", help="Search query text.")

    p_uri = sub.add_parser("open-uri", help="Open/play a Spotify URI or URL.")
    p_uri.add_argument("uri", help="Spotify URI (spotify:track:...) or https://open.spotify.com/...")

    for name in ("play", "pause", "toggle", "next", "previous", "status"):
        sub.add_parser(name, help=f"Spotify {name} command.")

    p_vol = sub.add_parser(
        "volume",
        help="Set media volume (STREAM_MUSIC via termux-volume using live max_volume, or 0-100 for web).",
    )
    p_vol.add_argument("level", nargs="?", type=int, help="Target raw volume level (or 0-100 for web).")
    p_vol.add_argument("--percent", type=int, default=None, help="Target volume percentage (0-100, scaled to device max).")
    p_vol.add_argument("--step", type=int, default=None, help="Relative volume step adjustment (e.g. -1 or +1).")
    return parser


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    use_web = args.backend == "web" or (args.backend == "auto" and _spotipy_configured())

    if use_web:
        result = _web_action(args)
    elif args.command == "play-query":
        result = _intent_play_query(args.query, dry_run=args.dry_run)
    elif args.command == "open-uri":
        result = _intent_open_uri(args.uri, dry_run=args.dry_run)
    elif args.command in WIDGET_ACTIONS:
        result = _intent_transport(args.command, use_adb=args.adb, dry_run=args.dry_run)
    elif args.command == "volume":
        result = _intent_volume(
            args.level,
            percent=args.percent,
            step=args.step,
            dry_run=args.dry_run,
        )
    elif args.command == "status":
        result = {
            "ok": True,
            "backend": "intent",
            "am_available": shutil.which("am") is not None,
            "termux_volume_available": shutil.which("termux-volume") is not None,
            "adb_available": shutil.which("adb") is not None,
            "spotipy_configured": _spotipy_configured(),
        }
    else:
        result = {"ok": False, "error": f"Unsupported command: {args.command}"}

    print(json.dumps(result, indent=2))
    return 0 if result.get("ok") else 1


if __name__ == "__main__":
    raise SystemExit(main())
