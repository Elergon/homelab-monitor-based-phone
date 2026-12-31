"""Pocket Homelab — Dashboard Gateway Service (:8000).

Serves the offline React/Vite/Tailwind PWA from `dist/` with SPA history fallback,
provides own Gateway API endpoints (health aggregation, auth status, atomic prefs,
Hermes-ready agent contract), and reverse-proxies backend Services + go2rtc.
Hermes runtime is intentionally NOT installed or started by this service.
"""

from __future__ import annotations

import asyncio
import hmac
import json
import mimetypes
import os
import sys
import threading
import time
from contextlib import asynccontextmanager
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Literal

import httpx
from fastapi import FastAPI, HTTPException, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import FileResponse, JSONResponse, Response, StreamingResponse
from pydantic import BaseModel, ConfigDict, Field
from starlette.exceptions import HTTPException as StarletteHTTPException

SERVICE_DIR = Path(__file__).resolve().parent
SERVICES_ROOT = SERVICE_DIR.parent
HOME_HERMES_DIR = SERVICES_ROOT / "home-hermes"
if str(HOME_HERMES_DIR) not in sys.path:
    sys.path.insert(0, str(HOME_HERMES_DIR))

from openapi_aggregator import aggregate_openapi, load_allowlist  # noqa: E402

SERVICE_NAME = "dashboard"
SERVICE_VERSION = "1.0.0"
PLACEHOLDER_TOKEN = "CHANGE_ME_GENERATE_32_BYTE_RANDOM_TOKEN"
MUTATING_METHODS = {"POST", "PUT", "PATCH", "DELETE"}
READ_ONLY_SIGNALLING_PATHS = {"/go2rtc/api/webrtc"}
PROXY_METHODS = ["GET", "POST", "PUT", "PATCH", "DELETE", "HEAD", "OPTIONS"]
DEFAULT_DIST_DIR = SERVICE_DIR / "dist"
DEFAULT_ALLOWLIST_PATH = HOME_HERMES_DIR / "tool-allowlist.json"
SPA_ROUTES = {"", "cctv", "clock", "services", "settings", "guide"}
HOP_BY_HOP_HEADERS = {
    "connection",
    "keep-alive",
    "proxy-authenticate",
    "proxy-authorization",
    "te",
    "trailers",
    "transfer-encoding",
    "upgrade",
    "host",
    "content-length",
}

DEFAULT_PREFS: dict[str, Any] = {
    "oled_pixel_shift": True,
    "auto_dim_enabled": False,
    "auto_dim_level": 0.72,
    "sleep_layout_compact": True,
    "theme": "burrow",
}


def utc_iso(epoch: float | None = None) -> str:
    return datetime.fromtimestamp(time.time() if epoch is None else epoch, tz=timezone.utc).strftime(
        "%Y-%m-%dT%H:%M:%SZ"
    )


# ---------------------------------------------------------------------------
# Atomic persistence helpers
# ---------------------------------------------------------------------------

_ATOMIC_LOCK = threading.RLock()


def atomic_write_json(path: str | os.PathLike[str], payload: Any) -> None:
    target = Path(path)
    target.parent.mkdir(parents=True, exist_ok=True)
    data = json.dumps(payload, indent=2, sort_keys=True, ensure_ascii=False)
    with _ATOMIC_LOCK:
        tmp = target.with_name(f"{target.name}.tmp.{os.getpid()}.{threading.get_ident()}")
        try:
            with open(tmp, "w", encoding="utf-8") as handle:
                handle.write(data)
                handle.flush()
                os.fsync(handle.fileno())
            for attempt in range(5):
                try:
                    os.replace(tmp, target)
                    break
                except PermissionError:
                    if attempt == 4:
                        raise
                    time.sleep(0.02 * (attempt + 1))
            try:
                dir_fd = os.open(str(target.parent), os.O_RDONLY)
                try:
                    os.fsync(dir_fd)
                finally:
                    os.close(dir_fd)
            except OSError:
                pass
        finally:
            if tmp.exists():
                try:
                    tmp.unlink()
                except OSError:
                    pass


