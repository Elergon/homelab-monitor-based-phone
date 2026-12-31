# Pocket Homelab (`homelab-monitor-based-phone`) — Master Architecture & Implementation Spec

> **Handoff Target:** Ready for `herdr` / autonomous coding agents.
> **Canonical Vocabulary:** Follow [GLOSSARY.md](./GLOSSARY.md) strictly across code, APIs, UI labels, and docs.
> **Hard Decisions:** See [docs/adr/](./docs/adr/) (`0001`–`0005`).
> **Security Rule:** This document and the Git repository MUST remain **100% free of credentials, personal emails, passwords, Wi-Fi secrets, API keys, and personal author metadata**. Hardware models and architecture details are safe to publish.

---

## 1. Vision & Core Principles

Build **`homelab-monitor-based-phone`** — a clean, smooth, **NetworkChuck "Skylight / The Burrow"-inspired** obsidian-dark web command center hosted on a dedicated **Samsung Galaxy A51** running 24/7.

- **Always-On Services, Sleep-Friendly Screen:** Background **Service**s run 24/7 with automatic watchdog self-recovery even when the A51 screen turns off after 1–2 minutes. The **Dashboard** controls the phone's actual **Screen Timeout** directly and offers a 1-tap **`+10 min` Keep Awake Window**.
- **Sleep Layout First (Horizontal) + Portrait Reflow:** Designed primarily for a docked horizontal phone (**Sleep Layout**) while reflowing cleanly to portrait and desktop monitors (`0.0.0.0` LAN + **Tailscale**).
- **Zero Bloat, Multi-Page Cleanliness:** Never cram everything onto one screen. Use 5 cleanly clustered, full-screen tabs (no cramped opaque bottom-sheet popups) with 100% offline-bundled UI assets (zero external CDNs).
- **Separated Services, Agent-First APIs:** Every capability runs as an independent **Service** under `services/` exposing `/health` and a clean REST + OpenAPI contract callable by the isolated **Home Agent**.
- **Atomic Persistence & Strict Resource Hygiene:** Every user setting, **Service Registry** entry, **Clock Alarm**, **Timer** deadline, and **Backup Schedule** persists atomically to disk across power/reboot cycles. Enforced **Cache Quota**s and **Thermal Guard** protect the A51 inside its hard case.

---

## 2. Hardware Inventory & Power Profiles

| Device | Role (Glossary) | Specs & Constraints | Availability & Power Profile |
| :--- | :--- | :--- | :--- |
| **Samsung Galaxy A51 (SM-A515F)** | **Primary Host** | Exynos 9611, **8 GB LPDDR4X RAM** (**RAM Plus OFF**), **128 GB UFS 2.1 ROM**. Charging port healthy. **Hard case stays ON** (thermal efficiency critical). **Raw Wi-Fi + charger only** (no USB Ethernet). | **24/7 Always-On** (sole 24/7 host). Set router DHCP static IP reservation. |
| **Linux Mint Media Laptop** | **Intermittent Host** | Intel Celeron N3710, 4 GB RAM, 500 GB internal HDD + 750 GB external HDD. Runs Samba, Immich, Syncthing, and self-hosted Docker apps. | **Intermittent** (`~17:00–00:00`, typical baseline `21:00`). Offline state is normal, not an error. |
| **Main PC** | **Worker Host** | Intel Xeon E3-1231 v3, 32 GB DDR3, dual monitors. | **Intermittent** (`~12:00–20:30`). Usually switched off at the wall outside active use due to house electrical flicker. Optional tucked-away **WoL** trigger. |
| **Samsung Note 20 & Tablet** | **Client**s | Daily phone & study/teaching tablet. | Access **Dashboard** via LAN `0.0.0.0` or **Tailscale**. |
| **Samsung Note 10 Lite** | Spare | Exynos 9810, 6 GB RAM. | Kept untouched as spare. |
| **Samsung Galaxy A7** | — | **Dead** (removed from inventory). | N/A |
| **Samsung Galaxy A8** | — | **Swollen battery — Retired immediately** (fire hazard; never plug in). | N/A |

### Explicit Scope Exclusions
- **Lock Sensors / Smart Switches:** Dropped completely (out of scope).
- **Local ~1B LLM on A51:** Dropped in favor of cloud inference via OpenCode Go (`DeepSeek V4.1 Flash`).
- **Proprietary APK Cracking/Repackaging:** Explicitly rejected (see [ADR-0002](./docs/adr/0002-lan-dvrip-bridge-over-app-modding.md)).

