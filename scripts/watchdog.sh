#!/usr/bin/env bash
# Self-healing 24/7 Service Watchdog for Pocket Homelab (homelab-monitor-based-phone).
# Runs each Service as an isolated process, checks /health, rotates logs to honor Cache Quota,
# escalates SIGTERM -> SIGKILL on failures, supervises go2rtc, and enforces the phone-only
# 3-tier Battery Guard action file even while Python Services are stopped.

set -euo pipefail

REPO_ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
cd "$REPO_ROOT"

load_env_file() {
  local env_file="$1"
  [ -f "$env_file" ] || return 0
  while IFS= read -r raw_line || [ -n "$raw_line" ]; do
    raw_line="${raw_line%$'\r'}"
    case "$raw_line" in
      ''|'#'*) continue ;;
    esac
    case "$raw_line" in
      *=*)
        local key="${raw_line%%=*}"
        local val="${raw_line#*=}"
        key="$(printf '%s' "$key" | sed 's/^[[:space:]]*//;s/[[:space:]]*$//')"
        val="$(printf '%s' "$val" | sed 's/^[[:space:]]*//;s/[[:space:]]*$//')"
        if [ "${#val}" -ge 2 ]; then
          case "$val" in
            \"*\") val="${val#\"}"; val="${val%\"}" ;;
            \'*\') val="${val#\'}"; val="${val%\'}" ;;
          esac
        fi
        if printf '%s' "$key" | grep -Eq '^[A-Za-z_][A-Za-z0-9_]*$'; then
          export "$key=$val"
        fi
        ;;
    esac
  done < "$env_file"
}

load_env_file "$REPO_ROOT/.env"

DATA_DIR="${DATA_DIR:-$REPO_ROOT/data}"
LOGS_DIR="${LOGS_DIR:-$REPO_ROOT/logs}"
CACHE_DIR="${CACHE_DIR:-$REPO_ROOT/caches}"
LOG_QUOTA_MB_PER_SERVICE="${LOG_QUOTA_MB_PER_SERVICE:-25}"
LOG_QUOTA_BYTES=$((LOG_QUOTA_MB_PER_SERVICE * 1024 * 1024))

DASHBOARD_HOST="${DASHBOARD_HOST:-0.0.0.0}"
DASHBOARD_PORT="${DASHBOARD_PORT:-8000}"
SYS_MONITOR_PORT="${SYS_MONITOR_PORT:-8001}"
SERVICE_REGISTRY_PORT="${SERVICE_REGISTRY_PORT:-8002}"
CLOCK_SERVICE_PORT="${CLOCK_SERVICE_PORT:-8003}"
NET_MONITOR_PORT="${NET_MONITOR_PORT:-8004}"
CCTV_BRIDGE_PORT="${CCTV_BRIDGE_PORT:-8005}"
BACKUP_SYNC_PORT="${BACKUP_SYNC_PORT:-8006}"
GO2RTC_PORT="${GO2RTC_PORT:-1984}"
GO2RTC_BINARY="${GO2RTC_BINARY:-go2rtc}"
WATCHDOG_INTERVAL_SECONDS="${WATCHDOG_INTERVAL_SECONDS:-15}"

RESTART_MODE=0
MANUAL_START=0
for arg in "$@"; do
  case "$arg" in
    --restart) RESTART_MODE=1 ;;
    --manual-start) MANUAL_START=1 ;;
  esac
done

mkdir -p "$DATA_DIR" "$LOGS_DIR" "$CACHE_DIR/cctv" "$CACHE_DIR/temp"

PYTHON_BIN="$REPO_ROOT/.venv/bin/python"
if [ ! -x "$PYTHON_BIN" ]; then
  PYTHON_BIN="$(command -v python3 || command -v python)"
fi

# ---------------------------------------------------------------------------
# Singleton PID lockfile
# ---------------------------------------------------------------------------
PID_FILE="$DATA_DIR/watchdog.pid"
if [ -f "$PID_FILE" ]; then
  existing_pid="$(tr -d '[:space:]' < "$PID_FILE" 2>/dev/null || true)"
  case "$existing_pid" in
    ''|*[!0-9]*) existing_pid="" ;;
  esac
  if [ -n "$existing_pid" ] && [ "$existing_pid" != "$$" ] && kill -0 "$existing_pid" 2>/dev/null; then
    if [ "$RESTART_MODE" -eq 0 ]; then
      echo "Pocket Homelab watchdog already running (pid=$existing_pid). Use --restart to replace it."
      exit 0
    fi
    echo "[$(date -u +%FT%TZ)] --restart requested; replacing existing watchdog pid=$existing_pid" >> "$LOGS_DIR/watchdog.log"
    kill "$existing_pid" 2>/dev/null || true
    for _ in 1 2 3 4 5 6 7 8 9 10; do
      kill -0 "$existing_pid" 2>/dev/null || break
      sleep 0.2
    done
    if kill -0 "$existing_pid" 2>/dev/null; then
      kill -9 "$existing_pid" 2>/dev/null || true
    fi
  fi
