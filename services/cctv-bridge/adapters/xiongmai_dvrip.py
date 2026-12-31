"""Xiongmai / iCSee LAN reference adapter with pure-Python DVRIP framing."""

from __future__ import annotations

import asyncio
import base64
import hashlib
import json
import os
import struct
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any
from urllib.parse import quote

import httpx

from .base import (
    AdapterHealth,
    AdapterUnavailableError,
    CameraAdapter,
    CameraConfig,
    CameraStreamURLs,
    ClipNotFoundError,
    RecordingSegment,
    build_proxy_stream_urls,
)

DVRIP_MAGIC = b"\xff\x00"
HEADER_STRUCT = struct.Struct("<2sHIIBBHI")
assert HEADER_STRUCT.size == 20
LOGIN_MESSAGE_ID = 1000
FILE_QUERY_MESSAGE_ID = 1440


def utc_iso(epoch: float | None = None) -> str:
    return datetime.fromtimestamp(time.time() if epoch is None else epoch, tz=timezone.utc).strftime(
        "%Y-%m-%dT%H:%M:%SZ"
    )


def build_dvrip_frame(
    payload: bytes | dict[str, Any],
    *,
    session_id: int = 0,
    sequence: int = 0,
    total: int = 1,
    current: int = 0,
    offset: int = 0,
    version: int = 0,
) -> bytes:
    """Build a Sofia/Xiongmai-style DVRIP frame (magic 0xFF 0x00 + 20-byte header + JSON)."""
    if isinstance(payload, (bytes, bytearray)):
        raw = bytes(payload)
    else:
        raw = json.dumps(payload, separators=(",", ":"), ensure_ascii=False).encode("utf-8")
    header = HEADER_STRUCT.pack(
        DVRIP_MAGIC,
        int(version) & 0xFFFF,
        int(session_id) & 0xFFFFFFFF,
        int(sequence) & 0xFFFFFFFF,
        int(total) & 0xFF,
        int(current) & 0xFF,
        int(offset) & 0xFFFF,
        len(raw),
    )
    return header + raw


def parse_dvrip_header(header: bytes) -> dict[str, Any]:
    if len(header) < HEADER_STRUCT.size:
        raise ValueError("truncated DVRIP header")
    magic, version, session_id, sequence, total, current, offset, length = HEADER_STRUCT.unpack_from(
        header, 0
    )
    if magic != DVRIP_MAGIC:
        raise ValueError("invalid DVRIP magic")
    return {
        "version": version,
        "session_id": session_id,
        "sequence": sequence,
        "total": total,
        "current": current,
        "offset": offset,
        "length": length,
    }


def parse_dvrip_frame(data: bytes) -> dict[str, Any]:
    if len(data) < HEADER_STRUCT.size:
        raise ValueError("truncated DVRIP frame")
    meta = parse_dvrip_header(data[: HEADER_STRUCT.size])
    length = int(meta["length"])
    if len(data) < HEADER_STRUCT.size + length:
        raise ValueError("truncated DVRIP payload")
    payload = data[HEADER_STRUCT.size: HEADER_STRUCT.size + length]
    parsed: Any = None
    try:
        parsed = json.loads(payload.decode("utf-8"))
    except (UnicodeDecodeError, ValueError):
        parsed = None
    meta.update({"payload": payload, "json": parsed})
    return meta


async def read_dvrip_frame(reader: asyncio.StreamReader) -> dict[str, Any]:
    header = await reader.readexactly(HEADER_STRUCT.size)
    meta = parse_dvrip_header(header)
    body = await reader.readexactly(int(meta["length"]))
    return parse_dvrip_frame(header + body)


def build_login_payload(config: CameraConfig) -> dict[str, Any]:
    digest = hashlib.md5(config.password.encode("utf-8")).hexdigest().upper()
    return {
        "Id": LOGIN_MESSAGE_ID,
        "Name": "Login",
        "Params": {
            "User": config.username,
            "Password": digest,
            "EncryptType": "MD5",
        },
    }


def build_file_query_payload(config: CameraConfig, date_str: str) -> dict[str, Any]:
    return {
        "Id": FILE_QUERY_MESSAGE_ID,
        "Name": "OPFileQuery",
        "Params": {
            "BeginTime": f"{date_str} 00:00:00",
            "EndTime": f"{date_str} 23:59:59",
            "Channel": int(config.channel),
            "Type": "dav",
        },
    }


def encode_clip_id(file_path: str) -> str:
    return base64.urlsafe_b64encode(file_path.encode("utf-8")).decode("ascii").rstrip("=")


def decode_clip_id(clip_id: str) -> str:
    value = (clip_id or "").strip()
    if not value or any(ch not in "ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789-_" for ch in value):
        raise ValueError("invalid clip_id")
    padded = value + "=" * (-len(value) % 4)
    try:
        decoded = base64.urlsafe_b64decode(padded.encode("ascii")).decode("utf-8")
    except Exception as exc:  # noqa: BLE001
        raise ValueError("invalid clip_id") from exc
    if not decoded or decoded.startswith("/") or ".." in decoded.replace("\\", "/").split("/"):
        raise ValueError("invalid clip_id path")
    if "\x00" in decoded:
        raise ValueError("invalid clip_id path")
    return decoded