def read_json(path: str | os.PathLike[str], default: Any = None) -> Any:
    with _ATOMIC_LOCK:
        try:
            with open(path, "r", encoding="utf-8") as handle:
                return json.load(handle)
        except (FileNotFoundError, OSError, ValueError, json.JSONDecodeError):
            return default


# ---------------------------------------------------------------------------
# Settings
# ---------------------------------------------------------------------------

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


@dataclass
class Settings:
    data_dir: Path
    api_bearer_token: str
    allow_insecure_dev_token: bool = False
    sys_monitor_url: str = "http://127.0.0.1:8001"
    service_registry_url: str = "http://127.0.0.1:8002"
    clock_service_url: str = "http://127.0.0.1:8003"
    net_monitor_url: str = "http://127.0.0.1:8004"
    cctv_bridge_url: str = "http://127.0.0.1:8005"
    backup_sync_url: str = "http://127.0.0.1:8006"
    go2rtc_base_url: str = "http://127.0.0.1:1984"
    probe_timeout_seconds: float = 2.5
    dist_dir: Path = field(default_factory=lambda: DEFAULT_DIST_DIR)
    allowlist_path: Path = field(default_factory=lambda: DEFAULT_ALLOWLIST_PATH)

    @property
    def prefs_path(self) -> Path:
        return self.data_dir / "dashboard_prefs.json"

    @classmethod
    def from_env(cls, env=None) -> "Settings":
        source = os.environ if env is None else env
        dist_raw = str(source.get("DASHBOARD_DIST_DIR", "")).strip()
        allowlist_raw = str(source.get("HOME_HERMES_ALLOWLIST_PATH", "")).strip()
        return cls(
            data_dir=Path(source.get("DATA_DIR", "./data")),
            api_bearer_token=str(source.get("API_BEARER_TOKEN", "")),
            allow_insecure_dev_token=_env_bool(source, "ALLOW_INSECURE_DEV_TOKEN", False),
            sys_monitor_url=str(source.get("SYS_MONITOR_URL", "http://127.0.0.1:8001")).strip()
            or "http://127.0.0.1:8001",
            service_registry_url=str(
                source.get("SERVICE_REGISTRY_URL", "http://127.0.0.1:8002")
            ).strip()
            or "http://127.0.0.1:8002",
            clock_service_url=str(source.get("CLOCK_SERVICE_URL", "http://127.0.0.1:8003")).strip()
            or "http://127.0.0.1:8003",
            net_monitor_url=str(source.get("NET_MONITOR_URL", "http://127.0.0.1:8004")).strip()
            or "http://127.0.0.1:8004",
            cctv_bridge_url=str(source.get("CCTV_BRIDGE_URL", "http://127.0.0.1:8005")).strip()
            or "http://127.0.0.1:8005",
            backup_sync_url=str(source.get("BACKUP_SYNC_URL", "http://127.0.0.1:8006")).strip()
            or "http://127.0.0.1:8006",
            go2rtc_base_url=str(source.get("GO2RTC_BASE_URL", "http://127.0.0.1:1984")).strip()
            or "http://127.0.0.1:1984",
            probe_timeout_seconds=_env_float(source, "DASHBOARD_PROBE_TIMEOUT_SECONDS", 2.5),
            dist_dir=Path(dist_raw) if dist_raw else DEFAULT_DIST_DIR,
            allowlist_path=Path(allowlist_raw) if allowlist_raw else DEFAULT_ALLOWLIST_PATH,
        )


# ---------------------------------------------------------------------------
# Pydantic models
# ---------------------------------------------------------------------------

class HealthResponse(BaseModel):
    service: str
    status: str
    version: str
    uptime_seconds: float
    timestamp_utc: str
    details: dict[str, Any] = Field(default_factory=dict)


class ServiceHealthItem(BaseModel):
    name: str
    url: str
    online: bool
    status: str
    latency_ms: float | None = None
    http_status: int | None = None
    detail: str | None = None