fi
printf '%s\n' "$$" > "$PID_FILE"

# ---------------------------------------------------------------------------
# --manual-start clears the Battery Guard lock before services start
# ---------------------------------------------------------------------------
if [ "$MANUAL_START" -eq 1 ]; then
  "$PYTHON_BIN" - "$DATA_DIR" <<'PY'
import json
import os
import sys
from pathlib import Path

data_dir = Path(sys.argv[1])
data_dir.mkdir(parents=True, exist_ok=True)

action_path = data_dir / "battery_guard.action"
action_tmp = action_path.with_name(f"{action_path.name}.tmp.{os.getpid()}")
with open(action_tmp, "w", encoding="utf-8") as handle:
    handle.write("normal\n")
    handle.flush()
    os.fsync(handle.fileno())
os.replace(action_tmp, action_path)

state_path = data_dir / "battery_guard_state.json"
state = {}
if state_path.exists():
    try:
        loaded = json.loads(state_path.read_text(encoding="utf-8"))
        if isinstance(loaded, dict):
            state = loaded
    except Exception:
        state = {}
state["manual_start_required"] = False
state_tmp = state_path.with_name(f"{state_path.name}.tmp.{os.getpid()}")
with open(state_tmp, "w", encoding="utf-8") as handle:
    json.dump(state, handle, indent=2, sort_keys=True)
    handle.flush()
    os.fsync(handle.fileno())
os.replace(state_tmp, state_path)
PY
  echo "[$(date -u +%FT%TZ)] --manual-start cleared Battery Guard action to normal and manual_start_required=false" >> "$LOGS_DIR/watchdog.log"
fi

# ---------------------------------------------------------------------------
# Improper-shutdown stale temp cleanup and orphan process cleanup
# ---------------------------------------------------------------------------
if [ -d "$DATA_DIR" ]; then
  find "$DATA_DIR" -maxdepth 1 -type f -name '*.tmp.*' -delete 2>/dev/null || true
fi

"$PYTHON_BIN" - <<'PY'
import os
import signal
import time
from pathlib import Path

ports = set(range(8000, 8007))
current_pid = os.getpid()
parent_pid = os.getppid()


def read_cmdline(pid: int) -> str:
    try:
        raw = Path(f"/proc/{pid}/cmdline").read_bytes()
    except OSError:
        return ""
    return raw.replace(b"\x00", b" ").decode("utf-8", "ignore").strip()


def is_orphan(cmdline: str) -> bool:
    lowered = cmdline.lower()
    tokens = lowered.split()
    if not tokens:
        return False
    if "uvicorn" in lowered:
        for index, token in enumerate(tokens):
            if token == "--port" and index + 1 < len(tokens):
                try:
                    if int(tokens[index + 1]) in ports:
                        return True
                except ValueError:
                    pass
            if token.startswith("--port="):
                try:
                    if int(token.split("=", 1)[1]) in ports:
                        return True
                except ValueError:
                    pass
    first = os.path.basename(tokens[0].strip('"\''))
    if first.startswith("go2rtc"):
        return True
    if any(os.path.basename(token).startswith("go2rtc") for token in tokens[:2]):
        return True
    return False


victims = []
proc = Path("/proc")
if proc.is_dir():
    for entry in proc.iterdir():
        if not entry.name.isdigit():
            continue
        pid = int(entry.name)
        if pid in {1, current_pid, parent_pid}:
            continue
        cmdline = read_cmdline(pid)
        if cmdline and is_orphan(cmdline):
            victims.append(pid)

for pid in victims:
    try:
        os.kill(pid, signal.SIGTERM)
    except OSError:
        pass

deadline = time.time() + 2.0
while time.time() < deadline:
    alive = []
    for pid in victims:
        try:
            os.kill(pid, 0)
            alive.append(pid)
        except OSError:
            pass
    if not alive:
        break
    time.sleep(0.05)

