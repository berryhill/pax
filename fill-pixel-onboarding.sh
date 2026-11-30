#!/usr/bin/env bash
set -euo pipefail

# Fills Voicerr Live onboarding fields on a connected Pixel via ADB.
# Reads FLEET_BEARER_TOKEN (and optional GEMINI_API_KEY) from bridge/.env
# without printing secrets to stdout.

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
ADB="${ADB:-$(command -v adb || echo "${HOME}/Android/Sdk/platform-tools/adb")}"
ENV_FILE="${SCRIPT_DIR}/bridge/.env"
DEFAULT_TS_IP="$(tailscale ip -4 2>/dev/null | head -1 || true)"
FLEET_URL="${1:-${DEFAULT_TS_IP:+http://${DEFAULT_TS_IP}:8765}}"
PKG="uk.co.mrsheep.halive.lite"

if [ -z "$FLEET_URL" ]; then
  echo "Usage: $0 http://<tailscale-or-lan-ip>:8765" >&2
  exit 1
fi

if [ ! -x "$ADB" ]; then
  echo "adb not found at $ADB" >&2
  exit 1
fi

get_env_val() {
  local key="$1"
  if [ -f "$ENV_FILE" ]; then
    grep -E "^${key}=" "$ENV_FILE" | tail -1 | cut -d= -f2- | tr -d '\r' || true
  fi
}

GEMINI_KEY="${GEMINI_API_KEY:-$(get_env_val GEMINI_API_KEY)}"
BEARER_TOKEN="${FLEET_BEARER_TOKEN:-$(get_env_val FLEET_BEARER_TOKEN)}"

if [ -z "$GEMINI_KEY" ]; then
  read -r -s -p "Enter Gemini API Key (hidden): " GEMINI_KEY
  echo ""
fi

if [ -z "$GEMINI_KEY" ]; then
  echo "Gemini API key cannot be empty." >&2
  exit 1
fi

export ADB FLEET_URL GEMINI_KEY BEARER_TOKEN PKG

python3 - <<'PY'
import os, re, shlex, subprocess, time, xml.etree.ElementTree as ET

adb = os.environ["ADB"]
pkg = os.environ["PKG"]
fleet_url = os.environ["FLEET_URL"]
gemini_key = os.environ["GEMINI_KEY"].strip()
bearer_token = os.environ.get("BEARER_TOKEN", "").strip()

def run_adb(*args: str, check: bool = True) -> str:
    res = subprocess.run(
        [adb, *args],
        stdin=subprocess.DEVNULL,
        capture_output=True,
        text=True,
    )
    if check and res.returncode != 0:
        raise RuntimeError(f"adb {' '.join(args[:2])} failed: {res.stderr.strip()}")
    return res.stdout

def dump_nodes() -> dict[str, tuple[int, int]]:
    remote = "/data/local/tmp/voicerr_ui.xml"
    run_adb("shell", "uiautomator", "dump", remote)
    xml_text = run_adb("exec-out", "cat", remote)
    run_adb("shell", "rm", "-f", remote, check=False)
    if not xml_text.strip().startswith("<"):
        raise RuntimeError(f"Empty or invalid UI XML dump (len={len(xml_text)}). Is Pixel unlocked?")
    root = ET.fromstring(xml_text)
    coords: dict[str, tuple[int, int]] = {}
    for node in root.iter("node"):
        rid = node.attrib.get("resource-id", "")
        bounds = node.attrib.get("bounds", "")
        m = re.match(r"\[(\d+),(\d+)\]\[(\d+),(\d+)\]", bounds)
        if rid and m:
            x1, y1, x2, y2 = map(int, m.groups())
            coords[rid.split("/")[-1]] = ((x1 + x2) // 2, (y1 + y2) // 2)
    return coords

# Check if OnboardingActivity is currently open; if not, reset app config & relaunch cleanly
resumed = run_adb("shell", "dumpsys", "activity", "activities", check=False)
if "OnboardingActivity" not in resumed:
    print("Resetting Voicerr Live config to open Setup screen...")
    run_adb("shell", "pm", "clear", pkg)
    run_adb("shell", "pm", "grant", pkg, "android.permission.RECORD_AUDIO", check=False)
    run_adb("shell", "pm", "grant", pkg, "android.permission.POST_NOTIFICATIONS", check=False)
    run_adb("shell", "pm", "grant", pkg, "android.permission.CAMERA", check=False)
    run_adb("shell", "monkey", "-p", pkg, "-c", "android.intent.category.LAUNCHER", "1", check=False)
    time.sleep(2.0)

coords = dump_nodes()
required = ["geminiApiKeyInput", "fleetUrlInput", "fleetTokenInput"]
missing = [r for r in required if r not in coords]
if missing:
    raise SystemExit(
        f"Could not find onboarding fields {missing}. Found: {sorted(coords.keys())}. Make sure Pixel is unlocked."
    )

def fill_field(field_id: str, value: str) -> None:
    x, y = coords[field_id]
    run_adb("shell", "input", "tap", str(x), str(y))
    time.sleep(0.3)
    if value:
        # Android `input text` treats spaces as %s; quote safely for remote sh
        safe = shlex.quote(value.replace(" ", "%s"))
        run_adb("shell", f"input text {safe}")
    time.sleep(0.25)

print("Filling Gemini API Key...")
fill_field("geminiApiKeyInput", gemini_key)
print(f"Filling Fleet MCP Bridge URL ({fleet_url})...")
fill_field("fleetUrlInput", fleet_url)
if bearer_token:
    print("Filling Bearer Token from bridge/.env...")
    fill_field("fleetTokenInput", bearer_token)

# Hide soft keyboard and tap Test & Save
run_adb("shell", "input", "keyevent", "KEYCODE_BACK")
time.sleep(0.5)
coords = dump_nodes()
if "connectButton" in coords:
    x, y = coords["connectButton"]
    print("Tapping 'Test & Save'...")
    run_adb("shell", "input", "tap", str(x), str(y))
else:
    print("Fields filled! Tap 'Test & Save' on your Pixel.")
PY
