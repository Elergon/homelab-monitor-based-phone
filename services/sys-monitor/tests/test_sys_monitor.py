"""Thorough tests for the isolated sys-monitor Service."""

from __future__ import annotations

import asyncio
import json
import os
import sqlite3
import sys
import tempfile
import time
from pathlib import Path
from types import SimpleNamespace

import httpx
import pytest
from fastapi.testclient import TestClient

_BOOT_DIR = tempfile.mkdtemp(prefix="sys-monitor-test-")
os.environ.setdefault("DATA_DIR", str(Path(_BOOT_DIR) / "data"))
os.environ.setdefault("LOGS_DIR", str(Path(_BOOT_DIR) / "logs"))
os.environ.setdefault("CACHE_DIR", str(Path(_BOOT_DIR) / "caches"))
os.environ.setdefault("API_BEARER_TOKEN", "test-secret-token-12345")
os.environ["BATTERY_GUARD_AUTOSTART"] = "false"

SERVICE_DIR = Path(__file__).resolve().parents[1]
if str(SERVICE_DIR) not in sys.path:
    sys.path.insert(0, str(SERVICE_DIR))
for _local_module in ("app", "display", "storage", "telemetry"):
    sys.modules.pop(_local_module, None)

import app as app_module  # noqa: E402
from display import AndroidSettingsAdapter, DisplayManager  # noqa: E402
from telemetry import (  # noqa: E402
    CacheManager,
    TelemetryReader,
    classify_thermal,
    utc_now_iso,
)

TOKEN = "test-secret-token-12345"
AUTH = {"Authorization": f"Bearer {TOKEN}"}


def make_settings(tmp_path: Path, **overrides) -> app_module.Settings:
    values = dict(
        data_dir=tmp_path / "data",
        logs_dir=tmp_path / "logs",
        cache_dir=tmp_path / "caches",
        api_bearer_token=TOKEN,
        allow_insecure_dev_token=False,
        thermal_warn_c=40.0,
        thermal_critical_c=43.0,
        default_screen_timeout_ms=120_000,
        keep_awake_timeout_ms=1_800_000,
        log_quota_bytes=25 * 1024 * 1024,
        cctv_quota_bytes=1024 * 1024 * 1024,
        temp_quota_bytes=100 * 1024 * 1024,
        snapshot_quota_bytes=1024 * 1024 * 1024,
        battery_guard_poll_seconds=30.0,
        battery_guard_autostart=False,
    )
    values.update(overrides)
    return app_module.Settings(**values)


class FakeReader:
    def __init__(self, temperature_c: float = 36.0, percentage: float = 85.0) -> None:
        self.temperature_c = temperature_c
        self.percentage = percentage

    def read_battery(self):
        return {
            "percentage": self.percentage,
            "temperature_c": self.temperature_c,
            "plugged": "PLUGGED_AC",
            "status": "CHARGING",
            "health": "GOOD",
            "source": "fake",
        }

    def read_memory(self):
        return {"total_mb": 8192.0, "used_mb": 2048.0, "available_mb": 6144.0, "percent": 25.0}

    def read_storage(self):
        return {"total_gb": 128.0, "used_gb": 32.0, "free_gb": 96.0, "percent": 25.0}

    def read_uptime(self):
        return 1234.5

    def read_host_model(self):
        return "Samsung Galaxy A51 (SM-A515F)"


class FakeSettingsCommand:
    def __init__(self, current: int = 120_000, available: bool = True) -> None:
        self.current = current
        self.available = available
        self.commands: list[list[str]] = []

    def __call__(self, cmd, timeout=3.0):
        self.commands.append(list(cmd))
        if len(cmd) >= 2 and cmd[1] == "get":
            return SimpleNamespace(
                returncode=0 if self.available else 1,
                stdout=str(self.current) if self.available else "",
            )
        if len(cmd) >= 5 and cmd[1] == "put":
            if not self.available:
                return SimpleNamespace(returncode=1, stdout="")
            self.current = int(cmd[4])
            return SimpleNamespace(returncode=0, stdout="")
        return SimpleNamespace(returncode=1, stdout="")


def make_client(tmp_path, *, reader=None, settings=None, display_manager=None, raise_server_exceptions=True):
    cfg = settings or make_settings(tmp_path)
    reader = reader or FakeReader()
    app = app_module.create_app(cfg, telemetry_reader=reader, display_manager=display_manager)
    return TestClient(app, raise_server_exceptions=raise_server_exceptions), app


# ---------------------------------------------------------------------------
# Health, OpenAPI, security headers & Bearer auth
# ---------------------------------------------------------------------------