for pid in victims:
    try:
        os.kill(pid, signal.SIGKILL)
    except OSError:
        pass

if victims:
    print(f"[watchdog] Terminated orphaned processes: {victims}")
PY

if command -v termux-wake-lock >/dev/null 2>&1; then
  termux-wake-lock || true
fi

declare -A PIDS
declare -A PORTS
declare -A BIND_HOSTS
declare -A DIRS

SERVICES=(
  "sys-monitor"
  "service-registry"
  "clock-service"
  "net-monitor"
  "cctv-bridge"
  "backup-sync"
  "dashboard"
)

PORTS["sys-monitor"]="$SYS_MONITOR_PORT"
PORTS["service-registry"]="$SERVICE_REGISTRY_PORT"
PORTS["clock-service"]="$CLOCK_SERVICE_PORT"
PORTS["net-monitor"]="$NET_MONITOR_PORT"
PORTS["cctv-bridge"]="$CCTV_BRIDGE_PORT"
PORTS["backup-sync"]="$BACKUP_SYNC_PORT"
PORTS["dashboard"]="$DASHBOARD_PORT"

BIND_HOSTS["sys-monitor"]="127.0.0.1"
BIND_HOSTS["service-registry"]="127.0.0.1"
BIND_HOSTS["clock-service"]="127.0.0.1"
BIND_HOSTS["net-monitor"]="127.0.0.1"
BIND_HOSTS["cctv-bridge"]="127.0.0.1"
BIND_HOSTS["backup-sync"]="127.0.0.1"
BIND_HOSTS["dashboard"]="$DASHBOARD_HOST"

DIRS["sys-monitor"]="$REPO_ROOT/services/sys-monitor"
DIRS["service-registry"]="$REPO_ROOT/services/service-registry"
DIRS["clock-service"]="$REPO_ROOT/services/clock-service"
DIRS["net-monitor"]="$REPO_ROOT/services/net-monitor"
DIRS["cctv-bridge"]="$REPO_ROOT/services/cctv-bridge"
DIRS["backup-sync"]="$REPO_ROOT/services/backup-sync"
DIRS["dashboard"]="$REPO_ROOT/services/dashboard"

GO2RTC_LOG="$LOGS_DIR/go2rtc.log"
GO2RTC_PID=""
GO2RTC_CFG_HASH=""
POWEROFF_ATTEMPTED=0

rotate_log_if_needed() {
  local logfile="$1"
  if [ -f "$logfile" ]; then
    local size
    size=$(wc -c < "$logfile" 2>/dev/null || echo 0)
    if [ "$size" -gt "$LOG_QUOTA_BYTES" ]; then
      mv -f "$logfile" "${logfile}.1"
      : > "$logfile"
      echo "[$(date -u +%FT%TZ)] Rotated oversized log $logfile (${size}B > ${LOG_QUOTA_BYTES}B)" >> "$LOGS_DIR/watchdog.log"
    fi
  fi
}

stop_pid() {
  local pid="$1"
  local wait_seconds="${2:-3}"
  if [ -z "$pid" ]; then
    return 0
  fi
  if ! kill -0 "$pid" 2>/dev/null; then
    return 0
  fi
  kill "$pid" 2>/dev/null || true
  local steps=$((wait_seconds * 10))
  local i=0
  while [ "$i" -lt "$steps" ]; do
    if ! kill -0 "$pid" 2>/dev/null; then
      return 0
    fi
    sleep 0.1
    i=$((i + 1))
  done
  if kill -0 "$pid" 2>/dev/null; then
    kill -9 "$pid" 2>/dev/null || true
  fi
  wait "$pid" 2>/dev/null || true
}

start_service() {
  local svc="$1"
  local dir="${DIRS[$svc]}"
  local host="${BIND_HOSTS[$svc]}"
  local port="${PORTS[$svc]}"
  local logfile="$LOGS_DIR/${svc}.log"

  if [ ! -f "$dir/app.py" ]; then
    echo "[$(date -u +%FT%TZ)] Skipping $svc (missing $dir/app.py)" >> "$LOGS_DIR/watchdog.log"
    return
  fi

  rotate_log_if_needed "$logfile"
  (
    cd "$dir"
    exec "$PYTHON_BIN" -m uvicorn app:app --host "$host" --port "$port" --log-level warning
  ) >> "$logfile" 2>&1 &
  PIDS["$svc"]=$!
  echo "[$(date -u +%FT%TZ)] Started $svc on ${host}:${port} (pid=${PIDS[$svc]})" >> "$LOGS_DIR/watchdog.log"
}

