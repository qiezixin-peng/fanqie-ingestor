#!/usr/bin/env bash
set -euo pipefail

BASE_DIR="$(cd "$(dirname "$0")/.." && pwd)"
export ANDROID_SDK_ROOT="$BASE_DIR/runtime/android-sdk"
export ANDROID_HOME="$ANDROID_SDK_ROOT"
export ANDROID_AVD_HOME="$BASE_DIR/runtime/avd"
export ADB_MDNS=0

ADB="$ANDROID_SDK_ROOT/platform-tools/adb"
EMULATOR="$ANDROID_SDK_ROOT/emulator/emulator"
SERIAL="emulator-5554"
AVD_NAME="fanqie_api34"

find_avd_pids() {
  local proc_dir pid arg prev exe matched
  local -a args
  for proc_dir in /proc/[0-9]*; do
    [ -r "$proc_dir/cmdline" ] || continue
    args=()
    if ! {
      while IFS= read -r -d '' arg || [ -n "$arg" ]; do
        args+=("$arg")
      done < "$proc_dir/cmdline"
    } 2>/dev/null; then
      continue
    fi
    [ "${#args[@]}" -gt 0 ] || continue
    exe="${args[0]##*/}"
    case "$exe" in
      qemu-system-x86_64|qemu-system-x86_64-*) ;;
      *) continue ;;
    esac
    prev=""
    matched=0
    for arg in "${args[@]:1}"; do
      if [ "$prev" = "-avd" ] && [ "$arg" = "$AVD_NAME" ]; then
        matched=1
        break
      fi
      case "$arg" in
        "-avd=$AVD_NAME"|"@$AVD_NAME"|*"/${AVD_NAME}.avd/"*)
          matched=1
          break
          ;;
      esac
      prev="$arg"
    done
    if [ "$matched" -eq 1 ]; then
      pid="${proc_dir##*/}"
      printf '%s\n' "$pid"
    fi
  done
}

disable_animations() {
  "$ADB" -s "$SERIAL" shell settings put global window_animation_scale 0
  "$ADB" -s "$SERIAL" shell settings put global transition_animation_scale 0
  "$ADB" -s "$SERIAL" shell settings put global animator_duration_scale 0
}

is_ready() {
  local state boot
  state="$("$ADB" -s "$SERIAL" get-state 2>/dev/null | tr -d '\r\n' || true)"
  if [ "$state" != "device" ]; then
    return 1
  fi
  boot="$("$ADB" -s "$SERIAL" shell getprop sys.boot_completed 2>/dev/null | tr -d '\r\n' || true)"
  [ "$boot" = "1" ]
}

"$ADB" start-server </dev/null >/dev/null 2>&1 || "$ADB" start-server </dev/null

if is_ready; then
  disable_animations
  echo "fanqie-avd ready (serial=$SERIAL)"
  exit 0
fi

mkdir -p "$ANDROID_AVD_HOME"
if [ -z "$(find_avd_pids)" ]; then
  setsid -f "$EMULATOR" -avd "$AVD_NAME" -no-window -no-audio -no-boot-anim \
    -no-snapshot -gpu swiftshader_indirect -memory 3072 -cores 4 \
    -dns-server 223.5.5.5,119.29.29.29 -no-metrics \
    > "$BASE_DIR/runtime/avd/emulator.log" 2>&1 < /dev/null
fi

for _ in $(seq 1 90); do
  if is_ready; then
    sleep 3
    disable_animations
    echo "fanqie-avd ready (serial=$SERIAL)"
    exit 0
  fi
  sleep 2
done

echo "Timed out waiting for '$AVD_NAME' ($SERIAL) to boot." >&2
if [ -f "$BASE_DIR/runtime/avd/emulator.log" ]; then
  tail -n 40 "$BASE_DIR/runtime/avd/emulator.log" >&2 || true
fi
exit 1
