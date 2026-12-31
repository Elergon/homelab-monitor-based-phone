"""Thorough tests for the isolated service-registry Service."""

from __future__ import annotations

import asyncio
import json
import os
import sys
import tempfile
import time
from pathlib import Path
from types import SimpleNamespace

import httpx
import pytest
from fastapi.testclient import TestClient

_BOOT_DIR = tempfile.mkdtemp(prefix="service-registry-test-")
os.environ.setdefault("DATA_DIR", str(Path(_BOOT_DIR) / "data"))
os.environ.setdefault("API_BEARER_TOKEN", "test-secret-token-12345")
os.environ["SERVICE_PROBE_AUTOSTART"] = "false"

SERVICE_DIR = Path(__file__).resolve().parents[1]
if str(SERVICE_DIR) not in sys.path:
    sys.path.insert(0, str(SERVICE_DIR))
for _local_module in ("app", "models", "store", "prober"):
    sys.modules.pop(_local_module, None)

import app as app_module  # noqa: E402
from models import ProbeResult  # noqa: E402
from prober import ServiceProber, build_ping_command, parse_tcp_target  # noqa: E402
from store import (  # noqa: E402
    DuplicateServiceError,
    RegistryStore,
    build_default_services,
)

TOKEN = "test-secret-token-12345"
AUTH = {"Authorization": f"Bearer {TOKEN}"}


def make_settings(tmp_path: Path, **overrides) -> app_module.Settings:
    values = dict(
        data_dir=tmp_path / "data",
        api_bearer_token=TOKEN,
        allow_insecure_dev_token=False,
        phoneshare_hub_url="http://192.0.2.10:8080",
        personal_agent_health_url="http://192.0.2.11:8090/health",
        paperclip_health_url="http://192.0.2.12:8091/health",
        media_laptop_host="192.0.2.20",
        media_laptop_immich_url="http://192.0.2.20:2283",
        media_laptop_samba_port=445,
        main_pc_host="192.0.2.30",
    )
    values.update(overrides)
    return app_module.Settings(**values)


def make_client(tmp_path, *, settings=None, store=None, prober=None):
    cfg = settings or make_settings(tmp_path)
    app = app_module.create_app(cfg, store=store, prober=prober)
    return TestClient(app), app


def service_by_id(items, service_id):
    return next(item for item in items if item["id"] == service_id)


class FakeProber:
    def __init__(self, results: dict[str, dict]):
        self.results = results

    async def probe_many(self, services, now=None):
        return {
            service["id"]: ProbeResult.model_validate(self.results[service["id"]])
            for service in services
            if service["id"] in self.results
        }


# ---------------------------------------------------------------------------
# Health, OpenAPI, security headers & auth
# ---------------------------------------------------------------------------

def test_health_openapi_operation_ids_and_security_headers(tmp_path):
    client, _app = make_client(tmp_path)
    health = client.get("/health")
    assert health.status_code == 200
    body = health.json()
    assert body["service"] == "service-registry"
    assert body["status"] == "ok"
    assert body["version"] == "1.0.0"
    assert body["timestamp_utc"].endswith("Z")
    assert health.headers["x-content-type-options"] == "nosniff"
    assert health.headers["cache-control"] == "no-store"

    listing = client.get("/api/registry/services")
    assert listing.status_code == 200
    assert listing.headers["x-content-type-options"] == "nosniff"
    assert listing.headers["cache-control"] == "no-store"

    openapi = client.get("/openapi.json").json()
    assert openapi["openapi"] == "3.1.0"
    expected = [
        ("/health", "get", "service_registry_health"),
        ("/api/registry/services", "get", "list_registered_services"),
        ("/api/registry/services", "post", "create_registered_service"),
        ("/api/registry/services/{service_id}", "patch", "update_registered_service"),
        ("/api/registry/services/{service_id}", "delete", "delete_registered_service"),
        ("/api/registry/services/reorder", "post", "reorder_registered_services"),
        ("/api/probes/status", "get", "get_service_probes_status"),
        ("/api/probes/run", "post", "run_service_probes"),
    ]
    for path, method, operation_id in expected:
        operation = openapi["paths"][path][method]
        assert operation["operationId"] == operation_id
        assert operation["summary"]
        assert operation["description"]
        assert operation["tags"]

    unknown = client.get("/api/unknown")
    assert unknown.status_code == 404
    assert unknown.json()["error"]["code"] == "not_found"


