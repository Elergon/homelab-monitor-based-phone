"""Live 7-service end-to-end integration test for Pocket Homelab.

Spawns all 7 isolated Services (sys-monitor, service-registry, clock-service,
net-monitor, cctv-bridge, backup-sync, and dashboard gateway) as real separate
uvicorn processes on local test ports inside an isolated temporary $DATA_DIR
and verifies live reverse-proxying, Bearer write auth, Hermes-ready OpenAPI 3.1
aggregation, Portable Snapshot creation, and offline PWA serving.
"""

from __future__ import annotations

import os
import subprocess
import sys
import tempfile
import time
from pathlib import Path

import httpx
import pytest

REPO_ROOT = Path(__file__).resolve().parent.parent
TEST_TOKEN = "test-e2e-bearer-token-9876543210"

PORTS = {
    "dashboard": 18100,
    "sys-monitor": 18101,
    "service-registry": 18102,
    "clock-service": 18103,
    "net-monitor": 18104,
    "cctv-bridge": 18105,
    "backup-sync": 18106,
}


def _wait_ready(client: httpx.Client, url: str, timeout: float = 20.0) -> None:
    deadline = time.monotonic() + timeout
    last_err: Exception | None = None
    while time.monotonic() < deadline:
        try:
            resp = client.get(url, timeout=2.0)
            if resp.status_code == 200:
                return
        except Exception as exc:  # noqa: BLE001
            last_err = exc
        time.sleep(0.25)
    raise RuntimeError(f"Service did not become healthy at {url}: {last_err}")


@pytest.fixture(scope="module")
def live_stack():
    with tempfile.TemporaryDirectory(prefix="homelab-e2e-") as tmp:
        root = Path(tmp)
        data_dir = root / "data"
        logs_dir = root / "logs"
        cache_dir = root / "caches"
        for folder in (data_dir, logs_dir, cache_dir):
            folder.mkdir(parents=True, exist_ok=True)

        env = os.environ.copy()
        env.update(
            {
                "DATA_DIR": str(data_dir),
                "LOGS_DIR": str(logs_dir),
                "CACHE_DIR": str(cache_dir),
                "API_BEARER_TOKEN": TEST_TOKEN,
                "CAMERA_ADAPTER": "mock",
                "CAMERA_ID": "front-door",
                "CAMERA_NAME": "Front Door",
                "HOME_WIFI_SSID": "HomelabTestNet",
                "HOME_WIFI_PASSWORD": "TestPassphrase123",
                "SYS_MONITOR_URL": f"http://127.0.0.1:{PORTS['sys-monitor']}",
                "SERVICE_REGISTRY_URL": f"http://127.0.0.1:{PORTS['service-registry']}",
                "CLOCK_SERVICE_URL": f"http://127.0.0.1:{PORTS['clock-service']}",
                "NET_MONITOR_URL": f"http://127.0.0.1:{PORTS['net-monitor']}",
                "CCTV_BRIDGE_URL": f"http://127.0.0.1:{PORTS['cctv-bridge']}",
                "BACKUP_SYNC_URL": f"http://127.0.0.1:{PORTS['backup-sync']}",
                "SYS_MONITOR_PORT": str(PORTS["sys-monitor"]),
                "SERVICE_REGISTRY_PORT": str(PORTS["service-registry"]),
                "CLOCK_SERVICE_PORT": str(PORTS["clock-service"]),
                "NET_MONITOR_PORT": str(PORTS["net-monitor"]),
                "CCTV_BRIDGE_PORT": str(PORTS["cctv-bridge"]),
                "BACKUP_SYNC_PORT": str(PORTS["backup-sync"]),
                "DASHBOARD_PORT": str(PORTS["dashboard"]),
                "PYTHONUNBUFFERED": "1",
            }
        )

        procs: list[subprocess.Popen[bytes]] = []
        try:
            for svc in (
                "sys-monitor",
                "service-registry",
                "clock-service",
                "net-monitor",
                "cctv-bridge",
                "backup-sync",
                "dashboard",
            ):
                svc_dir = REPO_ROOT / "services" / svc
                proc = subprocess.Popen(
                    [
                        sys.executable,
                        "-m",
                        "uvicorn",
                        "app:app",
                        "--host",
                        "127.0.0.1",
                        "--port",
                        str(PORTS[svc]),
                        "--log-level",
                        "error",
                    ],
                    cwd=str(svc_dir),
                    env=env,
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.PIPE,
                )
                procs.append(proc)

            base_url = f"http://127.0.0.1:{PORTS['dashboard']}"
            with httpx.Client(base_url=base_url, timeout=10.0) as client:
                for svc, port in PORTS.items():
                    _wait_ready(client, f"http://127.0.0.1:{port}/health")
                yield client, data_dir
        finally:
            for proc in procs:
                if proc.poll() is None:
                    proc.terminate()
            for proc in procs:
                try:
                    proc.wait(timeout=5)
                except subprocess.TimeoutExpired:
                    proc.kill()


def test_e2e_aggregated_health_and_pwa_shell(live_stack):
    client, _ = live_stack

    # 1. Built offline PWA index + manifest + sw.js
    root_resp = client.get("/")
    assert root_resp.status_code == 200
    assert "text/html" in root_resp.headers["content-type"]
    assert root_resp.headers["x-content-type-options"] == "nosniff"
    for route in ("/cctv", "/clock", "/services", "/settings"):
        r = client.get(route)
        assert r.status_code == 200
        assert "text/html" in r.headers["content-type"]

    manifest = client.get("/manifest.webmanifest")
    assert manifest.status_code == 200
    assert manifest.json()["display"] == "standalone"

    # 2. All 6 backend Services healthy via Gateway
    health = client.get("/api/health")
    assert health.status_code == 200
    assert health.headers["cache-control"] == "no-store"
    body = health.json()
    assert body["overall"] == "ok"
    assert body["online_count"] == 6
    assert body["total_count"] == 6


