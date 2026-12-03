#!/usr/bin/env bash
set -euo pipefail

BASE_DIR="$(cd "$(dirname "$0")/.." && pwd)"
export ANDROID_SDK_ROOT="$BASE_DIR/runtime/android-sdk"
export ADB_MDNS=0

ADB="$ANDROID_SDK_ROOT/platform-tools/adb"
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

"$ADB" -s emulator-5554 shell am force-stop com.xs.fm.lite 2>/dev/null || true
"$ADB" -s emulator-5554 emu kill 2>/dev/null || true

for _ in $(seq 1 30); do
  if [ -z "$(find_avd_pids)" ]; then
    echo "fanqie-avd stopped ($AVD_NAME)"
    exit 0
  fi
  sleep 1
done

PIDS="$(find_avd_pids)"
if [ -n "$PIDS" ]; then
  while IFS= read -r pid; do
    [ -n "$pid" ] && kill -TERM "$pid" 2>/dev/null || true
  done <<< "$PIDS"
fi

for _ in $(seq 1 5); do
  if [ -z "$(find_avd_pids)" ]; then
    echo "fanqie-avd stopped ($AVD_NAME)"
    exit 0
  fi
  sleep 1
done

REMAINING="$(find_avd_pids)"
if [ -n "$REMAINING" ]; then
  echo "$AVD_NAME emulator process is still alive after TERM." >&2
  while IFS= read -r pid; do
    [ -n "$pid" ] || continue
    cmd="$(tr '\0' ' ' < "/proc/$pid/cmdline" 2>/dev/null || true)"
    printf '%s %s\n' "$pid" "$cmd" >&2
  done <<< "$REMAINING"
  exit 1
fi

echo "fanqie-avd stopped ($AVD_NAME)"
