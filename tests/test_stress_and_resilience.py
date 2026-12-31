"""Stress, user-behavior consistency, improper-shutdown crash recovery,
and 3-tier Battery Guard verification tests for Pocket Homelab.

Spawns all 7 isolated Services as real uvicorn processes on ephemeral local
ports, executes concurrent multi-client user journeys, simulates abrupt
SIGKILL / hard process termination (improper shutdown) with stale temp files,
verifies 100% atomic persistence across cold restart, and exercises the full
<65% / <=50% / <=40% Battery Guard policy + manual-restart lockout.
"""

from __future__ import annotations

import concurrent.futures
import json
import os
import subprocess
import sys
import tempfile
import time
from pathlib import Path

import httpx
import pytest

REPO_ROOT = Path(__file__).resolve().parent.parent
TEST_TOKEN = "stress-test-bearer-token-abcdef123456"
AUTH = {"Authorization": f"Bearer {TEST_TOKEN}"}

PORTS = {
    "dashboard": 18200,
    "sys-monitor": 18201,
    "service-registry": 18202,
    "clock-service": 18203,
    "net-monitor": 18204,
    "cctv-bridge": 18205,
    "backup-sync": 18206,
}

SERVICES_ORDER = (
    "sys-monitor",
    "service-registry",
    "clock-service",
    "net-monitor",
    "cctv-bridge",
    "backup-sync",
    "dashboard",
)


def _build_env(root: Path) -> dict[str, str]:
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
            "HOME_WIFI_SSID": "StressLabNet",
            "HOME_WIFI_PASSWORD": "StressWifiPassword99",
            "SERVICE_PROBE_AUTOSTART": "true",
            "SERVICE_PROBE_INITIAL_DELAY_SECONDS": "0.5",
            "SERVICE_PROBE_INTERVAL_SECONDS": "30",
            "BATTERY_GUARD_AUTOSTART": "false",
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
    return env


def _spawn_stack(env: dict[str, str]) -> list[subprocess.Popen[bytes]]:
    procs: list[subprocess.Popen[bytes]] = []
    for svc in SERVICES_ORDER:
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
            stderr=subprocess.DEVNULL,
        )
        procs.append(proc)
    return procs


def _wait_all_ready(timeout: float = 25.0) -> None:
    deadline = time.monotonic() + timeout
    with httpx.Client(timeout=2.0) as client:
        for svc, port in PORTS.items():
            url = f"http://127.0.0.1:{port}/health"
            while time.monotonic() < deadline:
                try:
                    resp = client.get(url)
                    if resp.status_code == 200:
                        break
                except Exception:  # noqa: BLE001
                    pass
                time.sleep(0.2)
            else:
                raise RuntimeError(f"Service {svc} failed to become ready at {url}")


def _stop_stack(procs: list[subprocess.Popen[bytes]], *, hard_kill: bool = False) -> None:
    for proc in procs:
        if proc.poll() is None:
            if hard_kill:
                proc.kill()
            else:
                proc.terminate()
    for proc in procs:
        try:
            proc.wait(timeout=5)
        except subprocess.TimeoutExpired:
            proc.kill()
            proc.wait(timeout=3)