class AggregatedHealthResponse(BaseModel):
    timestamp_utc: str
    overall: Literal["ok", "degraded", "offline"]
    online_count: int
    total_count: int
    services: list[ServiceHealthItem]


class AuthStatusResponse(BaseModel):
    auth_configured: bool
    authenticated: bool


class DashboardPrefs(BaseModel):
    model_config = ConfigDict(extra="forbid")
    oled_pixel_shift: bool = True
    auto_dim_enabled: bool = False
    auto_dim_level: float = Field(default=0.72, ge=0.1, le=1.0)
    sleep_layout_compact: bool = True
    theme: Literal[
        "burrow", "oled-void", "burrow-parchment", "skylight-dusk", "obsidian", "black"
    ] = "burrow"


class DashboardPrefsUpdate(BaseModel):
    model_config = ConfigDict(extra="forbid")
    oled_pixel_shift: bool | None = None
    auto_dim_enabled: bool | None = None
    auto_dim_level: float | None = Field(default=None, ge=0.1, le=1.0)
    sleep_layout_compact: bool | None = None
    theme: Literal[
        "burrow", "oled-void", "burrow-parchment", "skylight-dusk", "obsidian", "black"
    ] | None = None


class ToolAuthPolicy(BaseModel):
    read_methods: list[str]
    write_methods: list[str]
    header: str
    scheme: str


class ToolDefinition(BaseModel):
    operation_id: str
    method: str
    path: str
    service: str
    access: Literal["read", "write"]
    description: str


class ToolAllowlistResponse(BaseModel):
    schema_version: str
    gateway_base_url_template: str
    auth: ToolAuthPolicy
    forbidden_capabilities: list[str]
    tools: list[ToolDefinition]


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
                502: "service_unavailable",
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


def _bearer_token_from_header(header_value: str) -> str:
    parts = (header_value or "").split(None, 1)
    if len(parts) == 2 and parts[0].lower() == "bearer":
        return parts[1].strip()
    return ""


def install_security_middleware(app: FastAPI) -> None:
    @app.middleware("http")
    async def security_middleware(request: Request, call_next):
        settings: Settings = request.app.state.settings
        is_readonly_webrtc_signal = (
            request.method.upper() == "POST"
            and request.url.path in READ_ONLY_SIGNALLING_PATHS
        )
        if request.method.upper() in MUTATING_METHODS and not is_readonly_webrtc_signal:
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
                provided = _bearer_token_from_header(request.headers.get("authorization", ""))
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
# App factory
# ---------------------------------------------------------------------------