---

## 3. Repository Structure & GitHub Hygiene

Single monorepo named **`homelab-monitor-based-phone`** with strict per-service isolation:

```text
homelab-monitor-based-phone/
├── details.md                      # This master specification
├── GLOSSARY.md                     # Canonical domain vocabulary (pure domain terms)
├── docs/
│   ├── adr/                        # Architectural Decision Records (0001–0005)
│   └── android-setup.md            # Samsung One UI, Termux:Boot, ADB & Tailscale runbook
├── prompts/
│   └── cctv-setup-guide.md         # Reusable agent prompt so GitHub users can adapt any camera brand
├── scripts/
│   ├── bootstrap-termux.sh         # Installs Termux deps, prepares $DATA_DIR, installs supervisor
│   ├── watchdog.sh                 # Self-healing health supervisor + Termux:Boot entry
│   └── pre-commit-secret-check.sh  # Blocks credentials, private keys, emails, SSIDs, or tokens
├── services/
│   ├── dashboard/                  # React + Vite + Tailwind offline PWA + static gateway (0.0.0.0)
│   ├── cctv-bridge/                # Pluggable camera adapter (go2rtc ARM64 + python-dvr timeline)
│   ├── clock-service/              # Canonical Clock Alarms, Timers, Stopwatch + screen-off audio
│   ├── service-registry/           # Dynamic Big Service & External Service registry + Service Probes
│   ├── net-monitor/                # Home Wi-Fi QR, Connectivity Blackbox, LAN Sweep, Main PC WoL
│   ├── sys-monitor/                # A51 Battery/Temp/RAM/ROM, Thermal Guard, Cache Quota + Timeout API
│   ├── backup-sync/                # Portable Snapshot builder + Dashboard-configured target sync
│   └── home-hermes/                # Sandboxed Home Agent config, OpenAPI tool allowlist, OpenCode Go client
├── .env.example                    # Complete template with placeholder values only
└── .gitignore                      # Ignores .env, data/, logs/, caches/, *.apk, private keys
```

### Git & Privacy Rules
1. **Zero secrets in Git:** `.env`, `$DATA_DIR`, camera credentials, Wi-Fi passwords, Bearer tokens, Tailscale keys, Telegram tokens, and personal emails are strictly `.gitignore`d and blocked by `scripts/pre-commit-secret-check.sh`.
2. **Anonymized Git Author:** Configure repo-local git identity (e.g., `homelab-maintainer <noreply@users.noreply.github.com>`) so commits do not expose personal emails or names.
3. **Publishable Camera Guide:** Ship a pluggable camera adapter interface in `services/cctv-bridge/` with an Xiongmai/iCSee LAN reference adapter plus `prompts/cctv-setup-guide.md` containing full protocol-discovery instructions so other GitHub users can hand it to their AI agent to connect their own CCTV brand.

---

## 4. Target RAM & Thermal Budget (Galaxy A51 — 8 GB Physical RAM, RAM Plus OFF)

Keep active resident memory far below 6 GB so Android's OOM killer never evicts Termux and UFS flash avoids swap wear:

| Component | Target RSS RAM | Notes |
| :--- | :---: | :--- |
| Android OS + One UI + Chrome PWA | ~2.2–2.8 GB | OLED dark theme, no heavy blur/per-frame animations |
| `go2rtc` ARM64 native binary (1 camera **Sub-Stream**, no transcode) | ~25–45 MB | Zero FFmpeg software transcoding |
| `cctv-bridge` (`python-dvr` SD timeline + adapter API) | ~40–60 MB | Idle until timeline/alert requests |
| `dashboard` gateway + `service-registry` + `clock-service` + `net-monitor` + `sys-monitor` + `backup-sync` | ~220–350 MB | Lean FastAPI/uvicorn or Go/Node services |
| **Home Agent** (`home-hermes`, OpenCode Go cloud inference) | ~80–150 MB | Uses `Models only` API key (`DeepSeek V4.1 Flash`) |
| **Personal Agent** + Paperclip (if co-hosted on A51) | ~150–300 MB | Separate runtime; monitored read-only |
| `PhoneShare Hub` (`External Service`, `:8080`) | ~40–80 MB | Existing standalone Android app |
| **Total Expected Footprint** | **~2.8–3.8 GB** | **>4 GB free headroom on 8 GB RAM** |

