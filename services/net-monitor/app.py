"""Pocket Homelab — net-monitor Service (:8004).

Non-netlink LAN IP discovery, Active LAN Sweep, Connectivity Blackbox, on-demand
speedtest, Home Wi-Fi QR, and Main PC Wake-on-LAN. Hermes-ready OpenAPI 3.1
endpoints follow docs/api-contract.md Section 3.4.
"""

from __future__ import annotations

import asyncio
import hmac
import inspect
import math
import os
import time
from contextlib import asynccontextmanager, suppress
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, Literal

import httpx
from fastapi import FastAPI, HTTPException, Query, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from pydantic import BaseModel, Field
from starlette.exceptions import HTTPException as StarletteHTTPException

from network import (
    ConnectivityBlackbox,
    build_wifi_qr_payload,
    build_wol_packet,
    derive_subnet,
    generate_wifi_qr_svg,
    get_lan_ip,
    is_placeholder_wifi_value,
    normalize_mac,
    redact_wifi_uri,
    run_http_speedtest,
    run_lan_sweep,
    send_wol_packet,
    summarize_samples,
    wan_status_from_latest,
)
from store import NetworkStore

SERVICE_NAME = "net-monitor"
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


# ---------------------------------------------------------------------------
# Settings
# ---------------------------------------------------------------------------

def _env_float(env, key: str, default: float) -> float:
    try:
        return float(env.get(key, default))
    except (TypeError, ValueError):
        return default


def _env_int(env, key: str, default: int) -> int:
    try:
        return int(float(env.get(key, default)))
    except (TypeError, ValueError):
        return default


