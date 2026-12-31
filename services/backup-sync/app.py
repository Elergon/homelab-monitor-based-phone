"""Pocket Homelab — backup-sync Service (:8006).

Backend-canonical Backup Schedules (inactive by default), Portable Snapshot builder
with SQLite safe backups and strict secrets hygiene, target sync with offline-skip
handling, rolling retention, and Hermes-ready 2-way Home Agent sync.
Hermes-ready OpenAPI 3.1 endpoints follow docs/api-contract.md Section 3.6.
"""

from __future__ import annotations

import asyncio
import hmac
import inspect
import os
import re
import shutil
import subprocess
import time
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Callable, Literal

from fastapi import FastAPI, HTTPException, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from pydantic import BaseModel, ConfigDict, Field, field_validator
from starlette.exceptions import HTTPException as StarletteHTTPException

from snapshotter import (
    create_portable_snapshot,
    list_staged_snapshots,
    prune_snapshots,
)
from store import (
    BackupStore,
    RevisionConflictError,
    ScheduleNotFoundError,
)

SERVICE_NAME = "backup-sync"
SERVICE_VERSION = "1.0.0"
PLACEHOLDER_TOKEN = "CHANGE_ME_GENERATE_32_BYTE_RANDOM_TOKEN"
MUTATING_METHODS = {"POST", "PUT", "PATCH", "DELETE"}