---

## 5. Module Specifications

### 5.1 Dashboard PWA (`services/dashboard`)
- **Stack:** React + Vite + Tailwind CSS compiled to static offline assets (zero external CDNs, bundled fonts/icons) served on `0.0.0.0:<DASHBOARD_PORT>` with `manifest.webmanifest` (`display: "standalone"`).
- **Visual Language (Skylight / Burrow + PhoneShare Hub Inspired):**
  - **OLED Burn-In Protection:** Pure obsidian/true-black canvas (`#000000` / `#0A0B0F`), subtle pixel-shift drift when awake `>5 min`, low-glare muted borders, optional auto-dim mode.
  - **Sleep Layout (Primary Horizontal):** Slim fixed left navigation rail + clean 2-to-3 column responsive grid optimized for landscape phone screens; reflows automatically to a slim bottom tab bar on portrait and wider grid on PC/tablet.
  - **Layout Hygiene (Learned from `Music Player` Audit):** Dedicated full-screen routes (no cramped opaque popup sheets), `min-w-0` / responsive flex sizing so numbers, percentages (`35%`), and badge counts never wrap awkwardly or truncate.
  - **HTTP-Safe Clipboard:** Always implement `<textarea>` + `document.execCommand('copy')` fallback alongside `navigator.clipboard` for plain `http://<LAN-IP>` sessions.
- **5 Clean Pages:**
  1. **`Home` (Command Overview):** Crisp ambient clock + next **Clock Alarm**/**Timer** chip, compact live **Camera Feed** preview card (tap → opens full **CCTV** view), clustered **Big Service** health summary, **Wi-Fi / ISP** status pill with 1-tap QR pop-up, and **Screen Timeout / `+10 min` Keep Awake Window** control.
  2. **`CCTV`:** Instant `<5s` live player (pre-warmed **Sub-Stream** default + on-demand **Main Stream** toggle), signal/reconnect indicator with last-good-frame placeholder, **Recording Timeline** scrubber backed by the camera's SD card, and *(Phase 2)* **Camera Alert** feed with **Alert Verdict** badges.
  3. **`Clock & Alarms`:** Native-feeling Android touch UX with **Alarms** (smooth time picker, repeat days, label, enable toggle, optional "Mirror to Samsung Clock" switch), **Timers** (quick presets + custom countdown), and **Stopwatch**.
  4. **`Services & Network`:** Cleanly grouped **Service Cluster**s (`Services`, `Apps` incl. `PhoneShare Hub`, `Info` incl. read-only **Personal Agent**/Paperclip) showing Online/Offline pills + access link/tap/pop-up QR; **Home Wi-Fi QR** card; **Connectivity Blackbox** uptime/latency history + on-demand speedtest; **LAN Sweep** connected device count; **Host** power cards (`Linux Mint Media Laptop`, `Main PC`) with backup status and tucked-away Main PC **WoL** trigger.
  5. **`Phone & Settings`:** **Primary Host** telemetry (battery %, temp `°C`, charging state, RAM, ROM), **Cache Quota** per-service storage breakdown + 1-tap "Purge Caches", direct **Screen Timeout** selector (`1m / 2m / 5m / 10m`) + OLED pixel-shift toggle, **Service Registry** editor (Add / Edit / Delete / Reorder services, configure probe URL, link, display mode), and **Backup Schedule** editor (2-way synced with **Home Agent**).
- **Auth Model:** Read-only viewing open on trusted LAN/Tailscale; all mutating API endpoints (`POST`/`PUT`/`DELETE`) require a `Bearer` token stored in `.env` (saved once in browser `localStorage` on trusted **Client**s). Set `Cache-Control: no-store` and `X-Content-Type-Options: nosniff` on all `/api/*` routes.

---

### 5.2 CCTV Bridge (`services/cctv-bridge`) — Phased Delivery

#### Verified Local Camera Facts
- Standard Xiongmai / iCSee LAN camera verified with all four local ports open: **`34567` (DVRIP)**, **`554` (RTSP)**, **`8899` (ONVIF)**, **`80` (HTTP)**.
- Stock iCSee mobile app remains untouched alongside local LAN access.
- Local camera credentials (`admin` + blank `""` or device password configured in iCSee *Settings → Security / Modify Password*) live strictly in `.env` — never committed.

