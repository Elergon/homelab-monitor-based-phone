"""Pocket Homelab — service-registry Service (:8002).

Dynamic Service Registry for Big Services and External Services plus Service
Probes. Hermes-ready OpenAPI 3.1 endpoints follow docs/api-contract.md Section 3.2.
"""

from __future__ import annotations

import asyncio
import hmac
import os
import time
from contextlib import asynccontextmanager, suppress
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from fastapi import FastAPI, HTTPException, Query, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from pydantic import ValidationError
from starlette.exceptions import HTTPException as StarletteHTTPException

from models import (
    CLUSTER_NAMES,
    HOST_LABELS,
    HOST_NAMES,
    ClusterSummary,
    DeleteServiceResponse,
    HealthResponse,
    HostPowerState,
    ProbeResult,
    ProbeRunResponse,
    ProbeStatusResponse,
    RegisteredServiceCreate,
    RegisteredServiceResponse,
    RegisteredServiceUpdate,
    ReorderServicesRequest,
    ServiceListResponse,
)
from prober import ServiceProber
from store import (
    DuplicateServiceError,
    InvalidReorderError,
    ReadOnlyProtectedError,
    RegistryStore,
    ServiceNotFoundError,
    build_default_services,
)

SERVICE_NAME = "service-registry"
SERVICE_VERSION = "1.0.0"
PLACEHOLDER_TOKEN = "CHANGE_ME_GENERATE_32_BYTE_RANDOM_TOKEN"
MUTATING_METHODS = {"POST", "PUT", "PATCH", "DELETE"}


