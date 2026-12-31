"""Thorough tests for the isolated backup-sync Service."""

from __future__ import annotations

import hashlib
import io
import json
import os
import re
import sqlite3
import sys
import tarfile
import tempfile
from datetime import datetime, timezone
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

_BOOT_DIR = tempfile.mkdtemp(prefix="backup-sync-test-")
os.environ.setdefault("DATA_DIR", str(Path(_BOOT_DIR) / "data"))
os.environ.setdefault("API_BEARER_TOKEN", "test-secret-token-12345")

SERVICE_DIR = Path(__file__).resolve().parents[1]
if str(SERVICE_DIR) not in sys.path:
    sys.path.insert(0, str(SERVICE_DIR))
for _local_module in ("app", "snapshotter", "store"):
    sys.modules.pop(_local_module, None)

import app as app_module  # noqa: E402
from snapshotter import (  # noqa: E402
    create_portable_snapshot,
    is_excluded_secret_name,
    is_excluded_secret_path,
    list_staged_snapshots,
    prune_snapshots,
    sha256_file,
)
from store import BackupStore  # noqa: E402

TOKEN = "test-secret-token-12345"
AUTH = {"Authorization": f"Bearer {TOKEN}"}


def epoch(y: int, m: int, d: int, hh: int = 0, mm: int = 0, ss: int = 0) -> float:
    return datetime(y, m, d, hh, mm, ss, tzinfo=timezone.utc).timestamp()