def test_bearer_auth_401_503_and_dev_override(tmp_path):
    client, _app = make_client(tmp_path)
    no_auth = client.post(
        "/api/registry/services",
        json={
            "name": "Test App",
            "host": "primary",
            "cluster": "apps",
            "probe_type": "http",
            "probe_target": "http://192.0.2.99:9000",
            "display_mode": "status_only",
            "kind": "external_service",
        },
    )
    assert no_auth.status_code == 401
    assert no_auth.json()["error"]["code"] == "unauthorized"
    assert no_auth.headers["x-content-type-options"] == "nosniff"
    assert no_auth.headers["cache-control"] == "no-store"

    wrong = client.post("/api/probes/run", headers={"Authorization": "Bearer nope"})
    assert wrong.status_code == 401
    assert client.get("/api/registry/services").status_code == 200

    for bad_token in ("", "CHANGE_ME_GENERATE_32_BYTE_RANDOM_TOKEN"):
        settings = make_settings(tmp_path, api_bearer_token=bad_token)
        c, _ = make_client(tmp_path, settings=settings)
        resp = c.post("/api/probes/run")
        assert resp.status_code == 503
        assert resp.json()["error"]["code"] == "auth_not_configured"

    insecure = make_settings(
        tmp_path,
        api_bearer_token="CHANGE_ME_GENERATE_32_BYTE_RANDOM_TOKEN",
        allow_insecure_dev_token=True,
    )
    c2, _ = make_client(tmp_path, settings=insecure, prober=FakeProber({}))
    assert c2.post("/api/probes/run").status_code == 200


# ---------------------------------------------------------------------------
# Default seed
# ---------------------------------------------------------------------------

def test_default_seed_catalog(tmp_path):
    client, _app = make_client(tmp_path)
    data = client.get("/api/registry/services").json()
    services = data["services"]
    assert data["count"] == len(services) == 12
    # Sorted by position ascending.
    positions = [item["position"] for item in services]
    assert positions == sorted(positions)

    expected_primary_local = {
        "dashboard",
        "cctv-bridge",
        "clock-service",
        "net-monitor",
        "sys-monitor",
        "backup-sync",
    }
    for service_id in expected_primary_local:
        entry = service_by_id(services, service_id)
        assert entry["host"] == "primary"
        assert entry["cluster"] == "services"
        assert entry["kind"] == "service"
        assert entry["probe_type"] == "http"
        assert entry["display_mode"] == "status_only"
        assert entry["read_only"] is False
        assert entry["enabled"] is True

    hub = service_by_id(services, "phoneshare-hub")
    assert hub["name"] == "PhoneShare Hub"
    assert hub["host"] == "primary"
    assert hub["cluster"] == "apps"
    assert hub["kind"] == "external_service"
    assert hub["probe_type"] == "http"
    assert hub["probe_target"] == "http://192.0.2.10:8080"
    assert hub["open_url"] == "http://192.0.2.10:8080"
    assert hub["display_mode"] == "link_and_qr"

    for service_id, name in (("personal-agent", "Personal Agent"), ("paperclip", "Paperclip")):
        entry = service_by_id(services, service_id)
        assert entry["name"] == name
        assert entry["host"] == "primary"
        assert entry["cluster"] == "info"
        assert entry["kind"] == "external_service"
        assert entry["probe_type"] == "http"
        assert entry["display_mode"] == "status_only"
        assert entry["read_only"] is True
    assert service_by_id(services, "personal-agent")["probe_target"] == "http://192.0.2.11:8090/health"
    assert service_by_id(services, "paperclip")["probe_target"] == "http://192.0.2.12:8091/health"

    immich = service_by_id(services, "media-laptop-immich")
    assert immich["name"] == "Immich"
    assert immich["host"] == "intermittent"
    assert immich["cluster"] == "apps"
    assert immich["kind"] == "big_service"
    assert immich["display_mode"] == "tap_to_open"
    assert immich["probe_target"] == "http://192.0.2.20:2283"

    samba = service_by_id(services, "media-laptop-samba")
    assert samba["name"] == "Samba Media Share"
    assert samba["host"] == "intermittent"
    assert samba["cluster"] == "services"
    assert samba["kind"] == "big_service"
    assert samba["probe_type"] == "tcp"
    assert samba["probe_target"] == "192.0.2.20:445"
    assert samba["display_mode"] == "status_only"

    main_pc = service_by_id(services, "main-pc-host")
    assert main_pc["name"] == "Main PC"
    assert main_pc["host"] == "worker"
    assert main_pc["cluster"] == "info"
    assert main_pc["kind"] == "big_service"
    assert main_pc["probe_type"] == "icmp"
    assert main_pc["probe_target"] == "192.0.2.30"
    assert main_pc["display_mode"] == "status_only"

    # Every entry is enriched with a default unknown probe result before probing.
    assert all(item["state"] == "unknown" for item in services)
    assert all(item["online"] is False for item in services)
    assert all(item["intermittent_expected_offline"] is False for item in services)

    # Defaults are persisted atomically to registry.json on first boot.
    registry_file = tmp_path / "data" / "registry.json"
    assert registry_file.exists()
    persisted = json.loads(registry_file.read_text(encoding="utf-8"))
    assert len(persisted["services"]) == 12
    assert not list(registry_file.parent.glob("registry.json.tmp.*"))


