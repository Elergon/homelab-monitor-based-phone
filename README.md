# Pocket Homelab (`homelab-monitor-based-phone`)

A local-first, 24/7 single-phone homelab command center built to run natively in **Termux** on a dedicated **Samsung Galaxy A51 (SM-A515F)** — monitoring hosts and services, streaming local IP cameras over LAN in `<5s`, managing screen-off alarms and timers, tracking ISP reliability, syncing portable backups, and exposing clean **Hermes-ready OpenAPI 3.1** endpoints.

> **Privacy & Repo Hygiene:** This repository is strictly free of credentials, Wi-Fi passwords, API keys, camera logins, private keys, and personal author metadata. Real hardware specifications are documented openly so anyone can replicate the setup on a spare Android phone.

---

## Live Hardware Showcase (Samsung Galaxy A51 · `SM-A515F`)

Captured directly from the running **Samsung Galaxy A51** (`2400×1080` AMOLED landscape fullscreen in Termux, zero PC tethered) showcasing **THE BURROW** editorial OLED dashboard, live hardware-decoded HEVC CCTV via Android-native `go2rtc`, SD-card recording timeline, 3-tier phone-only Battery Guard, and live Cold-Start readiness checks:

| **The Day — All 12 Apps & Services + Mini Live CCTV** | **CCTV — Live Hardware HEVC (`Stream fMP4`)** |
| :---: | :---: |
| ![The Burrow Home on Galaxy A51](./docs/screenshots/01-burrow-home-a51.png) | ![Live HEVC CCTV on Galaxy A51](./docs/screenshots/02-cctv-live-a51.png) |
| **CCTV — On-Demand SD-Card Recording Timeline** | **3-Tier Phone-Only Battery Guard (`<65% / <=50% / <=40%`)** |
| ![CCTV SD Recording Timeline on Galaxy A51](./docs/screenshots/03-cctv-sd-timeline-a51.png) | ![3-Tier Battery Guard on Galaxy A51](./docs/screenshots/08-battery-guard-a51.png) |
| **Primary Host Telemetry (`SM-A515F` RAM/ROM/Temp)** | **3 OLED-Safe Burrow Themes** |
| ![Primary Host Telemetry on Galaxy A51](./docs/screenshots/06-phone-telemetry-a51.png) | ![3 Burrow OLED Themes on Galaxy A51](./docs/screenshots/07-burrow-themes-a51.png) |
| **Clock & Alarms (`Asia/Jakarta` Canonical UTC)** | **Cold-Start Guide (Live Auto-Check Readiness)** |
| ![Clock and Alarms on Galaxy A51](./docs/screenshots/04-clock-alarms-a51.png) | ![Cold-Start Guide on Galaxy A51](./docs/screenshots/09-cold-start-guide-a51.png) |

<details>
<summary>More screenshots: Network & Service Registry</summary>

![Network and Service Registry on Galaxy A51](./docs/screenshots/05-network-services-a51.png)

</details>

---

## Real Hardware Topology

This project is designed around a real, daily-operated phone-first homelab:

| Device | Role ([GLOSSARY.md](./GLOSSARY.md)) | Real Hardware Specs & Constraints | Power Profile |
| :--- | :--- | :--- | :--- |
| **Samsung Galaxy A51 (`SM-A515F`)** | **Primary Host** | Exynos 9611, **8 GB LPDDR4X RAM** (`RAM Plus OFF`), **128 GB UFS 2.1 ROM**, hard case kept on, raw Wi-Fi + cool 5W–10W charger (`Protect battery 85%`) | **24/7 Always-On** (sole 24/7 host) |
| **Linux Mint Media Laptop** | **Intermittent Host** | Intel Celeron N3710, 4 GB RAM, 500 GB internal HDD + 750 GB external HDD (Samba, Immich, Syncthing, Docker apps) | Intermittent (`~17:00–00:00`) — offline is normal |
| **Main PC** | **Worker Host** | Intel Xeon E3-1231 v3, 32 GB DDR3, dual monitors | Intermittent (`~12:00–20:30`), optional tucked-away **WoL** |
| **Samsung Note 20 & Tablet** | **Client**s | Daily phone & study/teaching tablet accessing the **Dashboard** via LAN `0.0.0.0` or **Tailscale** | On-demand browsers |

