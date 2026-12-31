"""Thorough tests for the isolated net-monitor Service."""

from __future__ import annotations

import asyncio
import json
import os
import sqlite3
import sys
import tempfile
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace

import httpx
import pytest
from fastapi.testclient import TestClient

_BOOT_DIR = tempfile.mkdtemp(prefix="net-monitor-test-")
os.environ.setdefault("DATA_DIR", str(Path(_BOOT_DIR) / "data"))
os.environ.setdefault("API_BEARER_TOKEN", "test-secret-token-12345")

SERVICE_DIR = Path(__file__).resolve().parents[1]
if str(SERVICE_DIR) not in sys.path:
    sys.path.insert(0, str(SERVICE_DIR))
for _local_module in ("app", "network", "store"):
    sys.modules.pop(_local_module, None)

import app as app_module  # noqa: E402
from network import (  # noqa: E402
    ConnectivityBlackbox,
    build_wifi_qr_payload,
    build_wol_packet,
    derive_subnet,
    escape_wifi_qr,
    generate_wifi_qr_svg,
    get_lan_ip,
    is_placeholder_wifi_value,
    normalize_mac,
    parse_ifconfig_lan_ip,
    parse_nmap_greppable,
    parse_termux_wifi_connectioninfo,
    redact_wifi_uri,
    run_http_speedtest,
    run_lan_sweep,
    summarize_samples,
    udp_route_lan_ip,
    wan_status_from_latest,
)
from store import NetworkStore  # noqa: E402

TOKEN = "test-secret-token-12345"
AUTH = {"Authorization": f"Bearer {TOKEN}"}


def epoch(y: int, m: int, d: int, hh: int = 0, mm: int = 0, ss: int = 0) -> float:
    return datetime(y, m, d, hh, mm, ss, tzinfo=timezone.utc).timestamp()


def make_settings(tmp_path: Path, **overrides) -> app_module.Settings:
    values = dict(
        data_dir=tmp_path / "data",
        api_bearer_token=TOKEN,
        allow_insecure_dev_token=False,
        wan_ping_targets=["192.0.2.1", "192.0.2.2"],
        wan_ping_interval_seconds=45.0,
        lan_sweep_subnet="192.0.2.0/29",
        lan_sweep_interval_seconds=240.0,
        lan_sweep_min_interval_seconds=10.0,
        speedtest_cooldown_seconds=300.0,
        speedtest_download_url="http://192.0.2.50/speedtest.bin",
        home_wifi_ssid="Test Home Net",
        home_wifi_password="test-wifi-pass-123",
        home_wifi_security="WPA",
        main_pc_mac="AA:BB:CC:DD:EE:FF",
        main_pc_wol_broadcast="192.0.2.255",
        main_pc_wol_port=9,
        sys_monitor_url="",
    )
    values.update(overrides)
    return app_module.Settings(**values)


def make_client(tmp_path, *, settings=None, store=None, **kwargs):
    cfg = settings or make_settings(tmp_path)
    kwargs.setdefault("background_tasks", False)
    app = app_module.create_app(cfg, store=store, **kwargs)
    return TestClient(app), app


# ---------------------------------------------------------------------------
# Static ADR-0004 compliance check (no forbidden netlink literals)
# ---------------------------------------------------------------------------

def test_no_forbidden_netlink_literals_in_service_sources():
    forbidden = [
        "ip" + " " + "addr",
        "ip" + " " + "neigh",
        "/proc" + "/net/" + "arp",
    ]
    skipped_dirs = {"__pycache__", ".pytest_cache", "data", "logs", "caches"}
    offenders: list[str] = []
    scanned = 0
    for path in SERVICE_DIR.rglob("*"):
        if not path.is_file():
            continue
        if any(part in skipped_dirs for part in path.parts):
            continue
        if path.suffix in {".pyc", ".db", ".db-wal", ".db-shm"}:
            continue
        try:
            text = path.read_text(encoding="utf-8")
        except (UnicodeDecodeError, OSError):
            continue
        scanned += 1
        lowered = text.lower()
        for literal in forbidden:
            if literal in lowered:
                offenders.append(f"{path.relative_to(SERVICE_DIR)}: {literal}")
    assert scanned >= 6
    assert offenders == []

    # Also verify the source never spawns those forbidden tool invocations.
    network_source = (SERVICE_DIR / "network.py").read_text(encoding="utf-8")
    assert forbidden[0] not in network_source.lower()
    assert forbidden[1] not in network_source.lower()
    assert forbidden[2] not in network_source.lower()


# ---------------------------------------------------------------------------
# Health, OpenAPI, security headers & auth
# ---------------------------------------------------------------------------

