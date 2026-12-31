"""Atomic persistence helpers and the Thermal Guard SQLite event log."""

from __future__ import annotations

import json
import os
import sqlite3
import threading
from pathlib import Path
from typing import Any

_ATOMIC_LOCK = threading.RLock()

SQLITE_PRAGMAS = (
    "PRAGMA journal_mode=WAL;",
    "PRAGMA synchronous=NORMAL;",
    "PRAGMA foreign_keys=ON;",
)


def atomic_write_json(path: str | os.PathLike[str], payload: Any) -> None:
    """Atomically write JSON using temp file + flush + fsync + os.replace."""
    target = Path(path)
    target.parent.mkdir(parents=True, exist_ok=True)
    tmp = target.with_name(f"{target.name}.tmp.{os.getpid()}")
    data = json.dumps(payload, indent=2, sort_keys=True, ensure_ascii=False)
    with _ATOMIC_LOCK:
        try:
            with open(tmp, "w", encoding="utf-8") as handle:
                handle.write(data)
                handle.flush()
                os.fsync(handle.fileno())
            os.replace(tmp, target)
            try:
                dir_fd = os.open(str(target.parent), os.O_RDONLY)
                try:
                    os.fsync(dir_fd)
                finally:
                    os.close(dir_fd)
            except OSError:
                # Directory fsync is not supported on every platform (e.g. Windows).
                pass
        finally:
            if tmp.exists():
                try:
                    tmp.unlink()
                except OSError:
                    pass


def read_json(path: str | os.PathLike[str], default: Any = None) -> Any:
    """Read JSON from disk, returning default when missing or corrupt."""
    target = Path(path)
    try:
        with open(target, "r", encoding="utf-8") as handle:
            return json.load(handle)
    except (FileNotFoundError, OSError, ValueError, json.JSONDecodeError):
        return default


def _connect(db_path: Path) -> sqlite3.Connection:
    db_path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(str(db_path), timeout=10.0)
    conn.row_factory = sqlite3.Row
    for pragma in SQLITE_PRAGMAS:
        conn.execute(pragma)
    return conn


class ThermalEventStore:
    """SQLite WAL store for Thermal Guard warning/critical events."""

    def __init__(self, db_path: str | os.PathLike[str]) -> None:
        self.db_path = Path(db_path)
        self._lock = threading.RLock()
        self.init_db()

    def _connect(self) -> sqlite3.Connection:
        return _connect(self.db_path)

    def init_db(self) -> None:
        with self._lock:
            conn = self._connect()
            try:
                conn.execute(
                    """
                    CREATE TABLE IF NOT EXISTS thermal_events (
                        id INTEGER PRIMARY KEY AUTOINCREMENT,
                        timestamp_utc TEXT NOT NULL,
                        state TEXT NOT NULL,
                        temperature_c REAL NOT NULL,
                        warn_c REAL NOT NULL,
                        critical_c REAL NOT NULL,
                        message TEXT NOT NULL,
                        battery_percentage REAL,
                        recorded_at_epoch REAL NOT NULL
                    )
                    """
                )
                conn.execute(
                    "CREATE INDEX IF NOT EXISTS idx_thermal_events_recorded "
                    "ON thermal_events(recorded_at_epoch DESC)"
                )
                conn.commit()
            finally:
                conn.close()

    def record_event(
        self,
        *,
        timestamp_utc: str,
        state: str,
        temperature_c: float,
        warn_c: float,
        critical_c: float,
        message: str,
        battery_percentage: float | None,
        recorded_at_epoch: float,
    ) -> int:
        with self._lock:
            conn = self._connect()
            try:
                cursor = conn.execute(
                    """
                    INSERT INTO thermal_events (
                        timestamp_utc, state, temperature_c, warn_c, critical_c,
                        message, battery_percentage, recorded_at_epoch
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        timestamp_utc,
                        state,
                        float(temperature_c),
                        float(warn_c),
                        float(critical_c),
                        message,
                        None if battery_percentage is None else float(battery_percentage),
                        float(recorded_at_epoch),
                    ),
                )
                conn.commit()
                return int(cursor.lastrowid)
            finally:
                conn.close()

    def list_events(self, limit: int = 50) -> list[dict[str, Any]]:
        with self._lock:
            conn = self._connect()
            try:
                rows = conn.execute(
                    "SELECT * FROM thermal_events ORDER BY id DESC LIMIT ?",
                    (int(limit),),
                ).fetchall()
                return [dict(row) for row in rows]
            finally:
                conn.close()

    def count_events(self) -> int:
        with self._lock:
            conn = self._connect()
            try:
                row = conn.execute("SELECT COUNT(*) AS count FROM thermal_events").fetchone()
                return int(row["count"]) if row is not None else 0
            finally:
                conn.close()
