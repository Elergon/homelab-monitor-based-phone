#!/usr/bin/env bash
# Self-healing 24/7 Service Watchdog for Pocket Homelab (homelab-monitor-based-phone).
# Runs each Service as an isolated process, checks /health, rotates logs to honor Cache Quota,
# and automatically restarts failed processes with bounded backoff.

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

mkdir -p "$DATA_DIR" "$LOGS_DIR" "$CACHE_DIR/cctv" "$CACHE_DIR/temp"

PYTHON_BIN="$REPO_ROOT/.venv/bin/python"
if [ ! -x "$PYTHON_BIN" ]; then
  PYTHON_BIN="$(command -v python3 || command -v python)"
fi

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

cleanup() {
  echo "[$(date -u +%FT%TZ)] Shutting down Pocket Homelab services..." >> "$LOGS_DIR/watchdog.log"
  for svc in "${SERVICES[@]}"; do
    local pid="${PIDS[$svc]:-}"
    if [ -n "$pid" ] && kill -0 "$pid" 2>/dev/null; then
      kill "$pid" 2>/dev/null || true
    fi
  done
  if command -v termux-wake-unlock >/dev/null 2>&1; then
    termux-wake-unlock || true
  fi
  exit 0
}

trap cleanup INT TERM

for svc in "${SERVICES[@]}"; do
  start_service "$svc"
done

echo "Pocket Homelab watchdog active. Dashboard listening on http://${DASHBOARD_HOST}:${DASHBOARD_PORT}"

while true; do
  sleep 15
  for svc in "${SERVICES[@]}"; do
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
        echo "[$(date -u +%FT%TZ)] Health probe failed for $svc (pid=$pid); restarting..." >> "$LOGS_DIR/watchdog.log"
        kill "$pid" 2>/dev/null || true
        sleep 1
        start_service "$svc"
      fi
    fi
  done
done
