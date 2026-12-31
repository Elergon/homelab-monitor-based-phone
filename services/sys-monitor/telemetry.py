"""Primary Host telemetry, Thermal Guard classification, and Cache Quota management."""

from __future__ import annotations

import json
import os
import shutil
import stat
import subprocess
import time
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable

DEFAULT_HOST_MODEL = "Samsung Galaxy A51 (SM-A515F)"


def utc_now_iso(now: float | None = None) -> str:
    moment = datetime.fromtimestamp(time.time() if now is None else now, tz=timezone.utc)
    return moment.strftime("%Y-%m-%dT%H:%M:%SZ")


def run_command(cmd: list[str], timeout: float = 2.0) -> subprocess.CompletedProcess[str]:
    """Default cross-platform command runner used by Android/Termux adapters."""
    return subprocess.run(
        cmd,
        capture_output=True,
        text=True,
        timeout=timeout,
        check=False,
    )


def classify_thermal(temperature_c: float, warn_c: float, critical_c: float) -> str:
    """Classify battery temperature into the Thermal Guard state."""
    if temperature_c >= critical_c:
        return "critical"
    if temperature_c >= warn_c:
        return "warning"
    return "ok"


class TelemetryReader:
    """Reads Primary Host battery, memory, storage, uptime, and model metadata."""

    def __init__(
        self,
        data_dir: str | os.PathLike[str],
        *,
        command_runner: Callable[..., subprocess.CompletedProcess[str]] | None = None,
        battery_provider: Callable[[], dict[str, Any]] | None = None,
        meminfo_path: str | os.PathLike[str] = "/proc/meminfo",
    ) -> None:
        self.data_dir = Path(data_dir)
        self.command_runner = command_runner or run_command
        self.battery_provider = battery_provider
        self.meminfo_path = Path(meminfo_path)

    # -- internal helpers -------------------------------------------------
    def _run(self, cmd: list[str], timeout: float = 2.0) -> subprocess.CompletedProcess[str] | None:
        try:
            return self.command_runner(cmd, timeout=timeout)
        except TypeError:
            try:
                return self.command_runner(cmd)
            except Exception:
                return None
        except Exception:
            return None

    # -- telemetry readers ------------------------------------------------
    def read_battery(self) -> dict[str, Any]:
        if self.battery_provider is not None:
            raw = self.battery_provider() or {}
            return self._normalize_battery(raw, str(raw.get("source", "injected")))
        result = self._run(["termux-battery-status"], timeout=2.0)
        if result is not None and getattr(result, "returncode", 1) == 0:
            stdout = getattr(result, "stdout", "") or ""
            try:
                raw = json.loads(stdout)
                if isinstance(raw, dict):
                    return self._normalize_battery(raw, "termux-battery-status")
            except (ValueError, TypeError):
                pass
        sysfs = self._read_battery_sysfs()
        if sysfs is not None:
            return sysfs
        return {
            "percentage": 100.0,
            "temperature_c": 30.0,
            "plugged": "UNKNOWN",
            "status": "UNKNOWN",
            "health": "UNKNOWN",
            "source": "fallback",
        }

    @staticmethod
    def _normalize_battery(raw: dict[str, Any], source: str) -> dict[str, Any]:
        def _float(value: Any, default: float) -> float:
            try:
                return float(value)
            except (TypeError, ValueError):
                return default

        plugged = raw.get("plugged", "UNKNOWN")
        if isinstance(plugged, bool):
            plugged = "PLUGGED" if plugged else "UNPLUGGED"
        return {
            "percentage": _float(raw.get("percentage", raw.get("level", 0)), 0.0),
            "temperature_c": _float(raw.get("temperature_c", raw.get("temperature", 0.0)), 0.0),
            "plugged": str(plugged),
            "status": str(raw.get("status", "UNKNOWN")),
            "health": str(raw.get("health", "UNKNOWN")),
            "source": source,
        }

    @staticmethod
    def _read_battery_sysfs() -> dict[str, Any] | None:
        base = Path("/sys/class/power_supply/battery")
        if not base.exists():
            return None
        try:
            capacity = float((base / "capacity").read_text(encoding="utf-8").strip())
            temp_raw = float((base / "temp").read_text(encoding="utf-8").strip())
            temp_c = temp_raw / 10.0 if temp_raw > 200 else temp_raw
            status = (base / "status").read_text(encoding="utf-8").strip()
            return {
                "percentage": capacity,
                "temperature_c": temp_c,
                "plugged": "PLUGGED" if status.lower() == "charging" else "UNPLUGGED",
                "status": status,
                "health": "UNKNOWN",
                "source": "sysfs",
            }
        except (OSError, ValueError):
            return None

    def read_memory(self) -> dict[str, float]:
        try:
            text = self.meminfo_path.read_text(encoding="utf-8")
            values: dict[str, float] = {}
            for line in text.splitlines():
                if ":" not in line:
                    continue
                key, rest = line.split(":", 1)
                parts = rest.strip().split()
                if not parts:
                    continue
                try:
                    values[key.strip()] = float(parts[0])
                except ValueError:
                    continue
            total_kb = values.get("MemTotal")
            if total_kb and total_kb > 0:
                avail_kb = values.get("MemAvailable")
                if avail_kb is None:
                    avail_kb = (
                        values.get("MemFree", 0.0)
                        + values.get("Buffers", 0.0)
                        + values.get("Cached", 0.0)
                    )
                total_mb = total_kb / 1024.0
                available_mb = max(0.0, min(total_mb, avail_kb / 1024.0))
                used_mb = max(0.0, total_mb - available_mb)
                percent = (used_mb / total_mb * 100.0) if total_mb else 0.0
                return {
                    "total_mb": round(total_mb, 1),
                    "used_mb": round(used_mb, 1),
                    "available_mb": round(available_mb, 1),
                    "percent": round(percent, 1),
                }
        except OSError:
            pass
        return self._read_memory_fallback()

    def _read_memory_fallback(self) -> dict[str, float]:
        total_mb = 0.0
        available_mb = 0.0
        if os.name == "nt":
            try:
                import ctypes

                class MEMORYSTATUSEX(ctypes.Structure):
                    _fields_ = [
                        ("dwLength", ctypes.c_ulong),
                        ("dwMemoryLoad", ctypes.c_ulong),
                        ("ullTotalPhys", ctypes.c_ulonglong),
                        ("ullAvailPhys", ctypes.c_ulonglong),
                        ("ullTotalPageFile", ctypes.c_ulonglong),
                        ("ullAvailPageFile", ctypes.c_ulonglong),
                        ("ullTotalVirtual", ctypes.c_ulonglong),
                        ("ullAvailVirtual", ctypes.c_ulonglong),
                        ("ullAvailExtendedVirtual", ctypes.c_ulonglong),
                    ]

                status = MEMORYSTATUSEX()
                status.dwLength = ctypes.sizeof(MEMORYSTATUSEX)
                if ctypes.windll.kernel32.GlobalMemoryStatusEx(ctypes.byref(status)):
                    total_mb = status.ullTotalPhys / (1024.0 * 1024.0)
                    available_mb = status.ullAvailPhys / (1024.0 * 1024.0)
            except Exception:
                pass
        else:
            try:
                page_size = os.sysconf("SC_PAGE_SIZE")
                total_pages = os.sysconf("SC_PHYS_PAGES")
                avail_pages = os.sysconf("SC_AVPHYS_PAGES")
                total_mb = total_pages * page_size / (1024.0 * 1024.0)
                available_mb = avail_pages * page_size / (1024.0 * 1024.0)
            except (ValueError, OSError, AttributeError):
                pass
        if total_mb <= 0:
            total_mb = 8192.0
            available_mb = 4096.0
        available_mb = max(0.0, min(total_mb, available_mb))
        used_mb = max(0.0, total_mb - available_mb)
        percent = (used_mb / total_mb * 100.0) if total_mb else 0.0
        return {
            "total_mb": round(total_mb, 1),
            "used_mb": round(used_mb, 1),
            "available_mb": round(available_mb, 1),
            "percent": round(percent, 1),
        }

    def read_storage(self) -> dict[str, float]:
        target = self.data_dir if self.data_dir.exists() else Path.cwd()
        try:
            usage = shutil.disk_usage(str(target))
        except OSError:
            usage = shutil.disk_usage(str(Path.cwd()))
        total_gb = usage.total / (1024.0 ** 3)
        used_gb = usage.used / (1024.0 ** 3)
        free_gb = usage.free / (1024.0 ** 3)
        percent = (usage.used / usage.total * 100.0) if usage.total else 0.0
        return {
            "total_gb": round(total_gb, 2),
            "used_gb": round(used_gb, 2),
            "free_gb": round(free_gb, 2),
            "percent": round(percent, 1),
        }

    def read_uptime(self) -> float:
        try:
            text = Path("/proc/uptime").read_text(encoding="utf-8").split()
            if text:
                return round(float(text[0]), 2)
        except (OSError, ValueError):
            pass
        if os.name == "nt":
            try:
                import ctypes

                return round(ctypes.windll.kernel32.GetTickCount64() / 1000.0, 2)
            except Exception:
                pass
        return round(time.monotonic(), 2)

    def read_host_model(self) -> str:
        result = self._run(["getprop", "ro.product.model"], timeout=1.5)
        if result is not None and getattr(result, "returncode", 1) == 0:
            model = (getattr(result, "stdout", "") or "").strip()
            if model:
                return model
        return DEFAULT_HOST_MODEL