@dataclass
class Settings:
    data_dir: Path
    api_bearer_token: str
    allow_insecure_dev_token: bool
    wan_ping_targets: list[str] = field(default_factory=lambda: ["1.1.1.1", "8.8.8.8"])
    wan_ping_interval_seconds: float = 45.0
    lan_sweep_subnet: str = ""
    lan_sweep_interval_seconds: float = 240.0
    lan_sweep_min_interval_seconds: float = 10.0
    speedtest_cooldown_seconds: float = 300.0
    speedtest_download_url: str = "https://speed.cloudflare.com/__down?bytes=2000000"
    home_wifi_ssid: str = ""
    home_wifi_password: str = ""
    home_wifi_security: str = "WPA"
    main_pc_mac: str = ""
    main_pc_wol_broadcast: str = "192.168.1.255"
    main_pc_wol_port: int = 9
    sys_monitor_url: str = "http://127.0.0.1:8001"

    @classmethod
    def from_env(cls, env=None) -> "Settings":
        source = os.environ if env is None else env
        targets_raw = str(source.get("WAN_PING_TARGETS", "1.1.1.1,8.8.8.8"))
        targets = [part.strip() for part in targets_raw.split(",") if part.strip()]
        if not targets:
            targets = ["1.1.1.1", "8.8.8.8"]
        return cls(
            data_dir=Path(source.get("DATA_DIR", "./data")),
            api_bearer_token=str(source.get("API_BEARER_TOKEN", "")),
            allow_insecure_dev_token=str(source.get("ALLOW_INSECURE_DEV_TOKEN", "")).strip().lower()
            in {"1", "true", "yes", "on"},
            wan_ping_targets=targets,
            wan_ping_interval_seconds=_env_float(source, "WAN_PING_INTERVAL_SECONDS", 45.0),
            lan_sweep_subnet=str(source.get("LAN_SWEEP_SUBNET", "")).strip(),
            lan_sweep_interval_seconds=_env_float(source, "LAN_SWEEP_INTERVAL_SECONDS", 240.0),
            lan_sweep_min_interval_seconds=_env_float(source, "LAN_SWEEP_MIN_INTERVAL_SECONDS", 10.0),
            speedtest_cooldown_seconds=_env_float(source, "SPEEDTEST_COOLDOWN_SECONDS", 300.0),
            speedtest_download_url=str(
                source.get("SPEEDTEST_DOWNLOAD_URL", "https://speed.cloudflare.com/__down?bytes=2000000")
            ).strip()
            or "https://speed.cloudflare.com/__down?bytes=2000000",
            home_wifi_ssid=str(source.get("HOME_WIFI_SSID", "")),
            home_wifi_password=str(source.get("HOME_WIFI_PASSWORD", "")),
            home_wifi_security=str(source.get("HOME_WIFI_SECURITY", "WPA")).strip() or "WPA",
            main_pc_mac=str(source.get("MAIN_PC_MAC", "")).strip(),
            main_pc_wol_broadcast=str(source.get("MAIN_PC_WOL_BROADCAST", "192.168.1.255")).strip()
            or "192.168.1.255",
            main_pc_wol_port=_env_int(source, "MAIN_PC_WOL_PORT", 9),
            sys_monitor_url=str(source.get("SYS_MONITOR_URL", "http://127.0.0.1:8001")).strip(),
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


class WanSampleResponse(BaseModel):
    timestamp_utc: str
    target: str
    online: bool
    latency_ms: float | None = None


class OutageResponse(BaseModel):
    target: str
    started_at_utc: str
    ended_at_utc: str | None = None
    duration_seconds: float
    ongoing: bool


class BlackboxStats(BaseModel):
    sample_count: int
    successful_samples: int
    failed_samples: int
    average_latency_ms: float | None = None
    uptime_percent: float
    packet_loss_percent: float


class BlackboxResponse(BaseModel):
    window_hours: int
    generated_at_utc: str
    wan_status: Literal["online", "degraded", "offline"]
    stats: BlackboxStats
    samples: list[WanSampleResponse]
    outages: list[OutageResponse]
    total_outages: int


class LanSweepResponse(BaseModel):
    available: bool
    timestamp_utc: str | None = None
    subnet: str | None = None
    method: str | None = None
    device_count: int = 0
    active_ips: list[str] = Field(default_factory=list)
    duration_ms: float | None = None


class SpeedtestResultResponse(BaseModel):
    id: int | None = None
    tested_at_utc: str
    download_mbps: float | None = None
    latency_ms: float | None = None
    source: str | None = None


class NetworkSummaryResponse(BaseModel):
    timestamp_utc: str
    lan_ip: str | None = None
    wifi_ssid: str | None = None
    wan_status: Literal["online", "degraded", "offline"]
    uptime_24h_percent: float
    avg_latency_ms: float | None = None
    packet_loss_percent: float
    lan_device_count: int = 0
    latest_lan_sweep: LanSweepResponse | None = None
    latest_speedtest: SpeedtestResultResponse | None = None


class WifiQrResponse(BaseModel):
    configured: bool
    ssid: str | None = None
    security: str | None = None
    svg: str | None = None
    wifi_uri_redacted: str | None = None
    message: str


class WakeOnLanResponse(BaseModel):
    sent: bool
    mac: str
    broadcast: str
    port: int
    packet_bytes: int
    message: str


# ---------------------------------------------------------------------------
# Error handlers & middleware
# ---------------------------------------------------------------------------

def api_error(
    status_code: int,
    code: str,
    message: str,
    *,
    extra: dict[str, Any] | None = None,
    headers: dict[str, str] | None = None,
) -> HTTPException:
    error: dict[str, Any] = {"code": code, "message": message}
    content: dict[str, Any] = {"error": error}
    if extra:
        error.update(extra)
        content.update(extra)
    return HTTPException(status_code=status_code, detail=content, headers=headers)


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
                502: "bad_gateway",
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
# Response builders
# ---------------------------------------------------------------------------

def _sweep_response(row: dict[str, Any] | None) -> dict[str, Any]:
    if row is None:
        return {
            "available": False,
            "timestamp_utc": None,
            "subnet": None,
            "method": None,
            "device_count": 0,
            "active_ips": [],
            "duration_ms": None,
        }
    return {
        "available": True,
        "timestamp_utc": epoch_to_iso(row["scanned_at_utc"]),
        "subnet": row["subnet"],
        "method": row["method"],
        "device_count": int(row["device_count"]),
        "active_ips": list(row["active_ips"]),
        "duration_ms": float(row.get("duration_ms", 0.0)),
    }


def _speedtest_response(row: dict[str, Any] | None) -> dict[str, Any] | None:
    if row is None:
        return None
    return {
        "id": row.get("id"),
        "tested_at_utc": epoch_to_iso(row["tested_at_utc"]),
        "download_mbps": row.get("download_mbps"),
        "latency_ms": row.get("latency_ms"),
        "source": row.get("source"),
    }


def _blackbox_report(store: NetworkStore, hours: int, now: float) -> dict[str, Any]:
    cutoff = now - hours * 3600.0
    samples = store.list_wan_samples(cutoff)
    stats = summarize_samples(samples)
    outages = store.list_outages(cutoff, now=now)
    latest = store.latest_wan_round()
    return {
        "window_hours": hours,
        "generated_at_utc": utc_now_iso(now),
        "wan_status": wan_status_from_latest(latest),
        "stats": stats,
        "samples": [
            {
                "timestamp_utc": epoch_to_iso(sample["timestamp_utc"]),
                "target": sample["target"],
                "online": sample["online"],
                "latency_ms": sample["latency_ms"],
            }
            for sample in samples
        ],
        "outages": [
            {
                "target": outage["target"],
                "started_at_utc": epoch_to_iso(outage["started_at_utc"]),
                "ended_at_utc": epoch_to_iso(outage["ended_at_utc"])
                if outage["ended_at_utc"] is not None
                else None,
                "duration_seconds": round(float(outage["duration_seconds"]), 2),
                "ongoing": bool(outage["ongoing"]),
            }
            for outage in outages
        ],
        "total_outages": len(outages),
    }


# ---------------------------------------------------------------------------
# App factory
# ---------------------------------------------------------------------------

def create_app(
    settings: Settings | None = None,
    *,
    store: NetworkStore | None = None,
    lan_ip_provider: Callable[[], Any] | None = None,
    probe_fn: Callable[..., Any] | None = None,
    lan_sweep_runner: Callable[[str, float], Any] | None = None,
    speedtest_runner: Callable[[], Any] | None = None,
    wol_sender: Callable[[bytes, str, int], Any] | None = None,
    thermal_check: Callable[[], Any] | None = None,
    now_fn: Callable[[], float] | None = None,
    background_tasks: bool | None = None,
) -> FastAPI:
    cfg = settings or Settings.from_env()
    started_at = time.monotonic()
    clock = now_fn or time.time
    network_store = store or NetworkStore(cfg.data_dir / "network.db")
    blackbox = ConnectivityBlackbox(
        network_store,
        cfg.wan_ping_targets,
        probe_fn=probe_fn,
        now_fn=clock,
    )
    ip_provider = lan_ip_provider or get_lan_ip

    async def _resolve_lan_ip() -> str | None:
        try:
            value = await _maybe_await(ip_provider())
        except Exception:  # noqa: BLE001
            return None
        if isinstance(value, str) and value.strip():
            return value.strip()
        return None

    async def _default_lan_sweep(subnet: str, moment: float) -> dict[str, Any]:
        return await run_lan_sweep(subnet, now_fn=lambda: moment)

    sweep_runner = lan_sweep_runner or _default_lan_sweep
    speed_runner = speedtest_runner or (
        lambda: run_http_speedtest(cfg.speedtest_download_url)
    )

    async def _default_thermal_check() -> bool:
        flag = os.environ.get("THERMAL_GUARD_SHED_NON_ESSENTIAL_LOAD", "").strip().lower()
        if flag in {"1", "true", "yes", "on"}:
            return True
        if not cfg.sys_monitor_url:
            return False
        try:
            async with httpx.AsyncClient(timeout=0.5) as client:
                response = await client.get(
                    f"{cfg.sys_monitor_url.rstrip('/')}/api/system/telemetry"
                )
            if response.status_code == 200:
                payload = response.json()
                guard = payload.get("thermal_guard") or {}
                return bool(guard.get("shed_non_essential_load", False))
        except Exception:  # noqa: BLE001 - sys-monitor unreachable must not block sweep
            return False
        return False

    thermal_probe = thermal_check or _default_thermal_check

    async def _is_thermal_shedding() -> bool:
        try:
            return bool(await _maybe_await(thermal_probe()))
        except Exception:  # noqa: BLE001
            return False

    if background_tasks is None:
        disabled = os.environ.get("NET_MONITOR_DISABLE_BACKGROUND", "").strip().lower() in {
            "1",
            "true",
            "yes",
            "on",
        }
        background_enabled = not disabled
    else:
        background_enabled = bool(background_tasks)

    async def _blackbox_loop() -> None:
        await asyncio.sleep(1.0)
        while True:
            try:
                await blackbox.collect_once()
            except Exception:  # noqa: BLE001
                pass
            await asyncio.sleep(max(1.0, float(cfg.wan_ping_interval_seconds)))

    async def _lan_sweep_loop() -> None:
        await asyncio.sleep(3.0)
        while True:
            try:
                if not await _is_thermal_shedding():
                    lan_ip = await _resolve_lan_ip()
                    subnet = derive_subnet(lan_ip, cfg.lan_sweep_subnet)
                    if subnet:
                        moment = float(clock())
                        result = await _maybe_await(sweep_runner(subnet, moment))
                        if isinstance(result, dict):
                            result.setdefault("scanned_at_epoch", moment)
                            network_store.insert_lan_sweep(result)
            except Exception:  # noqa: BLE001
                pass
            await asyncio.sleep(max(1.0, float(cfg.lan_sweep_interval_seconds)))

    @asynccontextmanager
    async def lifespan(_app: FastAPI):
        tasks: list[asyncio.Task] = []
        if background_enabled:
            tasks.append(asyncio.create_task(_blackbox_loop()))
            tasks.append(asyncio.create_task(_lan_sweep_loop()))
        try:
            yield
        finally:
            for task in tasks:
                task.cancel()
            for task in tasks:
                with suppress(asyncio.CancelledError, Exception):
                    await task

    app = FastAPI(
        title="Pocket Homelab — net-monitor",
        description=(
            "Non-netlink LAN IP discovery, Active LAN Sweep, Connectivity Blackbox, "
            "on-demand WAN speedtest, Home Wi-Fi QR, and Main PC Wake-on-LAN."
        ),
        version=SERVICE_VERSION,
        lifespan=lifespan,
    )
    app.state.settings = cfg
    app.state.store = network_store
    app.state.blackbox = blackbox
    app.state.lan_ip_provider = ip_provider
    app.state.sweep_runner = sweep_runner
    app.state.speedtest_runner = speed_runner
    app.state.wol_sender = wol_sender
    app.state.thermal_check = thermal_probe
    app.state.now_fn = clock

    install_common_handlers(app)
    install_security_middleware(app)

    @app.get(
        "/health",
        response_model=HealthResponse,
        operation_id="net_monitor_health",
        summary="Check net-monitor Service health",
        description="Returns health, version, uptime, and UTC timestamp of the net-monitor Service.",
        tags=["health"],
    )
    def net_monitor_health() -> dict[str, Any]:
        return {
            "service": SERVICE_NAME,
            "status": "ok",
            "version": SERVICE_VERSION,
            "uptime_seconds": round(time.monotonic() - started_at, 2),
            "timestamp_utc": utc_now_iso(),
            "details": {},
        }

    @app.get(
        "/api/network/summary",
        response_model=NetworkSummaryResponse,
        operation_id="get_network_summary",
        summary="Get network health summary",
        description=(
            "Returns Primary Host LAN IP (discovered without netlink), configured Wi-Fi SSID "
            "label, WAN status, rolling 24h uptime, average latency, packet loss, latest LAN "
            "Sweep device count, and latest speedtest result."
        ),
        tags=["network"],
    )
    async def get_network_summary(request: Request) -> dict[str, Any]:
        moment = float(clock())
        lan_ip = await _resolve_lan_ip()
        ssid: str | None = None
        if not is_placeholder_wifi_value(cfg.home_wifi_ssid):
            ssid = cfg.home_wifi_ssid.strip()
        cutoff = moment - 24 * 3600.0
        samples = network_store.list_wan_samples(cutoff)
        stats = summarize_samples(samples)
        latest_sweep = network_store.get_latest_lan_sweep()
        latest_speed = network_store.get_latest_speedtest()
        return {
            "timestamp_utc": utc_now_iso(moment),
            "lan_ip": lan_ip,
            "wifi_ssid": ssid,
            "wan_status": wan_status_from_latest(network_store.latest_wan_round()),
            "uptime_24h_percent": stats["uptime_percent"],
            "avg_latency_ms": stats["average_latency_ms"],
            "packet_loss_percent": stats["packet_loss_percent"],
            "lan_device_count": int(latest_sweep["device_count"]) if latest_sweep else 0,
            "latest_lan_sweep": _sweep_response(latest_sweep),
            "latest_speedtest": _speedtest_response(latest_speed),
        }

    @app.get(
        "/api/network/blackbox",
        response_model=BlackboxResponse,
        operation_id="get_connectivity_blackbox",
        summary="Get Connectivity Blackbox samples and outages",
        description=(
            "Returns Connectivity Blackbox WAN latency samples, exact recorded outage start/end "
            "timestamps and durations, and rolling window uptime/latency/packet-loss statistics."
        ),
        tags=["network"],
    )
    def get_connectivity_blackbox(
        request: Request,
        hours: int = Query(default=24, ge=1, le=720, description="Rolling window in hours."),
    ) -> dict[str, Any]:
        now = float(clock())
        return _blackbox_report(network_store, hours, now)

    @app.get(
        "/api/network/lan-sweep",
        response_model=LanSweepResponse,
        operation_id="get_lan_sweep",
        summary="Get latest LAN Sweep result",
        description=(
            "Returns the latest LAN Sweep timestamp, subnet, method, connected device count, "
            "and discovered active IPs."
        ),
        tags=["network"],
    )
    def get_lan_sweep() -> dict[str, Any]:
        return _sweep_response(network_store.get_latest_lan_sweep())

    @app.post(
        "/api/network/lan-sweep/run",
        response_model=LanSweepResponse,
        operation_id="trigger_lan_sweep",
        summary="Run an on-demand LAN Sweep",
        description=(
            "Runs an on-demand Active LAN Sweep over the configured or derived subnet, respecting "
            "Thermal Guard and a short rate limit. Persists the sweep in network.db. "
            "Requires Bearer authentication."
        ),
        tags=["network"],
    )
    async def trigger_lan_sweep(request: Request) -> dict[str, Any]:
        if await _is_thermal_shedding():
            raise api_error(
                503,
                "thermal_guard_shedding",
                "Thermal Guard is shedding non-essential load; LAN Sweep is temporarily paused.",
            )
        moment = float(clock())
        existing = network_store.get_latest_lan_sweep()
        min_interval = float(cfg.lan_sweep_min_interval_seconds)
        if existing is not None and min_interval > 0:
            elapsed = moment - float(existing["scanned_at_utc"])
            if elapsed < min_interval:
                retry_after = max(1, int(math.ceil(min_interval - elapsed)))
                raise api_error(
                    429,
                    "lan_sweep_rate_limited",
                    f"LAN Sweep rate limited; retry after {retry_after} seconds.",
                    extra={"retry_after_seconds": retry_after},
                    headers={"Retry-After": str(retry_after)},
                )
        lan_ip = await _resolve_lan_ip()
        subnet = derive_subnet(lan_ip, cfg.lan_sweep_subnet)
        if not subnet:
            raise api_error(
                503,
                "lan_subnet_unavailable",
                "Unable to determine LAN subnet; set LAN_SWEEP_SUBNET or ensure a LAN IP is available.",
            )
        try:
            result = await _maybe_await(sweep_runner(subnet, moment))
            if not isinstance(result, dict):
                raise ValueError("LAN Sweep runner returned invalid result")
            result.setdefault("scanned_at_epoch", moment)
            stored = network_store.insert_lan_sweep(result)
        except ValueError as exc:
            raise api_error(400, "lan_sweep_failed", str(exc)) from exc
        except Exception as exc:  # noqa: BLE001
            raise api_error(502, "lan_sweep_failed", f"LAN Sweep failed: {exc.__class__.__name__}") from exc
        return _sweep_response(stored)

    @app.post(
        "/api/network/speedtest",
        response_model=SpeedtestResultResponse,
        operation_id="run_speedtest",
        summary="Run an on-demand WAN speedtest",
        description=(
            "Runs an on-demand WAN speedtest strictly rate-limited by SPEEDTEST_COOLDOWN_SECONDS. "
            "Returns HTTP 429 with retry_after_seconds within cooldown. Persists the result in "
            "network.db. Requires Bearer authentication."
        ),
        tags=["network"],
    )
    async def run_speedtest(request: Request) -> dict[str, Any]:
        moment = float(clock())
        cooldown = float(cfg.speedtest_cooldown_seconds)
        latest = network_store.get_latest_speedtest()
        if latest is not None and cooldown > 0:
            elapsed = moment - float(latest["tested_at_utc"])
            if elapsed < cooldown:
                retry_after = max(1, int(math.ceil(cooldown - elapsed)))
                raise api_error(
                    429,
                    "speedtest_cooldown",
                    f"Speedtest is cooling down; retry after {retry_after} seconds.",
                    extra={"retry_after_seconds": retry_after},
                    headers={"Retry-After": str(retry_after)},
                )
        try:
            result = await _maybe_await(speed_runner())
            if not isinstance(result, dict):
                raise ValueError("Speedtest runner returned invalid result")
            download_mbps = result.get("download_mbps")
            latency_ms = result.get("latency_ms")
            source = result.get("source", "speedtest")
            finished = float(clock())
            stored = network_store.insert_speedtest(
                tested_at_utc=finished,
                download_mbps=None if download_mbps is None else float(download_mbps),
                latency_ms=None if latency_ms is None else float(latency_ms),
                source=None if source is None else str(source),
            )
        except Exception as exc:  # noqa: BLE001
            raise api_error(
                502, "speedtest_failed", f"Speedtest failed: {exc.__class__.__name__}"
            ) from exc
        return _speedtest_response(stored) or {}

    @app.get(
        "/api/wifi/qr",
        response_model=WifiQrResponse,
        operation_id="get_home_wifi_qr",
        summary="Get Home Wi-Fi QR code",
        description=(
            "Returns configured flag, SSID, security type, inline segno SVG QR code for the "
            "WIFI: URI, and a redacted URI that never exposes the plaintext password."
        ),
        tags=["wifi"],
    )
    def get_home_wifi_qr() -> dict[str, Any]:
        ssid_raw = cfg.home_wifi_ssid
        password_raw = cfg.home_wifi_password
        if is_placeholder_wifi_value(ssid_raw) or is_placeholder_wifi_value(password_raw):
            return {
                "configured": False,
                "ssid": None,
                "security": None,
                "svg": None,
                "wifi_uri_redacted": None,
                "message": (
                    "Home Wi-Fi QR is not configured. Set HOME_WIFI_SSID and "
                    "HOME_WIFI_PASSWORD in the net-monitor environment."
                ),
            }
        ssid = ssid_raw.strip()
        security = cfg.home_wifi_security.strip() or "WPA"
        if is_placeholder_wifi_value(security):
            security = "WPA"
        payload = build_wifi_qr_payload(ssid, password_raw, security)
        svg = generate_wifi_qr_svg(payload)
        return {
            "configured": True,
            "ssid": ssid,
            "security": security,
            "svg": svg,
            "wifi_uri_redacted": redact_wifi_uri(ssid, security),
            "message": "Scan the QR code to join the configured home Wi-Fi network.",
        }

    @app.post(
        "/api/wol/main-pc",
        response_model=WakeOnLanResponse,
        operation_id="wake_main_pc",
        summary="Send Wake-on-LAN magic packet to Main PC",
        description=(
            "Builds a standard 102-byte Wake-on-LAN magic packet and sends it via UDP broadcast "
            "to MAIN_PC_WOL_BROADCAST:9. Rejects unset or invalid MAC addresses with HTTP 400. "
            "Requires Bearer authentication."
        ),
        tags=["wol"],
    )
    def wake_main_pc(request: Request) -> dict[str, Any]:
        try:
            packet = build_wol_packet(cfg.main_pc_mac)
            mac = normalize_mac(cfg.main_pc_mac)
        except ValueError as exc:
            raise api_error(
                400, "invalid_mac", f"MAIN_PC_MAC is unset or invalid: {exc}"
            ) from exc
        try:
            send_wol_packet(
                packet,
                cfg.main_pc_wol_broadcast,
                cfg.main_pc_wol_port,
                sender=wol_sender,
            )
        except ValueError as exc:
            raise api_error(400, "invalid_wol_config", str(exc)) from exc
        except Exception as exc:  # noqa: BLE001
            raise api_error(
                502, "wol_send_failed", f"Wake-on-LAN packet send failed: {exc.__class__.__name__}"
            ) from exc
        return {
            "sent": True,
            "mac": mac,
            "broadcast": cfg.main_pc_wol_broadcast,
            "port": cfg.main_pc_wol_port,
            "packet_bytes": len(packet),
            "message": "Wake-on-LAN magic packet sent to Main PC.",
        }

    return app


app = create_app()
