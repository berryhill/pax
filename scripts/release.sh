#!/usr/bin/env bash
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
REPO_ROOT="$(cd "${SCRIPT_DIR}/.." && pwd)"

VERSION_FILE="${REPO_ROOT}/VERSION"
PYPROJECT_FILE="${REPO_ROOT}/bridge/pyproject.toml"
EXT_PACKAGE_FILE="${REPO_ROOT}/browser-extension/package.json"
EXT_MANIFEST_FILE="${REPO_ROOT}/browser-extension/extension/manifest.json"

usage() {
  cat <<EOF
Usage:
  $0 --check              Validate version parity across all repo manifests
  $0 <major.minor.patch>  Bump all repo manifests in lockstep (e.g. 0.5.1)

Synced files:
  - VERSION
  - bridge/pyproject.toml
  - browser-extension/package.json
  - browser-extension/extension/manifest.json

Note: The Android mobile client now lives in the private repository berryhill/pax-mobile
with its own scripts/release.sh.
EOF
}

if [ $# -lt 1 ]; then
  usage >&2
  exit 2
fi

case "$1" in
  -h|--help)
    usage
    exit 0
    ;;
  --check)
    MODE="check"
    TARGET_VERSION=""
    ;;
  *)
    MODE="bump"
    TARGET_VERSION="${1#v}"
    ;;
esac

python3 - "$MODE" "$TARGET_VERSION" \
  "$VERSION_FILE" \
  "$PYPROJECT_FILE" \
  "$EXT_PACKAGE_FILE" \
  "$EXT_MANIFEST_FILE" <<'PY'
import json
import re
import sys
from pathlib import Path

mode = sys.argv[1]
target_version = sys.argv[2]
version_file = Path(sys.argv[3])
pyproject_file = Path(sys.argv[4])
ext_package_file = Path(sys.argv[5])
ext_manifest_file = Path(sys.argv[6])

SEMVER_RE = re.compile(r"^([0-9]+)\.([0-9]+)\.([0-9]+)$")


def parse_semver(raw: str) -> tuple[int, int, int]:
    cleaned = raw.strip()
    m = SEMVER_RE.match(cleaned)
    if not m:
        raise ValueError(f"Invalid semantic version {raw!r}; expected MAJOR.MINOR.PATCH (e.g. 0.5.0).")
    major, minor, patch = int(m.group(1)), int(m.group(2)), int(m.group(3))
    return major, minor, patch


def read_pyproject_version(path: Path) -> str:
    text = path.read_text(encoding="utf-8")
    m = re.search(r'(?m)^version\s*=\s*"([^"]+)"\s*$', text)
    if not m:
        raise ValueError(f"Could not find project version in {path}")
    return m.group(1)


def read_json_version(path: Path) -> str:
    data = json.loads(path.read_text(encoding="utf-8"))
    ver = data.get("version")
    if not isinstance(ver, str) or not ver.strip():
        raise ValueError(f"Could not find string 'version' in {path}")
    return ver.strip()


def check_parity() -> int:
    if not version_file.is_file():
        print(f"ERROR: Missing root VERSION file at {version_file}", file=sys.stderr)
        return 1

    root_ver = version_file.read_text(encoding="utf-8").strip()
    try:
        parse_semver(root_ver)
    except ValueError as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        return 1

    py_ver = read_pyproject_version(pyproject_file)
    pkg_ver = read_json_version(ext_package_file)
    man_ver = read_json_version(ext_manifest_file)

    mismatches: list[str] = []
    if py_ver != root_ver:
        mismatches.append(f"bridge/pyproject.toml version={py_ver!r} (expected {root_ver!r})")
    if pkg_ver != root_ver:
        mismatches.append(f"browser-extension/package.json version={pkg_ver!r} (expected {root_ver!r})")
    if man_ver != root_ver:
        mismatches.append(f"browser-extension/extension/manifest.json version={man_ver!r} (expected {root_ver!r})")

    if mismatches:
        print("Version parity check FAILED:", file=sys.stderr)
        for item in mismatches:
            print(f"  - {item}", file=sys.stderr)
        return 1

    print(f"OK: All repository versions match {root_ver}.")
    return 0


def bump_versions(new_ver: str) -> int:
    try:
        parse_semver(new_ver)
    except ValueError as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        return 1

    # 1. VERSION
    version_file.write_text(f"{new_ver}\n", encoding="utf-8")

    # 2. bridge/pyproject.toml
    py_text = pyproject_file.read_text(encoding="utf-8")
    py_updated, count = re.subn(
        r'(?m)^(version\s*=\s*")[^"]+("\s*)$',
        rf"\g<1>{new_ver}\g<2>",
        py_text,
        count=1,
    )
    if count != 1:
        print(f"ERROR: Failed to update version in {pyproject_file}", file=sys.stderr)
        return 1
    pyproject_file.write_text(py_updated, encoding="utf-8")

    # 3. browser-extension/package.json & manifest.json
    for json_path in (ext_package_file, ext_manifest_file):
        text = json_path.read_text(encoding="utf-8")
        updated, jcount = re.subn(
            r'("version"\s*:\s*")[^"]+(")',
            rf"\g<1>{new_ver}\g<2>",
            text,
            count=1,
        )
        if jcount != 1:
            print(f"ERROR: Failed to update version in {json_path}", file=sys.stderr)
            return 1
        json_path.write_text(updated, encoding="utf-8")

    print(f"Bumped repository versions to {new_ver}.")
    return check_parity()


if mode == "check":
    sys.exit(check_parity())
else:
    sys.exit(bump_versions(target_version))
PY