def utc_now_iso() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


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
    phoneshare_hub_url: str
    personal_agent_health_url: str
    paperclip_health_url: str
    media_laptop_host: str
    media_laptop_immich_url: str
    media_laptop_samba_port: int
    main_pc_host: str

    @classmethod
    def from_env(cls, env: dict[str, str] | os._Environ[str] | None = None) -> "Settings":
        source = os.environ if env is None else env
        media_host = str(source.get("MEDIA_LAPTOP_HOST", "192.168.1.50")).strip() or "192.168.1.50"
        immich_url = str(
            source.get("MEDIA_LAPTOP_IMMICH_URL", f"http://{media_host}:2283")
        ).strip() or f"http://{media_host}:2283"
        try:
            samba_port = int(source.get("MEDIA_LAPTOP_SAMBA_PORT", "445"))
        except (TypeError, ValueError):
            samba_port = 445
        return cls(
            data_dir=Path(source.get("DATA_DIR", "./data")),
            api_bearer_token=str(source.get("API_BEARER_TOKEN", "")),
            allow_insecure_dev_token=str(source.get("ALLOW_INSECURE_DEV_TOKEN", "")).strip().lower()
            in {"1", "true", "yes", "on"},
            phoneshare_hub_url=str(source.get("PHONESHARE_HUB_URL", "http://127.0.0.1:8080")).strip()
            or "http://127.0.0.1:8080",
            personal_agent_health_url=str(
                source.get("PERSONAL_AGENT_HEALTH_URL", "http://127.0.0.1:8090/health")
            ).strip()
            or "http://127.0.0.1:8090/health",
            paperclip_health_url=str(
                source.get("PAPERCLIP_HEALTH_URL", "http://127.0.0.1:8091/health")
            ).strip()
            or "http://127.0.0.1:8091/health",
            media_laptop_host=media_host,
            media_laptop_immich_url=immich_url,
            media_laptop_samba_port=samba_port,
            main_pc_host=str(source.get("MAIN_PC_HOST", "192.168.1.60")).strip() or "192.168.1.60",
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


def _enrich(entry: dict[str, Any], probe: dict[str, Any] | None) -> dict[str, Any]:
    data = dict(entry)
    result = probe or {
        "online": False,
        "state": "unknown",
        "latency_ms": None,
        "checked_at_utc": None,
        "status_note": "not_probed",
        "intermittent_expected_offline": False,
    }
    data.update(
        {
            "online": bool(result.get("online", False)),
            "state": result.get("state", "unknown"),
            "latency_ms": result.get("latency_ms"),
            "checked_at_utc": result.get("checked_at_utc"),
            "status_note": result.get("status_note", "not_probed"),
            "intermittent_expected_offline": bool(
                result.get("intermittent_expected_offline", False)
            ),
        }
    )
    return data


def _enrich_list(store: RegistryStore, services: list[dict[str, Any]]) -> list[dict[str, Any]]:
    return [_enrich(item, store.get_probe_result(item["id"])) for item in services]


def build_probe_status(store: RegistryStore, now_iso: str | None = None) -> dict[str, Any]:
    enabled = _enrich_list(store, store.list_services(include_disabled=False))
    clusters: dict[str, Any] = {}
    for cluster_name in CLUSTER_NAMES:
        items = [item for item in enabled if item["cluster"] == cluster_name]
        clusters[cluster_name] = {
            "name": cluster_name,
            "total": len(items),
            "online": sum(1 for item in items if item["state"] == "online"),
            "offline": sum(1 for item in items if item["state"] == "offline"),
            "offline_expected": sum(1 for item in items if item["state"] == "offline_expected"),
            "unknown": sum(1 for item in items if item["state"] == "unknown"),
            "services": items,
        }

    hosts: dict[str, Any] = {}
    for host_name in HOST_NAMES:
        items = [item for item in enabled if item["host"] == host_name]
        online_count = sum(1 for item in items if item["state"] == "online")
        probed_any = any(item["state"] != "unknown" for item in items)
        if online_count > 0:
            host_state = "online"
            expected = False
            note = "At least one Service on this Host is online."
        elif host_name in {"intermittent", "worker"}:
            host_state = "offline_expected"
            expected = True
            note = "Host offline is expected outside its active window; not treated as an error."
        elif probed_any:
            host_state = "offline"
            expected = False
            note = "All probed Services on the Primary Host are offline."
        else:
            host_state = "unknown"
            expected = False
            note = "Services have not been probed yet."
        hosts[host_name] = {
            "host": host_name,
            "label": HOST_LABELS[host_name],
            "state": host_state,
            "expected_offline": expected,
            "online_services": online_count,
            "total_services": len(items),
            "service_ids": [item["id"] for item in items],
            "note": note,
        }

    checked_times = [
        item["checked_at_utc"]
        for item in enabled
        if item.get("checked_at_utc")
    ]
    return {
        "generated_at_utc": now_iso or utc_now_iso(),
        "last_probe_at_utc": max(checked_times) if checked_times else None,
        "clusters": clusters,
        "hosts": hosts,
    }


def _env_bool_value(name: str, default: bool) -> bool:
    raw = os.environ.get(name)
    if raw is None or not str(raw).strip():
        return default
    return str(raw).strip().lower() not in {"0", "false", "no", "off"}


def _env_float_value(name: str, default: float) -> float:
    raw = os.environ.get(name)
    if raw is None or not str(raw).strip():
        return default
    try:
        return float(raw)
    except (TypeError, ValueError):
        return default


def create_app(
    settings: Settings | None = None,
    *,
    store: RegistryStore | None = None,
    prober: ServiceProber | None = None,
    enable_background_probes: bool | None = None,
    probe_interval_seconds: float | None = None,
) -> FastAPI:
    cfg = settings or Settings.from_env()
    started_at = time.monotonic()

    if store is None:
        defaults = lambda: build_default_services(  # noqa: E731
            phoneshare_hub_url=cfg.phoneshare_hub_url,
            personal_agent_health_url=cfg.personal_agent_health_url,
            paperclip_health_url=cfg.paperclip_health_url,
            media_laptop_host=cfg.media_laptop_host,
            media_laptop_immich_url=cfg.media_laptop_immich_url,
            media_laptop_samba_port=cfg.media_laptop_samba_port,
            main_pc_host=cfg.main_pc_host,
        )
        store = RegistryStore(cfg.data_dir / "registry.json", defaults_provider=defaults)
    prober = prober or ServiceProber()

    if enable_background_probes is None:
        probes_enabled = _env_bool_value("SERVICE_PROBE_AUTOSTART", True)
    else:
        probes_enabled = bool(enable_background_probes)
    if probe_interval_seconds is None:
        probe_interval = max(5.0, _env_float_value("SERVICE_PROBE_INTERVAL_SECONDS", 60.0))
    else:
        probe_interval = max(0.05, float(probe_interval_seconds))
    initial_delay = max(0.0, _env_float_value("SERVICE_PROBE_INITIAL_DELAY_SECONDS", 1.5))

    async def _probe_loop() -> None:
        try:
            if initial_delay > 0:
                await asyncio.sleep(initial_delay)
            while True:
                try:
                    services = store.list_services(include_disabled=False)
                    results = await prober.probe_many(services)
                    store.set_probe_results(results)
                except asyncio.CancelledError:
                    raise
                except Exception:  # noqa: BLE001 - periodic probes never crash the service
                    pass
                await asyncio.sleep(probe_interval)
        except asyncio.CancelledError:
            return

    @asynccontextmanager
    async def lifespan(_app: FastAPI):
        task: asyncio.Task | None = None
        if probes_enabled:
            task = asyncio.create_task(_probe_loop())
        try:
            yield
        finally:
            if task is not None:
                task.cancel()
                with suppress(asyncio.CancelledError):
                    await task

    app = FastAPI(
        title="Pocket Homelab — service-registry",
        description=(
            "Persistent Service Registry for Big Services and External Services with "
            "grouped Service Cluster summaries, Host power states, and async Service Probes."
        ),
        version=SERVICE_VERSION,
        lifespan=lifespan,
    )
    app.state.settings = cfg
    app.state.store = store
    app.state.prober = prober
    app.state.background_probes_enabled = probes_enabled
    app.state.probe_interval_seconds = probe_interval

    install_common_handlers(app)
    install_security_middleware(app)

    @app.get(
        "/health",
        response_model=HealthResponse,
        operation_id="service_registry_health",
        summary="Check service-registry Service health",
        description="Returns health, version, uptime, and UTC timestamp of the service-registry Service.",
        tags=["health"],
    )
    def service_registry_health() -> dict[str, Any]:
        return {
            "service": SERVICE_NAME,
            "status": "ok",
            "version": SERVICE_VERSION,
            "uptime_seconds": round(time.monotonic() - started_at, 2),
            "timestamp_utc": utc_now_iso(),
            "details": {"registered_services": len(store.list_services(include_disabled=True))},
        }

    @app.get(
        "/api/registry/services",
        response_model=ServiceListResponse,
        operation_id="list_registered_services",
        summary="List registered Services",
        description=(
            "Returns Service Registry entries sorted by position ascending, each enriched with "
            "the latest Service Probe result. Optionally filter by Host, Service Cluster, or "
            "include disabled entries."
        ),
        tags=["registry"],
    )
    def list_registered_services(
        request: Request,
        host: str | None = Query(default=None, pattern="^(primary|intermittent|worker)$"),
        cluster: str | None = Query(default=None, pattern="^(services|apps|info)$"),
        include_disabled: bool = Query(default=False),
    ) -> dict[str, Any]:
        registry: RegistryStore = request.app.state.store
        entries = registry.list_services(
            host=host, cluster=cluster, include_disabled=include_disabled
        )
        enriched = _enrich_list(registry, entries)
        return {"services": enriched, "count": len(enriched)}

    @app.post(
        "/api/registry/services",
        response_model=RegisteredServiceResponse,
        status_code=201,
        operation_id="create_registered_service",
        summary="Create a registered Service entry",
        description=(
            "Creates a new Service, Big Service, or External Service entry and persists it "
            "atomically to registry.json. Requires Bearer authentication."
        ),
        tags=["registry"],
    )
    def create_registered_service(
        payload: RegisteredServiceCreate, request: Request
    ) -> dict[str, Any]:
        registry: RegistryStore = request.app.state.store
        data = payload.model_dump()
        try:
            created = registry.create(data)
        except DuplicateServiceError as exc:
            raise api_error(409, "service_exists", str(exc)) from exc
        except (ValidationError, ValueError) as exc:
            raise api_error(422, "validation_error", str(exc)) from exc
        return _enrich(created, registry.get_probe_result(created["id"]))

    @app.post(
        "/api/registry/services/reorder",
        response_model=ServiceListResponse,
        operation_id="reorder_registered_services",
        summary="Reorder registered Services",
        description=(
            "Updates position values atomically according to ordered_ids and persists the "
            "new display order. Requires Bearer authentication."
        ),
        tags=["registry"],
    )
    def reorder_registered_services(
        payload: ReorderServicesRequest, request: Request
    ) -> dict[str, Any]:
        registry: RegistryStore = request.app.state.store
        try:
            reordered = registry.reorder(payload.ordered_ids)
        except InvalidReorderError as exc:
            raise api_error(400, "invalid_reorder", str(exc)) from exc
        enriched = _enrich_list(registry, reordered)
        return {"services": enriched, "count": len(enriched)}

    @app.patch(
        "/api/registry/services/{service_id}",
        response_model=RegisteredServiceResponse,
        operation_id="update_registered_service",
        summary="Update a registered Service entry",
        description=(
            "Updates a Service Registry entry atomically. Read-only system-protected entries "
            "such as Personal Agent and Paperclip keep read_only=true. Requires Bearer authentication."
        ),
        tags=["registry"],
    )
    def update_registered_service(
        service_id: str, payload: RegisteredServiceUpdate, request: Request
    ) -> dict[str, Any]:
        registry: RegistryStore = request.app.state.store
        changes = payload.model_dump(exclude_unset=True)
        for key, value in changes.items():
            if value is None and key != "open_url":
                raise api_error(422, "validation_error", f"Field '{key}' cannot be null.")
        try:
            updated = registry.update(service_id, changes)
        except ServiceNotFoundError as exc:
            raise api_error(404, "service_not_found", f"Service '{service_id}' not found.") from exc
        except ReadOnlyProtectedError as exc:
            raise api_error(400, "read_only_protected", str(exc)) from exc
        except (ValidationError, ValueError) as exc:
            raise api_error(422, "validation_error", str(exc)) from exc
        return _enrich(updated, registry.get_probe_result(service_id))

    @app.delete(
        "/api/registry/services/{service_id}",
        response_model=DeleteServiceResponse,
        operation_id="delete_registered_service",
        summary="Delete a registered Service entry",
        description=(
            "Removes a Service Registry entry atomically. Read-only system-protected entries "
            "cannot be deleted. Requires Bearer authentication."
        ),
        tags=["registry"],
    )
    def delete_registered_service(service_id: str, request: Request) -> dict[str, Any]:
        registry: RegistryStore = request.app.state.store
        try:
            registry.delete(service_id)
        except ServiceNotFoundError as exc:
            raise api_error(404, "service_not_found", f"Service '{service_id}' not found.") from exc
        except ReadOnlyProtectedError as exc:
            raise api_error(400, "read_only_protected", str(exc)) from exc
        return {"deleted": True, "id": service_id}

    @app.get(
        "/api/probes/status",
        response_model=ProbeStatusResponse,
        operation_id="get_service_probes_status",
        summary="Get grouped Service Probe status and Host power states",
        description=(
            "Returns grouped Service Cluster summaries and per-Host power states. Offline "
            "Intermittent Hosts and Worker Hosts are reported as offline_expected rather than errors."
        ),
        tags=["probes"],
    )
    def get_service_probes_status(request: Request) -> dict[str, Any]:
        registry: RegistryStore = request.app.state.store
        return build_probe_status(registry)

    @app.post(
        "/api/probes/run",
        response_model=ProbeRunResponse,
        operation_id="run_service_probes",
        summary="Run Service Probes across enabled Services",
        description=(
            "Immediately executes Service Probes across all enabled Service Registry entries, "
            "persists the latest probe results, and returns updated status. Requires Bearer authentication."
        ),
        tags=["probes"],
    )
    async def run_service_probes(request: Request) -> dict[str, Any]:
        registry: RegistryStore = request.app.state.store
        prober: ServiceProber = request.app.state.prober
        services = registry.list_services(include_disabled=False)
        results = await prober.probe_many(services)
        registry.set_probe_results(results)
        checked = utc_now_iso()
        enriched = _enrich_list(registry, registry.list_services(include_disabled=False))
        status = build_probe_status(registry, checked)
        return {
            "checked_at_utc": checked,
            "count": len(enriched),
            "results": enriched,
            "status": status,
        }

    return app


app = create_app()