def test_concurrent_user_behavior_consistency():
    """Simulate 12 parallel users hammering reads, alarms, timers, registry CRUD & prefs."""
    with tempfile.TemporaryDirectory(prefix="homelab-stress-") as tmp:
        env = _build_env(Path(tmp))
        procs = _spawn_stack(env)
        try:
            _wait_all_ready()
            base = f"http://127.0.0.1:{PORTS['dashboard']}"

            read_paths = [
                "/api/health",
                "/api/system/telemetry",
                "/api/system/caches",
                "/api/system/battery-guard",
                "/api/display/timeout",
                "/api/registry/services",
                "/api/probes/status",
                "/api/clock/now",
                "/api/alarms",
                "/api/timers",
                "/api/network/summary",
                "/api/cameras",
                "/api/cameras/front-door/status",
                "/api/cameras/front-door/snapshot",
                "/api/cameras/front-door/diagnostics",
                "/api/backups/status",
                "/api/prefs",
            ]

            def reader_worker(worker_idx: int) -> list[str]:
                errs: list[str] = []
                with httpx.Client(base_url=base, timeout=8.0) as client:
                    for round_idx in range(3):
                        for path in read_paths:
                            resp = client.get(path)
                            if resp.status_code != 200:
                                errs.append(f"reader-{worker_idx} r{round_idx} {path} -> {resp.status_code}")
                            if resp.headers.get("x-content-type-options") != "nosniff":
                                errs.append(f"missing nosniff on {path}")
                            if TEST_TOKEN in resp.text or "StressWifiPassword99" in resp.text:
                                errs.append(f"secret leaked on {path}")
                return errs

            def alarm_timer_worker(worker_idx: int) -> list[str]:
                errs: list[str] = []
                with httpx.Client(base_url=base, timeout=8.0) as client:
                    for i in range(4):
                        a = client.post(
                            "/api/alarms",
                            json={"label": f"Stress-{worker_idx}-{i}", "hour": (6 + worker_idx) % 24, "minute": (i * 10) % 60},
                            headers=AUTH,
                        )
                        if a.status_code not in (200, 201):
                            errs.append(f"create alarm failed: {a.status_code} {a.text}")
                            continue
                        aid = a.json()["id"]
                        p = client.patch(f"/api/alarms/{aid}", json={"enabled": False}, headers=AUTH)
                        if p.status_code != 200:
                            errs.append(f"patch alarm {aid} failed: {p.status_code}")
                        d = client.delete(f"/api/alarms/{aid}", headers=AUTH)
                        if d.status_code != 200:
                            errs.append(f"delete alarm {aid} failed: {d.status_code}")

                        t = client.post(
                            "/api/timers",
                            json={"label": f"Timer-{worker_idx}-{i}", "duration_seconds": 90},
                            headers=AUTH,
                        )
                        if t.status_code not in (200, 201):
                            errs.append(f"create timer failed: {t.status_code}")
                            continue
                        tid = t.json()["id"]
                        if client.post(f"/api/timers/{tid}/pause", headers=AUTH).status_code != 200:
                            errs.append(f"pause timer {tid} failed")
                        if client.post(f"/api/timers/{tid}/resume", headers=AUTH).status_code != 200:
                            errs.append(f"resume timer {tid} failed")
                        if client.delete(f"/api/timers/{tid}", headers=AUTH).status_code != 200:
                            errs.append(f"delete timer {tid} failed")
                return errs

            def prefs_and_registry_worker(worker_idx: int) -> list[str]:
                errs: list[str] = []
                themes = ("burrow", "oled-void", "skylight-dusk")
                with httpx.Client(base_url=base, timeout=8.0) as client:
                    for i in range(3):
                        r = client.put("/api/prefs", json={"theme": themes[(worker_idx + i) % 3]}, headers=AUTH)
                        if r.status_code != 200:
                            errs.append(f"prefs put failed: {r.status_code} {r.text}")
                    svc_id = f"stress-svc-{worker_idx}"
                    c = client.post(
                        "/api/registry/services",
                        json={
                            "id": svc_id,
                            "name": f"Stress App {worker_idx}",
                            "host": "primary",
                            "cluster": "apps",
                            "probe_type": "http",
                            "probe_target": f"http://127.0.0.1:{PORTS['dashboard']}/health",
                            "open_url": f"http://127.0.0.1:{PORTS['dashboard']}",
                            "display_mode": "tap_to_open",
                            "kind": "external_service",
                        },
                        headers=AUTH,
                    )
                    if c.status_code not in (200, 201):
                        errs.append(f"registry create {svc_id} failed: {c.status_code} {c.text}")
                    else:
                        u = client.patch(
                            f"/api/registry/services/{svc_id}",
                            json={"name": f"Stress App {worker_idx} Updated"},
                            headers=AUTH,
                        )
                        if u.status_code != 200:
                            errs.append(f"registry patch {svc_id} failed: {u.status_code}")
                        rm = client.delete(f"/api/registry/services/{svc_id}", headers=AUTH)
                        if rm.status_code != 200:
                            errs.append(f"registry delete {svc_id} failed: {rm.status_code}")
                return errs

            all_errors: list[str] = []
            with concurrent.futures.ThreadPoolExecutor(max_workers=12) as pool:
                futs = []
                for idx in range(6):
                    futs.append(pool.submit(reader_worker, idx))
                for idx in range(3):
                    futs.append(pool.submit(alarm_timer_worker, idx))
                for idx in range(3):
                    futs.append(pool.submit(prefs_and_registry_worker, idx))
                for fut in concurrent.futures.as_completed(futs):
                    all_errors.extend(fut.result())

            assert all_errors == [], f"Consistency/stress errors: {all_errors[:10]}"

            # Verify final clean state (no orphan records or corrupt JSON)
            with httpx.Client(base_url=base, timeout=8.0) as client:
                assert client.get("/api/alarms").json()["count"] == 0
                assert client.get("/api/timers").json()["count"] == 0
                reg = client.get("/api/registry/services").json()
                assert all(not item["id"].startswith("stress-svc-") for item in reg["services"])
                prefs = client.get("/api/prefs").json()
                assert prefs["theme"] in {"burrow", "oled-void", "skylight-dusk"}
        finally:
            _stop_stack(procs, hard_kill=False)