stop_service() {
  local svc="$1"
  local pid="${PIDS[$svc]:-}"
  if [ -n "$pid" ] && kill -0 "$pid" 2>/dev/null; then
    stop_pid "$pid" 3
    echo "[$(date -u +%FT%TZ)] Stopped $svc (pid=$pid)" >> "$LOGS_DIR/watchdog.log"
  fi
  PIDS["$svc"]=""
}

go2rtc_available() {
  command -v "$GO2RTC_BINARY" >/dev/null 2>&1 || [ -x "$GO2RTC_BINARY" ]
}

go2rtc_config_hash() {
  if [ ! -f "$DATA_DIR/go2rtc.yaml" ]; then
    printf ''
    return
  fi
  if command -v sha256sum >/dev/null 2>&1; then
    sha256sum "$DATA_DIR/go2rtc.yaml" 2>/dev/null | awk '{print $1}'
  else
    "$PYTHON_BIN" -c 'import hashlib,sys; print(hashlib.sha256(open(sys.argv[1],"rb").read()).hexdigest())' "$DATA_DIR/go2rtc.yaml" 2>/dev/null || true
  fi
}

start_go2rtc() {
  if [ ! -f "$DATA_DIR/go2rtc.yaml" ]; then
    return 0
  fi
  if ! go2rtc_available; then
    return 0
  fi
  rotate_log_if_needed "$GO2RTC_LOG"
  GO2RTC_CFG_HASH="$(go2rtc_config_hash)"
  "$GO2RTC_BINARY" -c "$DATA_DIR/go2rtc.yaml" >> "$GO2RTC_LOG" 2>&1 &
  GO2RTC_PID=$!
  echo "[$(date -u +%FT%TZ)] Started go2rtc (pid=$GO2RTC_PID)" >> "$LOGS_DIR/watchdog.log"
}

stop_go2rtc() {
  if [ -n "$GO2RTC_PID" ] && kill -0 "$GO2RTC_PID" 2>/dev/null; then
    stop_pid "$GO2RTC_PID" 3
    echo "[$(date -u +%FT%TZ)] Stopped go2rtc (pid=$GO2RTC_PID)" >> "$LOGS_DIR/watchdog.log"
  fi
  GO2RTC_PID=""
  GO2RTC_CFG_HASH=""
}

wait_for_go2rtc_config() {
  local tries=0
  while [ "$tries" -lt 40 ]; do
    if [ -f "$DATA_DIR/go2rtc.yaml" ] && command -v curl >/dev/null 2>&1; then
      if curl -fsS --max-time 1 "http://127.0.0.1:${CCTV_BRIDGE_PORT}/health" >/dev/null 2>&1; then
        return 0
      fi
    elif [ -f "$DATA_DIR/go2rtc.yaml" ] && [ "$tries" -ge 10 ]; then
      return 0
    fi
    sleep 0.25
    tries=$((tries + 1))
  done
}

read_guard_action() {
  local action=""
  if [ -f "$DATA_DIR/battery_guard.action" ]; then
    action="$(tr -d '[:space:]' < "$DATA_DIR/battery_guard.action" 2>/dev/null || true)"
  fi
  case "$action" in
    normal|shed_non_essential|stop_all|shutdown_phone) printf '%s' "$action" ;;
    *) printf '%s' "normal" ;;
  esac
}

fallback_battery_action() {
  local current_action="$1"
  local state_path="$DATA_DIR/battery_guard_state.json"
  if [ -f "$state_path" ]; then
    local locked_action
    locked_action="$("$PYTHON_BIN" - "$state_path" <<'PY'
import json
import sys
from pathlib import Path

tier_actions = {
    "normal": "normal",
    "tier1_shed": "shed_non_essential",
    "tier2_stop_all": "stop_all",
    "tier3_shutdown": "shutdown_phone",
}
try:
    state = json.loads(Path(sys.argv[1]).read_text(encoding="utf-8"))
except Exception:
    state = {}
if isinstance(state, dict) and state.get("manual_start_required"):
    print(tier_actions.get(str(state.get("current_tier")), "stop_all"))
PY
)"
    if [ -n "$locked_action" ]; then
      printf '%s' "$locked_action"
      return
    fi
  fi
  if ! command -v termux-battery-status >/dev/null 2>&1; then
    printf '%s' "$current_action"
    return
  fi
  local battery_json
  battery_json="$(termux-battery-status 2>/dev/null || true)"
  if [ -z "$battery_json" ]; then
    printf '%s' "$current_action"
    return
  fi
  local computed
  computed="$("$PYTHON_BIN" - "$DATA_DIR/battery_guard_config.json" "$battery_json" <<'PY'
