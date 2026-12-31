"""Pocket Homelab — clock-service Service (:8003).

Canonical Clock Alarm and absolute-UTC Timer service with background scheduler,
Termux audio/notification ringing, and optional Samsung Clock mirroring.
Hermes-ready OpenAPI 3.1 endpoints follow docs/api-contract.md Section 3.3.
"""

from __future__ import annotations

import hmac
import os
import time
from contextlib import asynccontextmanager
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, Literal

from fastapi import Body, FastAPI, HTTPException, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from pydantic import BaseModel, ConfigDict, Field, field_validator
from starlette.exceptions import HTTPException as StarletteHTTPException

from scheduler import (
    AlarmNotifier,
    ClockScheduler,
    SamsungClockMirror,
    compute_next_trigger,
    resolve_timezone,
    resolve_timezone_name,
)
from store import ClockStore

SERVICE_NAME = "clock-service"
SERVICE_VERSION = "1.0.0"
PLACEHOLDER_TOKEN = "CHANGE_ME_GENERATE_32_BYTE_RANDOM_TOKEN"
MUTATING_METHODS = {"POST", "PUT", "PATCH", "DELETE"}
TIMER_STATUSES = {"running", "paused", "ringing", "completed", "cancelled"}


def utc_iso(epoch: float | None = None) -> str:
    moment = datetime.fromtimestamp(time.time() if epoch is None else epoch, tz=timezone.utc)
    return moment.strftime("%Y-%m-%dT%H:%M:%SZ")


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
            content = {
                "error": {
                    "code": default_codes.get(exc.status_code, "http_error"),
                    "message": str(detail),
                }
            }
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


def api_error(status_code: int, code: str, message: str) -> HTTPException:
    return HTTPException(status_code=status_code, detail={"error": {"code": code, "message": message}})


