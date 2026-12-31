# Pocket Homelab — Locked Inter-Service & Hermes-Ready API Contract

> **Purpose:** Single source of truth for every **Service**, port, route, auth header, error shape, and **Hermes-ready OpenAPI 3.1** convention across `homelab-monitor-based-phone`.
> **Terminology:** Strictly obey [GLOSSARY.md](../GLOSSARY.md). Never substitute banned synonyms in API fields, OpenAPI descriptions, or UI labels.
> **Hermes Scope:** This repository provides **Hermes-ready APIs** (strict OpenAPI 3.1 schemas, explicit `operation_id`s, predictable errors, Bearer write auth, and a machine-readable tool allowlist in `services/home-hermes/`). It does **NOT** install or run a Hermes agent process automatically.

---

## 1. Global Service Topology & Port Map

| Service Directory | Default Bind | Env Var | Gateway Proxy Prefix(es) | Storage (`$DATA_DIR`) |
| :--- | :--- | :--- | :--- | :--- |
| `services/dashboard` | `0.0.0.0:8000` | `DASHBOARD_PORT` | `/` (PWA), `/api/health`, `/api/auth/*`, `/api/prefs`, `/api/agent/*`, plus reverse proxy to `:8001–:8006` & `:1984` | `$DATA_DIR/dashboard_prefs.json` |
| `services/sys-monitor` | `127.0.0.1:8001` | `SYS_MONITOR_PORT` | `/api/system/*`, `/api/display/*` | `$DATA_DIR/thermal_events.db` |
| `services/service-registry` | `127.0.0.1:8002` | `SERVICE_REGISTRY_PORT` | `/api/registry/*`, `/api/probes/*` | `$DATA_DIR/registry.json` |
| `services/clock-service` | `127.0.0.1:8003` | `CLOCK_SERVICE_PORT` | `/api/alarms/*`, `/api/timers/*`, `/api/clock/*` | `$DATA_DIR/clock.db` |
| `services/net-monitor` | `127.0.0.1:8004` | `NET_MONITOR_PORT` | `/api/network/*`, `/api/wifi/*`, `/api/wol/*` | `$DATA_DIR/network.db` |
| `services/cctv-bridge` | `127.0.0.1:8005` | `CCTV_BRIDGE_PORT` | `/api/cameras/*` (+ `/go2rtc/*` -> `127.0.0.1:1984`) | `$DATA_DIR/cctv.db`, `$CACHE_DIR/cctv/` |
| `services/backup-sync` | `127.0.0.1:8006` | `BACKUP_SYNC_PORT` | `/api/backups/*` | `$DATA_DIR/backup.db`, `$DATA_DIR/snapshots/` |
| `services/home-hermes` | *(no daemon)* | — | Served via Dashboard Gateway `/api/agent/tools` & `/api/agent/openapi.json` | Static contract files |

`PhoneShare Hub` runs independently as an **External Service** on `:8080` — never bind any internal **Service** to `:8080`.

---

## 2. Universal HTTP, Security & OpenAPI 3.1 Rules (MANDATORY FOR EVERY SERVICE)

1. **Standard Health Endpoint:** Every **Service** MUST expose `GET /health` returning HTTP `200` JSON:
   ```json
   {
     "service": "sys-monitor",
     "status": "ok",
     "version": "1.0.0",
     "uptime_seconds": 123.4,
     "timestamp_utc": "2026-12-31T06:00:00Z",
     "details": {}
   }
   ```
2. **Security Headers (All Responses):**
   - `X-Content-Type-Options: nosniff` on every response.
   - `Cache-Control: no-store` on every `/api/*` and `/health` response.
3. **Bearer Write Auth:**
   - All `GET` / `HEAD` endpoints are read-only and open on trusted LAN / Tailscale (never mutate state on `GET`, and never leak `API_BEARER_TOKEN`, camera passwords, or raw `.env` secrets).
   - All mutating endpoints (`POST`, `PUT`, `PATCH`, `DELETE`) MUST enforce constant-time (`hmac.compare_digest`) `Authorization: Bearer <API_BEARER_TOKEN>` verification.
   - Missing or invalid token returns HTTP `401` JSON:
     ```json
     {"error": {"code": "unauthorized", "message": "Valid Bearer token required for mutating requests."}}
     ```
   - If `API_BEARER_TOKEN` is empty or left as the default placeholder `CHANGE_ME_GENERATE_32_BYTE_RANDOM_TOKEN` in production, reject mutating requests with HTTP `503` (`"code": "auth_not_configured"`) unless `ALLOW_INSECURE_DEV_TOKEN=true` is explicitly set in tests.