def test_health_openapi_and_security_headers(tmp_path):
    client, _app = make_client(tmp_path)
    response = client.get("/health")
    assert response.status_code == 200
    body = response.json()
    assert body["service"] == "sys-monitor"
    assert body["status"] == "ok"
    assert body["version"] == "1.0.0"
    assert isinstance(body["uptime_seconds"], (int, float))
    assert body["timestamp_utc"].endswith("Z")
    assert response.headers["x-content-type-options"] == "nosniff"
    assert response.headers["cache-control"] == "no-store"

    caches = client.get("/api/system/caches")
    assert caches.status_code == 200
    assert caches.headers["x-content-type-options"] == "nosniff"
    assert caches.headers["cache-control"] == "no-store"

    openapi = client.get("/openapi.json").json()
    assert openapi["openapi"] == "3.1.0"
    expected_operation_ids = {
        "/health": "sys_monitor_health",
        "/api/system/telemetry": "get_system_telemetry",
        "/api/system/thermal-events": "list_thermal_events",
        "/api/system/caches": "get_cache_quotas",
        "/api/system/caches/purge": "purge_caches",
        "/api/display/timeout": "get_screen_timeout",
        "/api/display/keep-awake": "extend_keep_awake",
        "/api/display/keep-awake/cancel": "cancel_keep_awake",
    }
    for path, operation_id in expected_operation_ids.items():
        get_or_post = openapi["paths"][path]
        # GET entries use the first matching operation; POST-only paths matched separately.
        operations = [op for method, op in get_or_post.items() if method in {"get", "post", "put", "patch", "delete"}]
        assert any(op.get("operationId") == operation_id for op in operations), path
        for op in operations:
            assert op.get("summary")
            assert op.get("description")
            assert op.get("tags")
    # Path with both GET and POST operations must expose both operation IDs.
    timeout_ops = openapi["paths"]["/api/display/timeout"]
    assert timeout_ops["get"]["operationId"] == "get_screen_timeout"
    assert timeout_ops["post"]["operationId"] == "set_screen_timeout"

    not_found = client.get("/api/does-not-exist")
    assert not_found.status_code == 404
    assert not_found.json()["error"]["code"] == "not_found"
    assert not_found.headers["x-content-type-options"] == "nosniff"


def test_bearer_auth_401_and_valid_token(tmp_path):
    client, _app = make_client(tmp_path)

    missing = client.post("/api/system/caches/purge", json={"scope": "all"})
    assert missing.status_code == 401
    assert missing.json()["error"]["code"] == "unauthorized"
    assert missing.headers["x-content-type-options"] == "nosniff"
    assert missing.headers["cache-control"] == "no-store"
    assert TOKEN not in missing.text

    wrong = client.post(
        "/api/system/caches/purge",
        json={"scope": "all"},
        headers={"Authorization": "Bearer wrong-token"},
    )
    assert wrong.status_code == 401
    assert wrong.json()["error"]["code"] == "unauthorized"

    valid = client.post("/api/system/caches/purge", json={"scope": "logs"}, headers=AUTH)
    assert valid.status_code == 200
    assert valid.json()["scope"] == "logs"

    # Read-only GET endpoints remain open without Bearer auth.
    assert client.get("/api/system/telemetry").status_code == 200
    assert client.get("/api/display/timeout").status_code == 200


def test_auth_not_configured_returns_503_and_dev_override(tmp_path):
    for bad_token in ("", "CHANGE_ME_GENERATE_32_BYTE_RANDOM_TOKEN", "   "):
        settings = make_settings(tmp_path, api_bearer_token=bad_token)
        client, _app = make_client(tmp_path, settings=settings)
        response = client.post("/api/system/caches/purge", json={"scope": "all"})
        assert response.status_code == 503
        assert response.json()["error"]["code"] == "auth_not_configured"

    insecure = make_settings(
        tmp_path,
        api_bearer_token="CHANGE_ME_GENERATE_32_BYTE_RANDOM_TOKEN",
        allow_insecure_dev_token=True,
    )
    client, _app = make_client(tmp_path, settings=insecure)
    response = client.post("/api/system/caches/purge", json={"scope": "all"})
    assert response.status_code == 200


# ---------------------------------------------------------------------------
# Telemetry & Thermal Guard
# ---------------------------------------------------------------------------

def test_telemetry_ok_structure_and_no_events(tmp_path):
    reader = FakeReader(temperature_c=36.5, percentage=72.0)
    client, _app = make_client(tmp_path, reader=reader)
    response = client.get("/api/system/telemetry")
    assert response.status_code == 200
    body = response.json()
    assert body["host_model"] == "Samsung Galaxy A51 (SM-A515F)"
    assert body["battery"]["temperature_c"] == 36.5
    assert body["battery"]["percentage"] == 72.0
    assert body["thermal_guard"]["state"] == "ok"
    assert body["thermal_guard"]["warn_c"] == 40.0
    assert body["thermal_guard"]["critical_c"] == 43.0
    assert body["thermal_guard"]["shed_non_essential_load"] is False
    assert body["memory"]["total_mb"] == 8192.0
    assert body["storage"]["total_gb"] == 128.0
    assert body["uptime_seconds"] == 1234.5
    assert body["timestamp_utc"].endswith("Z")
    # State "ok" must not create Thermal Guard events.
    events = client.get("/api/system/thermal-events").json()
    assert events == {"events": [], "count": 0}


