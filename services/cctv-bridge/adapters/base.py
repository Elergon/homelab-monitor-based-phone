"""Typed adapter interface for pluggable local LAN Camera Feed bridges."""

from __future__ import annotations

import abc
import asyncio
from pathlib import Path
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator

AdapterName = Literal["xiongmai_dvrip", "rtsp_generic", "mock"]


class CameraConfig(BaseModel):
    model_config = ConfigDict(extra="forbid")

    id: str = Field(pattern=r"^[a-z0-9][a-z0-9-]{0,62}$", description="Stable camera identifier.")
    name: str = Field(min_length=1, max_length=120, description="Camera display name.")
    adapter: AdapterName = Field(description="Pluggable camera adapter name.")
    host: str = Field(min_length=1, max_length=255, description="Camera LAN address.")
    username: str = Field(default="admin", max_length=120)
    password: str = Field(default="", repr=False)
    dvrip_port: int = Field(default=34567, ge=1, le=65535)
    rtsp_port: int = Field(default=554, ge=1, le=65535)
    onvif_port: int = Field(default=8899, ge=1, le=65535)
    http_port: int = Field(default=80, ge=1, le=65535)
    channel: int = Field(default=0, ge=0, le=16)
    snapshot_path: str = Field(default="/cgi-bin/snapshot.cgi", max_length=256)
    go2rtc_base_url: str = Field(default="http://127.0.0.1:1984", max_length=512)
    cache_dir: Path | None = Field(default=None, description="Base CACHE_DIR for last-good snapshots.")

    @field_validator("id", "name", "host")
    @classmethod
    def _strip(cls, value: str) -> str:
        stripped = value.strip()
        if not stripped:
            raise ValueError("value must not be blank")
        return stripped

    def stream_base(self, camera_id: str | None = None) -> str:
        ident = camera_id or self.id
        return f"/go2rtc/api"


class CameraStreamURLs(BaseModel):
    model_config = ConfigDict(extra="forbid")

    sub_webrtc_url: str
    sub_mse_url: str
    sub_mjpeg_url: str
    sub_mp4_url: str
    main_webrtc_url: str
    main_mse_url: str
    main_mp4_url: str
    snapshot_url: str


class AdapterHealth(BaseModel):
    model_config = ConfigDict(extra="forbid")

    online: bool
    state: Literal["online", "reconnecting", "offline"]
    checked_at_utc: str | None = None
    latency_ms: float | None = None
    detail: str | None = None


class RecordingSegment(BaseModel):
    model_config = ConfigDict(extra="forbid")

    clip_id: str
    start_utc: str
    end_utc: str
    duration_seconds: float
    event_type: str
    size_bytes: int


class AdapterError(RuntimeError):
    """Base error for adapter failures with sanitized messages."""


class AdapterUnavailableError(AdapterError):
    """The camera or bridge stream is unreachable."""


class ClipNotFoundError(AdapterError):
    """The requested SD-card clip does not exist."""


def build_proxy_stream_urls(camera_id: str) -> CameraStreamURLs:
    """Gateway-relative go2rtc proxy URLs using source names only (never credentials)."""
    return CameraStreamURLs(
        sub_webrtc_url=f"/go2rtc/api/webrtc?src={camera_id}_sub",
        sub_mse_url=f"/go2rtc/api/ws?src={camera_id}_sub",
        sub_mjpeg_url=f"/go2rtc/api/stream.mjpeg?src={camera_id}_sub",
        sub_mp4_url=f"/go2rtc/api/stream.mp4?src={camera_id}_sub",
        main_webrtc_url=f"/go2rtc/api/webrtc?src={camera_id}_main",
        main_mse_url=f"/go2rtc/api/ws?src={camera_id}_main",
        main_mp4_url=f"/go2rtc/api/stream.mp4?src={camera_id}_main",
        snapshot_url=f"/api/cameras/{camera_id}/snapshot",
    )


async def _probe_tcp(host: str, port: int, timeout: float = 1.5) -> bool:
    writer = None
    try:
        _reader, writer = await asyncio.wait_for(
            asyncio.open_connection(host, int(port)),
            timeout=timeout,
        )
        return True
    except Exception:  # noqa: BLE001
        return False
    finally:
        if writer is not None:
            try:
                writer.close()
                await writer.wait_closed()
            except Exception:  # noqa: BLE001
                pass


async def probe_camera_ports(
    config: CameraConfig, *, timeout: float = 1.5
) -> dict[str, bool]:
    """Concurrently probe DVRIP, RTSP, ONVIF, and HTTP TCP reachability."""
    dvrip, rtsp, onvif, http = await asyncio.gather(
        _probe_tcp(config.host, config.dvrip_port, timeout),
        _probe_tcp(config.host, config.rtsp_port, timeout),
        _probe_tcp(config.host, config.onvif_port, timeout),
        _probe_tcp(config.host, config.http_port, timeout),
    )
    return {
        "dvrip": bool(dvrip),
        "rtsp": bool(rtsp),
        "onvif": bool(onvif),
        "http": bool(http),
    }


class CameraAdapter(abc.ABC):
    """Abstract pluggable adapter interface for a local LAN camera."""

    adapter_name: str = "base"
    initially_online: bool = False

    def __init__(self, config: CameraConfig) -> None:
        self.config = config
        self.last_timeline_status: str | None = None

    @abc.abstractmethod
    def stream_urls(self) -> CameraStreamURLs:
        """Return gateway-relative stream URLs (never credentials)."""

    @abc.abstractmethod
    def go2rtc_source_urls(self) -> dict[str, str]:
        """Return internal go2rtc source URLs for sub and main streams."""

    @abc.abstractmethod
    async def health(self) -> AdapterHealth:
        """Probe camera/bridge reachability."""

    @abc.abstractmethod
    async def snapshot(self) -> bytes:
        """Fetch a JPEG Camera Feed snapshot or raise AdapterUnavailableError."""

    @abc.abstractmethod
    async def list_recordings(self, date_str: str) -> list[RecordingSegment]:
        """Query the camera SD card Recording Timeline for a YYYY-MM-DD date."""

    @abc.abstractmethod
    async def stream_recording(self, clip_id: str) -> bytes:
        """Fetch an on-demand SD-card clip by clip_id."""

    async def diagnose(self) -> dict[str, Any]:
        """Probe camera ports and return sanitized diagnostics (never credentials)."""
        ports = await probe_camera_ports(self.config, timeout=1.5)
        host_reachable = any(ports.values())
        return {
            "adapter": self.adapter_name,
            "host_reachable": host_reachable,
            "ports": ports,
            "auth_status": "not_applicable",
            "auth_ret": None,
            "device_type": self.adapter_name,
            "hint": (
                "Camera host is reachable." if host_reachable else "Camera host is unreachable."
            ),
        }

    def public_info(self) -> dict[str, Any]:
        return {
            "id": self.config.id,
            "name": self.config.name,
            "adapter": self.adapter_name,
        }