import json
import sys
from pathlib import Path

defaults = {
    "enabled": True,
    "only_when_discharging": True,
    "tier1_shed_percent": 65,
    "tier2_stop_all_percent": 50,
    "tier3_shutdown_percent": 40,
}
config = dict(defaults)
config_path = Path(sys.argv[1])
if config_path.exists():
    try:
        loaded = json.loads(config_path.read_text(encoding="utf-8"))
        if isinstance(loaded, dict):
            for key in defaults:
                if key in loaded:
                    config[key] = loaded[key]
    except Exception:
        pass
try:
    battery = json.loads(sys.argv[2])
except Exception:
    battery = {}
pct = float(battery.get("percentage", battery.get("level", 100)))
plugged = str(battery.get("plugged", "UNKNOWN"))
status = str(battery.get("status", "UNKNOWN"))
is_discharging = plugged.upper() in {"UNPLUGGED", "NONE", ""} or status.upper() == "DISCHARGING"
enabled = bool(config.get("enabled", True))
only_when_discharging = bool(config.get("only_when_discharging", True))
if not enabled:
    action = "normal"
elif only_when_discharging and not is_discharging:
    action = "normal"
elif pct <= float(config.get("tier3_shutdown_percent", 40)):
    action = "shutdown_phone"
elif pct <= float(config.get("tier2_stop_all_percent", 50)):
    action = "stop_all"
elif pct < float(config.get("tier1_shed_percent", 65)):
    action = "shed_non_essential"
else:
    action = "normal"
print(action)
PY
)" || computed="$current_action"
  printf '%s' "${computed:-$current_action}"
}

compute_guard_action() {
  local action
  action="$(read_guard_action)"
  local sys_pid="${PIDS[sys-monitor]:-}"
  if [ -z "$sys_pid" ] || ! kill -0 "$sys_pid" 2>/dev/null; then
    action="$(fallback_battery_action "$action")"
  fi
  printf '%s' "$action"
}

allowed_service() {
  local svc="$1"
  local action="$2"
  case "$action" in
    normal)
      return 0
      ;;
    shed_non_essential)
      case "$svc" in
        cctv-bridge|net-monitor|backup-sync) return 1 ;;
        *) return 0 ;;
      esac
      ;;
    *)
      return 1
      ;;
  esac
}

enforce_guard_action() {
  local action="$1"
  case "$action" in
    normal)
      return 0
      ;;
    shed_non_essential)
      for svc in cctv-bridge net-monitor backup-sync; do
        stop_service "$svc"
      done
      stop_go2rtc
      ;;
    stop_all)
      for svc in "${SERVICES[@]}"; do
        stop_service "$svc"
      done
      stop_go2rtc
      ;;
    shutdown_phone)
      for svc in "${SERVICES[@]}"; do
        stop_service "$svc"
      done
      stop_go2rtc
      if command -v termux-wake-unlock >/dev/null 2>&1; then
        termux-wake-unlock || true
      fi
      if [ "$POWEROFF_ATTEMPTED" -eq 0 ]; then
        POWEROFF_ATTEMPTED=1
        echo "[$(date -u +%FT%TZ)] Battery Guard shutdown_phone: stopping all Services and attempting local poweroff." >> "$LOGS_DIR/watchdog.log"
        if command -v svc >/dev/null 2>&1 && svc power shutdown >/dev/null 2>&1; then
          echo "[$(date -u +%FT%TZ)] Battery Guard poweroff requested via svc." >> "$LOGS_DIR/watchdog.log"
        elif command -v reboot >/dev/null 2>&1 && reboot -p >/dev/null 2>&1; then
          echo "[$(date -u +%FT%TZ)] Battery Guard poweroff requested via reboot -p." >> "$LOGS_DIR/watchdog.log"
        else
          echo "[$(date -u +%FT%TZ)] Battery Guard poweroff denied or unavailable; staying idle with all Services off until manual start." >> "$LOGS_DIR/watchdog.log"
        fi
      fi
      ;;
  esac
}