def test_thermal_guard_transitions_debounce_and_sqlite_persistence(tmp_path):
    settings = make_settings(tmp_path)
    reader = FakeReader(temperature_c=40.5)
    client, _app = make_client(tmp_path, reader=reader, settings=settings)

    warning = client.get("/api/system/telemetry").json()
    assert warning["thermal_guard"]["state"] == "warning"
    assert warning["thermal_guard"]["shed_non_essential_load"] is False
    events = client.get("/api/system/thermal-events").json()
    assert events["count"] == 1
    assert events["events"][0]["state"] == "warning"

    # Identical read must be debounced (no spam every second).
    again = client.get("/api/system/telemetry").json()
    assert again["thermal_guard"]["state"] == "warning"
    assert client.get("/api/system/thermal-events").json()["count"] == 1

    # Critical transition must record immediately and shed non-essential load.
    reader.temperature_c = 43.5
    critical = client.get("/api/system/telemetry").json()
    assert critical["thermal_guard"]["state"] == "critical"
    assert critical["thermal_guard"]["shed_non_essential_load"] is True
    events = client.get("/api/system/thermal-events").json()
    assert events["count"] == 2
    assert events["events"][0]["state"] == "critical"
    assert events["events"][1]["state"] == "warning"

    # Back to ok should not add an event.
    reader.temperature_c = 35.0
    assert client.get("/api/system/telemetry").json()["thermal_guard"]["state"] == "ok"
    assert client.get("/api/system/thermal-events").json()["count"] == 2

    # SQLite database lives at $DATA_DIR/thermal_events.db and uses WAL mode.
    db_path = settings.data_dir / "thermal_events.db"
    assert db_path.exists()
    conn = sqlite3.connect(str(db_path))
    try:
        assert conn.execute("PRAGMA journal_mode;").fetchone()[0].lower() == "wal"
    finally:
        conn.close()

    # Persistence across app/store re-instantiation from the same SQLite DB.
    client2, _app2 = make_client(tmp_path, reader=FakeReader(30.0), settings=settings)
    persisted = client2.get("/api/system/thermal-events?limit=1").json()
    assert persisted["count"] == 1
    assert persisted["events"][0]["state"] == "critical"
    assert client2.get("/api/system/thermal-events?limit=500").json()["count"] == 2

    invalid_limit = client2.get("/api/system/thermal-events?limit=0")
    assert invalid_limit.status_code == 422
    assert invalid_limit.json()["error"]["code"] == "validation_error"


def test_telemetry_reader_android_commands_and_fallbacks(tmp_path, monkeypatch):
    calls: list[list[str]] = []

    def fake_runner(cmd, timeout=2.0):
        calls.append(list(cmd))
        if cmd[0] == "termux-battery-status":
            return SimpleNamespace(
                returncode=0,
                stdout=json.dumps(
                    {
                        "percentage": 88,
                        "temperature": 36.2,
                        "plugged": "PLUGGED_USB",
                        "status": "CHARGING",
                        "health": "GOOD",
                    }
                ),
            )
        if cmd[0] == "getprop":
            return SimpleNamespace(returncode=0, stdout="Samsung Galaxy A51 (SM-A515F)\n")
        return SimpleNamespace(returncode=1, stdout="")

    reader = TelemetryReader(tmp_path / "data", command_runner=fake_runner)
    battery = reader.read_battery()
    assert battery["source"] == "termux-battery-status"
    assert battery["percentage"] == 88.0
    assert battery["temperature_c"] == 36.2
    assert battery["plugged"] == "PLUGGED_USB"
    assert reader.read_host_model() == "Samsung Galaxy A51 (SM-A515F)"
    assert any(cmd[:2] == ["getprop", "ro.product.model"] for cmd in calls)

    # Missing binaries / failing commands fall back gracefully off-Android.
    def broken_runner(cmd, timeout=2.0):
        raise FileNotFoundError("binary missing")

    fallback = TelemetryReader(tmp_path / "data", command_runner=broken_runner)
    b = fallback.read_battery()
    assert b["source"] in {"fallback", "sysfs"}
    if b["source"] == "fallback":
        assert b["temperature_c"] == 30.0
    assert fallback.read_host_model() == "Samsung Galaxy A51 (SM-A515F)"
    assert fallback.read_memory()["total_mb"] > 0
    assert fallback.read_storage()["total_gb"] >= 0
    assert fallback.read_uptime() >= 0

    # Linux /proc/meminfo parsing with an injected file path.
    meminfo = tmp_path / "meminfo"
    meminfo.write_text(
        "MemTotal:        8388608 kB\n"
        "MemFree:          1048576 kB\n"
        "MemAvailable:    6291456 kB\n"
        "Buffers:          524288 kB\n"
        "Cached:          2097152 kB\n",
        encoding="utf-8",
    )
    mem_reader = TelemetryReader(tmp_path / "data", command_runner=broken_runner, meminfo_path=meminfo)
    memory = mem_reader.read_memory()
    assert memory["total_mb"] == 8192.0
    assert memory["available_mb"] == 6144.0
    assert memory["used_mb"] == 2048.0
    assert memory["percent"] == 25.0

    assert classify_thermal(39.9, 40.0, 43.0) == "ok"
    assert classify_thermal(40.0, 40.0, 43.0) == "warning"
    assert classify_thermal(42.9, 40.0, 43.0) == "warning"
    assert classify_thermal(43.0, 40.0, 43.0) == "critical"


# ---------------------------------------------------------------------------
# Cache Quota report & FIFO purge
# ---------------------------------------------------------------------------

def _write_file(path: Path, size: int, mtime: float) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(b"x" * size)
    os.utime(path, (mtime, mtime))