def _parse_timestamp(value: str) -> datetime | None:
    text = str(value or "").strip()
    if not text:
        return None
    if text.endswith("Z"):
        text = text[:-1]
    for fmt in (
        "%Y-%m-%d %H:%M:%S",
        "%Y-%m-%dT%H:%M:%S",
        "%Y/%m/%d %H:%M:%S",
        "%Y-%m-%d %H:%M:%S.%f",
        "%Y-%m-%dT%H:%M:%S.%f",
    ):
        try:
            return datetime.strptime(text, fmt).replace(tzinfo=timezone.utc)
        except ValueError:
            continue
    try:
        parsed = datetime.fromisoformat(text)
        if parsed.tzinfo is None:
            parsed = parsed.replace(tzinfo=timezone.utc)
        return parsed.astimezone(timezone.utc)
    except ValueError:
        return None


def _extract_segment_list(payload: Any) -> list[Any]:
    if isinstance(payload, list):
        return payload
    if not isinstance(payload, dict):
        return []
    params = payload.get("Params")
    if isinstance(params, list):
        return params
    for container in (params if isinstance(params, dict) else {}, payload):
        for key in ("OPFileQuery", "Names", "Segments", "Files", "Records", "List"):
            value = container.get(key) if isinstance(container, dict) else None
            if isinstance(value, list):
                return value
            if isinstance(value, dict) and isinstance(value.get("List"), list):
                return value["List"]
    return []


def parse_file_query_response(payload: Any, date_str: str) -> list[RecordingSegment]:
    """Parse an OPFileQuery response payload into Recording Timeline segments."""
    items = _extract_segment_list(payload)
    if not items:
        return []
    segments: list[RecordingSegment] = []
    for index, item in enumerate(items):
        if not isinstance(item, dict):
            continue
        file_path = (
            item.get("FilePath")
            or item.get("FileName")
            or item.get("Path")
            or item.get("Name")
            or f"clip_{date_str}_{index}"
        )
        start_raw = item.get("BeginTime") or item.get("StartTime") or item.get("Start")
        end_raw = item.get("EndTime") or item.get("StopTime") or item.get("End")
        start_dt = _parse_timestamp(str(start_raw)) if start_raw else _parse_timestamp(f"{date_str} 00:00:00")
        if start_dt is None:
            continue
        end_dt = _parse_timestamp(str(end_raw)) if end_raw else start_dt + timedelta(minutes=1)
        if end_dt is None or end_dt < start_dt:
            continue
        try:
            size_bytes = int(
                item.get("FileSize")
                or item.get("Size")
                or item.get("Length")
                or item.get("Length2")
                or 0
            )
        except (TypeError, ValueError):
            size_bytes = 0
        event_type = str(
            item.get("Event") or item.get("EventType") or item.get("Type") or "continuous"
        ).lower()
        segments.append(
            RecordingSegment(
                clip_id=encode_clip_id(str(file_path)),
                start_utc=start_dt.strftime("%Y-%m-%dT%H:%M:%SZ"),
                end_utc=end_dt.strftime("%Y-%m-%dT%H:%M:%SZ"),
                duration_seconds=round(max(0.0, (end_dt - start_dt).total_seconds()), 2),
                event_type=event_type,
                size_bytes=max(0, size_bytes),
            )
        )
    segments.sort(key=lambda segment: (segment.start_utc, segment.clip_id))
    return segments


def _looks_like_jpeg(data: bytes) -> bool:
    return len(data) >= 4 and data[:2] == b"\xff\xd8" and data[-2:] == b"\xff\xd9"


def _write_last_good_atomic(cache_dir: Path, camera_id: str, data: bytes) -> None:
    target_dir = cache_dir / "cctv"
    target_dir.mkdir(parents=True, exist_ok=True)
    target = target_dir / f"last_good_{camera_id}.jpg"
    tmp = target.with_name(f"{target.name}.tmp.{os.getpid()}")
    try:
        with open(tmp, "wb") as handle:
            handle.write(data)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(tmp, target)
    finally:
        if tmp.exists():
            try:
                tmp.unlink()
            except OSError:
                pass