supervise_go2rtc() {
  local action="$1"
  if [ "$action" != "normal" ]; then
    return 0
  fi
  if [ ! -f "$DATA_DIR/go2rtc.yaml" ] || ! go2rtc_available; then
    return 0
  fi
  rotate_log_if_needed "$GO2RTC_LOG"
  if [ -z "$GO2RTC_PID" ] || ! kill -0 "$GO2RTC_PID" 2>/dev/null; then
    echo "[$(date -u +%FT%TZ)] go2rtc not running; starting..." >> "$LOGS_DIR/watchdog.log"
    start_go2rtc
    return 0
  fi
  local current_hash
  current_hash="$(go2rtc_config_hash)"
  if [ -n "$current_hash" ] && [ "$current_hash" != "$GO2RTC_CFG_HASH" ]; then
    echo "[$(date -u +%FT%TZ)] go2rtc.yaml changed; reloading go2rtc..." >> "$LOGS_DIR/watchdog.log"
    stop_go2rtc
    start_go2rtc
    return 0
  fi
  if command -v curl >/dev/null 2>&1; then
    if ! curl -fsS --max-time 4 "http://127.0.0.1:${GO2RTC_PORT}/api/streams" >/dev/null 2>&1; then
      echo "[$(date -u +%FT%TZ)] go2rtc health probe failed (pid=$GO2RTC_PID); escalating restart..." >> "$LOGS_DIR/watchdog.log"
      stop_pid "$GO2RTC_PID" 3
      GO2RTC_PID=""
      start_go2rtc
    fi
  fi
}

cleanup() {
  echo "[$(date -u +%FT%TZ)] Shutting down Pocket Homelab services..." >> "$LOGS_DIR/watchdog.log"
  for svc in "${SERVICES[@]}"; do
    stop_service "$svc"
  done
  stop_go2rtc
  if command -v termux-wake-unlock >/dev/null 2>&1; then
    termux-wake-unlock || true
  fi
  if [ -f "$PID_FILE" ]; then
    current_pid="$(tr -d '[:space:]' < "$PID_FILE" 2>/dev/null || true)"
    if [ "$current_pid" = "$$" ]; then
      rm -f "$PID_FILE"
    fi
  fi
  exit 0
}

trap cleanup INT TERM

# ---------------------------------------------------------------------------
# Startup: honor persisted Battery Guard action before launching Services
# ---------------------------------------------------------------------------
if [ "$MANUAL_START" -eq 1 ]; then
  INITIAL_ACTION="normal"
else
  INITIAL_ACTION="$(compute_guard_action)"
fi
enforce_guard_action "$INITIAL_ACTION"

for svc in "${SERVICES[@]}"; do
  if allowed_service "$svc" "$INITIAL_ACTION"; then
    start_service "$svc"
  fi
done

if [ "$INITIAL_ACTION" = "normal" ]; then
  wait_for_go2rtc_config
  if [ -f "$DATA_DIR/go2rtc.yaml" ]; then
    if go2rtc_available; then
      start_go2rtc
    else
      echo "[$(date -u +%FT%TZ)] go2rtc binary not executable; skipping go2rtc supervision." >> "$LOGS_DIR/watchdog.log"
    fi
  fi
fi

echo "Pocket Homelab watchdog active. Dashboard listening on http://${DASHBOARD_HOST}:${DASHBOARD_PORT}"

while true; do
  sleep "$WATCHDOG_INTERVAL_SECONDS"
  GUARD_ACTION="$(compute_guard_action)"
  enforce_guard_action "$GUARD_ACTION"

  for svc in "${SERVICES[@]}"; do
    if ! allowed_service "$svc" "$GUARD_ACTION"; then
      continue
    fi
    pid="${PIDS[$svc]:-}"
    port="${PORTS[$svc]}"
    logfile="$LOGS_DIR/${svc}.log"
    rotate_log_if_needed "$logfile"

    if [ -z "$pid" ] || ! kill -0 "$pid" 2>/dev/null; then
      echo "[$(date -u +%FT%TZ)] Service $svc exited unexpectedly; restarting..." >> "$LOGS_DIR/watchdog.log"
      start_service "$svc"
      continue
    fi

    if command -v curl >/dev/null 2>&1; then
      if ! curl -fsS --max-time 4 "http://127.0.0.1:${port}/health" >/dev/null 2>&1; then
        echo "[$(date -u +%FT%TZ)] Health probe failed for $svc (pid=$pid); escalating SIGTERM -> SIGKILL then restarting..." >> "$LOGS_DIR/watchdog.log"
        stop_pid "$pid" 3
        start_service "$svc"
      fi
    fi
  done

  supervise_go2rtc "$GUARD_ACTION"
done
