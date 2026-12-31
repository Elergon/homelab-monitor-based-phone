"""SQLite WAL persistence for the Connectivity Blackbox, LAN Sweep, and speedtests."""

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


def _row_to_sample(row: sqlite3.Row) -> dict[str, Any]:
    return {
        "id": int(row["id"]),
        "timestamp_utc": float(row["timestamp_utc"]),
        "target": row["target"],
        "online": bool(row["online"]),
        "latency_ms": float(row["latency_ms"]) if row["latency_ms"] is not None else None,
    }


def _row_to_outage(row: sqlite3.Row) -> dict[str, Any]:
    return {
        "id": int(row["id"]),
        "target": row["target"],
        "started_at_utc": float(row["started_at_utc"]),
        "ended_at_utc": float(row["ended_at_utc"]) if row["ended_at_utc"] is not None else None,
        "duration_seconds": float(row["duration_seconds"] or 0.0),
        "ongoing": bool(row["ongoing"]),
    }


def _row_to_sweep(row: sqlite3.Row) -> dict[str, Any]:
    try:
        active_ips = json.loads(row["active_ips"])
        if not isinstance(active_ips, list):
            active_ips = []
    except (ValueError, TypeError):
        active_ips = []
    return {
        "id": int(row["id"]),
        "scanned_at_utc": float(row["scanned_at_utc"]),
        "subnet": row["subnet"],
        "method": row["method"],
        "device_count": int(row["device_count"]),
        "active_ips": [str(ip) for ip in active_ips],
        "duration_ms": float(row["duration_ms"] or 0.0),
    }


def _row_to_speedtest(row: sqlite3.Row) -> dict[str, Any]:
    return {
        "id": int(row["id"]),
        "tested_at_utc": float(row["tested_at_utc"]),
        "download_mbps": float(row["download_mbps"]) if row["download_mbps"] is not None else None,
        "latency_ms": float(row["latency_ms"]) if row["latency_ms"] is not None else None,
        "source": row["source"],
    }


