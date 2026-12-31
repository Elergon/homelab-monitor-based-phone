"""Pocket Homelab — cctv-bridge Service (:8005).

Phase 1 Core: pluggable local LAN Camera Feed adapters, pre-warmed Sub-Stream via
go2rtc, fast reconnect state machine, SD-card Recording Timeline with on-demand
Range-capable streaming + FIFO Cache Quota, last-good snapshot fallback, and a
Phase 2 Camera Alert disabled stub. Hermes-ready OpenAPI 3.1 endpoints follow
docs/api-contract.md Section 3.5.
"""

from __future__ import annotations

import hashlib
import hmac
import inspect
import os
import re
import time
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable

from fastapi import FastAPI, HTTPException, Query, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse, Response
from pydantic import BaseModel, Field
from starlette.exceptions import HTTPException as StarletteHTTPException

from adapters import (
    AdapterUnavailableError,
    CameraAdapter,
    CameraConfig,
    ClipNotFoundError,
    MINIMAL_JPEG_BYTES,
    RecordingSegment,
    create_camera_adapter,
)
from cache_quota import CctvCacheManager
from go2rtc_manager import CameraReconnectState, Go2rtcManager
from store import CctvStore

SERVICE_NAME = "cctv-bridge"
SERVICE_VERSION = "1.0.0"
PLACEHOLDER_TOKEN = "CHANGE_ME_GENERATE_32_BYTE_RANDOM_TOKEN"
MUTATING_METHODS = {"POST", "PUT", "PATCH", "DELETE"}
PHASE2_DISABLED_MESSAGE = (
    "Phase 2 Camera Alerts (n8n + VLM Alert Verdict) are disabled until Phase 1 soak testing completes."
)
CLIP_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,159}$")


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


# ---------------------------------------------------------------------------
# Settings
# ---------------------------------------------------------------------------

def _env_int(env, key: str, default: int) -> int:
    try:
        return int(float(env.get(key, default)))
    except (TypeError, ValueError):
        return default


def _env_float(env, key: str, default: float) -> float:
    try:
        return float(env.get(key, default))
    except (TypeError, ValueError):
        return default


def _env_bool(env, key: str, default: bool = False) -> bool:
    raw = env.get(key)
    if raw is None:
        return default
    return str(raw).strip().lower() in {"1", "true", "yes", "on"}


