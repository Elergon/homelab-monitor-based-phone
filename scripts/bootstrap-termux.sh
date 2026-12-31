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

echo "[2/7] Creating persistent runtime directories..."
mkdir -p "$DATA_DIR" "$DATA_DIR/snapshots" "$LOGS_DIR" "$CACHE_DIR/cctv" "$CACHE_DIR/temp"

echo "[3/7] Installing Termux base packages (when running inside Termux)..."
if [ -n "${TERMUX_VERSION:-}" ] && command -v pkg >/dev/null 2>&1; then
  pkg update -y
  pkg install -y python nodejs-lts nmap curl git openssl-tool termux-api sqlite rsync jq tmux openssh || true
else
  echo "Non-Termux shell detected — skipping pkg install."
fi

echo "[4/7] Setting up Python virtual environment & isolated service dependencies..."
if [ ! -d ".venv" ]; then
  python3 -m venv --system-site-packages .venv
fi
# shellcheck disable=SC1091
source .venv/bin/activate
python3 -m pip install --upgrade pip wheel setuptools >/dev/null 2>&1 || true

# On Termux ARM64 (e.g. Python 3.14 aarch64-linux-android), PyPI may lack a prebuilt pydantic-core
# wheel and pip's isolated maturin build fails. Build once using Termux's native rust + maturin,
# cache the wheel in ~/.cache/wheels/, and reclaim ~640 MB of compiler packages afterwards.
if [ -n "${TERMUX_VERSION:-}" ] && ! python3 -c "import pydantic_core" >/dev/null 2>&1; then
  WHEEL_CACHE="$HOME/.cache/wheels"
  mkdir -p "$WHEEL_CACHE"
  if ls "$WHEEL_CACHE"/pydantic_core-*.whl >/dev/null 2>&1; then
    echo "  Installing cached pydantic-core wheel from $WHEEL_CACHE..."
    pip install "$WHEEL_CACHE"/pydantic_core-*.whl
  else
    echo "  Building pydantic-core wheel for Termux ARM64 (capped at 3 jobs for thermal safety)..."
    pkg install -y rust maturin binutils
    BUILD_DIR="$HOME/.cache/pydantic-core-build"
    rm -rf "$BUILD_DIR"
    mkdir -p "$BUILD_DIR"
    SDIST_URL="$(curl -fsSL https://pypi.org/pypi/pydantic-core/2.50.5/json | jq -r '.urls[] | select(.packagetype=="sdist") | .url' | head -n 1)"
    curl -fsSL "$SDIST_URL" -o "$BUILD_DIR/pydantic_core.tar.gz"
    tar -xzf "$BUILD_DIR/pydantic_core.tar.gz" -C "$BUILD_DIR"
    SRC_DIR="$(find "$BUILD_DIR" -maxdepth 1 -type d -name 'pydantic_core-*' | head -n 1)"
    (
      cd "$SRC_DIR"
      CARGO_BUILD_JOBS=3 ANDROID_API_LEVEL=24 RUSTFLAGS="-C target-feature=-crt-static" \
        maturin build --release --interpreter "$REPO_ROOT/.venv/bin/python" --out "$WHEEL_CACHE"
    )
    pip install "$WHEEL_CACHE"/pydantic_core-*.whl
    rm -rf "$BUILD_DIR" "$HOME/.cargo"
    pkg uninstall -y rust maturin || true
    apt-get autoremove -y || true
    apt-get clean || true
  fi
fi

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
pgrep -x sshd >/dev/null 2>&1 || sshd
cd "$REPO_ROOT"
# Automatically bring the Dashboard onto the phone screen once Gateway (:8000) responds
(
  for i in 1 2 3 4 5 6 7 8 9 10 11 12 13 14 15 16 17 18 19 20; do
    if curl -fsS --max-time 2 http://127.0.0.1:8000/health >/dev/null 2>&1; then
      am start -a android.intent.action.VIEW -d "http://localhost:8000" >/dev/null 2>&1 || true
      break
    fi
    sleep 2
  done
) &
exec bash "$REPO_ROOT/scripts/watchdog.sh" >> "$LOGS_DIR/boot.log" 2>&1
EOF
  chmod +x "$HOME/.termux/boot/start-homelab.sh"
  echo "  Installed ~/.termux/boot/start-homelab.sh"

  chmod +x "$REPO_ROOT/scripts/homelab.sh" "$REPO_ROOT/scripts/tutorial.sh" "$REPO_ROOT/scripts/watchdog.sh" 2>/dev/null || true
  bash "$REPO_ROOT/scripts/homelab.sh" install-shortcuts || true

  if settings get system screen_off_timeout >/dev/null 2>&1; then
    echo "  [OK] Android screen_off_timeout readable."
  else
    echo "  [INFO] Grant WRITE_SECURE_SETTINGS via ADB for direct Dashboard Screen Timeout control:"
    echo "         adb shell pm grant com.termux android.permission.WRITE_SECURE_SETTINGS"
  fi
fi

echo "Bootstrap complete. Start all services with: homelab start  (or bash scripts/homelab.sh start)"
