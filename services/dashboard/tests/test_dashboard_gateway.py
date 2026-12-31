"""Thorough tests for the Dashboard Gateway, reverse proxy, and offline PWA bundle."""

from __future__ import annotations

import json
import os
import sys
import tempfile
from datetime import datetime, timezone
from pathlib import Path

import httpx
import pytest
from fastapi.testclient import TestClient

_BOOT_DIR = tempfile.mkdtemp(prefix="dashboard-test-")
os.environ.setdefault("DATA_DIR", str(Path(_BOOT_DIR) / "data"))
os.environ.setdefault("API_BEARER_TOKEN", "test-secret-token-12345")

SERVICE_DIR = Path(__file__).resolve().parents[1]
if str(SERVICE_DIR) not in sys.path:
    sys.path.insert(0, str(SERVICE_DIR))

import app as app_module  # noqa: E402

TOKEN = "test-secret-token-12345"
AUTH = {"Authorization": f"Bearer {TOKEN}"}
ALLOWLIST_PATH = app_module.DEFAULT_ALLOWLIST_PATH


def epoch(y: int, m: int, d: int, hh: int = 0, mm: int = 0, ss: int = 0) -> float:
    return datetime(y, m, d, hh, mm, ss, tzinfo=timezone.utc).timestamp()


def make_settings(tmp_path: Path, **overrides) -> app_module.Settings:
    values = dict(
        data_dir=tmp_path / "data",
        api_bearer_token=TOKEN,
        allow_insecure_dev_token=False,
        sys_monitor_url="http://upstream.test:8001",
        service_registry_url="http://upstream.test:8002",
        clock_service_url="http://upstream.test:8003",
        net_monitor_url="http://upstream.test:8004",
        cctv_bridge_url="http://upstream.test:8005",
        backup_sync_url="http://upstream.test:8006",
        go2rtc_base_url="http://upstream.test:1984",
        probe_timeout_seconds=1.0,
        dist_dir=tmp_path / "dist",
        allowlist_path=ALLOWLIST_PATH,
    )
    values.update(overrides)
    return app_module.Settings(**values)


def make_client(tmp_path, *, settings=None, transport=None, now_fn=None):
    cfg = settings or make_settings(tmp_path)
    app = app_module.create_app(cfg, upstream_transport=transport, now_fn=now_fn)
    return TestClient(app), app


# ---------------------------------------------------------------------------
# Health, OpenAPI, security headers
# ---------------------------------------------------------------------------

def test_health_openapi_operation_ids_and_security_headers(tmp_path):
    client, _app = make_client(tmp_path)
    health = client.get("/health")
    assert health.status_code == 200
    body = health.json()
    assert body["service"] == "dashboard"
    assert body["status"] == "ok"
    assert body["version"] == "1.0.0"
    assert body["timestamp_utc"].endswith("Z")
    assert health.headers["x-content-type-options"] == "nosniff"
    assert health.headers["cache-control"] == "no-store"

    prefs = client.get("/api/prefs")
    assert prefs.status_code == 200
    assert prefs.headers["x-content-type-options"] == "nosniff"
    assert prefs.headers["cache-control"] == "no-store"

    openapi = client.get("/openapi.json").json()
    assert openapi["openapi"] == "3.1.0"
    expected = [
        ("/health", "get", "dashboard_health"),
        ("/api/health", "get", "get_aggregated_health"),
        ("/api/auth/status", "get", "get_auth_status"),
        ("/api/prefs", "get", "get_dashboard_prefs"),
        ("/api/prefs", "put", "update_dashboard_prefs"),
        ("/api/agent/tools", "get", "list_hermes_tools"),
        ("/api/agent/openapi.json", "get", "get_hermes_openapi"),
    ]
    for path, method, operation_id in expected:
        operation = openapi["paths"][path][method]
        assert operation["operationId"] == operation_id
        assert operation["summary"]
        assert operation["description"]
        assert operation["tags"]
    # Proxy wildcard routes must not leak into the Gateway OpenAPI schema.
    assert not any("{path}" in path for path in openapi["paths"])

    missing = client.get("/api/does-not-exist")
    assert missing.status_code == 404
    assert missing.json()["error"]["code"] == "not_found"
    assert missing.headers["x-content-type-options"] == "nosniff"
    assert missing.headers["cache-control"] == "no-store"


