"""Generic RTSP/ONVIF adapter for other camera brands."""

from __future__ import annotations

import asyncio
import time
from typing import Any
from urllib.parse import quote

from .base import (
    AdapterHealth,
    AdapterUnavailableError,
    CameraAdapter,
    CameraConfig,
    CameraStreamURLs,
    ClipNotFoundError,
    RecordingSegment,
    build_proxy_stream_urls,
    probe_camera_ports,
)

from .xiongmai_dvrip import utc_iso


class RtspGenericAdapter(CameraAdapter):
    adapter_name = "rtsp_generic"

    def __init__(self, config: CameraConfig, *, timeout: float = 3.0, now_fn=time.time) -> None:
        super().__init__(config)
        self.timeout = float(timeout)
        self.now_fn = now_fn

    def stream_urls(self) -> CameraStreamURLs:
        return build_proxy_stream_urls(self.config.id)

    def go2rtc_source_urls(self) -> dict[str, str]:
        user = quote(self.config.username, safe="")
        password = quote(self.config.password, safe="")
        base = f"rtsp://{user}:{password}@{self.config.host}:{self.config.rtsp_port}"
        return {"sub": f"{base}/stream2", "main": f"{base}/stream1"}

    async def health(self) -> AdapterHealth:
        now = self.now_fn()
        started = time.perf_counter()
        try:
            _reader, writer = await asyncio.wait_for(
                asyncio.open_connection(self.config.host, self.config.rtsp_port),
                timeout=self.timeout,
            )
            latency_ms = round((time.perf_counter() - started) * 1000.0, 2)
            writer.close()
            try:
                await writer.wait_closed()
            except Exception:  # noqa: BLE001
                pass
            return AdapterHealth(
                online=True,
                state="online",
                checked_at_utc=utc_iso(now),
                latency_ms=latency_ms,
                detail="rtsp_reachable",
            )
        except Exception:  # noqa: BLE001
            return AdapterHealth(
                online=False,
                state="offline",
                checked_at_utc=utc_iso(now),
                latency_ms=None,
                detail="camera_unreachable",
            )

    async def snapshot(self) -> bytes:
        raise AdapterUnavailableError("Camera snapshot unavailable for generic RTSP adapter")

    async def list_recordings(self, date_str: str) -> list[RecordingSegment]:
        self.last_timeline_status = "recordings_not_supported"
        return []

    async def stream_recording(self, clip_id: str) -> bytes:
        raise ClipNotFoundError("Clip not found")

    async def diagnose(self) -> dict[str, Any]:
        ports = await probe_camera_ports(self.config, timeout=1.5)
        host_reachable = any(ports.values())
        auth_status = "not_applicable"
        hint = (
            "RTSP camera host is reachable."
            if host_reachable
            else "Camera host is unreachable on RTSP, DVRIP, ONVIF, and HTTP ports."
        )
        return {
            "adapter": self.adapter_name,
            "host_reachable": host_reachable,
            "ports": ports,
            "auth_status": auth_status,
            "auth_ret": None,
            "device_type": "rtsp_generic",
            "hint": hint,
        }