4. **Hermes-Ready OpenAPI 3.1 Metadata:**
   - Every FastAPI route MUST define an explicit snake_case `operation_id` (e.g. `create_clock_alarm`, `get_system_telemetry`), `summary`, `description`, `tags`, and typed Pydantic `response_model`.
   - Every Service serves `/openapi.json` (OpenAPI 3.1.0).
   - Every error response uses structured JSON: `{"error": {"code": "<snake_case>", "message": "<human_readable>"}}`.
5. **Atomic Persistence:**
   - SQLite databases MUST enable `PRAGMA journal_mode=WAL; PRAGMA synchronous=NORMAL; PRAGMA foreign_keys=ON;` and use UTC ISO-8601 strings or UTC epoch seconds (`int`/`float`).
   - JSON state files (`registry.json`, `dashboard_prefs.json`) MUST write to `<file>.tmp.<pid>` + `flush()` + `os.fsync()` + `os.replace()` so sudden power loss never corrupts state.
6. **Android Termux SELinux Compliance (ADR-0004):**
   - **FORBIDDEN** anywhere in code or scripts: `ip addr`, `ip neigh`, `/proc/net/arp`.
   - Local IP detection MUST use Python UDP route check (`socket.connect(('8.8.8.8', 53))` -> `getsockname()[0]`), `termux-wifi-connectioninfo`, or `ifconfig`.
   - Connected LAN count MUST use active **LAN Sweep** (`nmap -sn <subnet>/24` or async TCP/ICMP probe fallback).

---

## 3. Service Endpoint Contracts

### 3.1 `services/sys-monitor` (`:8001`)
- `GET /health` (`operation_id: sys_monitor_health`)
- `GET /api/system/telemetry` (`operation_id: get_system_telemetry`)
  - Returns **Primary Host** battery (`percentage`, `temperature_c`, `plugged`, `status`, `health`, `source`), **Thermal Guard** (`state`: `"ok" | "warning" | "critical"`, `warn_c`, `critical_c`, `shed_non_essential_load`: bool), memory (`total_mb`, `used_mb`, `available_mb`, `percent`), storage (`total_gb`, `used_gb`, `free_gb`, `percent`), `uptime_seconds`, `host_model` (`"Samsung Galaxy A51 (SM-A515F)"` or detected Android model), and additive optional `battery_guard` summary.
- `GET /api/system/battery-guard` (`operation_id: get_battery_guard_status`)
  - Returns persisted phone-only 3-tier Battery Guard state (`current_tier`: `"normal" | "tier1_shed" | "tier2_stop_all" | "tier3_shutdown"`, `manual_start_required`, `action`, battery/plug context, `last_notified_tier`, `poweroff_attempted`, `poweroff_result`, `recent_events`, policy thresholds, and redacted `channels` with `enabled`, `configured`, `masked_target`). Never returns notification secrets.
- `PUT /api/system/battery-guard/config` (`operation_id: update_battery_guard_config`, **Bearer required**)
  - Atomically updates policy (`enabled`, `only_when_discharging`, `tier1_shed_percent`, `tier2_stop_all_percent`, `tier3_shutdown_percent`, `non_essential_services`, `attempt_device_poweroff`) and notification channel flags/secrets. Secrets are persisted in `$DATA_DIR/battery_guard_secrets.json` with `chmod 600` and are never returned.
- `POST /api/system/battery-guard/test-notify` (`operation_id: test_battery_guard_notification`, **Bearer required**)
  - Dispatches a test notification across enabled configured channels (Telegram, Discord, ntfy, generic webhook, local Termux notification). External channels are disabled by default.
- `POST /api/system/battery-guard/simulate` (`operation_id: simulate_battery_guard`, **Bearer required**)
  - Body: `{"percentage": 55, "plugged": "UNPLUGGED", "status": "DISCHARGING", "dry_run": true}`. Evaluates the 3-tier phone-only state machine without persisting or notifying when `dry_run=true`.
- `POST /api/system/battery-guard/resume` (`operation_id: resume_from_battery_guard`, **Bearer required**)
  - Clears `manual_start_required`, resets the Battery Guard action to `normal`, and re-allows Services after a tier2/tier3 shutdown lock. Also invoked by `homelab start` / `scripts/watchdog.sh --manual-start`.
- `GET /api/system/thermal-events?limit=50` (`operation_id: list_thermal_events`)
  - Returns recent **Thermal Guard** warning/critical events persisted in SQLite.
