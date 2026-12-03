#!/usr/bin/env bash
set -euo pipefail

# Verifies Lane 1 (Gemini Direct + lightweight pax-fleet-bridge) remains isolated
# from Lane 2 (Pipecat Multi-Model) dependencies and protected files.
#
# Usage:
#   ./scripts/check-lane1-isolation.sh [--diff-base <git-ref>] [--run-tests]

REPO_ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
DIFF_BASE=""
RUN_TESTS=0

while [[ $# -gt 0 ]]; do
  case "$1" in
    --diff-base)
      DIFF_BASE="${2:-}"
      if [[ -z "$DIFF_BASE" ]]; then
        echo "ERROR: --diff-base requires a git ref" >&2
        exit 2
      fi
      shift 2
      ;;
    --run-tests)
      RUN_TESTS=1
      shift
      ;;
    -h|--help)
      sed -n '3,10p' "$0"
      exit 0
      ;;
    *)
      echo "ERROR: unknown argument: $1" >&2
      exit 2
      ;;
  esac
done

FAILURES=0

echo "[lane1-isolation] Checking bridge/ has zero pipecat dependency or import..."
if grep -rnE -i 'pipecat' "$REPO_ROOT/bridge/pyproject.toml" "$REPO_ROOT/bridge/src" 2>/dev/null; then
  echo "FAIL: bridge/ must not depend on or import pipecat (Lane 2 belongs in pipecat-server/)" >&2
  FAILURES=$((FAILURES + 1))
else
  echo "PASS: bridge/ is free of pipecat dependencies and imports."
fi

echo "[lane1-isolation] Note: Android Lane 1 protection is enforced in berryhill/pax-mobile (scripts/check-lane1-isolation.sh)."

if [[ "$RUN_TESTS" -eq 1 ]]; then
  echo "[lane1-isolation] Running independent Lane 1 bridge test suite..."
  (cd "$REPO_ROOT/bridge" && uv run pytest tests)
fi

if [[ "$FAILURES" -gt 0 ]]; then
  echo "[lane1-isolation] FAILED with $FAILURES error(s)." >&2
  exit 1
fi

echo "[lane1-isolation] All Lane 1 isolation checks passed."
