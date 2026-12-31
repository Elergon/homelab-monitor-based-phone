#!/usr/bin/env bash
# ==============================================================================
# Pocket Homelab — 1-Touch Cold-Startup & Service Control CLI (`homelab`)
# ==============================================================================
# Designed so you can cold-start, stop, restart, inspect, or troubleshoot EVERY
# Pocket Homelab service on your Samsung Galaxy A51 with ZERO PC or AI help.
#
# Usage:
#   bash scripts/homelab.sh start             # Clear battery lock + start ALL services + open Dashboard
#   bash scripts/homelab.sh stop              # Cleanly stop all services + go2rtc + watchdog
#   bash scripts/homelab.sh restart           # Full clean restart
#   bash scripts/homelab.sh status            # Live status of all 7 services, go2rtc, RAM, battery & URL
#   bash scripts/homelab.sh open              # Open Dashboard on the phone screen
#   bash scripts/homelab.sh token             # Display your local Bearer token (for Dashboard unlock)
#   bash scripts/homelab.sh test-cctv         # Run CCTV protocol & live stream troubleshooter
#   bash scripts/homelab.sh tutorial          # Launch interactive Cold-Start Tutorial
#   bash scripts/homelab.sh install-shortcuts # Install `homelab` command + 1-tap Termux:Widget buttons
# ==============================================================================

set -euo pipefail