def test_auth_status_and_bearer_write_auth(tmp_path):
    client, _app = make_client(tmp_path)

    status = client.get("/api/auth/status").json()
    assert status == {"auth_configured": True, "authenticated": False}
    assert TOKEN not in client.get("/api/auth/status").text

    valid = client.get("/api/auth/status", headers=AUTH).json()
    assert valid == {"auth_configured": True, "authenticated": True}
    wrong = client.get("/api/auth/status", headers={"Authorization": "Bearer wrong"}).json()
    assert wrong == {"auth_configured": True, "authenticated": False}
    bad_scheme = client.get("/api/auth/status", headers={"Authorization": f"Basic {TOKEN}"}).json()
    assert bad_scheme == {"auth_configured": True, "authenticated": False}

    # Missing / wrong Bearer on mutating /api/prefs -> 401.
    no_auth = client.put("/api/prefs", json={"oled_pixel_shift": False})
    assert no_auth.status_code == 401
    assert no_auth.json()["error"]["code"] == "unauthorized"
    assert no_auth.headers["x-content-type-options"] == "nosniff"
    assert no_auth.headers["cache-control"] == "no-store"
    assert TOKEN not in no_auth.text
    wrong_put = client.put(
        "/api/prefs", json={"oled_pixel_shift": False}, headers={"Authorization": "Bearer wrong"}
    )
    assert wrong_put.status_code == 401
    assert client.get("/api/prefs").json()["oled_pixel_shift"] is True

    ok_put = client.put("/api/prefs", json={"oled_pixel_shift": False}, headers=AUTH)
    assert ok_put.status_code == 200
    assert ok_put.json()["oled_pixel_shift"] is False

    # Unconfigured token -> 503 auth_not_configured unless dev override enabled.
    for bad_token in ("", "CHANGE_ME_GENERATE_32_BYTE_RANDOM_TOKEN"):
        settings = make_settings(tmp_path, api_bearer_token=bad_token)
        c, _ = make_client(tmp_path, settings=settings)
        assert c.get("/api/auth/status").json() == {
            "auth_configured": False,
            "authenticated": False,
        }
        resp = c.put("/api/prefs", json={"oled_pixel_shift": False})
        assert resp.status_code == 503
        assert resp.json()["error"]["code"] == "auth_not_configured"

    insecure = make_settings(
        tmp_path,
        api_bearer_token="CHANGE_ME_GENERATE_32_BYTE_RANDOM_TOKEN",
        allow_insecure_dev_token=True,
    )
    c2, _ = make_client(tmp_path, settings=insecure)
    assert c2.put("/api/prefs", json={"oled_pixel_shift": False}).status_code == 200


def test_prefs_defaults_atomic_persistence_and_validation(tmp_path):
    now = epoch(2026, 1, 15, 12, 0)
    client, _app = make_client(tmp_path, now_fn=lambda: now)

    defaults = client.get("/api/prefs").json()
    assert defaults == {
        "oled_pixel_shift": True,
        "auto_dim_enabled": False,
        "auto_dim_level": 0.72,
        "sleep_layout_compact": True,
        "theme": "burrow",
    }

    updated = client.put(
        "/api/prefs",
        json={
            "oled_pixel_shift": False,
            "auto_dim_enabled": True,
            "auto_dim_level": 0.55,
            "sleep_layout_compact": False,
            "theme": "black",
        },
        headers=AUTH,
    )
    assert updated.status_code == 200
    body = updated.json()
    assert body == {
        "oled_pixel_shift": False,
        "auto_dim_enabled": True,
        "auto_dim_level": 0.55,
        "sleep_layout_compact": False,
        "theme": "black",
    }
    prefs_path = tmp_path / "data" / "dashboard_prefs.json"
    assert prefs_path.exists()
    assert json.loads(prefs_path.read_text(encoding="utf-8")) == body
    assert not list(prefs_path.parent.glob("dashboard_prefs.json.tmp.*"))

    # Partial update merges with persisted values.
    partial = client.put("/api/prefs", json={"auto_dim_level": 0.8}, headers=AUTH)
    assert partial.status_code == 200
    assert partial.json()["auto_dim_level"] == 0.8
    assert partial.json()["oled_pixel_shift"] is False
    assert partial.json()["theme"] == "black"

    # Simulated restart: fresh app with same data dir reads persisted prefs.
    client2, _app2 = make_client(tmp_path)
    assert client2.get("/api/prefs").json()["auto_dim_level"] == 0.8
    assert client2.get("/api/prefs").json()["theme"] == "black"

    # Validation errors.
    assert client.put("/api/prefs", json={"auto_dim_level": 0.05}, headers=AUTH).status_code == 422
    assert client.put("/api/prefs", json={"auto_dim_level": 1.5}, headers=AUTH).status_code == 422
    assert client.put("/api/prefs", json={"theme": "neon"}, headers=AUTH).status_code == 422
    assert client.put("/api/prefs", json={"bogus": True}, headers=AUTH).status_code == 422
    null_resp = client.put("/api/prefs", json={"oled_pixel_shift": None}, headers=AUTH)
    assert null_resp.status_code == 422
    assert null_resp.json()["error"]["code"] == "validation_error"
    assert client.get("/api/prefs").json()["auto_dim_level"] == 0.8

    # Corrupt prefs file falls back to clean defaults on read.
    prefs_path.write_text("{not-json", encoding="utf-8")
    assert client.get("/api/prefs").json() == {
        "oled_pixel_shift": True,
        "auto_dim_enabled": False,
        "auto_dim_level": 0.72,
        "sleep_layout_compact": True,
        "theme": "burrow",
    }


