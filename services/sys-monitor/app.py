"""Pocket Homelab — sys-monitor Service (:8001).

Primary Host telemetry, Thermal Guard, Cache Quota watchdog, and Screen Timeout /
Keep Awake Window control. Hermes-ready OpenAPI 3.1 endpoint definitions follow
docs/api-contract.md Section 3.1.
"""

from __future__ import annotations

import asyncio
import hmac
import inspect
import os
import threading
import time
from contextlib import asynccontextmanager, suppress
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Literal

from fastapi import Body, FastAPI, HTTPException, Query, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from pydantic import BaseModel, ConfigDict, Field
from starlette.exceptions import HTTPException as StarletteHTTPException

from battery_guard import BatteryGuard
from display import AndroidSettingsAdapter, DisplayManager
from storage import ThermalEventStore
from telemetry import (
    CacheManager,
    TelemetryReader,
    build_telemetry,
    utc_now_iso,
)

SERVICE_NAME = "sys-monitor"
SERVICE_VERSION = "1.0.0"
PLACEHOLDER_TOKEN = "CHANGE_ME_GENERATE_32_BYTE_RANDOM_TOKEN"
MUTATING_METHODS = {"POST", "PUT", "PATCH", "DELETE"}


# ---------------------------------------------------------------------------
# Settings
# ---------------------------------------------------------------------------

def _env_int(env: dict[str, str] | os._Environ[str], key: str, default: int) -> int:
    try:
        return int(float(env.get(key, default)))
    except (TypeError, ValueError):
        return default


def _env_float(env: dict[str, str] | os._Environ[str], key: str, default: float) -> float:
    try:
        return float(env.get(key, default))
    except (TypeError, ValueError):
        return default


def _env_bool(env: dict[str, str] | os._Environ[str], key: str, default: bool = False) -> bool:
    raw = env.get(key)
    if raw is None:
        return default
    return str(raw).strip().lower() in {"1", "true", "yes", "on"}


@dataclass
class Settings:
    data_dir: Path
    logs_dir: Path
    cache_dir: Path
    api_bearer_token: str
    allow_insecure_dev_token: bool
    thermal_warn_c: float
    thermal_critical_c: float
    default_screen_timeout_ms: int
    keep_awake_timeout_ms: int
    log_quota_bytes: int
    cctv_quota_bytes: int
    temp_quota_bytes: int
    snapshot_quota_bytes: int
    battery_guard_poll_seconds: float = 30.0
    battery_guard_autostart: bool = True

    @classmethod
    def from_env(cls, env: dict[str, str] | os._Environ[str] | None = None) -> "Settings":
        source = os.environ if env is None else env
        mib = 1024 * 1024
        return cls(
            data_dir=Path(source.get("DATA_DIR", "./data")),
            logs_dir=Path(source.get("LOGS_DIR", "./logs")),
            cache_dir=Path(source.get("CACHE_DIR", "./caches")),
            api_bearer_token=str(source.get("API_BEARER_TOKEN", "")),
            allow_insecure_dev_token=_env_bool(source, "ALLOW_INSECURE_DEV_TOKEN", False),
            thermal_warn_c=_env_float(source, "THERMAL_WARN_C", 40.0),
            thermal_critical_c=_env_float(source, "THERMAL_CRITICAL_C", 43.0),
            default_screen_timeout_ms=_env_int(source, "DEFAULT_SCREEN_TIMEOUT_MS", 120_000),
            keep_awake_timeout_ms=_env_int(source, "KEEP_AWAKE_TIMEOUT_MS", 1_800_000),
            log_quota_bytes=int(_env_float(source, "LOG_QUOTA_MB_PER_SERVICE", 25.0) * mib),
            cctv_quota_bytes=int(_env_float(source, "CCTV_CACHE_QUOTA_MB", 1024.0) * mib),
            temp_quota_bytes=int(_env_float(source, "TEMP_CACHE_QUOTA_MB", 100.0) * mib),
            snapshot_quota_bytes=int(_env_float(source, "SNAPSHOT_CACHE_QUOTA_MB", 1024.0) * mib),
            battery_guard_poll_seconds=max(
                0.05, _env_float(source, "BATTERY_GUARD_POLL_SECONDS", 30.0)
            ),
            battery_guard_autostart=_env_bool(source, "BATTERY_GUARD_AUTOSTART", True),
        )


