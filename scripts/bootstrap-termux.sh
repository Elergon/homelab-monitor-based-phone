#!/usr/bin/env bash
# Bootstrap Pocket Homelab (homelab-monitor-based-phone) on Samsung Galaxy A51 (Termux).
# Idempotent setup: installs dependencies, creates runtime directories, builds the offline PWA,
# and installs the Termux:Boot auto-start script.

set -euo pipefail

REPO_ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
cd "$REPO_ROOT"

echo "[1/7] Loading environment configuration..."
if [ ! -f ".env" ]; then
  cp .env.example .env
  echo "Created .env from .env.example. Edit .env to set API_BEARER_TOKEN and local targets before production use."
fi

# Safe .env sourcing (ignores comments & empty lines)
set -a
# shellcheck disable=SC1091
source .env
set +a

DATA_DIR="${DATA_DIR:-$REPO_ROOT/data}"
LOGS_DIR="${LOGS_DIR:-$REPO_ROOT/logs}"
CACHE_DIR="${CACHE_DIR:-$REPO_ROOT/caches}"

echo "[2/7] Creating persistent runtime directories..."
mkdir -p "$DATA_DIR" "$DATA_DIR/snapshots" "$LOGS_DIR" "$CACHE_DIR/cctv" "$CACHE_DIR/temp"

echo "[3/7] Installing Termux base packages (when running inside Termux)..."
if [ -n "${TERMUX_VERSION:-}" ] && command -v pkg >/dev/null 2>&1; then
  pkg update -y
  pkg install -y python nodejs-lts nmap curl git openssl-tool termux-api sqlite rsync || true
else
  echo "Non-Termux shell detected — skipping pkg install."
fi

echo "[4/7] Setting up Python virtual environment & isolated service dependencies..."
if [ ! -d ".venv" ]; then
  python3 -m venv .venv
fi
# shellcheck disable=SC1091
source .venv/bin/activate
python3 -m pip install --upgrade pip >/dev/null 2>&1 || true

for req in services/*/requirements.txt; do
  if [ -f "$req" ]; then
    echo "  Installing requirements from $req"
    pip install -r "$req"
  fi
done

echo "[5/7] Checking go2rtc native ARM64 binary..."
if ! command -v "${GO2RTC_BINARY:-go2rtc}" >/dev/null 2>&1; then
  ARCH="$(uname -m)"
  if [ "$ARCH" = "aarch64" ] || [ "$ARCH" = "arm64" ]; then
    mkdir -p "$HOME/.local/bin"
    GO2RTC_BIN="$HOME/.local/bin/go2rtc"
    echo "  Downloading go2rtc_linux_arm64 to $GO2RTC_BIN..."
    curl -fsSL "https://github.com/AlexxIT/go2rtc/releases/latest/download/go2rtc_linux_arm64" -o "$GO2RTC_BIN" || \
      echo "  [WARN] Could not auto-download go2rtc; install manually to PATH or set GO2RTC_BINARY in .env."
    chmod +x "$GO2RTC_BIN" 2>/dev/null || true
  else
    echo "  [INFO] go2rtc not found in PATH (arch=$ARCH). Install go2rtc to enable live WebRTC/MSE camera streaming."
  fi
fi

echo "[6/7] Building 100% offline Dashboard PWA bundle..."
if [ -f "services/dashboard/package.json" ] && command -v npm >/dev/null 2>&1; then
  (cd services/dashboard && npm install && npm run build)
else
  echo "  [WARN] npm or services/dashboard/package.json not found — skipping PWA build."
fi

echo "[7/7] Installing Termux:Boot entry and checking permissions..."
if [ -n "${TERMUX_VERSION:-}" ]; then
  mkdir -p "$HOME/.termux/boot"
  cat > "$HOME/.termux/boot/start-homelab.sh" <<EOF
#!/data/data/com.termux/files/usr/bin/sh
termux-wake-lock
cd "$REPO_ROOT"
exec bash "$REPO_ROOT/scripts/watchdog.sh" >> "$LOGS_DIR/boot.log" 2>&1
EOF
  chmod +x "$HOME/.termux/boot/start-homelab.sh"
  echo "  Installed ~/.termux/boot/start-homelab.sh"

  if settings get system screen_off_timeout >/dev/null 2>&1; then
    echo "  [OK] Android screen_off_timeout readable."
  else
    echo "  [INFO] Grant WRITE_SECURE_SETTINGS via ADB for direct Dashboard Screen Timeout control:"
    echo "         adb shell pm grant com.termux android.permission.WRITE_SECURE_SETTINGS"
  fi
fi

echo "Bootstrap complete. Start all services with: bash scripts/watchdog.sh"
