"""Thorough tests for the isolated clock-service Service."""

from __future__ import annotations

import asyncio
import json
import os
import sqlite3
import sys
import tempfile
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace
from zoneinfo import ZoneInfo

import pytest
from fastapi.testclient import TestClient

_BOOT_DIR = tempfile.mkdtemp(prefix="clock-service-test-")
os.environ.setdefault("DATA_DIR", str(Path(_BOOT_DIR) / "data"))
os.environ.setdefault("API_BEARER_TOKEN", "test-secret-token-12345")

SERVICE_DIR = Path(__file__).resolve().parents[1]
if str(SERVICE_DIR) not in sys.path:
    sys.path.insert(0, str(SERVICE_DIR))
for _local_module in ("app", "scheduler", "store"):
    sys.modules.pop(_local_module, None)

import app as app_module  # noqa: E402
from scheduler import (  # noqa: E402
    AlarmNotifier,
    ClockScheduler,
    SamsungClockMirror,
    alarm_due_key,
    compute_next_trigger,
    resolve_timezone,
)
from store import ClockStore  # noqa: E402

TOKEN = "test-secret-token-12345"
AUTH = {"Authorization": f"Bearer {TOKEN}"}


def epoch(y: int, m: int, d: int, hh: int, mm: int) -> float:
    return datetime(y, m, d, hh, mm, tzinfo=timezone.utc).timestamp()


def make_settings(tmp_path: Path, **overrides) -> app_module.Settings:
    values = dict(
        data_dir=tmp_path / "data",
        api_bearer_token=TOKEN,
        allow_insecure_dev_token=False,
        timezone="UTC",
        default_alarm_sound_uri="alarm",
    )
    values.update(overrides)
    return app_module.Settings(**values)


class RecordingRunner:
    def __init__(self, returncode: int = 0) -> None:
        self.commands: list[list[str]] = []
        self.returncode = returncode

    def __call__(self, cmd, timeout=5.0):
        self.commands.append(list(cmd))
        return SimpleNamespace(returncode=self.returncode, stdout="", stderr="")


def make_client(tmp_path, *, settings=None, now_fn=None, notifier=None, mirror=None, store=None, scheduler_enabled=False):
    cfg = settings or make_settings(tmp_path)
    app = app_module.create_app(
        cfg,
        store=store,
        notifier=notifier,
        mirror=mirror,
        now_fn=now_fn,
        scheduler_enabled=scheduler_enabled,
    )
    return TestClient(app), app


# ---------------------------------------------------------------------------
# Health, OpenAPI, security headers & auth
# ---------------------------------------------------------------------------