# ---------------------------------------------------------------------------
# Pydantic schemas
# ---------------------------------------------------------------------------

class HealthResponse(BaseModel):
    service: str = Field(description="Canonical Service name.")
    status: str = Field(description="Service health status.")
    version: str = Field(description="Service version.")
    uptime_seconds: float = Field(description="Service process uptime in seconds.")
    timestamp_utc: str = Field(description="Current UTC timestamp (ISO-8601).")
    details: dict[str, Any] = Field(default_factory=dict, description="Additional details.")


class BatteryInfo(BaseModel):
    percentage: float = Field(description="Battery charge percentage.")
    temperature_c: float = Field(description="Battery temperature in degrees Celsius.")
    plugged: str = Field(description="Power plug state reported by the Primary Host.")
    status: str = Field(description="Battery charging status.")
    health: str = Field(description="Battery health label.")
    source: str = Field(description="Telemetry source (termux-battery-status, sysfs, or fallback).")


class ThermalGuardInfo(BaseModel):
    state: Literal["ok", "warning", "critical"] = Field(description="Thermal Guard state.")
    temperature_c: float = Field(description="Battery temperature used for classification.")
    warn_c: float = Field(description="Configured warning threshold in degrees Celsius.")
    critical_c: float = Field(description="Configured critical threshold in degrees Celsius.")
    shed_non_essential_load: bool = Field(
        description="True when Thermal Guard requires shedding non-essential background load."
    )


class MemoryInfo(BaseModel):
    total_mb: float
    used_mb: float
    available_mb: float
    percent: float


class StorageInfo(BaseModel):
    total_gb: float
    used_gb: float
    free_gb: float
    percent: float


class BatteryGuardSummary(BaseModel):
    enabled: bool = True
    tier: str = "normal"
    current_tier: str
    manual_start_required: bool
    action: str
    last_battery_percent: float | None = None
    last_plugged: str | None = None
    last_transition_utc: str | None = None
    last_notified_tier: str | None = None
    poweroff_attempted: bool = False
    poweroff_result: str | None = None
    recent_events: list[dict[str, Any]] = Field(default_factory=list)
    checked_at_utc: str | None = None


class BatteryGuardChannelView(BaseModel):
    enabled: bool
    configured: bool
    masked_target: str


class BatteryGuardStatusResponse(BatteryGuardSummary):
    only_when_discharging: bool
    tier1_shed_percent: float
    tier2_stop_all_percent: float
    tier3_shutdown_percent: float
    non_essential_services: list[str]
    attempt_device_poweroff: bool
    channels: dict[str, BatteryGuardChannelView]
    config: dict[str, Any]


class BatteryGuardChannelUpdate(BaseModel):
    model_config = ConfigDict(extra="forbid")
    enabled: bool | None = None
    label: str | None = None
    bot_token: str | None = None
    chat_id: str | None = None
    webhook_url: str | None = None
    server_url: str | None = None
    topic: str | None = None
    token: str | None = None
    url: str | None = None
    auth_header: str | None = None


class BatteryGuardConfigUpdate(BaseModel):
    model_config = ConfigDict(extra="forbid")
    enabled: bool | None = None
    only_when_discharging: bool | None = None
    tier1_shed_percent: float | None = Field(default=None, ge=0, le=100)
    tier2_stop_all_percent: float | None = Field(default=None, ge=0, le=100)
    tier3_shutdown_percent: float | None = Field(default=None, ge=0, le=100)
    non_essential_services: list[str] | None = None
    attempt_device_poweroff: bool | None = None
    channels: dict[str, BatteryGuardChannelUpdate] | None = None


class BatteryGuardTestNotifyRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    message: str | None = None
    tier: str | None = None
    title: str | None = None
    event: str | None = None
    battery_percent: float | None = None


class BatteryGuardTestNotifyResponse(BaseModel):
    sent: bool
    message: str
    tier: str
    results: dict[str, Any] = Field(default_factory=dict)
    channels: dict[str, BatteryGuardChannelView] = Field(default_factory=dict)


class BatteryGuardSimulateRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    percentage: float = Field(..., ge=0, le=100)
    plugged: str = "UNPLUGGED"
    status: str = "DISCHARGING"
    dry_run: bool = True