def test_cache_quota_report_and_fifo_purge(tmp_path):
    settings = make_settings(
        tmp_path,
        log_quota_bytes=10,
        cctv_quota_bytes=12,
        temp_quota_bytes=10,
        snapshot_quota_bytes=10,
    )
    logs = settings.logs_dir
    caches = settings.cache_dir
    _write_file(logs / "old.log", 8, 100.0)
    _write_file(logs / "new.log", 8, 200.0)
    _write_file(caches / "cctv" / "a.jpg", 6, 100.0)
    _write_file(caches / "cctv" / "b.jpg", 8, 200.0)
    _write_file(caches / "temp" / "scratch.tmp", 12, 100.0)
    _write_file(caches / "snapshots" / "cache.bin", 4, 100.0)

    client, _app = make_client(tmp_path, settings=settings)
    report = client.get("/api/system/caches").json()
    by_name = {item["name"]: item for item in report["categories"]}
    assert set(by_name) == {"logs", "cctv_cache", "temp", "snapshots"}
    assert by_name["logs"]["used_bytes"] == 16
    assert by_name["logs"]["quota_bytes"] == 10
    assert by_name["logs"]["over_quota"] is True
    assert by_name["cctv_cache"]["used_bytes"] == 14
    assert by_name["cctv_cache"]["over_quota"] is True
    assert by_name["temp"]["used_bytes"] == 12
    assert by_name["temp"]["over_quota"] is True
    assert by_name["snapshots"]["used_bytes"] == 4
    assert by_name["snapshots"]["over_quota"] is False
    assert report["over_quota"] is True
    assert report["total_used_bytes"] == 46

    # Scope "logs" prunes only the oldest log file (FIFO) and leaves others.
    purge_logs = client.post("/api/system/caches/purge", json={"scope": "logs"}, headers=AUTH)
    assert purge_logs.status_code == 200
    body = purge_logs.json()
    assert body["freed_bytes"] == 8
    assert body["freed_files"] == 1
    assert not (logs / "old.log").exists()
    assert (logs / "new.log").exists()
    assert (caches / "cctv" / "a.jpg").exists()
    assert (caches / "temp" / "scratch.tmp").exists()
    summary = {item["name"]: item for item in body["summary"]["categories"]}
    assert summary["logs"]["used_bytes"] == 8
    assert summary["logs"]["over_quota"] is False
    assert summary["cctv_cache"]["over_quota"] is True

    # Scope "cctv" only prunes the oldest cctv cache file.
    purge_cctv = client.post("/api/system/caches/purge", json={"scope": "cctv"}, headers=AUTH).json()
    assert purge_cctv["freed_bytes"] == 6
    assert not (caches / "cctv" / "a.jpg").exists()
    assert (caches / "cctv" / "b.jpg").exists()
    assert (caches / "temp" / "scratch.tmp").exists()

    # Default body / missing body prunes "all" remaining over-quota categories.
    purge_all = client.post("/api/system/caches/purge", headers=AUTH)
    assert purge_all.status_code == 200
    assert purge_all.json()["scope"] == "all"
    assert not (caches / "temp" / "scratch.tmp").exists()
    # Snapshot under quota must remain untouched.
    assert (caches / "snapshots" / "cache.bin").exists()
    assert (caches / "cctv" / "b.jpg").exists()

    invalid_scope = client.post("/api/system/caches/purge", json={"scope": "nope"}, headers=AUTH)
    assert invalid_scope.status_code == 422
    assert invalid_scope.json()["error"]["code"] == "validation_error"


def test_cache_purge_cannot_escape_roots(tmp_path, monkeypatch):
    settings = make_settings(tmp_path, log_quota_bytes=1, cctv_quota_bytes=1, temp_quota_bytes=1)
    outside = tmp_path / "outside-secret.txt"
    outside.write_bytes(b"important-data-outside-cache")
    _write_file(settings.cache_dir / "cctv" / "inside.bin", 5, 100.0)
    manager = CacheManager(
        settings.logs_dir,
        settings.cache_dir,
        log_quota_bytes=1,
        cctv_quota_bytes=1,
        temp_quota_bytes=1,
        snapshot_quota_bytes=1,
    )
    manager.ensure_dirs()

    # Force an outside file into the candidate list to prove the canonical guard blocks it.
    original_collect = CacheManager._collect_files

    def malicious_collect(root, category_path):
        files = original_collect(root, category_path)
        if category_path.name == "cctv":
            files = [(outside, outside.stat().st_size, 1.0)] + files
        return files

    monkeypatch.setattr(CacheManager, "_collect_files", staticmethod(malicious_collect))
    result = manager.prune("cctv")
    assert outside.exists()
    assert outside.read_bytes() == b"important-data-outside-cache"
    assert not (settings.cache_dir / "cctv" / "inside.bin").exists()
    assert result["freed_bytes"] == 5
    monkeypatch.setattr(CacheManager, "_collect_files", staticmethod(original_collect))

    # Also verify real symlinks (when the OS permits creating them) are never followed.
    _write_file(settings.cache_dir / "cctv" / "inside2.bin", 5, 100.0)
    link = settings.cache_dir / "cctv" / "escape-link.txt"
    try:
        os.symlink(outside, link)
    except (OSError, NotImplementedError):
        link = None
    if link is not None:
        result = manager.prune("cctv")
        assert outside.exists()
        assert not link.exists() or link.is_symlink()
        assert result["freed_bytes"] == 5


# ---------------------------------------------------------------------------
# Screen Timeout & Keep Awake Window
# ---------------------------------------------------------------------------