#### Phase 1 — Core CCTV (Ship & Stabilize First!)
- **Pluggable Adapter Interface:** Abstract `CameraAdapter` interface (`stream_urls()`, `health()`, `list_recordings(date)`, `stream_recording(clip_id)`, `snapshot()`) with `XiongmaiDvripAdapter` as default implementation.
- **Instant `<5s` Live Playback Over Weak Wi-Fi:**
  - Native ARM64 **`go2rtc`** binary pre-warms the low-bitrate **Sub-Stream** (`dvrip://admin:<pass>@<camera_ip>:34567?channel=0&subtype=1`) 24/7 with zero software transcoding (`~25–45 MB` RAM).
  - Aggressive fast auto-reconnect loop with exponential backoff (`1s → 2s → 5s` cap) tailored for periodic Wi-Fi drops (~13 min reconnect cycle observed in weak-signal outdoor placement), serving the last-good frame + `"Reconnecting… last seen Xs ago"` badge instead of freezing.
  - On-demand **Main Stream** (`subtype=0`) switchable in fullscreen when signal permits.
- **SD-Card Recording Timeline (No 24/7 Flash Recording on A51):**
  - **Primary Host** does NOT record continuous video. Continuous recording stays on the camera's own SD card.
  - `python-dvr` queries the camera's calendar/day-map and segment list over TCP `34567` to render an iCSee-like **Recording Timeline** and proxy/stream requested clips on demand.
  - Temporary clip/snapshot cache on A51 strictly capped by **Cache Quota** (default `<= 512 MB–2 GB` rolling FIFO).
- **APIs:** `GET /health`, `GET /api/cameras`, `GET /api/cameras/{id}/snapshot`, `GET /api/cameras/{id}/recordings?date=YYYY-MM-DD`, `GET /api/cameras/{id}/recordings/stream?...`, plus WebRTC/MSE stream URLs via `go2rtc`.

#### Phase 2 — Camera Alerts, n8n, VLM & Telegram (Enable After Phase 1 Is Rock-Solid)
- Attach `python-dvr` real-time alarm listener (`AlarmInfo` motion/human events) with debounce/cooldown.
- Emit structured JSON + snapshot image to a configurable **`n8n` webhook URL** (`.env`).
- Document the `n8n` → VLM prompt workflow evaluating each snapshot into an **Alert Verdict** (`benign_presence`: e.g., person standing/passing outside door vs. `suspicious_or_harmful`: tampering, forced entry, lingering abnormally) and forwarding high-signal contextual alerts to **Telegram** (plus persisting alert history in the CCTV Alerts drawer).

---

### 5.3 Clock & Alarm Service (`services/clock-service`)
- **Single Source of Truth:** Persists **Clock Alarm**s (time, repeat days, label, enabled, optional `mirror_samsung_clock`) and **Timer**s (stored as **absolute UTC epoch expiration timestamps**, surviving process restarts and reboots) atomically in `$DATA_DIR/clock.db` (SQLite WAL).
- **Screen-Off Reliable Audio:** Background scheduler triggers native A51 audio via `termux-media-player` + wake lock + high-priority Android notification (`termux-notification`) with `Stop` and `Snooze` actions so alarms ring loudly even when the screen is off and Chrome is suspended.
- **Optional Samsung Clock Failsafe:** One-click option to mirror a critical wake-up alarm into Samsung Clock via `am start -a android.intent.action.SET_ALARM ... --ez android.intent.extra.alarm.SKIP_UI true` (documented as one-way failsafe; see [ADR-0005](./docs/adr/0005-backend-canonical-clock-and-dashboard-backups.md)).
- **APIs (Agent-Callable):** `GET/POST /api/alarms`, `PATCH/DELETE /api/alarms/{id}`, `POST /api/alarms/{id}/dismiss`, `POST /api/alarms/{id}/snooze`, `GET/POST /api/timers`, `DELETE /api/timers/{id}`.

---

### 5.4 Dynamic Service Registry (`services/service-registry`)
- **User-Editable & Persistent:** Stored atomically in `$DATA_DIR/registry.json` (or SQLite). Manageable directly from **`Phone & Settings`** without editing code or restarting services.
- **Per-Entry Schema:**
  - `id`, `name`, `host` (`primary` | `intermittent` | `worker`)
  - `cluster` (`services` | `apps` | `info`)
  - `position` (drag/up-down reorderable integer)
  - `probe_type` (`http` | `tcp` | `icmp`), `probe_target`
  - `open_url` (optional access link)
  - `display_mode` (`link_and_qr` | `tap_to_open` | `status_only`)
  - `read_only` (true for **Personal Agent** / Paperclip)
  - `enabled` (boolean)
