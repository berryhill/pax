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

LANE1_DIR="$REPO_ROOT/android/app/app/src/main/java/uk/co/mrsheep/halive/services/geminidirect"
echo "[lane1-isolation] Checking protected Lane 1 Android package ($LANE1_DIR)..."
if [[ ! -d "$LANE1_DIR" ]]; then
  echo "FAIL: Protected Lane 1 directory missing: $LANE1_DIR" >&2
  FAILURES=$((FAILURES + 1))
elif grep -rnE -i 'pipecat|ai\.pipecat|webrtc' "$LANE1_DIR" 2>/dev/null; then
  echo "FAIL: Protected Lane 1 Android package references Pipecat or WebRTC." >&2
  FAILURES=$((FAILURES + 1))
else
  echo "PASS: Protected Lane 1 Android package has zero Pipecat/WebRTC coupling."
fi

if [[ -n "$DIFF_BASE" ]]; then
  echo "[lane1-isolation] Checking git diff against $DIFF_BASE for protected Lane 1 edits..."
  PROTECTED_CHANGES="$(git -C "$REPO_ROOT" diff --name-only "$DIFF_BASE"...HEAD -- \
    android/app/app/src/main/java/uk/co/mrsheep/halive/services/geminidirect/ || true)"
  if [[ -n "$PROTECTED_CHANGES" ]]; then
    if [[ "${ALLOW_LANE1_PROTECTED_EDIT:-0}" == "1" ]]; then
      echo "WARN: Protected Lane 1 files modified (override ALLOW_LANE1_PROTECTED_EDIT=1 set):"
      echo "$PROTECTED_CHANGES"
    else
      echo "FAIL: Protected Lane 1 files were modified without ALLOW_LANE1_PROTECTED_EDIT=1:" >&2
      echo "$PROTECTED_CHANGES" >&2
      FAILURES=$((FAILURES + 1))
    fi
  else
    echo "PASS: Zero protected Lane 1 files modified relative to $DIFF_BASE."
  fi
fi

if [[ "$RUN_TESTS" -eq 1 ]]; then
  echo "[lane1-isolation] Running independent Lane 1 bridge test suite..."
  (cd "$REPO_ROOT/bridge" && uv run pytest tests)
  echo "[lane1-isolation] Running independent Lane 1 Android unit test suite..."
  if [[ -z "${JAVA_HOME:-}" ]] && ! command -v java >/dev/null 2>&1; then
    for candidate in "$HOME/.local/jdks/temurin-17" /usr/lib/jvm/java-17-openjdk-amd64 /usr/lib/jvm/temurin-17-jdk-amd64; do
      if [[ -x "$candidate/bin/java" ]]; then
        export JAVA_HOME="$candidate"
        break
      fi
    done
  fi
  if [[ -z "${ANDROID_HOME:-}" && -d "$HOME/Android/Sdk" ]]; then
    export ANDROID_HOME="$HOME/Android/Sdk"
  fi
  (cd "$REPO_ROOT/android/app" && ./gradlew :app:testNowakeDebugUnitTest)
fi

if [[ "$FAILURES" -gt 0 ]]; then
  echo "[lane1-isolation] FAILED with $FAILURES error(s)." >&2
  exit 1
fi

echo "[lane1-isolation] All Lane 1 isolation checks passed."
