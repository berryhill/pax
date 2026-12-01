#!/usr/bin/env bash
set -euo pipefail

# Register ddg-search (ddg-mcp-search@1.1.0) in Hermes CLI when installed, and verify via `hermes mcp test`.
SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
VOICERR_DIR="$(cd "$SCRIPT_DIR/.." && pwd)"
LOCAL_DDG="$VOICERR_DIR/bridge/node_tools/node_modules/ddg-mcp-search/dist/index.js"

if ! command -v hermes >/dev/null 2>&1; then
  echo "Hermes CLI not found on PATH; skipping Hermes MCP registration."
  exit 0
fi

if [ -f "$LOCAL_DDG" ] && command -v node >/dev/null 2>&1; then
  CMD="node"
  ARGS="$LOCAL_DDG"
  echo "--> Registering Hermes MCP server 'ddg-search' using pinned local binary: $LOCAL_DDG"
else
  CMD="npx"
  ARGS="-y ddg-mcp-search@1.1.0"
  echo "--> Registering Hermes MCP server 'ddg-search' using npx -y ddg-mcp-search@1.1.0"
fi

# Support Hermes CLI add command; fall back gracefully if already configured
if hermes mcp add ddg-search --command "$CMD" --args "$ARGS" 2>/dev/null; then
  echo "    Added ddg-search via hermes mcp add."
else
  echo "    Note: 'hermes mcp add' skipped or already configured; testing existing ddg-search entry..."
fi

echo "--> Verifying Hermes MCP server 'ddg-search'..."
hermes mcp test ddg-search