- **Built-In Defaults (Editable Anytime):**
  - **Primary Host (`A51`):** Dashboard, CCTV Bridge, Clock Service, Network Monitor, System Monitor, Backup Sync, **Home Agent** (`services`), **`PhoneShare Hub`** (`:8080`, `apps`, `External Service` — verify clean horizontal access from Dashboard), **Personal Agent** & Paperclip (`info`, `status_only`, `read_only`).
  - **Intermittent Host (`Linux Mint Media Laptop`):** Host Power Status + explicit **Big Service** allowlist only (e.g., `Immich`, `Samba`, plus user-added apps via Settings — noisy small Docker helper/cookie containers are never auto-imported).
  - **Worker Host (`Main PC`):** Host Power Status (for backup awareness + optional WoL).

---

### 5.5 Network & Connectivity Monitor (`services/net-monitor`)
- **Android 11–13+ SELinux Netlink Compliance (CRITICAL):**
  - Never call `ip addr`, `ip neigh`, or read `/proc/net/arp` (blocked by SELinux `Cannot bind netlink socket: Permission denied` on unrooted Termux).
  - Resolve A51 LAN IP via Python UDP route check (`socket.connect(('8.8.8.8', 53))` → `getsockname()[0]`), `termux-wifi-connectioninfo`, or `ifconfig`.
  - Count connected LAN devices via periodic **LAN Sweep** (`nmap -sn <subnet>/24` or lightweight async Python ICMP/TCP sweep every `3–5 min`).
- **Home Wi-Fi QR Card:** Generates standard `WIFI:T:WPA;S:<SSID>;P:<PASSWORD>;;` QR code on demand using `.env` values (never stored in frontend source or Git).
- **Connectivity Blackbox (ISP Tracker):**
  - Ultra-lightweight WAN pings (`1.1.1.1` / `8.8.8.8`) every `30–60s` recording exact outage start/end timestamps, outage duration, packet loss, and rolling latency stats in SQLite (`$DATA_DIR/network.db`) so unstable ISP drops are auditable.
  - **On-Demand Speedtest** button + API endpoint (rate-limited; never spammed automatically to avoid wasting bandwidth or heating the phone).
- **Main PC Wake-on-LAN:** Tucked-away `POST /api/wol/main-pc` endpoint sending UDP magic packet over Wi-Fi broadcast using MAC configured in `.env`.

---

### 5.6 Phone Health, Thermal Guard & Cache Watchdog (`services/sys-monitor`)
- **A51 Telemetry:** Reads `termux-battery-status` (percentage, temperature `°C`, plugged/charging status, health), `/proc/meminfo` (RAM used/free out of 8 GB), `df` (internal 128 GB UFS usage), uptime, and per-service watchdog states.
- **Thermal Guard:** Configurable threshold (default `>= 40°C` warning, `>= 43°C` critical inside hard case) that displays an immediate amber/red badge, optionally pauses non-critical background sweeps/speedtests, and logs thermal events.
- **Cache Quota & Auto-Prune Watchdog:**
  - Tracks exact disk consumption of every service's logs, buffers, CCTV snapshot/clip cache, and temp files.
  - Enforces per-service **Cache Quota**s (default: logs `<= 25 MB/service` with rotation, CCTV cache `<= 1 GB` rolling FIFO, temp `<= 100 MB`) and auto-prunes oldest entries on a periodic check.
  - Exposes `GET /api/system/caches` and `POST /api/system/caches/purge` ("Purge Caches Now" button on `Phone & Settings`).
- **Direct Display Timeout Control:**
  - `GET /api/display/timeout` (`settings get system screen_off_timeout`)
  - `POST /api/display/timeout` (`settings put system screen_off_timeout <ms>` — requires one-time ADB `WRITE_SECURE_SETTINGS` grant)
  - `POST /api/display/keep-awake` (sets temporary `+10 min` timeout/wake extension and automatically restores baseline `1–2 min` timeout when the **Keep Awake Window** expires, paired with browser `navigator.wakeLock` on `http://localhost`).

---