def epoch_to_iso(epoch: float | None) -> str | None:
    if epoch is None:
        return None
    return datetime.fromtimestamp(float(epoch), tz=timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def utc_now_iso(epoch: float | None = None) -> str:
    return epoch_to_iso(time.time() if epoch is None else epoch) or ""


async def _maybe_await(value: Any) -> Any:
    if inspect.isawaitable(value):
        return await value
    return value


def _env_bool(env, key: str, default: bool = False) -> bool:
    raw = env.get(key)
    if raw is None:
        return default
    return str(raw).strip().lower() in {"1", "true", "yes", "on"}


def _env_float(env, key: str, default: float) -> float:
    try:
        return float(env.get(key, default))
    except (TypeError, ValueError):
        return default


def _env_opt_path(env, key: str) -> Path | None:
    raw = str(env.get(key, "")).strip()
    return Path(raw) if raw else None


# ---------------------------------------------------------------------------
# Settings
# ---------------------------------------------------------------------------

@dataclass
class Settings:
    data_dir: Path
    api_bearer_token: str
    allow_insecure_dev_token: bool
    backup_default_enabled: bool = False
    backup_stale_hours: float = 24.0
    media_laptop_host: str = "192.0.2.50"
    main_pc_host: str = "192.0.2.60"
    home_agent_state_dir: Path | None = None
    personal_agent_state_dir: Path | None = None
    paperclip_state_dir: Path | None = None

    @property
    def snapshots_dir(self) -> Path:
        return self.data_dir / "snapshots"

    @classmethod
    def from_env(cls, env=None) -> "Settings":
        source = os.environ if env is None else env
        return cls(
            data_dir=Path(source.get("DATA_DIR", "./data")),
            api_bearer_token=str(source.get("API_BEARER_TOKEN", "")),
            allow_insecure_dev_token=_env_bool(source, "ALLOW_INSECURE_DEV_TOKEN", False),
            backup_default_enabled=_env_bool(source, "BACKUP_DEFAULT_ENABLED", False),
            backup_stale_hours=_env_float(source, "BACKUP_STALE_HOURS", 24.0),
            media_laptop_host=str(source.get("MEDIA_LAPTOP_HOST", "192.0.2.50")).strip()
            or "192.0.2.50",
            main_pc_host=str(source.get("MAIN_PC_HOST", "192.0.2.60")).strip() or "192.0.2.60",
            home_agent_state_dir=_env_opt_path(source, "HOME_AGENT_STATE_DIR"),
            personal_agent_state_dir=_env_opt_path(source, "PERSONAL_AGENT_STATE_DIR"),
            paperclip_state_dir=_env_opt_path(source, "PAPERCLIP_STATE_DIR"),
        )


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


class ScheduleResponse(BaseModel):
    id: str
    name: str
    host_role: str
    scope: str
    times: list[str]
    interval_minutes: int | None = None
    retention_count: int
    transport: str
    target_host: str | None = None
    target_path: str | None = None
    include_encrypted_env: bool
    enabled: bool
    next_trigger_utc: str | None = None
    updated_at_utc: str | None = None


class ScheduleListResponse(BaseModel):
    schedules: list[ScheduleResponse]
    count: int
    agent_sync_revision: int


class ScheduleFields(BaseModel):
    model_config = ConfigDict(extra="forbid")
    enabled: bool | None = None
    times: list[str] | None = None
    interval_minutes: int | None = Field(default=None, ge=1, le=10080)
    target_host: str | None = Field(default=None, max_length=255)
    target_path: str | None = Field(default=None, max_length=1024)
    transport: Literal["local_copy", "rsync_ssh", "smb"] | None = None
    retention_count: int | None = Field(default=None, ge=1, le=365)
    include_encrypted_env: bool | None = None

    @field_validator("times")
    @classmethod
    def _validate_times(cls, value: list[str] | None) -> list[str] | None:
        if value is None:
            return None
        if len(value) > 24:
            raise ValueError("times may contain at most 24 entries")
        validated: list[str] = []
        for item in value:
            text = str(item).strip()
            if not re.fullmatch(r"\d{2}:\d{2}", text):
                raise ValueError("times entries must use strict HH:MM 24-hour format")
            try:
                datetime.strptime(text, "%H:%M")
            except ValueError as exc:
                raise ValueError("times entries must be valid HH:MM times") from exc
            validated.append(text)
        return validated

    @field_validator("target_host", "target_path")
    @classmethod
    def _clean_optional_text(cls, value: str | None) -> str | None:
        if value is None:
            return None
        stripped = value.strip()
        return stripped or None


class ScheduleUpdate(ScheduleFields):
    pass


class AgentSyncSchedulePatch(ScheduleFields):
    schedule_id: str = Field(min_length=1, max_length=120)


class ScheduleUpdateResponse(BaseModel):
    schedule: ScheduleResponse
    agent_sync_revision: int
    updated_by: str
    updated_at_utc: str


class RunBackupRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    schedule_id: str = Field(min_length=1, max_length=120, description="Backup Schedule to run.")
    dry_run: bool = Field(default=False, description="Plan only without creating a snapshot or syncing.")


class BackupRunResponse(BaseModel):
    id: int
    schedule_id: str
    started_at_utc: str
    finished_at_utc: str | None = None
    status: str
    dry_run: bool
    scope: str
    snapshot_filename: str | None = None
    size_bytes: int | None = None
    sha256: str | None = None
    synced: bool
    target_host: str | None = None
    target_path: str | None = None
    transport: str | None = None
    message: str | None = None
    manifest_sections: list[str] = Field(default_factory=list)


class SnapshotItemResponse(BaseModel):
    filename: str
    size_bytes: int
    sha256: str
    created_at_utc: str | None = None
    scope: str | None = None
    schedule_id: str | None = None
    manifest_sections: list[str] = Field(default_factory=list)
    file_count: int = 0
    total_bytes: int = 0


class SnapshotListResponse(BaseModel):
    snapshots: list[SnapshotItemResponse]
    count: int


class TargetStatusResponse(BaseModel):
    schedule_id: str
    name: str
    host_role: str
    transport: str
    target_host: str | None = None
    target_path: str | None = None
    enabled: bool
    last_success_utc: str | None = None
    last_run_status: str | None = None


class BackupStatusResponse(BaseModel):
    enabled_count: int
    stale: bool
    stale_schedule_ids: list[str]
    last_success_utc: str | None = None
    snapshot_count: int
    storage_bytes: int
    targets: list[TargetStatusResponse]
    recent_runs: list[BackupRunResponse]
    agent_sync_revision: int


class AgentSyncPushRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    expected_revision: int = Field(..., ge=0, description="Canonical revision the caller last observed.")
    schedules: list[AgentSyncSchedulePatch] = Field(
        default_factory=list, description="Backup Schedule patches to apply."
    )


class AgentSyncResponse(BaseModel):
    revision: int
    updated_by: str
    updated_at_utc: str
    enabled_count: int
    schedules: list[ScheduleResponse]
    active_schedules: list[ScheduleResponse]


# ---------------------------------------------------------------------------
# Error handlers & middleware
# ---------------------------------------------------------------------------

def api_error(
    status_code: int,
    code: str,
    message: str,
    *,
    extra: dict[str, Any] | None = None,
) -> HTTPException:
    error: dict[str, Any] = {"code": code, "message": message}
    content: dict[str, Any] = {"error": error}
    if extra:
        error.update(extra)
        content.update(extra)
    return HTTPException(status_code=status_code, detail=content)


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
# Helpers
# ---------------------------------------------------------------------------

def next_trigger_epoch(schedule: dict[str, Any], now_epoch: float) -> float | None:
    if not schedule.get("enabled"):
        return None
    candidates: list[float] = []
    now_dt = datetime.fromtimestamp(float(now_epoch), tz=timezone.utc)
    for hhmm in schedule.get("times") or []:
        try:
            hour_text, minute_text = str(hhmm).split(":")
            hour, minute = int(hour_text), int(minute_text)
        except (ValueError, TypeError):
            continue
        candidate = now_dt.replace(hour=hour, minute=minute, second=0, microsecond=0)
        if candidate.timestamp() <= float(now_epoch):
            candidate += timedelta(days=1)
        candidates.append(candidate.timestamp())
    interval = schedule.get("interval_minutes")
    if interval:
        candidates.append(float(now_epoch) + float(interval) * 60.0)
    return min(candidates) if candidates else None


def schedule_to_response(schedule: dict[str, Any], now_epoch: float) -> dict[str, Any]:
    return {
        "id": schedule["id"],
        "name": schedule["name"],
        "host_role": schedule["host_role"],
        "scope": schedule["scope"],
        "times": list(schedule["times"]),
        "interval_minutes": schedule["interval_minutes"],
        "retention_count": schedule["retention_count"],
        "transport": schedule["transport"],
        "target_host": schedule.get("target_host"),
        "target_path": schedule.get("target_path"),
        "include_encrypted_env": bool(schedule["include_encrypted_env"]),
        "enabled": bool(schedule["enabled"]),
        "next_trigger_utc": epoch_to_iso(next_trigger_epoch(schedule, now_epoch)),
        "updated_at_utc": epoch_to_iso(schedule.get("updated_at_utc")),
    }


def run_to_response(run: dict[str, Any]) -> dict[str, Any]:
    return {
        "id": run["id"],
        "schedule_id": run["schedule_id"],
        "started_at_utc": epoch_to_iso(run["started_at_utc"]) or "",
        "finished_at_utc": epoch_to_iso(run.get("finished_at_utc")),
        "status": run["status"],
        "dry_run": bool(run.get("dry_run")),
        "scope": run["scope"],
        "snapshot_filename": run.get("snapshot_filename"),
        "size_bytes": run.get("size_bytes"),
        "sha256": run.get("sha256"),
        "synced": bool(run.get("synced")),
        "target_host": run.get("target_host"),
        "target_path": run.get("target_path"),
        "transport": run.get("transport"),
        "message": run.get("message"),
        "manifest_sections": list(run.get("manifest_sections") or []),
    }


def clean_schedule_changes(changes: dict[str, Any]) -> dict[str, Any]:
    nullable_fields = {"interval_minutes", "target_host", "target_path"}
    for key, value in changes.items():
        if value is None and key not in nullable_fields:
            raise api_error(422, "validation_error", f"Field '{key}' cannot be null.")
    return changes


async def default_reachability_probe(host: str, port: int) -> bool:
    if not host:
        return False
    try:
        _reader, writer = await asyncio.wait_for(
            asyncio.open_connection(str(host), int(port)), timeout=0.5
        )
        writer.close()
        try:
            await writer.wait_closed()
        except Exception:  # noqa: BLE001
            pass
        return True
    except Exception:  # noqa: BLE001
        return False


def _atomic_copy_file(source: Path, destination: Path) -> None:
    destination.parent.mkdir(parents=True, exist_ok=True)
    tmp = destination.with_name(f"{destination.name}.tmp.{os.getpid()}")
    try:
        with open(source, "rb") as src_handle, open(tmp, "wb") as dst_handle:
            shutil.copyfileobj(src_handle, dst_handle)
            dst_handle.flush()
            os.fsync(dst_handle.fileno())
        os.replace(tmp, destination)
    finally:
        if tmp.exists():
            try:
                tmp.unlink()
            except OSError:
                pass


async def default_transport_runner(
    transport: str,
    source_path: str,
    target_host: str | None,
    target_path: str | None,
    filename: str,
) -> dict[str, Any]:
    source = Path(source_path)
    if transport in {"local_copy", "smb"}:
        destination_dir = Path(target_path) if target_path else source.parent
        destination = destination_dir / filename
        if destination.resolve() != source.resolve():
            _atomic_copy_file(source, destination)
        return {
            "synced": True,
            "message": f"Portable Snapshot synced via {transport}.",
        }
    if transport == "rsync_ssh":
        if not target_host or not target_path:
            raise ValueError("target_host and target_path are required for rsync_ssh")
        destination = f"{target_host}:{target_path.rstrip('/')}/{filename}"
        result = await asyncio.to_thread(
            subprocess.run,
            ["rsync", "-a", str(source), destination],
            capture_output=True,
            text=True,
            timeout=30,
            check=False,
        )
        if getattr(result, "returncode", 1) != 0:
            raise RuntimeError("rsync failed")
        return {"synced": True, "message": "Portable Snapshot synced via rsync_ssh."}
    raise ValueError(f"Unsupported transport: {transport}")


# ---------------------------------------------------------------------------
# App factory
# ---------------------------------------------------------------------------

def create_app(
    settings: Settings | None = None,
    *,
    store: BackupStore | None = None,
    reachability_probe: Callable[..., Any] | None = None,
    transport_runner: Callable[..., Any] | None = None,
    now_fn: Callable[[], float] | None = None,
) -> FastAPI:
    cfg = settings or Settings.from_env()
    started_at = time.monotonic()
    clock = now_fn or time.time
    backup_store = store or BackupStore(
        cfg.data_dir / "backup.db",
        default_enabled=cfg.backup_default_enabled,
        now_fn=clock,
    )
    snapshots_dir = cfg.snapshots_dir
    snapshots_dir.mkdir(parents=True, exist_ok=True)
    reachability = reachability_probe or default_reachability_probe
    transport = transport_runner or default_transport_runner

    app = FastAPI(
        title="Pocket Homelab — backup-sync",
        description=(
            "Backend-canonical Backup Schedules (inactive by default), Portable Snapshot "
            "creation with SQLite safe backup and strict secret exclusion, target sync with "
            "clean offline skips, rolling retention, and 2-way Home Agent sync."
        ),
        version=SERVICE_VERSION,
    )
    app.state.settings = cfg
    app.state.store = backup_store
    app.state.snapshots_dir = snapshots_dir
    app.state.reachability_probe = reachability
    app.state.transport_runner = transport
    app.state.now_fn = clock

    install_common_handlers(app)
    install_security_middleware(app)

    def _effective_target_host(schedule: dict[str, Any]) -> str | None:
        if schedule.get("target_host"):
            return str(schedule["target_host"])
        if schedule.get("host_role") == "worker":
            return cfg.main_pc_host
        if schedule.get("host_role") == "intermittent":
            return cfg.media_laptop_host
        return None

    def _target_port(transport_name: str) -> int:
        return 22 if transport_name == "rsync_ssh" else 445

    def _resolve_schedule(schedule_id: str) -> dict[str, Any]:
        schedule = backup_store.get_schedule(schedule_id)
        if schedule is None:
            raise api_error(404, "schedule_not_found", f"Backup Schedule '{schedule_id}' not found.")
        return schedule

    def _agent_sync_payload(now: float) -> dict[str, Any]:
        meta = backup_store.get_meta()
        schedules = [
            schedule_to_response(item, now) for item in backup_store.list_schedules()
        ]
        active = [item for item in schedules if item["enabled"]]
        return {
            "revision": meta["revision"],
            "updated_by": meta["updated_by"],
            "updated_at_utc": epoch_to_iso(meta["updated_at_utc"]) or "",
            "enabled_count": len(active),
            "schedules": schedules,
            "active_schedules": active,
        }

    @app.get(
        "/health",
        response_model=HealthResponse,
        operation_id="backup_sync_health",
        summary="Check backup-sync Service health",
        description="Returns health, version, uptime, and UTC timestamp of the backup-sync Service.",
        tags=["health"],
    )
    def backup_sync_health() -> dict[str, Any]:
        return {
            "service": SERVICE_NAME,
            "status": "ok",
            "version": SERVICE_VERSION,
            "uptime_seconds": round(time.monotonic() - started_at, 2),
            "timestamp_utc": utc_now_iso(),
            "details": {"schedules": len(backup_store.list_schedules())},
        }

    @app.get(
        "/api/backups/status",
        response_model=BackupStatusResponse,
        operation_id="get_backup_status",
        summary="Get overall backup health status",
        description=(
            "Returns enabled Backup Schedule count, staleness flag (enabled schedules without "
            "a successful run within BACKUP_STALE_HOURS), snapshot count and storage bytes, "
            "targets, recent runs, and the canonical agent_sync_revision."
        ),
        tags=["backups"],
    )
    def get_backup_status(request: Request) -> dict[str, Any]:
        now = float(clock())
        schedules = backup_store.list_schedules()
        runs = backup_store.list_runs(20)
        snapshots = list_staged_snapshots(snapshots_dir)
        enabled_schedules = [item for item in schedules if item["enabled"]]
        stale_ids: list[str] = []
        stale_seconds = float(cfg.backup_stale_hours) * 3600.0
        all_targets: list[dict[str, Any]] = []
        runs_by_schedule: dict[str, dict[str, Any]] = {}
        for run in runs:
            runs_by_schedule.setdefault(run["schedule_id"], run)
        for schedule in schedules:
            last_success = backup_store.last_success_for_schedule(schedule["id"])
            if schedule["enabled"]:
                if last_success is None or (
                    last_success.get("finished_at_utc") is None
                    or now - float(last_success["finished_at_utc"]) > stale_seconds
                ):
                    stale_ids.append(schedule["id"])
            latest_run = runs_by_schedule.get(schedule["id"])
            all_targets.append(
                {
                    "schedule_id": schedule["id"],
                    "name": schedule["name"],
                    "host_role": schedule["host_role"],
                    "transport": schedule["transport"],
                    "target_host": _effective_target_host(schedule),
                    "target_path": schedule.get("target_path"),
                    "enabled": bool(schedule["enabled"]),
                    "last_success_utc": epoch_to_iso(
                        last_success.get("finished_at_utc") if last_success else None
                    ),
                    "last_run_status": latest_run["status"] if latest_run else None,
                }
            )
        latest_success_run = backup_store.latest_success_run()
        meta = backup_store.get_meta()
        return {
            "enabled_count": len(enabled_schedules),
            "stale": bool(stale_ids),
            "stale_schedule_ids": stale_ids,
            "last_success_utc": epoch_to_iso(
                latest_success_run.get("finished_at_utc") if latest_success_run else None
            ),
            "snapshot_count": len(snapshots),
            "storage_bytes": sum(int(item["size_bytes"]) for item in snapshots),
            "targets": all_targets,
            "recent_runs": [run_to_response(run) for run in runs],
            "agent_sync_revision": meta["revision"],
        }

    @app.get(
        "/api/backups/schedules",
        response_model=ScheduleListResponse,
        operation_id="list_backup_schedules",
        summary="List Backup Schedules",
        description=(
            "Lists all Backup Schedules stored in backup.db, including the 3 built-in presets "
            "which start disabled until activated in Phone & Settings → Backups."
        ),
        tags=["backups"],
    )
    def list_backup_schedules(request: Request) -> dict[str, Any]:
        now = float(clock())
        schedules = [
            schedule_to_response(item, now) for item in backup_store.list_schedules()
        ]
        meta = backup_store.get_meta()
        return {
            "schedules": schedules,
            "count": len(schedules),
            "agent_sync_revision": meta["revision"],
        }

    @app.put(
        "/api/backups/schedules/{schedule_id}",
        response_model=ScheduleUpdateResponse,
        operation_id="update_backup_schedule",
        summary="Update a Backup Schedule",
        description=(
            "Validates HH:MM times and updates a Backup Schedule atomically in SQLite, "
            "increments agent_sync_revision, and marks updated_by=dashboard. Requires Bearer authentication."
        ),
        tags=["backups"],
    )
    def update_backup_schedule(
        schedule_id: str, payload: ScheduleUpdate, request: Request
    ) -> dict[str, Any]:
        changes = clean_schedule_changes(payload.model_dump(exclude_unset=True))
        now = float(clock())
        try:
            updated, meta = backup_store.update_schedule(
                schedule_id, changes, updated_by="dashboard", now=now
            )
        except ScheduleNotFoundError as exc:
            raise api_error(
                404, "schedule_not_found", f"Backup Schedule '{schedule_id}' not found."
            ) from exc
        return {
            "schedule": schedule_to_response(updated, now),
            "agent_sync_revision": meta["revision"],
            "updated_by": meta["updated_by"],
            "updated_at_utc": epoch_to_iso(meta["updated_at_utc"]) or "",
        }

    @app.post(
        "/api/backups/run",
        response_model=BackupRunResponse,
        operation_id="run_backup_now",
        summary="Run a Backup Schedule now",
        description=(
            "Builds a Portable Snapshot .tar.gz with SQLite safe backup and strict secret "
            "exclusion, attempts target sync (recording skipped_host_offline cleanly when the "
            "Intermittent Host or Worker Host is unreachable), and enforces rolling retention. "
            "Supports dry_run. Requires Bearer authentication."
        ),
        tags=["backups"],
    )
    async def run_backup_now(payload: RunBackupRequest, request: Request) -> dict[str, Any]:
        schedule = _resolve_schedule(payload.schedule_id)
        started = float(clock())
        target_host = _effective_target_host(schedule)
        target_path = schedule.get("target_path")
        transport_name = schedule["transport"]

        if payload.dry_run:
            run = backup_store.insert_run(
                {
                    "schedule_id": schedule["id"],
                    "started_at_utc": started,
                    "finished_at_utc": float(clock()),
                    "status": "dry_run",
                    "dry_run": True,
                    "scope": schedule["scope"],
                    "snapshot_filename": None,
                    "snapshot_path": None,
                    "size_bytes": None,
                    "sha256": None,
                    "synced": False,
                    "target_host": target_host,
                    "target_path": target_path,
                    "transport": transport_name,
                    "message": "Dry run: Portable Snapshot creation, target sync, and retention were skipped.",
                    "manifest_sections": [],
                }
            )
            return run_to_response(run)

        state_dirs = {
            "home_agent_state": cfg.home_agent_state_dir,
            "personal_agent_state": cfg.personal_agent_state_dir,
            "paperclip_state": cfg.paperclip_state_dir,
        }
        try:
            snapshot = create_portable_snapshot(
                data_dir=cfg.data_dir,
                snapshots_dir=snapshots_dir,
                state_dirs=state_dirs,
                scope=schedule["scope"],
                schedule_id=schedule["id"],
                include_encrypted_env=bool(schedule["include_encrypted_env"]),
                now=started,
            )
        except Exception as exc:  # noqa: BLE001
            failed_run = backup_store.insert_run(
                {
                    "schedule_id": schedule["id"],
                    "started_at_utc": started,
                    "finished_at_utc": float(clock()),
                    "status": "failed",
                    "dry_run": False,
                    "scope": schedule["scope"],
                    "target_host": target_host,
                    "target_path": target_path,
                    "transport": transport_name,
                    "synced": False,
                    "message": f"Portable Snapshot creation failed: {exc.__class__.__name__}",
                    "manifest_sections": [],
                }
            )
            return run_to_response(failed_run)

        status = "success"
        synced = False
        message = ""
        if schedule["host_role"] in {"intermittent", "worker"} or transport_name in {
            "rsync_ssh",
            "smb",
        }:
            try:
                probe_result = await _maybe_await(
                    reachability(target_host or "", _target_port(transport_name))
                )
                host_online = bool(probe_result)
            except Exception:  # noqa: BLE001
                host_online = False
        else:
            host_online = True

        if not host_online:
            status = "skipped_host_offline"
            message = "Target Host offline; sync skipped cleanly and local Portable Snapshot preserved."
        else:
            try:
                transport_result = await _maybe_await(
                    transport(
                        transport_name,
                        snapshot["path"],
                        target_host,
                        target_path,
                        snapshot["filename"],
                    )
                )
                if isinstance(transport_result, dict):
                    synced = bool(transport_result.get("synced", True))
                    message = str(transport_result.get("message") or "")
                else:
                    synced = bool(transport_result)
                    message = "Portable Snapshot synced." if synced else "Portable Snapshot sync failed."
                if not synced:
                    status = "failed"
                    message = message or "Portable Snapshot sync failed."
            except Exception as exc:  # noqa: BLE001
                synced = False
                status = "failed"
                message = f"Portable Snapshot sync failed: {exc.__class__.__name__}"

        try:
            prune_snapshots(
                snapshots_dir,
                scope=schedule["scope"],
                schedule_id=schedule["id"],
                retention_count=int(schedule["retention_count"]),
            )
        except Exception:  # noqa: BLE001
            pass

        run = backup_store.insert_run(
            {
                "schedule_id": schedule["id"],
                "started_at_utc": started,
                "finished_at_utc": float(clock()),
                "status": status,
                "dry_run": False,
                "scope": schedule["scope"],
                "snapshot_filename": snapshot["filename"],
                "snapshot_path": snapshot["path"],
                "size_bytes": snapshot["size_bytes"],
                "sha256": snapshot["sha256"],
                "synced": synced,
                "target_host": target_host,
                "target_path": target_path,
                "transport": transport_name,
                "message": message,
                "manifest_sections": snapshot["manifest_sections"],
            }
        )
        return run_to_response(run)

    @app.get(
        "/api/backups/snapshots",
        response_model=SnapshotListResponse,
        operation_id="list_portable_snapshots",
        summary="List locally staged Portable Snapshots",
        description=(
            "Lists locally staged Portable Snapshot archives with size, SHA-256 checksum, "
            "created timestamp, scope, and included manifest sections."
        ),
        tags=["backups"],
    )
    def list_portable_snapshots(request: Request) -> dict[str, Any]:
        snapshots = list_staged_snapshots(snapshots_dir)
        return {"snapshots": snapshots, "count": len(snapshots)}

    @app.get(
        "/api/backups/agent-sync",
        response_model=AgentSyncResponse,
        operation_id="get_backup_agent_sync",
        summary="Get canonical 2-way Home Agent backup sync state",
        description=(
            "Returns canonical revision, updated_by, updated_at_utc, and exact Backup Schedules "
            "with next trigger times so the Dashboard and Home Agent always show identical state."
        ),
        tags=["agent-sync"],
    )
    def get_backup_agent_sync(request: Request) -> dict[str, Any]:
        return _agent_sync_payload(float(clock()))

    @app.post(
        "/api/backups/agent-sync",
        response_model=AgentSyncResponse,
        operation_id="push_backup_agent_sync",
        summary="Push 2-way Home Agent backup sync updates",
        description=(
            "Lets the Home Agent update or acknowledge Backup Schedule changes with an optimistic "
            "expected_revision check (HTTP 409 on conflict) and marks updated_by=home_agent. "
            "Requires Bearer authentication."
        ),
        tags=["agent-sync"],
    )
    def push_backup_agent_sync(payload: AgentSyncPushRequest, request: Request) -> dict[str, Any]:
        now = float(clock())
        updates: list[tuple[str, dict[str, Any]]] = []
        for patch in payload.schedules:
            raw_changes = patch.model_dump(exclude_unset=True, exclude={"schedule_id"})
            cleaned = clean_schedule_changes(raw_changes)
            updates.append((patch.schedule_id, cleaned))
        try:
            backup_store.apply_agent_sync(
                payload.expected_revision,
                updates,
                updated_by="home_agent",
                now=now,
            )
        except RevisionConflictError as exc:
            raise api_error(
                409,
                "revision_conflict",
                f"Expected revision {payload.expected_revision} conflicts with current revision {exc.current_revision}.",
                extra={"current_revision": exc.current_revision},
            ) from exc
        except ScheduleNotFoundError as exc:
            raise api_error(
                404, "schedule_not_found", f"Backup Schedule '{exc.args[0]}' not found."
            ) from exc
        return _agent_sync_payload(now)

    return app


app = create_app()
