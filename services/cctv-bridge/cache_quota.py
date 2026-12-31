"""Rolling FIFO Cache Quota manager for the cctv-bridge cache directory."""

from __future__ import annotations

import os
import stat
import threading
from pathlib import Path
from typing import Iterable


def _is_within(child: Path, parent: Path) -> bool:
    try:
        return os.path.commonpath([str(child), str(parent)]) == str(parent)
    except ValueError:
        return False


class CctvCacheManager:
    """Enforces a strict byte quota on $CACHE_DIR/cctv/ with canonical path guards."""

    def __init__(
        self,
        cache_dir: str | os.PathLike[str],
        quota_mb: float = 1024.0,
        *,
        quota_bytes: int | None = None,
        now_fn=None,
    ) -> None:
        root = Path(cache_dir)
        self.base_dir = (root / "cctv").resolve()
        self.base_dir.mkdir(parents=True, exist_ok=True)
        if quota_bytes is not None:
            self.quota_bytes = max(0, int(quota_bytes))
        else:
            self.quota_bytes = max(0, int(float(quota_mb) * 1024 * 1024))
        self._lock = threading.RLock()
        self._now_fn = now_fn

    def safe_path(self, name: str | os.PathLike[str]) -> Path:
        raw = str(name)
        if not raw or "\x00" in raw:
            raise ValueError("cache path must not be empty")
        candidate = Path(raw)
        if candidate.is_absolute() or any(part in {"..", ""} for part in candidate.parts):
            raise ValueError("cache path escapes cctv cache root")
        resolved = (self.base_dir / candidate).resolve()
        if not _is_within(resolved, self.base_dir):
            raise ValueError("cache path escapes cctv cache root")
        return resolved

    def last_good_name(self, camera_id: str) -> str:
        if not camera_id or any(ch in camera_id for ch in "/\\") or ".." in camera_id:
            raise ValueError("invalid camera id for cache path")
        return f"last_good_{camera_id}.jpg"

    def _list_files(self) -> list[tuple[Path, int, float]]:
        if not self.base_dir.exists():
            return []
        collected: list[tuple[Path, int, float]] = []
        for dirpath, dirnames, filenames in os.walk(self.base_dir, followlinks=False):
            current = Path(dirpath)
            dirnames[:] = [d for d in dirnames if not (current / d).is_symlink()]
            for filename in filenames:
                candidate = current / filename
                try:
                    if candidate.is_symlink():
                        continue
                    resolved = candidate.resolve()
                    if not _is_within(resolved, self.base_dir):
                        continue
                    info = candidate.stat()
                    if not stat.S_ISREG(info.st_mode):
                        continue
                    collected.append((candidate, int(info.st_size), float(info.st_mtime)))
                except OSError:
                    continue
        return collected

    def total_bytes(self) -> int:
        with self._lock:
            return sum(size for _path, size, _mtime in self._list_files())

    def list_entries(self) -> list[dict[str, object]]:
        with self._lock:
            entries = [
                {"name": str(path.relative_to(self.base_dir)), "size_bytes": size, "mtime": mtime}
                for path, size, mtime in self._list_files()
            ]
        entries.sort(key=lambda item: (item["mtime"], item["name"]))
        return entries

    def exists(self, name: str) -> bool:
        try:
            path = self.safe_path(name)
        except ValueError:
            return False
        return path.is_file() and not path.is_symlink()

    def read_bytes(self, name: str) -> bytes | None:
        try:
            path = self.safe_path(name)
            if not path.is_file() or path.is_symlink():
                return None
            return path.read_bytes()
        except (ValueError, OSError):
            return None

    def _evict_until(self, needed_bytes: int, *, exclude: set[Path] | None = None) -> bool:
        """Evict oldest files (FIFO) until existing_bytes + needed_bytes fits quota."""
        if needed_bytes > self.quota_bytes:
            return False
        excluded: set[Path] = set()
        for item in exclude or set():
            excluded.add(item)
            try:
                excluded.add(item.resolve())
            except OSError:
                pass
        candidates = []
        for path, size, mtime in self._list_files():
            if path in excluded:
                continue
            try:
                if path.resolve() in excluded:
                    continue
            except OSError:
                pass
            candidates.append((path, size, mtime))
        total = sum(size for _p, size, _m in candidates)
        if total + needed_bytes <= self.quota_bytes:
            return True
        for path, size, _mtime in sorted(candidates, key=lambda item: (item[2], str(item[0]))):
            try:
                resolved = path.resolve()
                if path.is_symlink() or not _is_within(resolved, self.base_dir):
                    continue
                path.unlink()
                total -= size
            except OSError:
                continue
            if total + needed_bytes <= self.quota_bytes:
                return True
        return total + needed_bytes <= self.quota_bytes

    def write_atomic(self, name: str, data: bytes) -> Path | None:
        """Atomically write bytes inside the cache while enforcing the FIFO quota.

        Returns the stored path, or None when the payload alone exceeds the quota.
        """
        payload = bytes(data)
        with self._lock:
            target = self.safe_path(name)
            target.parent.mkdir(parents=True, exist_ok=True)
            if not _is_within(target.parent.resolve(), self.base_dir):
                raise ValueError("cache path escapes cctv cache root")
            if len(payload) > self.quota_bytes:
                return None
            tmp = target.with_name(f"{target.name}.tmp.{os.getpid()}")
            try:
                with open(tmp, "wb") as handle:
                    handle.write(payload)
                    handle.flush()
                    os.fsync(handle.fileno())
                if not self._evict_until(len(payload), exclude={target, tmp}):
                    tmp.unlink(missing_ok=True)
                    return None
                os.replace(tmp, target)
            finally:
                if tmp.exists():
                    try:
                        tmp.unlink()
                    except OSError:
                        pass
            return target

    def write_last_good(self, camera_id: str, jpeg_bytes: bytes) -> Path | None:
        return self.write_atomic(self.last_good_name(camera_id), jpeg_bytes)

    def read_last_good(self, camera_id: str) -> bytes | None:
        try:
            return self.read_bytes(self.last_good_name(camera_id))
        except ValueError:
            return None

    def last_good_timestamps(self) -> dict[str, float]:
        """Return mtime epoch for cached last-good snapshot files keyed by camera id."""
        result: dict[str, float] = {}
        with self._lock:
            for path, _size, mtime in self._list_files():
                name = path.name
                if name.startswith("last_good_") and name.endswith(".jpg"):
                    result[name[len("last_good_"):-len(".jpg")]] = mtime
        return result

    def clear(self) -> None:
        with self._lock:
            for path, _size, _mtime in self._list_files():
                try:
                    if not path.is_symlink() and _is_within(path.resolve(), self.base_dir):
                        path.unlink()
                except OSError:
                    continue

    def snapshot_summary(self) -> dict[str, object]:
        with self._lock:
            files = self._list_files()
            return {
                "quota_bytes": self.quota_bytes,
                "used_bytes": sum(size for _p, size, _m in files),
                "file_count": len(files),
            }