def test_improper_shutdown_crash_recovery_and_autoprobes():
    """Hard-kill (SIGKILL) every service mid-flight, plant stale .tmp files, restart, and verify 100% atomic consistency."""
    with tempfile.TemporaryDirectory(prefix="homelab-crash-") as tmp:
        root = Path(tmp)
        env = _build_env(root)
        base = f"http://127.0.0.1:{PORTS['dashboard']}"

        procs = _spawn_stack(env)
        try:
            _wait_all_ready()
            with httpx.Client(base_url=base, timeout=10.0) as client:
                # 1. Verify service-registry automatic startup probing works WITHOUT calling /api/probes/run
                probed_ok = False
                for _ in range(15):
                    status = client.get("/api/probes/status").json()
                    if status.get("last_probe_at_utc") is not None:
                        probed_ok = True
                        break
                    time.sleep(0.4)
                assert probed_ok, "service-registry did not auto-probe on startup!"

                # 2. Persist state across ALL stateful services
                alarm = client.post(
                    "/api/alarms",
                    json={"label": "Survive Crash", "hour": 6, "minute": 30, "repeat_days": [0, 1, 2, 3, 4]},
                    headers=AUTH,
                ).json()
                timer = client.post(
                    "/api/timers",
                    json={"label": "Crash Countdown", "duration_seconds": 300},
                    headers=AUTH,
                ).json()
                custom_svc = client.post(
                    "/api/registry/services",
                    json={
                        "id": "crash-test-app",
                        "name": "Crash Test App",
                        "host": "primary",
                        "cluster": "apps",
                        "probe_type": "http",
                        "probe_target": f"http://127.0.0.1:{PORTS['dashboard']}/health",
                        "open_url": f"http://127.0.0.1:{PORTS['dashboard']}",
                        "display_mode": "link_and_qr",
                        "kind": "external_service",
                    },
                    headers=AUTH,
                ).json()
                assert custom_svc["id"] == "crash-test-app"

                prefs = client.put(
                    "/api/prefs",
                    json={"theme": "oled-void", "auto_dim_enabled": True, "auto_dim_level": 0.65},
                    headers=AUTH,
                ).json()
                assert prefs["theme"] == "oled-void"

                sched_resp = client.put(
                    "/api/backups/schedules/main-pc-full",
                    json={"enabled": True, "times": ["11:00", "19:00"]},
                    headers=AUTH,
                ).json()
                saved_revision = sched_resp["agent_sync_revision"]

                bg_cfg = client.put(
                    "/api/system/battery-guard/config",
                    json={"tier1_shed_percent": 65, "tier2_stop_all_percent": 50, "tier3_shutdown_percent": 40},
                    headers=AUTH,
                )
                assert bg_cfg.status_code == 200

            # 3. IMPROPER SHUTDOWN: Abruptly hard-kill every process (SIGKILL / TerminateProcess)!
            _stop_stack(procs, hard_kill=True)
            procs = []

            # Simulate interrupted mid-write partial temp files left by power loss
            (root / "data" / "registry.json.tmp.99999").write_text("{corrupt-partial", encoding="utf-8")
            (root / "data" / "dashboard_prefs.json.tmp.99999").write_text("{corrupt", encoding="utf-8")

            # 4. Cold restart all 7 services on the exact same DATA_DIR
            time.sleep(0.6)
            procs = _spawn_stack(env)
            _wait_all_ready()

            with httpx.Client(base_url=base, timeout=10.0) as client:
                # Health 6/6 online
                h = client.get("/api/health").json()
                assert h["overall"] == "ok" and h["online_count"] == 6

                # Clock alarm & running timer deadline survived hard kill!
                alarms = client.get("/api/alarms").json()["alarms"]
                assert any(a["id"] == alarm["id"] and a["label"] == "Survive Crash" for a in alarms)
                timers = client.get("/api/timers").json()["timers"]
                recovered_timer = next((t for t in timers if t["id"] == timer["id"]), None)
                assert recovered_timer is not None
                assert recovered_timer["status"] == "running"
                assert 200.0 < recovered_timer["remaining_seconds"] <= 300.0

                # Service Registry survived & ignored corrupt .tmp file
                svcs = client.get("/api/registry/services").json()["services"]
                assert any(s["id"] == "crash-test-app" for s in svcs)

                # Dashboard prefs survived
                p = client.get("/api/prefs").json()
                assert p["theme"] == "oled-void"
                assert p["auto_dim_enabled"] is True

                # Backup schedule & revision survived
                sync_state = client.get("/api/backups/agent-sync").json()
                assert sync_state["revision"] >= saved_revision
                main_pc_sched = next(s for s in sync_state["schedules"] if s["id"] == "main-pc-full")
                assert main_pc_sched["enabled"] is True
        finally:
            _stop_stack(procs, hard_kill=False)