def test_default_seed_uses_environment_urls(tmp_path):
    defaults = build_default_services(
        phoneshare_hub_url="http://192.0.2.77:8080",
        media_laptop_host="192.0.2.78",
        media_laptop_immich_url=None,
        media_laptop_samba_port=1445,
        main_pc_host="192.0.2.79",
        personal_agent_health_url="http://192.0.2.80:8090/health",
        paperclip_health_url="http://192.0.2.81:8091/health",
    )
    by_id = {item["id"]: item for item in defaults}
    assert by_id["phoneshare-hub"]["probe_target"] == "http://192.0.2.77:8080"
    assert by_id["media-laptop-immich"]["probe_target"] == "http://192.0.2.78:2283"
    assert by_id["media-laptop-samba"]["probe_target"] == "192.0.2.78:1445"
    assert by_id["main-pc-host"]["probe_target"] == "192.0.2.79"
    assert by_id["personal-agent"]["probe_target"] == "http://192.0.2.80:8090/health"
    assert by_id["paperclip"]["probe_target"] == "http://192.0.2.81:8091/health"


# ---------------------------------------------------------------------------
# CRUD, filters, reorder & persistence
# ---------------------------------------------------------------------------

def test_crud_filters_and_validation(tmp_path):
    client, _app = make_client(tmp_path)

    # Filters on default seed.
    primary = client.get("/api/registry/services?host=primary").json()
    assert primary["count"] == 9
    assert all(s["host"] == "primary" for s in primary["services"])
    apps = client.get("/api/registry/services?cluster=apps").json()
    assert {s["id"] for s in apps["services"]} == {"phoneshare-hub", "media-laptop-immich"}
    intermittent = client.get("/api/registry/services?host=intermittent&cluster=services").json()
    assert [s["id"] for s in intermittent["services"]] == ["media-laptop-samba"]
    assert client.get("/api/registry/services?host=mars").status_code == 422
    assert client.get("/api/registry/services?cluster=other").status_code == 422

    # Create with explicit id.
    create_payload = {
        "id": "test-app",
        "name": "Test App",
        "host": "primary",
        "cluster": "apps",
        "probe_type": "http",
        "probe_target": "http://192.0.2.99:9000/health",
        "open_url": "http://192.0.2.99:9000",
        "display_mode": "tap_to_open",
        "kind": "external_service",
    }
    created = client.post("/api/registry/services", json=create_payload, headers=AUTH)
    assert created.status_code == 201
    created_body = created.json()
    assert created_body["id"] == "test-app"
    assert created_body["position"] == 12
    assert created_body["enabled"] is True
    assert created_body["read_only"] is False
    assert created_body["state"] == "unknown"

    # Duplicate id rejected with structured 409.
    dup = client.post("/api/registry/services", json=create_payload, headers=AUTH)
    assert dup.status_code == 409
    assert dup.json()["error"]["code"] == "service_exists"

    # Auto-generated slug id when omitted.
    auto = client.post(
        "/api/registry/services",
        json={
            "name": "My Media Server!",
            "host": "intermittent",
            "cluster": "apps",
            "probe_type": "tcp",
            "probe_target": "192.0.2.55:8080",
            "display_mode": "status_only",
            "kind": "big_service",
        },
        headers=AUTH,
    )
    assert auto.status_code == 201
    assert auto.json()["id"] == "my-media-server"
    assert auto.json()["position"] == 13

    # Validation failures use structured error shape.
    bad_http = client.post(
        "/api/registry/services",
        json={**create_payload, "id": "bad-http", "probe_type": "http", "probe_target": "ftp://bad"},
        headers=AUTH,
    )
    assert bad_http.status_code == 422
    assert bad_http.json()["error"]["code"] == "validation_error"

    bad_tcp = client.post(
        "/api/registry/services",
        json={**create_payload, "id": "bad-tcp", "probe_type": "tcp", "probe_target": "192.0.2.99"},
        headers=AUTH,
    )
    assert bad_tcp.status_code == 422
    assert bad_tcp.json()["error"]["code"] == "validation_error"

    bad_icmp = client.post(
        "/api/registry/services",
        json={**create_payload, "id": "bad-icmp", "probe_type": "icmp", "probe_target": "http://bad"},
        headers=AUTH,
    )
    assert bad_icmp.status_code == 422

    extra_field = client.post(
        "/api/registry/services",
        json={**create_payload, "id": "extra-field", "unexpected": 1},
        headers=AUTH,
    )
    assert extra_field.status_code == 422
    assert extra_field.json()["error"]["code"] == "validation_error"

    # PATCH updates fields and supports clearing open_url explicitly.
    patch = client.patch(
        "/api/registry/services/test-app",
        json={"name": "Renamed App", "open_url": None, "display_mode": "status_only"},
        headers=AUTH,
    )
    assert patch.status_code == 200
    assert patch.json()["name"] == "Renamed App"
    assert patch.json()["open_url"] is None
    assert patch.json()["display_mode"] == "status_only"

    # PATCH cannot null required fields.
    null_name = client.patch("/api/registry/services/test-app", json={"name": None}, headers=AUTH)
    assert null_name.status_code == 422
    assert client.patch("/api/registry/services/missing-id", json={"name": "X"}, headers=AUTH).status_code == 404

    # Disabled entries hidden unless include_disabled=true.
    disabled = client.patch("/api/registry/services/test-app", json={"enabled": False}, headers=AUTH)
    assert disabled.status_code == 200
    assert disabled.json()["enabled"] is False
    assert "test-app" not in {s["id"] for s in client.get("/api/registry/services").json()["services"]}
    assert "test-app" in {
        s["id"] for s in client.get("/api/registry/services?include_disabled=true").json()["services"]
    }

    # Read-only Personal Agent / Paperclip metadata stays protected.
    unlock = client.patch(
        "/api/registry/services/personal-agent", json={"read_only": False}, headers=AUTH
    )
    assert unlock.status_code == 400
    assert unlock.json()["error"]["code"] == "read_only_protected"
    delete_ro = client.delete("/api/registry/services/paperclip", headers=AUTH)
    assert delete_ro.status_code == 400
    assert delete_ro.json()["error"]["code"] == "read_only_protected"
    # Non-protected fields on read-only entries remain editable from Settings.
    edit_ro = client.patch(
        "/api/registry/services/paperclip",
        json={"name": "Paperclip Health"},
        headers=AUTH,
    )
    assert edit_ro.status_code == 200
    assert edit_ro.json()["name"] == "Paperclip Health"
    assert edit_ro.json()["read_only"] is True

    # DELETE removes entry.
    deleted = client.delete("/api/registry/services/test-app", headers=AUTH)
    assert deleted.status_code == 200
    assert deleted.json() == {"deleted": True, "id": "test-app"}
    assert client.delete("/api/registry/services/test-app", headers=AUTH).status_code == 404