### 5.7 Isolated Home Agent (`services/home-hermes`)
- **LLM Backend:** OpenCode Go subscription running **`DeepSeek V4.1 Flash`** over HTTPS with a **`Models only`** API key stored strictly in `.env`.
- **Hard Isolation:** Runs as a dedicated process/config directory completely separate from **Personal Agent**.
- **Explicit Tool Allowlist (OpenAPI-Mapped):**
  - Read: service health, host power states, A51 thermal/battery/cache metrics, Connectivity Blackbox stats, LAN device count, camera status/snapshots, active alarms/timers, **Backup Schedule** status.
  - Write (Scoped): create/edit/cancel **Clock Alarm**s and **Timer**s, trigger on-demand speedtest, purge caches, update/sync **Backup Schedule**s, trigger optional Main PC WoL.
  - **Explicitly Forbidden:** Arbitrary shell execution, filesystem browsing outside scoped APIs, editing `.env` secrets, accessing **Personal Agent** memory/accounts, or making external network calls outside configured endpoints.

---

### 5.8 Portable Backup Service (`services/backup-sync`)
- **Portable Snapshot Scope:** Packages a complete, OS-independent restore archive containing:
  1. **Home Agent** state, memory, and non-secret configs
  2. **Personal Agent** & Paperclip local data/state directories (configured paths in `.env`)
  3. **Dashboard** & local service databases (`$DATA_DIR`: `registry.json`, `clock.db`, `network.db`, `backup.db`, UI preferences)
  - *Secrets handling:* Raw `.env` files are either excluded by default or exported only as an optional passphrase-encrypted archive (`age`/`openssl`) — never pushed plaintext to shared repos.
- **Dashboard-First Activation & 2-Way `Dashboard ↔ Home Agent` Sync:**
  - **Starts INACTIVE by default** (`enabled: false`) until the user enters targets/times in **`Phone & Settings → Backups`**.
  - Whenever saved in the Dashboard (or updated via Home Agent), `backup-sync` persists the schedule atomically AND syncs exact schedule times/status 2-way with **Home Agent** so both UI and agent always show identical trigger times and last-run results.
- **Built-In Editable Schedule Presets:**
  - **Main PC (`-1h` safety offset before `20:30` shutdown):** Suggested preset **`11:00`, `19:00`, `23:00`** (or user-edited) — full **Portable Snapshot** over SMB/Samba share or SSH/`rsync` whenever Main PC is reachable.
  - **Linux Mint Media Laptop (`+1h` offset around `21:00` baseline):**
    - Full **Portable Snapshot** (Hermes + Paperclip + Dashboard) preset **`13:00`, `21:00`, `01:00`** (editable).
    - **Hourly Dashboard State Backup** preset (`every 1 hour`, silently skips when Media Laptop is off, automatically catches its `~17:00–00:00` active window).
- **Retention & Staleness:** Keeps rolling `N` snapshots (default `7` full + `24` hourly dashboard snapshots) per target and shows an amber badge if `>24 hours` pass without a successful backup to any target.

---

## 6. Samsung Galaxy A51 Setup & Reliability Runbook

### Mandatory Hardware & One UI Guardrails
1. **RAM Plus:** *Settings → Battery and device care → Memory → RAM Plus* → **OFF** (or lowest `2 GB` if One UI hides OFF).
2. **Battery Longevity (24/7 Plugged In, Hard Case On):**
   - Turn **ON Protect battery (85% cap)**.
   - Turn **OFF Fast charging**; use a cool `5W–10W` USB charger.
3. **Unattended Boot & Keep-Alive:**
   - Install **Termux**, **Termux:Boot**, and **Termux:API** from **F-Droid** (matching signatures; never mix Play Store + F-Droid).
   - Set Battery to **Unrestricted** for **Termux**, **Termux:Boot**, **Termux:API**, **Chrome/Brave**, **Tailscale**, and **PhoneShare Hub**.
   - Disable *Put unused apps to sleep* and disable *Device Care → Auto optimization → Auto restart*.
   - Set A51 lock screen to **Swipe / None** so Android Direct Boot does not block `Termux:Boot` from auto-starting all services unattended after a reboot.
   - Run `termux-wake-lock` inside `~/.termux/boot/start-homelab.sh` before starting `scripts/watchdog.sh`.
4. **One-Time ADB Grant (Direct Dashboard Screen Timeout Control):**
   ```powershell
   adb shell pm grant com.termux android.permission.WRITE_SECURE_SETTINGS
   ```