def test_battery_guard_three_tiers_and_manual_lockout():
    """Verify exact <65% / <=50% / <=40% phone-only rules, secret redaction, and manual-restart lock."""
    with tempfile.TemporaryDirectory(prefix="homelab-battery-") as tmp:
        root = Path(tmp)
        env = _build_env(root)
        procs = _spawn_stack(env)
        try:
            _wait_all_ready()
            base = f"http://127.0.0.1:{PORTS['dashboard']}"
            with httpx.Client(base_url=base, timeout=10.0) as client:
                # 1. Default state: external channels unset/disabled, normal tier
                bg0 = client.get("/api/system/battery-guard").json()
                assert bg0["current_tier"] == "normal"
                assert bg0["manual_start_required"] is False
                assert bg0["channels"]["telegram"]["enabled"] is False
                assert bg0["channels"]["telegram"]["configured"] is False

                # 2. Configure fake Telegram token (disabled so no outbound HTTP) and verify zero secret leak
                upd = client.put(
                    "/api/system/battery-guard/config",
                    json={
                        "channels": {
                            "telegram": {
                                "enabled": False,
                                "bot_token": "123456:FAKE_SECRET_BOT_TOKEN_NEVER_LEAK",
                                "chat_id": "9988776655",
                            }
                        }
                    },
                    headers=AUTH,
                )
                assert upd.status_code == 200
                raw_get = client.get("/api/system/battery-guard").text
                assert "FAKE_SECRET_BOT_TOKEN_NEVER_LEAK" not in raw_get

                # 3. Tier 1 (<65% discharging) -> shed non-essential services, NO manual lockout yet
                s1 = client.post(
                    "/api/system/battery-guard/simulate",
                    json={"percentage": 64.0, "plugged": "UNPLUGGED", "status": "DISCHARGING", "dry_run": False},
                    headers=AUTH,
                )
                assert s1.status_code == 200
                b1 = s1.json()
                assert b1["tier"] == "tier1_shed"
                assert b1["action"] == "shed_non_essential"
                assert b1["manual_start_required"] is False
                assert (root / "data" / "battery_guard.action").read_text(encoding="utf-8").strip() == "shed_non_essential"

                # 4. Tier 2 (<=50% discharging) -> stop ALL services + manual_start_required=True
                s2 = client.post(
                    "/api/system/battery-guard/simulate",
                    json={"percentage": 50.0, "plugged": "UNPLUGGED", "status": "DISCHARGING", "dry_run": False},
                    headers=AUTH,
                )
                assert s2.status_code == 200
                b2 = s2.json()
                assert b2["tier"] == "tier2_stop_all"
                assert b2["action"] == "stop_all"
                assert b2["manual_start_required"] is True
                assert (root / "data" / "battery_guard.action").read_text(encoding="utf-8").strip() == "stop_all"

                # 5. Tier 3 (<=40% discharging) -> phone shutdown / locked idle, manual_start_required=True
                s3 = client.post(
                    "/api/system/battery-guard/simulate",
                    json={"percentage": 40.0, "plugged": "UNPLUGGED", "status": "DISCHARGING", "dry_run": False},
                    headers=AUTH,
                )
                assert s3.status_code == 200
                b3 = s3.json()
                assert b3["tier"] == "tier3_shutdown"
                assert b3["action"] == "shutdown_phone"
                assert b3["manual_start_required"] is True
                assert (root / "data" / "battery_guard.action").read_text(encoding="utf-8").strip() == "shutdown_phone"

                # 6. Plug charger back in at 85% -> MUST REMAIN LOCKED until manual start!
                s_charge = client.post(
                    "/api/system/battery-guard/simulate",
                    json={"percentage": 85.0, "plugged": "PLUGGED_AC", "status": "CHARGING", "dry_run": False},
                    headers=AUTH,
                )
                assert s_charge.status_code == 200
                bc = s_charge.json()
                assert bc["manual_start_required"] is True
                assert bc["action"] in {"stop_all", "shutdown_phone"}

                # 7. User manually resumes -> clears lockout and returns to normal!
                res = client.post("/api/system/battery-guard/resume", headers=AUTH)
                assert res.status_code == 200
                br = res.json()
                assert br["manual_start_required"] is False
                assert br["current_tier"] == "normal"
                assert (root / "data" / "battery_guard.action").read_text(encoding="utf-8").strip() == "normal"
        finally:
            _stop_stack(procs, hard_kill=False)