def test_reorder_and_atomic_persistence_across_store_reload(tmp_path):
    settings = make_settings(tmp_path)
    store = RegistryStore(settings.data_dir / "registry.json")
    client, _app = make_client(tmp_path, settings=settings, store=store)

    # Create an entry then reorder full list.
    created = client.post(
        "/api/registry/services",
        json={
            "id": "zeta",
            "name": "Zeta",
            "host": "primary",
            "cluster": "info",
            "probe_type": "icmp",
            "probe_target": "192.0.2.44",
            "display_mode": "status_only",
            "kind": "big_service",
        },
        headers=AUTH,
    )
    assert created.status_code == 201
    all_ids = [s["id"] for s in client.get("/api/registry/services?include_disabled=true").json()["services"]]
    new_order = ["zeta", "main-pc-host"] + [sid for sid in all_ids if sid not in {"zeta", "main-pc-host"}]
    reordered = client.post(
        "/api/registry/services/reorder", json={"ordered_ids": new_order}, headers=AUTH
    )
    assert reordered.status_code == 200
    result_ids = [s["id"] for s in reordered.json()["services"]]
    assert result_ids == new_order
    assert [s["position"] for s in reordered.json()["services"]] == list(range(len(new_order)))

    # Invalid reorder requests rejected cleanly.
    dup = client.post(
        "/api/registry/services/reorder", json={"ordered_ids": ["zeta", "zeta"]}, headers=AUTH
    )
    assert dup.status_code == 400
    assert dup.json()["error"]["code"] == "invalid_reorder"
    unknown = client.post(
        "/api/registry/services/reorder", json={"ordered_ids": ["nope"]}, headers=AUTH
    )
    assert unknown.status_code == 400
    assert unknown.json()["error"]["code"] == "invalid_reorder"
    assert client.post("/api/registry/services/reorder", json={"ordered_ids": []}, headers=AUTH).status_code == 422

    # Partial reorder moves listed IDs to the front and preserves the rest.
    partial = client.post(
        "/api/registry/services/reorder", json={"ordered_ids": ["paperclip"]}, headers=AUTH
    )
    assert partial.status_code == 200
    partial_ids = [s["id"] for s in partial.json()["services"]]
    assert partial_ids[0] == "paperclip"
    assert set(partial_ids) == set(new_order)

    # Delete + update then simulate process restart by re-instantiating store from disk.
    assert client.patch("/api/registry/services/zeta", json={"name": "Zeta Renamed"}, headers=AUTH).status_code == 200
    assert client.delete("/api/registry/services/media-laptop-immich", headers=AUTH).status_code == 200

    file_path = settings.data_dir / "registry.json"
    assert not list(file_path.parent.glob("registry.json.tmp.*"))

    reloaded_store = RegistryStore(file_path)
    client2, _app2 = make_client(tmp_path, settings=settings, store=reloaded_store)
    services2 = client2.get("/api/registry/services?include_disabled=true").json()["services"]
    ids2 = [s["id"] for s in services2]
    assert ids2[0] == "paperclip"
    assert "zeta" in ids2 and "media-laptop-immich" not in ids2
    assert service_by_id(services2, "zeta")["name"] == "Zeta Renamed"
    # Positions persisted exactly.
    assert [s["position"] for s in services2] == list(range(len(services2)))

    # Store-level duplicate protection.
    with pytest.raises(DuplicateServiceError):
        reloaded_store.create(
            {
                "id": "zeta",
                "name": "Dup",
                "host": "primary",
                "cluster": "info",
                "probe_type": "icmp",
                "probe_target": "192.0.2.45",
                "display_mode": "status_only",
                "kind": "big_service",
            }
        )