def test_health_openapi_operation_ids_and_security_headers(tmp_path):
    client, _app = make_client(tmp_path)
    health = client.get("/health")
    assert health.status_code == 200
    body = health.json()
    assert body["service"] == "clock-service"
    assert body["status"] == "ok"
    assert body["version"] == "1.0.0"
    assert body["timestamp_utc"].endswith("Z")
    assert health.headers["x-content-type-options"] == "nosniff"
    assert health.headers["cache-control"] == "no-store"

    alarms = client.get("/api/alarms")
    assert alarms.status_code == 200
    assert alarms.headers["x-content-type-options"] == "nosniff"
    assert alarms.headers["cache-control"] == "no-store"

    openapi = client.get("/openapi.json").json()
    assert openapi["openapi"] == "3.1.0"
    expected = [
        ("/health", "get", "clock_service_health"),
        ("/api/clock/now", "get", "get_clock_status"),
        ("/api/alarms", "get", "list_clock_alarms"),
        ("/api/alarms", "post", "create_clock_alarm"),
        ("/api/alarms/{alarm_id}", "patch", "update_clock_alarm"),
        ("/api/alarms/{alarm_id}", "delete", "delete_clock_alarm"),
        ("/api/alarms/{alarm_id}/dismiss", "post", "dismiss_clock_alarm"),
        ("/api/alarms/{alarm_id}/snooze", "post", "snooze_clock_alarm"),
        ("/api/timers", "get", "list_timers"),
        ("/api/timers", "post", "create_timer"),
        ("/api/timers/{timer_id}/pause", "post", "pause_timer"),
        ("/api/timers/{timer_id}/resume", "post", "resume_timer"),
        ("/api/timers/{timer_id}/dismiss", "post", "dismiss_timer"),
        ("/api/timers/{timer_id}", "delete", "delete_timer"),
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
    alarm_body = {"label": "Wake Up", "hour": 6, "minute": 30, "repeat_days": [0, 1, 2, 3, 4]}

    missing = client.post("/api/alarms", json=alarm_body)
    assert missing.status_code == 401
    assert missing.json()["error"]["code"] == "unauthorized"
    assert missing.headers["x-content-type-options"] == "nosniff"
    assert missing.headers["cache-control"] == "no-store"

    wrong = client.post("/api/alarms", json=alarm_body, headers={"Authorization": "Bearer wrong"})
    assert wrong.status_code == 401
    assert wrong.json()["error"]["code"] == "unauthorized"

    ok = client.post("/api/alarms", json=alarm_body, headers=AUTH)
    assert ok.status_code == 201

    assert client.delete(f"/api/alarms/{ok.json()['id']}").status_code == 401
    assert client.get("/api/alarms").status_code == 200

    for bad_token in ("", "CHANGE_ME_GENERATE_32_BYTE_RANDOM_TOKEN"):
        settings = make_settings(tmp_path, api_bearer_token=bad_token)
        c, _ = make_client(tmp_path, settings=settings)
        resp = c.post("/api/timers", json={"label": "Tea", "duration_seconds": 60})
        assert resp.status_code == 503
        assert resp.json()["error"]["code"] == "auth_not_configured"

    insecure = make_settings(
        tmp_path,
        api_bearer_token="CHANGE_ME_GENERATE_32_BYTE_RANDOM_TOKEN",
        allow_insecure_dev_token=True,
    )
    c2, _ = make_client(tmp_path, settings=insecure)
    assert c2.post("/api/timers", json={"label": "Tea", "duration_seconds": 60}).status_code == 201


# ---------------------------------------------------------------------------
# Clock Alarm CRUD, validation & repeat-day math
# ---------------------------------------------------------------------------

def test_repeat_day_next_trigger_calculation(tmp_path):
    # Monday 2026-01-05 07:00 UTC.
    monday_7 = epoch(2026, 1, 5, 7, 0)
    tz = resolve_timezone("UTC")

    # Weekdays Mon-Fri at 06:30: today's occurrence passed -> Tuesday 06:30.
    alarm_weekday = {"hour": 6, "minute": 30, "repeat_days": [0, 1, 2, 3, 4], "enabled": True}
    assert compute_next_trigger(alarm_weekday, monday_7, tz) == epoch(2026, 1, 6, 6, 30)

    # Today still ahead: later same day.
    alarm_later = {"hour": 8, "minute": 0, "repeat_days": [0, 1, 2, 3, 4], "enabled": True}
    assert compute_next_trigger(alarm_later, monday_7, tz) == epoch(2026, 1, 5, 8, 0)

    # Wednesday-only repeat on Monday -> Wednesday 06:30.
    alarm_wed = {"hour": 6, "minute": 30, "repeat_days": [2], "enabled": True}
    assert compute_next_trigger(alarm_wed, monday_7, tz) == epoch(2026, 1, 7, 6, 30)

    # Sunday-only repeat: 0=Mon..6=Sun.
    alarm_sun = {"hour": 9, "minute": 15, "repeat_days": [6], "enabled": True}
    assert compute_next_trigger(alarm_sun, monday_7, tz) == epoch(2026, 1, 11, 9, 15)

    # One-shot empty repeat_days: today if ahead, tomorrow if passed.
    assert compute_next_trigger(
        {"hour": 8, "minute": 0, "repeat_days": [], "enabled": True}, monday_7, tz
    ) == epoch(2026, 1, 5, 8, 0)
    assert compute_next_trigger(
        {"hour": 6, "minute": 0, "repeat_days": [], "enabled": True}, monday_7, tz
    ) == epoch(2026, 1, 6, 6, 0)

    # Disabled alarms have no next trigger.
    assert compute_next_trigger({**alarm_later, "enabled": False}, monday_7, tz) is None

    # Active snooze overrides the regular schedule.
    snoozed = {**alarm_later, "snoozed_until_utc": monday_7 + 300}
    assert compute_next_trigger(snoozed, monday_7, tz) == monday_7 + 300


def test_alarm_crud_and_validation(tmp_path):
    now = epoch(2026, 1, 5, 7, 0)
    runner = RecordingRunner()
    mirror = SamsungClockMirror(command_runner=runner)
    client, _app = make_client(
        tmp_path, now_fn=lambda: now, mirror=mirror, scheduler_enabled=False
    )

    created = client.post(
        "/api/alarms",
        json={
            "label": "Wake Up",
            "hour": 6,
            "minute": 30,
            "repeat_days": [4, 0, 1, 2, 3, 0],
            "enabled": True,
            "mirror_samsung_clock": False,
            "sound_uri": None,
        },
        headers=AUTH,
    )
    assert created.status_code == 201
    alarm = created.json()
    assert alarm["label"] == "Wake Up"
    assert alarm["hour"] == 6
    assert alarm["minute"] == 30
    # repeat_days normalized sorted & unique.
    assert alarm["repeat_days"] == [0, 1, 2, 3, 4]
    assert alarm["enabled"] is True
    assert alarm["ringing"] is False
    assert alarm["snoozed_until_utc"] is None
    assert alarm["next_trigger_at_utc"] == epoch(2026, 1, 6, 6, 30)
    assert alarm["samsung_mirror_status"] is None
    assert runner.commands == []

    second = client.post(
        "/api/alarms",
        json={"label": "One Shot", "hour": 8, "minute": 0, "repeat_days": []},
        headers=AUTH,
    )
    assert second.status_code == 201
    second_body = second.json()
    assert second_body["next_trigger_at_utc"] == epoch(2026, 1, 5, 8, 0)

    listed = client.get("/api/alarms").json()
    assert listed["count"] == 2
    assert [a["label"] for a in listed["alarms"]] == ["Wake Up", "One Shot"]

    # PATCH updates persisted fields.
    patched = client.patch(
        f"/api/alarms/{alarm['id']}",
        json={"label": "Early Wake", "hour": 5, "minute": 45, "repeat_days": [1, 3]},
        headers=AUTH,
    )
    assert patched.status_code == 200
    pbody = patched.json()
    assert pbody["label"] == "Early Wake"
    assert pbody["hour"] == 5 and pbody["minute"] == 45
    assert pbody["repeat_days"] == [1, 3]
    assert pbody["next_trigger_at_utc"] == epoch(2026, 1, 6, 5, 45)

    # Disabling yields next_trigger None.
    disabled = client.patch(f"/api/alarms/{alarm['id']}", json={"enabled": False}, headers=AUTH)
    assert disabled.json()["enabled"] is False
    assert disabled.json()["next_trigger_at_utc"] is None

    # Re-enabling restores next trigger.
    enabled = client.patch(f"/api/alarms/{alarm['id']}", json={"enabled": True}, headers=AUTH)
    assert enabled.json()["enabled"] is True
    assert enabled.json()["next_trigger_at_utc"] == epoch(2026, 1, 6, 5, 45)

    # Validation errors.
    assert client.post("/api/alarms", json={"hour": 24, "minute": 0}, headers=AUTH).status_code == 422
    assert client.post("/api/alarms", json={"hour": 6, "minute": 60}, headers=AUTH).status_code == 422
    assert client.post("/api/alarms", json={"hour": 6, "minute": 0, "repeat_days": [7]}, headers=AUTH).status_code == 422
    assert client.post("/api/alarms", json={"hour": 6, "minute": 0, "label": "  "}, headers=AUTH).status_code == 422
    extra = client.post("/api/alarms", json={"hour": 6, "minute": 0, "wat": 1}, headers=AUTH)
    assert extra.status_code == 422
    assert extra.json()["error"]["code"] == "validation_error"
    assert client.patch(f"/api/alarms/{alarm['id']}", json={"label": None}, headers=AUTH).status_code == 422

    # Not found errors.
    assert client.patch("/api/alarms/9999", json={"label": "X"}, headers=AUTH).status_code == 404
    assert client.delete("/api/alarms/9999", headers=AUTH).status_code == 404
    assert client.post("/api/alarms/9999/dismiss", headers=AUTH).status_code == 404
    assert client.post("/api/alarms/9999/snooze", json={"minutes": 5}, headers=AUTH).status_code == 404

    # Delete persists.
    deleted = client.delete(f"/api/alarms/{second_body['id']}", headers=AUTH)
    assert deleted.status_code == 200
    assert deleted.json() == {"deleted": True, "id": second_body["id"]}
    assert client.get("/api/alarms").json()["count"] == 1

    # SQLite WAL storage at $DATA_DIR/clock.db.
    db_path = tmp_path / "data" / "clock.db"
    assert db_path.exists()
    conn = sqlite3.connect(str(db_path))
    try:
        assert conn.execute("PRAGMA journal_mode;").fetchone()[0].lower() == "wal"
        assert conn.execute("SELECT COUNT(*) FROM alarms").fetchone()[0] == 1
        tables = {row[0] for row in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        assert {"alarms", "timers"} <= tables
    finally:
        conn.close()


# ---------------------------------------------------------------------------
# Samsung Clock mirror
# ---------------------------------------------------------------------------

def test_samsung_clock_mirror_command_formatting_and_skipped(tmp_path, monkeypatch):
    now = epoch(2026, 1, 5, 7, 0)
    runner = RecordingRunner(returncode=0)
    mirror = SamsungClockMirror(command_runner=runner)
    client, _app = make_client(tmp_path, now_fn=lambda: now, mirror=mirror)

    created = client.post(
        "/api/alarms",
        json={
            "label": "Wake Up",
            "hour": 6,
            "minute": 30,
            "repeat_days": [0, 1, 2, 3, 4],
            "mirror_samsung_clock": True,
            "sound_uri": "content://alarm/sound",
        },
        headers=AUTH,
    )
    assert created.status_code == 201
    body = created.json()
    assert body["mirror_samsung_clock"] is True
    assert body["samsung_mirror_status"] == "mirrored"
    assert len(runner.commands) == 1
    cmd = runner.commands[0]
    assert cmd[:5] == [
        "am",
        "start",
        "-a",
        "android.intent.action.SET_ALARM",
        "--ei",
    ]
    joined = " ".join(cmd)
    assert "android.intent.extra.alarm.HOUR 6" in joined
    assert "android.intent.extra.alarm.MINUTES 30" in joined
    assert "android.intent.extra.alarm.MESSAGE Wake Up" in joined
    assert "--ez android.intent.extra.alarm.SKIP_UI true" in joined
    assert "android.intent.extra.alarm.RINGTONE content://alarm/sound" in joined

    # PATCH changing time with mirror enabled invokes mirror again.
    patched = client.patch(
        f"/api/alarms/{body['id']}", json={"hour": 7, "minute": 15}, headers=AUTH
    )
    assert patched.status_code == 200
    assert patched.json()["samsung_mirror_status"] == "mirrored"
    assert len(runner.commands) == 2
    assert "android.intent.extra.alarm.HOUR 7" in " ".join(runner.commands[1])

    # PATCH disabling mirror clears mirror status and does not invoke am.
    patched_off = client.patch(
        f"/api/alarms/{body['id']}", json={"mirror_samsung_clock": False}, headers=AUTH
    )
    assert patched_off.json()["mirror_samsung_clock"] is False
    assert patched_off.json()["samsung_mirror_status"] is None
    assert len(runner.commands) == 2

    # Non-Android fallback (no `am` binary) reports skipped_not_android cleanly.
    monkeypatch.setattr("scheduler.shutil.which", lambda _name: None)
    fallback = SamsungClockMirror()
    alarm = {"hour": 6, "minute": 30, "label": "Wake Up", "sound_uri": None}
    assert fallback.mirror(alarm) == "skipped_not_android"

    failed_runner = RecordingRunner(returncode=1)
    assert SamsungClockMirror(command_runner=failed_runner).mirror(alarm) == "skipped_not_android"


# ---------------------------------------------------------------------------
# Scheduler, ring, snooze, dismiss
# ---------------------------------------------------------------------------

def test_scheduler_ring_snooze_dismiss_persistence(tmp_path):
    now = [epoch(2026, 1, 5, 7, 0)]
    runner = RecordingRunner()
    notifier = AlarmNotifier(command_runner=runner)
    mirror = SamsungClockMirror(command_runner=RecordingRunner())
    settings = make_settings(tmp_path)
    store = ClockStore(settings.data_dir / "clock.db")
    scheduler = ClockScheduler(store, notifier=notifier, mirror=mirror, now_fn=lambda: now[0])

    app = app_module.create_app(
        settings, store=store, notifier=notifier, mirror=mirror, now_fn=lambda: now[0],
        scheduler_enabled=False,
    )
    client = TestClient(app)

    # One-shot alarm due exactly at 07:00.
    created = client.post(
        "/api/alarms",
        json={"label": "Wake Up", "hour": 7, "minute": 0, "repeat_days": []},
        headers=AUTH,
    )
    alarm_id = created.json()["id"]

    # Slightly before due time: nothing fires.
    tick0 = asyncio.run(scheduler.tick(now[0] - 1.0))
    assert tick0 == {"fired_alarm_ids": [], "fired_timer_ids": []}

    # At due time: alarm rings, audio + notification with Stop/Snooze actions fire.
    tick1 = asyncio.run(scheduler.tick(now[0] + 0.2))
    assert tick1["fired_alarm_ids"] == [alarm_id]
    assert tick1["fired_timer_ids"] == []
    commands = [" ".join(cmd) for cmd in runner.commands]
    assert any("termux-media-player play" in c for c in commands)
    notif_commands = [c for c in commands if c.startswith("termux-notification ")]
    assert len(notif_commands) == 1
    assert "Stop" in notif_commands[0] and "Snooze" in notif_commands[0]
    assert "Clock Alarm" in notif_commands[0] and "Wake Up" in notif_commands[0]

    alarms = client.get("/api/alarms").json()["alarms"]
    assert alarms[0]["ringing"] is True
    # One-shot auto-disables once fired.
    assert alarms[0]["enabled"] is False

    # Clock status exposes currently ringing alarm ID.
    clock_now = client.get("/api/clock/now").json()
    assert clock_now["ringing_alarm_ids"] == [alarm_id]
    assert clock_now["ringing_timer_ids"] == []

    # Second tick at same time must not double-fire.
    tick2 = asyncio.run(scheduler.tick(now[0] + 0.5))
    assert tick2["fired_alarm_ids"] == []

    # Snooze stops current ring and persists absolute UTC snoozed_until_utc.
    runner.commands.clear()
    snoozed = client.post(
        f"/api/alarms/{alarm_id}/snooze", json={"minutes": 5}, headers=AUTH
    )
    assert snoozed.status_code == 200
    sbody = snoozed.json()
    assert sbody["ringing"] is False
    assert sbody["enabled"] is True
    assert sbody["snoozed_until_utc"] == pytest.approx(now[0] + 300.0)
    assert sbody["next_trigger_at_utc"] == pytest.approx(now[0] + 300.0)
    stop_cmds = [" ".join(cmd) for cmd in runner.commands]
    assert any(c.startswith("termux-media-player stop") for c in stop_cmds)
    assert any("termux-notification-remove" in c for c in stop_cmds)

    # Snooze persisted in SQLite across a fresh store instance.
    reloaded = ClockStore(settings.data_dir / "clock.db")
    persisted = reloaded.get_alarm(alarm_id)
    assert persisted["snoozed_until_utc"] == pytest.approx(now[0] + 300.0)
    assert persisted["ringing"] is False

    # Before snooze expiry no fire; at expiry rings again.
    assert asyncio.run(scheduler.tick(now[0] + 299.0))["fired_alarm_ids"] == []
    tick3 = asyncio.run(scheduler.tick(now[0] + 300.0))
    assert tick3["fired_alarm_ids"] == [alarm_id]
    assert client.get("/api/alarms").json()["alarms"][0]["ringing"] is True

    # Dismiss stops audio/notification and clears ringing + snooze.
    now[0] += 301.0
    runner.commands.clear()
    dismissed = client.post(f"/api/alarms/{alarm_id}/dismiss", headers=AUTH)
    assert dismissed.status_code == 200
    dbody = dismissed.json()
    assert dbody["ringing"] is False
    assert dbody["snoozed_until_utc"] is None
    assert dbody["enabled"] is False  # one-shot stays disabled after dismissal
    assert any("termux-media-player stop" in " ".join(cmd) for cmd in runner.commands)
    assert client.get("/api/clock/now").json()["ringing_alarm_ids"] == []

    # Snooze with omitted body defaults to 5 minutes; validation bounds enforced.
    repeating = client.post(
        "/api/alarms",
        json={"label": "Repeat", "hour": 7, "minute": 0, "repeat_days": [0, 1, 2, 3, 4, 5, 6]},
        headers=AUTH,
    ).json()
    snooze_default = client.post(f"/api/alarms/{repeating['id']}/snooze", headers=AUTH)
    assert snooze_default.status_code == 200
    assert snooze_default.json()["snoozed_until_utc"] == pytest.approx(now[0] + 300.0)
    assert client.post(f"/api/alarms/{repeating['id']}/snooze", json={"minutes": 0}, headers=AUTH).status_code == 422
    assert client.post(f"/api/alarms/{repeating['id']}/snooze", json={"minutes": 61}, headers=AUTH).status_code == 422

    # Dismissing repeating alarm keeps it enabled with its next scheduled trigger.
    client.post(f"/api/alarms/{alarm_id}/dismiss", headers=AUTH)
    rep_snooze_fire = asyncio.run(scheduler.tick(now[0] + 300.0))
    assert repeating["id"] in rep_snooze_fire["fired_alarm_ids"]
    client.post(f"/api/alarms/{repeating['id']}/dismiss", headers=AUTH)
    rep_list = {a["id"]: a for a in client.get("/api/alarms").json()["alarms"]}
    assert rep_list[repeating["id"]]["enabled"] is True
    assert rep_list[repeating["id"]]["ringing"] is False
    assert rep_list[repeating["id"]]["next_trigger_at_utc"] is not None


def test_clock_status_next_alarm_and_active_timers(tmp_path):
    now = [epoch(2026, 1, 5, 7, 0)]
    client, _app = make_client(tmp_path, now_fn=lambda: now[0], scheduler_enabled=False)

    # Two alarms; earliest next trigger wins.
    client.post("/api/alarms", json={"label": "Later", "hour": 9, "minute": 0}, headers=AUTH)
    earliest = client.post(
        "/api/alarms", json={"label": "Earlier", "hour": 8, "minute": 0}, headers=AUTH
    ).json()
    status = client.get("/api/clock/now").json()
    assert status["now_utc"] == "2026-01-05T07:00:00Z"
    assert status["now_utc_epoch"] == pytest.approx(now[0])
    assert status["timezone"] == "UTC"
    assert status["local_time"].startswith("2026-01-05T07:00:00")
    assert status["next_alarm"]["id"] == earliest["id"]
    assert status["next_alarm_at_utc"] == pytest.approx(epoch(2026, 1, 5, 8, 0))
    assert status["active_timers"] == []
    assert status["ringing_alarm_ids"] == []
    assert status["ringing_timer_ids"] == []

    created = client.post(
        "/api/timers", json={"label": "Tea", "duration_seconds": 300}, headers=AUTH
    ).json()
    status2 = client.get("/api/clock/now").json()
    assert len(status2["active_timers"]) == 1
    assert status2["active_timers"][0]["id"] == created["id"]
    assert status2["active_timers"][0]["remaining_seconds"] == pytest.approx(300.0)

    # At 07:01 remaining countdown is live from absolute expires_at_utc.
    now[0] += 60.0
    timers = client.get("/api/timers").json()
    assert timers["timers"][0]["expires_at_utc"] == pytest.approx(epoch(2026, 1, 5, 7, 5))
    assert timers["timers"][0]["remaining_seconds"] == pytest.approx(240.0)


# ---------------------------------------------------------------------------
# Timers: UTC persistence, restart, pause/resume, fire/dismiss
# ---------------------------------------------------------------------------

def test_timer_pause_resume_math_and_restart_deadline(tmp_path):
    now = [epoch(2026, 1, 5, 7, 0)]
    runner = RecordingRunner()
    notifier = AlarmNotifier(command_runner=runner)
    settings = make_settings(tmp_path)
    store = ClockStore(settings.data_dir / "clock.db")
    app = app_module.create_app(
        settings, store=store, notifier=notifier, now_fn=lambda: now[0], scheduler_enabled=False
    )
    client = TestClient(app)

    created = client.post(
        "/api/timers", json={"label": "Tea", "duration_seconds": 300}, headers=AUTH
    )
    assert created.status_code == 201
    timer = created.json()
    assert timer["status"] == "running"
    assert timer["duration_seconds"] == 300
    assert timer["expires_at_utc"] == pytest.approx(now[0] + 300.0)
    assert timer["remaining_seconds"] == pytest.approx(300.0)
    assert timer["paused_remaining_seconds"] is None

    # Pause after 100s -> 200s remain.
    now[0] += 100.0
    paused = client.post(f"/api/timers/{timer['id']}/pause", headers=AUTH)
    assert paused.status_code == 200
    pbody = paused.json()
    assert pbody["status"] == "paused"
    assert pbody["paused_remaining_seconds"] == pytest.approx(200.0)
    assert pbody["remaining_seconds"] == pytest.approx(200.0)
    # Cannot pause again or dismiss a running/paused timer.
    assert client.post(f"/api/timers/{timer['id']}/pause", headers=AUTH).status_code == 409
    assert client.post(f"/api/timers/{timer['id']}/dismiss", headers=AUTH).status_code == 409

    # Time passes while paused: remaining stays fixed at 200s.
    now[0] += 500.0
    still = client.get("/api/timers").json()["timers"][0]
    assert still["status"] == "paused"
    assert still["remaining_seconds"] == pytest.approx(200.0)
    assert still["paused_remaining_seconds"] == pytest.approx(200.0)

    # Resume recomputes expires_at_utc from new current time + paused remainder.
    resumed = client.post(f"/api/timers/{timer['id']}/resume", headers=AUTH)
    assert resumed.status_code == 200
    rbody = resumed.json()
    assert rbody["status"] == "running"
    assert rbody["paused_remaining_seconds"] is None
    assert rbody["expires_at_utc"] == pytest.approx(now[0] + 200.0)
    assert rbody["remaining_seconds"] == pytest.approx(200.0)
    assert client.post(f"/api/timers/{timer['id']}/resume", headers=AUTH).status_code == 409

    # Validation.
    assert client.post("/api/timers", json={"label": "Bad", "duration_seconds": 0}, headers=AUTH).status_code == 422
    assert client.post("/api/timers", json={"label": "Bad", "duration_seconds": -5}, headers=AUTH).status_code == 422
    assert client.post("/api/timers", json={"label": "Bad", "duration_seconds": 5, "x": 1}, headers=AUTH).status_code == 422

    # Simulated process restart: fresh app/store from same SQLite DB with time past expiry.
    # Scheduler starts on lifespan and immediately rings the expired persisted Timer.
    now[0] = rbody["expires_at_utc"] + 10.0
    runner2 = RecordingRunner()
    notifier2 = AlarmNotifier(command_runner=runner2)
    restarted = app_module.create_app(
        settings, notifier=notifier2, now_fn=lambda: now[0], scheduler_enabled=True
    )
    with TestClient(restarted) as client2:
        timers = client2.get("/api/timers").json()["timers"]
        assert len(timers) == 1
        # Absolute deadline persisted unchanged across restart.
        assert timers[0]["expires_at_utc"] == pytest.approx(rbody["expires_at_utc"])
        assert timers[0]["status"] == "ringing"
        assert timers[0]["remaining_seconds"] == 0.0
        cmds = [" ".join(c) for c in runner2.commands]
        assert any("termux-media-player play" in c for c in cmds)
        assert any("Timer" in c and "Tea" in c for c in cmds)

        clock_now = client2.get("/api/clock/now").json()
        assert clock_now["ringing_timer_ids"] == [timer["id"]]
        assert clock_now["active_timers"][0]["status"] == "ringing"

        # Dismiss ringing timer -> completed, stops audio/notification.
        runner2.commands.clear()
        dismissed = client2.post(f"/api/timers/{timer['id']}/dismiss", headers=AUTH)
        assert dismissed.status_code == 200
        assert dismissed.json()["status"] == "completed"
        assert dismissed.json()["remaining_seconds"] == 0.0
        cmds2 = [" ".join(c) for c in runner2.commands]
        assert any(c.startswith("termux-media-player stop") for c in cmds2)
        # Idempotent dismiss on completed timer.
        assert client2.post(f"/api/timers/{timer['id']}/dismiss", headers=AUTH).status_code == 200

        # Delete timer removes persisted row.
        deleted = client2.delete(f"/api/timers/{timer['id']}", headers=AUTH)
        assert deleted.status_code == 200
        assert deleted.json() == {"deleted": True, "id": timer["id"]}
        assert client2.get("/api/timers").json()["count"] == 0
        assert client2.delete(f"/api/timers/{timer['id']}", headers=AUTH).status_code == 404


def test_timer_expiry_survives_process_restart_without_early_ring(tmp_path):
    """A running Timer with a future absolute deadline rehydrates exactly after restart."""
    settings = make_settings(tmp_path)
    now = [epoch(2026, 1, 5, 7, 0)]
    store = ClockStore(settings.data_dir / "clock.db")
    alarm_notifier = AlarmNotifier(command_runner=RecordingRunner())
    app = app_module.create_app(
        settings, store=store, notifier=alarm_notifier, now_fn=lambda: now[0],
        scheduler_enabled=False,
    )
    client = TestClient(app)
    timer = client.post(
        "/api/timers", json={"label": "Pasta", "duration_seconds": 600}, headers=AUTH
    ).json()
    assert timer["expires_at_utc"] == pytest.approx(epoch(2026, 1, 5, 7, 10))

    # Simulate process restart 2 minutes later: timer still running with 480s left.
    now[0] += 120.0
    runner2 = RecordingRunner()
    app2 = app_module.create_app(
        settings,
        notifier=AlarmNotifier(command_runner=runner2),
        now_fn=lambda: now[0],
        scheduler_enabled=True,
    )
    with TestClient(app2) as client2:
        body = client2.get("/api/timers").json()["timers"][0]
        assert body["id"] == timer["id"]
        assert body["status"] == "running"
        assert body["expires_at_utc"] == pytest.approx(timer["expires_at_utc"])
        assert body["remaining_seconds"] == pytest.approx(480.0)
        assert runner2.commands == []

    # SQLite WAL file is at $DATA_DIR/clock.db; timers table has absolute epoch.
    conn = sqlite3.connect(str(settings.data_dir / "clock.db"))
    try:
        row = conn.execute("SELECT expires_at_utc FROM timers WHERE id = ?", (timer["id"],)).fetchone()
        assert row is not None
        assert row[0] == pytest.approx(epoch(2026, 1, 5, 7, 10))
    finally:
        conn.close()


def test_timer_delete_ringing_stops_audio(tmp_path):
    now = [epoch(2026, 1, 5, 7, 0)]
    runner = RecordingRunner()
    notifier = AlarmNotifier(command_runner=runner)
    settings = make_settings(tmp_path)
    store = ClockStore(settings.data_dir / "clock.db")
    scheduler = ClockScheduler(store, notifier=notifier, now_fn=lambda: now[0])
    app = app_module.create_app(
        settings, store=store, notifier=notifier, now_fn=lambda: now[0], scheduler_enabled=False
    )
    client = TestClient(app)
    timer = client.post(
        "/api/timers", json={"label": "Quick", "duration_seconds": 5}, headers=AUTH
    ).json()
    tick = asyncio.run(scheduler.tick(now[0] + 6.0))
    assert tick["fired_timer_ids"] == [timer["id"]]
    runner.commands.clear()
    deleted = client.delete(f"/api/timers/{timer['id']}", headers=AUTH)
    assert deleted.status_code == 200
    assert any(c[0] == "termux-media-player" and "stop" in c for c in runner.commands)
    assert client.get("/api/timers").json()["count"] == 0


def test_alarm_due_key_repeat_day_guard():
    tz = resolve_timezone("UTC")
    monday_7 = epoch(2026, 1, 5, 7, 0)
    repeating = {
        "hour": 7, "minute": 0, "repeat_days": [0], "enabled": True,
        "ringing": False, "snoozed_until_utc": None,
        "last_triggered_at_utc": None, "last_triggered_key": None,
    }
    key = alarm_due_key(repeating, monday_7 + 5, tz)
    assert key == "schedule:2026-01-05T07:00"
    # After firing, same key is suppressed.
    fired = {**repeating, "last_triggered_key": key, "last_triggered_at_utc": monday_7 + 5}
    assert alarm_due_key(fired, monday_7 + 10, tz) is None
    # Wrong weekday does not fire.
    tuesday = epoch(2026, 1, 6, 7, 0)
    assert alarm_due_key(repeating, tuesday + 1, tz) is None
    # Ringing alarms never re-fire.
    assert alarm_due_key({**repeating, "ringing": True}, monday_7 + 1, tz) is None


def test_timezone_auto_detects_getprop_and_tz_env(tmp_path, monkeypatch):
    monkeypatch.delenv("TZ", raising=False)
    calls: list[tuple[list[str], float]] = []

    def fake_runner(cmd, timeout=5.0):
        calls.append((list(cmd), timeout))
        if cmd[:2] == ["getprop", "persist.sys.timezone"]:
            return SimpleNamespace(returncode=0, stdout="Asia/Jakarta\n")
        return SimpleNamespace(returncode=1, stdout="")

    monkeypatch.setattr("scheduler.run_command", fake_runner)
    settings = app_module.Settings.from_env(
        {"TIMEZONE": "auto", "DATA_DIR": str(tmp_path / "data")}
    )
    assert settings.timezone == "Asia/Jakarta"
    resolved = resolve_timezone("auto")
    assert resolved.utcoffset(datetime(2026, 1, 1)) == timedelta(hours=7)
    assert calls
    assert calls[0][0] == ["getprop", "persist.sys.timezone"]
    assert calls[0][1] == 1.5

    # Empty / unset TIMEZONE also auto-detects.
    assert app_module.Settings.from_env({"TIMEZONE": ""}).timezone == "Asia/Jakarta"
    assert app_module.Settings.from_env({}).timezone == "Asia/Jakarta"

    # TZ env takes precedence over getprop.
    monkeypatch.setenv("TZ", "Europe/Berlin")
    assert app_module.Settings.from_env({"TIMEZONE": "auto"}).timezone == "Europe/Berlin"
    monkeypatch.delenv("TZ", raising=False)

    # Explicit TIMEZONE values remain unchanged.
    assert app_module.Settings.from_env({"TIMEZONE": "UTC"}).timezone == "UTC"
    assert app_module.Settings.from_env({"TIMEZONE": "Asia/Jakarta"}).timezone == "Asia/Jakarta"
    assert resolve_timezone("UTC") == timezone.utc


def test_timezone_auto_falls_back_to_utc_when_getprop_unavailable(tmp_path, monkeypatch):
    monkeypatch.delenv("TZ", raising=False)

    def broken_runner(cmd, timeout=5.0):
        raise FileNotFoundError("getprop missing")

    monkeypatch.setattr("scheduler.run_command", broken_runner)
    assert app_module.Settings.from_env({"TIMEZONE": "auto"}).timezone == "UTC"
    assert resolve_timezone("auto") == timezone.utc