---

## Architecture Overview

Every capability runs as an isolated **Service** under `services/` (no Docker daemon on unrooted Android; zero SELinux-blocked netlink calls per [ADR-0004](./docs/adr/0004-monorepo-isolated-services-no-netlink.md)) behind a single static PWA & reverse-proxy gateway on `0.0.0.0:8000`.

```text
homelab-monitor-based-phone/
├── details.md                      # Master architecture & implementation specification
├── GLOSSARY.md                     # Canonical domain vocabulary
├── docs/
│   ├── adr/                        # Architectural Decision Records (0001–0005)
│   ├── api-contract.md             # Locked ports, routes, auth & Hermes-ready schema contract
│   └── android-setup.md            # Samsung Galaxy A51 One UI, Termux:Boot & ADB runbook
├── prompts/
│   └── cctv-setup-guide.md         # Reusable prompt so users can adapt any IP camera brand
├── scripts/
│   ├── bootstrap-termux.sh         # Installs Termux deps, prepares $DATA_DIR, builds PWA
│   ├── homelab.sh                  # 1-touch CLI (`homelab start|stop|status|test-cctv|tutorial`) & Termux:Widget installer
│   ├── tutorial.sh                 # Interactive in-terminal Cold-Start & Recovery walkthrough
│   ├── test-cctv.py                # Cross-platform CCTV DVRIP/RTSP/go2rtc troubleshooter (PC & A51)
│   ├── watchdog.sh                 # Self-healing service + go2rtc supervisor & 3-tier Battery Guard
│   └── pre-commit-secret-check.sh  # Blocks secrets, APKs, keys & personal emails in Git
└── services/
    ├── dashboard/                  # Obsidian-dark offline 5-page PWA + FastAPI API Gateway (:8000)
    ├── sys-monitor/                # A51 telemetry, Thermal Guard, Cache Quota, Screen Timeout (:8001)
    ├── service-registry/           # Dynamic Big Service / External Service registry + Probes (:8002)
    ├── clock-service/              # Canonical UTC Clock Alarms, Timers, Stopwatch + screen-off audio (:8003)
    ├── net-monitor/                # Home Wi-Fi QR, Connectivity Blackbox, non-netlink LAN Sweep, WoL (:8004)
    ├── cctv-bridge/                # Pluggable CameraAdapter + go2rtc Sub-Stream + SD Timeline (:8005)
    ├── backup-sync/                # Portable Snapshot builder + inactive-by-default 2-way sync (:8006)
    └── home-hermes/                # Hermes-ready OpenAPI 3.1 contract, tool allowlist & setup guide
```

---

## Key Capabilities

