#!/usr/bin/env bash
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
REPO_ROOT="$(cd "${SCRIPT_DIR}/.." && pwd)"

VERSION_FILE="${REPO_ROOT}/VERSION"
PYPROJECT_FILE="${REPO_ROOT}/bridge/pyproject.toml"
EXT_PACKAGE_FILE="${REPO_ROOT}/browser-extension/package.json"
EXT_MANIFEST_FILE="${REPO_ROOT}/browser-extension/extension/manifest.json"
ANDROID_GRADLE_FILE="${REPO_ROOT}/android/app/app/build.gradle.kts"

usage() {
  cat <<EOF
Usage:
  $0 --check              Validate version parity across all monorepo manifests
  $0 <major.minor.patch>  Bump all monorepo manifests in lockstep (e.g. 0.4.1)

Synced files:
  - VERSION
  - bridge/pyproject.toml
  - browser-extension/package.json
  - browser-extension/extension/manifest.json
  - android/app/app/build.gradle.kts (versionName + versionCode = MAJOR*10000 + MINOR*100 + PATCH)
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
  "$EXT_MANIFEST_FILE" \
  "$ANDROID_GRADLE_FILE" <<'PY'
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
android_gradle_file = Path(sys.argv[7])

SEMVER_RE = re.compile(r"^([0-9]+)\.([0-9]+)\.([0-9]+)$")


def parse_semver(raw: str) -> tuple[int, int, int]:
    cleaned = raw.strip()
    m = SEMVER_RE.match(cleaned)
    if not m:
        raise ValueError(f"Invalid semantic version {raw!r}; expected MAJOR.MINOR.PATCH (e.g. 0.4.0).")
    major, minor, patch = int(m.group(1)), int(m.group(2)), int(m.group(3))
    if minor >= 100 or patch >= 100:
        raise ValueError(
            f"MINOR ({minor}) and PATCH ({patch}) must be < 100 to preserve monotonic Android versionCode."
        )
    return major, minor, patch


def compute_version_code(major: int, minor: int, patch: int) -> int:
    return major * 10000 + minor * 100 + patch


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


def read_android_versions(path: Path) -> tuple[str, int]:
    text = path.read_text(encoding="utf-8")
    m_name = re.search(r'(?m)^\s*versionName\s*=\s*"([^"]+)"\s*$', text)
    m_code = re.search(r'(?m)^\s*versionCode\s*=\s*([0-9]+)\s*$', text)
    if not m_name or not m_code:
        raise ValueError(f"Could not find versionName/versionCode in {path}")
    return m_name.group(1), int(m_code.group(1))


def check_parity() -> int:
    if not version_file.is_file():
        print(f"ERROR: Missing root VERSION file at {version_file}", file=sys.stderr)
        return 1

    root_ver = version_file.read_text(encoding="utf-8").strip()
    try:
        major, minor, patch = parse_semver(root_ver)
    except ValueError as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        return 1

    expected_code = compute_version_code(major, minor, patch)

    py_ver = read_pyproject_version(pyproject_file)
    pkg_ver = read_json_version(ext_package_file)
    man_ver = read_json_version(ext_manifest_file)
    and_ver, and_code = read_android_versions(android_gradle_file)

    mismatches: list[str] = []
    if py_ver != root_ver:
        mismatches.append(f"bridge/pyproject.toml version={py_ver!r} (expected {root_ver!r})")
    if pkg_ver != root_ver:
        mismatches.append(f"browser-extension/package.json version={pkg_ver!r} (expected {root_ver!r})")
    if man_ver != root_ver:
        mismatches.append(f"browser-extension/extension/manifest.json version={man_ver!r} (expected {root_ver!r})")
    if and_ver != root_ver:
        mismatches.append(f"android/app/app/build.gradle.kts versionName={and_ver!r} (expected {root_ver!r})")
    if and_code != expected_code:
        mismatches.append(f"android/app/app/build.gradle.kts versionCode={and_code} (expected {expected_code})")

    if mismatches:
        print("Version parity check FAILED:", file=sys.stderr)
        for item in mismatches:
            print(f"  - {item}", file=sys.stderr)
        return 1

    print(f"OK: All monorepo versions match {root_ver} (Android versionCode={expected_code}).")
    return 0


def bump_versions(new_ver: str) -> int:
    try:
        major, minor, patch = parse_semver(new_ver)
    except ValueError as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        return 1

    new_code = compute_version_code(major, minor, patch)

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

    # 4. android/app/app/build.gradle.kts
    gradle_text = android_gradle_file.read_text(encoding="utf-8")
    gradle_updated, c_code = re.subn(
        r'(?m)^(\s*versionCode\s*=\s*)[0-9]+(\s*)$',
        rf"\g<1>{new_code}\g<2>",
        gradle_text,
        count=1,
    )
    gradle_updated, c_name = re.subn(
        r'(?m)^(\s*versionName\s*=\s*")[^"]+("\s*)$',
        rf"\g<1>{new_ver}\g<2>",
        gradle_updated,
        count=1,
    )
    if c_code != 1 or c_name != 1:
        print(f"ERROR: Failed to update versionCode/versionName in {android_gradle_file}", file=sys.stderr)
        return 1
    android_gradle_file.write_text(gradle_updated, encoding="utf-8")

    print(f"Bumped monorepo versions to {new_ver} (Android versionCode={new_code}).")
    return check_parity()


if mode == "check":
    sys.exit(check_parity())
else:
    sys.exit(bump_versions(target_version))
PY