- `GET /api/system/caches` (`operation_id: get_cache_quotas`)
  - Returns per-service disk usage vs configured **Cache Quota** (`logs`, `cctv_cache`, `temp`, `snapshots`) in bytes/MB + `over_quota` flags.
- `POST /api/system/caches/purge` (`operation_id: purge_caches`, **Bearer required**)
  - Body: `{"scope": "all" | "logs" | "cctv" | "temp"}` (default `"all"`). Prunes oldest files FIFO (or rotates logs) safely within `$CACHE_DIR` / `$LOGS_DIR` using canonical path checks; returns freed bytes + updated summary.
- `GET /api/display/timeout` (`operation_id: get_screen_timeout`)
  - Returns current **Screen Timeout** (`timeout_ms`, `baseline_timeout_ms`, `keep_awake_active`, `keep_awake_expires_at_utc`, `keep_awake_remaining_seconds`, `adb_permission_ready`).
- `POST /api/display/timeout` (`operation_id: set_screen_timeout`, **Bearer required**)
  - Body: `{"timeout_ms": 60000 | 120000 | 300000 | 600000}` (accepts `15000..1800000`). Updates baseline **Screen Timeout** via Android `settings put system screen_off_timeout <ms>` (graceful mock/fallback off-Android) and persists baseline atomically.
- `POST /api/display/keep-awake` (`operation_id: extend_keep_awake`, **Bearer required**)
  - Body: `{"minutes": 10}` (1–60, default `10`). Activates or extends the **Keep Awake Window** by `+minutes`, sets temporary timeout, and schedules automatic restoration back to `baseline_timeout_ms` when the window expires.
- `POST /api/display/keep-awake/cancel` (`operation_id: cancel_keep_awake`, **Bearer required**)
  - Immediately cancels the **Keep Awake Window** and restores `baseline_timeout_ms`.

### 3.2 `services/service-registry` (`:8002`)
- `GET /health` (`operation_id: service_registry_health`)
- `GET /api/registry/services` (`operation_id: list_registered_services`)
  - Optional query filters: `host` (`primary|intermittent|worker`), `cluster` (`services|apps|info`), `include_disabled` (`bool`).
  - Returns entries sorted by `position` ascending, each enriched with latest **Service Probe** result (`online`, `latency_ms`, `checked_at_utc`, `status_note`, `intermittent_expected_offline`).
- `POST /api/registry/services` (`operation_id: create_registered_service`, **Bearer required**)
  - Creates a new **Service** / **Big Service** / **External Service** entry, persisted atomically to `$DATA_DIR/registry.json`.
  - Schema fields: `id` (optional slug, auto-generated if omitted), `name`, `host` (`primary|intermittent|worker`), `cluster` (`services|apps|info`), `position` (int), `probe_type` (`http|tcp|icmp`), `probe_target` (URL or `host:port` or hostname), `open_url` (optional string), `display_mode` (`link_and_qr|tap_to_open|status_only`), `read_only` (bool, default false), `enabled` (bool, default true), `kind` (`service|big_service|external_service`).
- `PATCH /api/registry/services/{service_id}` (`operation_id: update_registered_service`, **Bearer required**)
  - Updates an entry atomically. Rejects mutating `read_only=true` system-protected fields if requested via restricted agent calls, while allowing Settings edits (except keeping Personal Agent/Paperclip `read_only: true` metadata).
- `DELETE /api/registry/services/{service_id}` (`operation_id: delete_registered_service`, **Bearer required**)
  - Removes entry atomically.
- `POST /api/registry/services/reorder` (`operation_id: reorder_registered_services`, **Bearer required**)
  - Body: `{"ordered_ids": ["id1", "id2", ...]}`. Updates `position` values atomically.
- `GET /api/probes/status` (`operation_id: get_service_probes_status`)
  - Returns grouped **Service Cluster** summaries (`services`, `apps`, `info`) + per-**Host** power states (`primary`, `intermittent`, `worker`) where `intermittent`/`worker` offline state is explicitly marked `state: "offline_expected"` (NOT an error!).
- `POST /api/probes/run` (`operation_id: run_service_probes`, **Bearer required**)
  - Immediately executes **Service Probe**s across all enabled entries and returns updated probe results.

### 3.3 `services/clock-service` (`:8003`)
- `GET /health` (`operation_id: clock_service_health`)
- `GET /api/clock/now` (`operation_id: get_clock_status`)
  - Returns current server UTC/local time, next scheduled **Clock Alarm**, active **Timer**s with live remaining seconds, and any currently ringing alarm/timer IDs.
