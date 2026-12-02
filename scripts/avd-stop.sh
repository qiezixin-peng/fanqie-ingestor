#!/usr/bin/env bash
set -euo pipefail

BASE_DIR="$(cd "$(dirname "$0")/.." && pwd)"
export ANDROID_SDK_ROOT="$BASE_DIR/runtime/android-sdk"
export ADB_MDNS=0

ADB="$ANDROID_SDK_ROOT/platform-tools/adb"

"$ADB" -s emulator-5554 shell am force-stop com.xs.fm.lite 2>/dev/null || true
"$ADB" -s emulator-5554 emu kill 2>/dev/null || true

for _ in $(seq 1 30); do
  if ! pgrep -f '[q]emu-system-x86_64.*fanqie_api34' >/dev/null 2>&1; then
    echo "fanqie-avd stopped (fanqie_api34)"
    exit 0
  fi
  sleep 1
done

pkill -TERM -f '[q]emu-system-x86_64.*fanqie_api34' 2>/dev/null || true

for _ in $(seq 1 5); do
  if ! pgrep -f '[q]emu-system-x86_64.*fanqie_api34' >/dev/null 2>&1; then
    echo "fanqie-avd stopped (fanqie_api34)"
    exit 0
  fi
  sleep 1
done

if pgrep -af '[q]emu-system-x86_64.*fanqie_api34' >/dev/null 2>&1; then
  echo "fanqie_api34 emulator process is still alive after TERM." >&2
  pgrep -af '[q]emu-system-x86_64.*fanqie_api34' >&2 || true
  exit 1
fi

echo "fanqie-avd stopped (fanqie_api34)"