class BatteryGuardSimulateResponse(BatteryGuardSummary):
    dry_run: bool = True
    transitioned: bool = False
    previous_tier: str | None = None
    previous_action: str | None = None
    is_discharging: bool = False
    notified: bool = False
    would_notify: bool = False
    would_poweroff: bool = False
    notification: dict[str, Any] | None = None


class TelemetryResponse(BaseModel):
    timestamp_utc: str
    host_model: str
    battery: BatteryInfo
    thermal_guard: ThermalGuardInfo
    memory: MemoryInfo
    storage: StorageInfo
    uptime_seconds: float
    battery_guard: BatteryGuardSummary | None = None


class ThermalEventItem(BaseModel):
    id: int
    timestamp_utc: str
    state: str
    temperature_c: float
    warn_c: float
    critical_c: float
    message: str
    battery_percentage: float | None = None
    recorded_at_epoch: float


class ThermalEventsResponse(BaseModel):
    events: list[ThermalEventItem]
    count: int


class CacheQuotaItem(BaseModel):
    name: str
    used_bytes: int
    used_mb: float
    quota_bytes: int
    quota_mb: float
    percent: float
    file_count: int
    over_quota: bool


class CacheReport(BaseModel):
    timestamp_utc: str
    categories: list[CacheQuotaItem]
    total_used_bytes: int
    total_quota_bytes: int
    over_quota: bool


class PurgeCachesRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    scope: Literal["all", "logs", "cctv", "temp"] = Field(
        default="all", description="Cache category scope to prune FIFO."
    )


class PrunedCategory(BaseModel):
    name: str
    freed_bytes: int
    freed_files: int


class PurgeCachesResponse(BaseModel):
    scope: str
    freed_bytes: int
    freed_files: int
    pruned: list[PrunedCategory]
    summary: CacheReport


class DisplayStatusResponse(BaseModel):
    timeout_ms: int = Field(description="Current effective Screen Timeout in milliseconds.")
    baseline_timeout_ms: int = Field(description="Persisted baseline Screen Timeout in milliseconds.")
    keep_awake_active: bool = Field(description="Whether a Keep Awake Window is active.")
    keep_awake_expires_at_utc: str | None = Field(
        default=None, description="UTC expiry timestamp of the Keep Awake Window, if active."
    )
    keep_awake_remaining_seconds: float = Field(
        description="Remaining seconds in the active Keep Awake Window (0 when inactive)."
    )
    adb_permission_ready: bool = Field(
        description="Whether Android settings commands are reachable (ADB WRITE_SECURE_SETTINGS grant)."
    )


class SetScreenTimeoutRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    timeout_ms: int = Field(..., ge=15_000, le=1_800_000, description="Baseline Screen Timeout in milliseconds.")


class ExtendKeepAwakeRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    minutes: int = Field(default=10, ge=1, le=60, description="Minutes to add to the Keep Awake Window.")


# ---------------------------------------------------------------------------
# Error helpers & middleware
# ---------------------------------------------------------------------------

def api_error(status_code: int, code: str, message: str) -> HTTPException:
    return HTTPException(status_code=status_code, detail={"error": {"code": code, "message": message}})


def install_common_handlers(app: FastAPI) -> None:
    @app.exception_handler(StarletteHTTPException)
    async def http_exception_handler(_request: Request, exc: StarletteHTTPException) -> JSONResponse:
        detail = exc.detail
        if isinstance(detail, dict) and isinstance(detail.get("error"), dict):
            content = detail
        else:
            default_codes = {
                400: "bad_request",
                401: "unauthorized",
                403: "forbidden",
                404: "not_found",
                405: "method_not_allowed",
                409: "conflict",
                422: "validation_error",
                429: "rate_limited",
                503: "service_unavailable",
            }
            code = default_codes.get(exc.status_code, "http_error")
            content = {"error": {"code": code, "message": str(detail)}}
        return JSONResponse(status_code=exc.status_code, content=content, headers=exc.headers)

    @app.exception_handler(RequestValidationError)
    async def validation_exception_handler(_request: Request, exc: RequestValidationError) -> JSONResponse:
        parts = []
        for err in exc.errors():
            location = ".".join(str(item) for item in err.get("loc", []))
            parts.append(f"{location}: {err.get('msg', 'invalid value')}")
        message = "Request validation failed"
        if parts:
            message = f"{message}: {'; '.join(parts)}"
        return JSONResponse(
            status_code=422,
            content={"error": {"code": "validation_error", "message": message}},
        )