- `GET /api/alarms` (`operation_id: list_clock_alarms`)
- `POST /api/alarms` (`operation_id: create_clock_alarm`, **Bearer required**)
  - Body: `{"label": "Wake Up", "hour": 6, "minute": 30, "repeat_days": [0,1,2,3,4], "enabled": true, "mirror_samsung_clock": false, "sound_uri": null}` (`repeat_days`: `0=Mon..6=Sun`, empty = one-shot).
  - If `mirror_samsung_clock=true`, invokes optional one-way Android intent `am start -a android.intent.action.SET_ALARM ... --ez android.intent.extra.alarm.SKIP_UI true` (graceful no-op off-Android, reporting `samsung_mirror_status`).
- `PATCH /api/alarms/{alarm_id}` (`operation_id: update_clock_alarm`, **Bearer required**)
- `DELETE /api/alarms/{alarm_id}` (`operation_id: delete_clock_alarm`, **Bearer required**)
- `POST /api/alarms/{alarm_id}/dismiss` (`operation_id: dismiss_clock_alarm`, **Bearer required**)
  - Stops ringing audio (`termux-media-player stop`), clears notification, marks dismissed.
- `POST /api/alarms/{alarm_id}/snooze` (`operation_id: snooze_clock_alarm`, **Bearer required**)
  - Body: `{"minutes": 5}` (default 5, 1–60). Stops current ring and stores absolute UTC `snoozed_until_utc` atomically in SQLite.
- `GET /api/timers` (`operation_id: list_timers`)
  - Each **Timer** includes `id`, `label`, `duration_seconds`, `expires_at_utc` (absolute UTC epoch float), `remaining_seconds` (computed dynamically from `expires_at_utc - now`), `status` (`running|paused|ringing|completed|cancelled`), `paused_remaining_seconds`.
- `POST /api/timers` (`operation_id: create_timer`, **Bearer required**)
  - Body: `{"label": "Tea", "duration_seconds": 300}`. Persists absolute `expires_at_utc` in SQLite WAL immediately so restarts/reboots never lose deadlines.
- `POST /api/timers/{timer_id}/pause` (`operation_id: pause_timer`, **Bearer required**)
- `POST /api/timers/{timer_id}/resume` (`operation_id: resume_timer`, **Bearer required**)
- `POST /api/timers/{timer_id}/dismiss` (`operation_id: dismiss_timer`, **Bearer required**)
- `DELETE /api/timers/{timer_id}` (`operation_id: delete_timer`, **Bearer required**)

### 3.4 `services/net-monitor` (`:8004`)
- `GET /health` (`operation_id: net_monitor_health`)
- `GET /api/network/summary` (`operation_id: get_network_summary`)
  - Returns Primary Host LAN IP (discovered strictly without netlink — UDP route socket / `termux-wifi-connectioninfo` / `ifconfig`), Wi-Fi SSID label (non-secret display name only if configured), WAN status (`online|degraded|offline`), rolling 24h uptime %, average latency ms, packet loss %, latest **LAN Sweep** connected device count, and last on-demand speedtest result.
- `GET /api/network/blackbox?hours=24` (`operation_id: get_connectivity_blackbox`)
  - Returns **Connectivity Blackbox** latency samples + exact recorded ISP outages (`started_at_utc`, `ended_at_utc`, `duration_seconds`, `target`, `ongoing`).
- `GET /api/network/lan-sweep` (`operation_id: get_lan_sweep`)
  - Returns latest **LAN Sweep** timestamp, subnet, `device_count`, and list of discovered active IPs (method: `nmap` or `async_probe`, never `/proc/net/arp` or `ip neigh`).
- `POST /api/network/lan-sweep/run` (`operation_id: trigger_lan_sweep`, **Bearer required**)
  - Runs an on-demand **LAN Sweep** (respects **Thermal Guard** & short rate limit).
- `POST /api/network/speedtest` (`operation_id: run_speedtest`, **Bearer required**)
  - Runs an on-demand WAN speedtest (strictly rate-limited by `SPEEDTEST_COOLDOWN_SECONDS`; returns HTTP `429` with `retry_after_seconds` if called within cooldown; persists result in `network.db`).