SCRIPT_PATH="${BASH_SOURCE[0]}"
while [ -L "$SCRIPT_PATH" ]; do
  LINK_DIR="$(cd -P "$(dirname "$SCRIPT_PATH")" && pwd)"
  SCRIPT_PATH="$(readlink "$SCRIPT_PATH")"
  case "$SCRIPT_PATH" in
    /*) ;;
    *) SCRIPT_PATH="$LINK_DIR/$SCRIPT_PATH" ;;
  esac
done
REPO_ROOT="$(cd -P "$(dirname "$SCRIPT_PATH")/.." && pwd)"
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
DASHBOARD_PORT="${DASHBOARD_PORT:-8000}"
TMUX_SESSION="${HOMELAB_TMUX_SESSION:-homelab}"
PYTHON_BIN="$REPO_ROOT/.venv/bin/python"
[ -x "$PYTHON_BIN" ] || PYTHON_BIN="$(command -v python3 || command -v python)"

toast() {
  local msg="$1"
  echo "$msg"
  if command -v termux-toast >/dev/null 2>&1; then
    termux-toast -g bottom "$msg" >/dev/null 2>&1 || true
  fi
}

detect_lan_ip() {
  "$PYTHON_BIN" - << 'PY' 2>/dev/null || echo "127.0.0.1"
import socket
s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
try:
    s.connect(("8.8.8.8", 53))
    print(s.getsockname()[0])
except Exception:
    print("127.0.0.1")
finally:
    s.close()
PY
}

clear_battery_lock() {
  mkdir -p "$DATA_DIR"
  printf 'normal\n' > "$DATA_DIR/battery_guard.action"
  if [ -f "$DATA_DIR/battery_guard_state.json" ]; then
    "$PYTHON_BIN" - "$DATA_DIR/battery_guard_state.json" << 'PY' 2>/dev/null || true
import json, os, sys
path = sys.argv[1]
try:
    data = json.loads(open(path, encoding="utf-8").read())
    data["manual_start_required"] = False
    data["current_tier"] = "normal"
    tmp = f"{path}.tmp.{os.getpid()}"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(data, f, indent=2)
        f.flush()
        os.fsync(f.fileno())
    os.replace(tmp, path)
except Exception:
    pass
PY
  fi
}

open_dashboard() {
  local url="http://localhost:${DASHBOARD_PORT}"
  if command -v am >/dev/null 2>&1; then
    am start -a android.intent.action.VIEW -d "$url" >/dev/null 2>&1 || true
  elif command -v termux-open-url >/dev/null 2>&1; then
    termux-open-url "$url" >/dev/null 2>&1 || true
  fi
  echo "Dashboard URL: $url (LAN: http://$(detect_lan_ip):${DASHBOARD_PORT})"
}

cmd_start() {
  toast "Starting Pocket Homelab..."
  mkdir -p "$DATA_DIR" "$LOGS_DIR"
  clear_battery_lock

  if command -v termux-wake-lock >/dev/null 2>&1; then
    termux-wake-lock >/dev/null 2>&1 || true
  fi
  if command -v sshd >/dev/null 2>&1; then
    pgrep -x sshd >/dev/null 2>&1 || sshd >/dev/null 2>&1 || true
  fi

  if command -v tmux >/dev/null 2>&1; then
    if tmux has-session -t "$TMUX_SESSION" 2>/dev/null; then
      echo "Restarting existing tmux session '$TMUX_SESSION' cleanly..."
      tmux kill-session -t "$TMUX_SESSION" 2>/dev/null || true
      sleep 1
    fi
    tmux new-session -d -s "$TMUX_SESSION" "cd '$REPO_ROOT' && exec bash scripts/watchdog.sh --manual-start"
  else
    nohup bash "$REPO_ROOT/scripts/watchdog.sh" --manual-start >> "$LOGS_DIR/watchdog.log" 2>&1 &
  fi

  echo "Waiting for Dashboard Gateway (:${DASHBOARD_PORT}) to come online..."
  local ready=0
  for _ in $(seq 1 25); do
    if curl -fsS --max-time 2 "http://127.0.0.1:${DASHBOARD_PORT}/health" >/dev/null 2>&1; then
      ready=1
      break
    fi
    sleep 1
  done

  if [ "$ready" -eq 1 ]; then
    toast "Pocket Homelab ONLINE at http://$(detect_lan_ip):${DASHBOARD_PORT}"
    if [ "${HOMELAB_NO_OPEN:-0}" != "1" ]; then
      open_dashboard
    fi
  else
    toast "Pocket Homelab started, still warming up. Run: homelab status"
  fi
}

cmd_stop() {
  toast "Stopping Pocket Homelab services..."
  if [ -f "$DATA_DIR/watchdog.pid" ]; then
    local wpid
    wpid="$(cat "$DATA_DIR/watchdog.pid" 2>/dev/null || true)"
    if [ -n "$wpid" ] && kill -0 "$wpid" 2>/dev/null; then
      kill "$wpid" 2>/dev/null || true
      sleep 1
    fi
    rm -f "$DATA_DIR/watchdog.pid"
  fi
  if command -v tmux >/dev/null 2>&1 && tmux has-session -t "$TMUX_SESSION" 2>/dev/null; then
    tmux kill-session -t "$TMUX_SESSION" 2>/dev/null || true
  fi
  pkill -f "uvicorn app:app --host" 2>/dev/null || true
  pkill -f "go2rtc -c " 2>/dev/null || true
  if command -v termux-wake-unlock >/dev/null 2>&1; then
    termux-wake-unlock >/dev/null 2>&1 || true
  fi
  toast "Pocket Homelab stopped cleanly."
}

cmd_status() {
  local lan_ip
  lan_ip="$(detect_lan_ip)"
  echo "============================================================"
  echo "  Pocket Homelab Status — http://${lan_ip}:${DASHBOARD_PORT}"
  echo "============================================================"
  for pair in \
    "dashboard:${DASHBOARD_PORT}:/health" \
    "sys-monitor:${SYS_MONITOR_PORT:-8001}:/health" \
    "service-registry:${SERVICE_REGISTRY_PORT:-8002}:/health" \
    "clock-service:${CLOCK_SERVICE_PORT:-8003}:/health" \
    "net-monitor:${NET_MONITOR_PORT:-8004}:/health" \
    "cctv-bridge:${CCTV_BRIDGE_PORT:-8005}:/health" \
    "backup-sync:${BACKUP_SYNC_PORT:-8006}:/health" \
    "go2rtc:${GO2RTC_PORT:-1984}:/api/streams"
  do
    IFS=: read -r name port path <<< "$pair"
    code="$(curl -s -o /dev/null -w "%{http_code}" --max-time 2 "http://127.0.0.1:${port}${path}" 2>/dev/null || echo "000")"
    if [ "$code" = "200" ]; then
      printf "  [OK]   %-18s :%s\n" "$name" "$port"
    else
      printf "  [DOWN] %-18s :%s (HTTP %s)\n" "$name" "$port" "$code"
    fi
  done

  if [ -f "$DATA_DIR/battery_guard.action" ]; then
    echo "  Battery Guard Action : $(cat "$DATA_DIR/battery_guard.action")"
  fi
  if command -v termux-battery-status >/dev/null 2>&1; then
    termux-battery-status 2>/dev/null | "$PYTHON_BIN" -c '
import json, sys
try:
    b = json.load(sys.stdin)
    print("  Phone Battery        :", str(b.get("percentage")) + "% |", str(b.get("temperature")) + "C |", b.get("plugged"), "(" + str(b.get("status")) + ")")
except Exception:
    pass
' || true
  fi
  if command -v free >/dev/null 2>&1; then
    free -h | awk '/^Mem:/ {printf "  Memory (RAM)         : %s used / %s total (%s available)\n", $3, $2, $7}'
  fi
  echo "============================================================"
}

cmd_token() {
  if [ -z "${API_BEARER_TOKEN:-}" ] || [ "$API_BEARER_TOKEN" = "CHANGE_ME_GENERATE_32_BYTE_RANDOM_TOKEN" ]; then
    echo "API_BEARER_TOKEN is not configured yet in $REPO_ROOT/.env."
    echo "Generate one with: python3 -c \"import secrets; print(secrets.token_urlsafe(32))\""
    return 1
  fi
  echo "Local API_BEARER_TOKEN (paste into Dashboard Lock modal):"
  echo "$API_BEARER_TOKEN"
}

cmd_install_shortcuts() {
  # 1. Install `homelab` command on PATH
  if [ -n "${PREFIX:-}" ] && [ -d "$PREFIX/bin" ]; then
    ln -sf "$REPO_ROOT/scripts/homelab.sh" "$PREFIX/bin/homelab"
    chmod +x "$REPO_ROOT/scripts/homelab.sh" "$REPO_ROOT/scripts/tutorial.sh"
    echo "[OK] Installed global Termux command: homelab"
  fi

  # 2. Create 1-tap Termux:Widget Home Screen shortcuts (~/.shortcuts/)
  mkdir -p "$HOME/.shortcuts" "$HOME/.shortcuts/tasks"

  cat > "$HOME/.shortcuts/Start Homelab.sh" <<EOF
#!/data/data/com.termux/files/usr/bin/bash
exec bash "$REPO_ROOT/scripts/homelab.sh" start
EOF

  cat > "$HOME/.shortcuts/Stop Homelab.sh" <<EOF
#!/data/data/com.termux/files/usr/bin/bash
exec bash "$REPO_ROOT/scripts/homelab.sh" stop
EOF

  cat > "$HOME/.shortcuts/Restart Homelab.sh" <<EOF
#!/data/data/com.termux/files/usr/bin/bash
exec bash "$REPO_ROOT/scripts/homelab.sh" restart
EOF

  cat > "$HOME/.shortcuts/Open Dashboard.sh" <<EOF
#!/data/data/com.termux/files/usr/bin/bash
exec bash "$REPO_ROOT/scripts/homelab.sh" open
EOF

  cat > "$HOME/.shortcuts/Homelab Status.sh" <<EOF
#!/data/data/com.termux/files/usr/bin/bash
bash "$REPO_ROOT/scripts/homelab.sh" status
echo ""
read -r -p "Press Enter to close..." _
EOF

  cat > "$HOME/.shortcuts/Homelab Tutorial.sh" <<EOF
#!/data/data/com.termux/files/usr/bin/bash
exec bash "$REPO_ROOT/scripts/tutorial.sh"
EOF

  chmod +x "$HOME/.shortcuts/"*.sh
  echo "[OK] Installed 1-tap Termux:Widget shortcuts in ~/.shortcuts/:"
  ls -1 "$HOME/.shortcuts/"*.sh
  echo ""
  echo "Tip: Long-press your Galaxy A51 Home Screen -> Widgets -> Termux:Widget"
  echo "     to add 1-tap 'Start Homelab', 'Stop Homelab', and 'Open Dashboard' buttons!"
}

case "${1:-help}" in
  start)             cmd_start ;;
  stop)              cmd_stop ;;
  restart)           cmd_stop; sleep 1; cmd_start ;;
  status)            cmd_status ;;
  open)              open_dashboard ;;
  token)             cmd_token ;;
  test-cctv)         shift; exec "$PYTHON_BIN" "$REPO_ROOT/scripts/test-cctv.py" "$@" ;;
  tutorial|guide)    exec bash "$REPO_ROOT/scripts/tutorial.sh" ;;
  install-shortcuts) cmd_install_shortcuts ;;
  *)
    cat << 'USAGE'
Pocket Homelab 1-Touch Control (`homelab`)

Commands:
  homelab start              Clear battery lock, start ALL services + go2rtc, open Dashboard
  homelab stop               Stop all services, go2rtc, and watchdog cleanly
  homelab restart            Full clean restart of all services
  homelab status             Live health check of all 7 services, go2rtc, battery & RAM
  homelab open               Open the Dashboard on your phone screen
  homelab token              Show your local API_BEARER_TOKEN for unlocking write controls
  homelab test-cctv          Troubleshoot CCTV camera ports, DVRIP login & live go2rtc stream
  homelab tutorial           Interactive step-by-step Cold-Start Tutorial (no PC help needed)
  homelab install-shortcuts  Install `homelab` CLI & 1-tap Termux:Widget Home Screen scripts
USAGE
    ;;
esac
