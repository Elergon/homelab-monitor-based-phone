"""Xiongmai / iCSee LAN reference adapter with pure-Python DVRIP framing."""

from __future__ import annotations

import asyncio
import base64
import hashlib
import json
import os
import shutil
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
    probe_camera_ports,
)

DVRIP_MAGIC = b"\xff\x00"
HEADER_STRUCT = struct.Struct("<2sHIIBBHI")
assert HEADER_STRUCT.size == 20
LOGIN_MESSAGE_ID = 1000
FILE_QUERY_MESSAGE_ID = 1440
PLAYBACK_MESSAGE_ID = 1420
PLAYBACK_CLAIM_ID = 1424
PLAYBACK_DATA_MESSAGE_ID = 1426
_SOFIA_COMMAND_IDS = {
    LOGIN_MESSAGE_ID,
    FILE_QUERY_MESSAGE_ID,
    PLAYBACK_MESSAGE_ID,
    PLAYBACK_CLAIM_ID,
}
_PLAYBACK_MAX_BYTES = 32 * 1024 * 1024
_PLAYBACK_MAX_SECONDS = 15.0
_FORBIDDEN_CLIP_PREFIXES = (
    "/etc",
    "/proc",
    "/sys",
    "/dev",
    "/root",
    "/home",
    "/usr",
    "/bin",
    "/sbin",
    "/var",
    "/tmp",
    "/boot",
    "/lib",
    "/lib64",
    "/opt",
    "/mnt",
    "/media",
    "/srv",
    "/run",
)


def utc_iso(epoch: float | None = None) -> str:
    return datetime.fromtimestamp(time.time() if epoch is None else epoch, tz=timezone.utc).strftime(
        "%Y-%m-%dT%H:%M:%SZ"
    )


def sofia_hash(password: str) -> str:
    """Return Xiongmai Sofia's 8-character password hash."""
    digest = hashlib.md5(password.encode("utf-8")).digest()
    chars = "0123456789ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz"
    return "".join(chars[(digest[2 * i] + digest[2 * i + 1]) % 62] for i in range(8))


def _message_id_for_payload(payload: Any) -> int:
    if not isinstance(payload, dict):
        return 0
    raw_id = payload.get("Id")
    if raw_id is not None:
        try:
            return int(raw_id)
        except (TypeError, ValueError):
            pass
    name = str(payload.get("Name") or "")
    if name == "OPFileQuery":
        return FILE_QUERY_MESSAGE_ID
    if name == "OPPlayBack":
        action = ""
        nested = payload.get("OPPlayBack")
        if isinstance(nested, dict):
            action = str(nested.get("Action") or "")
        return PLAYBACK_CLAIM_ID if action == "Claim" else PLAYBACK_MESSAGE_ID
    if "PassWord" in payload and "UserName" in payload:
        return LOGIN_MESSAGE_ID
    if name == "Login":
        return LOGIN_MESSAGE_ID
    return 0


def build_dvrip_frame(
    payload: bytes | dict[str, Any],
    *,
    msg_id: int = 0,
    session_id: int = 0,
    sequence: int = 0,
    total: int = 0,
    current: int = 0,
    version: int = 0,
    offset: int | None = None,
) -> bytes:
    """Build a Sofia/Xiongmai-style DVRIP frame (magic 0xFF 0x00 + 20-byte header + JSON)."""
    resolved_msg_id = int(msg_id or 0)
    if offset is not None and resolved_msg_id == 0:
        resolved_msg_id = int(offset)
    if isinstance(payload, dict) and resolved_msg_id == 0 and "Id" in payload:
        try:
            resolved_msg_id = int(payload["Id"])
        except (TypeError, ValueError):
            resolved_msg_id = 0
    if isinstance(payload, (bytes, bytearray, memoryview)):
        raw = bytes(payload)
    else:
        raw = json.dumps(payload, separators=(",", ":"), ensure_ascii=False).encode("utf-8")
    if resolved_msg_id in _SOFIA_COMMAND_IDS and not raw.endswith((b"\x00", b"\n")):
        raw = raw + b"\x00"
    header = HEADER_STRUCT.pack(
        DVRIP_MAGIC,
        int(version) & 0xFFFF,
        int(session_id) & 0xFFFFFFFF,
        int(sequence) & 0xFFFFFFFF,
        int(total) & 0xFF,
        int(current) & 0xFF,
        resolved_msg_id & 0xFFFF,
        len(raw),
    )
    return header + raw


