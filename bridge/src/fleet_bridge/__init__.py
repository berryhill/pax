"""Fleet MCP SSE Bridge for Gemini Live voice client."""

from __future__ import annotations

from importlib import metadata as importlib_metadata
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[3]


def get_bridge_version(repo_root: Path | None = None) -> str:
    """Resolve the Pax bridge version dynamically from root VERSION or package metadata."""
    root = repo_root or REPO_ROOT
    version_file = root / "VERSION"
    if version_file.is_file():
        try:
            text = version_file.read_text(encoding="utf-8").strip()
            if text:
                return text
        except OSError:
            pass
    try:
        return importlib_metadata.version("pax-fleet-bridge")
    except importlib_metadata.PackageNotFoundError:
        return "0.0.0"


__version__ = get_bridge_version()

__all__ = ["REPO_ROOT", "__version__", "get_bridge_version"]