def test_screen_timeout_atomic_persistence_across_restart(tmp_path):
    settings = make_settings(tmp_path, default_screen_timeout_ms=120_000)
    fake = FakeSettingsCommand(current=30_000)
    display = DisplayManager(
        settings.data_dir / "display_state.json",
        AndroidSettingsAdapter(fake),
        default_timeout_ms=settings.default_screen_timeout_ms,
        keep_awake_timeout_ms=settings.keep_awake_timeout_ms,
    )
    client, _app = make_client(tmp_path, settings=settings, display_manager=display)

    initial = client.get("/api/display/timeout").json()
    assert initial["baseline_timeout_ms"] == 120_000
    assert initial["timeout_ms"] == 120_000
    assert initial["keep_awake_active"] is False
    assert initial["keep_awake_expires_at_utc"] is None
    assert initial["keep_awake_remaining_seconds"] == 0.0
    assert initial["adb_permission_ready"] is True

    # Unauthorized update rejected and does not change persisted state.
    assert client.post("/api/display/timeout", json={"timeout_ms": 60_000}).status_code == 401

    updated = client.post("/api/display/timeout", json={"timeout_ms": 60_000}, headers=AUTH)
    assert updated.status_code == 200
    assert updated.json()["baseline_timeout_ms"] == 60_000
    assert updated.json()["timeout_ms"] == 60_000
    assert fake.current == 60_000
    assert ["settings", "put", "system", "screen_off_timeout", "60000"] in fake.commands

    state_path = settings.data_dir / "display_state.json"
    persisted = json.loads(state_path.read_text(encoding="utf-8"))
    assert persisted["baseline_timeout_ms"] == 60_000
    assert not list(state_path.parent.glob("display_state.json.tmp.*"))

    # Simulated restart: new manager from the same state file keeps the baseline.
    fake2 = FakeSettingsCommand(current=15_000)
    display2 = DisplayManager(
        state_path,
        AndroidSettingsAdapter(fake2),
        default_timeout_ms=settings.default_screen_timeout_ms,
        keep_awake_timeout_ms=settings.keep_awake_timeout_ms,
    )
    client2, _app2 = make_client(tmp_path, settings=settings, display_manager=display2)
    restart = client2.get("/api/display/timeout").json()
    assert restart["baseline_timeout_ms"] == 60_000
    assert restart["timeout_ms"] == 60_000

    # Validation range 15000..1800000.
    assert client2.post("/api/display/timeout", json={"timeout_ms": 14_999}, headers=AUTH).status_code == 422
    assert client2.post("/api/display/timeout", json={"timeout_ms": 1_800_001}, headers=AUTH).status_code == 422
    assert client2.post("/api/display/timeout", json={"timeout_ms": 15_000}, headers=AUTH).status_code == 200
    assert client2.post("/api/display/timeout", json={"timeout_ms": 1_800_000}, headers=AUTH).status_code == 200


def test_keep_awake_activation_extension_expiry_and_cancel(tmp_path):
    settings = make_settings(tmp_path, default_screen_timeout_ms=60_000)
    fake = FakeSettingsCommand(current=60_000)
    now = [1_700_000_000.0]
    display = DisplayManager(
        settings.data_dir / "display_state.json",
        AndroidSettingsAdapter(fake),
        default_timeout_ms=60_000,
        keep_awake_timeout_ms=1_800_000,
        now_fn=lambda: now[0],
    )
    client, _app = make_client(tmp_path, settings=settings, display_manager=display)

    # Default minutes=10 when body omitted / empty object.
    started = client.post("/api/display/keep-awake", json={}, headers=AUTH)
    assert started.status_code == 200
    body = started.json()
    assert body["keep_awake_active"] is True
    assert body["timeout_ms"] == 1_800_000
    assert body["baseline_timeout_ms"] == 60_000
    assert body["keep_awake_remaining_seconds"] == 600.0
    assert body["keep_awake_expires_at_utc"] == "2023-11-14T22:23:20Z"
    assert fake.current == 1_800_000

    # Extension adds +minutes on top of the current window expiry.
    extended = client.post("/api/display/keep-awake", json={"minutes": 5}, headers=AUTH).json()
    assert extended["keep_awake_active"] is True
    assert extended["keep_awake_remaining_seconds"] == 900.0

    # Cancel immediately restores the baseline Screen Timeout.
    cancelled = client.post("/api/display/keep-awake/cancel", headers=AUTH).json()
    assert cancelled["keep_awake_active"] is False
    assert cancelled["timeout_ms"] == 60_000
    assert cancelled["keep_awake_expires_at_utc"] is None
    assert cancelled["keep_awake_remaining_seconds"] == 0.0
    assert fake.current == 60_000

    # Start again, then advance clock beyond expiry: GET auto-restores baseline.
    client.post("/api/display/keep-awake", json={"minutes": 10}, headers=AUTH)
    assert fake.current == 1_800_000
    now[0] += 601.0
    expired = client.get("/api/display/timeout").json()
    assert expired["keep_awake_active"] is False
    assert expired["timeout_ms"] == 60_000
    assert expired["keep_awake_remaining_seconds"] == 0.0
    assert fake.current == 60_000
    persisted = json.loads((settings.data_dir / "display_state.json").read_text(encoding="utf-8"))
    assert persisted["keep_awake_expires_at_utc"] is None

    # Validation of minutes bounds and auth.
    assert client.post("/api/display/keep-awake", json={"minutes": 0}, headers=AUTH).status_code == 422
    assert client.post("/api/display/keep-awake", json={"minutes": 61}, headers=AUTH).status_code == 422
    assert client.post("/api/display/keep-awake", json={"minutes": 10}).status_code == 401
    assert client.post("/api/display/keep-awake/cancel").status_code == 401