def install_security_middleware(app: FastAPI) -> None:
    @app.middleware("http")
    async def security_middleware(request: Request, call_next):
        settings: Settings = request.app.state.settings
        if request.method.upper() in MUTATING_METHODS:
            expected = (settings.api_bearer_token or "").strip()
            if not expected or expected == PLACEHOLDER_TOKEN:
                if not settings.allow_insecure_dev_token:
                    response = JSONResponse(
                        status_code=503,
                        content={
                            "error": {
                                "code": "auth_not_configured",
                                "message": "API_BEARER_TOKEN is not configured for mutating requests.",
                            }
                        },
                    )
                    response.headers["X-Content-Type-Options"] = "nosniff"
                    if request.url.path.startswith("/api/") or request.url.path == "/health":
                        response.headers["Cache-Control"] = "no-store"
                    return response
            else:
                header = request.headers.get("authorization", "")
                parts = header.split(None, 1)
                provided = parts[1].strip() if len(parts) == 2 and parts[0].lower() == "bearer" else ""
                valid = bool(provided) and hmac.compare_digest(
                    provided.encode("utf-8"), expected.encode("utf-8")
                )
                if not valid:
                    response = JSONResponse(
                        status_code=401,
                        content={
                            "error": {
                                "code": "unauthorized",
                                "message": "Valid Bearer token required for mutating requests.",
                            }
                        },
                    )
                    response.headers["X-Content-Type-Options"] = "nosniff"
                    if request.url.path.startswith("/api/") or request.url.path == "/health":
                        response.headers["Cache-Control"] = "no-store"
                    return response
        response = await call_next(request)
        response.headers["X-Content-Type-Options"] = "nosniff"
        if request.url.path == "/health" or request.url.path.startswith("/api/"):
            response.headers["Cache-Control"] = "no-store"
        return response


# ---------------------------------------------------------------------------
# Thermal event debounce
# ---------------------------------------------------------------------------

class ThermalDebouncer:
    """Suppresses duplicate Thermal Guard SQLite inserts for identical reads."""

    def __init__(self, min_temp_delta_c: float = 0.5, max_age_seconds: float = 60.0) -> None:
        self.min_temp_delta_c = min_temp_delta_c
        self.max_age_seconds = max_age_seconds
        self._lock = threading.Lock()
        self._last_state: str | None = None
        self._last_temp: float | None = None
        self._last_at: float | None = None

    def should_record(self, state: str, temperature_c: float, now: float) -> bool:
        with self._lock:
            if state not in {"warning", "critical"}:
                self._last_state = state
                self._last_temp = temperature_c
                self._last_at = now
                return False
            if (
                self._last_state == state
                and self._last_temp is not None
                and abs(temperature_c - self._last_temp) < self.min_temp_delta_c
                and self._last_at is not None
                and (now - self._last_at) < self.max_age_seconds
            ):
                return False
            self._last_state = state
            self._last_temp = temperature_c
            self._last_at = now
            return True


# ---------------------------------------------------------------------------
# App factory
# ---------------------------------------------------------------------------

