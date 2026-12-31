#!/usr/bin/env bash
# ==============================================================================
# Pocket Homelab — Interactive In-Code Cold-Start Tutorial (`homelab tutorial`)
# ==============================================================================
# Run directly in Termux on your Samsung Galaxy A51 with ZERO PC or AI help.
# Checks live service health automatically and walks you step-by-step through
# cold startup, fullscreen PWA install, CCTV setup, and Battery Guard recovery.
# ==============================================================================

set -euo pipefail

REPO_ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
cd "$REPO_ROOT"

DASHBOARD_PORT="${DASHBOARD_PORT:-8000}"

print_step() {
  echo ""
  echo "------------------------------------------------------------"
  echo "  STEP $1: $2"
  echo "------------------------------------------------------------"
}

check_health() {
  curl -fsS --max-time 2 "http://127.0.0.1:${DASHBOARD_PORT}/health" >/dev/null 2>&1
}

echo "============================================================"
echo "  POCKET HOMELAB — COLD-START & RECOVERY TUTORIAL"
echo "  (Self-contained guide — no PC or AI assistant needed)"
echo "============================================================"

print_step "1/6" "Cold Startup After Phone Power-Off or Reboot"
echo "  Normally, Termux:Boot starts everything automatically after a reboot."
echo "  If you ever need to start everything manually from cold power-on:"
echo "    Option A (1-Tap): Tap 'Start Homelab' on your Termux:Widget home widget."
echo "    Option B (Termux): Open Termux and run:"
echo "        homelab start"
echo ""
if check_health; then
  echo "  [LIVE CHECK: PASS] Dashboard Gateway :${DASHBOARD_PORT} is ONLINE right now!"
else
  echo "  [LIVE CHECK: OFF]  Dashboard Gateway is not running yet."
  if [ -t 0 ]; then
    read -r -p "  Start Pocket Homelab now? [Y/n] " ans
    if [ "${ans:-Y}" = "Y" ] || [ "${ans:-Y}" = "y" ] || [ -z "${ans:-}" ]; then
      bash "$REPO_ROOT/scripts/homelab.sh" start
    fi
  fi
fi

print_step "2/6" "Verify All 7 Services + go2rtc"
bash "$REPO_ROOT/scripts/homelab.sh" status

print_step "3/6" "Open Fullscreen Skylight Dashboard (Hide Chrome Bars)"
echo "  1. Open http://localhost:${DASHBOARD_PORT} in Chrome on the A51."
echo "  2. Tap Chrome's top-right 3-dot menu (⋮) -> 'Add to Home screen' -> 'Install'."
echo "  3. Launch the new 'Pocket Homelab' icon for a true frameless Sleep Layout!"
echo "  4. Inside Dashboard -> Settings -> Theme, pick Burrow Obsidian or True OLED Void."

print_step "4/6" "Unlock Write Controls (Alarms, Timers, Backups, Settings)"
echo "  Viewing the Dashboard is open on your LAN, while editing needs your Bearer token:"
echo "  1. Run:  homelab token"
echo "  2. Tap the Lock icon in the Dashboard top ribbon -> paste token -> Save & Verify."

print_step "5/6" "Connect & Troubleshoot Your Local IP Camera (CCTV)"
echo "  1. Edit your private local config (never committed to Git):"
echo "       nano ~/homelab-monitor-based-phone/.env"
echo "  2. Set:"
echo "       CAMERA_ADAPTER=xiongmai_dvrip"
echo "       CAMERA_HOST=<your-camera-lan-ip>"
echo "       CAMERA_USERNAME=admin"
echo "       CAMERA_PASSWORD=<your-icsee-device-password>"
echo "  3. Run the live protocol & stream tester:"
echo "       homelab test-cctv --test-go2rtc"
echo "  4. Once it prints [READY], restart services:"
echo "       homelab restart"

print_step "6/6" "3-Tier Phone Battery Guard (65% / 50% / 40%) & Recovery"
echo "  Your A51 protects itself automatically when unplugged / discharging:"
echo "    * Below 65% : Sends alert (if configured) + stops CCTV, go2rtc, Net & Backup."
echo "    * At <= 50% : Sends alert + stops ALL services & locks auto-restart."
echo "    * At <= 40% : Sends urgent SOS + attempts phone shutdown (or stays idle with"
echo "                  all services OFF until you manually start it back up)."
echo ""
echo "  How to recover after a Battery Guard shutdown:"
echo "    1. Plug your Galaxy A51 back into its 5W-10W charger."
echo "    2. Tap 'Start Homelab' on your home screen (or run: homelab start)."
echo "       This clears the battery lockout and brings every app back online!"
echo ""
echo "  Want Telegram / Discord / ntfy / Webhook alerts later?"
echo "    Open Dashboard -> Settings -> Battery Guard & Notification Channels."
echo ""
echo "============================================================"
echo "  Tutorial complete! Full handbook: docs/COLD-START-TUTORIAL.md"
echo "============================================================"
