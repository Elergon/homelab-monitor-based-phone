"""SQLite WAL store for cctv-bridge events, reconnect telemetry, and Phase 2 alerts."""

from __future__ import annotations

import json
import os
import sqlite3
import threading
from pathlib import Path
from typing import Any

SQLITE_PRAGMAS = (
    "PRAGMA journal_mode=WAL;",
    "PRAGMA synchronous=NORMAL;",
    "PRAGMA foreign_keys=ON;",
)


def _connect(db_path: Path) -> sqlite3.Connection:
    db_path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(str(db_path), timeout=10.0)
    conn.row_factory = sqlite3.Row
    for pragma in SQLITE_PRAGMAS:
        conn.execute(pragma)
    return conn


class CctvStore:
    def __init__(self, db_path: str | os.PathLike[str]) -> None:
        self.db_path = Path(db_path)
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
                    CREATE TABLE IF NOT EXISTS camera_events (
                        id INTEGER PRIMARY KEY AUTOINCREMENT,
                        camera_id TEXT NOT NULL,
                        event_type TEXT NOT NULL,
                        timestamp_utc REAL NOT NULL,
                        detail TEXT
                    )
                    """
                )
                conn.execute(
                    """
                    CREATE TABLE IF NOT EXISTS reconnect_telemetry (
                        id INTEGER PRIMARY KEY AUTOINCREMENT,
                        camera_id TEXT NOT NULL,
                        timestamp_utc REAL NOT NULL,
                        event_type TEXT NOT NULL,
                        reconnect_attempts INTEGER NOT NULL DEFAULT 0,
                        backoff_seconds REAL,
                        signal_drop_count INTEGER NOT NULL DEFAULT 0,
                        detail TEXT
                    )
                    """
                )
                conn.execute(
                    """
                    CREATE TABLE IF NOT EXISTS camera_alerts (
                        id INTEGER PRIMARY KEY AUTOINCREMENT,
                        camera_id TEXT NOT NULL,
                        alert_type TEXT NOT NULL,
                        verdict TEXT,
                        created_at_utc REAL NOT NULL,
                        snapshot_path TEXT,
                        payload_json TEXT
                    )
                    """
                )
                conn.commit()
            finally:
                conn.close()

    def record_event(
        self, camera_id: str, event_type: str, timestamp_utc: float, detail: str | None = None
    ) -> int:
        with self._lock:
            conn = self._connect()
            try:
                cursor = conn.execute(
                    "INSERT INTO camera_events (camera_id, event_type, timestamp_utc, detail) "
                    "VALUES (?, ?, ?, ?)",
                    (camera_id, event_type, float(timestamp_utc), detail),
                )
                conn.commit()
                return int(cursor.lastrowid)
            finally:
                conn.close()

    def list_events(self, camera_id: str | None = None, limit: int = 50) -> list[dict[str, Any]]:
        with self._lock:
            conn = self._connect()
            try:
                if camera_id:
                    rows = conn.execute(
                        "SELECT * FROM camera_events WHERE camera_id = ? ORDER BY id DESC LIMIT ?",
                        (camera_id, int(limit)),
                    ).fetchall()
                else:
                    rows = conn.execute(
                        "SELECT * FROM camera_events ORDER BY id DESC LIMIT ?", (int(limit),)
                    ).fetchall()
                return [dict(row) for row in rows]
            finally:
                conn.close()

    def record_telemetry(
        self,
        *,
        camera_id: str,
        event_type: str,
        timestamp_utc: float,
        reconnect_attempts: int,
        backoff_seconds: float | None,
        signal_drop_count: int,
        detail: str | None = None,
    ) -> int:
        with self._lock:
            conn = self._connect()
            try:
                cursor = conn.execute(
                    """
                    INSERT INTO reconnect_telemetry (
                        camera_id, timestamp_utc, event_type, reconnect_attempts,
                        backoff_seconds, signal_drop_count, detail
                    ) VALUES (?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        camera_id,
                        float(timestamp_utc),
                        event_type,
                        int(reconnect_attempts),
                        None if backoff_seconds is None else float(backoff_seconds),
                        int(signal_drop_count),
                        detail,
                    ),
                )
                conn.commit()
                return int(cursor.lastrowid)
            finally:
                conn.close()

    def list_telemetry(self, camera_id: str | None = None, limit: int = 50) -> list[dict[str, Any]]:
        with self._lock:
            conn = self._connect()
            try:
                if camera_id:
                    rows = conn.execute(
                        "SELECT * FROM reconnect_telemetry WHERE camera_id = ? "
                        "ORDER BY id DESC LIMIT ?",
                        (camera_id, int(limit)),
                    ).fetchall()
                else:
                    rows = conn.execute(
                        "SELECT * FROM reconnect_telemetry ORDER BY id DESC LIMIT ?", (int(limit),)
                    ).fetchall()
                return [dict(row) for row in rows]
            finally:
                conn.close()

    def insert_alert(
        self,
        *,
        camera_id: str,
        alert_type: str,
        verdict: str | None,
        created_at_utc: float,
        snapshot_path: str | None = None,
        payload: dict[str, Any] | None = None,
    ) -> int:
        with self._lock:
            conn = self._connect()
            try:
                cursor = conn.execute(
                    """
                    INSERT INTO camera_alerts (
                        camera_id, alert_type, verdict, created_at_utc, snapshot_path, payload_json
                    ) VALUES (?, ?, ?, ?, ?, ?)
                    """,
                    (
                        camera_id,
                        alert_type,
                        verdict,
                        float(created_at_utc),
                        snapshot_path,
                        json.dumps(payload) if payload is not None else None,
                    ),
                )
                conn.commit()
                return int(cursor.lastrowid)
            finally:
                conn.close()

    def list_alerts(self, camera_id: str, limit: int = 50) -> list[dict[str, Any]]:
        with self._lock:
            conn = self._connect()
            try:
                rows = conn.execute(
                    "SELECT * FROM camera_alerts WHERE camera_id = ? ORDER BY id DESC LIMIT ?",
                    (camera_id, int(limit)),
                ).fetchall()
                alerts = []
                for row in rows:
                    item = dict(row)
                    payload_raw = item.pop("payload_json", None)
                    try:
                        item["payload"] = json.loads(payload_raw) if payload_raw else None
                    except (ValueError, TypeError):
                        item["payload"] = None
                    alerts.append(item)
                return alerts
            finally:
                conn.close()
