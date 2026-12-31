"""Pluggable camera adapter registry and factory."""

from __future__ import annotations

from typing import Callable

from .base import (
    AdapterError,
    AdapterHealth,
    AdapterUnavailableError,
    CameraAdapter,
    CameraConfig,
    CameraStreamURLs,
    ClipNotFoundError,
    RecordingSegment,
    build_proxy_stream_urls,
)
from .mock_adapter import MINIMAL_JPEG_BYTES, MockAdapter
from .rtsp_generic import RtspGenericAdapter
from .xiongmai_dvrip import (
    XiongmaiDvripAdapter,
    build_dvrip_frame,
    parse_dvrip_frame,
    parse_file_query_response,
)

__all__ = [
    "AdapterError",
    "AdapterHealth",
    "AdapterUnavailableError",
    "CameraAdapter",
    "CameraConfig",
    "CameraStreamURLs",
    "ClipNotFoundError",
    "MINIMAL_JPEG_BYTES",
    "MockAdapter",
    "RecordingSegment",
    "RtspGenericAdapter",
    "XiongmaiDvripAdapter",
    "build_dvrip_frame",
    "build_proxy_stream_urls",
    "create_camera_adapter",
    "parse_dvrip_frame",
    "parse_file_query_response",
]


def create_camera_adapter(
    config: CameraConfig,
    *,
    client_factory: Callable | None = None,
    timeout: float = 3.0,
) -> CameraAdapter:
    """Create a camera adapter from a CameraConfig adapter name."""
    if config.adapter == "xiongmai_dvrip":
        return XiongmaiDvripAdapter(config, client_factory=client_factory, timeout=timeout)
    if config.adapter == "rtsp_generic":
        return RtspGenericAdapter(config, timeout=timeout)
    if config.adapter == "mock":
        return MockAdapter(config)
    raise ValueError(f"Unsupported camera adapter: {config.adapter}")