- `GET /api/wifi/qr` (`operation_id: get_home_wifi_qr`)
  - Returns `configured` (bool), `ssid` (masked/display SSID), `security`, `svg` (inline pure-Python `segno` QR SVG for `WIFI:T:<SEC>;S:<SSID>;P:<PASS>;;`), and `wifi_uri_redacted` (never returns plaintext password in JSON unless needed? Wait: scanning the QR encodes the Wi-Fi credentials on the trusted LAN, while `wifi_uri_redacted` masks password in text displays!). If `HOME_WIFI_SSID` or `HOME_WIFI_PASSWORD` are unset/placeholder, returns `configured: false` with a clean guidance message.
- `POST /api/wol/main-pc` (`operation_id: wake_main_pc`, **Bearer required**)
  - Sends a standard 102-byte UDP Wake-on-LAN magic packet (`FF*6 + MAC*16`) to `MAIN_PC_WOL_BROADCAST:9` using `MAIN_PC_MAC` from `.env`. Rejects cleanly (`400`) if `MAIN_PC_MAC` is unset or `00:00:00:00:00:00`.

### 3.5 `services/cctv-bridge` (`:8005`) — Phase 1 Core + Phase 2 Disabled Stub
- `GET /health` (`operation_id: cctv_bridge_health`)
- `GET /api/cameras` (`operation_id: list_cameras`)
  - Returns configured cameras (`id`, `name`, `adapter`, `state`: `"online" | "reconnecting" | "offline"`, `last_seen_utc`, `last_seen_ago_seconds`, `reconnect_attempts`, `active_profile`: `"sub" | "main"`, `streams`: `{sub_webrtc_url, sub_mse_url, sub_mjpeg_url, sub_mp4_url, main_webrtc_url, main_mse_url, main_mp4_url, snapshot_url}`, `phase2_alerts_enabled`: false). Never leaks `CAMERA_PASSWORD`!
- `GET /api/cameras/{camera_id}/status` (`operation_id: get_camera_status`)
  - Detailed reconnect backoff state (`1s -> 2s -> 5s` cap), **Sub-Stream** warm status, signal drop count, last-good snapshot timestamp, and `go2rtc_running`.
- `GET /api/cameras/{camera_id}/diagnostics` (`operation_id: diagnose_camera`)
  - Concurrently probes DVRIP/RTSP/ONVIF/HTTP port reachability, attempts real Xiongmai Sofia DVRIP login where supported (`auth_status`: `ok | wrong_password | user_not_found | error_<ret> | unreachable`), reports `go2rtc_running`, `go2rtc_streams`, `checked_at_utc`, and a sanitized `hint` without credentials.
- `GET /api/cameras/{camera_id}/snapshot` (`operation_id: get_camera_snapshot`)
  - Returns live JPEG frame (or cached last-good-frame placeholder JPEG with `X-Camera-State: reconnecting` and `X-Last-Seen-Seconds` header so UI never freezes during weak-Wi-Fi drops!).
- `POST /api/cameras/{camera_id}/reconnect` (`operation_id: reconnect_camera`, **Bearer required**)
  - Triggers immediate adapter reconnect and `go2rtc` stream refresh.
- `GET /api/cameras/{camera_id}/recordings?date=YYYY-MM-DD` (`operation_id: list_camera_recordings`)
  - Queries camera SD card calendar/segments via `CameraAdapter.list_recordings(date)` (Xiongmai DVRIP TCP `34567` / `python-dvr` protocol client or pluggable adapter) and returns **Recording Timeline** segments (`clip_id`, `start_utc`, `end_utc`, `duration_seconds`, `event_type`, `size_bytes`).
- `GET /api/cameras/{camera_id}/recordings/stream?clip_id=...` (`operation_id: stream_camera_recording`)
  - Proxies/streams requested SD-card clip on demand with HTTP `Range` support, caching temporarily under `$CACHE_DIR/cctv/` while enforcing `CCTV_CACHE_QUOTA_MB` rolling FIFO eviction (NEVER continuous 24/7 recording!).
- `GET /api/cameras/{camera_id}/alerts` (`operation_id: list_camera_alerts`)
  - Phase 2 stub: returns `{"enabled": false, "phase": 2, "alerts": [], "message": "Phase 2 Camera Alerts (n8n + VLM Alert Verdict) are disabled until Phase 1 soak testing completes."}` when `CCTV_ALERTS_ENABLED=false`.

### 3.6 `services/backup-sync` (`:8006`)
- `GET /health` (`operation_id: backup_sync_health`)
- `GET /api/backups/status` (`operation_id: get_backup_status`)
  - Returns overall backup health (`enabled_count`, `stale`: bool if `>24h` without success when enabled, `last_success_utc`, `snapshot_count`, `storage_bytes`, `targets`, `recent_runs`, `agent_sync_revision`).