def test_health_openapi_operation_ids_and_security_headers(tmp_path):
    client, _app = make_client(tmp_path)
    health = client.get("/health")
    assert health.status_code == 200
    body = health.json()
    assert body["service"] == "net-monitor"
    assert body["status"] == "ok"
    assert body["version"] == "1.0.0"
    assert body["timestamp_utc"].endswith("Z")
    assert health.headers["x-content-type-options"] == "nosniff"
    assert health.headers["cache-control"] == "no-store"

    summary = client.get("/api/network/summary")
    assert summary.status_code == 200
    assert summary.headers["x-content-type-options"] == "nosniff"
    assert summary.headers["cache-control"] == "no-store"

    openapi = client.get("/openapi.json").json()
    assert openapi["openapi"] == "3.1.0"
    expected = [
        ("/health", "get", "net_monitor_health"),
        ("/api/network/summary", "get", "get_network_summary"),
        ("/api/network/blackbox", "get", "get_connectivity_blackbox"),
        ("/api/network/lan-sweep", "get", "get_lan_sweep"),
        ("/api/network/lan-sweep/run", "post", "trigger_lan_sweep"),
        ("/api/network/speedtest", "post", "run_speedtest"),
        ("/api/wifi/qr", "get", "get_home_wifi_qr"),
        ("/api/wol/main-pc", "post", "wake_main_pc"),
    ]
    for path, method, operation_id in expected:
        operation = openapi["paths"][path][method]
        assert operation["operationId"] == operation_id
        assert operation["summary"]
        assert operation["description"]
        assert operation["tags"]

    missing = client.get("/api/unknown")
    assert missing.status_code == 404
    assert missing.json()["error"]["code"] == "not_found"


def test_bearer_auth_401_503_and_dev_override(tmp_path):
    client, _app = make_client(tmp_path)

    no_auth = client.post("/api/network/speedtest")
    assert no_auth.status_code == 401
    assert no_auth.json()["error"]["code"] == "unauthorized"
    assert no_auth.headers["x-content-type-options"] == "nosniff"
    assert no_auth.headers["cache-control"] == "no-store"
    assert TOKEN not in no_auth.text

    wrong = client.post("/api/wol/main-pc", headers={"Authorization": "Bearer nope"})
    assert wrong.status_code == 401
    assert wrong.json()["error"]["code"] == "unauthorized"

    # Read-only GET endpoints are open.
    assert client.get("/api/network/summary").status_code == 200
    assert client.get("/api/network/blackbox").status_code == 200
    assert client.get("/api/network/lan-sweep").status_code == 200
    assert client.get("/api/wifi/qr").status_code == 200

    for bad_token in ("", "CHANGE_ME_GENERATE_32_BYTE_RANDOM_TOKEN"):
        settings = make_settings(tmp_path, api_bearer_token=bad_token)
        c, _ = make_client(tmp_path, settings=settings)
        resp = c.post("/api/wol/main-pc")
        assert resp.status_code == 503
        assert resp.json()["error"]["code"] == "auth_not_configured"

    insecure = make_settings(
        tmp_path,
        api_bearer_token="CHANGE_ME_GENERATE_32_BYTE_RANDOM_TOKEN",
        allow_insecure_dev_token=True,
        main_pc_mac="AA:BB:CC:DD:EE:FF",
    )
    captured = []
    c2, _ = make_client(
        tmp_path,
        settings=insecure,
        wol_sender=lambda packet, broadcast, port: captured.append((packet, broadcast, port)),
    )
    assert c2.post("/api/wol/main-pc").status_code == 200
    assert len(captured) == 1


# ---------------------------------------------------------------------------
# Non-netlink LAN IP lookup
# ---------------------------------------------------------------------------

def test_get_lan_ip_udp_route_primary_and_fallbacks():
    commands: list[list[str]] = []

    def runner(cmd, timeout=2.0):
        commands.append(list(cmd))
        if cmd[0] == "termux-wifi-connectioninfo":
            return SimpleNamespace(returncode=0, stdout=json.dumps({"ip": "192.0.2.11"}))
        if cmd[0] == "ifconfig":
            return SimpleNamespace(
                returncode=0,
                stdout=(
                    "lo: flags=73<UP> mtu 65536\n"
                    "        inet 127.0.0.1 netmask 255.0.0.0\n"
                    "wlan0: flags=4163<UP> mtu 1500\n"
                    "        inet 192.0.2.12 netmask 255.255.255.0 broadcast 192.0.2.255\n"
                ),
            )
        return SimpleNamespace(returncode=1, stdout="")

    # 1) UDP route check succeeds and no commands are invoked.
    assert get_lan_ip(udp_probe=lambda: "192.0.2.10", command_runner=runner) == "192.0.2.10"
    assert commands == []

    # 2) UDP route fails -> termux-wifi-connectioninfo JSON parser.
    def udp_fail():
        raise OSError("no route")

    assert get_lan_ip(udp_probe=udp_fail, command_runner=runner) == "192.0.2.11"
    assert commands[0] == ["termux-wifi-connectioninfo"]

    # 3) termux-wifi-connectioninfo fails -> ifconfig regex parser.
    def ifconfig_only(cmd, timeout=2.0):
        commands.append(list(cmd))
        if cmd[0] == "termux-wifi-connectioninfo":
            return SimpleNamespace(returncode=1, stdout="")
        if cmd[0] == "ifconfig":
            return SimpleNamespace(
                returncode=0,
                stdout="eth0: inet 192.0.2.13 netmask 255.255.255.0\n",
            )
        return SimpleNamespace(returncode=1, stdout="")

    assert get_lan_ip(udp_probe=lambda: "127.0.0.1", command_runner=ifconfig_only) == "192.0.2.13"

    # All methods failing returns None.
    assert get_lan_ip(
        udp_probe=lambda: None,
        command_runner=lambda cmd, timeout=2.0: SimpleNamespace(returncode=1, stdout=""),
    ) is None

    assert parse_termux_wifi_connectioninfo('{"ip": "192.0.2.44"}') == "192.0.2.44"
    assert parse_termux_wifi_connectioninfo('{"ip_address": "10.0.0.5"}') == "10.0.0.5"
    assert parse_termux_wifi_connectioninfo("not-json") is None
    assert parse_ifconfig_lan_ip("inet addr:192.0.2.21 Bcast:192.0.2.255") == "192.0.2.21"
    assert parse_ifconfig_lan_ip("inet 127.0.0.1 netmask 255.0.0.0") is None