@dataclass
class Settings:
    data_dir: Path
    api_bearer_token: str
    allow_insecure_dev_token: bool
    timezone: str
    default_alarm_sound_uri: str

    @classmethod
    def from_env(cls, env: dict[str, str] | os._Environ[str] | None = None) -> "Settings":
        source = os.environ if env is None else env
        return cls(
            data_dir=Path(source.get("DATA_DIR", "./data")),
            api_bearer_token=str(source.get("API_BEARER_TOKEN", "")),
            allow_insecure_dev_token=str(source.get("ALLOW_INSECURE_DEV_TOKEN", "")).strip().lower()
            in {"1", "true", "yes", "on"},
            timezone=resolve_timezone_name(source.get("TIMEZONE"), env=source),
            default_alarm_sound_uri=str(source.get("DEFAULT_ALARM_SOUND_URI", "alarm")).strip()
            or "alarm",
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
# Pydantic schemas
# ---------------------------------------------------------------------------

class HealthResponse(BaseModel):
    service: str
    status: str
    version: str
    uptime_seconds: float
    timestamp_utc: str
    details: dict[str, Any] = Field(default_factory=dict)


class AlarmCreate(BaseModel):
    model_config = ConfigDict(extra="forbid")
    label: str = Field(default="Alarm", min_length=1, max_length=120, description="Clock Alarm label.")
    hour: int = Field(..., ge=0, le=23, description="Local hour (0-23).")
    minute: int = Field(..., ge=0, le=59, description="Local minute (0-59).")
    repeat_days: list[int] = Field(
        default_factory=list,
        description="Repeat weekdays (0=Mon .. 6=Sun); empty means one-shot.",
    )
    enabled: bool = Field(default=True, description="Whether the Clock Alarm is enabled.")
    mirror_samsung_clock: bool = Field(
        default=False, description="Optionally mirror this Clock Alarm to Samsung Clock (one-way)."
    )
    sound_uri: str | None = Field(default=None, max_length=2048, description="Optional custom alarm sound URI.")

    @field_validator("label")
    @classmethod
    def _clean_label(cls, value: str) -> str:
        stripped = value.strip()
        if not stripped:
            raise ValueError("label must not be blank")
        return stripped

    @field_validator("repeat_days")
    @classmethod
    def _clean_repeat_days(cls, value: list[int]) -> list[int]:
        for day in value:
            if day < 0 or day > 6:
                raise ValueError("repeat_days values must be between 0 (Mon) and 6 (Sun)")
        return sorted({int(day) for day in value})

    @field_validator("sound_uri")
    @classmethod
    def _clean_sound(cls, value: str | None) -> str | None:
        if value is None:
            return None
        stripped = value.strip()
        return stripped or None


class AlarmUpdate(BaseModel):
    model_config = ConfigDict(extra="forbid")
    label: str | None = Field(default=None, min_length=1, max_length=120)
    hour: int | None = Field(default=None, ge=0, le=23)
    minute: int | None = Field(default=None, ge=0, le=59)
    repeat_days: list[int] | None = None
    enabled: bool | None = None
    mirror_samsung_clock: bool | None = None
    sound_uri: str | None = Field(default=None, max_length=2048)

    @field_validator("label")
    @classmethod
    def _clean_label(cls, value: str | None) -> str | None:
        if value is None:
            return None
        stripped = value.strip()
        if not stripped:
            raise ValueError("label must not be blank")
        return stripped

    @field_validator("repeat_days")
    @classmethod
    def _clean_repeat_days(cls, value: list[int] | None) -> list[int] | None:
        if value is None:
            return None
        for day in value:
            if day < 0 or day > 6:
                raise ValueError("repeat_days values must be between 0 (Mon) and 6 (Sun)")
        return sorted({int(day) for day in value})

    @field_validator("sound_uri")
    @classmethod
    def _clean_sound(cls, value: str | None) -> str | None:
        if value is None:
            return None
        stripped = value.strip()
        return stripped or None


class SnoozeAlarmRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    minutes: int = Field(default=5, ge=1, le=60, description="Minutes until the snoozed Clock Alarm rings again.")


class AlarmResponse(BaseModel):
    id: int
    label: str
    hour: int
    minute: int
    repeat_days: list[int]
    enabled: bool
    mirror_samsung_clock: bool
    sound_uri: str | None = None
    snoozed_until_utc: float | None = None
    ringing: bool = False
    next_trigger_at_utc: float | None = None
    samsung_mirror_status: str | None = None


class AlarmListResponse(BaseModel):
    alarms: list[AlarmResponse]
    count: int


class DeleteEntityResponse(BaseModel):
    deleted: bool
    id: int


class TimerCreate(BaseModel):
    model_config = ConfigDict(extra="forbid")
    label: str = Field(default="Timer", min_length=1, max_length=120, description="Timer label.")
    duration_seconds: int = Field(
        ..., gt=0, le=31_536_000, description="Countdown duration in seconds."
    )

    @field_validator("label")
    @classmethod
    def _clean_label(cls, value: str) -> str:
        stripped = value.strip()
        if not stripped:
            raise ValueError("label must not be blank")
        return stripped


class TimerResponse(BaseModel):
    id: int
    label: str
    duration_seconds: int
    expires_at_utc: float
    remaining_seconds: float
    status: Literal["running", "paused", "ringing", "completed", "cancelled"]
    paused_remaining_seconds: float | None = None


class TimerListResponse(BaseModel):
    timers: list[TimerResponse]
    count: int
    timestamp_utc: str


class ClockNowResponse(BaseModel):
    now_utc: str
    now_utc_epoch: float
    local_time: str
    timezone: str
    next_alarm: AlarmResponse | None = None
    next_alarm_at_utc: float | None = None
    active_timers: list[TimerResponse]
    ringing_alarm_ids: list[int]
    ringing_timer_ids: list[int]


# ---------------------------------------------------------------------------
# Response helpers
# ---------------------------------------------------------------------------

def _alarm_dict(alarm: dict[str, Any], now: float, tz) -> dict[str, Any]:
    return {
        "id": alarm["id"],
        "label": alarm["label"],
        "hour": alarm["hour"],
        "minute": alarm["minute"],
        "repeat_days": list(alarm["repeat_days"]),
        "enabled": bool(alarm["enabled"]),
        "mirror_samsung_clock": bool(alarm["mirror_samsung_clock"]),
        "sound_uri": alarm.get("sound_uri"),
        "snoozed_until_utc": alarm.get("snoozed_until_utc"),
        "ringing": bool(alarm.get("ringing")),
        "next_trigger_at_utc": compute_next_trigger(alarm, now, tz),
        "samsung_mirror_status": alarm.get("samsung_mirror_status"),
    }


def _timer_dict(timer: dict[str, Any], now: float) -> dict[str, Any]:
    status = timer["status"]
    if status == "running":
        remaining = max(0.0, float(timer["expires_at_utc"]) - float(now))
    elif status == "paused":
        remaining = max(0.0, float(timer.get("paused_remaining_seconds") or 0.0))
    else:
        remaining = 0.0
    return {
        "id": timer["id"],
        "label": timer["label"],
        "duration_seconds": int(timer["duration_seconds"]),
        "expires_at_utc": float(timer["expires_at_utc"]),
        "remaining_seconds": round(remaining, 2),
        "status": status,
        "paused_remaining_seconds": timer.get("paused_remaining_seconds"),
    }


# ---------------------------------------------------------------------------
# App factory
# ---------------------------------------------------------------------------

def create_app(
    settings: Settings | None = None,
    *,
    store: ClockStore | None = None,
    notifier: AlarmNotifier | None = None,
    mirror: SamsungClockMirror | None = None,
    scheduler: ClockScheduler | None = None,
    now_fn: Callable[[], float] | None = None,
    scheduler_enabled: bool = True,
) -> FastAPI:
    cfg = settings or Settings.from_env()
    started_at = time.monotonic()
    clock_store = store or ClockStore(cfg.data_dir / "clock.db")
    clock_notifier = notifier or (scheduler.notifier if scheduler is not None else None) or AlarmNotifier(
        default_sound_uri=cfg.default_alarm_sound_uri
    )
    clock_mirror = mirror or (scheduler.mirror if scheduler is not None else None) or SamsungClockMirror()
    clock_now = now_fn or time.time
    tz = resolve_timezone(cfg.timezone)
    clock_scheduler = scheduler or ClockScheduler(
        clock_store,
        notifier=clock_notifier,
        mirror=clock_mirror,
        tz_name=cfg.timezone,
        now_fn=clock_now,
    )

    @asynccontextmanager
    async def lifespan(_app: FastAPI):
        if scheduler_enabled:
            try:
                await clock_scheduler.tick()
            except Exception:
                pass
            clock_scheduler.start()
        try:
            yield
        finally:
            if scheduler_enabled:
                await clock_scheduler.stop()

    app = FastAPI(
        title="Pocket Homelab — clock-service",
        description=(
            "Backend-canonical Clock Alarms and absolute-UTC Timers with SQLite WAL "
            "persistence, background ringing, and optional one-way Samsung Clock mirror."
        ),
        version=SERVICE_VERSION,
        lifespan=lifespan,
    )
    app.state.settings = cfg
    app.state.store = clock_store
    app.state.notifier = clock_notifier
    app.state.mirror = clock_mirror
    app.state.scheduler = clock_scheduler
    app.state.now_fn = clock_now
    app.state.tz = tz

    install_common_handlers(app)
    install_security_middleware(app)

    @app.get(
        "/health",
        response_model=HealthResponse,
        operation_id="clock_service_health",
        summary="Check clock-service Service health",
        description="Returns health, version, uptime, and UTC timestamp of the clock-service Service.",
        tags=["health"],
    )
    def clock_service_health() -> dict[str, Any]:
        return {
            "service": SERVICE_NAME,
            "status": "ok",
            "version": SERVICE_VERSION,
            "uptime_seconds": round(time.monotonic() - started_at, 2),
            "timestamp_utc": utc_iso(),
            "details": {"alarms": len(clock_store.list_alarms())},
        }

    @app.get(
        "/api/clock/now",
        response_model=ClockNowResponse,
        operation_id="get_clock_status",
        summary="Get current clock status",
        description=(
            "Returns current server UTC/local time, the next scheduled Clock Alarm, active "
            "Timers with live remaining seconds, and currently ringing alarm/timer IDs."
        ),
        tags=["clock"],
    )
    def get_clock_status(request: Request) -> dict[str, Any]:
        now = request.app.state.now_fn()
        current_tz = request.app.state.tz
        alarms = clock_store.list_alarms()
        alarm_items = [_alarm_dict(alarm, now, current_tz) for alarm in alarms]
        timers = clock_store.list_timers()
        timer_items = [_timer_dict(timer, now) for timer in timers]
        candidates = [item for item in alarm_items if item["next_trigger_at_utc"] is not None]
        next_alarm = (
            min(candidates, key=lambda item: item["next_trigger_at_utc"]) if candidates else None
        )
        active_timers = [
            item for item in timer_items if item["status"] in {"running", "paused", "ringing"}
        ]
        return {
            "now_utc": utc_iso(now),
            "now_utc_epoch": float(now),
            "local_time": datetime.fromtimestamp(now, tz=current_tz).isoformat(),
            "timezone": cfg.timezone,
            "next_alarm": next_alarm,
            "next_alarm_at_utc": next_alarm["next_trigger_at_utc"] if next_alarm else None,
            "active_timers": active_timers,
            "ringing_alarm_ids": [alarm["id"] for alarm in alarms if alarm["ringing"]],
            "ringing_timer_ids": [timer["id"] for timer in timers if timer["status"] == "ringing"],
        }

    # -- Clock Alarms -----------------------------------------------------
    @app.get(
        "/api/alarms",
        response_model=AlarmListResponse,
        operation_id="list_clock_alarms",
        summary="List Clock Alarms",
        description="Returns all persisted Clock Alarms with computed next trigger times.",
        tags=["alarms"],
    )
    def list_clock_alarms(request: Request) -> dict[str, Any]:
        now = request.app.state.now_fn()
        current_tz = request.app.state.tz
        items = [_alarm_dict(alarm, now, current_tz) for alarm in clock_store.list_alarms()]
        return {"alarms": items, "count": len(items)}

    @app.post(
        "/api/alarms",
        response_model=AlarmResponse,
        status_code=201,
        operation_id="create_clock_alarm",
        summary="Create a Clock Alarm",
        description=(
            "Creates and persists a Clock Alarm. If mirror_samsung_clock is true, optionally "
            "mirrors it one-way into Samsung Clock via an Android SET_ALARM intent. "
            "Requires Bearer authentication."
        ),
        tags=["alarms"],
    )
    def create_clock_alarm(payload: AlarmCreate, request: Request) -> dict[str, Any]:
        now = request.app.state.now_fn()
        data = payload.model_dump()
        alarm = clock_store.create_alarm(data, now)
        if alarm["mirror_samsung_clock"]:
            status = request.app.state.mirror.mirror(alarm)
            updated = clock_store.set_alarm_mirror_status(alarm["id"], status, now)
            if updated is not None:
                alarm = updated
        return _alarm_dict(alarm, request.app.state.now_fn(), request.app.state.tz)

    @app.patch(
        "/api/alarms/{alarm_id}",
        response_model=AlarmResponse,
        operation_id="update_clock_alarm",
        summary="Update a Clock Alarm",
        description=(
            "Updates a persisted Clock Alarm, resets stale snooze/ringing state when schedule "
            "fields change, and optionally re-mirrors to Samsung Clock. Requires Bearer authentication."
        ),
        tags=["alarms"],
    )
    def update_clock_alarm(alarm_id: int, payload: AlarmUpdate, request: Request) -> dict[str, Any]:
        existing = clock_store.get_alarm(alarm_id)
        if existing is None:
            raise api_error(404, "alarm_not_found", f"Clock Alarm {alarm_id} not found.")
        changes = payload.model_dump(exclude_unset=True)
        for key, value in changes.items():
            if value is None and key != "sound_uri":
                raise api_error(422, "validation_error", f"Field '{key}' cannot be null.")
        if not changes:
            return _alarm_dict(existing, request.app.state.now_fn(), request.app.state.tz)
        now = request.app.state.now_fn()
        if any(key in changes for key in ("hour", "minute", "repeat_days")):
            changes.update(
                {
                    "snoozed_until_utc": None,
                    "ringing": False,
                    "last_triggered_key": None,
                    "last_triggered_at_utc": None,
                }
            )
        if changes.get("enabled") is True:
            changes.setdefault("ringing", False)
            changes.setdefault("last_triggered_key", None)
            changes.setdefault("last_triggered_at_utc", None)
        if changes.get("mirror_samsung_clock") is False:
            changes["samsung_mirror_status"] = None
        changes["_now"] = now
        updated = clock_store.update_alarm(alarm_id, changes)
        if updated is None:
            raise api_error(404, "alarm_not_found", f"Clock Alarm {alarm_id} not found.")
        mirror_keys = {"hour", "minute", "label", "sound_uri", "repeat_days", "mirror_samsung_clock"}
        if updated["mirror_samsung_clock"] and any(key in changes for key in mirror_keys):
            status = request.app.state.mirror.mirror(updated)
            refreshed = clock_store.set_alarm_mirror_status(alarm_id, status, now)
            if refreshed is not None:
                updated = refreshed
        return _alarm_dict(updated, request.app.state.now_fn(), request.app.state.tz)

    @app.delete(
        "/api/alarms/{alarm_id}",
        response_model=DeleteEntityResponse,
        operation_id="delete_clock_alarm",
        summary="Delete a Clock Alarm",
        description="Deletes a persisted Clock Alarm and stops ringing if active. Requires Bearer authentication.",
        tags=["alarms"],
    )
    def delete_clock_alarm(alarm_id: int, request: Request) -> dict[str, Any]:
        existing = clock_store.get_alarm(alarm_id)
        if existing is None:
            raise api_error(404, "alarm_not_found", f"Clock Alarm {alarm_id} not found.")
        if existing["ringing"]:
            request.app.state.notifier.stop_alarm(alarm_id)
        clock_store.delete_alarm(alarm_id)
        return {"deleted": True, "id": alarm_id}

    @app.post(
        "/api/alarms/{alarm_id}/dismiss",
        response_model=AlarmResponse,
        operation_id="dismiss_clock_alarm",
        summary="Dismiss a ringing Clock Alarm",
        description=(
            "Stops ringing audio, clears the notification, and marks the Clock Alarm dismissed. "
            "Requires Bearer authentication."
        ),
        tags=["alarms"],
    )
    def dismiss_clock_alarm(alarm_id: int, request: Request) -> dict[str, Any]:
        existing = clock_store.get_alarm(alarm_id)
        if existing is None:
            raise api_error(404, "alarm_not_found", f"Clock Alarm {alarm_id} not found.")
        request.app.state.notifier.stop_alarm(alarm_id)
        now = request.app.state.now_fn()
        updated = clock_store.dismiss_alarm(alarm_id, now)
        if updated is None:
            raise api_error(404, "alarm_not_found", f"Clock Alarm {alarm_id} not found.")
        return _alarm_dict(updated, now, request.app.state.tz)

    @app.post(
        "/api/alarms/{alarm_id}/snooze",
        response_model=AlarmResponse,
        operation_id="snooze_clock_alarm",
        summary="Snooze a ringing Clock Alarm",
        description=(
            "Stops the current ring and persists an absolute UTC snoozed_until_utc deadline "
            "atomically in SQLite. Requires Bearer authentication."
        ),
        tags=["alarms"],
    )
    def snooze_clock_alarm(
        alarm_id: int,
        request: Request,
        payload: SnoozeAlarmRequest | None = Body(default=None),
    ) -> dict[str, Any]:
        existing = clock_store.get_alarm(alarm_id)
        if existing is None:
            raise api_error(404, "alarm_not_found", f"Clock Alarm {alarm_id} not found.")
        request.app.state.notifier.stop_alarm(alarm_id)
        now = request.app.state.now_fn()
        minutes = payload.minutes if payload is not None else 5
        snooze_until = now + minutes * 60.0
        updated = clock_store.snooze_alarm(alarm_id, snooze_until, now)
        if updated is None:
            raise api_error(404, "alarm_not_found", f"Clock Alarm {alarm_id} not found.")
        return _alarm_dict(updated, now, request.app.state.tz)

    # -- Timers -----------------------------------------------------------
    @app.get(
        "/api/timers",
        response_model=TimerListResponse,
        operation_id="list_timers",
        summary="List Timers",
        description=(
            "Returns all Timers with absolute UTC expires_at_utc, dynamically computed "
            "remaining_seconds, status, and paused_remaining_seconds."
        ),
        tags=["timers"],
    )
    def list_timers(request: Request) -> dict[str, Any]:
        now = request.app.state.now_fn()
        items = [_timer_dict(timer, now) for timer in clock_store.list_timers()]
        return {"timers": items, "count": len(items), "timestamp_utc": utc_iso(now)}

    @app.post(
        "/api/timers",
        response_model=TimerResponse,
        status_code=201,
        operation_id="create_timer",
        summary="Create a Timer",
        description=(
            "Creates a countdown Timer and persists its absolute UTC expires_at_utc in SQLite "
            "WAL immediately so restarts and reboots never lose deadlines. Requires Bearer authentication."
        ),
        tags=["timers"],
    )
    def create_timer(payload: TimerCreate, request: Request) -> dict[str, Any]:
        now = request.app.state.now_fn()
        expires = now + float(payload.duration_seconds)
        timer = clock_store.create_timer(
            label=payload.label,
            duration_seconds=payload.duration_seconds,
            expires_at_utc=expires,
            now=now,
        )
        return _timer_dict(timer, now)

    @app.post(
        "/api/timers/{timer_id}/pause",
        response_model=TimerResponse,
        operation_id="pause_timer",
        summary="Pause a running Timer",
        description="Pauses a running Timer and stores its remaining seconds. Requires Bearer authentication.",
        tags=["timers"],
    )
    def pause_timer(timer_id: int, request: Request) -> dict[str, Any]:
        timer = clock_store.get_timer(timer_id)
        if timer is None:
            raise api_error(404, "timer_not_found", f"Timer {timer_id} not found.")
        if timer["status"] != "running":
            raise api_error(409, "invalid_timer_state", f"Timer {timer_id} is not running.")
        now = request.app.state.now_fn()
        remaining = max(0.0, float(timer["expires_at_utc"]) - now)
        updated = clock_store.update_timer(
            timer_id,
            {"status": "paused", "paused_remaining_seconds": remaining},
            now,
        )
        if updated is None:
            raise api_error(404, "timer_not_found", f"Timer {timer_id} not found.")
        return _timer_dict(updated, now)

    @app.post(
        "/api/timers/{timer_id}/resume",
        response_model=TimerResponse,
        operation_id="resume_timer",
        summary="Resume a paused Timer",
        description=(
            "Resumes a paused Timer by recomputing absolute expires_at_utc from the stored "
            "paused remaining seconds. Requires Bearer authentication."
        ),
        tags=["timers"],
    )
    def resume_timer(timer_id: int, request: Request) -> dict[str, Any]:
        timer = clock_store.get_timer(timer_id)
        if timer is None:
            raise api_error(404, "timer_not_found", f"Timer {timer_id} not found.")
        if timer["status"] != "paused":
            raise api_error(409, "invalid_timer_state", f"Timer {timer_id} is not paused.")
        now = request.app.state.now_fn()
        remaining = max(0.0, float(timer.get("paused_remaining_seconds") or 0.0))
        updated = clock_store.update_timer(
            timer_id,
            {
                "status": "running",
                "expires_at_utc": now + remaining,
                "paused_remaining_seconds": None,
            },
            now,
        )
        if updated is None:
            raise api_error(404, "timer_not_found", f"Timer {timer_id} not found.")
        return _timer_dict(updated, now)

    @app.post(
        "/api/timers/{timer_id}/dismiss",
        response_model=TimerResponse,
        operation_id="dismiss_timer",
        summary="Dismiss a ringing Timer",
        description="Stops ringing audio for a ringing Timer and marks it completed. Requires Bearer authentication.",
        tags=["timers"],
    )
    def dismiss_timer(timer_id: int, request: Request) -> dict[str, Any]:
        timer = clock_store.get_timer(timer_id)
        if timer is None:
            raise api_error(404, "timer_not_found", f"Timer {timer_id} not found.")
        now = request.app.state.now_fn()
        if timer["status"] == "ringing":
            request.app.state.notifier.stop_timer(timer_id)
            updated = clock_store.update_timer(timer_id, {"status": "completed"}, now)
        elif timer["status"] == "completed":
            updated = timer
        else:
            raise api_error(
                409, "invalid_timer_state", f"Timer {timer_id} is not ringing and cannot be dismissed."
            )
        if updated is None:
            raise api_error(404, "timer_not_found", f"Timer {timer_id} not found.")
        return _timer_dict(updated, now)

    @app.delete(
        "/api/timers/{timer_id}",
        response_model=DeleteEntityResponse,
        operation_id="delete_timer",
        summary="Delete a Timer",
        description="Deletes a Timer and stops ringing if active. Requires Bearer authentication.",
        tags=["timers"],
    )
    def delete_timer(timer_id: int, request: Request) -> dict[str, Any]:
        timer = clock_store.get_timer(timer_id)
        if timer is None:
            raise api_error(404, "timer_not_found", f"Timer {timer_id} not found.")
        if timer["status"] == "ringing":
            request.app.state.notifier.stop_timer(timer_id)
        clock_store.delete_timer(timer_id)
        return {"deleted": True, "id": timer_id}

    return app


app = create_app()