class XiongmaiDvripAdapter(CameraAdapter):
    """Reference adapter for Xiongmai / iCSee cameras on a local LAN."""

    adapter_name = "xiongmai_dvrip"

    def __init__(
        self,
        config: CameraConfig,
        *,
        client_factory=None,
        timeout: float = 3.0,
        now_fn=time.time,
    ) -> None:
        super().__init__(config)
        self._client_factory = client_factory
        self.timeout = float(timeout)
        self.now_fn = now_fn

    def stream_urls(self) -> CameraStreamURLs:
        return build_proxy_stream_urls(self.config.id)

    def go2rtc_source_urls(self) -> dict[str, str]:
        user = quote(self.config.username, safe="")
        password = quote(self.config.password, safe="")
        base = (
            f"dvrip://{user}:{password}@{self.config.host}:{self.config.dvrip_port}"
            f"?channel={self.config.channel}"
        )
        return {"sub": f"{base}&subtype=1", "main": f"{base}&subtype=0"}

    async def health(self) -> AdapterHealth:
        now = self.now_fn()
        started = time.perf_counter()
        try:
            _reader, writer = await asyncio.wait_for(
                asyncio.open_connection(self.config.host, self.config.dvrip_port),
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
                detail="tcp_reachable",
            )
        except Exception:  # noqa: BLE001
            return AdapterHealth(
                online=False,
                state="offline",
                checked_at_utc=utc_iso(now),
                latency_ms=None,
                detail="camera_unreachable",
            )

    async def _exchange(self, payloads: list[dict[str, Any]]) -> list[dict[str, Any]]:
        reader, writer = await asyncio.wait_for(
            asyncio.open_connection(self.config.host, self.config.dvrip_port),
            timeout=self.timeout,
        )
        session_id = 0
        responses: list[dict[str, Any]] = []
        try:
            for sequence, payload in enumerate(payloads):
                writer.write(
                    build_dvrip_frame(
                        payload,
                        session_id=session_id,
                        sequence=sequence,
                        total=1,
                        current=0,
                        offset=0,
                    )
                )
                await writer.drain()
                frame = await asyncio.wait_for(read_dvrip_frame(reader), timeout=self.timeout)
                if frame.get("session_id"):
                    session_id = int(frame["session_id"])
                parsed = frame.get("json")
                responses.append(parsed if isinstance(parsed, dict) else {})
            return responses
        finally:
            try:
                writer.close()
                await writer.wait_closed()
            except Exception:  # noqa: BLE001
                pass

    async def list_recordings(self, date_str: str) -> list[RecordingSegment]:
        self.last_timeline_status = None
        payloads = [
            build_login_payload(self.config),
            build_file_query_payload(self.config, date_str),
        ]
        try:
            responses = await self._exchange(payloads)
        except Exception:  # noqa: BLE001 - unreachable/offline camera returns empty timeline
            self.last_timeline_status = "camera_unreachable"
            try:
                import dvr  # type: ignore  # optional python-dvr hook when installed
            except Exception:
                return []
            return []
        login_resp = next(
            (item for item in responses if item.get("Id") == LOGIN_MESSAGE_ID),
            responses[0] if responses else {},
        )
        login_ret = login_resp.get("Ret")
        if login_ret is not None and login_ret != 100:
            self.last_timeline_status = f"login_failed_{login_ret}"
            return []
        query_resp = next(
            (item for item in responses if item.get("Id") == FILE_QUERY_MESSAGE_ID),
            responses[-1] if responses else {},
        )
        query_ret = query_resp.get("Ret")
        if query_ret is not None and query_ret != 100:
            self.last_timeline_status = f"query_failed_{query_ret}"
            return []
        self.last_timeline_status = "ok"
        return parse_file_query_response(query_resp, date_str)

    async def snapshot(self) -> bytes:
        factory = self._client_factory or (
            lambda: httpx.AsyncClient(timeout=self.timeout, follow_redirects=True)
        )
        frame_url = (
            f"{self.config.go2rtc_base_url.rstrip('/')}/api/frame.jpeg"
            f"?src={self.config.id}_sub"
        )
        try:
            async with factory() as client:
                response = await client.get(frame_url)
                if response.status_code == 200 and _looks_like_jpeg(response.content):
                    self._cache_last_good(response.content, self.now_fn())
                    return response.content
        except Exception:  # noqa: BLE001
            pass
        fallback_url = (
            f"http://{self.config.host}:{self.config.http_port}"
            f"{self.config.snapshot_path}"
        )
        auth = (
            httpx.BasicAuth(self.config.username, self.config.password)
            if self.config.password
            else None
        )
        try:
            async with factory() as client:
                response = await client.get(
                    fallback_url,
                    params={"channel": self.config.channel},
                    auth=auth,
                )
                if response.status_code == 200 and _looks_like_jpeg(response.content):
                    self._cache_last_good(response.content, self.now_fn())
                    return response.content
        except Exception:  # noqa: BLE001
            pass
        raise AdapterUnavailableError("Camera snapshot unavailable")

    def _cache_last_good(self, jpeg_bytes: bytes, now: float) -> None:
        if self.config.cache_dir is None:
            return
        try:
            _write_last_good_atomic(Path(self.config.cache_dir), self.config.id, jpeg_bytes)
            ts = Path(self.config.cache_dir) / "cctv" / f"last_good_{self.config.id}.jpg"
            try:
                os.utime(ts, (now, now))
            except OSError:
                pass
        except OSError:
            pass

    async def stream_recording(self, clip_id: str) -> bytes:
        try:
            decode_clip_id(clip_id)
        except ValueError as exc:
            raise ClipNotFoundError("Clip not found") from exc
        raise AdapterUnavailableError("DVRIP clip download is unavailable without python-dvr")