- `GET /api/backups/schedules` (`operation_id: list_backup_schedules`)
  - Lists all **Backup Schedule**s stored in `$DATA_DIR/backup.db`.
  - Ships with 3 editable built-in presets, **ALL `enabled: false` by default** until activated in **`Phone & Settings → Backups`**:
    1. `main-pc-full` (`Worker Host`, **Portable Snapshot**, preset times `["11:00", "19:00", "23:00"]` — `-1h` safety offset before `20:30` shutdown, retention `7`).
    2. `media-laptop-full` (`Intermittent Host`, **Portable Snapshot**, preset times `["13:00", "21:00", "01:00"]` — `+1h` offset around `21:00` baseline, retention `7`).
    3. `media-laptop-hourly-dashboard` (`Intermittent Host`, Dashboard state snapshot, interval `60` minutes, silently skips offline host, retention `24`).
- `PUT /api/backups/schedules/{schedule_id}` (`operation_id: update_backup_schedule`, **Bearer required**)
  - Updates `enabled`, `times`, `interval_minutes`, `target_host`, `target_path`, `transport` (`local_copy|rsync_ssh|smb`), `retention_count`, `include_encrypted_env` atomically in SQLite, increments `agent_sync_revision`, and emits a 2-way **Home Agent** sync state record.
- `POST /api/backups/run` (`operation_id: run_backup_now`, **Bearer required**)
  - Body: `{"schedule_id": "...", "dry_run": false}`. Builds a **Portable Snapshot** `.tar.gz` (using non-destructive timestamped filename `portable-snapshot-vYYYYMMDD-HHMMSS.tar.gz`) containing **Dashboard** & local service databases (`$DATA_DIR` consistent SQLite backup + `registry.json`), plus configured non-secret `HOME_AGENT_STATE_DIR`, `PERSONAL_AGENT_STATE_DIR`, `PAPERCLIP_STATE_DIR` (excluding plaintext `.env` unless explicitly encrypted!). Attempts sync to target host; if **Intermittent Host** / **Worker Host** is offline, logs status `skipped_host_offline` cleanly (not an error!). Enforces retention count.
- `GET /api/backups/snapshots` (`operation_id: list_portable_snapshots`)
  - Lists locally staged **Portable Snapshot** archives with size, SHA-256 checksum, created timestamp, and included manifest sections.
- `GET /api/backups/agent-sync` (`operation_id: get_backup_agent_sync`)
  - **Hermes-ready 2-way sync endpoint:** returns canonical `revision`, `updated_by` (`dashboard|home_agent`), `updated_at_utc`, and exact active **Backup Schedule**s + next trigger times so **Home Agent** and **Dashboard** always show identical state.
- `POST /api/backups/agent-sync` (`operation_id: push_backup_agent_sync`, **Bearer required**)
  - **Hermes-ready 2-way sync endpoint:** lets **Home Agent** update/acknowledge schedule changes with optimistic `expected_revision` check (`409` on conflict) and marks `updated_by: "home_agent"`.

### 3.7 `services/dashboard` Gateway (`:8000`) & `services/home-hermes` Contract
- `GET /health` (`operation_id: dashboard_health`)
- `GET /api/health` (`operation_id: get_aggregated_health`) — probes all 6 backend Services concurrently and returns aggregated health + latency.
- `GET /api/auth/status` (`operation_id: get_auth_status`) — returns `{"auth_configured": bool, "authenticated": bool}` (never exposes token!).
- `GET /api/prefs` / `PUT /api/prefs` (`operation_id: get_dashboard_prefs` / `update_dashboard_prefs`, `PUT` requires Bearer) — atomic UI preferences (`oled_pixel_shift`, `auto_dim_enabled`, `sleep_layout_compact`, `theme`: `burrow | oled-void | skylight-dusk | obsidian | black`, default `burrow`).
- `GET /api/agent/tools` (`operation_id: list_hermes_tools`) — returns the strict **Hermes-ready** tool allowlist from `services/home-hermes/tool-allowlist.json` (read tools, scoped-write tools, forbidden capabilities, Bearer auth header template).
- `GET /api/agent/openapi.json` (`operation_id: get_hermes_openapi`) — returns a unified, filtered **OpenAPI 3.1.0** document containing ONLY the allowlisted **Home Agent** endpoints mapped directly to the Gateway base URL (`http://<primary-host>:8000`), ready to import directly into Hermes!