def test_udp_route_lan_ip_socket_behavior(monkeypatch):
    class FakeSocket:
        def __init__(self):
            self.connected = None
            self.closed = False

        def settimeout(self, value):
            pass

        def connect(self, address):
            self.connected = address

        def getsockname(self):
            return ("192.0.2.33", 55555)

        def close(self):
            self.closed = True

    fake = FakeSocket()
    monkeypatch.setattr("network.socket.socket", lambda *a, **k: fake)
    assert udp_route_lan_ip() == "192.0.2.33"
    assert fake.connected == ("8.8.8.8", 53)
    assert fake.closed is True

    class FailingSocket(FakeSocket):
        def connect(self, address):
            raise OSError("network unreachable")

    monkeypatch.setattr("network.socket.socket", lambda *a, **k: FailingSocket())
    assert udp_route_lan_ip() is None


def test_derive_subnet():
    assert derive_subnet("192.0.2.55", "") == "192.0.2.0/24"
    assert derive_subnet("192.0.2.55", None) == "192.0.2.0/24"
    assert derive_subnet("192.0.2.55", "192.0.2.0/29") == "192.0.2.0/29"
    assert derive_subnet(None, "192.0.2.0/29") == "192.0.2.0/29"
    assert derive_subnet("not-an-ip", "") is None
    assert derive_subnet(None, "") is None
    assert derive_subnet("192.0.2.55", "not-a-subnet") is None


# ---------------------------------------------------------------------------
# Connectivity Blackbox
# ---------------------------------------------------------------------------

def test_blackbox_stats_helpers():
    samples = [
        {"online": True, "latency_ms": 10.0},
        {"online": True, "latency_ms": 20.0},
        {"online": False, "latency_ms": None},
    ]
    summary = summarize_samples(samples)
    assert summary["sample_count"] == 3
    assert summary["successful_samples"] == 2
    assert summary["failed_samples"] == 1
    assert summary["average_latency_ms"] == 15.0
    assert summary["uptime_percent"] == 66.67
    assert summary["packet_loss_percent"] == 33.33

    assert wan_status_from_latest([]) == "offline"
    assert wan_status_from_latest([{"online": True}, {"online": True}]) == "online"
    assert wan_status_from_latest([{"online": True}, {"online": False}]) == "degraded"
    assert wan_status_from_latest([{"online": False}, {"online": False}]) == "offline"