def test_keep_awake_expired_persisted_state_restored_on_startup(tmp_path):
    settings = make_settings(tmp_path, default_screen_timeout_ms=120_000)
    state_path = settings.data_dir / "display_state.json"
    state_path.parent.mkdir(parents=True, exist_ok=True)
    state_path.write_text(
        json.dumps(
            {
                "baseline_timeout_ms": 90_000,
                "keep_awake_expires_at_utc": 1_600_000_000.0,
                "updated_at_utc": "2023-01-01T00:00:00Z",
            }
        ),
        encoding="utf-8",
    )
    fake = FakeSettingsCommand(current=1_800_000)
    display = DisplayManager(
        state_path,
        AndroidSettingsAdapter(fake),
        default_timeout_ms=120_000,
        keep_awake_timeout_ms=1_800_000,
        now_fn=lambda: 1_700_000_000.0,
    )
    # Startup found an expired Keep Awake Window and restored baseline immediately.
    assert fake.current == 90_000
    assert ["settings", "put", "system", "screen_off_timeout", "90000"] in fake.commands
    persisted = json.loads(state_path.read_text(encoding="utf-8"))
    assert persisted["baseline_timeout_ms"] == 90_000
    assert persisted["keep_awake_expires_at_utc"] is None

    client, _app = make_client(tmp_path, settings=settings, display_manager=display)
    status = client.get("/api/display/timeout").json()
    assert status["baseline_timeout_ms"] == 90_000
    assert status["timeout_ms"] == 90_000
    assert status["keep_awake_active"] is False


def test_display_off_android_falls_back_gracefully(tmp_path):
    fake = FakeSettingsCommand(current=120_000, available=False)
    adapter = AndroidSettingsAdapter(fake)
    assert adapter.get_timeout_ms() is None
    assert adapter.set_timeout_ms(60_000) is False
    assert adapter.is_available() is False

    # With no custom runner and no `settings` binary, calls are graceful no-ops.
    default_adapter = AndroidSettingsAdapter()
    assert default_adapter.set_timeout_ms(60_000) in {True, False}
    display = DisplayManager(
        tmp_path / "data" / "display_state.json",
        default_adapter,
        default_timeout_ms=120_000,
        keep_awake_timeout_ms=1_800_000,
    )
    status = display.status()
    assert status["baseline_timeout_ms"] == 120_000
    assert isinstance(status["adb_permission_ready"], bool)


def test_utc_now_iso_format():
    assert utc_now_iso(0) == "1970-01-01T00:00:00Z"


# ---------------------------------------------------------------------------
# Battery Guard notifier + 3-tier state machine + API endpoints
# ---------------------------------------------------------------------------