class NetworkStore:
    """Thread-safe SQLite store for network monitoring state."""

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
                    CREATE TABLE IF NOT EXISTS wan_samples (
                        id INTEGER PRIMARY KEY AUTOINCREMENT,
                        timestamp_utc REAL NOT NULL,
                        target TEXT NOT NULL,
                        online INTEGER NOT NULL,
                        latency_ms REAL
                    )
                    """
                )
                conn.execute(
                    "CREATE INDEX IF NOT EXISTS idx_wan_samples_timestamp "
                    "ON wan_samples(timestamp_utc)"
                )
                conn.execute(
                    """
                    CREATE TABLE IF NOT EXISTS outages (
                        id INTEGER PRIMARY KEY AUTOINCREMENT,
                        target TEXT NOT NULL,
                        started_at_utc REAL NOT NULL,
                        ended_at_utc REAL,
                        duration_seconds REAL NOT NULL DEFAULT 0,
                        ongoing INTEGER NOT NULL DEFAULT 1
                    )
                    """
                )
                conn.execute(
                    """
                    CREATE TABLE IF NOT EXISTS lan_sweeps (
                        id INTEGER PRIMARY KEY AUTOINCREMENT,
                        scanned_at_utc REAL NOT NULL,
                        subnet TEXT NOT NULL,
                        method TEXT NOT NULL,
                        device_count INTEGER NOT NULL,
                        active_ips TEXT NOT NULL,
                        duration_ms REAL NOT NULL DEFAULT 0
                    )
                    """
                )
                conn.execute(
                    """
                    CREATE TABLE IF NOT EXISTS speedtests (
                        id INTEGER PRIMARY KEY AUTOINCREMENT,
                        tested_at_utc REAL NOT NULL,
                        download_mbps REAL,
                        latency_ms REAL,
                        source TEXT
                    )
                    """
                )
                conn.commit()
            finally:
                conn.close()

    # -- Connectivity Blackbox -------------------------------------------
    def record_wan_round(self, timestamp: float, samples: list[dict[str, Any]]) -> None:
        """Record one WAN probe round and maintain outage start/end/duration rows."""
        moment = float(timestamp)
        with self._lock:
            conn = self._connect()
            try:
                for sample in samples:
                    target = str(sample["target"])
                    online = bool(sample.get("online", False))
                    latency = sample.get("latency_ms")
                    latency_val = float(latency) if latency is not None else None
                    conn.execute(
                        "INSERT INTO wan_samples (timestamp_utc, target, online, latency_ms) "
                        "VALUES (?, ?, ?, ?)",
                        (moment, target, 1 if online else 0, latency_val),
                    )
                    row = conn.execute(
                        "SELECT * FROM outages WHERE target = ? AND ended_at_utc IS NULL "
                        "ORDER BY id DESC LIMIT 1",
                        (target,),
                    ).fetchone()
                    if not online:
                        if row is None:
                            conn.execute(
                                "INSERT INTO outages "
                                "(target, started_at_utc, ended_at_utc, duration_seconds, ongoing) "
                                "VALUES (?, ?, NULL, 0, 1)",
                                (target, moment),
                            )
                        else:
                            duration = max(0.0, moment - float(row["started_at_utc"]))
                            conn.execute(
                                "UPDATE outages SET duration_seconds = ?, ongoing = 1 WHERE id = ?",
                                (duration, int(row["id"])),
                            )
                    else:
                        if row is not None:
                            duration = max(0.0, moment - float(row["started_at_utc"]))
                            conn.execute(
                                "UPDATE outages SET ended_at_utc = ?, duration_seconds = ?, "
                                "ongoing = 0 WHERE id = ?",
                                (moment, duration, int(row["id"])),
                            )
                conn.commit()
            finally:
                conn.close()

    def list_wan_samples(self, since_epoch: float | None = None) -> list[dict[str, Any]]:
        with self._lock:
            conn = self._connect()
            try:
                if since_epoch is None:
                    rows = conn.execute("SELECT * FROM wan_samples ORDER BY timestamp_utc, id").fetchall()
                else:
                    rows = conn.execute(
                        "SELECT * FROM wan_samples WHERE timestamp_utc >= ? "
                        "ORDER BY timestamp_utc, id",
                        (float(since_epoch),),
                    ).fetchall()
                return [_row_to_sample(row) for row in rows]
            finally:
                conn.close()

    def latest_wan_round(self) -> list[dict[str, Any]]:
        with self._lock:
            conn = self._connect()
            try:
                row = conn.execute("SELECT MAX(timestamp_utc) AS latest FROM wan_samples").fetchone()
                if row is None or row["latest"] is None:
                    return []
                rows = conn.execute(
                    "SELECT * FROM wan_samples WHERE timestamp_utc = ? ORDER BY id",
                    (float(row["latest"]),),
                ).fetchall()
                return [_row_to_sample(item) for item in rows]
            finally:
                conn.close()

    def list_outages(
        self, since_epoch: float | None = None, *, now: float | None = None
    ) -> list[dict[str, Any]]:
        with self._lock:
            conn = self._connect()
            try:
                if since_epoch is None:
                    rows = conn.execute("SELECT * FROM outages ORDER BY started_at_utc, id").fetchall()
                else:
                    rows = conn.execute(
                        "SELECT * FROM outages WHERE started_at_utc >= ? "
                        "OR ended_at_utc IS NULL OR ended_at_utc >= ? "
                        "ORDER BY started_at_utc, id",
                        (float(since_epoch), float(since_epoch)),
                    ).fetchall()
                outages = [_row_to_outage(row) for row in rows]
            finally:
                conn.close()
        if now is not None:
            for item in outages:
                if item["ongoing"] or item["ended_at_utc"] is None:
                    item["duration_seconds"] = max(
                        item["duration_seconds"], max(0.0, float(now) - item["started_at_utc"])
                    )
        return outages

    # -- LAN Sweep --------------------------------------------------------
    def insert_lan_sweep(self, sweep: dict[str, Any]) -> dict[str, Any]:
        with self._lock:
            conn = self._connect()
            try:
                cursor = conn.execute(
                    """
                    INSERT INTO lan_sweeps (
                        scanned_at_utc, subnet, method, device_count, active_ips, duration_ms
                    ) VALUES (?, ?, ?, ?, ?, ?)
                    """,
                    (
                        float(sweep["scanned_at_epoch"]),
                        str(sweep["subnet"]),
                        str(sweep["method"]),
                        int(sweep["device_count"]),
                        json.dumps(sorted(str(ip) for ip in sweep.get("active_ips", []))),
                        float(sweep.get("duration_ms", 0.0)),
                    ),
                )
                conn.commit()
                sweep_id = int(cursor.lastrowid)
            finally:
                conn.close()
        return {
            "id": sweep_id,
            "scanned_at_utc": float(sweep["scanned_at_epoch"]),
            "subnet": str(sweep["subnet"]),
            "method": str(sweep["method"]),
            "device_count": int(sweep["device_count"]),
            "active_ips": sorted(str(ip) for ip in sweep.get("active_ips", [])),
            "duration_ms": float(sweep.get("duration_ms", 0.0)),
        }

    def get_latest_lan_sweep(self) -> dict[str, Any] | None:
        with self._lock:
            conn = self._connect()
            try:
                row = conn.execute(
                    "SELECT * FROM lan_sweeps ORDER BY scanned_at_utc DESC, id DESC LIMIT 1"
                ).fetchone()
                return _row_to_sweep(row) if row is not None else None
            finally:
                conn.close()

    # -- Speedtests -------------------------------------------------------
    def insert_speedtest(
        self,
        *,
        tested_at_utc: float,
        download_mbps: float | None,
        latency_ms: float | None,
        source: str | None,
    ) -> dict[str, Any]:
        with self._lock:
            conn = self._connect()
            try:
                cursor = conn.execute(
                    "INSERT INTO speedtests (tested_at_utc, download_mbps, latency_ms, source) "
                    "VALUES (?, ?, ?, ?)",
                    (
                        float(tested_at_utc),
                        None if download_mbps is None else float(download_mbps),
                        None if latency_ms is None else float(latency_ms),
                        source,
                    ),
                )
                conn.commit()
                speed_id = int(cursor.lastrowid)
            finally:
                conn.close()
        return {
            "id": speed_id,
            "tested_at_utc": float(tested_at_utc),
            "download_mbps": None if download_mbps is None else float(download_mbps),
            "latency_ms": None if latency_ms is None else float(latency_ms),
            "source": source,
        }

    def get_latest_speedtest(self) -> dict[str, Any] | None:
        with self._lock:
            conn = self._connect()
            try:
                row = conn.execute(
                    "SELECT * FROM speedtests ORDER BY tested_at_utc DESC, id DESC LIMIT 1"
                ).fetchone()
                return _row_to_speedtest(row) if row is not None else None
            finally:
                conn.close()
