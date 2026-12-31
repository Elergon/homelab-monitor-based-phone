# Pocket Homelab — Hermes-Ready Home Agent API Kit

> **Important:** This folder does **NOT** install, configure, or start a Hermes runtime or daemon. It is a **Hermes-ready API contract and learning kit** so you can install Hermes yourself later and point it straight at your **Primary Host** **Dashboard** Gateway with a Bearer token.

---

## 1. Architecture: Isolated Home Agent

Per [ADR-0003](../../docs/adr/0003-isolated-home-agent-api-first.md), the **Home Agent** is intentionally isolated from your **Personal Agent**:

- **Home Agent** runs separately and can only call the allowlisted homelab **Service** endpoints listed in [`tool-allowlist.json`](./tool-allowlist.json). It has **no shell**, **no host filesystem browsing**, and **no access to Personal Agent memory or accounts**.
- Cloud inference uses **OpenCode Go** with model **`DeepSeek V4.1 Flash`** and a **Models only** API key stored locally in `.env` (never committed to Git).
- **Personal Agent** and **Paperclip** are surfaced strictly as read-only health metadata on the **Dashboard** and are never controlled through the Dashboard or Home Agent.

The repository includes isolated services behind the **Dashboard** Gateway on `:8000`:

| Service | Default port | Gateway prefix |
| :--- | :---: | :--- |
| `dashboard` | `8000` | `/`, `/api/health`, `/api/auth/*`, `/api/prefs`, `/api/agent/*`, reverse proxy to backends & `/go2rtc/*` |
| `sys-monitor` | `8001` | `/api/system/*`, `/api/display/*` |
| `service-registry` | `8002` | `/api/registry/*`, `/api/probes/*` |
| `clock-service` | `8003` | `/api/alarms/*`, `/api/timers/*`, `/api/clock/*` |
| `net-monitor` | `8004` | `/api/network/*`, `/api/wifi/*`, `/api/wol/*` |
| `cctv-bridge` | `8005` | `/api/cameras/*` |
| `backup-sync` | `8006` | `/api/backups/*` |

Use `http://<primary-host-ip>:8000/api/agent/openapi.json` as the single OpenAPI 3.1.0 import URL for Hermes.

---

## 2. Configuration Placeholders

Copy `.env.example` into your private local setup and replace the placeholders:

```env
HOME_AGENT_GATEWAY_URL=http://<primary-host-ip>:8000
API_BEARER_TOKEN=CHANGE_ME_GENERATE_32_BYTE_RANDOM_TOKEN
HOME_AGENT_PROVIDER=opencode-go
HOME_AGENT_MODEL=deepseek-v4.1-flash
OPENCODE_GO_MODELS_API_KEY=CHANGE_ME_MODELS_ONLY_API_KEY
```

Never commit real tokens or keys. The example file contains placeholders only.

---

## 3. Fetch the Hermes-Ready Contract

```bash
# 1) Machine-readable tool catalog + forbidden capabilities
curl -s http://<primary-host-ip>:8000/api/agent/tools

# 2) Unified OpenAPI 3.1.0 document (strictly filtered to allowlisted tools)
curl -s http://<primary-host-ip>:8000/api/agent/openapi.json
```

The OpenAPI document includes:

- Only allowlisted paths/methods from `tool-allowlist.json`
- `BearerAuth` HTTP bearer security injected on every scoped-write operation
- `x-home-agent-policy` metadata describing read/write rules and forbidden capabilities
- Clean offline fallback schemas if a backend **Service** is temporarily down

You can also inspect `GET /api/health` on the Dashboard Gateway for aggregated backend health.

---

## 4. Ready-to-Run `curl` Examples

Set shell variables locally (never paste real tokens into public chat or Git):

```bash
export HOMELAB_URL="http://<primary-host-ip>:8000"
export API_BEARER_TOKEN="<your-local-token>"
```

### Read-only homelab health & telemetry

```bash
# Aggregated health for all 6 backend Services
curl -s "$HOMELAB_URL/api/health"

# Primary Host battery, temperature, Thermal Guard, RAM, and storage
curl -s "$HOMELAB_URL/api/system/telemetry"

# Thermal Guard event history
curl -s "$HOMELAB_URL/api/system/thermal-events?limit=10"

# Service Registry entries with latest Service Probe result
curl -s "$HOMELAB_URL/api/registry/services"

# Clock Alarms and active Timers
curl -s "$HOMELAB_URL/api/alarms"
curl -s "$HOMELAB_URL/api/clock/now"

# Connectivity Blackbox and LAN Sweep summary
curl -s "$HOMELAB_URL/api/network/summary"
curl -s "$HOMELAB_URL/api/network/blackbox?hours=24"

# Camera Feeds
curl -s "$HOMELAB_URL/api/cameras"

# Backup health and inactive-by-default Backup Schedules
curl -s "$HOMELAB_URL/api/backups/status"
curl -s "$HOMELAB_URL/api/backups/schedules"
```