def test_notifier_redaction_and_dispatch_with_injected_dependencies(tmp_path):
    from notifier import Notifier, redact_channels

    requests: list[httpx.Request] = []
    commands: list[list[str]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        return httpx.Response(200, json={"ok": True})

    def runner(cmd, timeout=3.0):
        commands.append(list(cmd))
        return SimpleNamespace(returncode=0, stdout="", stderr="")

    config = {
        "telegram": {"enabled": True, "bot_token": "TEST_TG_TOKEN_PLACEHOLDER", "chat_id": "12345678"},
        "discord": {"enabled": True, "webhook_url": "https://discord.example/api/webhooks/111/FAKE_WEBHOOK_TOKEN"},
        "ntfy": {
            "enabled": True,
            "server_url": "https://ntfy.example",
            "topic": "homelab-test-topic",
            "token": "FAKE_NTFY_TOKEN",
        },
        "webhook": {
            "enabled": True,
            "url": "https://alerts.example/hook/FAKE_HOOK_KEY",
            "auth_header": "Bearer FAKE_AUTH_HEADER",
        },
        "termux_local": {"enabled": True},
    }
    redacted = redact_channels(config)
    serialized = json.dumps(redacted)
    for secret in (
        "TEST_TG_TOKEN_PLACEHOLDER",
        "12345678",
        "FAKE_WEBHOOK_TOKEN",
        "homelab-test-topic",
        "FAKE_NTFY_TOKEN",
        "FAKE_HOOK_KEY",
        "FAKE_AUTH_HEADER",
    ):
        assert secret not in serialized
    for name in ("telegram", "discord", "ntfy", "webhook", "termux_local"):
        assert set(redacted[name]) == {"enabled", "configured", "masked_target"}
        assert redacted[name]["configured"] is True

    notifier = Notifier(
        config,
        client_factory=lambda: httpx.AsyncClient(transport=httpx.MockTransport(handler)),
        command_runner=runner,
    )
    result = asyncio.run(
        notifier.notify(
            "Battery Guard test message",
            event="battery_guard",
            tier="tier1_shed",
            battery_percent=55.0,
            timestamp_utc="2026-01-01T00:00:00Z",
        )
    )
    assert len(requests) == 4
    by_host = {request.url.host: request for request in requests}
    assert by_host["api.telegram.org"].url.path == "/botTEST_TG_TOKEN_PLACEHOLDER/sendMessage"
    assert json.loads(by_host["api.telegram.org"].content) == {
        "chat_id": "12345678",
        "text": "Battery Guard test message",
    }
    assert json.loads(by_host["discord.example"].content) == {"content": "Battery Guard test message"}
    assert str(by_host["ntfy.example"].url) == "https://ntfy.example/homelab-test-topic"
    assert by_host["ntfy.example"].headers["authorization"] == "Bearer FAKE_NTFY_TOKEN"
    webhook_body = json.loads(by_host["alerts.example"].content)
    assert webhook_body == {
        "event": "battery_guard",
        "tier": "tier1_shed",
        "battery_percent": 55.0,
        "message": "Battery Guard test message",
        "timestamp_utc": "2026-01-01T00:00:00Z",
    }
    assert by_host["alerts.example"].headers["authorization"] == "Bearer FAKE_AUTH_HEADER"
    assert len(commands) == 1
    cmd = commands[0]
    assert cmd[:2] == ["termux-notification", "--id"]
    assert "homelab-battery-guard" in cmd
    assert "--priority" in cmd and "high" in cmd
    assert "--title" in cmd and "--content" in cmd
    assert all(item["sent"] is True for item in result.values())

    # All external channels are disabled by default and no network client is created.
    default_notifier = Notifier()
    redacted_default = redact_channels(default_notifier.config)
    assert redacted_default["telegram"]["enabled"] is False
    assert redacted_default["discord"]["enabled"] is False
    assert redacted_default["ntfy"]["enabled"] is False
    assert redacted_default["webhook"]["enabled"] is False
    assert redacted_default["termux_local"]["enabled"] is True


def test_battery_guard_three_tiers_lock_resume_poweroff_and_simulate(tmp_path):
    from battery_guard import BatteryGuard

    class FakeNotifier:
        def __init__(self) -> None:
            self.calls: list[dict] = []

        async def notify(self, message, **kwargs):
            self.calls.append({"message": message, **kwargs})
            return {"termux_local": {"enabled": True, "sent": True, "detail": "sent"}}

    data_dir = tmp_path / "data"
    notifier = FakeNotifier()
    poweroff_calls: list[list[str]] = []

    def failing_poweroff(cmd, timeout=3.0):
        poweroff_calls.append(list(cmd))
        return SimpleNamespace(returncode=1, stdout="", stderr="permission denied")

    guard = BatteryGuard(
        data_dir,
        env={},
        notifier=notifier,
        command_runner=failing_poweroff,
        now_fn=lambda: 1_700_000_000.0,
    )
    assert (data_dir / "battery_guard_config.json").exists()
    assert (data_dir / "battery_guard_secrets.json").exists()
    assert (data_dir / "battery_guard_state.json").exists()
    assert (data_dir / "battery_guard.action").read_text(encoding="utf-8").strip() == "normal"
    assert (data_dir / "battery_guard_config.json").read_text(encoding="utf-8").find("TELEGRAM") == -1

    normal = guard.evaluate(70.0, "UNPLUGGED", "DISCHARGING")
    assert normal["current_tier"] == "normal"
    assert normal["action"] == "normal"
    assert normal["manual_start_required"] is False

    tier1 = guard.evaluate(60.0, "UNPLUGGED", "DISCHARGING")
    assert tier1["current_tier"] == "tier1_shed"
    assert tier1["action"] == "shed_non_essential"
    assert tier1["manual_start_required"] is False
    assert (data_dir / "battery_guard.action").read_text(encoding="utf-8").strip() == "shed_non_essential"
    assert len(notifier.calls) == 1
    # Same tier does not spam another alert.
    guard.evaluate(58.0, "UNPLUGGED", "DISCHARGING")
    assert len(notifier.calls) == 1

    # Plugged in while in tier1 auto-restores normal.
    restored = guard.evaluate(90.0, "PLUGGED_AC", "CHARGING")
    assert restored["current_tier"] == "normal"
    assert restored["action"] == "normal"

    tier2 = guard.evaluate(45.0, "UNPLUGGED", "DISCHARGING")
    assert tier2["current_tier"] == "tier2_stop_all"
    assert tier2["action"] == "stop_all"
    assert tier2["manual_start_required"] is True
    assert (data_dir / "battery_guard.action").read_text(encoding="utf-8").strip() == "stop_all"
    assert len(notifier.calls) == 2

    # Manual lock stays locked even after charging back up.
    locked = guard.evaluate(95.0, "PLUGGED_AC", "CHARGING")
    assert locked["current_tier"] == "tier2_stop_all"
    assert locked["manual_start_required"] is True
    assert locked["action"] == "stop_all"

    resumed = guard.resume()
    assert resumed["manual_start_required"] is False
    assert resumed["action"] == "normal"
    assert resumed["current_tier"] == "normal"
    assert (data_dir / "battery_guard.action").read_text(encoding="utf-8").strip() == "normal"

    tier3 = guard.evaluate(38.0, "UNPLUGGED", "DISCHARGING")
    assert tier3["current_tier"] == "tier3_shutdown"
    assert tier3["action"] == "shutdown_phone"
    assert tier3["manual_start_required"] is True
    assert tier3["poweroff_attempted"] is True
    assert tier3["poweroff_result"] == "denied_staying_idle_all_services_off"
    assert poweroff_calls
    assert any(call[0] == "svc" for call in poweroff_calls)
    assert notifier.calls[-1]["tier"] == "tier3_shutdown"
    assert "SOS" in notifier.calls[-1]["message"]
    assert (data_dir / "battery_guard.action").read_text(encoding="utf-8").strip() == "shutdown_phone"

    # Resume resets lock; simulate dry-run never mutates files or sends alerts.
    guard.resume()
    before_state = (data_dir / "battery_guard_state.json").read_text(encoding="utf-8")
    before_action = (data_dir / "battery_guard.action").read_text(encoding="utf-8")
    calls_before = len(notifier.calls)
    simulated = guard.simulate(35.0, "UNPLUGGED", "DISCHARGING", dry_run=True)
    assert simulated["current_tier"] == "tier3_shutdown"
    assert simulated["action"] == "shutdown_phone"
    assert simulated["manual_start_required"] is True
    assert simulated["dry_run"] is True
    assert (data_dir / "battery_guard_state.json").read_text(encoding="utf-8") == before_state
    assert (data_dir / "battery_guard.action").read_text(encoding="utf-8") == before_action
    assert len(notifier.calls) == calls_before

    # Recent events are capped at 30 and secrets stay out of state/config responses.
    for pct in range(70, 40, -1):
        guard.evaluate(float(pct), "UNPLUGGED", "DISCHARGING")
    status = guard.status()
    assert len(status["recent_events"]) <= 30
    assert "TEST_TG_TOKEN_PLACEHOLDER" not in json.dumps(status)
    assert status["channels"]["termux_local"]["enabled"] is True


def test_battery_guard_endpoints_auth_simulate_config_and_telemetry(tmp_path):
    settings = make_settings(tmp_path)
    client, app = make_client(tmp_path, settings=settings)

    status_resp = client.get("/api/system/battery-guard")
    assert status_resp.status_code == 200
    body = status_resp.json()
    assert body["current_tier"] == "normal"
    assert body["action"] == "normal"
    assert body["manual_start_required"] is False
    assert body["channels"]["telegram"]["enabled"] is False
    assert body["channels"]["termux_local"]["enabled"] is True

    openapi = client.get("/openapi.json").json()
    expected = {
        ("/api/system/battery-guard", "get"): "get_battery_guard_status",
        ("/api/system/battery-guard/config", "put"): "update_battery_guard_config",
        ("/api/system/battery-guard/test-notify", "post"): "test_battery_guard_notification",
        ("/api/system/battery-guard/simulate", "post"): "simulate_battery_guard",
        ("/api/system/battery-guard/resume", "post"): "resume_from_battery_guard",
    }
    for (path, method), op_id in expected.items():
        op = openapi["paths"][path][method]
        assert op["operationId"] == op_id
        assert op["summary"] and op["description"] and op["tags"]

    for method, path, payload in (
        ("PUT", "/api/system/battery-guard/config", {"enabled": True}),
        ("POST", "/api/system/battery-guard/test-notify", None),
        ("POST", "/api/system/battery-guard/simulate", {"percentage": 55.0}),
        ("POST", "/api/system/battery-guard/resume", None),
    ):
        if payload is None:
            resp = client.request(method, path)
        else:
            resp = client.request(method, path, json=payload)
        assert resp.status_code == 401, (method, path)
        assert resp.json()["error"]["code"] == "unauthorized"

    updated = client.put(
        "/api/system/battery-guard/config",
        json={
            "tier1_shed_percent": 70,
            "tier2_stop_all_percent": 55,
            "tier3_shutdown_percent": 45,
            "channels": {
                "telegram": {
                    "enabled": True,
                    "bot_token": "TEST_BOT_TOKEN_PLACEHOLDER",
                    "chat_id": "999999",
                }
            },
        },
        headers=AUTH,
    )
    assert updated.status_code == 200
    updated_body = updated.json()
    assert updated_body["tier1_shed_percent"] == 70.0
    assert updated_body["channels"]["telegram"]["enabled"] is True
    assert updated_body["channels"]["telegram"]["configured"] is True
    assert "TEST_BOT_TOKEN_PLACEHOLDER" not in updated.text
    assert "999999" not in updated.text

    sim = client.post(
        "/api/system/battery-guard/simulate",
        json={"percentage": 50.0, "plugged": "UNPLUGGED", "status": "DISCHARGING"},
        headers=AUTH,
    )
    assert sim.status_code == 200
    sim_body = sim.json()
    assert sim_body["dry_run"] is True
    assert sim_body["current_tier"] == "tier2_stop_all"
    assert sim_body["action"] == "stop_all"
    assert sim_body["manual_start_required"] is True
    # Dry run did not change persisted status.
    assert client.get("/api/system/battery-guard").json()["current_tier"] == "normal"

    applied = client.post(
        "/api/system/battery-guard/simulate",
        json={
            "percentage": 50.0,
            "plugged": "UNPLUGGED",
            "status": "DISCHARGING",
            "dry_run": False,
        },
        headers=AUTH,
    )
    assert applied.status_code == 200
    assert applied.json()["current_tier"] == "tier2_stop_all"
    assert client.get("/api/system/battery-guard").json()["manual_start_required"] is True

    resumed = client.post("/api/system/battery-guard/resume", headers=AUTH)
    assert resumed.status_code == 200
    assert resumed.json()["manual_start_required"] is False
    assert resumed.json()["action"] == "normal"

    # Test notify endpoint is deterministic and returns redacted channels.
    # Use the real guard with a recording notifier to avoid any external command.
    class RecordingNotifier:
        def __init__(self) -> None:
            self.calls: list[str] = []

        async def notify(self, message, **kwargs):
            self.calls.append(message)
            return {"termux_local": {"enabled": True, "sent": True, "detail": "sent"}}

    recording = RecordingNotifier()
    app.state.battery_guard._notifier = recording
    test_notify = client.post("/api/system/battery-guard/test-notify", headers=AUTH)
    assert test_notify.status_code == 200
    assert test_notify.json()["sent"] is True
    assert recording.calls

    telemetry = client.get("/api/system/telemetry").json()
    assert telemetry["battery_guard"] is not None
    assert telemetry["battery_guard"]["current_tier"] == "normal"
    assert "TEST_BOT_TOKEN_PLACEHOLDER" not in json.dumps(telemetry)
