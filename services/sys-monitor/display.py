"""Screen Timeout and Keep Awake Window management for the Primary Host."""

from __future__ import annotations

import shutil
import subprocess
import threading
import time
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable

from storage import atomic_write_json, read_json

MIN_TIMEOUT_MS = 15_000
MAX_TIMEOUT_MS = 1_800_000


def epoch_to_iso(epoch: float | None) -> str | None:
    if epoch is None:
        return None
    return datetime.fromtimestamp(epoch, tz=timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


class AndroidSettingsAdapter:
    """Adapter around `settings get/put system screen_off_timeout` with injection."""

    def __init__(
        self,
        command_runner: Callable[..., subprocess.CompletedProcess[str]] | None = None,
    ) -> None:
        self._custom_runner = command_runner
        self._runner = command_runner or self._default_run
        self.last_error: str | None = None

    @staticmethod
    def _default_run(cmd: list[str], timeout: float = 3.0) -> subprocess.CompletedProcess[str]:
        return subprocess.run(cmd, capture_output=True, text=True, timeout=timeout, check=False)

    def _run(self, cmd: list[str]) -> subprocess.CompletedProcess[str] | None:
        if self._custom_runner is None and shutil.which("settings") is None:
            self.last_error = "settings command unavailable"
            return None
        try:
            try:
                return self._runner(cmd, timeout=3.0)
            except TypeError:
                return self._runner(cmd)
        except Exception as exc:  # noqa: BLE001 - graceful fallback off-Android
            self.last_error = str(exc)
            return None

    def get_timeout_ms(self) -> int | None:
        result = self._run(["settings", "get", "system", "screen_off_timeout"])
        if result is None or getattr(result, "returncode", 1) != 0:
            return None
        stdout = (getattr(result, "stdout", "") or "").strip()
        try:
            value = int(float(stdout))
        except (TypeError, ValueError):
            return None
        return value if value > 0 else None

    def set_timeout_ms(self, timeout_ms: int) -> bool:
        result = self._run(
            ["settings", "put", "system", "screen_off_timeout", str(int(timeout_ms))]
        )
        return result is not None and getattr(result, "returncode", 1) == 0

    def is_available(self) -> bool:
        return self.get_timeout_ms() is not None


@dataclass
class _DisplayState:
    baseline_timeout_ms: int
    keep_awake_expires_at_utc: float | None = None


class DisplayManager:
    """Manages baseline Screen Timeout and temporary Keep Awake Windows."""

    def __init__(
        self,
        state_path: str | Path,
        adapter: AndroidSettingsAdapter,
        *,
        default_timeout_ms: int = 120_000,
        keep_awake_timeout_ms: int = 1_800_000,
        now_fn: Callable[[], float] = time.time,
    ) -> None:
        self.state_path = Path(state_path)
        self.adapter = adapter
        self.default_timeout_ms = self._clamp_default(default_timeout_ms)
        self.keep_awake_timeout_ms = self._clamp_default(keep_awake_timeout_ms)
        self.now_fn = now_fn
        self._lock = threading.RLock()
        self._state = self._load_state()
        self._restore_on_startup()

    @staticmethod
    def _clamp_default(value: int) -> int:
        try:
            ivalue = int(value)
        except (TypeError, ValueError):
            return 120_000
        if ivalue < MIN_TIMEOUT_MS or ivalue > MAX_TIMEOUT_MS:
            return 120_000
        return ivalue

    def _load_state(self) -> _DisplayState:
        raw = read_json(self.state_path, None)
        baseline = self.default_timeout_ms
        expires: float | None = None
        if isinstance(raw, dict):
            candidate = raw.get("baseline_timeout_ms")
            if isinstance(candidate, (int, float)) and MIN_TIMEOUT_MS <= int(candidate) <= MAX_TIMEOUT_MS:
                baseline = int(candidate)
            raw_expires = raw.get("keep_awake_expires_at_utc")
            if isinstance(raw_expires, (int, float)):
                expires = float(raw_expires)
        return _DisplayState(baseline_timeout_ms=baseline, keep_awake_expires_at_utc=expires)

    def _persist(self) -> None:
        atomic_write_json(
            self.state_path,
            {
                "baseline_timeout_ms": self._state.baseline_timeout_ms,
                "keep_awake_expires_at_utc": self._state.keep_awake_expires_at_utc,
                "updated_at_utc": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
            },
        )

    def _temp_timeout_ms(self) -> int:
        return max(self.keep_awake_timeout_ms, self._state.baseline_timeout_ms)

    def _restore_on_startup(self) -> None:
        with self._lock:
            now = self.now_fn()
            expires = self._state.keep_awake_expires_at_utc
            if expires is not None and expires <= now:
                # An expired Keep Awake Window was persisted before restart.
                self.adapter.set_timeout_ms(self._state.baseline_timeout_ms)
                self._state.keep_awake_expires_at_utc = None
                self._persist()
            elif expires is not None:
                # Still-active window: re-apply temporary timeout after restart.
                self.adapter.set_timeout_ms(self._temp_timeout_ms())

    def restore_if_expired(self, now: float | None = None) -> bool:
        with self._lock:
            moment = self.now_fn() if now is None else now
            expires = self._state.keep_awake_expires_at_utc
            if expires is None or expires > moment:
                return False
            self.adapter.set_timeout_ms(self._state.baseline_timeout_ms)
            self._state.keep_awake_expires_at_utc = None
            self._persist()
            return True

    def status(self, now: float | None = None) -> dict[str, Any]:
        with self._lock:
            moment = self.now_fn() if now is None else now
            self.restore_if_expired(moment)
            expires = self._state.keep_awake_expires_at_utc
            active = expires is not None and expires > moment
            remaining = max(0.0, expires - moment) if active and expires is not None else 0.0
            timeout_ms = self._temp_timeout_ms() if active else self._state.baseline_timeout_ms
            return {
                "timeout_ms": timeout_ms,
                "baseline_timeout_ms": self._state.baseline_timeout_ms,
                "keep_awake_active": active,
                "keep_awake_expires_at_utc": epoch_to_iso(expires) if active else None,
                "keep_awake_remaining_seconds": round(remaining, 1),
                "adb_permission_ready": bool(self.adapter.is_available()),
            }

    def set_baseline(self, timeout_ms: int) -> dict[str, Any]:
        if not isinstance(timeout_ms, int) or timeout_ms < MIN_TIMEOUT_MS or timeout_ms > MAX_TIMEOUT_MS:
            raise ValueError(
                f"timeout_ms must be between {MIN_TIMEOUT_MS} and {MAX_TIMEOUT_MS}"
            )
        with self._lock:
            self.restore_if_expired()
            self._state.baseline_timeout_ms = int(timeout_ms)
            if self._state.keep_awake_expires_at_utc is None:
                self.adapter.set_timeout_ms(self._state.baseline_timeout_ms)
            self._persist()
            return self.status()

    def extend_keep_awake(self, minutes: int) -> dict[str, Any]:
        if not isinstance(minutes, int) or minutes < 1 or minutes > 60:
            raise ValueError("minutes must be between 1 and 60")
        with self._lock:
            now = self.now_fn()
            self.restore_if_expired(now)
            current = self._state.keep_awake_expires_at_utc
            base = now if current is None or current <= now else current
            self._state.keep_awake_expires_at_utc = base + minutes * 60.0
            self.adapter.set_timeout_ms(self._temp_timeout_ms())
            self._persist()
            return self.status(now)

    def cancel_keep_awake(self) -> dict[str, Any]:
        with self._lock:
            self.adapter.set_timeout_ms(self._state.baseline_timeout_ms)
            self._state.keep_awake_expires_at_utc = None
            self._persist()
            return self.status()