def create_app(
    settings: Settings | None = None,
    *,
    upstream_transport: httpx.AsyncBaseTransport | None = None,
    now_fn=None,
) -> FastAPI:
    cfg = settings or Settings.from_env()
    started_at = time.monotonic()
    clock = now_fn or time.time

    pooled_proxy_client: httpx.AsyncClient | None = None

    @asynccontextmanager
    async def lifespan(_app: FastAPI):
        nonlocal pooled_proxy_client
        if upstream_transport is None:
            pooled_proxy_client = httpx.AsyncClient(
                timeout=httpx.Timeout(connect=3.0, read=30.0, write=10.0, pool=5.0),
                limits=httpx.Limits(max_connections=64, max_keepalive_connections=24),
                follow_redirects=False,
            )
        try:
            yield
        finally:
            if pooled_proxy_client is not None:
                await pooled_proxy_client.aclose()
                pooled_proxy_client = None

    app = FastAPI(
        title="Pocket Homelab — Dashboard Gateway",
        description=(
            "Offline PWA static host, Dashboard Gateway API (health aggregation, Bearer auth "
            "status, atomic preferences, Hermes-ready tool allowlist/OpenAPI), and reverse proxy "
            "to the six backend Services and go2rtc."
        ),
        version=SERVICE_VERSION,
        lifespan=lifespan,
    )
    app.state.settings = cfg
    app.state.upstream_transport = upstream_transport
    app.state.now_fn = clock

    install_common_handlers(app)
    install_security_middleware(app)

    def _client(timeout: float | httpx.Timeout = 2.5) -> httpx.AsyncClient:
        return httpx.AsyncClient(
            transport=upstream_transport,
            timeout=timeout,
            follow_redirects=False,
        )

    def _service_urls() -> list[tuple[str, str]]:
        return [
            ("sys-monitor", cfg.sys_monitor_url),
            ("service-registry", cfg.service_registry_url),
            ("clock-service", cfg.clock_service_url),
            ("net-monitor", cfg.net_monitor_url),
            ("cctv-bridge", cfg.cctv_bridge_url),
            ("backup-sync", cfg.backup_sync_url),
        ]

    def _load_prefs() -> DashboardPrefs:
        raw = read_json(cfg.prefs_path, None)
        merged = dict(DEFAULT_PREFS)
        if isinstance(raw, dict):
            for key in DEFAULT_PREFS:
                if key in raw:
                    merged[key] = raw[key]
        try:
            return DashboardPrefs.model_validate(merged)
        except Exception:  # noqa: BLE001
            return DashboardPrefs(**DEFAULT_PREFS)

    @app.get(
        "/health",
        response_model=HealthResponse,
        operation_id="dashboard_health",
        summary="Check Dashboard Gateway health",
        description="Returns the health, version, uptime, and UTC timestamp of the Dashboard Gateway.",
        tags=["health"],
    )
    def dashboard_health() -> dict[str, Any]:
        return {
            "service": SERVICE_NAME,
            "status": "ok",
            "version": SERVICE_VERSION,
            "uptime_seconds": round(time.monotonic() - started_at, 2),
            "timestamp_utc": utc_iso(clock()),
            "details": {"hermes_runtime_started": False},
        }

    async def _probe_one(client: httpx.AsyncClient, name: str, base_url: str) -> dict[str, Any]:
        started = time.perf_counter()
        try:
            response = await client.get(f"{base_url.rstrip('/')}/health")
            latency_ms = round((time.perf_counter() - started) * 1000.0, 2)
            online = response.status_code == 200
            return {
                "name": name,
                "url": base_url,
                "online": online,
                "status": "online" if online else "offline",
                "latency_ms": latency_ms,
                "http_status": response.status_code,
                "detail": None if online else f"http_{response.status_code}",
            }
        except httpx.TimeoutException:
            return {
                "name": name,
                "url": base_url,
                "online": False,
                "status": "offline",
                "latency_ms": None,
                "http_status": None,
                "detail": "timeout",
            }
        except Exception:  # noqa: BLE001
            return {
                "name": name,
                "url": base_url,
                "online": False,
                "status": "offline",
                "latency_ms": None,
                "http_status": None,
                "detail": "unreachable",
            }

    @app.get(
        "/api/health",
        response_model=AggregatedHealthResponse,
        operation_id="get_aggregated_health",
        summary="Get aggregated backend Service health",
        description=(
            "Concurrently probes all six backend Services via httpx.AsyncClient with a short "
            "timeout and returns per-Service online/offline status, latency ms, and an overall summary."
        ),
        tags=["health"],
    )
    async def get_aggregated_health() -> dict[str, Any]:
        services = _service_urls()
        async with _client(httpx.Timeout(cfg.probe_timeout_seconds)) as client:
            results = await asyncio.gather(
                *(_probe_one(client, name, url) for name, url in services)
            )
        online_count = sum(1 for item in results if item["online"])
        total = len(results)
        if online_count == total:
            overall = "ok"
        elif online_count == 0:
            overall = "offline"
        else:
            overall = "degraded"
        return {
            "timestamp_utc": utc_iso(clock()),
            "overall": overall,
            "online_count": online_count,
            "total_count": total,
            "services": results,
        }

    @app.get(
        "/api/auth/status",
        response_model=AuthStatusResponse,
        operation_id="get_auth_status",
        summary="Get Bearer auth configuration status",
        description=(
            "Reports whether API_BEARER_TOKEN is configured and whether the caller's Authorization "
            "Bearer header matches using constant-time comparison. Never returns the token."
        ),
        tags=["auth"],
    )
    def get_auth_status(request: Request) -> dict[str, Any]:
        expected = (cfg.api_bearer_token or "").strip()
        configured = bool(expected) and expected != PLACEHOLDER_TOKEN
        authenticated = False
        if configured:
            provided = _bearer_token_from_header(request.headers.get("authorization", ""))
            authenticated = bool(provided) and hmac.compare_digest(
                provided.encode("utf-8"), expected.encode("utf-8")
            )
        return {"auth_configured": configured, "authenticated": authenticated}

    @app.get(
        "/api/prefs",
        response_model=DashboardPrefs,
        operation_id="get_dashboard_prefs",
        summary="Get Dashboard UI preferences",
        description=(
            "Returns persisted Dashboard preferences (oled_pixel_shift, auto_dim_enabled, "
            "auto_dim_level, sleep_layout_compact, theme) from dashboard_prefs.json."
        ),
        tags=["prefs"],
    )
    def get_dashboard_prefs(request: Request) -> dict[str, Any]:
        return _load_prefs().model_dump()

    @app.put(
        "/api/prefs",
        response_model=DashboardPrefs,
        operation_id="update_dashboard_prefs",
        summary="Update Dashboard UI preferences",
        description=(
            "Atomically updates Dashboard UI preferences via temp file + fsync + os.replace in "
            "$DATA_DIR/dashboard_prefs.json. Requires Bearer authentication."
        ),
        tags=["prefs"],
    )
    def update_dashboard_prefs(payload: DashboardPrefsUpdate, request: Request) -> dict[str, Any]:
        current = _load_prefs()
        changes = payload.model_dump(exclude_unset=True)
        for key, value in changes.items():
            if value is None:
                raise api_error(422, "validation_error", f"Field '{key}' cannot be null.")
        merged = current.model_dump()
        merged.update(changes)
        updated = DashboardPrefs.model_validate(merged)
        atomic_write_json(cfg.prefs_path, updated.model_dump())
        return updated.model_dump()

    @app.get(
        "/api/agent/tools",
        response_model=ToolAllowlistResponse,
        operation_id="list_hermes_tools",
        summary="List Hermes-ready Home Agent tool allowlist",
        description=(
            "Returns the strict Hermes-ready tool allowlist catalog from "
            "services/home-hermes/tool-allowlist.json with read/write scopes and forbidden capabilities."
        ),
        tags=["agent"],
    )
    def list_hermes_tools() -> dict[str, Any]:
        try:
            allowlist = load_allowlist(cfg.allowlist_path)
        except Exception as exc:  # noqa: BLE001
            raise api_error(503, "allowlist_unavailable", "Home Agent tool allowlist unavailable.") from exc
        return ToolAllowlistResponse.model_validate(allowlist).model_dump()

    async def _fetch_service_spec(client: httpx.AsyncClient, base_url: str) -> dict[str, Any] | None:
        try:
            response = await client.get(f"{base_url.rstrip('/')}/openapi.json")
            if response.status_code == 200:
                payload = response.json()
                if isinstance(payload, dict):
                    return payload
        except Exception:  # noqa: BLE001 - offline Services fall back cleanly
            return None
        return None

    @app.get(
        "/api/agent/openapi.json",
        response_model=dict[str, Any],
        operation_id="get_hermes_openapi",
        summary="Get unified Hermes-ready OpenAPI 3.1.0 contract",
        description=(
            "Aggregates OpenAPI 3.1.0 schemas from backend Services (with clean offline fallback) "
            "filtered strictly through tool-allowlist.json, injecting BearerAuth on write operations."
        ),
        tags=["agent"],
    )
    async def get_hermes_openapi(request: Request) -> dict[str, Any]:
        try:
            allowlist = load_allowlist(cfg.allowlist_path)
        except Exception as exc:  # noqa: BLE001
            raise api_error(503, "allowlist_unavailable", "Home Agent tool allowlist unavailable.") from exc
        specs: dict[str, dict[str, Any]] = {"dashboard": app.openapi()}
        services = _service_urls()
        try:
            async with _client(httpx.Timeout(cfg.probe_timeout_seconds)) as client:
                fetched = await asyncio.gather(
                    *(_fetch_service_spec(client, url) for _name, url in services)
                )
            for (name, _url), spec in zip(services, fetched):
                if spec is not None:
                    specs[name] = spec
        except Exception:  # noqa: BLE001
            pass
        return aggregate_openapi(allowlist=allowlist, specs_by_service=specs)

    # ------------------------------------------------------------------
    # Reverse Proxy routes
    # ------------------------------------------------------------------
    async def _proxy_request(request: Request, base_url: str, upstream_path: str) -> Response:
        query = request.url.query
        url = f"{base_url.rstrip('/')}{upstream_path}"
        if query:
            url = f"{url}?{query}"
        forwarded_headers: dict[str, str] = {}
        for key, value in request.headers.items():
            lower = key.lower()
            if lower in HOP_BY_HOP_HEADERS:
                continue
            forwarded_headers[key] = value
        body = await request.body()
        if upstream_path.startswith("/api/stream.") or upstream_path == "/api/frame.jpeg":
            timeout = httpx.Timeout(connect=3.0, read=None, write=10.0, pool=5.0)
            client = _client(timeout)
            owns_client = True
        elif pooled_proxy_client is not None:
            timeout = httpx.Timeout(connect=3.0, read=30.0, write=10.0, pool=5.0)
            client = pooled_proxy_client
            owns_client = False
        else:
            timeout = httpx.Timeout(connect=3.0, read=30.0, write=10.0, pool=5.0)
            client = _client(timeout)
            owns_client = True
        try:
            upstream_request = client.build_request(
                request.method.upper(),
                url,
                headers=forwarded_headers,
                content=body if body else None,
            )
            upstream_response = await client.send(upstream_request, stream=True)
        except Exception:  # noqa: BLE001
            if owns_client:
                await client.aclose()
            return JSONResponse(
                status_code=502,
                content={
                    "error": {
                        "code": "service_unavailable",
                        "message": "Backend Service is unavailable.",
                    }
                },
            )

        response_headers: dict[str, str] = {}
        for key, value in upstream_response.headers.items():
            lower = key.lower()
            if lower in HOP_BY_HOP_HEADERS:
                continue
            response_headers[key] = value
        if "content-length" in upstream_response.headers:
            response_headers["content-length"] = upstream_response.headers["content-length"]

        if getattr(upstream_response, "is_stream_consumed", False):
            content = upstream_response.content
            try:
                await upstream_response.aclose()
            finally:
                if owns_client:
                    await client.aclose()
            return Response(
                content=content,
                status_code=upstream_response.status_code,
                headers=response_headers,
            )

        async def _stream_body():
            try:
                async for chunk in upstream_response.aiter_raw():
                    yield chunk
            finally:
                try:
                    await upstream_response.aclose()
                finally:
                    if owns_client:
                        await client.aclose()

        return StreamingResponse(
            _stream_body(),
            status_code=upstream_response.status_code,
            headers=response_headers,
        )

    def register_proxy_exact(path: str, base_url: str, upstream_path: str) -> None:
        @app.api_route(path, methods=PROXY_METHODS, include_in_schema=False)
        async def _handler(request: Request) -> Response:  # noqa: ANN202
            return await _proxy_request(request, base_url, upstream_path)

    def register_proxy_path(path: str, base_url: str, upstream_prefix: str) -> None:
        @app.api_route(path, methods=PROXY_METHODS, include_in_schema=False)
        async def _handler(request: Request, path: str = "") -> Response:  # noqa: ANN202
            suffix = f"/{path}" if path else ""
            return await _proxy_request(request, base_url, f"{upstream_prefix}{suffix}")

    register_proxy_path("/api/system/{path:path}", cfg.sys_monitor_url, "/api/system")
    register_proxy_path("/api/display/{path:path}", cfg.sys_monitor_url, "/api/display")
    register_proxy_path("/api/registry/{path:path}", cfg.service_registry_url, "/api/registry")
    register_proxy_path("/api/probes/{path:path}", cfg.service_registry_url, "/api/probes")

    register_proxy_exact("/api/alarms", cfg.clock_service_url, "/api/alarms")
    register_proxy_path("/api/alarms/{path:path}", cfg.clock_service_url, "/api/alarms")
    register_proxy_exact("/api/timers", cfg.clock_service_url, "/api/timers")
    register_proxy_path("/api/timers/{path:path}", cfg.clock_service_url, "/api/timers")
    register_proxy_path("/api/clock/{path:path}", cfg.clock_service_url, "/api/clock")

    register_proxy_path("/api/network/{path:path}", cfg.net_monitor_url, "/api/network")
    register_proxy_path("/api/wifi/{path:path}", cfg.net_monitor_url, "/api/wifi")
    register_proxy_path("/api/wol/{path:path}", cfg.net_monitor_url, "/api/wol")

    register_proxy_exact("/api/cameras", cfg.cctv_bridge_url, "/api/cameras")
    register_proxy_path("/api/cameras/{path:path}", cfg.cctv_bridge_url, "/api/cameras")

    register_proxy_path("/api/backups/{path:path}", cfg.backup_sync_url, "/api/backups")
    register_proxy_path("/go2rtc/{path:path}", cfg.go2rtc_base_url, "")

    # ------------------------------------------------------------------
    # Static PWA + SPA history fallback
    # ------------------------------------------------------------------
    def _serve_spa(full_path: str) -> Response:
        normalized = (full_path or "").strip("/")
        first_segment = normalized.split("/", 1)[0]
        if first_segment in {"api", "go2rtc"} or normalized in {
            "health",
            "openapi.json",
            "docs",
            "redoc",
        }:
            raise api_error(404, "not_found", f"Route '/{normalized}' not found.")
        base = cfg.dist_dir.resolve()
        if not base.exists() or not base.is_dir():
            raise api_error(503, "dashboard_bundle_missing", "Dashboard PWA bundle is not built.")
        if normalized:
            candidate = (base / normalized).resolve()
            try:
                within = os.path.commonpath([str(candidate), str(base)]) == str(base)
            except ValueError:
                within = False
            if not within:
                raise api_error(404, "not_found", "Static asset not found.")
            if candidate.is_file():
                media_type, _ = mimetypes.guess_type(str(candidate))
                if candidate.name.endswith(".webmanifest"):
                    media_type = "application/manifest+json"
                elif candidate.suffix == ".js":
                    media_type = "text/javascript"
                elif candidate.suffix == ".svg":
                    media_type = "image/svg+xml"
                response = FileResponse(candidate, media_type=media_type)
                if candidate.name == "sw.js":
                    response.headers["Cache-Control"] = "no-cache"
                    response.headers["Service-Worker-Allowed"] = "/"
                elif candidate.suffix in {".js", ".css"} and "assets" in candidate.parts:
                    response.headers["Cache-Control"] = "public, max-age=31536000, immutable"
                return response
            if normalized not in SPA_ROUTES and "." in Path(normalized).name:
                raise api_error(404, "not_found", "Static asset not found.")
        index_path = base / "index.html"
        if not index_path.is_file():
            raise api_error(503, "dashboard_bundle_missing", "Dashboard PWA bundle is not built.")
        response = FileResponse(index_path, media_type="text/html")
        response.headers["Cache-Control"] = "no-cache"
        return response

    @app.get("/", include_in_schema=False)
    def dashboard_root(request: Request) -> Response:
        return _serve_spa("")

    @app.get("/{full_path:path}", include_in_schema=False)
    def dashboard_spa_fallback(full_path: str, request: Request) -> Response:
        return _serve_spa(full_path)

    return app


app = create_app()
