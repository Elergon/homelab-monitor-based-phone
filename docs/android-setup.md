# Samsung Galaxy A51 (`SM-A515F`) — Android, One UI & Termux Setup Runbook

This runbook prepares a dedicated **Samsung Galaxy A51 (SM-A515F, 8 GB RAM, 128 GB UFS 2.1)** to operate reliably 24/7 as the **Primary Host** inside its hard case on raw Wi-Fi and wall power.

---

## 1. Mandatory Samsung One UI Guardrails

Perform these settings once on the Galaxy A51 before deploying services:

1. **Disable RAM Plus (Critical for UFS Flash Lifespan):**
   - Open *Settings → Battery and device care → Memory → RAM Plus*.
   - Switch **RAM Plus OFF** (or set to the lowest `2 GB` tier if your One UI build hides the OFF toggle) and reboot.
2. **Protect Battery for 24/7 Charging (Hard Case Thermal Hygiene):**
   - Open *Settings → Battery and device care → Battery → More battery settings*.
   - Enable **Protect battery** (caps charge at `85%` to prevent battery swelling).
   - Disable **Fast charging** and plug into a cool `5W–10W` USB charger.
3. **Prevent Android From Killing Background Services:**
   - Open *Settings → Battery and device care → Battery → Background usage limits* → disable **Put unused apps to sleep**.
   - Open *Settings → Battery and device care → Auto optimization* → disable **Auto restart**.
   - Set Battery mode to **Unrestricted** (*App info → Battery → Unrestricted*) for:
     - `Termux`
     - `Termux:Boot`
     - `Termux:API`
     - `Chrome` / `Brave` (PWA host browser)
     - `Tailscale`
     - `PhoneShare Hub`
4. **Unattended Reboot Auto-Start:**
   - Set Lock Screen to **Swipe** or **None** (*Settings → Lock screen → Screen lock type*). Android Direct Boot delays `Termux:Boot` until first unlock if a PIN/pattern lock is active.

---

## 2. Install Matching Termux Suite (F-Droid Only)

> **Important:** Install all three apps from **F-Droid** (never mix Google Play Store and F-Droid builds — mismatched APK signatures break `Termux:API` and `Termux:Boot`).

1. Install **Termux** from F-Droid.
2. Install **Termux:Boot** from F-Droid — open it **once** and close it so Android registers its `BOOT_COMPLETED` receiver.
3. Install **Termux:API** from F-Droid — grant notification and Wi-Fi location permissions if prompted.

---

## 3. One-Time ADB Grant (Direct Dashboard Screen Timeout Control)

To let **`services/sys-monitor`** adjust **Screen Timeout** (`1m / 2m / 5m / 10m`) and trigger the **`+10 min` Keep Awake Window** directly from the **Dashboard**, enable USB Debugging once, connect the A51 to a PC, accept the USB debugging prompt on the phone screen, and run:

```sh
adb devices
adb shell pm grant com.termux android.permission.WRITE_SECURE_SETTINGS
```

Verify inside Termux on the A51:

```sh
settings get system screen_off_timeout
```

It should print the current screen timeout in milliseconds (for example `120000` for 2 minutes).

---

## 4. Network & Remote Access Setup

1. **Router Static DHCP Reservation:**
   - In your home router admin page, bind the Galaxy A51 Wi-Fi MAC address to a fixed LAN IP (e.g., `192.168.1.20` — keep your real IP only in your local ignored `.env`).
2. **Tailscale Mesh VPN:**
   - Install **Tailscale** on the **Primary Host** (Galaxy A51), **Intermittent Host** (Linux Mint Media Laptop), **Worker Host** (Main PC), and **Client**s (Note 20, Tablet).
   - Enable *Always-on* / Unrestricted battery for Tailscale on the A51.
3. **Android 11–13+ SELinux Netlink Note:**
   - Unrooted Termux blocks `ip addr`, `ip neigh`, and `/proc/net/arp` (`Cannot bind netlink socket: Permission denied`).
   - All scripts and `services/net-monitor` in this repository avoid netlink completely (using Python UDP route sockets, `termux-wifi-connectioninfo`, `ifconfig`, and active **LAN Sweep** via `nmap -sn` / async probes).

---

## 5. Bootstrap & Start 24/7 Services on Galaxy A51

Inside Termux on the Galaxy A51:

```sh
git clone https://github.com/Elergon/homelab-monitor-based-phone.git ~/homelab-monitor-based-phone
cd ~/homelab-monitor-based-phone
cp .env.example .env
nano .env   # Fill in API_BEARER_TOKEN, local camera credentials, Wi-Fi QR, etc.
bash scripts/bootstrap-termux.sh
bash scripts/watchdog.sh
```

`scripts/bootstrap-termux.sh` also installs `~/.termux/boot/start-homelab.sh` so the A51 acquires `termux-wake-lock` and restarts `scripts/watchdog.sh` automatically after any power loss or reboot.

---

## 6. Post-Deploy Verification Checklist (Pre-Flight & Soak Test)

Run these checks directly on the A51 after starting `watchdog.sh`:

1. **RAM Budget (`< 4 GB` total on 8 GB RAM):**
   ```sh
   free -h
   ```
2. **All Services Healthy:**
   ```sh
   curl -s http://127.0.0.1:8000/api/health
   ```
3. **Thermal Guard Reading:**
   ```sh
   termux-battery-status
   ```
4. **Dashboard PWA on A51 & LAN Client:**
   - Open `http://<a51-lan-ip>:8000` in Chrome/Brave on the A51 and tap **Add to Home Screen** for fullscreen standalone **Sleep Layout**.
   - Test **Screen Timeout** + **`+10 min` Keep Awake Window** in `Phone & Settings`.
   - Test a 1-minute **Timer** with the screen locked/off to verify Termux audio + notification delivery.
   - Verify live **Camera Feed** loads in `<5s` on **Sub-Stream**.
   - Reboot the Galaxy A51 and confirm `Termux:Boot` brings all **Service**s back online unattended.