def create_app(
    settings: Settings | None = None,
    *,
    telemetry_reader: TelemetryReader | None = None,
    display_manager: DisplayManager | None = None,
    battery_guard: BatteryGuard | None = None,
) -> FastAPI:
    cfg = settings or Settings.from_env()
    started_at = time.monotonic()

    reader = telemetry_reader or TelemetryReader(cfg.data_dir)
    guard = battery_guard or BatteryGuard(cfg.data_dir, env=os.environ)
    thermal_store = ThermalEventStore(cfg.data_dir / "thermal_events.db")
    cache_manager = CacheManager(
        cfg.logs_dir,
        cfg.cache_dir,
        log_quota_bytes=cfg.log_quota_bytes,
        cctv_quota_bytes=cfg.cctv_quota_bytes,
        temp_quota_bytes=cfg.temp_quota_bytes,
        snapshot_quota_bytes=cfg.snapshot_quota_bytes,
    )
    if display_manager is None:
        adapter = AndroidSettingsAdapter()
        display_manager = DisplayManager(
            cfg.data_dir / "display_state.json",
            adapter,
            default_timeout_ms=cfg.default_screen_timeout_ms,
            keep_awake_timeout_ms=cfg.keep_awake_timeout_ms,
        )
    debouncer = ThermalDebouncer()

    async def _expiry_loop() -> None:
        while True:
            await asyncio.sleep(1.0)
            try:
                display_manager.restore_if_expired()
            except Exception:
                pass

    async def _battery_guard_loop() -> None:
        interval = max(0.05, float(cfg.battery_guard_poll_seconds))
        while True:
            await asyncio.sleep(interval)
            try:
                battery = reader.read_battery()
                await guard.evaluate_async(
                    percentage=float(battery.get("percentage", 100.0)),
                    plugged=str(battery.get("plugged", "UNKNOWN")),
                    status=str(battery.get("status", "UNKNOWN")),
                )
            except asyncio.CancelledError:
                raise
            except Exception:  # noqa: BLE001 - periodic guard never crashes sys-monitor
                pass

    @asynccontextmanager
    async def lifespan(_app: FastAPI):
        cache_manager.ensure_dirs()
        display_manager.restore_if_expired()
        task = asyncio.create_task(_expiry_loop())
        guard_task = asyncio.create_task(_battery_guard_loop()) if cfg.battery_guard_autostart else None
        try:
            yield
        finally:
            task.cancel()
            with suppress(asyncio.CancelledError):
                await task
            if guard_task is not None:
                guard_task.cancel()
                with suppress(asyncio.CancelledError):
                    await guard_task

    app = FastAPI(
        title="Pocket Homelab — sys-monitor",
        description=(
            "Primary Host telemetry, Thermal Guard, Cache Quota watchdog, and "
            "Screen Timeout / Keep Awake Window control for the Pocket Homelab."
        ),
        version=SERVICE_VERSION,
        lifespan=lifespan,
    )
    app.state.settings = cfg
    app.state.telemetry = reader
    app.state.thermal_store = thermal_store
    app.state.cache_manager = cache_manager
    app.state.display_manager = display_manager
    app.state.thermal_debouncer = debouncer
    app.state.battery_guard = guard

    install_common_handlers(app)
    install_security_middleware(app)

    # -- Health -----------------------------------------------------------
    @app.get(
        "/health",
        response_model=HealthResponse,
        operation_id="sys_monitor_health",
        summary="Check sys-monitor Service health",
        description="Returns the health, version, uptime, and UTC timestamp of the sys-monitor Service.",
        tags=["health"],
    )
    def sys_monitor_health() -> dict[str, Any]:
        return {
            "service": SERVICE_NAME,
            "status": "ok",
            "version": SERVICE_VERSION,
            "uptime_seconds": round(time.monotonic() - started_at, 2),
            "timestamp_utc": utc_now_iso(),
            "details": {"thermal_events_stored": thermal_store.count_events()},
        }

    # -- Telemetry & Thermal Guard ---------------------------------------
    @app.get(
        "/api/system/telemetry",
        response_model=TelemetryResponse,
        operation_id="get_system_telemetry",
        summary="Get Primary Host telemetry and Thermal Guard state",
        description=(
            "Returns Primary Host battery, Thermal Guard classification, memory, storage, "
            "uptime, and host model. Automatically records debounced Thermal Guard warning "
            "or critical events in SQLite."
        ),
        tags=["system"],
    )
    def get_system_telemetry(request: Request) -> dict[str, Any]:
        current: Settings = request.app.state.settings
        data = build_telemetry(
            request.app.state.telemetry,
            current.thermal_warn_c,
            current.thermal_critical_c,
        )
        guard = data["thermal_guard"]
        battery = data["battery"]
        now_epoch = time.time()
        if debouncer.should_record(guard["state"], float(battery["temperature_c"]), now_epoch):
            thermal_store.record_event(
                timestamp_utc=data["timestamp_utc"],
                state=guard["state"],
                temperature_c=float(battery["temperature_c"]),
                warn_c=current.thermal_warn_c,
                critical_c=current.thermal_critical_c,
                message=f"Thermal Guard {guard['state']} at {float(battery['temperature_c']):.1f}C",
                battery_percentage=float(battery.get("percentage", 0.0)),
                recorded_at_epoch=now_epoch,
            )
        try:
            data["battery_guard"] = request.app.state.battery_guard.summary()
        except Exception:  # noqa: BLE001
            data["battery_guard"] = None
        return data

    @app.get(
        "/api/system/thermal-events",
        response_model=ThermalEventsResponse,
        operation_id="list_thermal_events",
        summary="List recent Thermal Guard events",
        description="Returns recent Thermal Guard warning and critical events persisted in SQLite.",
        tags=["system"],
    )
    def list_thermal_events(
        request: Request,
        limit: int = Query(default=50, ge=1, le=500, description="Maximum number of events to return."),
    ) -> dict[str, Any]:
        events = thermal_store.list_events(limit)
        return {"events": events, "count": len(events)}

    # -- Cache Quota ------------------------------------------------------
    @app.get(
        "/api/system/caches",
        response_model=CacheReport,
        operation_id="get_cache_quotas",
        summary="Get Cache Quota usage report",
        description=(
            "Returns disk usage versus configured Cache Quota for logs, cctv_cache, "
            "temp, and snapshots categories."
        ),
        tags=["system"],
    )
    def get_cache_quotas() -> dict[str, Any]:
        return cache_manager.scan()

    @app.post(
        "/api/system/caches/purge",
        response_model=PurgeCachesResponse,
        operation_id="purge_caches",
        summary="Prune caches FIFO within Cache Quota",
        description=(
            "Safely prunes oldest files FIFO inside configured logs and cache roots for the "
            "requested scope. Requires Bearer authentication."
        ),
        tags=["system"],
    )
    def purge_caches(
        payload: PurgeCachesRequest | None = Body(default=None),
    ) -> dict[str, Any]:
        scope = payload.scope if payload is not None else "all"
        return cache_manager.prune(scope)

    # -- Display Timeout & Keep Awake Window ------------------------------
    @app.get(
        "/api/display/timeout",
        response_model=DisplayStatusResponse,
        operation_id="get_screen_timeout",
        summary="Get current Screen Timeout and Keep Awake Window state",
        description=(
            "Returns the current Screen Timeout, persisted baseline, Keep Awake Window "
            "expiry and remaining seconds, and ADB settings permission readiness."
        ),
        tags=["display"],
    )
    def get_screen_timeout(request: Request) -> dict[str, Any]:
        return request.app.state.display_manager.status()

    @app.post(
        "/api/display/timeout",
        response_model=DisplayStatusResponse,
        operation_id="set_screen_timeout",
        summary="Set baseline Screen Timeout",
        description=(
            "Updates the baseline Screen Timeout via Android settings put system "
            "screen_off_timeout and persists it atomically. Requires Bearer authentication."
        ),
        tags=["display"],
    )
    def set_screen_timeout(payload: SetScreenTimeoutRequest, request: Request) -> dict[str, Any]:
        try:
            return request.app.state.display_manager.set_baseline(payload.timeout_ms)
        except ValueError as exc:
            raise api_error(422, "invalid_timeout", str(exc)) from exc

    @app.post(
        "/api/display/keep-awake",
        response_model=DisplayStatusResponse,
        operation_id="extend_keep_awake",
        summary="Start or extend a Keep Awake Window",
        description=(
            "Activates or extends a temporary Keep Awake Window by the requested minutes, "
            "sets a temporary timeout, and schedules automatic restoration of the baseline "
            "Screen Timeout on expiry. Requires Bearer authentication."
        ),
        tags=["display"],
    )
    def extend_keep_awake(payload: ExtendKeepAwakeRequest, request: Request) -> dict[str, Any]:
        try:
            return request.app.state.display_manager.extend_keep_awake(payload.minutes)
        except ValueError as exc:
            raise api_error(422, "invalid_minutes", str(exc)) from exc

    @app.post(
        "/api/display/keep-awake/cancel",
        response_model=DisplayStatusResponse,
        operation_id="cancel_keep_awake",
        summary="Cancel the Keep Awake Window",
        description=(
            "Immediately cancels the active Keep Awake Window and restores the persisted "
            "baseline Screen Timeout. Requires Bearer authentication."
        ),
        tags=["display"],
    )
    def cancel_keep_awake(request: Request) -> dict[str, Any]:
        return request.app.state.display_manager.cancel_keep_awake()

    # -- Phone-Only 3-Tier Battery Guard ----------------------------------
    @app.get(
        "/api/system/battery-guard",
        response_model=BatteryGuardStatusResponse,
        operation_id="get_battery_guard_status",
        summary="Get Battery Guard status and policy",
        description=(
            "Returns the persisted phone-only 3-tier Battery Guard state, current action, "
            "policy thresholds, recent events, and redacted notification channel status. "
            "Never returns notification secrets."
        ),
        tags=["system"],
    )
    def get_battery_guard_status(request: Request) -> dict[str, Any]:
        return request.app.state.battery_guard.status()

    @app.put(
        "/api/system/battery-guard/config",
        response_model=BatteryGuardStatusResponse,
        operation_id="update_battery_guard_config",
        summary="Update Battery Guard policy and channel flags",
        description=(
            "Atomically updates Battery Guard policy thresholds, non-essential Service list, "
            "poweroff attempt flag, and notification channel enable flags/secrets (secrets "
            "persisted with chmod 600 and never returned). Requires Bearer authentication."
        ),
        tags=["system"],
    )
    def update_battery_guard_config(
        payload: BatteryGuardConfigUpdate, request: Request
    ) -> dict[str, Any]:
        try:
            return request.app.state.battery_guard.update_config(payload.model_dump(exclude_unset=True))
        except ValueError as exc:
            raise api_error(422, "invalid_battery_guard_config", str(exc)) from exc

    @app.post(
        "/api/system/battery-guard/test-notify",
        response_model=BatteryGuardTestNotifyResponse,
        operation_id="test_battery_guard_notification",
        summary="Send a Battery Guard test notification",
        description=(
            "Dispatches a test notification across enabled Battery Guard channels using the "
            "configured dispatcher without persisting state transitions. Requires Bearer authentication."
        ),
        tags=["system"],
    )
    async def test_battery_guard_notification(
        request: Request,
        payload: BatteryGuardTestNotifyRequest | None = Body(default=None),
    ) -> dict[str, Any]:
        kwargs: dict[str, Any] = {}
        if payload is not None:
            if payload.message is not None:
                kwargs["message"] = payload.message
            if payload.tier is not None:
                kwargs["tier"] = payload.tier
            if payload.title is not None:
                kwargs["title"] = payload.title
            if payload.event is not None:
                kwargs["event"] = payload.event
            if payload.battery_percent is not None:
                kwargs["battery_percent"] = payload.battery_percent
        guard_instance = request.app.state.battery_guard
        if hasattr(guard_instance, "test_notification_async"):
            return await guard_instance.test_notification_async(**kwargs)
        result = guard_instance.test_notification(**kwargs)
        if inspect.isawaitable(result):
            return await result
        return result

    @app.post(
        "/api/system/battery-guard/simulate",
        response_model=BatteryGuardSimulateResponse,
        operation_id="simulate_battery_guard",
        summary="Simulate Battery Guard at a battery percentage",
        description=(
            "Evaluates the 3-tier Battery Guard state machine for a synthetic battery reading. "
            "Defaults to dry_run=true without mutating persisted state or sending alerts. "
            "Requires Bearer authentication."
        ),
        tags=["system"],
    )
    async def simulate_battery_guard(
        payload: BatteryGuardSimulateRequest, request: Request
    ) -> dict[str, Any]:
        guard_instance = request.app.state.battery_guard
        if payload.dry_run:
            return guard_instance.simulate(
                percentage=payload.percentage,
                plugged=payload.plugged,
                status=payload.status,
                dry_run=True,
            )
        return await guard_instance.evaluate_async(
            percentage=payload.percentage,
            plugged=payload.plugged,
            status=payload.status,
        )

    @app.post(
        "/api/system/battery-guard/resume",
        response_model=BatteryGuardStatusResponse,
        operation_id="resume_from_battery_guard",
        summary="Resume from a Battery Guard shutdown lock",
        description=(
            "Clears manual_start_required, resets the current tier to normal, and resets the "
            "watchdog action file to normal. Requires Bearer authentication."
        ),
        tags=["system"],
    )
    def resume_from_battery_guard(request: Request) -> dict[str, Any]:
        return request.app.state.battery_guard.resume()

    return app


app = create_app()
