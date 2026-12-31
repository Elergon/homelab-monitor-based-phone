# Pocket Homelab — Cold-Start & Zero-Help Owner's Handbook

> **Purpose:** Everything you need to cold-start, operate, troubleshoot, and recover your **Samsung Galaxy A51** Pocket Homelab **completely on your own** — with zero PC and zero AI assistant needed.
> You can also view an interactive, live-checking version of this guide directly inside the Dashboard at **`/guide`** (the **Guide** icon in the left rail) or inside Termux by running **`homelab tutorial`**.

---

## 1. Cold Startup (Phone Powered Off → Everything Running in 1 Tap)

### Automatic Boot (`Termux:Boot`)
When you power on or reboot your Galaxy A51 (with Lock Screen set to **Swipe / None**):
1. Wait ~20–30 seconds after Android finishes booting.
2. `Termux:Boot` automatically runs `~/.termux/boot/start-homelab.sh`:
   - Acquires `termux-wake-lock` so Android does not suspend services.
   - Starts `sshd` (optional remote maintenance).
   - Launches `scripts/watchdog.sh` which starts all **7 isolated services** (`:8000`–`:8006`) + **`go2rtc` (`:1984`)**.
   - Automatically opens the **Skylight Burrow Dashboard** (`http://localhost:8000`) on your phone screen!

### 1-Touch Manual Cold Start (If Auto-Boot Didn't Run or After Battery Shutdown)
You have **two effortless ways** to start every app and service on your own:

1. **1-Tap Home Screen Widget (`Termux:Widget`):**
   - Long-press an empty spot on your Galaxy A51 Home Screen → **Widgets** → **Termux:Widget**.
   - Tap **`Start Homelab.sh`** — clears any Battery Guard lock, cleans up stale/crashed processes, starts all 7 services + `go2rtc`, waits until `:8000` is ready, and opens the Dashboard!
   - Companion 1-tap buttons are also installed automatically:
     - `Stop Homelab.sh` — clean shutdown of all services
     - `Restart Homelab.sh` — full reset
     - `Open Dashboard.sh` — jump straight to the UI
     - `Homelab Status.sh` — live health printout
     - `Homelab Tutorial.sh` — launches the interactive terminal walkthrough
2. **1-Command Termux CLI:**
   Open the **Termux** app and type:
   ```sh
   homelab start
   ```

---

## 2. Make the Dashboard True Fullscreen (No Chrome Bars)

To give the **Skylight Burrow Sleep Layout** 100% of your Galaxy A51 AMOLED display:
1. Open **`http://localhost:8000`** in Chrome on the A51.
2. Tap Chrome's **`⋮`** menu → **Add to Home screen** → **Install app**.
3. Open the installed **Pocket Homelab** app icon on your Home Screen.
4. Rotate the phone horizontally on your dock — all your **Apps & Services**, **Today's Date/Clock/Agenda**, and **CCTV Mini-Monitor** fit on screen cleanly without scrolling.

> **OLED Burn-In Care:** In **Phone & Settings → Appearance & OLED**, you can switch between **Skylight Burrow Obsidian** (default), **True OLED Void** (pure `#000000` pixel-off canvas), and **Skylight Warm Slate**, and keep **OLED Pixel Shift** enabled.

---

## 3. Unlock Write Controls (Alarms, Timers, Service Registry, Backups)

Viewing the Dashboard works immediately without a password on your LAN/Tailscale. To save settings or add alarms/services:
1. In Termux, print your private local Bearer token:
   ```sh
   homelab token
   ```
2. Copy the token, tap the **Lock** icon in the Dashboard top ribbon, paste it, and tap **Save & Verify**.

---

## 4. CCTV Setup & Troubleshooting (Step-by-Step)

If your camera is still in `mock` mode or showing offline/reconnecting:

1. **Test from PC or A51 first:**
   ```sh
   # From Termux on A51 (or python3 scripts/test-cctv.py on PC)
   homelab test-cctv --host <camera-lan-ip> --user admin --password "<device-password>" --test-go2rtc
   ```