# ---------------------------------------------------------------------------
# Service Prober unit tests (mocked http/tcp/icmp)
# ---------------------------------------------------------------------------

def test_probe_target_parsing_and_ping_command():
    assert parse_tcp_target("192.0.2.10:445") == ("192.0.2.10", 445)
    assert parse_tcp_target("tcp://192.0.2.10:445") == ("192.0.2.10", 445)
    with pytest.raises(ValueError):
        parse_tcp_target("192.0.2.10")
    with pytest.raises(ValueError):
        parse_tcp_target("192.0.2.10:99999")
    cmd = build_ping_command("192.0.2.10", 2.0)
    assert cmd[0] == "ping"
    assert "192.0.2.10" in cmd


def test_service_prober_http_tcp_icmp_mocked():
    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.host == "192.0.2.10":
            return httpx.Response(200, json={"ok": True})
        if request.url.host == "192.0.2.11":
            return httpx.Response(503)
        raise httpx.ConnectError("refused", request=request)

    def client_factory():
        return httpx.AsyncClient(transport=httpx.MockTransport(handler), timeout=1.0)

    async def tcp_ok(host, port, timeout):
        return None

    async def tcp_refuse(host, port, timeout):
        raise ConnectionRefusedError("closed")

    def ping_ok(cmd, timeout=2.0):
        return SimpleNamespace(returncode=0, stdout="Reply from 192.0.2.30: time=12.5 ms")

    def ping_fail(cmd, timeout=2.0):
        return SimpleNamespace(returncode=1, stdout="Request timed out")

    prober = ServiceProber(
        http_client_factory=client_factory,
        tcp_connector=tcp_ok,
        ping_runner=ping_ok,
        now_fn=lambda: 1_700_000_000.0,
    )
    http_online = asyncio.run(
        prober.probe(
            {"id": "a", "host": "primary", "probe_type": "http", "probe_target": "http://192.0.2.10:8080"}
        )
    )
    assert http_online.online is True
    assert http_online.state == "online"
    assert http_online.latency_ms is not None
    assert http_online.status_note == "http_200"
    assert http_online.intermittent_expected_offline is False
    assert http_online.checked_at_utc == "2023-11-14T22:13:20Z"

    http_503 = asyncio.run(
        prober.probe(
            {"id": "b", "host": "primary", "probe_type": "http", "probe_target": "http://192.0.2.11:8090"}
        )
    )
    assert http_503.online is False
    assert http_503.state == "offline"
    assert http_503.status_note == "http_503"

    http_err = asyncio.run(
        prober.probe(
            {"id": "c", "host": "primary", "probe_type": "http", "probe_target": "http://192.0.2.12:8091"}
        )
    )
    assert http_err.online is False
    assert http_err.state == "offline"

    tcp_online = asyncio.run(
        prober.probe(
            {"id": "d", "host": "intermittent", "probe_type": "tcp", "probe_target": "192.0.2.20:445"}
        )
    )
    assert tcp_online.online is True
    assert tcp_online.state == "online"
    assert tcp_online.status_note == "tcp_connected"

    icmp_online = asyncio.run(
        prober.probe(
            {"id": "e", "host": "worker", "probe_type": "icmp", "probe_target": "192.0.2.30"}
        )
    )
    assert icmp_online.online is True
    assert icmp_online.latency_ms == 12.5
    assert icmp_online.status_note == "icmp_ok"

    # Offline intermittent / worker hosts are marked offline_expected, never error.
    offline_prober = ServiceProber(
        http_client_factory=client_factory,
        tcp_connector=tcp_refuse,
        ping_runner=ping_fail,
        now_fn=lambda: 1_700_000_000.0,
    )
    tcp_off = asyncio.run(
        offline_prober.probe(
            {"id": "f", "host": "intermittent", "probe_type": "tcp", "probe_target": "192.0.2.20:445"}
        )
    )
    assert tcp_off.online is False
    assert tcp_off.state == "offline_expected"
    assert tcp_off.intermittent_expected_offline is True
    assert tcp_off.status_note.startswith("offline_expected:")

    icmp_off = asyncio.run(
        offline_prober.probe(
            {"id": "g", "host": "worker", "probe_type": "icmp", "probe_target": "192.0.2.30"}
        )
    )
    assert icmp_off.online is False
    assert icmp_off.state == "offline_expected"
    assert icmp_off.intermittent_expected_offline is True

    # Primary Host offline stays a real offline state.
    primary_off = asyncio.run(
        offline_prober.probe(
            {"id": "h", "host": "primary", "probe_type": "tcp", "probe_target": "192.0.2.21:445"}
        )
    )
    assert primary_off.online is False
    assert primary_off.state == "offline"
    assert primary_off.intermittent_expected_offline is False

    # Invalid tcp target is handled gracefully.
    invalid = asyncio.run(
        offline_prober.probe(
            {"id": "i", "host": "primary", "probe_type": "tcp", "probe_target": "bad-target"}
        )
    )
    assert invalid.online is False
    assert invalid.status_note == "invalid_target"


