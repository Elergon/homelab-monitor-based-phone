"""SQLite WAL persistence for Clock Alarms and absolute-UTC Timers."""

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


class ClockStore:
    """Thread-safe SQLite store for alarms and timers."""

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
                    CREATE TABLE IF NOT EXISTS alarms (
                        id INTEGER PRIMARY KEY AUTOINCREMENT,
                        label TEXT NOT NULL,
                        hour INTEGER NOT NULL,
                        minute INTEGER NOT NULL,
                        repeat_days TEXT NOT NULL,
                        enabled INTEGER NOT NULL DEFAULT 1,
                        mirror_samsung_clock INTEGER NOT NULL DEFAULT 0,
                        sound_uri TEXT,
                        snoozed_until_utc REAL,
                        ringing INTEGER NOT NULL DEFAULT 0,
                        last_triggered_at_utc REAL,
                        last_triggered_key TEXT,
                        samsung_mirror_status TEXT,
                        created_at_utc REAL NOT NULL,
                        updated_at_utc REAL NOT NULL
                    )
                    """
                )
                conn.execute(
                    """
                    CREATE TABLE IF NOT EXISTS timers (
                        id INTEGER PRIMARY KEY AUTOINCREMENT,
                        label TEXT NOT NULL,
                        duration_seconds INTEGER NOT NULL,
                        expires_at_utc REAL NOT NULL,
                        status TEXT NOT NULL,
                        paused_remaining_seconds REAL,
                        created_at_utc REAL NOT NULL,
                        updated_at_utc REAL NOT NULL
                    )
                    """
                )
                conn.execute(
                    "CREATE INDEX IF NOT EXISTS idx_timers_status_expires "
                    "ON timers(status, expires_at_utc)"
                )
                conn.commit()
            finally:
                conn.close()

    # -- row conversions ---------------------------------------------------
    @staticmethod
    def _row_to_alarm(row: sqlite3.Row) -> dict[str, Any]:
        try:
            repeat_days = json.loads(row["repeat_days"])
            if not isinstance(repeat_days, list):
                repeat_days = []
        except (ValueError, TypeError):
            repeat_days = []
        return {
            "id": int(row["id"]),
            "label": row["label"],
            "hour": int(row["hour"]),
            "minute": int(row["minute"]),
            "repeat_days": [int(day) for day in repeat_days],
            "enabled": bool(row["enabled"]),
            "mirror_samsung_clock": bool(row["mirror_samsung_clock"]),
            "sound_uri": row["sound_uri"],
            "snoozed_until_utc": (
                float(row["snoozed_until_utc"]) if row["snoozed_until_utc"] is not None else None
            ),
            "ringing": bool(row["ringing"]),
            "last_triggered_at_utc": (
                float(row["last_triggered_at_utc"])
                if row["last_triggered_at_utc"] is not None
                else None
            ),
            "last_triggered_key": row["last_triggered_key"],
            "samsung_mirror_status": row["samsung_mirror_status"],
        }

    @staticmethod
    def _row_to_timer(row: sqlite3.Row) -> dict[str, Any]:
        return {
            "id": int(row["id"]),
            "label": row["label"],
            "duration_seconds": int(row["duration_seconds"]),
            "expires_at_utc": float(row["expires_at_utc"]),
            "status": row["status"],
            "paused_remaining_seconds": (
                float(row["paused_remaining_seconds"])
                if row["paused_remaining_seconds"] is not None
                else None
            ),
            "created_at_utc": float(row["created_at_utc"]),
            "updated_at_utc": float(row["updated_at_utc"]),
        }

    # -- alarms ------------------------------------------------------------
    def create_alarm(self, data: dict[str, Any], now: float) -> dict[str, Any]:
        repeat_days = sorted({int(day) for day in (data.get("repeat_days") or [])})
        with self._lock:
            conn = self._connect()
            try:
                cursor = conn.execute(
                    """
                    INSERT INTO alarms (
                        label, hour, minute, repeat_days, enabled, mirror_samsung_clock,
                        sound_uri, snoozed_until_utc, ringing, last_triggered_at_utc,
                        last_triggered_key, samsung_mirror_status, created_at_utc, updated_at_utc
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, NULL, 0, NULL, NULL, ?, ?, ?)
                    """,
                    (
                        str(data["label"]),
                        int(data["hour"]),
                        int(data["minute"]),
                        json.dumps(repeat_days),
                        1 if data.get("enabled", True) else 0,
                        1 if data.get("mirror_samsung_clock", False) else 0,
                        data.get("sound_uri"),
                        data.get("samsung_mirror_status"),
                        float(now),
                        float(now),
                    ),
                )
                conn.commit()
                alarm_id = int(cursor.lastrowid)
            finally:
                conn.close()
        alarm = self.get_alarm(alarm_id)
        assert alarm is not None
        return alarm

    def get_alarm(self, alarm_id: int) -> dict[str, Any] | None:
        with self._lock:
            conn = self._connect()
            try:
                row = conn.execute("SELECT * FROM alarms WHERE id = ?", (int(alarm_id),)).fetchone()
                return self._row_to_alarm(row) if row is not None else None
            finally:
                conn.close()

    def list_alarms(self) -> list[dict[str, Any]]:
        with self._lock:
            conn = self._connect()
            try:
                rows = conn.execute("SELECT * FROM alarms ORDER BY hour, minute, id").fetchall()
                return [self._row_to_alarm(row) for row in rows]
            finally:
                conn.close()

    def update_alarm(self, alarm_id: int, fields: dict[str, Any]) -> dict[str, Any] | None:
        allowed = {
            "label",
            "hour",
            "minute",
            "repeat_days",
            "enabled",
            "mirror_samsung_clock",
            "sound_uri",
            "snoozed_until_utc",
            "ringing",
            "last_triggered_at_utc",
            "last_triggered_key",
            "samsung_mirror_status",
        }
        assignments: list[str] = []
        values: list[Any] = []
        for key, value in fields.items():
            if key not in allowed:
                continue
            if key == "repeat_days":
                value = json.dumps(sorted({int(day) for day in (value or [])}))
            elif key in {"enabled", "mirror_samsung_clock", "ringing"}:
                value = 1 if value else 0
            elif key in {"hour", "minute"}:
                value = int(value)
            elif key in {"snoozed_until_utc", "last_triggered_at_utc"}:
                value = float(value) if value is not None else None
            assignments.append(f"{key} = ?")
            values.append(value)
        with self._lock:
            conn = self._connect()
            try:
                exists = conn.execute("SELECT id FROM alarms WHERE id = ?", (int(alarm_id),)).fetchone()
                if exists is None:
                    return None
                if assignments:
                    values.append(float(fields.get("_now", 0.0)))
                    assignments.append("updated_at_utc = ?")
                    conn.execute(
                        f"UPDATE alarms SET {', '.join(assignments)} WHERE id = ?",
                        (*values, int(alarm_id)),
                    )
                    conn.commit()
            finally:
                conn.close()
        return self.get_alarm(alarm_id)

    def delete_alarm(self, alarm_id: int) -> dict[str, Any] | None:
        with self._lock:
            conn = self._connect()
            try:
                row = conn.execute("SELECT * FROM alarms WHERE id = ?", (int(alarm_id),)).fetchone()
                if row is None:
                    return None
                alarm = self._row_to_alarm(row)
                conn.execute("DELETE FROM alarms WHERE id = ?", (int(alarm_id),))
                conn.commit()
                return alarm
            finally:
                conn.close()

    def mark_alarm_ringing(
        self,
        alarm_id: int,
        now: float,
        trigger_key: str,
        disable_one_shot: bool,
    ) -> dict[str, Any] | None:
        with self._lock:
            conn = self._connect()
            try:
                row = conn.execute("SELECT * FROM alarms WHERE id = ?", (int(alarm_id),)).fetchone()
                if row is None:
                    return None
                enabled = 0 if disable_one_shot else int(row["enabled"])
                conn.execute(
                    """
                    UPDATE alarms
                    SET ringing = 1,
                        enabled = ?,
                        snoozed_until_utc = NULL,
                        last_triggered_at_utc = ?,
                        last_triggered_key = ?,
                        updated_at_utc = ?
                    WHERE id = ?
                    """,
                    (enabled, float(now), trigger_key, float(now), int(alarm_id)),
                )
                conn.commit()
            finally:
                conn.close()
        return self.get_alarm(alarm_id)

    def dismiss_alarm(self, alarm_id: int, now: float) -> dict[str, Any] | None:
        return self.update_alarm(
            alarm_id,
            {
                "ringing": False,
                "snoozed_until_utc": None,
                "_now": now,
            },
        )

    def snooze_alarm(self, alarm_id: int, snooze_until: float, now: float) -> dict[str, Any] | None:
        return self.update_alarm(
            alarm_id,
            {
                "ringing": False,
                "snoozed_until_utc": float(snooze_until),
                "enabled": True,
                "_now": now,
            },
        )

    def set_alarm_mirror_status(self, alarm_id: int, status: str | None, now: float) -> dict[str, Any] | None:
        return self.update_alarm(alarm_id, {"samsung_mirror_status": status, "_now": now})

    # -- timers ------------------------------------------------------------
    def create_timer(
        self, *, label: str, duration_seconds: int, expires_at_utc: float, now: float
    ) -> dict[str, Any]:
        with self._lock:
            conn = self._connect()
            try:
                cursor = conn.execute(
                    """
                    INSERT INTO timers (
                        label, duration_seconds, expires_at_utc, status,
                        paused_remaining_seconds, created_at_utc, updated_at_utc
                    ) VALUES (?, ?, ?, 'running', NULL, ?, ?)
                    """,
                    (
                        label,
                        int(duration_seconds),
                        float(expires_at_utc),
                        float(now),
                        float(now),
                    ),
                )
                conn.commit()
                timer_id = int(cursor.lastrowid)
            finally:
                conn.close()
        timer = self.get_timer(timer_id)
        assert timer is not None
        return timer

    def get_timer(self, timer_id: int) -> dict[str, Any] | None:
        with self._lock:
            conn = self._connect()
            try:
                row = conn.execute("SELECT * FROM timers WHERE id = ?", (int(timer_id),)).fetchone()
                return self._row_to_timer(row) if row is not None else None
            finally:
                conn.close()

    def list_timers(self) -> list[dict[str, Any]]:
        with self._lock:
            conn = self._connect()
            try:
                rows = conn.execute("SELECT * FROM timers ORDER BY id").fetchall()
                return [self._row_to_timer(row) for row in rows]
            finally:
                conn.close()

    def update_timer(self, timer_id: int, fields: dict[str, Any], now: float) -> dict[str, Any] | None:
        allowed = {"label", "duration_seconds", "expires_at_utc", "status", "paused_remaining_seconds"}
        assignments: list[str] = []
        values: list[Any] = []
        for key, value in fields.items():
            if key not in allowed:
                continue
            if key in {"expires_at_utc", "paused_remaining_seconds"}:
                value = float(value) if value is not None else None
            elif key == "duration_seconds":
                value = int(value)
            assignments.append(f"{key} = ?")
            values.append(value)
        with self._lock:
            conn = self._connect()
            try:
                exists = conn.execute("SELECT id FROM timers WHERE id = ?", (int(timer_id),)).fetchone()
                if exists is None:
                    return None
                if assignments:
                    assignments.append("updated_at_utc = ?")
                    values.append(float(now))
                    conn.execute(
                        f"UPDATE timers SET {', '.join(assignments)} WHERE id = ?",
                        (*values, int(timer_id)),
                    )
                    conn.commit()
            finally:
                conn.close()
        return self.get_timer(timer_id)

    def delete_timer(self, timer_id: int) -> dict[str, Any] | None:
        with self._lock:
            conn = self._connect()
            try:
                row = conn.execute("SELECT * FROM timers WHERE id = ?", (int(timer_id),)).fetchone()
                if row is None:
                    return None
                timer = self._row_to_timer(row)
                conn.execute("DELETE FROM timers WHERE id = ?", (int(timer_id),))
                conn.commit()
                return timer
            finally:
                conn.close()

    def find_due_timers(self, now: float) -> list[dict[str, Any]]:
        with self._lock:
            conn = self._connect()
            try:
                rows = conn.execute(
                    "SELECT * FROM timers WHERE status = 'running' AND expires_at_utc <= ? "
                    "ORDER BY expires_at_utc, id",
                    (float(now),),
                ).fetchall()
                return [self._row_to_timer(row) for row in rows]
            finally:
                conn.close()

    def mark_timer_ringing(self, timer_id: int, now: float) -> dict[str, Any] | None:
        return self.update_timer(timer_id, {"status": "ringing"}, now)