- **THE BURROW Editorial OLED Dashboard (`services/dashboard`)**: 100% offline-bundled React + Vite + Tailwind PWA inspired by NetworkChuck's *The Burrow* wall display — featuring a top antique-gold serif header, 3-column home stage with circular **Apps & Services** medallions upfront + compact framed live CCTV preview, fixed 5-button double-gold-bordered command dock (`THE DAY`, `CCTV`, `CLOCK`, `NETWORK`, `THE PHONE`), 1-tap Fullscreen Dock Mode, 3 themes (`The Burrow · OLED Night`, `Pure OLED Void`, `The Burrow · Parchment`), OLED burn-in pixel shift, and an interactive `/guide` Cold-Start page.
- **Hermes-Ready APIs (Bring Your Own Agent)**: Hermes itself is intentionally not auto-installed so you can learn and wire your own **Home Agent** cleanly. Every **Service** exposes strict OpenAPI 3.1 endpoints, unified at `/api/agent/openapi.json` and `/api/agent/tools` with an explicit read/scoped-write allowlist and Bearer-token write protection.
- **Pluggable Local LAN CCTV Bridge (`services/cctv-bridge`)**: Pre-warms low-bitrate **Sub-Stream** via Android-native ARM64 `go2rtc` (`~18 MB` RSS, zero transcoding, zero `SIGSYS` on Kernel 4.14) with WebRTC → hardware HEVC `Stream (fMP4)` → Live Snapshot fallback, Live Diagnostics, and on-demand SD-card **Recording Timeline** + MP4 remux (Xiongmai/iCSee DVRIP reference adapter) without modifying any proprietary camera app.
- **3-Tier Phone-Only Battery Guard & Multi-Channel Alerts (`services/sys-monitor`)**: Protects the Galaxy A51 when unplugged (`<65%` sheds non-essential services, `<=50%` stops all services and locks manual restart, `<=40%` sends SOS and attempts phone power-off gracefully) without ever touching the Main PC or Media Laptop; Telegram/Discord/ntfy/Webhook alert channels stay optional and disabled by default.
- **Backend-Canonical Clock & Alarms (`services/clock-service`)**: Atomic SQLite WAL persistence with absolute UTC expiration timestamps so **Clock Alarm**s and **Timer**s survive process restarts and ring reliably via Termux audio + high-priority notifications even with the screen off.
- **Non-Netlink Network Monitor (`services/net-monitor`)**: Complies with Android 11–13+ SELinux restrictions (never invokes `ip addr`, `ip neigh`, or `/proc/net/arp`), combining UDP route IP lookup, active **LAN Sweep**, **Connectivity Blackbox** ISP outage tracking, on-demand speedtest, Home Wi-Fi QR, and tucked-away Main PC **WoL**.
- **Thermal Guard & Cache Watchdog (`services/sys-monitor`)**: Monitors Galaxy A51 battery temperature inside its hard case (`40°C` warn / `43°C` critical), enforces per-service **Cache Quota**s, and directly controls Android **Screen Timeout** + 1-tap `+10 min` **Keep Awake Window** via ADB `WRITE_SECURE_SETTINGS`.
- **Portable Backups (`services/backup-sync`)**: Starts inactive by default until configured in `Phone & Settings`, with editable presets for **Main PC** (`-1h` safety offset) and **Linux Mint Media Laptop** (`+1h` offset + hourly dashboard state snapshots) and 2-way **Home Agent** schedule sync endpoints.

---

## Documentation

- [Cold-Start & Zero-Help Owner's Handbook (`docs/COLD-START-TUTORIAL.md`)](./docs/COLD-START-TUTORIAL.md)
- [Master Architecture & Spec (`details.md`)](./details.md)
- [Canonical Domain Glossary (`GLOSSARY.md`)](./GLOSSARY.md)
- [Architectural Decision Records (`docs/adr/`)](./docs/adr/)
- [Galaxy A51 & Termux Setup Runbook (`docs/android-setup.md`)](./docs/android-setup.md)
- [Bring-Your-Own-Camera Guide (`prompts/cctv-setup-guide.md`)](./prompts/cctv-setup-guide.md)
- [Hermes-Ready API Guide (`services/home-hermes/README.md`)](./services/home-hermes/README.md)

---

## Quick Start

1. Copy `.env.example` to `.env` and fill in your local private values (`.env` is gitignored):
   ```sh
   cp .env.example .env
   ```
2. On Samsung Galaxy A51 (Termux), run the bootstrap & watchdog scripts:
   ```sh
   bash scripts/bootstrap-termux.sh
   bash scripts/watchdog.sh
   ```
3. Open `http://<a51-lan-ip>:8000` (or via **Tailscale**) from any phone, tablet, or desktop browser.

### Local Development & Test Verification

Run all isolated service tests plus the live 7-service end-to-end integration test (`tests/test_e2e_stack.py`):

```sh
# Run each isolated service test suite
for svc in sys-monitor service-registry clock-service net-monitor cctv-bridge backup-sync home-hermes dashboard; do
  (cd "services/$svc" && pytest -q)
done

# Run live 7-service end-to-end integration test (spawns all 7 services on local ports)
pytest tests/test_e2e_stack.py -v

# Start all 7 isolated services locally for development
python3 scripts/dev-run.py
```

---

## Security Model

- Read-only `GET` telemetry/status routes are accessible on your trusted LAN/Tailscale network.
- Every mutating `POST` / `PUT` / `PATCH` / `DELETE` route requires `Authorization: Bearer <API_BEARER_TOKEN>`.
- All `/api/*` responses include `Cache-Control: no-store` and `X-Content-Type-Options: nosniff`.
- `scripts/pre-commit-secret-check.sh` blocks credentials, API keys, APKs, and personal emails before they can enter Git history.