# ---------------------------------------------------------------------------
# Probe API integration & grouped status
# ---------------------------------------------------------------------------

def _mock_http_handler(request: httpx.Request) -> httpx.Response:
    host = request.url.host
    if host == "192.0.2.11":  # personal agent online
        return httpx.Response(200)
    if host == "192.0.2.12":  # paperclip offline
        return httpx.Response(503)
    if host == "192.0.2.20":  # Immich online
        return httpx.Response(200)
    return httpx.Response(200)


def test_probe_run_and_grouped_status(tmp_path):
    settings = make_settings(tmp_path)

    async def tcp_refuse(host, port, timeout):
        raise ConnectionRefusedError("offline")

    def ping_fail(cmd, timeout=2.0):
        return SimpleNamespace(returncode=1, stdout="unreachable")

    prober = ServiceProber(
        http_client_factory=lambda: httpx.AsyncClient(
            transport=httpx.MockTransport(_mock_http_handler), timeout=1.0
        ),
        tcp_connector=tcp_refuse,
        ping_runner=ping_fail,
        now_fn=lambda: 1_700_000_000.0,
    )
    client, _app = make_client(tmp_path, settings=settings, prober=prober)

    # Probe run requires Bearer auth.
    assert client.post("/api/probes/run").status_code == 401
    run = client.post("/api/probes/run", headers=AUTH)
    assert run.status_code == 200
    body = run.json()
    assert body["count"] == 12
    assert len(body["results"]) == 12
    by_id = {item["id"]: item for item in body["results"]}

    assert by_id["dashboard"]["online"] is True
    assert by_id["dashboard"]["state"] == "online"
    assert by_id["phoneshare-hub"]["online"] is True
    assert by_id["phoneshare-hub"]["state"] == "online"
    assert by_id["personal-agent"]["online"] is True
    assert by_id["paperclip"]["online"] is False
    assert by_id["paperclip"]["state"] == "offline"
    assert by_id["paperclip"]["intermittent_expected_offline"] is False
    assert by_id["media-laptop-immich"]["online"] is True
    assert by_id["media-laptop-immich"]["state"] == "online"
    # Samba and Main PC are expected offline and never treated as errors.
    assert by_id["media-laptop-samba"]["online"] is False
    assert by_id["media-laptop-samba"]["state"] == "offline_expected"
    assert by_id["media-laptop-samba"]["intermittent_expected_offline"] is True
    assert by_id["main-pc-host"]["state"] == "offline_expected"
    assert by_id["main-pc-host"]["intermittent_expected_offline"] is True

    status = body["status"]
    assert set(status["clusters"]) == {"services", "apps", "info"}
    assert status["clusters"]["apps"]["total"] == 2
    assert status["clusters"]["apps"]["online"] == 2
    assert status["clusters"]["apps"]["offline"] == 0
    info = status["clusters"]["info"]
    assert info["total"] == 3
    assert info["online"] == 1
    assert info["offline"] == 1
    assert info["offline_expected"] == 1
    assert info["unknown"] == 0
    assert set(status["hosts"]) == {"primary", "intermittent", "worker"}
    assert status["hosts"]["primary"]["state"] == "online"
    assert status["hosts"]["primary"]["expected_offline"] is False
    assert status["hosts"]["intermittent"]["state"] == "online"
    assert status["hosts"]["intermittent"]["online_services"] == 1
    assert status["hosts"]["worker"]["state"] == "offline_expected"
    assert status["hosts"]["worker"]["expected_offline"] is True
    assert status["hosts"]["worker"]["label"] == "Worker Host"
    assert status["last_probe_at_utc"] == "2023-11-14T22:13:20Z"

    # GET /api/probes/status is read-only and reflects persisted probe results.
    status_resp = client.get("/api/probes/status")
    assert status_resp.status_code == 200
    status_body = status_resp.json()
    assert status_body["hosts"]["worker"]["state"] == "offline_expected"
    assert status_body["clusters"]["info"]["offline_expected"] == 1

    # Persisted probe results survive a store reload from registry.json.
    reloaded = RegistryStore(settings.data_dir / "registry.json")
    client2, _ = make_client(tmp_path, settings=settings, store=reloaded)
    listing = client2.get("/api/registry/services").json()["services"]
    samba = service_by_id(listing, "media-laptop-samba")
    assert samba["state"] == "offline_expected"
    assert samba["intermittent_expected_offline"] is True
    assert service_by_id(listing, "paperclip")["state"] == "offline"


