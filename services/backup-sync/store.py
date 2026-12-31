"""SQLite WAL persistence for Backup Schedules, backup runs, and 2-way agent sync meta."""

from __future__ import annotations

import json
import os
import sqlite3
import threading
import time
from pathlib import Path
from typing import Any

SQLITE_PRAGMAS = (
    "PRAGMA journal_mode=WAL;",
    "PRAGMA synchronous=NORMAL;",
    "PRAGMA foreign_keys=ON;",
)


def build_default_schedules(default_enabled: bool = False) -> list[dict[str, Any]]:
    """The 3 editable built-in Backup Schedule presets (inactive by default)."""
    return [
        {
            "id": "main-pc-full",
            "name": "Main PC Full Portable Snapshot",
            "host_role": "worker",
            "scope": "portable_snapshot",
            "times": ["11:00", "19:00", "23:00"],
            "interval_minutes": None,
            "retention_count": 7,
            "transport": "local_copy",
            "target_host": None,
            "target_path": None,
            "include_encrypted_env": False,
            "enabled": bool(default_enabled),
        },
        {
            "id": "media-laptop-full",
            "name": "Media Laptop Full Portable Snapshot",
            "host_role": "intermittent",
            "scope": "portable_snapshot",
            "times": ["13:00", "21:00", "01:00"],
            "interval_minutes": None,
            "retention_count": 7,
            "transport": "local_copy",
            "target_host": None,
            "target_path": None,
            "include_encrypted_env": False,
            "enabled": bool(default_enabled),
        },
        {
            "id": "media-laptop-hourly-dashboard",
            "name": "Media Laptop Hourly Dashboard State",
            "host_role": "intermittent",
            "scope": "dashboard_state",
            "times": [],
            "interval_minutes": 60,
            "retention_count": 24,
            "transport": "local_copy",
            "target_host": None,
            "target_path": None,
            "include_encrypted_env": False,
            "enabled": bool(default_enabled),
        },
    ]


class ScheduleNotFoundError(KeyError):
    pass


class RevisionConflictError(Exception):
    def __init__(self, current_revision: int) -> None:
        super().__init__(f"revision conflict: current revision is {current_revision}")
        self.current_revision = int(current_revision)


def _connect(db_path: Path) -> sqlite3.Connection:
    db_path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(str(db_path), timeout=10.0)
    conn.row_factory = sqlite3.Row
    for pragma in SQLITE_PRAGMAS:
        conn.execute(pragma)
    return conn