def build_telemetry(
    reader: TelemetryReader,
    warn_c: float,
    critical_c: float,
    *,
    now: float | None = None,
) -> dict[str, Any]:
    battery = reader.read_battery()
    temperature_c = float(battery.get("temperature_c", 0.0))
    state = classify_thermal(temperature_c, warn_c, critical_c)
    return {
        "timestamp_utc": utc_now_iso(now),
        "host_model": reader.read_host_model(),
        "battery": battery,
        "thermal_guard": {
            "state": state,
            "temperature_c": temperature_c,
            "warn_c": float(warn_c),
            "critical_c": float(critical_c),
            "shed_non_essential_load": state == "critical",
        },
        "memory": reader.read_memory(),
        "storage": reader.read_storage(),
        "uptime_seconds": reader.read_uptime(),
    }


# ---------------------------------------------------------------------------
# Safe canonical Cache Quota scanner and FIFO pruner
# ---------------------------------------------------------------------------

def _is_within(child: Path, parent: Path) -> bool:
    try:
        return os.path.commonpath([str(child), str(parent)]) == str(parent)
    except ValueError:
        return False


@dataclass(frozen=True)
class CacheCategory:
    name: str
    root: Path
    path: Path
    quota_bytes: int


class CacheManager:
    """Scans and FIFO-prunes cache/log files strictly inside configured roots."""

    def __init__(
        self,
        logs_dir: str | os.PathLike[str],
        cache_dir: str | os.PathLike[str],
        *,
        log_quota_bytes: int,
        cctv_quota_bytes: int,
        temp_quota_bytes: int,
        snapshot_quota_bytes: int,
    ) -> None:
        self.logs_dir = Path(logs_dir)
        self.cache_dir = Path(cache_dir)
        self._categories = [
            CacheCategory("logs", self.logs_dir, self.logs_dir, int(log_quota_bytes)),
            CacheCategory("cctv_cache", self.cache_dir, self.cache_dir / "cctv", int(cctv_quota_bytes)),
            CacheCategory("temp", self.cache_dir, self.cache_dir / "temp", int(temp_quota_bytes)),
            CacheCategory(
                "snapshots",
                self.cache_dir,
                self.cache_dir / "snapshots",
                int(snapshot_quota_bytes),
            ),
        ]

    def ensure_dirs(self) -> None:
        for directory in (self.logs_dir, self.cache_dir, self.cache_dir / "cctv",
                          self.cache_dir / "temp", self.cache_dir / "snapshots"):
            if directory.is_symlink():
                continue
            try:
                directory.mkdir(parents=True, exist_ok=True)
            except OSError:
                pass

    @staticmethod
    def _collect_files(root: Path, category_path: Path) -> list[tuple[Path, int, float]]:
        """Return safe regular (path, size, mtime) tuples inside category_path."""
        if category_path.is_symlink() or not category_path.exists():
            return []
        base = category_path.resolve()
        root_resolved = root.resolve()
        if not _is_within(base, root_resolved):
            return []
        files: list[tuple[Path, int, float]] = []
        for dirpath, dirnames, filenames in os.walk(base, followlinks=False):
            current = Path(dirpath)
            # Never descend into symlinked directories.
            dirnames[:] = [d for d in dirnames if not (current / d).is_symlink()]
            for name in filenames:
                candidate = current / name
                try:
                    if candidate.is_symlink():
                        continue
                    resolved = candidate.resolve()
                    if not _is_within(resolved, base):
                        continue
                    info = candidate.stat()
                    if not stat.S_ISREG(info.st_mode):
                        continue
                    files.append((candidate, int(info.st_size), float(info.st_mtime)))
                except OSError:
                    continue
        return files

    def _category_report(self, category: CacheCategory) -> dict[str, Any]:
        files = self._collect_files(category.root, category.path)
        used_bytes = sum(size for _path, size, _mtime in files)
        quota = category.quota_bytes
        quota_mb = round(quota / (1024.0 * 1024.0), 2)
        used_mb = round(used_bytes / (1024.0 * 1024.0), 2)
        percent = round((used_bytes / quota * 100.0), 2) if quota > 0 else 0.0
        return {
            "name": category.name,
            "used_bytes": used_bytes,
            "used_mb": used_mb,
            "quota_bytes": quota,
            "quota_mb": quota_mb,
            "percent": percent,
            "file_count": len(files),
            "over_quota": used_bytes > quota if quota >= 0 else False,
        }

    def scan(self) -> dict[str, Any]:
        categories = [self._category_report(cat) for cat in self._categories]
        return {
            "timestamp_utc": utc_now_iso(),
            "categories": categories,
            "total_used_bytes": sum(item["used_bytes"] for item in categories),
            "total_quota_bytes": sum(item["quota_bytes"] for item in categories),
            "over_quota": any(item["over_quota"] for item in categories),
        }

    def prune(self, scope: str = "all", *, target_ratio: float = 1.0) -> dict[str, Any]:
        """Safely FIFO-prune over-quota files within the requested scope.

        Deletes oldest files first until the category falls to its quota budget.
        Symlinks and any path resolving outside the configured root are skipped.
        """
        mapping = {
            "all": {"logs", "cctv_cache", "temp", "snapshots"},
            "logs": {"logs"},
            "cctv": {"cctv_cache"},
            "temp": {"temp"},
        }
        selected = mapping.get(scope, {"logs", "cctv_cache", "temp", "snapshots"})
        total_freed_bytes = 0
        total_freed_files = 0
        pruned_details: list[dict[str, Any]] = []

        for category in self._categories:
            if category.name not in selected:
                continue
            files = self._collect_files(category.root, category.path)
            used = sum(size for _p, size, _m in files)
            freed_bytes = 0
            freed_files = 0
            quota = category.quota_bytes
            target = int(quota * target_ratio) if target_ratio <= 1.0 else quota
            if quota >= 0 and used > quota:
                base = category.path.resolve()
                # Oldest first (FIFO by mtime, then path for determinism).
                for path, size, _mtime in sorted(files, key=lambda item: (item[2], str(item[0]))):
                    if used - freed_bytes <= target:
                        break
                    try:
                        if path.is_symlink():
                            continue
                        resolved = path.resolve()
                        if not _is_within(resolved, base):
                            continue
                        path.unlink()
                        freed_bytes += size
                        freed_files += 1
                    except OSError:
                        continue
            total_freed_bytes += freed_bytes
            total_freed_files += freed_files
            pruned_details.append(
                {
                    "name": category.name,
                    "freed_bytes": freed_bytes,
                    "freed_files": freed_files,
                }
            )

        return {
            "scope": scope,
            "freed_bytes": total_freed_bytes,
            "freed_files": total_freed_files,
            "pruned": pruned_details,
            "summary": self.scan(),
        }