### Scoped write: create a Clock Alarm at 06:30 on weekdays

```bash
curl -s -X POST "$HOMELAB_URL/api/alarms" \
  -H "Authorization: Bearer $API_BEARER_TOKEN" \
  -H "Content-Type: application/json" \
  -d '{"label":"Wake Up","hour":6,"minute":30,"repeat_days":[0,1,2,3,4],"enabled":true,"mirror_samsung_clock":false}'
```

### Scoped write: start a 5-minute Timer

```bash
curl -s -X POST "$HOMELAB_URL/api/timers" \
  -H "Authorization: Bearer $API_BEARER_TOKEN" \
  -H "Content-Type: application/json" \
  -d '{"label":"Tea","duration_seconds":300}'
```

### Scoped write: 2-way Backup Schedule sync (`/api/backups/agent-sync`)

First read the canonical revision, then push an update with optimistic `expected_revision`:

```bash
# Read canonical revision + schedules
curl -s "$HOMELAB_URL/api/backups/agent-sync"

# Example: enable a Backup Schedule using its current revision (replace 1 with real revision)
curl -s -X POST "$HOMELAB_URL/api/backups/agent-sync" \
  -H "Authorization: Bearer $API_BEARER_TOKEN" \
  -H "Content-Type: application/json" \
  -d '{"expected_revision":1,"schedules":[{"schedule_id":"media-laptop-hourly-dashboard","enabled":true}]}'
```

If another client updated schedules first, the service returns HTTP `409` with `error.code = "revision_conflict"` and `current_revision`; re-read `/api/backups/agent-sync` and retry.

### Scoped write: trigger Main PC Wake-on-LAN (Worker Host)

```bash
curl -s -X POST "$HOMELAB_URL/api/wol/main-pc" \
  -H "Authorization: Bearer $API_BEARER_TOKEN"
```

Other scoped writes include speedtest, LAN Sweep, cache purge, Screen Timeout, Keep Awake Window, camera reconnect, and Backup Schedule runs — all listed in `tool-allowlist.json`.

---

## 5. Security Boundaries

**Allowlisted (1:1 in `tool-allowlist.json`):**

- Read tools (`GET`): aggregated health, Primary Host telemetry/Thermal Guard/Cache Quota/Screen Timeout, Service Registry/probes, clock/timers, network summary/Connectivity Blackbox/LAN Sweep/Wi-Fi QR, cameras/Recording Timeline, backup status/schedules/snapshots/agent-sync.
- Scoped write tools: Clock Alarm and Timer actions, speedtest, LAN Sweep, cache purge, Screen Timeout, Keep Awake Window, Backup Schedule update/agent-sync/run, Main PC WoL, camera reconnect.

**Explicitly forbidden capabilities:**

- `arbitrary_shell_execution`
- `host_filesystem_browsing`
- `dotenv_secret_modification`
- `personal_agent_control`
- `paperclip_control`
- `external_unallowlisted_http`

Read endpoints are open on trusted LAN/Tailscale. Every mutating request requires `Authorization: Bearer <API_BEARER_TOKEN>`; if the token is unset or still the placeholder `CHANGE_ME_GENERATE_32_BYTE_RANDOM_TOKEN`, mutating requests are rejected with HTTP `503` (`auth_not_configured`) unless `ALLOW_INSECURE_DEV_TOKEN=true` is explicitly set for local tests.

---

## 6. Connecting Hermes Yourself Later

1. Install Hermes separately using its own official instructions (not included here).
2. Configure its OpenAPI/tool source to `http://<primary-host-ip>:8000/api/agent/openapi.json`.
3. Configure the Bearer token header `Authorization: Bearer <API_BEARER_TOKEN>` for write operations.
4. Optionally review `/api/agent/tools` to confirm only allowlisted tools are exposed.
5. Start with read-only queries (`GET /api/health`, `GET /api/system/telemetry`), then test scoped writes like creating a Timer.