class BackupStore:
    """Thread-safe SQLite store for Backup Schedules and Backup Runs."""

    SCHEDULE_FIELDS = {
        "enabled",
        "times",
        "interval_minutes",
        "target_host",
        "target_path",
        "transport",
        "retention_count",
        "include_encrypted_env",
    }

    def __init__(
        self,
        db_path: str | os.PathLike[str],
        *,
        default_enabled: bool = False,
        now_fn=time.time,
    ) -> None:
        self.db_path = Path(db_path)
        self.default_enabled = bool(default_enabled)
        self.now_fn = now_fn
        self._lock = threading.RLock()
        self._init_db()

    def _connect(self) -> sqlite3.Connection:
        return _connect(self.db_path)

    def _init_db(self) -> None:
        with self._lock:
            conn = self._connect()
            try:
                conn.execute(
                    """
                    CREATE TABLE IF NOT EXISTS schedules (
                        id TEXT PRIMARY KEY,
                        name TEXT NOT NULL,
                        host_role TEXT NOT NULL,
                        scope TEXT NOT NULL,
                        times_json TEXT NOT NULL,
                        interval_minutes INTEGER,
                        retention_count INTEGER NOT NULL,
                        transport TEXT NOT NULL,
                        target_host TEXT,
                        target_path TEXT,
                        include_encrypted_env INTEGER NOT NULL DEFAULT 0,
                        enabled INTEGER NOT NULL DEFAULT 0,
                        created_at_utc REAL NOT NULL,
                        updated_at_utc REAL NOT NULL
                    )
                    """
                )
                conn.execute(
                    """
                    CREATE TABLE IF NOT EXISTS backup_runs (
                        id INTEGER PRIMARY KEY AUTOINCREMENT,
                        schedule_id TEXT NOT NULL,
                        started_at_utc REAL NOT NULL,
                        finished_at_utc REAL,
                        status TEXT NOT NULL,
                        dry_run INTEGER NOT NULL DEFAULT 0,
                        scope TEXT NOT NULL,
                        snapshot_filename TEXT,
                        snapshot_path TEXT,
                        size_bytes INTEGER,
                        sha256 TEXT,
                        synced INTEGER NOT NULL DEFAULT 0,
                        target_host TEXT,
                        target_path TEXT,
                        transport TEXT,
                        message TEXT,
                        manifest_sections_json TEXT
                    )
                    """
                )
                conn.execute(
                    """
                    CREATE TABLE IF NOT EXISTS agent_sync_meta (
                        id INTEGER PRIMARY KEY CHECK (id = 1),
                        revision INTEGER NOT NULL,
                        updated_by TEXT NOT NULL,
                        updated_at_utc REAL NOT NULL
                    )
                    """
                )
                now = float(self.now_fn())
                row = conn.execute("SELECT COUNT(*) AS count FROM schedules").fetchone()
                if int(row["count"]) == 0:
                    for preset in build_default_schedules(self.default_enabled):
                        conn.execute(
                            """
                            INSERT INTO schedules (
                                id, name, host_role, scope, times_json, interval_minutes,
                                retention_count, transport, target_host, target_path,
                                include_encrypted_env, enabled, created_at_utc, updated_at_utc
                            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                            """,
                            (
                                preset["id"],
                                preset["name"],
                                preset["host_role"],
                                preset["scope"],
                                json.dumps(preset["times"]),
                                preset["interval_minutes"],
                                preset["retention_count"],
                                preset["transport"],
                                preset["target_host"],
                                preset["target_path"],
                                1 if preset["include_encrypted_env"] else 0,
                                1 if preset["enabled"] else 0,
                                now,
                                now,
                            ),
                        )
                meta = conn.execute("SELECT id FROM agent_sync_meta WHERE id = 1").fetchone()
                if meta is None:
                    conn.execute(
                        "INSERT INTO agent_sync_meta (id, revision, updated_by, updated_at_utc) "
                        "VALUES (1, 1, 'system', ?)",
                        (now,),
                    )
                conn.commit()
            finally:
                conn.close()

    @staticmethod
    def _row_to_schedule(row: sqlite3.Row) -> dict[str, Any]:
        try:
            times = json.loads(row["times_json"])
            if not isinstance(times, list):
                times = []
        except (ValueError, TypeError):
            times = []
        return {
            "id": row["id"],
            "name": row["name"],
            "host_role": row["host_role"],
            "scope": row["scope"],
            "times": [str(item) for item in times],
            "interval_minutes": (
                int(row["interval_minutes"]) if row["interval_minutes"] is not None else None
            ),
            "retention_count": int(row["retention_count"]),
            "transport": row["transport"],
            "target_host": row["target_host"],
            "target_path": row["target_path"],
            "include_encrypted_env": bool(row["include_encrypted_env"]),
            "enabled": bool(row["enabled"]),
            "created_at_utc": float(row["created_at_utc"]),
            "updated_at_utc": float(row["updated_at_utc"]),
        }

    @staticmethod
    def _row_to_run(row: sqlite3.Row) -> dict[str, Any]:
        try:
            sections = json.loads(row["manifest_sections_json"] or "[]")
            if not isinstance(sections, list):
                sections = []
        except (ValueError, TypeError):
            sections = []
        return {
            "id": int(row["id"]),
            "schedule_id": row["schedule_id"],
            "started_at_utc": float(row["started_at_utc"]),
            "finished_at_utc": (
                float(row["finished_at_utc"]) if row["finished_at_utc"] is not None else None
            ),
            "status": row["status"],
            "dry_run": bool(row["dry_run"]),
            "scope": row["scope"],
            "snapshot_filename": row["snapshot_filename"],
            "snapshot_path": row["snapshot_path"],
            "size_bytes": int(row["size_bytes"]) if row["size_bytes"] is not None else None,
            "sha256": row["sha256"],
            "synced": bool(row["synced"]),
            "target_host": row["target_host"],
            "target_path": row["target_path"],
            "transport": row["transport"],
            "message": row["message"],
            "manifest_sections": sections,
        }

    def _get_meta_conn(self, conn: sqlite3.Connection) -> dict[str, Any]:
        row = conn.execute("SELECT * FROM agent_sync_meta WHERE id = 1").fetchone()
        if row is None:
            now = float(self.now_fn())
            conn.execute(
                "INSERT INTO agent_sync_meta (id, revision, updated_by, updated_at_utc) "
                "VALUES (1, 1, 'system', ?)",
                (now,),
            )
            return {"revision": 1, "updated_by": "system", "updated_at_utc": now}
        return {
            "revision": int(row["revision"]),
            "updated_by": row["updated_by"],
            "updated_at_utc": float(row["updated_at_utc"]),
        }

    def get_meta(self) -> dict[str, Any]:
        with self._lock:
            conn = self._connect()
            try:
                return self._get_meta_conn(conn)
            finally:
                conn.close()

    def list_schedules(self) -> list[dict[str, Any]]:
        with self._lock:
            conn = self._connect()
            try:
                rows = conn.execute("SELECT * FROM schedules ORDER BY rowid").fetchall()
                return [self._row_to_schedule(row) for row in rows]
            finally:
                conn.close()

    def get_schedule(self, schedule_id: str) -> dict[str, Any] | None:
        with self._lock:
            conn = self._connect()
            try:
                row = conn.execute("SELECT * FROM schedules WHERE id = ?", (schedule_id,)).fetchone()
                return self._row_to_schedule(row) if row is not None else None
            finally:
                conn.close()

    def _apply_fields(
        self, conn: sqlite3.Connection, schedule_id: str, fields: dict[str, Any], now: float
    ) -> bool:
        exists = conn.execute("SELECT id FROM schedules WHERE id = ?", (schedule_id,)).fetchone()
        if exists is None:
            return False
        assignments: list[str] = []
        values: list[Any] = []
        for key, value in fields.items():
            if key not in self.SCHEDULE_FIELDS:
                continue
            column = "times_json" if key == "times" else key
            if key == "times":
                value = json.dumps(list(value or []))
            elif key in {"enabled", "include_encrypted_env"}:
                value = 1 if value else 0
            elif key in {"interval_minutes", "retention_count"}:
                value = None if value is None else int(value)
            assignments.append(f"{column} = ?")
            values.append(value)
        assignments.append("updated_at_utc = ?")
        values.append(float(now))
        values.append(schedule_id)
        conn.execute(
            f"UPDATE schedules SET {', '.join(assignments)} WHERE id = ?", tuple(values)
        )
        return True

    def update_schedule(
        self,
        schedule_id: str,
        fields: dict[str, Any],
        *,
        updated_by: str,
        now: float,
    ) -> tuple[dict[str, Any], dict[str, Any]]:
        """Atomically update a schedule and increment agent_sync_revision."""
        with self._lock:
            conn = self._connect()
            try:
                conn.execute("BEGIN IMMEDIATE")
                if not self._apply_fields(conn, schedule_id, fields, now):
                    conn.rollback()
                    raise ScheduleNotFoundError(schedule_id)
                meta = self._get_meta_conn(conn)
                revision = int(meta["revision"]) + 1
                conn.execute(
                    "UPDATE agent_sync_meta SET revision = ?, updated_by = ?, updated_at_utc = ? "
                    "WHERE id = 1",
                    (revision, updated_by, float(now)),
                )
                conn.commit()
                row = conn.execute("SELECT * FROM schedules WHERE id = ?", (schedule_id,)).fetchone()
                meta_row = conn.execute("SELECT * FROM agent_sync_meta WHERE id = 1").fetchone()
                return self._row_to_schedule(row), {
                    "revision": int(meta_row["revision"]),
                    "updated_by": meta_row["updated_by"],
                    "updated_at_utc": float(meta_row["updated_at_utc"]),
                }
            except Exception:
                try:
                    conn.rollback()
                except sqlite3.Error:
                    pass
                raise
            finally:
                conn.close()

    def apply_agent_sync(
        self,
        expected_revision: int,
        updates: list[tuple[str, dict[str, Any]]],
        *,
        updated_by: str,
        now: float,
    ) -> dict[str, Any]:
        """Atomically apply Home Agent schedule updates with optimistic revision check."""
        with self._lock:
            conn = self._connect()
            try:
                conn.execute("BEGIN IMMEDIATE")
                meta = self._get_meta_conn(conn)
                current = int(meta["revision"])
                if int(expected_revision) != current:
                    conn.rollback()
                    raise RevisionConflictError(current)
                for schedule_id, fields in updates:
                    row = conn.execute(
                        "SELECT id FROM schedules WHERE id = ?", (schedule_id,)
                    ).fetchone()
                    if row is None:
                        conn.rollback()
                        raise ScheduleNotFoundError(schedule_id)
                for schedule_id, fields in updates:
                    self._apply_fields(conn, schedule_id, fields, now)
                new_revision = current + 1
                conn.execute(
                    "UPDATE agent_sync_meta SET revision = ?, updated_by = ?, updated_at_utc = ? "
                    "WHERE id = 1",
                    (new_revision, updated_by, float(now)),
                )
                conn.commit()
                meta_new = self._get_meta_conn(conn)
                rows = conn.execute("SELECT * FROM schedules ORDER BY rowid").fetchall()
                return {
                    "revision": int(meta_new["revision"]),
                    "updated_by": meta_new["updated_by"],
                    "updated_at_utc": float(meta_new["updated_at_utc"]),
                    "schedules": [self._row_to_schedule(row) for row in rows],
                }
            except Exception:
                try:
                    conn.rollback()
                except sqlite3.Error:
                    pass
                raise
            finally:
                conn.close()

    # -- backup runs -------------------------------------------------------
    def insert_run(self, run: dict[str, Any]) -> dict[str, Any]:
        with self._lock:
            conn = self._connect()
            try:
                cursor = conn.execute(
                    """
                    INSERT INTO backup_runs (
                        schedule_id, started_at_utc, finished_at_utc, status, dry_run,
                        scope, snapshot_filename, snapshot_path, size_bytes, sha256,
                        synced, target_host, target_path, transport, message,
                        manifest_sections_json
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        run["schedule_id"],
                        float(run["started_at_utc"]),
                        None if run.get("finished_at_utc") is None else float(run["finished_at_utc"]),
                        run["status"],
                        1 if run.get("dry_run") else 0,
                        run.get("scope", "portable_snapshot"),
                        run.get("snapshot_filename"),
                        run.get("snapshot_path"),
                        None if run.get("size_bytes") is None else int(run["size_bytes"]),
                        run.get("sha256"),
                        1 if run.get("synced") else 0,
                        run.get("target_host"),
                        run.get("target_path"),
                        run.get("transport"),
                        run.get("message"),
                        json.dumps(list(run.get("manifest_sections") or [])),
                    ),
                )
                conn.commit()
                run_id = int(cursor.lastrowid)
                row = conn.execute("SELECT * FROM backup_runs WHERE id = ?", (run_id,)).fetchone()
                return self._row_to_run(row)
            finally:
                conn.close()

    def list_runs(self, limit: int = 20) -> list[dict[str, Any]]:
        with self._lock:
            conn = self._connect()
            try:
                rows = conn.execute(
                    "SELECT * FROM backup_runs ORDER BY id DESC LIMIT ?", (int(limit),)
                ).fetchall()
                return [self._row_to_run(row) for row in rows]
            finally:
                conn.close()

    def last_success_for_schedule(self, schedule_id: str) -> dict[str, Any] | None:
        with self._lock:
            conn = self._connect()
            try:
                row = conn.execute(
                    "SELECT * FROM backup_runs WHERE schedule_id = ? AND status = 'success' "
                    "ORDER BY finished_at_utc DESC, id DESC LIMIT 1",
                    (schedule_id,),
                ).fetchone()
                return self._row_to_run(row) if row is not None else None
            finally:
                conn.close()

    def latest_success_run(self) -> dict[str, Any] | None:
        with self._lock:
            conn = self._connect()
            try:
                row = conn.execute(
                    "SELECT * FROM backup_runs WHERE status = 'success' "
                    "ORDER BY finished_at_utc DESC, id DESC LIMIT 1"
                ).fetchone()
                return self._row_to_run(row) if row is not None else None
            finally:
                conn.close()