def parse_dvrip_header(header: bytes) -> dict[str, Any]:
    if len(header) < HEADER_STRUCT.size:
        raise ValueError("truncated DVRIP header")
    magic, version, session_id, sequence, total, current, msg_id, length = HEADER_STRUCT.unpack_from(
        header, 0
    )
    # Real Xiongmai/Sofia cameras use head byte 0xFF and version byte 0x00 or 0x01
    # (requests typically send 0xFF 0x00; responses from IPC firmware return 0xFF 0x01).
    if magic[0] != 0xFF or magic[1] not in (0x00, 0x01):
        raise ValueError("invalid DVRIP magic")
    return {
        "version": (magic[1] << 16) | version if version else magic[1],
        "session_id": session_id,
        "sequence": sequence,
        "total": total,
        "current": current,
        "msg_id": msg_id,
        "offset": msg_id,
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
        cleaned = payload.strip(b"\x00\r\n ")
        parsed = json.loads(cleaned.decode("utf-8"))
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
    return {
        "EncryptType": "MD5",
        "LoginType": "DVRIP-Web",
        "PassWord": sofia_hash(config.password),
        "UserName": config.username,
    }


def build_file_query_payload(
    config: CameraConfig,
    date_str: str,
    session_id_hex: str = "0x00000000",
) -> dict[str, Any]:
    return {
        "Name": "OPFileQuery",
        "OPFileQuery": {
            "BeginTime": f"{date_str} 00:00:00",
            "Channel": int(config.channel),
            "DriverTypeMask": "0x0000FFFF",
            "EndTime": f"{date_str} 23:59:59",
            "Event": "*",
            "StreamType": "0x00000000",
            "Type": "h264",
        },
        "SessionID": session_id_hex,
    }


def _extract_times_from_filename(file_path: str) -> tuple[str | None, str | None]:
    """Extract Begin/End timestamps from standard Xiongmai SD paths when present."""
    import re

    m = re.search(r"(\d{4}-\d{2}-\d{2})/\d+/(\d{2})\.(\d{2})\.(\d{2})-(\d{2})\.(\d{2})\.(\d{2})", file_path)
    if not m:
        return None, None
    day, sh, sm, ss, eh, em, es = m.groups()
    return f"{day} {sh}:{sm}:{ss}", f"{day} {eh}:{em}:{es}"


def build_playback_payload(
    config: CameraConfig,
    file_path: str,
    action: str = "DownloadStart",
    session_id_hex: str = "0x00000000",
) -> dict[str, Any]:
    start_time, end_time = _extract_times_from_filename(file_path)
    op: dict[str, Any] = {
        "Action": action,
        "FileName": file_path,
        "Parameter": {
            "FileName": file_path,
            "IntelligentPlayBackEvent": "",
            "IntelligentPlayBackSpeed": 0,
            "PlayMode": "ByName",
            "TransMode": "TCP",
            "Value": 0,
        },
        "StreamType": "0x00000000",
    }
    if start_time and end_time:
        op["StartTime"] = start_time
        op["EndTime"] = end_time
    return {
        "Name": "OPPlayBack",
        "OPPlayBack": op,
        "SessionID": session_id_hex,
    }


def demux_xiongmai_media(data: bytes) -> tuple[bytes, str, bool]:
    """Extract raw Annex-B H.264/HEVC elementary stream from Xiongmai Sofia packets.

    Returns (elementary_bytes, codec_name, was_xiongmai_container).
    """
    if b"\x00\x00\x01\xfc" not in data and b"\x00\x00\x01\xfd" not in data:
        return data, "h264", False
    out = bytearray()
    codec = "h264"
    i = 0
    n = len(data)
    while i + 8 <= n:
        if data[i : i + 3] != b"\x00\x00\x01":
            idx = data.find(b"\x00\x00\x01", i + 1)
            if idx < 0:
                break
            i = idx
            continue
        tag = data[i + 3]
        if tag == 0xFC:  # Video I-frame (16-byte Sofia header)
            if i + 16 > n:
                break
            vtype = data[i + 4] & 0x0F
            codec = "hevc" if vtype == 3 else "h264"
            plen = struct.unpack_from("<I", data, i + 12)[0]
            end = min(n, i + 16 + plen)
            out.extend(data[i + 16 : end])
            i = end
        elif tag == 0xFD:  # Video P-frame (8-byte Sofia header)
            plen = struct.unpack_from("<I", data, i + 4)[0]
            end = min(n, i + 8 + plen)
            out.extend(data[i + 8 : end])
            i = end
        elif tag in (0xFA, 0xF9):  # Audio or Info packet (8-byte header, uint16 len at +6)
            plen = struct.unpack_from("<H", data, i + 6)[0]
            i = min(n, i + 8 + plen)
        elif tag == 0xF8:  # Extra/metadata packet (16-byte header, uint32 len at +12)
            if i + 16 > n:
                break
            plen = struct.unpack_from("<I", data, i + 12)[0]
            i = min(n, i + 16 + plen)
        else:
            i += 4
    if not out:
        return data, "h264", False
    return bytes(out), codec, True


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
    if not decoded or "\x00" in decoded or "\\" in decoded:
        raise ValueError("invalid clip_id path")
    if decoded.startswith("//"):
        raise ValueError("invalid clip_id path")
    if ".." in decoded:
        raise ValueError("invalid clip_id path")
    segments = decoded.split("/")
    if any(segment in {".", ".."} for segment in segments):
        raise ValueError("invalid clip_id path")
    if decoded.startswith("/"):
        lowered = decoded.lower()
        if lowered == "/":
            raise ValueError("invalid clip_id path")
        for prefix in _FORBIDDEN_CLIP_PREFIXES:
            if lowered == prefix or lowered.startswith(prefix + "/"):
                raise ValueError("invalid clip_id path")
    return decoded


def _as_int(value: Any) -> int | None:
    if value is None or isinstance(value, bool):
        return None
    try:
        return int(value)
    except (TypeError, ValueError):
        return None


def _classify_dvrip_ret(ret: int | None, *, prefix: str) -> str | None:
    if ret is None or ret == 100:
        return None
    if ret == 205:
        return "auth_failed_wrong_password"
    if ret == 203:
        return "auth_failed_user_not_found"
    if ret == 511:
        return "no_recordings"
    return f"{prefix}_{ret}"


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


def _parse_size_bytes(item: dict[str, Any]) -> int:
    if "FileLength" in item and item.get("FileLength") is not None:
        value = item.get("FileLength")
        if isinstance(value, str):
            text = value.strip()
            if text.lower().startswith("0x"):
                try:
                    return max(0, int(text, 16) * 1024)
                except ValueError:
                    pass
            else:
                try:
                    return max(0, int(float(text)))
                except ValueError:
                    pass
        elif isinstance(value, (int, float)):
            return max(0, int(value))
    for key in ("FileSize", "Size", "Length", "Length2"):
        value = item.get(key)
        if value is None:
            continue
        try:
            if isinstance(value, str) and value.strip().lower().startswith("0x"):
                return max(0, int(value.strip(), 16))
            return max(0, int(value))
        except (TypeError, ValueError):
            continue
    return 0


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
            item.get("FileName")
            or item.get("FilePath")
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
        size_bytes = _parse_size_bytes(item)
        raw_event = item.get("Event") or item.get("EventType") or item.get("Type") or "continuous"
        event_type = str(raw_event).lower()
        if event_type in {"*", ""}:
            event_type = "continuous"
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

    def go2rtc_extra_sources(self) -> dict[str, list[str]]:
        user = quote(self.config.username, safe="")
        password = quote(self.config.password, safe="")
        channel = int(self.config.channel) + 1
        host = self.config.host
        port = self.config.rtsp_port
        base = f"rtsp://{user}:{password}@{host}:{port}/user={user}&password={password}&channel={channel}"
        return {
            "sub": [f"{base}&stream=1.sdp?real_stream"],
            "main": [f"{base}&stream=0.sdp?real_stream"],
        }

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

    async def _exchange_frames(self, payloads: list[Any]) -> list[dict[str, Any]]:
        reader, writer = await asyncio.wait_for(
            asyncio.open_connection(self.config.host, self.config.dvrip_port),
            timeout=self.timeout,
        )
        session_id = 0
        frames: list[dict[str, Any]] = []
        try:
            for sequence, item in enumerate(payloads):
                if isinstance(item, tuple) and len(item) == 2:
                    msg_id, payload = int(item[0]), item[1]
                else:
                    payload = item
                    msg_id = 0
                if not msg_id:
                    msg_id = _message_id_for_payload(payload)
                writer.write(
                    build_dvrip_frame(
                        payload,
                        msg_id=msg_id,
                        session_id=session_id,
                        sequence=sequence,
                        total=0,
                        current=0,
                    )
                )
                await writer.drain()
                frame = await asyncio.wait_for(read_dvrip_frame(reader), timeout=self.timeout)
                if frame.get("session_id"):
                    session_id = int(frame["session_id"])
                frames.append(frame)
            return frames
        finally:
            try:
                writer.close()
                await writer.wait_closed()
            except Exception:  # noqa: BLE001
                pass

    async def _exchange(self, payloads: list[Any]) -> list[dict[str, Any]]:
        frames = await self._exchange_frames(payloads)
        responses: list[dict[str, Any]] = []
        for frame in frames:
            parsed = frame.get("json")
            entry = parsed if isinstance(parsed, dict) else {}
            entry = dict(entry)
            entry.setdefault("_msg_id", frame.get("msg_id"))
            entry.setdefault("_session_id", frame.get("session_id"))
            responses.append(entry)
        return responses

    @staticmethod
    def _session_hex(response: dict[str, Any], frame: dict[str, Any] | None = None) -> str:
        for key in ("SessionID", "SessionId", "Session"):
            value = response.get(key)
            if isinstance(value, str) and value.strip():
                return value.strip()
        sid = 0
        if frame is not None:
            sid = int(frame.get("session_id") or 0)
        return f"0x{sid & 0xFFFFFFFF:08X}"

    async def list_recordings(self, date_str: str) -> list[RecordingSegment]:
        self.last_timeline_status = None
        reader = None
        writer = None
        try:
            reader, writer = await asyncio.wait_for(
                asyncio.open_connection(self.config.host, self.config.dvrip_port),
                timeout=self.timeout,
            )
            writer.write(
                build_dvrip_frame(
                    build_login_payload(self.config),
                    msg_id=LOGIN_MESSAGE_ID,
                    session_id=0,
                    sequence=0,
                )
            )
            await writer.drain()
            login_frame = await asyncio.wait_for(read_dvrip_frame(reader), timeout=self.timeout)
            login_resp = login_frame.get("json")
            if not isinstance(login_resp, dict):
                login_resp = {}
            login_ret = _as_int(login_resp.get("Ret"))
            login_status = _classify_dvrip_ret(login_ret, prefix="login_failed")
            if login_status is not None:
                self.last_timeline_status = login_status
                return []
            session_id = int(login_frame.get("session_id") or 0)
            session_hex = self._session_hex(login_resp, login_frame)
            writer.write(
                build_dvrip_frame(
                    build_file_query_payload(self.config, date_str, session_hex),
                    msg_id=FILE_QUERY_MESSAGE_ID,
                    session_id=session_id,
                    sequence=1,
                )
            )
            await writer.drain()
            query_frame = await asyncio.wait_for(read_dvrip_frame(reader), timeout=self.timeout)
            query_resp = query_frame.get("json")
            if not isinstance(query_resp, dict):
                query_resp = {}
            query_ret = _as_int(query_resp.get("Ret"))
            query_status = _classify_dvrip_ret(query_ret, prefix="query_failed")
            if query_status is not None:
                self.last_timeline_status = query_status
                return []
            self.last_timeline_status = "ok"
            return parse_file_query_response(query_resp, date_str)
        except Exception:  # noqa: BLE001 - unreachable/offline camera returns empty timeline
            self.last_timeline_status = "camera_unreachable"
            try:
                import dvr  # type: ignore  # optional python-dvr hook when installed
            except Exception:
                return []
            return []
        finally:
            if writer is not None:
                try:
                    writer.close()
                    await writer.wait_closed()
                except Exception:  # noqa: BLE001
                    pass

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

    async def _login_control(
        self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter
    ) -> tuple[dict[str, Any], dict[str, Any], str, int]:
        writer.write(
            build_dvrip_frame(
                build_login_payload(self.config),
                msg_id=LOGIN_MESSAGE_ID,
                session_id=0,
                sequence=0,
            )
        )
        await writer.drain()
        frame = await asyncio.wait_for(read_dvrip_frame(reader), timeout=self.timeout)
        response = frame.get("json")
        if not isinstance(response, dict):
            response = {}
        ret = _as_int(response.get("Ret"))
        if ret is not None and ret != 100:
            raise AdapterUnavailableError(f"DVRIP login rejected (Ret={ret})")
        session_id = int(frame.get("session_id") or 0)
        return frame, response, self._session_hex(response, frame), session_id

    async def _download_playback(self, file_path: str) -> bytes:
        deadline = time.monotonic() + _PLAYBACK_MAX_SECONDS
        ctrl_writer = None
        data_writer = None
        data = bytearray()
        try:
            # 1. Open control socket and authenticate (MUST stay open during download!)
            remaining = max(0.1, deadline - time.monotonic())
            ctrl_reader, ctrl_writer = await asyncio.wait_for(
                asyncio.open_connection(self.config.host, self.config.dvrip_port),
                timeout=min(self.timeout, remaining),
            )
            _login_frame, _login_resp, session_hex, session_id = await self._login_control(
                ctrl_reader, ctrl_writer
            )

            # 2. Open data socket and send Claim using the active session_id
            remaining = max(0.1, deadline - time.monotonic())
            data_reader, data_writer = await asyncio.wait_for(
                asyncio.open_connection(self.config.host, self.config.dvrip_port),
                timeout=min(self.timeout, remaining),
            )
            data_writer.write(
                build_dvrip_frame(
                    build_playback_payload(self.config, file_path, "Claim", session_hex),
                    msg_id=PLAYBACK_CLAIM_ID,
                    session_id=session_id,
                    sequence=0,
                )
            )
            await data_writer.drain()

            # 3. Send DownloadStart on the control socket while data socket is claimed
            ctrl_writer.write(
                build_dvrip_frame(
                    build_playback_payload(self.config, file_path, "DownloadStart", session_hex),
                    msg_id=PLAYBACK_MESSAGE_ID,
                    session_id=session_id,
                    sequence=1,
                )
            )
            await ctrl_writer.drain()
            remaining = max(0.1, deadline - time.monotonic())
            start_frame = await asyncio.wait_for(
                read_dvrip_frame(ctrl_reader), timeout=min(self.timeout, remaining)
            )
            start_resp = start_frame.get("json")
            if not isinstance(start_resp, dict):
                start_resp = {}
            start_ret = _as_int(start_resp.get("Ret"))
            if start_ret is not None and start_ret != 100:
                raise AdapterUnavailableError(f"DVRIP playback rejected (Ret={start_ret})")

            # 4. Stream binary playback frames (msg_id=1426) from the data socket
            while len(data) < _PLAYBACK_MAX_BYTES and time.monotonic() < deadline:
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    break
                read_timeout = min(remaining, 1.5 if data else self.timeout)
                try:
                    frame = await asyncio.wait_for(
                        read_dvrip_frame(data_reader), timeout=max(0.05, read_timeout)
                    )
                except (asyncio.TimeoutError, asyncio.IncompleteReadError, ConnectionError, OSError):
                    break
                msg_id = _as_int(frame.get("msg_id"))
                parsed = frame.get("json")
                if msg_id == PLAYBACK_DATA_MESSAGE_ID:
                    payload = frame.get("payload") or b""
                    if isinstance(parsed, dict) and "Ret" in parsed:
                        ret = _as_int(parsed.get("Ret"))
                        if ret is not None and ret != 100:
                            raise AdapterUnavailableError(f"DVRIP playback rejected (Ret={ret})")
                        continue
                    if payload:
                        data.extend(payload[: _PLAYBACK_MAX_BYTES - len(data)])
                    continue
                if isinstance(parsed, dict):
                    ret = _as_int(parsed.get("Ret"))
                    if ret is not None and ret != 100:
                        raise AdapterUnavailableError(f"DVRIP playback rejected (Ret={ret})")
        except AdapterUnavailableError:
            raise
        except Exception as exc:  # noqa: BLE001
            raise AdapterUnavailableError("DVRIP playback unavailable") from exc
        finally:
            for writer in (data_writer, ctrl_writer):
                if writer is not None:
                    try:
                        writer.close()
                        await writer.wait_closed()
                    except Exception:  # noqa: BLE001
                        pass
        if not data:
            raise AdapterUnavailableError("DVRIP playback returned no video data")
        return bytes(data)

    async def _remux_to_mp4(self, raw: bytes) -> bytes:
        es, codec, _was_container = demux_xiongmai_media(raw)
        ffmpeg = shutil.which("ffmpeg")
        if not ffmpeg:
            return es
        cmd = [
            ffmpeg,
            "-y",
            "-f",
            codec,
            "-i",
            "pipe:0",
            "-c",
            "copy",
        ]
        if codec == "hevc":
            cmd.extend(["-tag:v", "hvc1"])
        cmd.extend([
            "-movflags",
            "frag_keyframe+empty_moov+faststart",
            "-f",
            "mp4",
            "pipe:1",
        ])
        proc = None
        try:
            proc = await asyncio.create_subprocess_exec(
                *cmd,
                stdin=asyncio.subprocess.PIPE,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
            )
            stdout, _stderr = await asyncio.wait_for(proc.communicate(es), timeout=15.0)
            if proc.returncode == 0 and stdout:
                return stdout
        except Exception:  # noqa: BLE001
            if proc is not None and proc.returncode is None:
                try:
                    proc.kill()
                except Exception:  # noqa: BLE001
                    pass
                try:
                    await proc.wait()
                except Exception:  # noqa: BLE001
                    pass
        return es

    async def stream_recording(self, clip_id: str) -> bytes:
        try:
            file_path = decode_clip_id(clip_id)
        except ValueError as exc:
            raise ClipNotFoundError("Clip not found") from exc
        raw = await self._download_playback(file_path)
        return await self._remux_to_mp4(raw)

    async def diagnose(self) -> dict[str, Any]:
        ports = await probe_camera_ports(self.config, timeout=1.5)
        host_reachable = any(ports.values())
        auth_status = "unreachable"
        auth_ret: int | None = None
        device_type = "unknown"
        if ports.get("dvrip"):
            try:
                frames = await self._exchange_frames(
                    [(LOGIN_MESSAGE_ID, build_login_payload(self.config))]
                )
                response = frames[0].get("json") if frames else {}
                if not isinstance(response, dict):
                    response = {}
                auth_ret = _as_int(response.get("Ret"))
                if auth_ret == 100:
                    auth_status = "ok"
                elif auth_ret == 205:
                    auth_status = "wrong_password"
                elif auth_ret == 203:
                    auth_status = "user_not_found"
                elif auth_ret is None:
                    auth_status = "error_unknown"
                else:
                    auth_status = f"error_{auth_ret}"
                device_type = str(
                    response.get("DeviceType")
                    or response.get("DeviceType ")
                    or response.get("Type")
                    or response.get("DeviceModel")
                    or response.get("Device")
                    or "Xiongmai DVRIP"
                )
            except Exception:  # noqa: BLE001
                auth_status = "unreachable"
        if not host_reachable:
            hint = "Camera host is unreachable on DVRIP, RTSP, ONVIF, and HTTP ports."
        elif not ports.get("dvrip"):
            hint = "DVRIP port is closed; check the camera LAN address and port 34567."
        elif auth_status == "ok":
            hint = "DVRIP login succeeded."
        elif auth_status == "wrong_password":
            hint = "Camera rejected the password (Ret=205); update CAMERA_PASSWORD."
        elif auth_status == "user_not_found":
            hint = "Camera user was not found (Ret=203); check CAMERA_USERNAME."
        elif auth_status == "unreachable":
            hint = "DVRIP port is open but the login handshake did not complete."
        else:
            hint = f"DVRIP login returned Ret={auth_ret}; check camera credentials and firmware."
        return {
            "adapter": self.adapter_name,
            "host_reachable": host_reachable,
            "ports": ports,
            "auth_status": auth_status,
            "auth_ret": auth_ret,
            "device_type": device_type,
            "hint": hint,
        }