def test_e2e_hermes_ready_live_openapi_aggregation(live_stack):
    client, _ = live_stack

    tools_resp = client.get("/api/agent/tools")
    assert tools_resp.status_code == 200
    tools_payload = tools_resp.json()
    assert len(tools_payload["tools"]) == 48

    openapi_resp = client.get("/api/agent/openapi.json")
    assert openapi_resp.status_code == 200
    spec = openapi_resp.json()
    assert spec["openapi"] == "3.1.0"
    assert "BearerAuth" in spec["components"]["securitySchemes"]
    assert "x-home-agent-policy" in spec
    op_ids = {
        op["operationId"]
        for path_item in spec["paths"].values()
        for op in path_item.values()
        if isinstance(op, dict) and "operationId" in op
    }
    expected_ids = {t["operation_id"] for t in tools_payload["tools"]}
    assert op_ids == expected_ids


def test_e2e_proxied_round_trips_and_bearer_auth(live_stack):
    client, _ = live_stack
    auth = {"Authorization": f"Bearer {TEST_TOKEN}"}

    # Unauthenticated read works, unauthenticated write blocked (401)
    assert client.get("/api/auth/status").json() == {
        "auth_configured": True,
        "authenticated": False,
    }
    assert client.get("/api/auth/status", headers=auth).json() == {
        "auth_configured": True,
        "authenticated": True,
    }
    denied = client.post("/api/alarms", json={"label": "Test", "hour": 7, "minute": 0})
    assert denied.status_code == 401
    assert denied.json()["error"]["code"] == "unauthorized"

    # sys-monitor telemetry + Keep Awake Window
    tel = client.get("/api/system/telemetry")
    assert tel.status_code == 200
    assert "thermal_guard" in tel.json()
    ka = client.post("/api/display/keep-awake", json={"minutes": 10}, headers=auth)
    assert ka.status_code == 200
    assert ka.json()["keep_awake_active"] is True
    assert client.post("/api/display/keep-awake/cancel", headers=auth).status_code == 200

    # service-registry defaults + PhoneShare Hub + read-only Personal Agent
    reg = client.get("/api/registry/services")
    assert reg.status_code == 200
    ids = {item["id"] for item in reg.json()["services"]}
    assert {"phoneshare-hub", "personal-agent", "paperclip"}.issubset(ids)

    # clock-service Alarm & Timer round trip
    alarm = client.post(
        "/api/alarms",
        json={"label": "Morning E2E", "hour": 6, "minute": 45, "repeat_days": [0, 1, 2, 3, 4]},
        headers=auth,
    )
    assert alarm.status_code in (200, 201)
    alarm_id = alarm.json()["id"]
    assert client.delete(f"/api/alarms/{alarm_id}", headers=auth).status_code == 200

    timer = client.post("/api/timers", json={"label": "E2E Tea", "duration_seconds": 120}, headers=auth)
    assert timer.status_code in (200, 201)
    timer_id = timer.json()["id"]
    assert client.delete(f"/api/timers/{timer_id}", headers=auth).status_code == 200

    # net-monitor summary + Home Wi-Fi QR SVG
    net = client.get("/api/network/summary")
    assert net.status_code == 200
    wifi_qr = client.get("/api/wifi/qr")
    assert wifi_qr.status_code == 200
    assert wifi_qr.json()["configured"] is True
    assert "<svg" in wifi_qr.json()["svg"]
    assert "TestPassphrase123" not in wifi_qr.json()["wifi_uri_redacted"]

    # cctv-bridge mock camera + snapshot + timeline + Phase 2 disabled stub
    cams = client.get("/api/cameras")
    assert cams.status_code == 200
    assert cams.json()["cameras"][0]["id"] == "front-door"
    snap = client.get("/api/cameras/front-door/snapshot")
    assert snap.status_code == 200
    assert snap.headers["x-camera-state"] in ("online", "reconnecting", "offline")
    alerts = client.get("/api/cameras/front-door/alerts")
    assert alerts.status_code == 200
    assert alerts.json()["enabled"] is False

    # backup-sync inactive-by-default presets + 2-way Home Agent sync + Portable Snapshot
    scheds = client.get("/api/backups/schedules")
    assert scheds.status_code == 200
    assert all(s["enabled"] is False for s in scheds.json()["schedules"])

    sync_before = client.get("/api/backups/agent-sync").json()
    rev = sync_before["revision"]
    conflict = client.post(
        "/api/backups/agent-sync",
        json={"expected_revision": rev + 99, "schedules": []},
        headers=auth,
    )
    assert conflict.status_code == 409

    sync_ok = client.post(
        "/api/backups/agent-sync",
        json={"expected_revision": rev, "schedules": []},
        headers=auth,
    )
    assert sync_ok.status_code == 200
    assert sync_ok.json()["updated_by"] == "home_agent"
    assert sync_ok.json()["revision"] == rev + 1

    run = client.post(
        "/api/backups/run",
        json={"schedule_id": "media-laptop-hourly-dashboard", "dry_run": False},
        headers=auth,
    )
    assert run.status_code == 200
    snaps = client.get("/api/backups/snapshots").json()["snapshots"]
    assert len(snaps) >= 1
    assert snaps[0]["filename"].startswith("portable-snapshot-")
    assert len(snaps[0]["sha256"]) == 64