@dataclass
class Settings:
    data_dir: Path
    cache_dir: Path
    api_bearer_token: str
    allow_insecure_dev_token: bool
    cameras: list[CameraConfig]
    go2rtc_binary: str = "go2rtc"
    go2rtc_base_url: str = "http://127.0.0.1:1984"
    cache_quota_mb: float = 1024.0
    alerts_enabled: bool = False
    n8n_alert_webhook_url: str = ""
    alert_debounce_seconds: int = 30

    @classmethod
    def from_env(cls, env=None) -> "Settings":
        source = os.environ if env is None else env
        data_dir = Path(source.get("DATA_DIR", "./data"))
        cache_dir = Path(source.get("CACHE_DIR", "./caches"))
        go2rtc_base_url = str(source.get("GO2RTC_BASE_URL", "http://127.0.0.1:1984")).strip() or "http://127.0.0.1:1984"
        cameras_json = str(source.get("CAMERAS_JSON", "")).strip()
        cameras: list[CameraConfig] = []
        if cameras_json:
            try:
                import json

                raw_cameras = json.loads(cameras_json)
                if isinstance(raw_cameras, list):
                    for item in raw_cameras:
                        if isinstance(item, dict):
                            data = dict(item)
                            data.setdefault("go2rtc_base_url", go2rtc_base_url)
                            data.setdefault("cache_dir", str(cache_dir))
                            cameras.append(CameraConfig.model_validate(data))
            except Exception:  # noqa: BLE001 - fall back to single-camera env config
                cameras = []
        if not cameras:
            raw_password = str(source.get("CAMERA_PASSWORD", ""))
            password = "" if raw_password.strip().upper().startswith("CHANGE_ME") else raw_password
            cameras = [
                CameraConfig(
                    id=str(source.get("CAMERA_ID", "front-door")).strip() or "front-door",
                    name=str(source.get("CAMERA_NAME", "Front Door")).strip() or "Front Door",
                    adapter=str(source.get("CAMERA_ADAPTER", "xiongmai_dvrip")).strip()
                    or "xiongmai_dvrip",
                    host=str(source.get("CAMERA_HOST", "192.0.2.100")).strip() or "192.0.2.100",
                    username=str(source.get("CAMERA_USERNAME", "admin")),
                    password=password,
                    dvrip_port=_env_int(source, "CAMERA_DVRIP_PORT", 34567),
                    rtsp_port=_env_int(source, "CAMERA_RTSP_PORT", 554),
                    onvif_port=_env_int(source, "CAMERA_ONVIF_PORT", 8899),
                    http_port=_env_int(source, "CAMERA_HTTP_PORT", 80),
                    channel=_env_int(source, "CAMERA_CHANNEL", 0),
                    go2rtc_base_url=go2rtc_base_url,
                    cache_dir=cache_dir,
                )
            ]
        return cls(
            data_dir=data_dir,
            cache_dir=cache_dir,
            api_bearer_token=str(source.get("API_BEARER_TOKEN", "")),
            allow_insecure_dev_token=_env_bool(source, "ALLOW_INSECURE_DEV_TOKEN", False),
            cameras=cameras,
            go2rtc_binary=str(source.get("GO2RTC_BINARY", "go2rtc")).strip() or "go2rtc",
            go2rtc_base_url=go2rtc_base_url,
            cache_quota_mb=_env_float(source, "CCTV_CACHE_QUOTA_MB", 1024.0),
            alerts_enabled=_env_bool(source, "CCTV_ALERTS_ENABLED", False),
            n8n_alert_webhook_url=str(source.get("N8N_ALERT_WEBHOOK_URL", "")).strip(),
            alert_debounce_seconds=_env_int(source, "ALERT_DEBOUNCE_SECONDS", 30),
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


class CameraStreamsResponse(BaseModel):
    sub_webrtc_url: str
    sub_mse_url: str
    sub_mjpeg_url: str
    sub_mp4_url: str
    main_webrtc_url: str
    main_mse_url: str
    main_mp4_url: str
    snapshot_url: str


class CameraSummaryResponse(BaseModel):
    id: str
    name: str
    adapter: str
    state: str
    last_seen_utc: str | None = None
    last_seen_ago_seconds: float | None = None
    reconnect_attempts: int
    active_profile: str
    streams: CameraStreamsResponse
    phase2_alerts_enabled: bool


class CameraListResponse(BaseModel):
    cameras: list[CameraSummaryResponse]
    count: int


class CameraStatusResponse(BaseModel):
    id: str
    name: str
    adapter: str
    state: str
    last_seen_utc: str | None = None
    last_seen_ago_seconds: float | None = None
    reconnect_attempts: int
    signal_drop_count: int
    active_profile: str
    sub_stream_warm: bool
    backoff_seconds: float
    backoff_steps_seconds: list[float]
    last_checked_utc: str | None = None
    last_good_snapshot_utc: str | None = None
    last_good_snapshot_ago_seconds: float | None = None
    last_timeline_status: str | None = None
    go2rtc_running: bool = False
    streams: CameraStreamsResponse
    phase2_alerts_enabled: bool


class CameraDiagnosticsResponse(BaseModel):
    camera_id: str
    adapter: str
    go2rtc_running: bool = False
    go2rtc_streams: list[str] = Field(default_factory=list)
    ports: dict[str, bool] = Field(default_factory=dict)
    auth_status: str
    auth_ret: int | None = None
    hint: str
    checked_at_utc: str


class RecordingSegmentResponse(BaseModel):
    clip_id: str
    start_utc: str
    end_utc: str
    duration_seconds: float
    event_type: str
    size_bytes: int


class RecordingTimelineResponse(BaseModel):
    camera_id: str
    date: str
    segments: list[RecordingSegmentResponse]
    count: int
    status_detail: str | None = None


class CameraAlertItem(BaseModel):
    id: int
    camera_id: str
    alert_type: str
    verdict: str | None = None
    created_at_utc: str
    snapshot_path: str | None = None
    payload: dict[str, Any] | None = None


class CameraAlertsResponse(BaseModel):
    enabled: bool
    phase: int
    alerts: list[CameraAlertItem]
    message: str


# ---------------------------------------------------------------------------
# Error handlers & middleware
# ---------------------------------------------------------------------------

def api_error(
    status_code: int,
    code: str,
    message: str,
    *,
    headers: dict[str, str] | None = None,
) -> HTTPException:
    return HTTPException(
        status_code=status_code,
        detail={"error": {"code": code, "message": message}},
        headers=headers,
    )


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
                416: "range_not_satisfiable",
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


def _valid_clip_id(clip_id: str) -> bool:
    value = (clip_id or "").strip()
    if not value or ".." in value or "/" in value or "\\" in value:
        return False
    return bool(CLIP_ID_RE.fullmatch(value))


def _parse_single_range(header_value: str, total: int) -> tuple[int, int]:
    value = header_value.strip()
    if not value.lower().startswith("bytes=") or "," in value or total <= 0:
        raise ValueError("invalid range")
    spec = value.split("=", 1)[1].strip()
    if "-" not in spec:
        raise ValueError("invalid range")
    start_text, end_text = spec.split("-", 1)
    if not start_text and not end_text:
        raise ValueError("invalid range")
    if not start_text:
        suffix = int(end_text)
        if suffix <= 0:
            raise ValueError("invalid range")
        start = max(0, total - suffix)
        end = total - 1
    else:
        start = int(start_text)
        end = int(end_text) if end_text else total - 1
        if start < 0 or start >= total:
            raise ValueError("invalid range")
        end = min(end, total - 1)
        if end < start:
            raise ValueError("invalid range")
    return start, end


# ---------------------------------------------------------------------------
# App factory
# ---------------------------------------------------------------------------

def create_app(
    settings: Settings | None = None,
    *,
    adapter_factory: Callable[[CameraConfig], CameraAdapter] | None = None,
    adapters: dict[str, CameraAdapter] | None = None,
    cache_manager: CctvCacheManager | None = None,
    store: CctvStore | None = None,
    go2rtc_manager: Go2rtcManager | None = None,
    now_fn: Callable[[], float] | None = None,
) -> FastAPI:
    cfg = settings or Settings.from_env()
    started_at = time.monotonic()
    clock = now_fn or time.time
    cache = cache_manager or CctvCacheManager(cfg.cache_dir, cfg.cache_quota_mb)
    cctv_store = store or CctvStore(cfg.data_dir / "cctv.db")
    go2rtc = go2rtc_manager or Go2rtcManager(
        cfg.data_dir / "go2rtc.yaml",
        base_url=cfg.go2rtc_base_url,
        binary=cfg.go2rtc_binary,
    )
    factory = adapter_factory or create_camera_adapter

    camera_adapters: dict[str, CameraAdapter] = {}
    for camera in cfg.cameras:
        if adapters and camera.id in adapters:
            camera_adapters[camera.id] = adapters[camera.id]
        else:
            camera_adapters[camera.id] = factory(camera)
    states: dict[str, CameraReconnectState] = {}
    for camera in cfg.cameras:
        adapter = camera_adapters[camera.id]
        states[camera.id] = CameraReconnectState(
            initially_online=bool(getattr(adapter, "initially_online", False)),
            now_fn=clock,
        )
    try:
        go2rtc.write_config(cfg.cameras, camera_adapters)
    except Exception:  # noqa: BLE001
        pass

    app = FastAPI(
        title="Pocket Homelab — cctv-bridge",
        description=(
            "Phase 1 Core local LAN Camera Feed bridge with pluggable adapters, pre-warmed "
            "Sub-Stream via go2rtc, fast weak-Wi-Fi reconnect, SD-card Recording Timeline with "
            "on-demand Range streaming and FIFO Cache Quota, plus a disabled Phase 2 Camera Alert stub."
        ),
        version=SERVICE_VERSION,
    )
    app.state.settings = cfg
    app.state.cache_manager = cache
    app.state.store = cctv_store
    app.state.go2rtc_manager = go2rtc
    app.state.adapters = camera_adapters
    app.state.states = states
    app.state.now_fn = clock

    install_common_handlers(app)
    install_security_middleware(app)

    def _runtime(camera_id: str) -> tuple[CameraConfig, CameraAdapter, CameraReconnectState]:
        for camera in cfg.cameras:
            if camera.id == camera_id:
                return camera, camera_adapters[camera_id], states[camera_id]
        raise api_error(404, "camera_not_found", f"Camera '{camera_id}' not found.")

    def _last_good_epoch(camera_id: str) -> float | None:
        return cache.last_good_timestamps().get(camera_id)

    def _summary(camera: CameraConfig, adapter: CameraAdapter, state: CameraReconnectState, now: float) -> dict[str, Any]:
        last_seen = state.last_seen_utc_epoch
        return {
            "id": camera.id,
            "name": camera.name,
            "adapter": adapter.adapter_name,
            "state": state.state,
            "last_seen_utc": epoch_to_iso(last_seen),
            "last_seen_ago_seconds": round(max(0.0, now - last_seen), 1) if last_seen is not None else None,
            "reconnect_attempts": state.reconnect_attempts,
            "active_profile": state.active_profile,
            "streams": adapter.stream_urls().model_dump(),
            "phase2_alerts_enabled": bool(cfg.alerts_enabled),
        }

    async def _call_go2rtc_probe(probe: Any, timeout: float) -> Any:
        try:
            return await _maybe_await(probe(timeout=timeout))
        except TypeError:
            return await _maybe_await(probe())

    async def _probe_go2rtc_running() -> bool:
        probe = getattr(go2rtc, "probe_go2rtc", None)
        if not callable(probe):
            return False
        try:
            result = await _call_go2rtc_probe(probe, 0.25)
            if isinstance(result, dict):
                return bool(result.get("running", False))
            return bool(getattr(result, "running", False))
        except Exception:  # noqa: BLE001
            return False

    def _status(
        camera: CameraConfig,
        adapter: CameraAdapter,
        state: CameraReconnectState,
        now: float,
        *,
        go2rtc_running: bool = False,
    ) -> dict[str, Any]:
        last_seen = state.last_seen_utc_epoch
        last_checked = state.last_checked_utc_epoch
        last_good = _last_good_epoch(camera.id)
        return {
            "id": camera.id,
            "name": camera.name,
            "adapter": adapter.adapter_name,
            "state": state.state,
            "last_seen_utc": epoch_to_iso(last_seen),
            "last_seen_ago_seconds": round(max(0.0, now - last_seen), 1) if last_seen is not None else None,
            "reconnect_attempts": state.reconnect_attempts,
            "signal_drop_count": state.signal_drop_count,
            "active_profile": state.active_profile,
            "sub_stream_warm": state.sub_stream_warm,
            "backoff_seconds": state.next_backoff_seconds(),
            "backoff_steps_seconds": [1.0, 2.0, 5.0],
            "last_checked_utc": epoch_to_iso(last_checked),
            "last_good_snapshot_utc": epoch_to_iso(last_good),
            "last_good_snapshot_ago_seconds": round(max(0.0, now - last_good), 1) if last_good is not None else None,
            "last_timeline_status": getattr(adapter, "last_timeline_status", None),
            "go2rtc_running": bool(go2rtc_running),
            "streams": adapter.stream_urls().model_dump(),
            "phase2_alerts_enabled": bool(cfg.alerts_enabled),
        }

    def _mark_online(camera_id: str, state: CameraReconnectState, now: float) -> None:
        was_online = state.state == "online"
        state.mark_online(now)
        if not was_online:
            cctv_store.record_event(camera_id, "reconnect_success", now, "camera_online")
            cctv_store.record_telemetry(
                camera_id=camera_id,
                event_type="reconnect_success",
                timestamp_utc=now,
                reconnect_attempts=state.reconnect_attempts,
                backoff_seconds=None,
                signal_drop_count=state.signal_drop_count,
            )

    def _record_failure(camera_id: str, state: CameraReconnectState, now: float, detail: str | None = None) -> float:
        was_online = state.state == "online"
        delay = state.record_failure(now)
        if was_online:
            cctv_store.record_event(camera_id, "signal_drop", now, "signal_drop")
        detail_text = detail or f"attempt={state.reconnect_attempts};backoff={delay}s"
        cctv_store.record_event(camera_id, "reconnect_attempt", now, detail_text)
        cctv_store.record_telemetry(
            camera_id=camera_id,
            event_type="reconnect_attempt",
            timestamp_utc=now,
            reconnect_attempts=state.reconnect_attempts,
            backoff_seconds=delay,
            signal_drop_count=state.signal_drop_count,
            detail=detail_text,
        )
        return delay

    @app.get(
        "/health",
        response_model=HealthResponse,
        operation_id="cctv_bridge_health",
        summary="Check cctv-bridge Service health",
        description="Returns health, version, uptime, and UTC timestamp of the cctv-bridge Service.",
        tags=["health"],
    )
    def cctv_bridge_health() -> dict[str, Any]:
        return {
            "service": SERVICE_NAME,
            "status": "ok",
            "version": SERVICE_VERSION,
            "uptime_seconds": round(time.monotonic() - started_at, 2),
            "timestamp_utc": utc_now_iso(),
            "details": {"cameras_configured": len(cfg.cameras)},
        }

    @app.get(
        "/api/cameras",
        response_model=CameraListResponse,
        operation_id="list_cameras",
        summary="List configured cameras",
        description=(
            "Returns configured Camera Feeds with gateway-relative go2rtc proxy stream URLs, "
            "state, reconnect attempts, and active profile. Never exposes camera credentials."
        ),
        tags=["cameras"],
    )
    def list_cameras(request: Request) -> dict[str, Any]:
        now = float(clock())
        items = [
            _summary(camera, camera_adapters[camera.id], states[camera.id], now)
            for camera in cfg.cameras
        ]
        return {"cameras": items, "count": len(items)}

    @app.get(
        "/api/cameras/{camera_id}/status",
        response_model=CameraStatusResponse,
        operation_id="get_camera_status",
        summary="Get camera reconnect and stream status",
        description=(
            "Returns detailed reconnect backoff state (1s -> 2s -> 5s cap), Sub-Stream warm "
            "status, signal drop count, last-good snapshot timestamp, and stream URLs."
        ),
        tags=["cameras"],
    )
    async def get_camera_status(camera_id: str, request: Request) -> dict[str, Any]:
        camera, adapter, state = _runtime(camera_id)
        go2rtc_running = await _probe_go2rtc_running()
        return _status(camera, adapter, state, float(clock()), go2rtc_running=go2rtc_running)

    @app.get(
        "/api/cameras/{camera_id}/diagnostics",
        response_model=CameraDiagnosticsResponse,
        operation_id="diagnose_camera",
        summary="Diagnose camera port reachability, DVRIP auth, and go2rtc",
        description=(
            "Probes TCP reachability for DVRIP, RTSP, ONVIF, and HTTP ports concurrently, "
            "attempts a sanitized Sofia DVRIP login where supported, and reports go2rtc "
            "running state and configured stream names. Never returns credentials."
        ),
        tags=["cameras"],
    )
    async def diagnose_camera(camera_id: str, request: Request) -> dict[str, Any]:
        camera, adapter, _state = _runtime(camera_id)
        now = float(clock())
        diagnose_fn = getattr(adapter, "diagnose", None)
        if callable(diagnose_fn):
            try:
                diag = await _maybe_await(diagnose_fn())
            except Exception:  # noqa: BLE001
                diag = {}
        else:
            diag = {}
        if not isinstance(diag, dict):
            diag = {}
        probe = getattr(go2rtc, "probe_go2rtc", None)
        go2rtc_probe: dict[str, Any] = {"running": False, "streams": [], "error": None}
        if callable(probe):
            try:
                raw_probe = await _call_go2rtc_probe(probe, 0.5)
                if isinstance(raw_probe, dict):
                    go2rtc_probe = raw_probe
            except Exception:  # noqa: BLE001
                pass
        raw_ports = diag.get("ports")
        ports = raw_ports if isinstance(raw_ports, dict) else {}
        normalized_ports = {
            "dvrip": bool(ports.get("dvrip", False)),
            "rtsp": bool(ports.get("rtsp", False)),
            "onvif": bool(ports.get("onvif", False)),
            "http": bool(ports.get("http", False)),
        }
        raw_streams = go2rtc_probe.get("streams")
        streams = [str(item) for item in raw_streams] if isinstance(raw_streams, list) else []
        auth_ret = diag.get("auth_ret")
        return {
            "camera_id": camera.id,
            "adapter": adapter.adapter_name,
            "go2rtc_running": bool(go2rtc_probe.get("running", False)),
            "go2rtc_streams": streams,
            "ports": normalized_ports,
            "auth_status": str(diag.get("auth_status") or "unreachable"),
            "auth_ret": int(auth_ret) if isinstance(auth_ret, int) else None,
            "hint": str(diag.get("hint") or "Diagnostics completed."),
            "checked_at_utc": utc_now_iso(now),
        }

    @app.get(
        "/api/cameras/{camera_id}/snapshot",
        response_model=bytes,
        operation_id="get_camera_snapshot",
        summary="Get a camera snapshot JPEG",
        description=(
            "Returns a live JPEG frame, or a cached last-good JPEG frame with X-Camera-State "
            "and X-Last-Seen-Seconds headers during weak-Wi-Fi reconnects, or a synthetic "
            "placeholder JPEG if no frame has ever been seen."
        ),
        tags=["cameras"],
        responses={
            200: {
                "content": {"image/jpeg": {}},
                "description": "JPEG camera snapshot or placeholder frame.",
            }
        },
        response_class=Response,
    )
    async def get_camera_snapshot(camera_id: str, request: Request) -> Response:
        _camera, adapter, state = _runtime(camera_id)
        now = float(clock())
        try:
            jpeg_raw = await _maybe_await(adapter.snapshot())
            if not isinstance(jpeg_raw, (bytes, bytearray)) or not jpeg_raw:
                raise AdapterUnavailableError("Camera snapshot unavailable")
            jpeg = bytes(jpeg_raw)
            stored_path = cache.write_last_good(camera_id, jpeg)
            if stored_path is not None:
                try:
                    os.utime(stored_path, (now, now))
                except OSError:
                    pass
            _mark_online(camera_id, state, now)
            return Response(
                content=jpeg,
                media_type="image/jpeg",
                headers={
                    "X-Camera-State": "online",
                    "X-Last-Seen-Seconds": "0",
                    "X-Snapshot-Source": "live",
                    "Cache-Control": "no-store",
                    "X-Content-Type-Options": "nosniff",
                },
            )
        except Exception:  # noqa: BLE001 - weak-Wi-Fi drop falls back gracefully
            _record_failure(camera_id, state, now, "snapshot_unavailable")
            last_good = cache.read_last_good(camera_id)
            if last_good is not None:
                body = last_good
                source = "last_good"
            else:
                body = MINIMAL_JPEG_BYTES
                source = "placeholder"
            last_seen = state.last_seen_utc_epoch
            last_seen_seconds = str(int(max(0.0, now - last_seen))) if last_seen is not None else "-1"
            return Response(
                content=body,
                media_type="image/jpeg",
                headers={
                    "X-Camera-State": state.state,
                    "X-Last-Seen-Seconds": last_seen_seconds,
                    "X-Snapshot-Source": source,
                    "Cache-Control": "no-store",
                    "X-Content-Type-Options": "nosniff",
                },
            )

    @app.post(
        "/api/cameras/{camera_id}/reconnect",
        response_model=CameraStatusResponse,
        operation_id="reconnect_camera",
        summary="Trigger immediate camera reconnect",
        description=(
            "Refreshes go2rtc streams, attempts an immediate adapter reconnect/health check, "
            "updates reconnect backoff state, and persists telemetry. Requires Bearer authentication."
        ),
        tags=["cameras"],
    )
    async def reconnect_camera(camera_id: str, request: Request) -> dict[str, Any]:
        camera, adapter, state = _runtime(camera_id)
        now = float(clock())
        try:
            go2rtc.refresh(cfg.cameras, camera_adapters)
        except Exception:  # noqa: BLE001
            pass
        reconnect_hook = getattr(adapter, "reconnect", None)
        if callable(reconnect_hook):
            try:
                await _maybe_await(reconnect_hook())
            except Exception:  # noqa: BLE001
                pass
        online = False
        try:
            health = await _maybe_await(adapter.health())
            if isinstance(health, dict):
                online = bool(health.get("online", False))
            else:
                online = bool(getattr(health, "online", False))
        except Exception:  # noqa: BLE001
            online = False
        if online:
            _mark_online(camera_id, state, now)
        else:
            _record_failure(camera_id, state, now, "reconnect_failed")
        go2rtc_running = await _probe_go2rtc_running()
        return _status(camera, adapter, state, now, go2rtc_running=go2rtc_running)

    @app.get(
        "/api/cameras/{camera_id}/recordings",
        response_model=RecordingTimelineResponse,
        operation_id="list_camera_recordings",
        summary="List SD-card Recording Timeline segments",
        description=(
            "Queries the camera SD card Recording Timeline for a strict YYYY-MM-DD date via "
            "the configured CameraAdapter and returns recording segments for on-demand playback."
        ),
        tags=["cameras"],
    )
    async def list_camera_recordings(
        camera_id: str,
        request: Request,
        date: str = Query(..., description="Recording Timeline date in strict YYYY-MM-DD format."),
    ) -> dict[str, Any]:
        _camera, adapter, _state = _runtime(camera_id)
        if not re.fullmatch(r"\d{4}-\d{2}-\d{2}", date or ""):
            raise api_error(422, "invalid_date", "date must use strict YYYY-MM-DD format.")
        try:
            datetime.strptime(date, "%Y-%m-%d")
        except ValueError as exc:
            raise api_error(422, "invalid_date", "date must be a valid calendar date.") from exc
        try:
            result = await _maybe_await(adapter.list_recordings(date))
        except Exception:  # noqa: BLE001 - offline camera returns empty timeline cleanly
            result = []
            try:
                adapter.last_timeline_status = "camera_unreachable"
            except Exception:  # noqa: BLE001
                pass
        status_detail = getattr(adapter, "last_timeline_status", None)
        raw_segments: list[Any]
        if isinstance(result, dict):
            raw_segments = list(result.get("segments") or [])
            status_detail = result.get("status_detail", status_detail)
        else:
            raw_segments = list(result or [])
        segments: list[dict[str, Any]] = []
        for item in raw_segments:
            try:
                if isinstance(item, RecordingSegment):
                    segments.append(item.model_dump())
                elif isinstance(item, dict):
                    segments.append(RecordingSegment.model_validate(item).model_dump())
                elif hasattr(item, "model_dump"):
                    segments.append(RecordingSegment.model_validate(item.model_dump()).model_dump())
            except Exception:  # noqa: BLE001
                continue
        return {
            "camera_id": camera_id,
            "date": date,
            "segments": segments,
            "count": len(segments),
            "status_detail": status_detail,
        }

    @app.get(
        "/api/cameras/{camera_id}/recordings/stream",
        response_model=bytes,
        operation_id="stream_camera_recording",
        summary="Stream an on-demand SD-card recording clip",
        description=(
            "Fetches and caches an on-demand SD-card clip under $CACHE_DIR/cctv/ with rolling "
            "FIFO Cache Quota enforcement, and supports HTTP Range requests (206 Partial Content)."
        ),
        tags=["cameras"],
        responses={
            200: {"content": {"video/mp4": {}}, "description": "Full clip stream."},
            206: {"content": {"video/mp4": {}}, "description": "Partial clip stream."},
        },
        response_class=Response,
    )
    async def stream_camera_recording(
        camera_id: str,
        request: Request,
        clip_id: str = Query(..., description="Clip identifier from the Recording Timeline."),
    ) -> Response:
        _camera, adapter, _state = _runtime(camera_id)
        if not _valid_clip_id(clip_id):
            raise api_error(
                400,
                "invalid_clip_id",
                "clip_id is invalid or contains unsafe path characters.",
            )
        cache_name = f"clip_{camera_id}_{hashlib.sha256(clip_id.encode('utf-8')).hexdigest()[:24]}.bin"
        cached = cache.read_bytes(cache_name)
        cache_hit = cached is not None
        if cached is not None:
            data = cached
        else:
            try:
                raw = await _maybe_await(adapter.stream_recording(clip_id))
            except ClipNotFoundError as exc:
                raise api_error(404, "clip_not_found", f"Clip '{clip_id}' not found.") from exc
            except AdapterUnavailableError as exc:
                raise api_error(503, "clip_unavailable", "Clip is unavailable from the camera.") from exc
            except Exception as exc:  # noqa: BLE001
                raise api_error(502, "clip_stream_failed", "Clip stream failed.") from exc
            if not isinstance(raw, (bytes, bytearray)) or not raw:
                raise api_error(404, "clip_not_found", f"Clip '{clip_id}' not found.")
            data = bytes(raw)
            cache.write_atomic(cache_name, data)

        total = len(data)
        range_header = request.headers.get("range")
        if range_header:
            try:
                start, end = _parse_single_range(range_header, total)
            except (ValueError, TypeError):
                raise api_error(
                    416,
                    "range_not_satisfiable",
                    f"Requested byte range is not satisfiable for a {total}-byte clip.",
                    headers={"Content-Range": f"bytes */{total}", "Accept-Ranges": "bytes"},
                )
            return Response(
                content=data[start:end + 1],
                status_code=206,
                media_type="video/mp4",
                headers={
                    "Content-Range": f"bytes {start}-{end}/{total}",
                    "Accept-Ranges": "bytes",
                    "Content-Length": str(end - start + 1),
                    "X-Clip-Cache": "hit" if cache_hit else "miss",
                },
            )
        return Response(
            content=data,
            status_code=200,
            media_type="video/mp4",
            headers={
                "Accept-Ranges": "bytes",
                "Content-Length": str(total),
                "X-Clip-Cache": "hit" if cache_hit else "miss",
            },
        )

    @app.get(
        "/api/cameras/{camera_id}/alerts",
        response_model=CameraAlertsResponse,
        operation_id="list_camera_alerts",
        summary="List Phase 2 Camera Alerts (disabled by default)",
        description=(
            "Phase 2 stub endpoint. Returns the disabled Phase 2 Camera Alert message when "
            "CCTV_ALERTS_ENABLED=false, or stored alert rows when explicitly enabled."
        ),
        tags=["cameras"],
    )
    def list_camera_alerts(camera_id: str, request: Request) -> dict[str, Any]:
        _camera, _adapter, _state = _runtime(camera_id)
        if not cfg.alerts_enabled:
            return {
                "enabled": False,
                "phase": 2,
                "alerts": [],
                "message": PHASE2_DISABLED_MESSAGE,
            }
        alerts = []
        for item in cctv_store.list_alerts(camera_id):
            alerts.append(
                {
                    "id": item["id"],
                    "camera_id": item["camera_id"],
                    "alert_type": item["alert_type"],
                    "verdict": item.get("verdict"),
                    "created_at_utc": epoch_to_iso(item["created_at_utc"]),
                    "snapshot_path": item.get("snapshot_path"),
                    "payload": item.get("payload"),
                }
            )
        return {
            "enabled": True,
            "phase": 2,
            "alerts": alerts,
            "message": "Phase 2 Camera Alerts are enabled.",
        }

    return app


app = create_app()