# ---------------------------------------------------------------------------
# Aggregated health probe
# ---------------------------------------------------------------------------

def test_burrow_parchment_theme_is_accepted_and_persisted(tmp_path):
    client, _app = make_client(tmp_path)
    response = client.put("/api/prefs", json={"theme": "burrow-parchment"}, headers=AUTH)
    assert response.status_code == 200
    assert response.json()["theme"] == "burrow-parchment"
    assert client.get("/api/prefs").json()["theme"] == "burrow-parchment"
    # All three Burrow themes + legacy aliases remain accepted.
    for theme in ("burrow", "oled-void", "skylight-dusk", "obsidian", "black"):
        assert client.put("/api/prefs", json={"theme": theme}, headers=AUTH).status_code == 200


def test_aggregated_health_probes_all_six_services_concurrently(tmp_path):
    probed: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        probed.append(f"{request.url.host}:{request.url.port}{request.url.path}")
        port = request.url.port
        if port == 8003:
            return httpx.Response(503, json={"error": {"code": "down"}})
        if port == 8004:
            raise httpx.ConnectError("offline", request=request)
        return httpx.Response(200, json={"service": "x", "status": "ok"})

    settings = make_settings(tmp_path)
    client, _app = make_client(
        tmp_path, settings=settings, transport=httpx.MockTransport(handler)
    )
    response = client.get("/api/health")
    assert response.status_code == 200
    body = response.json()
    assert body["total_count"] == 6
    assert body["online_count"] == 4
    assert body["overall"] == "degraded"
    assert body["timestamp_utc"].endswith("Z")
    names = [item["name"] for item in body["services"]]
    assert names == [
        "sys-monitor",
        "service-registry",
        "clock-service",
        "net-monitor",
        "cctv-bridge",
        "backup-sync",
    ]
    by_name = {item["name"]: item for item in body["services"]}
    assert by_name["sys-monitor"]["online"] is True
    assert by_name["sys-monitor"]["status"] == "online"
    assert by_name["sys-monitor"]["http_status"] == 200
    assert isinstance(by_name["sys-monitor"]["latency_ms"], (int, float))
    assert by_name["clock-service"]["online"] is False
    assert by_name["clock-service"]["http_status"] == 503
    assert by_name["clock-service"]["detail"] == "http_503"
    assert by_name["net-monitor"]["online"] is False
    assert by_name["net-monitor"]["status"] == "offline"
    assert by_name["net-monitor"]["detail"] == "unreachable"
    assert len(probed) == 6
    assert all(path.endswith("/health") for path in probed)
    assert response.headers["cache-control"] == "no-store"
    assert response.headers["x-content-type-options"] == "nosniff"

    # All online -> ok.
    ok_client, _ = make_client(
        tmp_path,
        settings=make_settings(tmp_path),
        transport=httpx.MockTransport(lambda request: httpx.Response(200, json={"status": "ok"})),
    )
    ok_body = ok_client.get("/api/health").json()
    assert ok_body["online_count"] == 6
    assert ok_body["overall"] == "ok"

    # All offline -> offline.
    def fail_all(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("offline", request=request)

    down_client, _ = make_client(
        tmp_path,
        settings=make_settings(tmp_path),
        transport=httpx.MockTransport(fail_all),
    )
    down_body = down_client.get("/api/health").json()
    assert down_body["online_count"] == 0
    assert down_body["overall"] == "offline"
    assert all(item["online"] is False for item in down_body["services"])


# ---------------------------------------------------------------------------
# Hermes-ready agent tools + aggregated OpenAPI
# ---------------------------------------------------------------------------

def test_agent_tools_exact_allowlist(tmp_path):
    client, _app = make_client(tmp_path)
    source = json.loads(ALLOWLIST_PATH.read_text(encoding="utf-8"))
    response = client.get("/api/agent/tools")
    assert response.status_code == 200
    body = response.json()
    assert body == source
    assert body["schema_version"] == "1.0.0"
    assert body["gateway_base_url_template"] == "http://<primary-host-ip>:8000"
    assert body["auth"] == {
        "read_methods": ["GET"],
        "write_methods": ["POST", "PUT", "PATCH", "DELETE"],
        "header": "Authorization",
        "scheme": "Bearer",
    }
    assert body["forbidden_capabilities"] == [
        "arbitrary_shell_execution",
        "host_filesystem_browsing",
        "dotenv_secret_modification",
        "personal_agent_control",
        "paperclip_control",
        "external_unallowlisted_http",
    ]
    assert len(body["tools"]) == 48
    assert sum(1 for tool in body["tools"] if tool["access"] == "read") == 23
    assert sum(1 for tool in body["tools"] if tool["access"] == "write") == 25
    assert response.headers["cache-control"] == "no-store"


def test_agent_openapi_fallback_and_live_merge(tmp_path):
    allowlist = json.loads(ALLOWLIST_PATH.read_text(encoding="utf-8"))
    allowed_pairs = {(tool["path"], tool["method"].lower()): tool for tool in allowlist["tools"]}

    def offline(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("backend down", request=request)

    client, _app = make_client(
        tmp_path, settings=make_settings(tmp_path), transport=httpx.MockTransport(offline)
    )
    response = client.get("/api/agent/openapi.json")
    assert response.status_code == 200
    doc = response.json()
    assert doc["openapi"] == "3.1.0"
    assert doc["info"]["version"] == "1.0.0"
    assert doc["servers"][0]["url"] == "http://<primary-host-ip>:8000"
    policy = doc["x-home-agent-policy"]
    assert policy["schema_version"] == "1.0.0"
    assert policy["tool_count"] == 48
    assert policy["forbidden_capabilities"] == allowlist["forbidden_capabilities"]
    assert len(policy["allowlisted_operation_ids"]) == 48
    assert doc["components"]["securitySchemes"]["BearerAuth"] == {
        "type": "http",
        "scheme": "bearer",
        "bearerFormat": "token",
        "description": "Authorization: Bearer <API_BEARER_TOKEN> for scoped write tools.",
    }

    doc_pairs = set()
    for path, methods in doc["paths"].items():
        for method, operation in methods.items():
            doc_pairs.add((path, method))
            assert (path, method) in allowed_pairs
            tool = allowed_pairs[(path, method)]
            assert operation["operationId"] == tool["operation_id"]
            assert operation["x-home-agent-allowlisted"] is True
            assert operation["x-home-agent-service"] == tool["service"]
            assert operation["x-home-agent-access"] == tool["access"]
            if tool["access"] == "write":
                assert operation["security"] == [{"BearerAuth": []}]
                assert operation["x-home-agent-auth"] == "bearer_required"
            else:
                assert "security" not in operation
                assert operation["x-home-agent-auth"] == "read_open_trusted_lan"
    assert doc_pairs == set(allowed_pairs)

    # Forbidden / non-allowlisted endpoints must be completely absent.
    assert "/api/prefs" not in doc["paths"]
    assert "/api/cameras/{camera_id}/alerts" not in doc["paths"]
    assert "/api/agent/openapi.json" not in doc["paths"]
    assert "post" not in doc["paths"].get("/api/registry/services", {})
    assert set(doc["paths"]["/api/backups/schedules/{schedule_id}"]) == {"put"}
    assert set(doc["paths"]["/api/alarms/{alarm_id}"]) == {"patch", "delete"}
    assert "get" in doc["paths"]["/api/system/telemetry"]
    assert "get" in doc["paths"]["/api/health"]

    # Live spec merge: preserve real operation metadata when a backend responds.
    calls: list[str] = []

    async def live_handler(request: httpx.Request) -> httpx.Response:
        calls.append(str(request.url))
        port = request.url.port
        if request.url.path == "/openapi.json":
            if port == 8001:
                return httpx.Response(
                    200,
                    json={
                        "openapi": "3.1.0",
                        "info": {"title": "live sys", "version": "1.0.0"},
                        "paths": {
                            "/api/system/telemetry": {
                                "get": {
                                    "operationId": "get_system_telemetry",
                                    "summary": "LIVE TELEMETRY SUMMARY",
                                    "description": "Live description from sys-monitor.",
                                    "tags": ["system"],
                                    "responses": {"200": {"description": "ok"}},
                                }
                            }
                        },
                        "components": {"schemas": {"LiveTelemetry": {"type": "object"}}},
                    },
                )
            if port == 8002:
                return httpx.Response(500, json={"error": {"code": "down"}})
            return httpx.Response(200, json={"openapi": "3.1.0", "paths": {}})
        raise httpx.ConnectError("unexpected", request=request)

    live_client, _ = make_client(
        tmp_path,
        settings=make_settings(tmp_path),
        transport=httpx.MockTransport(live_handler),
    )
    live_doc = live_client.get("/api/agent/openapi.json").json()
    telemetry_op = live_doc["paths"]["/api/system/telemetry"]["get"]
    assert telemetry_op["summary"] == "LIVE TELEMETRY SUMMARY"
    assert telemetry_op["description"] == "Live description from sys-monitor."
    assert "security" not in telemetry_op
    assert "LiveTelemetry" in live_doc["components"]["schemas"]
    assert len(calls) >= 6
    assert all("/openapi.json" in url for url in calls)
    # Offline service-registry still gets a fallback allowlisted operation.
    assert "get" in live_doc["paths"]["/api/registry/services"]
    assert "get" in live_doc["paths"]["/api/probes/status"]


# ---------------------------------------------------------------------------
# Reverse proxy routing, binary/Range streaming, 502 handling
# ---------------------------------------------------------------------------

def test_reverse_proxy_routing_body_auth_range_and_go2rtc(tmp_path):
    recorded: list[dict] = []

    async def handler(request: httpx.Request) -> httpx.Response:
        body = await request.aread()
        recorded.append(
            {
                "method": request.method,
                "url": str(request.url),
                "host": request.url.host,
                "port": request.url.port,
                "path": request.url.path,
                "query": request.url.query.decode(),
                "auth": request.headers.get("authorization"),
                "content_type": request.headers.get("content-type"),
                "range": request.headers.get("range"),
                "body": body.decode("utf-8", errors="replace"),
            }
        )
        if request.url.port == 1984:
            return httpx.Response(
                200,
                content=b"\xff\xd8go2rtc-stream",
                headers={"Content-Type": "multipart/x-mixed-replace; boundary=frame"},
            )
        if request.url.path.endswith("/recordings/stream"):
            total = b"0123456789"
            range_header = request.headers.get("range")
            if range_header == "bytes=0-3":
                return httpx.Response(
                    206,
                    content=total[:4],
                    headers={
                        "Content-Type": "video/mp4",
                        "Content-Range": "bytes 0-3/10",
                        "Accept-Ranges": "bytes",
                        "Content-Length": "4",
                    },
                )
            return httpx.Response(
                200,
                content=total,
                headers={"Content-Type": "video/mp4", "Accept-Ranges": "bytes"},
            )
        return httpx.Response(
            200,
            json={
                "method": request.method,
                "path": request.url.path,
                "query": request.url.query.decode(),
                "auth": request.headers.get("authorization"),
                "body": body.decode("utf-8", errors="replace"),
            },
        )

    settings = make_settings(tmp_path)
    client, _app = make_client(
        tmp_path, settings=settings, transport=httpx.MockTransport(handler)
    )

    # sys-monitor GET + query + headers.
    resp = client.get("/api/system/telemetry?window=1")
    assert resp.status_code == 200
    payload = resp.json()
    assert payload["path"] == "/api/system/telemetry"
    assert payload["query"] == "window=1"
    assert recorded[-1]["port"] == 8001
    assert resp.headers["x-content-type-options"] == "nosniff"
    assert resp.headers["cache-control"] == "no-store"

    assert client.get("/api/display/timeout").json()["path"] == "/api/display/timeout"
    assert recorded[-1]["port"] == 8001

    # Mutating proxy without auth -> 401 and no upstream call.
    before = len(recorded)
    denied = client.post("/api/display/keep-awake", json={"minutes": 10})
    assert denied.status_code == 401
    assert denied.json()["error"]["code"] == "unauthorized"
    assert len(recorded) == before

    # Mutating proxy with auth forwards method, JSON body, Authorization.
    keep = client.post("/api/display/keep-awake", json={"minutes": 10}, headers=AUTH)
    assert keep.status_code == 200
    last = recorded[-1]
    assert last["port"] == 8001
    assert last["method"] == "POST"
    assert last["path"] == "/api/display/keep-awake"
    assert last["auth"] == f"Bearer {TOKEN}"
    assert json.loads(last["body"]) == {"minutes": 10}
    assert "application/json" in last["content_type"]

    # service-registry routes.
    assert client.get("/api/registry/services?host=primary").json()["path"] == "/api/registry/services"
    assert recorded[-1]["port"] == 8002
    assert recorded[-1]["query"] == "host=primary"
    assert client.get("/api/probes/status").json()["path"] == "/api/probes/status"
    assert recorded[-1]["port"] == 8002

    # clock-service exact + nested routes.
    for method, path, body, expected_path in [
        ("GET", "/api/alarms", None, "/api/alarms"),
        ("POST", "/api/alarms", {"label": "Wake Up", "hour": 6, "minute": 30}, "/api/alarms"),
        ("PATCH", "/api/alarms/1", {"label": "Early"}, "/api/alarms/1"),
        ("DELETE", "/api/alarms/1", None, "/api/alarms/1"),
        ("POST", "/api/alarms/1/snooze", {"minutes": 5}, "/api/alarms/1/snooze"),
        ("GET", "/api/timers", None, "/api/timers"),
        ("POST", "/api/timers/2/pause", None, "/api/timers/2/pause"),
        ("GET", "/api/clock/now", None, "/api/clock/now"),
    ]:
        headers = AUTH if method != "GET" else {}
        resp = client.request(method, path, json=body, headers=headers)
        assert resp.status_code == 200, (method, path, resp.text)
        assert recorded[-1]["port"] == 8003
        assert recorded[-1]["path"] == expected_path
        assert recorded[-1]["method"] == method

    # net-monitor routes.
    assert client.get("/api/network/summary").json()["path"] == "/api/network/summary"
    assert recorded[-1]["port"] == 8004
    assert client.get("/api/wifi/qr").json()["path"] == "/api/wifi/qr"
    assert recorded[-1]["port"] == 8004
    wol = client.post("/api/wol/main-pc", headers=AUTH)
    assert wol.status_code == 200
    assert recorded[-1]["port"] == 8004
    assert recorded[-1]["path"] == "/api/wol/main-pc"
    assert recorded[-1]["auth"] == f"Bearer {TOKEN}"

    # cctv-bridge routes.
    assert client.get("/api/cameras").json()["path"] == "/api/cameras"
    assert recorded[-1]["port"] == 8005
    assert client.post("/api/cameras/front-door/reconnect", headers=AUTH).status_code == 200
    assert recorded[-1]["port"] == 8005
    assert recorded[-1]["path"] == "/api/cameras/front-door/reconnect"

    # backup-sync routes.
    assert client.get("/api/backups/status").json()["path"] == "/api/backups/status"
    assert recorded[-1]["port"] == 8006
    assert client.put(
        "/api/backups/schedules/main-pc-full", json={"enabled": True}, headers=AUTH
    ).status_code == 200
    assert recorded[-1]["port"] == 8006
    assert recorded[-1]["method"] == "PUT"
    assert json.loads(recorded[-1]["body"]) == {"enabled": True}
    assert client.post(
        "/api/backups/agent-sync", json={"expected_revision": 1, "schedules": []}, headers=AUTH
    ).status_code == 200
    assert recorded[-1]["path"] == "/api/backups/agent-sync"

    # Binary Range clip streaming (206 + Content-Range preserved, Range forwarded).
    partial = client.get(
        "/api/cameras/front-door/recordings/stream?clip_id=mock-20260115-001",
        headers={"Range": "bytes=0-3"},
    )
    assert partial.status_code == 206
    assert partial.content == b"0123"
    assert partial.headers["content-range"] == "bytes 0-3/10"
    assert partial.headers["accept-ranges"] == "bytes"
    assert partial.headers["content-type"].startswith("video/mp4")
    assert recorded[-1]["range"] == "bytes=0-3"
    assert recorded[-1]["query"] == "clip_id=mock-20260115-001"
    assert recorded[-1]["port"] == 8005

    # go2rtc prefix stripped, query preserved, binary stream preserved.
    stream = client.get("/go2rtc/api/stream.mjpeg?src=front-door_sub")
    assert stream.status_code == 200
    assert stream.content == b"\xff\xd8go2rtc-stream"
    assert "multipart/x-mixed-replace" in stream.headers["content-type"]
    assert recorded[-1]["port"] == 1984
    assert recorded[-1]["path"] == "/api/stream.mjpeg"
    assert recorded[-1]["query"] == "src=front-door_sub"


def test_reverse_proxy_502_structured_error_when_backend_down(tmp_path):
    def fail(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("connection refused", request=request)

    client, _app = make_client(
        tmp_path, settings=make_settings(tmp_path), transport=httpx.MockTransport(fail)
    )
    for path in ("/api/network/summary", "/api/backups/status", "/go2rtc/api/ws?src=front-door_sub"):
        resp = client.get(path)
        assert resp.status_code == 502
        body = resp.json()
        assert body["error"]["code"] == "service_unavailable"
        assert isinstance(body["error"]["message"], str)
        assert resp.headers["x-content-type-options"] == "nosniff"
        if path.startswith("/api/"):
            assert resp.headers["cache-control"] == "no-store"

    post = client.post("/api/backups/run", json={"schedule_id": "main-pc-full"}, headers=AUTH)
    assert post.status_code == 502
    assert post.json()["error"]["code"] == "service_unavailable"


# ---------------------------------------------------------------------------
# SPA fallback & offline bundle
# ---------------------------------------------------------------------------

def _write_fake_dist(dist: Path) -> None:
    dist.mkdir(parents=True, exist_ok=True)
    (dist / "index.html").write_text("<!doctype html><html><body>SPA SHELL MARKER</body></html>", encoding="utf-8")
    assets = dist / "assets"
    assets.mkdir(exist_ok=True)
    (assets / "app-123.js").write_text("console.log('offline asset');", encoding="utf-8")
    (assets / "app-123.css").write_text("body{background:#07090D}", encoding="utf-8")
    (dist / "manifest.webmanifest").write_text('{"name":"Pocket Homelab"}', encoding="utf-8")
    (dist / "sw.js").write_text("self.addEventListener('fetch', () => {});", encoding="utf-8")
    (dist / "icon.svg").write_text("<svg viewBox='0 0 10 10'></svg>", encoding="utf-8")


def test_spa_history_fallback_and_static_serving(tmp_path):
    dist = tmp_path / "dist"
    _write_fake_dist(dist)
    secret = tmp_path / "secret.txt"
    secret.write_text("TOP_SECRET_OUTSIDE_DIST", encoding="utf-8")
    settings = make_settings(tmp_path, dist_dir=dist)
    client, _app = make_client(tmp_path, settings=settings)

    for route in ("/", "/cctv", "/clock", "/services", "/settings"):
        resp = client.get(route)
        assert resp.status_code == 200
        assert "SPA SHELL MARKER" in resp.text
        assert resp.headers["content-type"].startswith("text/html")
        assert resp.headers["x-content-type-options"] == "nosniff"

    js = client.get("/assets/app-123.js")
    assert js.status_code == 200
    assert "offline asset" in js.text
    assert "javascript" in js.headers["content-type"]
    assert "immutable" in js.headers.get("cache-control", "")

    manifest = client.get("/manifest.webmanifest")
    assert manifest.status_code == 200
    assert manifest.headers["content-type"].startswith("application/manifest+json")
    sw = client.get("/sw.js")
    assert sw.status_code == 200
    assert sw.headers["cache-control"] == "no-cache"
    icon = client.get("/icon.svg")
    assert icon.status_code == 200
    assert "image/svg+xml" in icon.headers["content-type"]

    # API / go2rtc paths are never hijacked by SPA fallback.
    api_missing = client.get("/api/not-a-route")
    assert api_missing.status_code == 404
    assert api_missing.json()["error"]["code"] == "not_found"
    assert "SPA SHELL MARKER" not in api_missing.text
    missing_asset = client.get("/assets/missing-999.js")
    assert missing_asset.status_code == 404
    assert missing_asset.json()["error"]["code"] == "not_found"
    traversal = client.get("/assets/..%2F..%2Fsecret.txt")
    assert traversal.status_code == 404
    assert "TOP_SECRET_OUTSIDE_DIST" not in traversal.text

    # Own gateway API and agent endpoints still resolve before SPA fallback.
    assert client.get("/api/auth/status").status_code == 200
    assert client.get("/api/agent/tools").status_code == 200

    # Missing dist returns a clean structured 503, not an unhandled error.
    missing_settings = make_settings(tmp_path, dist_dir=tmp_path / "missing_dist")
    missing_client, _ = make_client(tmp_path, settings=missing_settings)
    missing = missing_client.get("/")
    assert missing.status_code == 503
    assert missing.json()["error"]["code"] == "dashboard_bundle_missing"


def test_built_pwa_bundle_exists_and_is_cdn_free():
    dist = SERVICE_DIR / "dist"
    index = dist / "index.html"
    assert index.is_file(), "Run npm.cmd run build in services/dashboard first."
    assert (dist / "manifest.webmanifest").is_file()
    assert (dist / "sw.js").is_file()
    assert (dist / "icon.svg").is_file()
    assets = list((dist / "assets").glob("*"))
    assert any(path.suffix == ".js" for path in assets)
    assert any(path.suffix == ".css" for path in assets)

    manifest = json.loads((dist / "manifest.webmanifest").read_text(encoding="utf-8"))
    assert manifest["display"] == "standalone"
    assert manifest["background_color"] == "#07090D"
    assert manifest["theme_color"] == "#07090D"
    assert manifest["icons"][0]["src"] == "/icon.svg"

    forbidden = ["https://fonts.", "cdn.jsdelivr", "unpkg.com", "cdnjs.cloudflare", "googleapis.com"]
    for path in list(dist.rglob("*")):
        if not path.is_file() or path.suffix not in {".html", ".js", ".css", ".webmanifest", ".svg", ".json"}:
            continue
        text = path.read_text(encoding="utf-8", errors="ignore")
        lowered = text.lower()
        for needle in forbidden:
            assert needle not in lowered, f"External CDN reference {needle!r} in {path}"

    index_text = index.read_text(encoding="utf-8")
    assert "/assets/" in index_text
    assert "/manifest.webmanifest" in index_text
    assert "/icon.svg" in index_text
    sw_text = (dist / "sw.js").read_text(encoding="utf-8")
    assert "/api/" in sw_text
    assert "caches" in sw_text


def test_go2rtc_webrtc_signaling_allowed_readonly_while_config_mutation_blocked(tmp_path):
    captured: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        captured.append(f"{request.method} {request.url.path}")
        if request.url.path == "/api/webrtc":
            return httpx.Response(200, content=b"v=0\r\n", headers={"Content-Type": "application/sdp"})
        return httpx.Response(200, json={"ok": True})

    client, _ = make_client(tmp_path, transport=httpx.MockTransport(handler))

    # Read-only LAN viewers must be able to complete go2rtc WebRTC SDP offer/answer without Bearer token.
    sdp = client.post("/go2rtc/api/webrtc?src=front-door_sub", content=b"v=0\r\n")
    assert sdp.status_code == 200
    assert "POST /api/webrtc" in captured

    # Mutating go2rtc admin/config routes still requires Bearer auth.
    blocked = client.post("/go2rtc/api/config", json={"streams": {}})
    assert blocked.status_code == 401
    assert blocked.json()["error"]["code"] == "unauthorized"

    allowed = client.post("/go2rtc/api/config", json={"streams": {}}, headers=AUTH)
    assert allowed.status_code == 200