5. **Network Stability:**
   - Reserve a static DHCP IP for the Galaxy A51 MAC address on your home router.
   - Install **Tailscale** on Galaxy A51, Linux Mint Media Laptop, Main PC, Note 20, and Tablet.

---

## 7. Lessons Imported From Prior Projects (Do Not Regress!)

Derived from auditing `Gon Music Player` (`Music Player`) and `PhoneShare Hub` (`Phone Sharing`):
1. **Persist all state atomically:** Never store active timers, schedules, or settings only in RAM (`Music Player` sleep timer bug). Use SQLite WAL or atomic temp-file + `rename` writes in `$DATA_DIR`.
2. **Never block the UI thread or leak pollers:** Avoid expensive client-side sorting/filtering per keystroke or unthrottled polling loops. Keep frontend assets 100% offline-bundled.
3. **Mature Sleep Layout (Horizontal) QA:** Verify every page at phone landscape (e.g. `800×360` / `915×412`), phone portrait (`360×800`), and desktop (`1280×800`) — zero truncated numbers, zero wrapped `%` signs, zero cramped modals.
4. **Non-HTTPS LAN compatibility:** Always include `document.execCommand('copy')` fallback when `navigator.clipboard` is unavailable over `http://`.
5. **Zero-netlink Termux commands:** Never ship scripts calling `ip addr`, `ip neigh`, or `/proc/net/arp` on Android 11–13+.

---

## 8. Phased Implementation Plan for `herdr`

### Step 0 — Pre-Flight Hardware & Camera Verification
- Verify A51 Termux baseline (`free -h`, `nproc`, `termux-battery-status`, Python UDP IP lookup, `settings get system screen_off_timeout` after ADB grant).
- Confirm local camera credentials in private `.env` (test `admin` + blank `""` or device password set in iCSee *Settings → Security*) against the verified LAN ports (`34567`, `554`, `8899`) with `go2rtc` ARM64.

### Phase 1 — Core 24/7 Homelab & Core CCTV (MVP)
1. **Repo Scaffolding & Hygiene:** Initialize `homelab-monitor-based-phone`, `.gitignore`, `.env.example`, `scripts/pre-commit-secret-check.sh`, `scripts/watchdog.sh`, `prompts/cctv-setup-guide.md`, and OpenAPI contract stubs.
2. **Core Backend Services (Parallelizable per `services/*`):**
   - `services/sys-monitor` (telemetry, Thermal Guard, Cache Quota watchdog, ADB screen timeout & Keep Awake API)
   - `services/service-registry` (dynamic CRUD + reorder + Service Probes + `PhoneShare Hub` integration)
   - `services/clock-service` (UTC-persisted Clock Alarms & Timers + screen-off Termux audio + optional Samsung Clock mirror)
   - `services/net-monitor` (Wi-Fi QR, Connectivity Blackbox, non-netlink LAN Sweep, on-demand speedtest, Main PC WoL)
   - `services/cctv-bridge` (**Phase 1 Core:** `go2rtc` ARM64 `<5s` Sub-Stream + fast reconnect + `python-dvr` SD Recording Timeline)
   - `services/backup-sync` (Portable Snapshot builder + inactive-by-default Dashboard-configured schedules + 2-way Home Agent sync + Main PC `-1h` / Media PC `+1h` / hourly Dashboard presets)
   - `services/home-hermes` (sandboxed Home Agent on OpenCode Go `DeepSeek V4.1 Flash` with `Models only` key + strict OpenAPI tool allowlist)
3. **Skylight-Style Obsidian PWA (`services/dashboard`):**
   - 5 clean pages (`Home`, `CCTV`, `Clock & Alarms`, `Services & Network`, `Phone & Settings`), mature horizontal **Sleep Layout** + portrait reflow, OLED burn-in protection, Bearer-token write auth, 100% offline bundle.
4. **Verification Gate:** Unit/API tests per service + landscape/portrait/desktop layout checks + live A51 soak test (verify `<5s` CCTV load, screen-off alarm audio, reboot recovery via `Termux:Boot`, and RAM `< 4 GB` total).

### Phase 2 — Smart Camera Alerts & VLM Pipeline
- Enable `python-dvr` real-time **Camera Alert** listener in `services/cctv-bridge`.
- Connect outbound webhook to `n8n` → VLM **Alert Verdict** classifier (harmful vs. benign presence outside door) → **Telegram** notifications + Dashboard CCTV Alerts tab.