def test_probe_status_all_intermittent_hosts_offline_expected(tmp_path):
    """Even with zero probes, offline intermittent/worker hosts report offline_expected."""
    client, _app = make_client(tmp_path)
    status = client.get("/api/probes/status").json()
    assert status["hosts"]["primary"]["state"] == "unknown"
    assert status["hosts"]["intermittent"]["state"] == "offline_expected"
    assert status["hosts"]["intermittent"]["expected_offline"] is True
    assert status["hosts"]["worker"]["state"] == "offline_expected"
    assert status["hosts"]["worker"]["expected_offline"] is True
    assert status["clusters"]["services"]["unknown"] == 7
    assert status["clusters"]["apps"]["unknown"] == 2
    assert status["clusters"]["info"]["unknown"] == 3


def test_probe_status_disabled_services_excluded(tmp_path):
    fake_results = {
        "phoneshare-hub": {
            "online": True,
            "state": "online",
            "latency_ms": 5.0,
            "checked_at_utc": "2026-01-01T00:00:00Z",
            "status_note": "http_200",
            "intermittent_expected_offline": False,
        },
        "dashboard": {
            "online": False,
            "state": "offline",
            "latency_ms": None,
            "checked_at_utc": "2026-01-01T00:00:00Z",
            "status_note": "connection_error",
            "intermittent_expected_offline": False,
        },
    }
    client, _app = make_client(tmp_path, prober=FakeProber(fake_results))
    assert client.post("/api/probes/run", headers=AUTH).status_code == 200
    assert client.get("/api/probes/status").json()["hosts"]["primary"]["state"] == "online"

    assert client.patch(
        "/api/registry/services/phoneshare-hub", json={"enabled": False}, headers=AUTH
    ).status_code == 200
    status = client.get("/api/probes/status").json()
    # Only dashboard remains enabled on Primary Host and it is offline.
    assert status["clusters"]["apps"]["total"] == 1  # immich remains
    assert status["hosts"]["primary"]["state"] == "offline"
    assert status["hosts"]["primary"]["online_services"] == 0


