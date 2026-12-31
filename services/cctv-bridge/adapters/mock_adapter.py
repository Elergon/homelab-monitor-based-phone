"""Deterministic mock camera adapter for tests and offline UI preview."""

from __future__ import annotations

import base64
import hashlib
import time
from datetime import datetime, timezone
from typing import Any

from .base import (
    AdapterHealth,
    CameraAdapter,
    CameraConfig,
    CameraStreamURLs,
    ClipNotFoundError,
    RecordingSegment,
    build_proxy_stream_urls,
)

# Valid 32x18 (16:9) obsidian-dark (#0D121C) JPEG for OLED-safe Mock Adapter snapshots and offline placeholders.
MINIMAL_JPEG_BYTES = base64.b64decode(
    "/9j/4AAQSkZJRgABAgAAAQABAAD//gAQTGF2YzYyLjI4LjEwMAD/2wBDAAgUFBcUFxsbGxsbGyAe"
    "ICEhISAgICAhISEkJCQqKiokJCQhISQkKCgqKi4vLisrKisvLzIyMjw8OTlGRkhWVmf/xABMAAEB"
    "AAAAAAAAAAAAAAAAAAAABwEBAQAAAAAAAAAAAAAAAAAAAAMQAQAAAAAAAAAAAAAAAAAAAAARAQAA"
    "AAAAAAAAAAAAAAAAAAD/wAARCAASACADASIAAhEAAxEA/9oADAMBAAIRAxEAPwCIAKpgAAAAAP/Z"
)


def utc_iso(epoch: float | None = None) -> str:
    return datetime.fromtimestamp(time.time() if epoch is None else epoch, tz=timezone.utc).strftime(
        "%Y-%m-%dT%H:%M:%SZ"
    )


class MockAdapter(CameraAdapter):
    adapter_name = "mock"
    initially_online = True

    def __init__(self, config: CameraConfig, *, now_fn=time.time) -> None:
        super().__init__(config)
        self.now_fn = now_fn
        self.force_snapshot_failure = False
        self.force_health_offline = False

    def stream_urls(self) -> CameraStreamURLs:
        return build_proxy_stream_urls(self.config.id)

    def go2rtc_source_urls(self) -> dict[str, str]:
        return {
            "sub": f"mock://{self.config.id}/sub",
            "main": f"mock://{self.config.id}/main",
        }

    async def health(self) -> AdapterHealth:
        now = self.now_fn()
        if self.force_health_offline:
            return AdapterHealth(
                online=False,
                state="offline",
                checked_at_utc=utc_iso(now),
                latency_ms=None,
                detail="mock_offline",
            )
        return AdapterHealth(
            online=True,
            state="online",
            checked_at_utc=utc_iso(now),
            latency_ms=1.0,
            detail="mock_online",
        )

    async def snapshot(self) -> bytes:
        if self.force_snapshot_failure:
            from .base import AdapterUnavailableError

            raise AdapterUnavailableError("Camera snapshot unavailable")
        return MINIMAL_JPEG_BYTES

    async def list_recordings(self, date_str: str) -> list[RecordingSegment]:
        self.last_timeline_status = "ok"
        compact = date_str.replace("-", "")
        definitions = [
            ("08:00:00", "08:01:30", "motion"),
            ("12:00:00", "12:02:00", "continuous"),
            ("20:00:00", "20:00:45", "motion"),
        ]
        segments: list[RecordingSegment] = []
        for index, (start_clock, end_clock, event_type) in enumerate(definitions, start=1):
            start = datetime.strptime(f"{date_str} {start_clock}", "%Y-%m-%d %H:%M:%S").replace(
                tzinfo=timezone.utc
            )
            end = datetime.strptime(f"{date_str} {end_clock}", "%Y-%m-%d %H:%M:%S").replace(
                tzinfo=timezone.utc
            )
            clip_id = f"mock-{compact}-{index:03d}"
            payload = self._clip_bytes(clip_id)
            segments.append(
                RecordingSegment(
                    clip_id=clip_id,
                    start_utc=start.strftime("%Y-%m-%dT%H:%M:%SZ"),
                    end_utc=end.strftime("%Y-%m-%dT%H:%M:%SZ"),
                    duration_seconds=round((end - start).total_seconds(), 2),
                    event_type=event_type,
                    size_bytes=len(payload),
                )
            )
        return segments

    @staticmethod
    def _clip_bytes(clip_id: str) -> bytes:
        digest = hashlib.sha256(clip_id.encode("utf-8")).digest()[:8]
        return b"FAKE-MP4-FIXTURE:" + clip_id.encode("utf-8") + b":" + digest + bytes(range(48))

    async def stream_recording(self, clip_id: str) -> bytes:
        value = (clip_id or "").strip()
        if not value.startswith("mock-") or any(
            ch not in "ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789-_" for ch in value
        ):
            raise ClipNotFoundError("Clip not found")
        return self._clip_bytes(value)

    async def diagnose(self) -> dict[str, Any]:
        return {
            "adapter": self.adapter_name,
            "host_reachable": True,
            "ports": {"dvrip": True, "rtsp": True, "onvif": True, "http": True},
            "auth_status": "ok",
            "auth_ret": 100,
            "device_type": "mock",
            "hint": "Mock camera adapter is always reachable for offline UI preview.",
        }