2. **Read the diagnostic output:**
   - `DVRIP :34567 OPEN` + `Login: PASS` + `Live HTTP fMP4: PASS` → **Ready!**
   - `DVRIP Ret=205` → Wrong camera password. Open the **iCSee** app → *Settings → Security / Modify Password* to check or set the local device password.
   - `DVRIP CLOSED` → Check camera power / Wi-Fi and verify the camera IP in **Services & Network → LAN Sweep**.
3. **Apply to A51 private `.env` (never committed to Git):**
   ```sh
   nano ~/homelab-monitor-based-phone/.env
   ```
   Update these lines:
   ```dotenv
   CAMERA_ADAPTER=xiongmai_dvrip
   CAMERA_HOST=<your-camera-lan-ip>
   CAMERA_USERNAME=admin
   CAMERA_PASSWORD=<your-icsee-device-password>
   ```
4. **Restart and verify:**
   ```sh
   homelab restart
   ```
   Open the **CCTV** tab → check the **Live Diagnostics** card (`go2rtc :1984`, `DVRIP`, `RTSP`, `Auth`) and switch between `Auto (WebRTC)` / `Stream (fMP4)` / `MJPEG` / `Snapshot` and `Sub-Stream` / `Main Stream`.

---

## 5. 3-Tier Phone Battery Guard (`65%` / `50%` / `40%`) & Recovery

Your Galaxy A51 monitors its own battery whenever it is unplugged/discharging (phone-only — it never touches your PC or Linux Mint Media Laptop):

| Battery Level (Discharging) | Tier | Automatic Action |
| :---: | :--- | :--- |
| **`< 65%`** | **Tier 1 — Shed Non-Essential** | Sends alert on configured channel(s) + stops `cctv-bridge`, `go2rtc`, `net-monitor`, and `backup-sync`. Keeps `dashboard`, `sys-monitor`, `clock-service`, and `service-registry` running. |
| **`<= 50%`** | **Tier 2 — Stop All Services** | Sends alert + cleanly stops **ALL 7 services + `go2rtc`** and locks `manual_start_required=true` so watchdog will not drain battery restarting them. |
| **`<= 40%`** | **Tier 3 — Phone Shutdown / Deep Lock** | Sends urgent SOS alert + stops all services + releases wake-lock + attempts phone power-off (`svc power shutdown` / `reboot -p` if permitted; on unrooted Android, gracefully stays powered on with **all services OFF** and locked). |

### Recovering After a Battery Guard Shutdown
1. Plug the Galaxy A51 back into its cool `5W–10W` charger.
2. Tap **`Start Homelab.sh`** on your Home Screen widget (or run `homelab start` in Termux).
   - This clears the `manual_start_required` lock and restores all services cleanly.

### Configuring Optional Alerts (Telegram / Discord / ntfy / Webhook)
All external notification channels start **OFF / unset by default**. Whenever you're ready:
1. Open **Phone & Settings → Battery Guard & Notification Channels**.
2. Enable **Telegram** (enter Bot Token + Chat ID), **Discord** (Webhook URL), **ntfy** (Topic), or **Generic Webhook** (WhatsApp bridge / n8n / Gotify).
3. Tap **Save Battery Guard** → tap **Test Notification** to verify delivery.

---

## 6. Quick Command Reference

| Command | What It Does |
| :--- | :--- |
| `homelab start` | Clear battery lock, start all 7 services + `go2rtc`, open Dashboard |
| `homelab stop` | Cleanly stop all services, `go2rtc`, and watchdog |
| `homelab restart` | Clean stop + start |
| `homelab status` | Show live health of all services, `go2rtc`, RAM, battery & LAN URL |
| `homelab open` | Launch Dashboard on A51 screen |
| `homelab token` | Print local `API_BEARER_TOKEN` |
| `homelab test-cctv --test-go2rtc` | Troubleshoot IP camera DVRIP/RTSP/go2rtc live stream |
| `homelab tutorial` | Run interactive Cold-Start Tutorial in Termux |
| `homelab install-shortcuts` | Re-create `homelab` CLI symlink & `~/.shortcuts/` Termux:Widget buttons |