def iso(epoch_value: float) -> str:
    return datetime.fromtimestamp(epoch_value, tz=timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


class Clock:
    def __init__(self, start: float) -> None:
        self.now = float(start)

    def __call__(self) -> float:
        return self.now

    def advance(self, seconds: float) -> None:
        self.now += seconds


def make_settings(tmp_path: Path, **overrides) -> app_module.Settings:
    values = dict(
        data_dir=tmp_path / "data",
        api_bearer_token=TOKEN,
        allow_insecure_dev_token=False,
        backup_default_enabled=False,
        backup_stale_hours=24.0,
        media_laptop_host="192.0.2.50",
        main_pc_host="192.0.2.60",
        home_agent_state_dir=None,
        personal_agent_state_dir=None,
        paperclip_state_dir=None,
    )
    values.update(overrides)
    return app_module.Settings(**values)


def make_client(tmp_path, *, settings=None, probe=None, transport_runner=None, now_fn=None, store=None):
    cfg = settings or make_settings(tmp_path)
    kwargs = {}
    if probe is not None:
        kwargs["reachability_probe"] = probe
    elif True:
        kwargs["reachability_probe"] = lambda host, port: True
    if transport_runner is not None:
        kwargs["transport_runner"] = transport_runner
    app = app_module.create_app(
        cfg,
        store=store,
        now_fn=now_fn,
        **kwargs,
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
    assert body["service"] == "backup-sync"
    assert body["status"] == "ok"
    assert body["version"] == "1.0.0"
    assert body["timestamp_utc"].endswith("Z")
    assert health.headers["x-content-type-options"] == "nosniff"
    assert health.headers["cache-control"] == "no-store"

    schedules = client.get("/api/backups/schedules")
    assert schedules.status_code == 200
    assert schedules.headers["x-content-type-options"] == "nosniff"
    assert schedules.headers["cache-control"] == "no-store"

    openapi = client.get("/openapi.json").json()
    assert openapi["openapi"] == "3.1.0"
    expected = [
        ("/health", "get", "backup_sync_health"),
        ("/api/backups/status", "get", "get_backup_status"),
        ("/api/backups/schedules", "get", "list_backup_schedules"),
        ("/api/backups/schedules/{schedule_id}", "put", "update_backup_schedule"),
        ("/api/backups/run", "post", "run_backup_now"),
        ("/api/backups/snapshots", "get", "list_portable_snapshots"),
        ("/api/backups/agent-sync", "get", "get_backup_agent_sync"),
        ("/api/backups/agent-sync", "post", "push_backup_agent_sync"),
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

    missing = client.put("/api/backups/schedules/main-pc-full", json={"enabled": True})
    assert missing.status_code == 401
    assert missing.json()["error"]["code"] == "unauthorized"
    assert missing.headers["x-content-type-options"] == "nosniff"
    assert missing.headers["cache-control"] == "no-store"
    assert TOKEN not in missing.text

    wrong = client.post(
        "/api/backups/run",
        json={"schedule_id": "main-pc-full"},
        headers={"Authorization": "Bearer wrong-token"},
    )
    assert wrong.status_code == 401
    assert client.post("/api/backups/agent-sync", json={"expected_revision": 1}).status_code == 401

    # GET endpoints stay open and unauthorized writes do not mutate state.
    assert client.get("/api/backups/schedules").json()["agent_sync_revision"] == 1

    for bad_token in ("", "CHANGE_ME_GENERATE_32_BYTE_RANDOM_TOKEN"):
        settings = make_settings(tmp_path, api_bearer_token=bad_token)
        c, _ = make_client(tmp_path, settings=settings)
        resp = c.put("/api/backups/schedules/main-pc-full", json={"enabled": True})
        assert resp.status_code == 503
        assert resp.json()["error"]["code"] == "auth_not_configured"

    insecure = make_settings(
        tmp_path,
        api_bearer_token="CHANGE_ME_GENERATE_32_BYTE_RANDOM_TOKEN",
        allow_insecure_dev_token=True,
    )
    c2, _ = make_client(tmp_path, settings=insecure)
    assert (
        c2.put("/api/backups/schedules/main-pc-full", json={"enabled": True}).status_code == 200
    )


# ---------------------------------------------------------------------------
# Inactive-by-default preset seeding & persistence
# ---------------------------------------------------------------------------

def test_presets_seeded_inactive_by_default(tmp_path):
    client, app = make_client(tmp_path)
    body = client.get("/api/backups/schedules").json()
    assert body["count"] == 3
    assert body["agent_sync_revision"] == 1
    schedules = {item["id"]: item for item in body["schedules"]}
    assert list(schedules) == ["main-pc-full", "media-laptop-full", "media-laptop-hourly-dashboard"]

    main_pc = schedules["main-pc-full"]
    assert main_pc["name"] == "Main PC Full Portable Snapshot"
    assert main_pc["host_role"] == "worker"
    assert main_pc["scope"] == "portable_snapshot"
    assert main_pc["times"] == ["11:00", "19:00", "23:00"]
    assert main_pc["interval_minutes"] is None
    assert main_pc["retention_count"] == 7
    assert main_pc["transport"] == "local_copy"
    assert main_pc["enabled"] is False
    assert main_pc["next_trigger_utc"] is None
    assert main_pc["include_encrypted_env"] is False

    media_full = schedules["media-laptop-full"]
    assert media_full["name"] == "Media Laptop Full Portable Snapshot"
    assert media_full["host_role"] == "intermittent"
    assert media_full["scope"] == "portable_snapshot"
    assert media_full["times"] == ["13:00", "21:00", "01:00"]
    assert media_full["interval_minutes"] is None
    assert media_full["retention_count"] == 7
    assert media_full["transport"] == "local_copy"
    assert media_full["enabled"] is False

    hourly = schedules["media-laptop-hourly-dashboard"]
    assert hourly["name"] == "Media Laptop Hourly Dashboard State"
    assert hourly["host_role"] == "intermittent"
    assert hourly["scope"] == "dashboard_state"
    assert hourly["times"] == []
    assert hourly["interval_minutes"] == 60
    assert hourly["retention_count"] == 24
    assert hourly["transport"] == "local_copy"
    assert hourly["enabled"] is False

    status = client.get("/api/backups/status").json()
    assert status["enabled_count"] == 0
    assert status["stale"] is False
    assert status["stale_schedule_ids"] == []
    assert status["last_success_utc"] is None
    assert status["snapshot_count"] == 0
    assert status["storage_bytes"] == 0
    assert len(status["targets"]) == 3
    assert status["recent_runs"] == []
    assert status["agent_sync_revision"] == 1

    # SQLite WAL storage at $DATA_DIR/backup.db with expected tables.
    db_path = tmp_path / "data" / "backup.db"
    assert db_path.exists()
    conn = sqlite3.connect(str(db_path))
    try:
        assert conn.execute("PRAGMA journal_mode;").fetchone()[0].lower() == "wal"
        tables = {row[0] for row in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        assert {"schedules", "backup_runs", "agent_sync_meta"} <= tables
        assert conn.execute("SELECT COUNT(*) FROM schedules").fetchone()[0] == 3
        assert conn.execute("SELECT COUNT(*) FROM schedules WHERE enabled = 1").fetchone()[0] == 0
        meta = conn.execute("SELECT revision, updated_by FROM agent_sync_meta WHERE id = 1").fetchone()
        assert meta == (1, "system")
    finally:
        conn.close()

    # Default-enabled env flag is configurable but defaults off.
    enabled_settings = make_settings(tmp_path / "enabled", backup_default_enabled=True)
    enabled_client, _ = make_client(tmp_path / "enabled", settings=enabled_settings)
    enabled_schedules = enabled_client.get("/api/backups/schedules").json()["schedules"]
    assert all(item["enabled"] is True for item in enabled_schedules)


# ---------------------------------------------------------------------------
# Schedule edits, validation & persistence
# ---------------------------------------------------------------------------

def test_schedule_update_validation_and_persistence_across_reload(tmp_path):
    clock = Clock(epoch(2026, 1, 15, 12, 0))
    client, app = make_client(tmp_path, now_fn=clock)

    updated = client.put(
        "/api/backups/schedules/main-pc-full",
        json={
            "enabled": True,
            "times": ["09:30", "20:00"],
            "interval_minutes": None,
            "target_host": "192.0.2.60",
            "target_path": "/backups/main-pc",
            "transport": "smb",
            "retention_count": 3,
            "include_encrypted_env": True,
        },
        headers=AUTH,
    )
    assert updated.status_code == 200
    body = updated.json()
    assert body["agent_sync_revision"] == 2
    assert body["updated_by"] == "dashboard"
    assert body["updated_at_utc"] == "2026-01-15T12:00:00Z"
    schedule = body["schedule"]
    assert schedule["id"] == "main-pc-full"
    assert schedule["enabled"] is True
    assert schedule["times"] == ["09:30", "20:00"]
    assert schedule["target_host"] == "192.0.2.60"
    assert schedule["target_path"] == "/backups/main-pc"
    assert schedule["transport"] == "smb"
    assert schedule["retention_count"] == 3
    assert schedule["include_encrypted_env"] is True
    assert schedule["next_trigger_utc"] == "2026-01-15T20:00:00Z"

    # Partial update preserves untouched fields and can clear nullable target_path.
    partial = client.put(
        "/api/backups/schedules/main-pc-full",
        json={"target_path": None, "interval_minutes": 30},
        headers=AUTH,
    )
    assert partial.status_code == 200
    pbody = partial.json()
    assert pbody["agent_sync_revision"] == 3
    assert pbody["schedule"]["target_path"] is None
    assert pbody["schedule"]["times"] == ["09:30", "20:00"]
    assert pbody["schedule"]["enabled"] is True
    assert pbody["schedule"]["interval_minutes"] == 30
    # Earliest candidate is 20:00 same day vs now+30m (12:30) -> 12:30.
    assert pbody["schedule"]["next_trigger_utc"] == "2026-01-15T12:30:00Z"

    # Validation errors.
    for bad_times in (["25:00"], ["9:00"], ["09:60"], ["09:30:00"], ["abc"]):
        resp = client.put(
            "/api/backups/schedules/main-pc-full", json={"times": bad_times}, headers=AUTH
        )
        assert resp.status_code == 422
        assert resp.json()["error"]["code"] == "validation_error"
    assert client.put(
        "/api/backups/schedules/main-pc-full", json={"transport": "ftp"}, headers=AUTH
    ).status_code == 422
    assert client.put(
        "/api/backups/schedules/main-pc-full", json={"retention_count": 0}, headers=AUTH
    ).status_code == 422
    assert client.put(
        "/api/backups/schedules/main-pc-full", json={"retention_count": 366}, headers=AUTH
    ).status_code == 422
    assert client.put(
        "/api/backups/schedules/main-pc-full", json={"interval_minutes": 0}, headers=AUTH
    ).status_code == 422
    null_non_nullable = client.put(
        "/api/backups/schedules/main-pc-full", json={"enabled": None}, headers=AUTH
    )
    assert null_non_nullable.status_code == 422
    assert null_non_nullable.json()["error"]["code"] == "validation_error"
    assert client.put(
        "/api/backups/schedules/does-not-exist", json={"enabled": True}, headers=AUTH
    ).status_code == 404
    assert client.put(
        "/api/backups/schedules/main-pc-full", json={"bogus": 1}, headers=AUTH
    ).status_code == 422

    # State was not changed by failed validation requests.
    assert client.get("/api/backups/schedules").json()["agent_sync_revision"] == 3

    # Simulated process restart: new store from the same SQLite DB sees persisted edits.
    reloaded_store = BackupStore(tmp_path / "data" / "backup.db", now_fn=clock)
    client2, _app2 = make_client(tmp_path, store=reloaded_store, now_fn=clock)
    schedules2 = {item["id"]: item for item in client2.get("/api/backups/schedules").json()["schedules"]}
    persisted = schedules2["main-pc-full"]
    assert persisted["enabled"] is True
    assert persisted["times"] == ["09:30", "20:00"]
    assert persisted["transport"] == "smb"
    assert persisted["retention_count"] == 3
    assert persisted["include_encrypted_env"] is True
    assert persisted["target_host"] == "192.0.2.60"
    assert persisted["target_path"] is None
    assert persisted["interval_minutes"] == 30
    assert client2.get("/api/backups/schedules").json()["agent_sync_revision"] == 3
    assert client2.get("/api/backups/agent-sync").json()["revision"] == 3
    assert client2.get("/api/backups/agent-sync").json()["updated_by"] == "dashboard"


# ---------------------------------------------------------------------------
# Portable Snapshot contents, SQLite safe backup, secrets hygiene, SHA-256
# ---------------------------------------------------------------------------

def _prepare_state_dirs(tmp_path: Path):
    home = tmp_path / "home_agent_state"
    personal = tmp_path / "personal_agent_state"
    paperclip = tmp_path / "paperclip_state"
    (home / "nested").mkdir(parents=True)
    personal.mkdir(parents=True)
    paperclip.mkdir(parents=True)

    (home / "memory.json").write_text('{"note": "home state"}', encoding="utf-8")
    (home / "nested" / "config.yaml").write_text("enabled: true\n", encoding="utf-8")
    (personal / "prefs.json").write_text('{"theme": "obsidian"}', encoding="utf-8")
    (paperclip / "notes.txt").write_text("paperclip state", encoding="utf-8")

    secret_files = [
        home / ".env",
        home / ".env.local",
        home / "server.key",
        home / "cert.pem",
        home / "id_rsa",
        home / "id_ed25519.pub",
        home / "app.apk",
        personal / "nested" / ".env",
        personal / "private.key",
        paperclip / "id_ed25519",
        paperclip / "installer.apk",
    ]
    for path in secret_files:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("SECRET_SHOULD_NEVER_BE_ARCHIVED", encoding="utf-8")
    return home, personal, paperclip


def _prepare_data_dir(data_dir: Path):
    data_dir.mkdir(parents=True, exist_ok=True)
    db_path = data_dir / "clock.db"
    conn = sqlite3.connect(str(db_path))
    conn.execute("PRAGMA journal_mode=WAL;")
    conn.execute("CREATE TABLE alarms (id INTEGER PRIMARY KEY, label TEXT, hour INTEGER)")
    conn.execute("INSERT INTO alarms (label, hour) VALUES ('Wake Up', 6)")
    conn.commit()
    # Keep the WAL connection open while the backup is taken to prove online backup works.
    (data_dir / "registry.json").write_text('{"services": ["dashboard"]}', encoding="utf-8")
    (data_dir / "dashboard_prefs.json").write_text('{"theme": "oled"}', encoding="utf-8")
    (data_dir / "display_state.json").write_text('{"baseline_timeout_ms": 120000}', encoding="utf-8")
    (data_dir / ".env").write_text("API_BEARER_TOKEN=SECRET", encoding="utf-8")
    (data_dir / "leak.key").write_text("SECRET_KEY", encoding="utf-8")
    return conn


def _open_archive(path: Path) -> tuple[dict[str, bytes], dict]:
    files: dict[str, bytes] = {}
    with tarfile.open(path, "r:gz") as archive:
        for member in archive.getmembers():
            if member.isdir():
                continue
            extracted = archive.extractfile(member)
            assert extracted is not None
            files[member.name] = extracted.read()
    manifest = json.loads(files["manifest.json"].decode("utf-8"))
    return files, manifest


def test_snapshot_contents_and_listing(tmp_path):
    clock = Clock(epoch(2026, 1, 15, 12, 0))
    home, personal, paperclip = _prepare_state_dirs(tmp_path)
    settings = make_settings(
        tmp_path,
        home_agent_state_dir=home,
        personal_agent_state_dir=personal,
        paperclip_state_dir=paperclip,
    )
    client, app = make_client(tmp_path, settings=settings, now_fn=clock)
    conn = _prepare_data_dir(settings.data_dir)
    try:
        client.put(
            "/api/backups/schedules/main-pc-full",
            json={
                "enabled": True,
                "target_path": str(tmp_path / "target_main_pc"),
                "retention_count": 7,
                "include_encrypted_env": True,
            },
            headers=AUTH,
        )
        resp = client.post("/api/backups/run", json={"schedule_id": "main-pc-full"}, headers=AUTH)
        assert resp.status_code == 200
        run = resp.json()
        assert run["status"] == "success"
        assert run["synced"] is True
        assert run["dry_run"] is False
        assert run["scope"] == "portable_snapshot"
        assert run["target_host"] == "192.0.2.60"
        assert re.fullmatch(
            r"portable-snapshot-portable_snapshot-v\d{8}-\d{6}-[0-9a-f]{6}\.tar\.gz",
            run["snapshot_filename"],
        )
        assert run["sha256"] and len(run["sha256"]) == 64
        assert set(run["manifest_sections"]) >= {
            "dashboard_state",
            "home_agent_state",
            "personal_agent_state",
            "paperclip_state",
        }

        archive_path = settings.snapshots_dir / run["snapshot_filename"]
        assert archive_path.exists()
        assert archive_path.stat().st_size == run["size_bytes"]
        assert sha256_file(archive_path) == run["sha256"]

        # Local copy target received the exact same snapshot.
        synced_copy = tmp_path / "target_main_pc" / run["snapshot_filename"]
        assert synced_copy.exists()
        assert synced_copy.read_bytes() == archive_path.read_bytes()

        files, manifest = _open_archive(archive_path)
        names = set(files)
        # SQLite database + JSON dashboard state are included.
        assert "manifest.json" in names
        assert "data/clock.db" in names
        assert "data/registry.json" in names
        assert "data/dashboard_prefs.json" in names
        assert "data/display_state.json" in names
        # Portable Snapshot includes configured external non-secret state dirs.
        assert "home_agent_state/memory.json" in names
        assert "home_agent_state/nested/config.yaml" in names
        assert "personal_agent_state/prefs.json" in names
        assert "paperclip_state/notes.txt" in names

        # Strict secrets hygiene: none of these may ever be archived.
        for name in names:
            lowered = name.lower()
            assert not lowered.endswith(".key")
            assert not lowered.endswith(".pem")
            assert not lowered.endswith(".apk")
            assert not lowered.endswith("/.env")
            assert not lowered.endswith("/.env.local")
            assert not Path(lowered).name.startswith("id_rsa")
            assert not Path(lowered).name.startswith("id_ed25519")
            assert ".env" not in lowered
        for excluded in (
            "data/.env",
            "data/leak.key",
            "home_agent_state/.env",
            "home_agent_state/.env.local",
            "home_agent_state/server.key",
            "home_agent_state/cert.pem",
            "home_agent_state/id_rsa",
            "home_agent_state/id_ed25519.pub",
            "home_agent_state/app.apk",
            "personal_agent_state/nested/.env",
            "personal_agent_state/private.key",
            "paperclip_state/id_ed25519",
            "paperclip_state/installer.apk",
        ):
            assert excluded not in names

        # Manifest structure, included sections, per-file SHA-256 hashes.
        assert manifest["version"] == 1
        assert manifest["scope"] == "portable_snapshot"
        assert manifest["schedule_id"] == "main-pc-full"
        assert manifest["created_at_utc"] == "2026-01-15T12:00:00Z"
        assert manifest["include_encrypted_env"] is True
        assert manifest["secrets_excluded"] is True
        assert set(manifest["included_sections"]) >= {
            "dashboard_state",
            "home_agent_state",
            "personal_agent_state",
            "paperclip_state",
        }
        manifest_by_path = {item["path"]: item for item in manifest["files"]}
        for arcname, content in files.items():
            if arcname == "manifest.json":
                continue
            assert arcname in manifest_by_path
            assert manifest_by_path[arcname]["size_bytes"] == len(content)
            assert manifest_by_path[arcname]["sha256"] == hashlib.sha256(content).hexdigest()
        assert manifest["total_files"] == len(manifest["files"])
        assert manifest["total_bytes"] == sum(len(v) for k, v in files.items() if k != "manifest.json")

        # SQLite online backup produced a clean, queryable DB copy including WAL row.
        extracted_db = tmp_path / "extracted_clock.db"
        extracted_db.write_bytes(files["data/clock.db"])
        ext = sqlite3.connect(str(extracted_db))
        try:
            rows = ext.execute("SELECT label, hour FROM alarms").fetchall()
            assert rows == [("Wake Up", 6)]
        finally:
            ext.close()

        # Listing endpoint reports size, SHA-256, timestamp, sections.
        listing = client.get("/api/backups/snapshots").json()
        assert listing["count"] == 1
        item = listing["snapshots"][0]
        assert item["filename"] == run["snapshot_filename"]
        assert item["size_bytes"] == run["size_bytes"]
        assert item["sha256"] == run["sha256"]
        assert item["created_at_utc"] == "2026-01-15T12:00:00Z"
        assert item["scope"] == "portable_snapshot"
        assert item["schedule_id"] == "main-pc-full"
        assert set(item["manifest_sections"]) == set(manifest["included_sections"])

        status = client.get("/api/backups/status").json()
        assert status["snapshot_count"] == 1
        assert status["storage_bytes"] == archive_path.stat().st_size
        assert status["last_success_utc"] == "2026-01-15T12:00:00Z"
        assert len(status["recent_runs"]) == 1
        assert status["recent_runs"][0]["status"] == "success"
    finally:
        conn.close()


def test_dashboard_state_scope_excludes_external_state_dirs(tmp_path):
    clock = Clock(epoch(2026, 1, 15, 12, 0))
    home, personal, paperclip = _prepare_state_dirs(tmp_path)
    settings = make_settings(
        tmp_path,
        home_agent_state_dir=home,
        personal_agent_state_dir=personal,
        paperclip_state_dir=paperclip,
    )
    client, _app = make_client(tmp_path, settings=settings, now_fn=clock)
    conn = _prepare_data_dir(settings.data_dir)
    try:
        client.put(
            "/api/backups/schedules/media-laptop-hourly-dashboard",
            json={"enabled": True, "retention_count": 5},
            headers=AUTH,
        )
        run = client.post(
            "/api/backups/run",
            json={"schedule_id": "media-laptop-hourly-dashboard"},
            headers=AUTH,
        ).json()
        assert run["status"] == "success"
        archive_path = settings.snapshots_dir / run["snapshot_filename"]
        assert re.fullmatch(
            r"portable-snapshot-dashboard_state-v\d{8}-\d{6}-[0-9a-f]{6}\.tar\.gz",
            run["snapshot_filename"],
        )
        files, manifest = _open_archive(archive_path)
        names = set(files)
        assert "data/clock.db" in names
        assert "data/registry.json" in names
        assert "manifest.json" in names
        assert manifest["scope"] == "dashboard_state"
        assert manifest["included_sections"] == ["dashboard_state"]
        assert not any(name.startswith("home_agent_state/") for name in names)
        assert not any(name.startswith("personal_agent_state/") for name in names)
        assert not any(name.startswith("paperclip_state/") for name in names)
    finally:
        conn.close()


def test_non_destructive_timestamped_filenames_back_to_back(tmp_path):
    clock = Clock(epoch(2026, 1, 15, 12, 0))
    client, _app = make_client(tmp_path, now_fn=clock)
    client.put(
        "/api/backups/schedules/main-pc-full",
        json={"enabled": True, "retention_count": 10, "target_path": str(tmp_path / "target")},
        headers=AUTH,
    )
    run1 = client.post("/api/backups/run", json={"schedule_id": "main-pc-full"}, headers=AUTH).json()
    run2 = client.post("/api/backups/run", json={"schedule_id": "main-pc-full"}, headers=AUTH).json()
    assert run1["status"] == "success" and run2["status"] == "success"
    assert run1["snapshot_filename"] != run2["snapshot_filename"]
    path1 = tmp_path / "data" / "snapshots" / run1["snapshot_filename"]
    path2 = tmp_path / "data" / "snapshots" / run2["snapshot_filename"]
    assert path1.exists() and path2.exists()
    # Both snapshots remain intact (two back-to-back runs never overwrite each other).
    assert list((tmp_path / "data" / "snapshots").glob("portable-snapshot-*.tar.gz")) == sorted(
        [path1, path2], key=lambda p: p.name
    ) or len(list((tmp_path / "data" / "snapshots").glob("*.tar.gz"))) == 2
    assert len(list((tmp_path / "target").glob("*.tar.gz"))) == 2
    listing = client.get("/api/backups/snapshots").json()
    assert listing["count"] == 2
    assert {item["filename"] for item in listing["snapshots"]} == {
        run1["snapshot_filename"],
        run2["snapshot_filename"],
    }


def test_dry_run_skips_snapshot_sync_and_retention(tmp_path):
    clock = Clock(epoch(2026, 1, 15, 12, 0))
    transport_calls = []

    async def tracking_transport(*args, **kwargs):
        transport_calls.append(args)
        return {"synced": True, "message": "ok"}

    client, _app = make_client(tmp_path, now_fn=clock, transport_runner=tracking_transport)
    client.put(
        "/api/backups/schedules/main-pc-full",
        json={"enabled": True, "target_path": str(tmp_path / "target")},
        headers=AUTH,
    )
    resp = client.post(
        "/api/backups/run",
        json={"schedule_id": "main-pc-full", "dry_run": True},
        headers=AUTH,
    )
    assert resp.status_code == 200
    run = resp.json()
    assert run["status"] == "dry_run"
    assert run["dry_run"] is True
    assert run["snapshot_filename"] is None
    assert run["sha256"] is None
    assert run["synced"] is False
    assert transport_calls == []
    assert list((tmp_path / "data" / "snapshots").glob("*.tar.gz")) == []
    assert client.get("/api/backups/snapshots").json() == {"snapshots": [], "count": 0}
    assert client.get("/api/backups/status").json()["recent_runs"][0]["status"] == "dry_run"
    assert client.post(
        "/api/backups/run", json={"schedule_id": "missing"}, headers=AUTH
    ).status_code == 404


# ---------------------------------------------------------------------------
# Offline skip, transports, retention
# ---------------------------------------------------------------------------

def test_skipped_host_offline_preserves_snapshot_and_skips_transport(tmp_path):
    clock = Clock(epoch(2026, 1, 15, 12, 0))
    probe_calls = []
    transport_calls = []

    def offline_probe(host, port):
        probe_calls.append((host, port))
        return False

    async def tracking_transport(*args, **kwargs):
        transport_calls.append(args)
        return {"synced": True, "message": "should not be called"}

    client, _app = make_client(
        tmp_path, now_fn=clock, probe=offline_probe, transport_runner=tracking_transport
    )
    client.put(
        "/api/backups/schedules/main-pc-full",
        json={
            "enabled": True,
            "target_host": "192.0.2.61",
            "target_path": "/mnt/main-pc-backups",
            "transport": "rsync_ssh",
        },
        headers=AUTH,
    )
    client.put(
        "/api/backups/schedules/media-laptop-hourly-dashboard",
        json={"enabled": True, "target_host": "192.0.2.51", "retention_count": 24},
        headers=AUTH,
    )

    for schedule_id, expected_host, expected_port in (
        ("main-pc-full", "192.0.2.61", 22),
        ("media-laptop-hourly-dashboard", "192.0.2.51", 445),
    ):
        resp = client.post("/api/backups/run", json={"schedule_id": schedule_id}, headers=AUTH)
        assert resp.status_code == 200
        run = resp.json()
        assert run["status"] == "skipped_host_offline"
        assert run["synced"] is False
        assert run["snapshot_filename"]
        assert run["sha256"]
        assert "offline" in (run["message"] or "").lower()
        archive = tmp_path / "data" / "snapshots" / run["snapshot_filename"]
        assert archive.exists()
        _files, manifest = _open_archive(archive)
        assert manifest["schedule_id"] == schedule_id
        assert (expected_host, expected_port) in probe_calls
    assert transport_calls == []

    status = client.get("/api/backups/status").json()
    assert status["snapshot_count"] == 2
    # No success yet -> enabled schedules are stale, but offline skip is not an error status.
    assert status["stale"] is True
    assert {run["status"] for run in status["recent_runs"]} == {"skipped_host_offline"}
    # Hosts were resolved from host_role env defaults when target_host is unset.
    probe_calls.clear()
    client.put(
        "/api/backups/schedules/media-laptop-full",
        json={"enabled": True, "retention_count": 7},
        headers=AUTH,
    )
    client.post("/api/backups/run", json={"schedule_id": "media-laptop-full"}, headers=AUTH)
    assert ("192.0.2.50", 445) in probe_calls


def test_transport_runner_injection_rsync_and_smb(tmp_path):
    clock = Clock(epoch(2026, 1, 15, 12, 0))
    calls = []

    async def transport_runner(transport, source_path, target_host, target_path, filename):
        calls.append((transport, source_path, target_host, target_path, filename))
        return {"synced": True, "message": f"{transport} ok"}

    client, _app = make_client(tmp_path, now_fn=clock, transport_runner=transport_runner)
    client.put(
        "/api/backups/schedules/main-pc-full",
        json={
            "enabled": True,
            "transport": "smb",
            "target_host": "192.0.2.62",
            "target_path": "//192.0.2.62/backups",
        },
        headers=AUTH,
    )
    smb_run = client.post(
        "/api/backups/run", json={"schedule_id": "main-pc-full"}, headers=AUTH
    ).json()
    assert smb_run["status"] == "success"
    assert smb_run["synced"] is True
    assert smb_run["transport"] == "smb"
    assert calls[-1][0] == "smb"
    assert calls[-1][2] == "192.0.2.62"
    assert calls[-1][3] == "//192.0.2.62/backups"
    assert calls[-1][4] == smb_run["snapshot_filename"]
    assert Path(calls[-1][1]).exists()


def test_rolling_retention_enforced_per_schedule(tmp_path):
    clock = Clock(epoch(2026, 1, 15, 12, 0))
    client, _app = make_client(tmp_path, now_fn=clock)
    client.put(
        "/api/backups/schedules/main-pc-full",
        json={
            "enabled": True,
            "retention_count": 2,
            "target_path": str(tmp_path / "target_main"),
        },
        headers=AUTH,
    )
    filenames = []
    for i in range(3):
        clock.advance(60)
        run = client.post(
            "/api/backups/run", json={"schedule_id": "main-pc-full"}, headers=AUTH
        ).json()
        assert run["status"] == "success"
        filenames.append(run["snapshot_filename"])
    snapshots_dir = tmp_path / "data" / "snapshots"
    remaining = sorted(p.name for p in snapshots_dir.glob("portable-snapshot-*.tar.gz"))
    assert len(remaining) == 2
    assert remaining == sorted(filenames[1:])
    assert not (snapshots_dir / filenames[0]).exists()
    assert (snapshots_dir / filenames[2]).exists()

    # Another schedule/scope has independent retention accounting.
    client.put(
        "/api/backups/schedules/media-laptop-full",
        json={"enabled": True, "retention_count": 1},
        headers=AUTH,
    )
    media_runs = []
    for _ in range(2):
        clock.advance(60)
        run = client.post(
            "/api/backups/run", json={"schedule_id": "media-laptop-full"}, headers=AUTH
        ).json()
        media_runs.append(run["snapshot_filename"])
    remaining_all = sorted(p.name for p in snapshots_dir.glob("portable-snapshot-*.tar.gz"))
    assert len(remaining_all) == 3
    assert filenames[2] in remaining_all
    assert media_runs[1] in remaining_all
    assert media_runs[0] not in remaining_all
    # Local target copies are never deleted by local staging retention.
    assert len(list((tmp_path / "target_main").glob("*.tar.gz"))) == 3


# ---------------------------------------------------------------------------
# Staleness & status
# ---------------------------------------------------------------------------

def test_staleness_flag_over_24_hours(tmp_path):
    clock = Clock(epoch(2026, 1, 15, 12, 0))
    client, _app = make_client(tmp_path, now_fn=clock)

    # Disabled schedules never make status stale.
    initial = client.get("/api/backups/status").json()
    assert initial["stale"] is False
    assert initial["enabled_count"] == 0

    client.put("/api/backups/schedules/main-pc-full", json={"enabled": True}, headers=AUTH)
    no_success = client.get("/api/backups/status").json()
    assert no_success["enabled_count"] == 1
    assert no_success["stale"] is True
    assert no_success["stale_schedule_ids"] == ["main-pc-full"]

    run = client.post(
        "/api/backups/run", json={"schedule_id": "main-pc-full"}, headers=AUTH
    ).json()
    assert run["status"] == "success"
    fresh = client.get("/api/backups/status").json()
    assert fresh["stale"] is False
    assert fresh["stale_schedule_ids"] == []
    assert fresh["last_success_utc"] == "2026-01-15T12:00:00Z"
    assert fresh["snapshot_count"] == 1
    assert fresh["storage_bytes"] > 0
    assert fresh["targets"][0]["last_success_utc"] == "2026-01-15T12:00:00Z"
    assert fresh["targets"][0]["last_run_status"] == "success"
    assert fresh["recent_runs"][0]["status"] == "success"
    assert fresh["agent_sync_revision"] == 2

    # 23 hours later still fresh.
    clock.advance(23 * 3600)
    assert client.get("/api/backups/status").json()["stale"] is False
    # More than 24 hours without a successful run -> stale true.
    clock.advance(2 * 3600)
    old = client.get("/api/backups/status").json()
    assert old["stale"] is True
    assert old["stale_schedule_ids"] == ["main-pc-full"]
    assert old["last_success_utc"] == "2026-01-15T12:00:00Z"

    # A successful run clears stale.
    clock.advance(60)
    rerun = client.post(
        "/api/backups/run", json={"schedule_id": "main-pc-full"}, headers=AUTH
    ).json()
    assert rerun["status"] == "success"
    assert client.get("/api/backups/status").json()["stale"] is False


# ---------------------------------------------------------------------------
# 2-way Dashboard <-> Home Agent sync
# ---------------------------------------------------------------------------

def test_agent_sync_2way_revision_and_conflict_handling(tmp_path):
    clock = Clock(epoch(2026, 1, 15, 12, 0))
    client, _app = make_client(tmp_path, now_fn=clock)

    initial = client.get("/api/backups/agent-sync").json()
    assert initial["revision"] == 1
    assert initial["updated_by"] == "system"
    assert initial["updated_at_utc"] == "2026-01-15T12:00:00Z"
    assert initial["enabled_count"] == 0
    assert len(initial["schedules"]) == 3
    assert initial["active_schedules"] == []
    assert all(item["next_trigger_utc"] is None for item in initial["schedules"])

    # Dashboard enables schedules -> revision increments, updated_by dashboard.
    update = client.put(
        "/api/backups/schedules/main-pc-full", json={"enabled": True}, headers=AUTH
    ).json()
    assert update["agent_sync_revision"] == 2
    assert update["updated_by"] == "dashboard"
    # Dashboard edits propagate canonical revision to GET agent-sync.
    client.put(
        "/api/backups/schedules/media-laptop-full", json={"enabled": True}, headers=AUTH
    )
    client.put(
        "/api/backups/schedules/media-laptop-hourly-dashboard",
        json={"enabled": True},
        headers=AUTH,
    )
    sync_state = client.get("/api/backups/agent-sync").json()
    assert sync_state["revision"] == 4
    assert sync_state["updated_by"] == "dashboard"
    assert sync_state["enabled_count"] == 3
    assert len(sync_state["active_schedules"]) == 3
    by_id = {item["id"]: item for item in sync_state["schedules"]}
    assert by_id["main-pc-full"]["next_trigger_utc"] == "2026-01-15T19:00:00Z"
    assert by_id["media-laptop-full"]["next_trigger_utc"] == "2026-01-15T13:00:00Z"
    assert by_id["media-laptop-hourly-dashboard"]["next_trigger_utc"] == "2026-01-15T13:00:00Z"

    # Home Agent stale revision -> 409 conflict, no mutation.
    conflict = client.post(
        "/api/backups/agent-sync",
        json={
            "expected_revision": 1,
            "schedules": [{"schedule_id": "main-pc-full", "times": ["06:00"]}],
        },
        headers=AUTH,
    )
    assert conflict.status_code == 409
    conflict_body = conflict.json()
    assert conflict_body["error"]["code"] == "revision_conflict"
    assert conflict_body["error"]["current_revision"] == 4
    assert conflict_body["current_revision"] == 4
    assert client.get("/api/backups/agent-sync").json()["revision"] == 4
    assert {
        item["id"]: item for item in client.get("/api/backups/schedules").json()["schedules"]
    }["main-pc-full"]["times"] == ["11:00", "19:00", "23:00"]

    # Home Agent valid push -> applies schedule changes, bumps revision, updated_by home_agent.
    pushed = client.post(
        "/api/backups/agent-sync",
        json={
            "expected_revision": 4,
            "schedules": [
                {
                    "schedule_id": "main-pc-full",
                    "enabled": True,
                    "times": ["08:30", "20:00"],
                    "target_host": "192.0.2.60",
                    "target_path": "/srv/backups",
                    "transport": "rsync_ssh",
                    "retention_count": 4,
                    "include_encrypted_env": True,
                }
            ],
        },
        headers=AUTH,
    )
    assert pushed.status_code == 200
    pushed_body = pushed.json()
    assert pushed_body["revision"] == 5
    assert pushed_body["updated_by"] == "home_agent"
    pushed_by_id = {item["id"]: item for item in pushed_body["schedules"]}
    assert pushed_by_id["main-pc-full"]["times"] == ["08:30", "20:00"]
    assert pushed_by_id["main-pc-full"]["next_trigger_utc"] == "2026-01-15T20:00:00Z"
    assert pushed_by_id["main-pc-full"]["retention_count"] == 4
    assert pushed_by_id["main-pc-full"]["include_encrypted_env"] is True
    assert pushed_by_id["main-pc-full"]["target_path"] == "/srv/backups"
    assert client.get("/api/backups/schedules").json()["agent_sync_revision"] == 5

    # Acknowledge with empty schedules and correct expected_revision still bumps revision.
    ack = client.post(
        "/api/backups/agent-sync",
        json={"expected_revision": 5, "schedules": []},
        headers=AUTH,
    )
    assert ack.status_code == 200
    assert ack.json()["revision"] == 6
    assert ack.json()["updated_by"] == "home_agent"

    # Unknown schedule id rejected atomically without revision change.
    unknown = client.post(
        "/api/backups/agent-sync",
        json={
            "expected_revision": 6,
            "schedules": [
                {"schedule_id": "main-pc-full", "enabled": False},
                {"schedule_id": "nope", "enabled": True},
            ],
        },
        headers=AUTH,
    )
    assert unknown.status_code == 404
    assert unknown.json()["error"]["code"] == "schedule_not_found"
    after_unknown = client.get("/api/backups/agent-sync").json()
    assert after_unknown["revision"] == 6
    assert {
        item["id"]: item for item in after_unknown["schedules"]
    }["main-pc-full"]["enabled"] is True

    # Invalid patch validation.
    bad_times = client.post(
        "/api/backups/agent-sync",
        json={
            "expected_revision": 6,
            "schedules": [{"schedule_id": "main-pc-full", "times": ["25:99"]}],
        },
        headers=AUTH,
    )
    assert bad_times.status_code == 422
    assert bad_times.json()["error"]["code"] == "validation_error"
    bad_null = client.post(
        "/api/backups/agent-sync",
        json={
            "expected_revision": 6,
            "schedules": [{"schedule_id": "main-pc-full", "transport": None}],
        },
        headers=AUTH,
    )
    assert bad_null.status_code == 422

    # Clearing nullable target_path via Home Agent works and persists across reload.
    cleared = client.post(
        "/api/backups/agent-sync",
        json={
            "expected_revision": 6,
            "schedules": [{"schedule_id": "main-pc-full", "target_path": None}],
        },
        headers=AUTH,
    )
    assert cleared.status_code == 200
    assert cleared.json()["revision"] == 7
    reloaded = BackupStore(tmp_path / "data" / "backup.db", now_fn=clock)
    reloaded_schedule = reloaded.get_schedule("main-pc-full")
    assert reloaded_schedule["target_path"] is None
    assert reloaded_schedule["times"] == ["08:30", "20:00"]
    assert reloaded.get_meta()["revision"] == 7
    assert reloaded.get_meta()["updated_by"] == "home_agent"


# ---------------------------------------------------------------------------
# Snapshotter unit helpers
# ---------------------------------------------------------------------------

def test_snapshotter_helpers_secret_patterns_and_prune(tmp_path):
    for excluded in (
        ".env",
        ".env.local",
        ".env.production",
        "server.key",
        "cert.pem",
        "id_rsa",
        "id_rsa.pub",
        "id_ed25519",
        "id_ed25519.pub",
        "installer.apk",
    ):
        assert is_excluded_secret_name(excluded) is True
    for allowed in ("notes.txt", "config.json", "state.db", "README.md"):
        assert is_excluded_secret_name(allowed) is False
    assert is_excluded_secret_path("home_agent_state/nested/.env") is True
    assert is_excluded_secret_path("home_agent_state/nested/ok.json") is False

    clock = epoch(2026, 1, 15, 12, 0)
    data_dir = tmp_path / "data"
    data_dir.mkdir()
    (data_dir / "registry.json").write_text("{}", encoding="utf-8")
    snapshots_dir = data_dir / "snapshots"
    first = create_portable_snapshot(
        data_dir=data_dir, snapshots_dir=snapshots_dir, scope="dashboard_state", now=clock
    )
    second = create_portable_snapshot(
        data_dir=data_dir, snapshots_dir=snapshots_dir, scope="dashboard_state", now=clock + 1
    )
    assert first["filename"] != second["filename"]
    assert Path(first["path"]).exists() and Path(second["path"]).exists()

    items = list_staged_snapshots(snapshots_dir)
    assert len(items) == 2
    assert {item["sha256"] for item in items} == {first["sha256"], second["sha256"]}

    # prune_snapshots keeps newest retention_count files.
    pruned = prune_snapshots(
        snapshots_dir, scope="dashboard_state", schedule_id=None, retention_count=1
    )
    assert len(pruned) == 1
    remaining = list_staged_snapshots(snapshots_dir)
    assert len(remaining) == 1
    assert remaining[0]["filename"] == second["filename"]