def test_automatic_startup_probing_populates_online_without_manual_run(tmp_path, monkeypatch):
    class AutoProber:
        def __init__(self) -> None:
            self.calls = 0

        async def probe_many(self, services, now=None):
            self.calls += 1
            return {
                service["id"]: ProbeResult(
                    online=True,
                    state="online",
                    latency_ms=1.5,
                    checked_at_utc="2026-01-01T00:00:00Z",
                    status_note="http_200",
                    intermittent_expected_offline=False,
                )
                for service in services
            }

    monkeypatch.setenv("SERVICE_PROBE_INITIAL_DELAY_SECONDS", "0.02")
    prober = AutoProber()
    settings = make_settings(tmp_path)
    app = app_module.create_app(
        settings,
        prober=prober,
        enable_background_probes=True,
        probe_interval_seconds=5.0,
    )
    with TestClient(app) as client:
        deadline = time.monotonic() + 3.0
        listing = []
        while time.monotonic() < deadline:
            listing = client.get("/api/registry/services").json()["services"]
            if service_by_id(listing, "dashboard")["state"] == "online":
                break
            time.sleep(0.02)
        dashboard = service_by_id(listing, "dashboard")
        assert dashboard["online"] is True
        assert dashboard["state"] == "online"
        assert dashboard["checked_at_utc"] == "2026-01-01T00:00:00Z"
        assert prober.calls >= 1
    # No POST /api/probes/run was needed to populate state.
    assert prober.calls >= 1
