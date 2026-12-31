"""go2rtc.yaml generation and weak-Wi-Fi reconnect state machine."""

from __future__ import annotations

import os
import time
from pathlib import Path
from typing import Any, Callable
from urllib.parse import urlsplit

import yaml

from adapters.base import CameraAdapter, CameraConfig

BACKOFF_STEPS_SECONDS: tuple[float, ...] = (1.0, 2.0, 5.0)


class CameraReconnectState:
    """Tracks bounded exponential backoff (1s -> 2s -> 5s cap) and stream health."""

    def __init__(self, *, initially_online: bool = False, now_fn: Callable[[], float] = time.time) -> None:
        self.now_fn = now_fn
        self.state: str = "offline"
        self.reconnect_attempts: int = 0
        self.signal_drop_count: int = 0
        self.next_retry_delay_seconds: float | None = None
        self.last_seen_utc_epoch: float | None = None
        self.last_checked_utc_epoch: float | None = None
        self.sub_stream_warm: bool = False
        self.active_profile: str = "sub"
        if initially_online:
            self.mark_online(now_fn())

    @staticmethod
    def backoff_for_attempt(attempt_number: int) -> float:
        index = max(0, min(int(attempt_number) - 1, len(BACKOFF_STEPS_SECONDS) - 1))
        return BACKOFF_STEPS_SECONDS[index]

    def mark_online(self, now: float | None = None) -> None:
        moment = float(self.now_fn() if now is None else now)
        self.state = "online"
        self.last_seen_utc_epoch = moment
        self.last_checked_utc_epoch = moment
        self.reconnect_attempts = 0
        self.next_retry_delay_seconds = None
        self.sub_stream_warm = True

    def mark_offline(self, now: float | None = None) -> None:
        moment = float(self.now_fn() if now is None else now)
        if self.state == "online":
            self.signal_drop_count += 1
        self.state = "offline"
        self.last_checked_utc_epoch = moment
        self.next_retry_delay_seconds = None
        self.sub_stream_warm = False

    def record_failure(self, now: float | None = None) -> float:
        moment = float(self.now_fn() if now is None else now)
        if self.state == "online":
            self.signal_drop_count += 1
        self.reconnect_attempts += 1
        delay = self.backoff_for_attempt(self.reconnect_attempts)
        self.state = "reconnecting"
        self.sub_stream_warm = False
        self.last_checked_utc_epoch = moment
        self.next_retry_delay_seconds = delay
        return delay

    def next_backoff_seconds(self) -> float:
        if self.next_retry_delay_seconds is not None:
            return float(self.next_retry_delay_seconds)
        return self.backoff_for_attempt(self.reconnect_attempts + 1)

    def as_status_fields(self) -> dict[str, Any]:
        return {
            "state": self.state,
            "reconnect_attempts": self.reconnect_attempts,
            "signal_drop_count": self.signal_drop_count,
            "backoff_seconds": self.next_backoff_seconds(),
            "backoff_steps_seconds": list(BACKOFF_STEPS_SECONDS),
            "sub_stream_warm": self.sub_stream_warm,
            "active_profile": self.active_profile,
            "last_checked_utc_epoch": self.last_checked_utc_epoch,
            "last_seen_utc_epoch": self.last_seen_utc_epoch,
        }


class Go2rtcManager:
    """Writes clean go2rtc.yaml with Sub-Stream pre-warming and zero transcoding."""

    def __init__(
        self,
        config_path: str | os.PathLike[str],
        *,
        base_url: str = "http://127.0.0.1:1984",
        binary: str = "go2rtc",
    ) -> None:
        self.config_path = Path(config_path)
        self.base_url = base_url.rstrip("/")
        self.binary = binary
        self.last_written_at_epoch: float | None = None

    def _listen_address(self) -> str:
        parsed = urlsplit(self.base_url)
        host = parsed.hostname or "127.0.0.1"
        port = parsed.port or 1984
        return f"{host}:{port}"

    def build_config(
        self, cameras: list[CameraConfig], adapters: dict[str, CameraAdapter]
    ) -> dict[str, Any]:
        streams: dict[str, list[str]] = {}
        for camera in cameras:
            adapter = adapters[camera.id]
            sources = adapter.go2rtc_source_urls()
            streams[f"{camera.id}_sub"] = [sources["sub"]]
            streams[f"{camera.id}_main"] = [sources["main"]]
        listen = self._listen_address()
        return {
            "api": {"listen": listen},
            "rtsp": {"listen": "127.0.0.1:8554"},
            "webrtc": {"listen": listen},
            "log": {"level": "warning"},
            "streams": streams,
        }

    def write_config(
        self, cameras: list[CameraConfig], adapters: dict[str, CameraAdapter]
    ) -> Path:
        config = self.build_config(cameras, adapters)
        text = yaml.safe_dump(config, sort_keys=False, default_flow_style=False)
        self.config_path.parent.mkdir(parents=True, exist_ok=True)
        tmp = self.config_path.with_name(f"{self.config_path.name}.tmp.{os.getpid()}")
        try:
            with open(tmp, "w", encoding="utf-8") as handle:
                handle.write(text)
                handle.flush()
                os.fsync(handle.fileno())
            try:
                os.chmod(tmp, 0o600)
            except OSError:
                pass
            os.replace(tmp, self.config_path)
        finally:
            if tmp.exists():
                try:
                    tmp.unlink()
                except OSError:
                    pass
        self.last_written_at_epoch = time.time()
        return self.config_path

    # Alias used by reconnect endpoint.
    def refresh(
        self, cameras: list[CameraConfig], adapters: dict[str, CameraAdapter]
    ) -> Path:
        return self.write_config(cameras, adapters)