def test_blackbox_outage_start_end_duration_and_uptime_api(tmp_path):
    now = [epoch(2026, 1, 1, 12, 0)]
    responses = {"192.0.2.1": (True, 10.0), "192.0.2.2": (True, 20.0)}

    def fake_probe(target, timeout=1.0):
        return responses[target]

    settings = make_settings(tmp_path)
    client, app = make_client(tmp_path, settings=settings, probe_fn=fake_probe, now_fn=lambda: now[0])
    store: NetworkStore = app.state.store

    # Old sample 48h ago should be excluded from the 24h window but included in 72h.
    store.record_wan_round(
        now[0] - 48 * 3600,
        [
            {"target": "192.0.2.1", "online": True, "latency_ms": 5.0},
            {"target": "192.0.2.2", "online": True, "latency_ms": 5.0},
        ],
    )

    # Round 1: both targets online.
    asyncio.run(app.state.blackbox.collect_once())
    # Round 2 (+60s): target 1 fails, target 2 online -> degraded; outage opens.
    now[0] += 60.0
    responses["192.0.2.1"] = (False, None)
    responses["192.0.2.2"] = (True, 25.0)
    asyncio.run(app.state.blackbox.collect_once())

    # At +90s the outage is still ongoing; query should show duration growing.
    query_now = now[0] + 30.0
    now[0] = query_now
    status = client.get("/api/network/blackbox?hours=24").json()
    assert status["window_hours"] == 24
    assert status["wan_status"] == "degraded"
    assert len(status["outages"]) == 1
    ongoing = status["outages"][0]
    assert ongoing["target"] == "192.0.2.1"
    assert ongoing["started_at_utc"] == "2026-01-01T12:01:00Z"
    assert ongoing["ended_at_utc"] is None
    assert ongoing["ongoing"] is True
    assert ongoing["duration_seconds"] == pytest.approx(30.0)
    assert status["stats"]["sample_count"] == 4
    assert status["stats"]["successful_samples"] == 3
    assert status["stats"]["failed_samples"] == 1
    assert status["stats"]["uptime_percent"] == 75.0
    assert status["stats"]["packet_loss_percent"] == 25.0
    assert status["stats"]["average_latency_ms"] == pytest.approx(18.33)
    assert status["total_outages"] == 1

    # Round 3 (+60s from round 2 timestamp): both online -> outage closes with exact duration.
    now[0] = epoch(2026, 1, 1, 12, 2, 0)
    responses["192.0.2.1"] = (True, 30.0)
    responses["192.0.2.2"] = (True, 40.0)
    asyncio.run(app.state.blackbox.collect_once())

    final = client.get("/api/network/blackbox?hours=24").json()
    assert final["wan_status"] == "online"
    assert final["stats"]["sample_count"] == 6
    assert final["stats"]["successful_samples"] == 5
    assert final["stats"]["failed_samples"] == 1
    assert final["stats"]["average_latency_ms"] == pytest.approx(25.0)
    assert final["total_outages"] == 1
    closed = final["outages"][0]
    assert closed["started_at_utc"] == "2026-01-01T12:01:00Z"
    assert closed["ended_at_utc"] == "2026-01-01T12:02:00Z"
    assert closed["duration_seconds"] == pytest.approx(60.0)
    assert closed["ongoing"] is False

    wider = client.get("/api/network/blackbox?hours=72").json()
    assert wider["stats"]["sample_count"] == 8
    assert len(wider["samples"]) == 8
    assert all(sample["timestamp_utc"].endswith("Z") for sample in final["samples"])
    assert final["samples"][0]["timestamp_utc"] == "2026-01-01T12:00:00Z"
    assert final["samples"][0]["target"] == "192.0.2.1"
    assert final["samples"][0]["online"] is True
    assert final["samples"][0]["latency_ms"] == 10.0

    # Persistence and WAL mode.
    db_path = settings.data_dir / "network.db"
    assert db_path.exists()
    conn = sqlite3.connect(str(db_path))
    try:
        assert conn.execute("PRAGMA journal_mode;").fetchone()[0].lower() == "wal"
        tables = {row[0] for row in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        assert {"wan_samples", "outages", "lan_sweeps", "speedtests"} <= tables
        assert conn.execute("SELECT COUNT(*) FROM outages").fetchone()[0] == 1
    finally:
        conn.close()

    # Validation of hours query.
    assert client.get("/api/network/blackbox?hours=0").status_code == 422
    assert client.get("/api/network/blackbox?hours=721").status_code == 422


def test_blackbox_ongoing_outage_new_after_recovery_and_failure_samples(tmp_path):
    now = epoch(2026, 1, 2, 0, 0)
    store = NetworkStore(tmp_path / "data" / "network.db")
    sequence = iter(
        [
            [(False, None)],
            [(False, None)],
            [(True, 12.0)],
            [(False, None)],
        ]
    )

    def fake_probe(target, timeout=1.0):
        result = next(sequence)
        if isinstance(result, Exception):
            raise result
        return result[0]

    blackbox = ConnectivityBlackbox(store, ["192.0.2.9"], probe_fn=fake_probe)
    asyncio.run(blackbox.collect_once(now=now))
    asyncio.run(blackbox.collect_once(now=now + 30))
    outages = store.list_outages(now=now + 45)
    assert len(outages) == 1
    assert outages[0]["started_at_utc"] == now
    assert outages[0]["ended_at_utc"] is None
    assert outages[0]["duration_seconds"] == pytest.approx(45.0)

    asyncio.run(blackbox.collect_once(now=now + 90))
    outages = store.list_outages(now=now + 100)
    assert len(outages) == 1
    assert outages[0]["ended_at_utc"] == now + 90
    assert outages[0]["duration_seconds"] == pytest.approx(90.0)
    assert outages[0]["ongoing"] is False

    asyncio.run(blackbox.collect_once(now=now + 120))
    outages = store.list_outages(now=now + 150)
    assert len(outages) == 2
    assert outages[1]["started_at_utc"] == now + 120
    assert outages[1]["ongoing"] is True
    assert outages[1]["duration_seconds"] == pytest.approx(30.0)


# ---------------------------------------------------------------------------
# LAN Sweep
# ---------------------------------------------------------------------------

def test_run_lan_sweep_nmap_and_async_probe():
    nmap_output = (
        "Host: 192.0.2.2 () Status: Up\n"
        "Host: 192.0.2.1 () Status: Up\n"
        "Host: 192.0.2.3 () Status: Down\n"
    )
    nmap_result = asyncio.run(
        run_lan_sweep(
            "192.0.2.0/29",
            nmap_runner=lambda cmd: SimpleNamespace(returncode=0, stdout=nmap_output),
            now_fn=lambda: 1_700_000_000.0,
        )
    )
    assert nmap_result["method"] == "nmap"
    assert nmap_result["subnet"] == "192.0.2.0/29"
    assert nmap_result["active_ips"] == ["192.0.2.1", "192.0.2.2"]
    assert nmap_result["device_count"] == 2
    assert nmap_result["scanned_at_epoch"] == 1_700_000_000.0
    assert nmap_result["duration_ms"] >= 0

    assert parse_nmap_greppable(nmap_output) == ["192.0.2.1", "192.0.2.2"]

    async def fake_probe(target):
        return target in {"192.0.2.1", "192.0.2.5"}

    async_result = asyncio.run(
        run_lan_sweep(
            "192.0.2.0/29",
            use_nmap=False,
            host_probe=fake_probe,
            now_fn=lambda: 1_700_000_100.0,
        )
    )
    assert async_result["method"] == "async_probe"
    assert async_result["subnet"] == "192.0.2.0/29"
    assert async_result["active_ips"] == ["192.0.2.1", "192.0.2.5"]
    assert async_result["device_count"] == 2
    assert async_result["scanned_hosts"] == 6
    assert async_result["scanned_at_epoch"] == 1_700_000_100.0

    # If nmap runner fails, falls back to async probe.
    fallback = asyncio.run(
        run_lan_sweep(
            "192.0.2.0/30",
            nmap_runner=lambda cmd: SimpleNamespace(returncode=1, stdout=""),
            host_probe=lambda target: target == "192.0.2.1",
        )
    )
    assert fallback["method"] == "async_probe"
    assert fallback["active_ips"] == ["192.0.2.1"]

    with pytest.raises(ValueError):
        asyncio.run(run_lan_sweep("not-a-subnet"))


def test_lan_sweep_api_storage_rate_limit_and_thermal_guard(tmp_path):
    now = [epoch(2026, 1, 3, 10, 0)]
    sweep_calls = []

    async def fake_sweep(subnet, moment):
        sweep_calls.append((subnet, moment))
        return {
            "scanned_at_epoch": moment,
            "subnet": subnet,
            "method": "async_probe",
            "active_ips": ["192.0.2.5", "192.0.2.1"],
            "device_count": 2,
            "scanned_hosts": 6,
            "duration_ms": 4.5,
        }

    settings = make_settings(
        tmp_path,
        lan_sweep_subnet="",
        lan_sweep_min_interval_seconds=10.0,
    )
    client, app = make_client(
        tmp_path,
        settings=settings,
        lan_ip_provider=lambda: "192.0.2.10",
        lan_sweep_runner=fake_sweep,
        now_fn=lambda: now[0],
    )

    # No sweep yet.
    empty = client.get("/api/network/lan-sweep").json()
    assert empty["available"] is False
    assert empty["device_count"] == 0
    assert empty["active_ips"] == []
    assert empty["timestamp_utc"] is None

    assert client.post("/api/network/lan-sweep/run").status_code == 401

    first = client.post("/api/network/lan-sweep/run", headers=AUTH)
    assert first.status_code == 200
    body = first.json()
    assert body["available"] is True
    assert body["timestamp_utc"] == "2026-01-03T10:00:00Z"
    assert body["subnet"] == "192.0.2.0/24"
    assert body["method"] == "async_probe"
    assert body["device_count"] == 2
    assert body["active_ips"] == ["192.0.2.1", "192.0.2.5"]
    assert body["duration_ms"] == 4.5
    assert sweep_calls == [("192.0.2.0/24", now[0])]

    # Persisted for GET.
    latest = client.get("/api/network/lan-sweep").json()
    assert latest == body

    # Immediate repeat is rate-limited with 429 + retry_after_seconds.
    limited = client.post("/api/network/lan-sweep/run", headers=AUTH)
    assert limited.status_code == 429
    assert limited.json()["error"]["code"] == "lan_sweep_rate_limited"
    assert limited.json()["retry_after_seconds"] == 10
    assert limited.headers["retry-after"] == "10"
    assert len(sweep_calls) == 1

    now[0] += 4.0
    limited2 = client.post("/api/network/lan-sweep/run", headers=AUTH)
    assert limited2.status_code == 429
    assert limited2.json()["retry_after_seconds"] == 6

    # After rate limit expires, sweep runs again.
    now[0] += 7.0
    second = client.post("/api/network/lan-sweep/run", headers=AUTH)
    assert second.status_code == 200
    assert len(sweep_calls) == 2
    assert second.json()["timestamp_utc"] == "2026-01-03T10:00:11Z"

    # Thermal Guard shedding blocks on-demand sweeps with 503.
    async def thermal_shedding():
        return True

    now[0] += 100.0
    client_hot, _app = make_client(
        tmp_path,
        settings=settings,
        lan_ip_provider=lambda: "192.0.2.10",
        lan_sweep_runner=fake_sweep,
        thermal_check=thermal_shedding,
        now_fn=lambda: now[0],
    )
    blocked = client_hot.post("/api/network/lan-sweep/run", headers=AUTH)
    assert blocked.status_code == 503
    assert blocked.json()["error"]["code"] == "thermal_guard_shedding"

    # Unavailable subnet returns 503 cleanly.
    client_nosubnet, _app2 = make_client(
        tmp_path / "nosubnet",
        settings=make_settings(tmp_path / "nosubnet", lan_sweep_subnet=""),
        lan_ip_provider=lambda: None,
        lan_sweep_runner=fake_sweep,
        now_fn=lambda: now[0] + 1000.0,
    )
    no_subnet = client_nosubnet.post("/api/network/lan-sweep/run", headers=AUTH)
    assert no_subnet.status_code == 503
    assert no_subnet.json()["error"]["code"] == "lan_subnet_unavailable"


# ---------------------------------------------------------------------------
# Speedtest
# ---------------------------------------------------------------------------

def test_speedtest_cooldown_429_and_persistence(tmp_path):
    now = [epoch(2026, 1, 4, 9, 0)]
    calls = []

    async def fake_speedtest():
        calls.append(now[0])
        return {
            "download_mbps": 95.5 if len(calls) == 1 else 105.25,
            "latency_ms": 12.3 if len(calls) == 1 else 10.1,
            "source": "mock_runner",
        }

    settings = make_settings(tmp_path, speedtest_cooldown_seconds=300.0)
    client, app = make_client(
        tmp_path, settings=settings, speedtest_runner=fake_speedtest, now_fn=lambda: now[0]
    )

    assert client.post("/api/network/speedtest").status_code == 401

    first = client.post("/api/network/speedtest", headers=AUTH)
    assert first.status_code == 200
    body = first.json()
    assert body["tested_at_utc"] == "2026-01-04T09:00:00Z"
    assert body["download_mbps"] == 95.5
    assert body["latency_ms"] == 12.3
    assert body["source"] == "mock_runner"
    assert body["id"] is not None
    assert len(calls) == 1

    # Within cooldown -> HTTP 429 with retry_after_seconds.
    limited = client.post("/api/network/speedtest", headers=AUTH)
    assert limited.status_code == 429
    limited_body = limited.json()
    assert limited_body["error"]["code"] == "speedtest_cooldown"
    assert limited_body["retry_after_seconds"] == 300
    assert limited_body["error"]["retry_after_seconds"] == 300
    assert limited.headers["retry-after"] == "300"
    assert len(calls) == 1

    # 120 seconds later -> retry_after_seconds == 180.
    now[0] += 120.0
    limited2 = client.post("/api/network/speedtest", headers=AUTH)
    assert limited2.status_code == 429
    assert limited2.json()["retry_after_seconds"] == 180

    # Summary exposes last speedtest result.
    summary = client.get("/api/network/summary").json()
    assert summary["latest_speedtest"]["download_mbps"] == 95.5
    assert summary["latest_speedtest"]["latency_ms"] == 12.3
    assert summary["latest_speedtest"]["tested_at_utc"] == "2026-01-04T09:00:00Z"

    # Once cooldown expires, a new speedtest runs and replaces the latest result.
    now[0] += 181.0
    second = client.post("/api/network/speedtest", headers=AUTH)
    assert second.status_code == 200
    assert second.json()["download_mbps"] == 105.25
    assert len(calls) == 2

    # Persisted in network.db speedtests table.
    conn = sqlite3.connect(str(settings.data_dir / "network.db"))
    try:
        rows = conn.execute("SELECT download_mbps, latency_ms, source FROM speedtests ORDER BY id").fetchall()
        assert rows == [(95.5, 12.3, "mock_runner"), (105.25, 10.1, "mock_runner")]
    finally:
        conn.close()


def test_speedtest_failure_returns_502_and_does_not_store(tmp_path):
    async def broken_speedtest():
        raise RuntimeError("network down")

    client, app = make_client(
        tmp_path,
        settings=make_settings(tmp_path),
        speedtest_runner=broken_speedtest,
        now_fn=lambda: epoch(2026, 1, 4, 9, 0),
    )
    resp = client.post("/api/network/speedtest", headers=AUTH)
    assert resp.status_code == 502
    assert resp.json()["error"]["code"] == "speedtest_failed"
    assert app.state.store.get_latest_speedtest() is None


def test_run_http_speedtest_with_mock_transport():
    def handler(request: httpx.Request) -> httpx.Response:
        assert str(request.url) == "http://192.0.2.50/speedtest.bin"
        return httpx.Response(200, content=b"x" * 1000)

    def factory():
        return httpx.AsyncClient(transport=httpx.MockTransport(handler), timeout=2.0)

    result = asyncio.run(
        run_http_speedtest("http://192.0.2.50/speedtest.bin", client_factory=factory)
    )
    assert result["source"] == "http_download"
    assert result["bytes_downloaded"] == 1000
    assert result["download_mbps"] > 0
    assert result["latency_ms"] >= 0


# ---------------------------------------------------------------------------
# Home Wi-Fi QR
# ---------------------------------------------------------------------------

def test_wifi_qr_escaping_payload_and_svg():
    assert escape_wifi_qr("a;b:c,d\\e\"f") == "a\\;b\\:c\\,d\\\\e\\\"f"
    assert escape_wifi_qr(";") == "\\;"
    assert escape_wifi_qr(":") == "\\:"
    assert escape_wifi_qr(",") == "\\,"
    assert escape_wifi_qr("\\") == "\\\\"
    assert escape_wifi_qr("plain") == "plain"

    payload = build_wifi_qr_payload("Test;Net", "p:a,s\\s\"w", "WPA")
    expected = "WIFI:T:WPA;S:Test\\;Net;P:p\\:a\\,s\\\\s\\\"w;;"
    assert payload == expected

    redacted = redact_wifi_uri("Test;Net", "WPA")
    assert redacted == "WIFI:T:WPA;S:Test\\;Net;P:********;;"
    assert "p:a" not in redacted

    svg = generate_wifi_qr_svg(payload)
    assert "<svg" in svg
    assert "segno" in svg
    assert len(svg) > 200

    assert is_placeholder_wifi_value("") is True
    assert is_placeholder_wifi_value("   ") is True
    assert is_placeholder_wifi_value(None) is True
    assert is_placeholder_wifi_value("CHANGE_ME_WIFI_SSID") is True
    assert is_placeholder_wifi_value("change_me_anything") is True
    assert is_placeholder_wifi_value("Test Home Net") is False


def test_wifi_qr_endpoint_placeholder_and_configured(tmp_path):
    # Unconfigured placeholders -> configured false with guidance message.
    for ssid, password in (
        ("CHANGE_ME_WIFI_SSID", "CHANGE_ME_WIFI_PASSWORD"),
        ("", ""),
        ("Test Home Net", "CHANGE_ME_WIFI_PASSWORD"),
        ("CHANGE_ME_WIFI_SSID", "some-pass"),
    ):
        settings = make_settings(tmp_path / "bad", home_wifi_ssid=ssid, home_wifi_password=password)
        client, _app = make_client(tmp_path / "bad", settings=settings)
        data = client.get("/api/wifi/qr").json()
        assert data["configured"] is False
        assert data["svg"] is None
        assert data["wifi_uri_redacted"] is None
        assert data["ssid"] is None
        assert "not configured" in data["message"].lower()

    settings = make_settings(
        tmp_path / "good",
        home_wifi_ssid="Test;Net",
        home_wifi_password='test-pass;:,\\word"quoted',
        home_wifi_security="WPA",
    )
    client, _app = make_client(tmp_path / "good", settings=settings)
    response = client.get("/api/wifi/qr")
    assert response.status_code == 200
    body = response.json()
    assert body["configured"] is True
    assert body["ssid"] == "Test;Net"
    assert body["security"] == "WPA"
    assert "<svg" in body["svg"]
    assert body["wifi_uri_redacted"] == "WIFI:T:WPA;S:Test\\;Net;P:********;;"
    assert "********" in body["wifi_uri_redacted"]
    # Plaintext password must never leak in the JSON response or redacted URI.
    assert "test-pass" not in response.text
    assert "word" not in body["wifi_uri_redacted"]
    assert "test-pass" not in body["svg"]
    assert "test-pass" not in body["wifi_uri_redacted"]


# ---------------------------------------------------------------------------
# Main PC Wake-on-LAN
# ---------------------------------------------------------------------------

def test_wol_mac_validation_and_packet_construction():
    assert normalize_mac("aa:bb:cc:dd:ee:ff") == "AA:BB:CC:DD:EE:FF"
    assert normalize_mac("AA-BB-CC-DD-EE-FF") == "AA:BB:CC:DD:EE:FF"
    assert normalize_mac("aabbccddeeff") == "AA:BB:CC:DD:EE:FF"

    for bad in (
        "",
        "not-a-mac",
        "AA:BB:CC:DD:EE",
        "GG:BB:CC:DD:EE:FF",
        "00:00:00:00:00:00",
        "000000000000",
        "FF:FF:FF:FF:FF:FF",
    ):
        with pytest.raises(ValueError):
            normalize_mac(bad)

    packet = build_wol_packet("AA:BB:CC:DD:EE:FF")
    assert len(packet) == 102
    assert packet[:6] == b"\xff" * 6
    assert packet == b"\xff" * 6 + bytes.fromhex("AABBCCDDEEFF") * 16
    assert packet[6:12] == bytes.fromhex("AABBCCDDEEFF")
    assert packet[-6:] == bytes.fromhex("AABBCCDDEEFF")


def test_wol_endpoint_sends_packet_and_rejects_invalid_mac(tmp_path):
    captured = []

    def fake_sender(packet, broadcast, port):
        captured.append((packet, broadcast, port))

    settings = make_settings(tmp_path)
    client, _app = make_client(tmp_path, settings=settings, wol_sender=fake_sender)

    assert client.post("/api/wol/main-pc").status_code == 401

    ok = client.post("/api/wol/main-pc", headers=AUTH)
    assert ok.status_code == 200
    body = ok.json()
    assert body["sent"] is True
    assert body["mac"] == "AA:BB:CC:DD:EE:FF"
    assert body["broadcast"] == "192.0.2.255"
    assert body["port"] == 9
    assert body["packet_bytes"] == 102
    assert len(captured) == 1
    packet, broadcast, port = captured[0]
    assert len(packet) == 102
    assert packet == build_wol_packet("AA:BB:CC:DD:EE:FF")
    assert broadcast == "192.0.2.255"
    assert port == 9

    for bad_mac in ("", "00:00:00:00:00:00", "ZZ:BB:CC:DD:EE:FF", "00-00-00-00-00-00"):
        bad_settings = make_settings(tmp_path / "bad", main_pc_mac=bad_mac)
        bad_client, _app2 = make_client(
            tmp_path / "bad", settings=bad_settings, wol_sender=fake_sender
        )
        resp = bad_client.post("/api/wol/main-pc", headers=AUTH)
        assert resp.status_code == 400
        assert resp.json()["error"]["code"] == "invalid_mac"
    assert len(captured) == 1

    def failing_sender(packet, broadcast, port):
        raise OSError("broadcast blocked")

    fail_client, _app3 = make_client(
        tmp_path / "fail", settings=make_settings(tmp_path / "fail"), wol_sender=failing_sender
    )
    fail_resp = fail_client.post("/api/wol/main-pc", headers=AUTH)
    assert fail_resp.status_code == 502
    assert fail_resp.json()["error"]["code"] == "wol_send_failed"


# ---------------------------------------------------------------------------
# Network summary integration
# ---------------------------------------------------------------------------

def test_network_summary_combines_lan_wifi_wan_sweep_and_speedtest(tmp_path):
    now = [epoch(2026, 1, 5, 8, 0)]
    responses = {"192.0.2.1": (True, 14.0), "192.0.2.2": (True, 26.0)}

    async def fake_sweep(subnet, moment):
        return {
            "scanned_at_epoch": moment,
            "subnet": subnet,
            "method": "async_probe",
            "active_ips": ["192.0.2.1", "192.0.2.2"],
            "device_count": 2,
            "scanned_hosts": 254,
            "duration_ms": 3.0,
        }

    async def fake_speedtest():
        return {"download_mbps": 88.8, "latency_ms": 11.5, "source": "mock"}

    settings = make_settings(
        tmp_path,
        lan_sweep_subnet="",
        home_wifi_ssid="Test Home Net",
        home_wifi_password="test-wifi-pass-123",
        speedtest_cooldown_seconds=300.0,
    )
    client, app = make_client(
        tmp_path,
        settings=settings,
        lan_ip_provider=lambda: "192.0.2.10",
        probe_fn=lambda target, timeout=1.0: responses[target],
        lan_sweep_runner=fake_sweep,
        speedtest_runner=fake_speedtest,
        now_fn=lambda: now[0],
    )

    # Empty summary defaults.
    initial = client.get("/api/network/summary").json()
    assert initial["lan_ip"] == "192.0.2.10"
    assert initial["wifi_ssid"] == "Test Home Net"
    assert initial["wan_status"] == "offline"
    assert initial["uptime_24h_percent"] == 0.0
    assert initial["avg_latency_ms"] is None
    assert initial["packet_loss_percent"] == 0.0
    assert initial["lan_device_count"] == 0
    assert initial["latest_lan_sweep"]["available"] is False
    assert initial["latest_speedtest"] is None
    assert "test-wifi-pass-123" not in client.get("/api/network/summary").text

    # Populate Blackbox, LAN Sweep, and Speedtest.
    asyncio.run(app.state.blackbox.collect_once())
    assert client.post("/api/network/lan-sweep/run", headers=AUTH).status_code == 200
    assert client.post("/api/network/speedtest", headers=AUTH).status_code == 200

    summary = client.get("/api/network/summary").json()
    assert summary["lan_ip"] == "192.0.2.10"
    assert summary["wifi_ssid"] == "Test Home Net"
    assert summary["wan_status"] == "online"
    assert summary["uptime_24h_percent"] == 100.0
    assert summary["avg_latency_ms"] == pytest.approx(20.0)
    assert summary["packet_loss_percent"] == 0.0
    assert summary["lan_device_count"] == 2
    assert summary["latest_lan_sweep"]["available"] is True
    assert summary["latest_lan_sweep"]["subnet"] == "192.0.2.0/24"
    assert summary["latest_lan_sweep"]["active_ips"] == ["192.0.2.1", "192.0.2.2"]
    assert summary["latest_speedtest"]["download_mbps"] == 88.8
    assert summary["latest_speedtest"]["latency_ms"] == 11.5
    assert summary["timestamp_utc"] == "2026-01-05T08:00:00Z"

    # Placeholder SSID must not be exposed in summary.
    placeholder_settings = make_settings(
        tmp_path / "placeholder",
        home_wifi_ssid="CHANGE_ME_WIFI_SSID",
        lan_sweep_subnet="",
    )
    placeholder_client, _app = make_client(
        tmp_path / "placeholder",
        settings=placeholder_settings,
        lan_ip_provider=lambda: "192.0.2.10",
        now_fn=lambda: now[0],
    )
    assert placeholder_client.get("/api/network/summary").json()["wifi_ssid"] is None


def test_store_persists_across_reload(tmp_path):
    db_path = tmp_path / "data" / "network.db"
    store = NetworkStore(db_path)
    store.record_wan_round(
        1000.0,
        [
            {"target": "192.0.2.1", "online": True, "latency_ms": 9.5},
            {"target": "192.0.2.2", "online": False, "latency_ms": None},
        ],
    )
    sweep = store.insert_lan_sweep(
        {
            "scanned_at_epoch": 1000.0,
            "subnet": "192.0.2.0/29",
            "method": "nmap",
            "active_ips": ["192.0.2.2", "192.0.2.1"],
            "device_count": 2,
            "duration_ms": 5.0,
        }
    )
    assert sweep["active_ips"] == ["192.0.2.1", "192.0.2.2"]
    speed = store.insert_speedtest(
        tested_at_utc=1000.0, download_mbps=50.0, latency_ms=15.0, source="test"
    )
    assert speed["id"] is not None

    reloaded = NetworkStore(db_path)
    assert reloaded.latest_wan_round()[0]["latency_ms"] == 9.5
    assert len(reloaded.list_outages()) == 1
    assert reloaded.get_latest_lan_sweep()["method"] == "nmap"
    assert reloaded.get_latest_speedtest()["download_mbps"] == 50.0
