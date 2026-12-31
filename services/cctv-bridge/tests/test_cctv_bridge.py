"""Thorough tests for the isolated cctv-bridge Service."""

from __future__ import annotations

import asyncio
import json
import os
import sqlite3
import sys
import tempfile
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace

import httpx
import pytest
import yaml
from fastapi.testclient import TestClient

_BOOT_DIR = tempfile.mkdtemp(prefix="cctv-bridge-test-")
os.environ.setdefault("DATA_DIR", str(Path(_BOOT_DIR) / "data"))
os.environ.setdefault("CACHE_DIR", str(Path(_BOOT_DIR) / "caches"))
os.environ.setdefault("API_BEARER_TOKEN", "test-secret-token-12345")

SERVICE_DIR = Path(__file__).resolve().parents[1]
if str(SERVICE_DIR) not in sys.path:
    sys.path.insert(0, str(SERVICE_DIR))
for _name in list(sys.modules):
    if _name == "app" or _name.startswith("adapters") or _name in {
        "cache_quota",
        "go2rtc_manager",
        "store",
    }:
        sys.modules.pop(_name, None)

import app as app_module  # noqa: E402
from adapters import (  # noqa: E402
    AdapterUnavailableError,
    CameraConfig,
    ClipNotFoundError,
    MINIMAL_JPEG_BYTES,
    MockAdapter,
    RtspGenericAdapter,
    XiongmaiDvripAdapter,
    create_camera_adapter,
)
from adapters.xiongmai_dvrip import (  # noqa: E402
    FILE_QUERY_MESSAGE_ID,
    HEADER_STRUCT,
    LOGIN_MESSAGE_ID,
    PLAYBACK_CLAIM_ID,
    PLAYBACK_MESSAGE_ID,
    build_dvrip_frame,
    build_file_query_payload,
    build_login_payload,
    decode_clip_id,
    encode_clip_id,
    parse_dvrip_frame,
    parse_file_query_response,
    read_dvrip_frame,
    sofia_hash,
)
from cache_quota import CctvCacheManager  # noqa: E402
from go2rtc_manager import (  # noqa: E402
    BACKOFF_STEPS_SECONDS,
    CameraReconnectState,
    Go2rtcManager,
)
from store import CctvStore  # noqa: E402

TOKEN = "test-secret-token-12345"
AUTH = {"Authorization": f"Bearer {TOKEN}"}
BACKOFF = "1s -> 2s -> 5s cap"


def epoch(y: int, m: int, d: int, hh: int = 0, mm: int = 0, ss: int = 0) -> float:
    return datetime(y, m, d, hh, mm, ss, tzinfo=timezone.utc).timestamp()


def make_camera_config(tmp_path: Path, **overrides) -> CameraConfig:
    values = dict(
        id="front-door",
        name="Front Door",
        adapter="mock",
        host="192.0.2.100",
        username="admin",
        password="test-cam-pass",
        dvrip_port=34567,
        rtsp_port=554,
        onvif_port=8899,
        http_port=80,
        channel=0,
        go2rtc_base_url="http://127.0.0.1:1984",
        cache_dir=tmp_path / "caches",
    )
    values.update(overrides)
    return CameraConfig(**values)


def make_settings(tmp_path: Path, *, camera: CameraConfig | None = None, **overrides) -> app_module.Settings:
    values = dict(
        data_dir=tmp_path / "data",
        cache_dir=tmp_path / "caches",
        api_bearer_token=TOKEN,
        allow_insecure_dev_token=False,
        cameras=[camera or make_camera_config(tmp_path)],
        go2rtc_binary="go2rtc",
        go2rtc_base_url="http://127.0.0.1:1984",
        cache_quota_mb=1024.0,
        alerts_enabled=False,
        n8n_alert_webhook_url="",
        alert_debounce_seconds=30,
    )
    values.update(overrides)
    return app_module.Settings(**values)


def make_client(tmp_path, *, settings=None, **kwargs):
    cfg = settings or make_settings(tmp_path)
    app = app_module.create_app(cfg, **kwargs)
    return TestClient(app), app


# ---------------------------------------------------------------------------
# Adapter factory and pluggable adapters
# ---------------------------------------------------------------------------

def test_adapter_factory_xiongmai_rtsp_mock(tmp_path):
    base = dict(host="192.0.2.100", username="admin", password="test-cam-pass", cache_dir=tmp_path / "caches")

    xiongmai_cfg = make_camera_config(tmp_path, adapter="xiongmai_dvrip", **{k: v for k, v in base.items() if k != "cache_dir"})
    xiongmai = create_camera_adapter(xiongmai_cfg)
    assert isinstance(xiongmai, XiongmaiDvripAdapter)
    assert xiongmai.adapter_name == "xiongmai_dvrip"
    urls = xiongmai.stream_urls()
    assert urls.sub_webrtc_url == "/go2rtc/api/webrtc?src=front-door_sub"
    assert urls.sub_mse_url == "/go2rtc/api/ws?src=front-door_sub"
    assert urls.sub_mjpeg_url == "/go2rtc/api/stream.mjpeg?src=front-door_sub"
    assert urls.sub_mp4_url == "/go2rtc/api/stream.mp4?src=front-door_sub"
    assert urls.main_webrtc_url == "/go2rtc/api/webrtc?src=front-door_main"
    assert urls.main_mse_url == "/go2rtc/api/ws?src=front-door_main"
    assert urls.main_mp4_url == "/go2rtc/api/stream.mp4?src=front-door_main"
    assert urls.snapshot_url == "/api/cameras/front-door/snapshot"
    public_dump = json.dumps(urls.model_dump()) + json.dumps(xiongmai.public_info())
    assert "test-cam-pass" not in public_dump
    sources = xiongmai.go2rtc_source_urls()
    assert sources["sub"] == (
        "dvrip://admin:test-cam-pass@192.0.2.100:34567?channel=0&subtype=1"
    )
    assert sources["main"] == (
        "dvrip://admin:test-cam-pass@192.0.2.100:34567?channel=0&subtype=0"
    )
    extra = xiongmai.go2rtc_extra_sources()
    assert extra["sub"] == [
        "rtsp://admin:test-cam-pass@192.0.2.100:554/user=admin&password=test-cam-pass&channel=1&stream=1.sdp?real_stream"
    ]
    assert extra["main"] == [
        "rtsp://admin:test-cam-pass@192.0.2.100:554/user=admin&password=test-cam-pass&channel=1&stream=0.sdp?real_stream"
    ]

    rtsp_cfg = make_camera_config(
        tmp_path,
        adapter="rtsp_generic",
        host="192.0.2.101",
        rtsp_port=8554,
        password="test-cam-pass",
    )
    rtsp = create_camera_adapter(rtsp_cfg)
    assert isinstance(rtsp, RtspGenericAdapter)
    assert rtsp.adapter_name == "rtsp_generic"
    assert "test-cam-pass" not in json.dumps(rtsp.stream_urls().model_dump())
    rtsp_sources = rtsp.go2rtc_source_urls()
    assert rtsp_sources["sub"] == "rtsp://admin:test-cam-pass@192.0.2.101:8554/stream2"
    assert rtsp_sources["main"] == "rtsp://admin:test-cam-pass@192.0.2.101:8554/stream1"
    assert asyncio.run(rtsp.list_recordings("2026-01-15")) == []
    assert rtsp.last_timeline_status == "recordings_not_supported"
    with pytest.raises(ClipNotFoundError):
        asyncio.run(rtsp.stream_recording("anything"))

    mock_cfg = make_camera_config(tmp_path, adapter="mock")
    mock_adapter = create_camera_adapter(mock_cfg)
    assert isinstance(mock_adapter, MockAdapter)
    assert mock_adapter.adapter_name == "mock"
    assert mock_adapter.initially_online is True
    snapshot = asyncio.run(mock_adapter.snapshot())
    assert snapshot[:2] == b"\xff\xd8" and snapshot[-2:] == b"\xff\xd9"
    segments = asyncio.run(mock_adapter.list_recordings("2026-01-15"))
    assert len(segments) == 3
    first = segments[0]
    assert first.clip_id == "mock-20260115-001"
    assert first.start_utc == "2026-01-15T08:00:00Z"
    assert first.end_utc == "2026-01-15T08:01:30Z"
    assert first.duration_seconds == 90.0
    assert first.event_type == "motion"
    assert first.size_bytes == len(asyncio.run(mock_adapter.stream_recording(first.clip_id)))
    clip = asyncio.run(mock_adapter.stream_recording(first.clip_id))
    assert clip.startswith(b"FAKE-MP4-FIXTURE:mock-20260115-001:")
    with pytest.raises(ClipNotFoundError):
        asyncio.run(mock_adapter.stream_recording("not-a-mock-clip"))


# ---------------------------------------------------------------------------
# Health, OpenAPI, security headers, zero password leakage
# ---------------------------------------------------------------------------

def test_health_openapi_operation_ids_and_security_headers(tmp_path):
    client, _app = make_client(tmp_path)
    health = client.get("/health")
    assert health.status_code == 200
    body = health.json()
    assert body["service"] == "cctv-bridge"
    assert body["status"] == "ok"
    assert body["version"] == "1.0.0"
    assert body["timestamp_utc"].endswith("Z")
    assert health.headers["x-content-type-options"] == "nosniff"
    assert health.headers["cache-control"] == "no-store"

    cameras = client.get("/api/cameras")
    assert cameras.status_code == 200
    assert cameras.headers["x-content-type-options"] == "nosniff"
    assert cameras.headers["cache-control"] == "no-store"

    openapi = client.get("/openapi.json").json()
    assert openapi["openapi"] == "3.1.0"
    expected = [
        ("/health", "get", "cctv_bridge_health"),
        ("/api/cameras", "get", "list_cameras"),
        ("/api/cameras/{camera_id}/status", "get", "get_camera_status"),
        ("/api/cameras/{camera_id}/snapshot", "get", "get_camera_snapshot"),
        ("/api/cameras/{camera_id}/reconnect", "post", "reconnect_camera"),
        ("/api/cameras/{camera_id}/recordings", "get", "list_camera_recordings"),
        (
            "/api/cameras/{camera_id}/recordings/stream",
            "get",
            "stream_camera_recording",
        ),
        ("/api/cameras/{camera_id}/alerts", "get", "list_camera_alerts"),
    ]
    for path, method, operation_id in expected:
        operation = openapi["paths"][path][method]
        assert operation["operationId"] == operation_id
        assert operation["summary"]
        assert operation["description"]
        assert operation["tags"]

    missing = client.get("/api/nope")
    assert missing.status_code == 404
    assert missing.json()["error"]["code"] == "not_found"


def test_zero_password_leakage_across_responses_openapi_and_yaml(tmp_path):
    settings = make_settings(
        tmp_path,
        camera=make_camera_config(
            tmp_path, adapter="xiongmai_dvrip", host="192.0.2.100", password="test-cam-pass"
        ),
    )

    async def failing_handler(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("offline", request=request)

    def factory(config):
        return XiongmaiDvripAdapter(
            config,
            client_factory=lambda: httpx.AsyncClient(transport=httpx.MockTransport(failing_handler)),
            timeout=0.5,
        )

    client, app = make_client(tmp_path, settings=settings, adapter_factory=factory, now_fn=lambda: epoch(2026, 1, 15, 12, 0))
    texts = [
        client.get("/health").text,
        client.get("/openapi.json").text,
        client.get("/api/cameras").text,
        client.get("/api/cameras/front-door/status").text,
        client.get("/api/cameras/front-door/alerts").text,
        client.get("/api/cameras/front-door/recordings?date=2026-01-15").text,
    ]
    snapshot = client.get("/api/cameras/front-door/snapshot")
    assert snapshot.status_code == 200
    assert snapshot.headers["content-type"] == "image/jpeg"
    texts.append(snapshot.text)
    texts.append(json.dumps(dict(snapshot.headers)))
    for text in texts:
        assert "test-cam-pass" not in text
        assert "CAMERA_PASSWORD" not in text

    # go2rtc.yaml keeps credentials only inside DATA_DIR and pre-warms Sub-Stream.
    yaml_path = settings.data_dir / "go2rtc.yaml"
    assert yaml_path.exists()
    config = yaml.safe_load(yaml_path.read_text(encoding="utf-8"))
    assert config["api"]["listen"] == "127.0.0.1:1984"
    assert config["webrtc"]["listen"] == ":8555"
    assert config["rtsp"]["listen"] == "127.0.0.1:8554"
    assert config["streams"]["front-door_sub"] == [
        "dvrip://admin:test-cam-pass@192.0.2.100:34567?channel=0&subtype=1",
        "rtsp://admin:test-cam-pass@192.0.2.100:554/user=admin&password=test-cam-pass&channel=1&stream=1.sdp?real_stream",
    ]
    assert config["streams"]["front-door_main"] == [
        "dvrip://admin:test-cam-pass@192.0.2.100:34567?channel=0&subtype=0",
        "rtsp://admin:test-cam-pass@192.0.2.100:554/user=admin&password=test-cam-pass&channel=1&stream=0.sdp?real_stream",
    ]
    # No transcoding entries are configured.
    assert all("ffmpeg" not in str(v).lower() for v in config["streams"].values())
    assert not list(yaml_path.parent.glob("go2rtc.yaml.tmp.*"))


# ---------------------------------------------------------------------------
# DVRIP binary framing, login/file query, mocked SD timeline
# ---------------------------------------------------------------------------

def test_dvrip_frame_builder_parser_and_payloads(tmp_path):
    assert HEADER_STRUCT.size == 20
    frame = build_dvrip_frame(
        {"Id": LOGIN_MESSAGE_ID, "Name": "Login", "Params": {"User": "admin"}},
        session_id=77,
        sequence=3,
    )
    assert frame[:2] == b"\xff\x00"
    assert len(frame) == 20 + len(frame[20:])
    parsed = parse_dvrip_frame(frame)
    assert parsed["session_id"] == 77
    assert parsed["sequence"] == 3
    assert parsed["msg_id"] == LOGIN_MESSAGE_ID
    assert parsed["offset"] == LOGIN_MESSAGE_ID
    assert parsed["json"]["Id"] == 1000
    assert parsed["json"]["Params"]["User"] == "admin"
    assert parsed["payload"].startswith(b"{")
    assert HEADER_STRUCT.unpack_from(frame, 0)[6] == LOGIN_MESSAGE_ID
    login_frame = build_dvrip_frame(build_login_payload(make_camera_config(tmp_path, adapter="xiongmai_dvrip")), msg_id=LOGIN_MESSAGE_ID)
    assert login_frame.endswith(b"\x00")

    with pytest.raises(ValueError):
        parse_dvrip_frame(b"\x00\x01" + frame[2:])
    with pytest.raises(ValueError):
        parse_dvrip_frame(frame[:10])
    with pytest.raises(ValueError):
        parse_dvrip_frame(frame[:-3])

    async def read_from_stream():
        reader = asyncio.StreamReader()
        reader.feed_data(frame)
        reader.feed_eof()
        return await read_dvrip_frame(reader)

    decoded = asyncio.run(read_from_stream())
    assert decoded["json"]["Id"] == 1000

    camera = make_camera_config(tmp_path, adapter="xiongmai_dvrip")
    login = build_login_payload(camera)
    assert login["EncryptType"] == "MD5"
    assert login["LoginType"] == "DVRIP-Web"
    assert login["UserName"] == "admin"
    assert login["PassWord"] == sofia_hash("test-cam-pass")
    assert len(login["PassWord"]) == 8
    assert sofia_hash("") == sofia_hash("")
    query = build_file_query_payload(camera, "2026-01-15")
    assert query["Name"] == "OPFileQuery"
    assert query["SessionID"] == "0x00000000"
    assert query["OPFileQuery"]["BeginTime"] == "2026-01-15 00:00:00"
    assert query["OPFileQuery"]["EndTime"] == "2026-01-15 23:59:59"
    assert query["OPFileQuery"]["Channel"] == 0
    assert query["OPFileQuery"]["Type"] == "h264"
    assert query["OPFileQuery"]["DriverTypeMask"] == "0x0000FFFF"
    assert query["OPFileQuery"]["Event"] == "*"

    response_payload = {
        "Ret": 100,
        "OPFileQuery": [
            {
                "BeginTime": "2026-01-15 10:00:00",
                "EndTime": "2026-01-15 10:01:30",
                "FileName": "/idea0/2026-01-15/10.00.00-10.01.30[0].dav",
                "FileLength": "0x0001A400",
                "Event": "Motion",
            },
            {
                "BeginTime": "2026-01-15 09:00:00",
                "EndTime": "2026-01-15 09:00:30",
                "FilePath": "2026-01-15/09.00.00-09.00.30[0].dav",
                "FileSize": 512,
            },
            {"BeginTime": "bad", "EndTime": "bad"},
        ],
    }
    segments = parse_file_query_response(response_payload, "2026-01-15")
    assert len(segments) == 2
    assert segments[0].start_utc == "2026-01-15T09:00:00Z"
    assert segments[0].duration_seconds == 30.0
    assert segments[0].event_type == "continuous"
    assert segments[1].event_type == "motion"
    assert segments[1].duration_seconds == 90.0
    assert segments[1].size_bytes == int("0001A400", 16) * 1024
    assert decode_clip_id(segments[1].clip_id) == "/idea0/2026-01-15/10.00.00-10.01.30[0].dav"
    assert decode_clip_id(segments[0].clip_id) == "2026-01-15/09.00.00-09.00.30[0].dav"
    # Params.OPFileQuery nested list also supported.
    nested = {"Ret": 100, "Params": {"OPFileQuery": response_payload["OPFileQuery"]}}
    assert len(parse_file_query_response(nested, "2026-01-15")) == 2
    with pytest.raises(ValueError):
        decode_clip_id("../../etc/passwd")
    with pytest.raises(ValueError):
        decode_clip_id(encode_clip_id("../secret"))
    with pytest.raises(ValueError):
        decode_clip_id(encode_clip_id("/etc/passwd"))
    with pytest.raises(ValueError):
        decode_clip_id(encode_clip_id("bad\x00path"))
    with pytest.raises(ValueError):
        decode_clip_id(encode_clip_id("bad\\path"))
    assert parse_file_query_response({}, "2026-01-15") == []


def test_xiongmai_mocked_sd_timeline_over_dvrip_socket(tmp_path):
    async def scenario():
        received: list[dict] = []

        async def handler(reader: asyncio.StreamReader, writer: asyncio.StreamWriter):
            try:
                login_frame = await read_dvrip_frame(reader)
                received.append(login_frame["json"])
                writer.write(
                    build_dvrip_frame(
                        {"Ret": 100, "SessionID": "0x00001092"},
                        msg_id=1001,
                        session_id=4242,
                        sequence=0,
                    )
                )
                await writer.drain()
                query_frame = await read_dvrip_frame(reader)
                received.append(query_frame["json"])
                response = {
                    "Ret": 100,
                    "OPFileQuery": [
                        {
                            "BeginTime": "2026-01-15 10:00:00",
                            "EndTime": "2026-01-15 10:01:30",
                            "FileName": "/idea0/2026-01-15/10.00.00-10.01.30[0].dav",
                            "FileLength": "0x00000002",
                            "Event": "motion",
                        }
                    ],
                }
                writer.write(
                    build_dvrip_frame(response, msg_id=1441, session_id=4242, sequence=1)
                )
                await writer.drain()
            finally:
                writer.close()
                try:
                    await writer.wait_closed()
                except Exception:
                    pass

        server = await asyncio.start_server(handler, "127.0.0.1", 0)
        port = server.sockets[0].getsockname()[1]
        try:
            config = make_camera_config(
                tmp_path,
                adapter="xiongmai_dvrip",
                host="127.0.0.1",
                dvrip_port=port,
                password="test-cam-pass",
            )
            adapter = XiongmaiDvripAdapter(config, timeout=2.0)
            segments = await adapter.list_recordings("2026-01-15")
            assert adapter.last_timeline_status == "ok"
        finally:
            server.close()
            await server.wait_closed()
        return received, segments

    received, segments = asyncio.run(scenario())
    assert received[0]["UserName"] == "admin"
    assert received[0]["PassWord"] == sofia_hash("test-cam-pass")
    assert received[0]["LoginType"] == "DVRIP-Web"
    assert received[0]["EncryptType"] == "MD5"
    assert received[1]["Name"] == "OPFileQuery"
    assert received[1]["SessionID"] == "0x00001092"
    assert received[1]["OPFileQuery"]["BeginTime"] == "2026-01-15 00:00:00"
    assert received[1]["OPFileQuery"]["Type"] == "h264"
    assert len(segments) == 1
    seg = segments[0]
    assert seg.clip_id == encode_clip_id("/idea0/2026-01-15/10.00.00-10.01.30[0].dav")
    assert seg.start_utc == "2026-01-15T10:00:00Z"
    assert seg.end_utc == "2026-01-15T10:01:30Z"
    assert seg.duration_seconds == 90.0
    assert seg.event_type == "motion"
    assert seg.size_bytes == 2 * 1024
    assert "test-cam-pass" not in json.dumps(seg.model_dump())


def test_xiongmai_offline_timeline_and_health_graceful(tmp_path):
    config = make_camera_config(
        tmp_path,
        adapter="xiongmai_dvrip",
        host="127.0.0.1",
        dvrip_port=1,
        password="test-cam-pass",
    )
    adapter = XiongmaiDvripAdapter(config, timeout=0.3)
    segments = asyncio.run(adapter.list_recordings("2026-01-15"))
    assert segments == []
    assert adapter.last_timeline_status == "camera_unreachable"
    health = asyncio.run(adapter.health())
    assert health.online is False
    assert health.state == "offline"
    with pytest.raises(AdapterUnavailableError):
        asyncio.run(adapter.snapshot())
    with pytest.raises(AdapterUnavailableError):
        asyncio.run(adapter.stream_recording(encode_clip_id("2026-01-15/clip.dav")))
    with pytest.raises(ClipNotFoundError):
        asyncio.run(adapter.stream_recording("../../bad"))


# ---------------------------------------------------------------------------
# Camera list / status / reconnect backoff
# ---------------------------------------------------------------------------

def test_camera_list_status_and_reconnect_backoff(tmp_path):
    now = [epoch(2026, 1, 15, 12, 0)]
    mock_adapter = MockAdapter(make_camera_config(tmp_path, adapter="mock"))
    settings = make_settings(tmp_path, camera=mock_adapter.config)
    client, app = make_client(
        tmp_path,
        settings=settings,
        adapters={"front-door": mock_adapter},
        now_fn=lambda: now[0],
    )

    cameras = client.get("/api/cameras").json()
    assert cameras["count"] == 1
    entry = cameras["cameras"][0]
    assert entry["id"] == "front-door"
    assert entry["name"] == "Front Door"
    assert entry["adapter"] == "mock"
    assert entry["state"] == "online"
    assert entry["last_seen_utc"] == "2026-01-15T12:00:00Z"
    assert entry["last_seen_ago_seconds"] == 0.0
    assert entry["reconnect_attempts"] == 0
    assert entry["active_profile"] == "sub"
    assert entry["phase2_alerts_enabled"] is False
    assert set(entry["streams"]) == {
        "sub_webrtc_url",
        "sub_mse_url",
        "sub_mjpeg_url",
        "sub_mp4_url",
        "main_webrtc_url",
        "main_mse_url",
        "main_mp4_url",
        "snapshot_url",
    }
    assert "test-cam-pass" not in json.dumps(cameras)

    status = client.get("/api/cameras/front-door/status").json()
    assert status["state"] == "online"
    assert status["sub_stream_warm"] is True
    assert status["backoff_steps_seconds"] == [1.0, 2.0, 5.0]
    assert status["signal_drop_count"] == 0
    assert status["last_good_snapshot_utc"] is None
    assert status["last_timeline_status"] is None
    assert status["go2rtc_running"] is False

    # Snapshot success records last-good timestamp and online state.
    snap = client.get("/api/cameras/front-door/snapshot")
    assert snap.status_code == 200
    assert snap.headers["x-camera-state"] == "online"
    assert snap.headers["x-last-seen-seconds"] == "0"
    status = client.get("/api/cameras/front-door/status").json()
    assert status["last_good_snapshot_utc"] == "2026-01-15T12:00:00Z"
    assert status["last_good_snapshot_ago_seconds"] == 0.0

    # Snapshot failure increments signal drop count once and starts backoff at 1s.
    mock_adapter.force_snapshot_failure = True
    now[0] += 30
    failed = client.get("/api/cameras/front-door/snapshot")
    assert failed.status_code == 200
    assert failed.headers["x-camera-state"] == "reconnecting"
    assert failed.headers["x-last-seen-seconds"] == "30"
    assert failed.headers["x-snapshot-source"] == "last_good"
    status = client.get("/api/cameras/front-door/status").json()
    assert status["state"] == "reconnecting"
    assert status["reconnect_attempts"] == 1
    assert status["backoff_seconds"] == 1.0
    assert status["signal_drop_count"] == 1
    assert status["sub_stream_warm"] is False
    assert status["last_seen_utc"] == "2026-01-15T12:00:00Z"
    assert status["last_seen_ago_seconds"] == 30.0

    # Reconnect endpoint requires Bearer auth and advances bounded backoff 1 -> 2 -> 5 -> 5.
    mock_adapter.force_health_offline = True
    assert client.post("/api/cameras/front-door/reconnect").status_code == 401
    assert client.post(
        "/api/cameras/front-door/reconnect", headers={"Authorization": "Bearer wrong"}
    ).status_code == 401

    expected_backoff = [2.0, 5.0, 5.0]
    expected_attempts = [2, 3, 4]
    # The snapshot failure above already consumed attempt 1 (backoff 1s).
    for backoff_value, attempts in zip(expected_backoff, expected_attempts):
        now[0] += 5
        resp = client.post("/api/cameras/front-door/reconnect", headers=AUTH)
        assert resp.status_code == 200
        body = resp.json()
        assert body["state"] == "reconnecting"
        assert body["reconnect_attempts"] == attempts
        assert body["backoff_seconds"] == backoff_value
        assert body["signal_drop_count"] == 1

    # Health recovery resets attempts and restores online/warm Sub-Stream state.
    mock_adapter.force_health_offline = False
    now[0] += 5
    recovered = client.post("/api/cameras/front-door/reconnect", headers=AUTH)
    assert recovered.status_code == 200
    rbody = recovered.json()
    assert rbody["state"] == "online"
    assert rbody["reconnect_attempts"] == 0
    assert rbody["backoff_seconds"] == 1.0
    assert rbody["sub_stream_warm"] is True
    assert rbody["last_seen_utc"] == datetime.fromtimestamp(now[0], tz=timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    assert rbody["signal_drop_count"] == 1

    # go2rtc.yaml refreshed atomically.
    assert (settings.data_dir / "go2rtc.yaml").exists()
    assert not list(settings.data_dir.glob("go2rtc.yaml.tmp.*"))

    # Telemetry/events persisted in SQLite WAL cctv.db.
    db_path = settings.data_dir / "cctv.db"
    conn = sqlite3.connect(str(db_path))
    try:
        assert conn.execute("PRAGMA journal_mode;").fetchone()[0].lower() == "wal"
        tables = {row[0] for row in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        assert {"camera_events", "reconnect_telemetry", "camera_alerts"} <= tables
        event_types = [row[0] for row in conn.execute("SELECT event_type FROM camera_events")]
        assert "signal_drop" in event_types
        assert "reconnect_attempt" in event_types
        assert "reconnect_success" in event_types
        telemetry_count = conn.execute("SELECT COUNT(*) FROM reconnect_telemetry").fetchone()[0]
        assert telemetry_count >= 4
    finally:
        conn.close()


def test_reconnect_state_machine_backoff_sequence_unit():
    state = CameraReconnectState(initially_online=True, now_fn=lambda: 1000.0)
    assert state.state == "online"
    assert state.sub_stream_warm is True
    assert state.record_failure(1010.0) == 1.0
    assert state.reconnect_attempts == 1
    assert state.signal_drop_count == 1
    assert state.record_failure(1015.0) == 2.0
    assert state.record_failure(1020.0) == 5.0
    assert state.record_failure(1025.0) == 5.0
    assert state.reconnect_attempts == 4
    assert state.next_backoff_seconds() == 5.0
    assert state.signal_drop_count == 1
    assert state.sub_stream_warm is False
    state.mark_online(1030.0)
    assert state.state == "online"
    assert state.reconnect_attempts == 0
    assert state.last_seen_utc_epoch == 1030.0
    assert BACKOFF_STEPS_SECONDS == (1.0, 2.0, 5.0)
    assert list(BACKOFF_STEPS_SECONDS) == [1.0, 2.0, 5.0]


# ---------------------------------------------------------------------------
# Snapshot live / last-good fallback / placeholder
# ---------------------------------------------------------------------------

def test_snapshot_last_good_fallback_and_placeholder_headers(tmp_path):
    now = [epoch(2026, 1, 15, 12, 0)]
    adapter = MockAdapter(make_camera_config(tmp_path, adapter="mock"))
    settings = make_settings(tmp_path, camera=adapter.config)
    client, _app = make_client(
        tmp_path, settings=settings, adapters={"front-door": adapter}, now_fn=lambda: now[0]
    )

    live = client.get("/api/cameras/front-door/snapshot")
    assert live.status_code == 200
    assert live.headers["content-type"] == "image/jpeg"
    assert live.content == MINIMAL_JPEG_BYTES
    assert live.headers["x-camera-state"] == "online"
    assert live.headers["x-last-seen-seconds"] == "0"
    assert live.headers["x-content-type-options"] == "nosniff"
    assert live.headers["cache-control"] == "no-store"
    last_good_file = settings.cache_dir / "cctv" / "last_good_front-door.jpg"
    assert last_good_file.exists()
    assert last_good_file.read_bytes() == MINIMAL_JPEG_BYTES

    adapter.force_snapshot_failure = True
    now[0] += 45
    cached = client.get("/api/cameras/front-door/snapshot")
    assert cached.status_code == 200
    assert cached.content == MINIMAL_JPEG_BYTES
    assert cached.headers["x-camera-state"] == "reconnecting"
    assert cached.headers["x-last-seen-seconds"] == "45"
    assert cached.headers["x-snapshot-source"] == "last_good"
    assert cached.headers["x-content-type-options"] == "nosniff"
    assert cached.headers["cache-control"] == "no-store"

    # Brand new app with failing adapter and no cached last-good -> synthetic placeholder.
    failing = MockAdapter(make_camera_config(tmp_path / "fresh", adapter="mock"))
    failing.initially_online = False
    failing.force_snapshot_failure = True
    fresh_settings = make_settings(tmp_path / "fresh", camera=failing.config)
    fresh_client, _app2 = make_client(
        tmp_path / "fresh",
        settings=fresh_settings,
        adapters={"front-door": failing},
        now_fn=lambda: now[0],
    )
    placeholder = fresh_client.get("/api/cameras/front-door/snapshot")
    assert placeholder.status_code == 200
    assert placeholder.headers["content-type"] == "image/jpeg"
    assert placeholder.headers["x-camera-state"] == "reconnecting"
    assert placeholder.headers["x-last-seen-seconds"] == "-1"
    assert placeholder.headers["x-snapshot-source"] == "placeholder"
    assert placeholder.content[:2] == b"\xff\xd8" and placeholder.content[-2:] == b"\xff\xd9"


# ---------------------------------------------------------------------------
# Recording Timeline, Range streaming, cache quota, traversal rejection
# ---------------------------------------------------------------------------

def test_recordings_endpoint_and_date_validation(tmp_path):
    client, _app = make_client(tmp_path)
    response = client.get("/api/cameras/front-door/recordings?date=2026-01-15")
    assert response.status_code == 200
    body = response.json()
    assert body["camera_id"] == "front-door"
    assert body["date"] == "2026-01-15"
    assert body["count"] == 3
    assert len(body["segments"]) == 3
    assert body["status_detail"] == "ok"
    seg = body["segments"][0]
    assert set(seg) == {
        "clip_id",
        "start_utc",
        "end_utc",
        "duration_seconds",
        "event_type",
        "size_bytes",
    }
    assert seg["clip_id"] == "mock-20260115-001"

    for bad_date in ("2026-13-40", "2026-02-30", "2026/01/15", "20260115", "not-a-date"):
        bad = client.get(f"/api/cameras/front-door/recordings?date={bad_date}")
        assert bad.status_code == 422
        assert bad.json()["error"]["code"] == "invalid_date"
    missing = client.get("/api/cameras/front-door/recordings")
    assert missing.status_code == 422
    assert missing.json()["error"]["code"] == "validation_error"
    assert client.get("/api/cameras/missing/recordings?date=2026-01-15").status_code == 404


def test_recording_stream_range_requests_and_cache(tmp_path):
    client, _app = make_client(tmp_path)
    timeline = client.get("/api/cameras/front-door/recordings?date=2026-01-15").json()
    clip_id = timeline["segments"][0]["clip_id"]
    expected = asyncio.run(
        MockAdapter(make_camera_config(tmp_path, adapter="mock")).stream_recording(clip_id)
    )
    total = len(expected)
    assert total > 64

    # Full clip, first request caches on demand under $CACHE_DIR/cctv/.
    full = client.get("/api/cameras/front-door/recordings/stream", params={"clip_id": clip_id})
    assert full.status_code == 200
    assert full.headers["content-type"] == "video/mp4"
    assert full.headers["accept-ranges"] == "bytes"
    assert full.headers["content-length"] == str(total)
    assert full.headers["x-clip-cache"] == "miss"
    assert full.headers["x-content-type-options"] == "nosniff"
    assert full.headers["cache-control"] == "no-store"
    assert full.content == expected

    cache_files = list((tmp_path / "caches" / "cctv").glob("clip_*"))
    assert len(cache_files) == 1
    assert cache_files[0].read_bytes() == expected

    # Second request hits cache.
    cached = client.get("/api/cameras/front-door/recordings/stream", params={"clip_id": clip_id})
    assert cached.status_code == 200
    assert cached.headers["x-clip-cache"] == "hit"
    assert cached.content == expected

    # Range: first 16 bytes.
    partial = client.get(
        "/api/cameras/front-door/recordings/stream",
        params={"clip_id": clip_id},
        headers={"Range": "bytes=0-15"},
    )
    assert partial.status_code == 206
    assert partial.headers["content-range"] == f"bytes 0-15/{total}"
    assert partial.headers["content-length"] == "16"
    assert partial.headers["accept-ranges"] == "bytes"
    assert partial.content == expected[:16]

    # Range: open-ended from byte 16.
    tail = client.get(
        "/api/cameras/front-door/recordings/stream",
        params={"clip_id": clip_id},
        headers={"Range": "bytes=16-"},
    )
    assert tail.status_code == 206
    assert tail.headers["content-range"] == f"bytes 16-{total - 1}/{total}"
    assert tail.content == expected[16:]

    # Range: suffix last 10 bytes.
    suffix = client.get(
        "/api/cameras/front-door/recordings/stream",
        params={"clip_id": clip_id},
        headers={"Range": "bytes=-10"},
    )
    assert suffix.status_code == 206
    assert suffix.headers["content-range"] == f"bytes {total - 10}-{total - 1}/{total}"
    assert suffix.content == expected[-10:]

    # Range: clamped end beyond total.
    clamped = client.get(
        "/api/cameras/front-door/recordings/stream",
        params={"clip_id": clip_id},
        headers={"Range": "bytes=0-999999"},
    )
    assert clamped.status_code == 206
    assert clamped.headers["content-range"] == f"bytes 0-{total - 1}/{total}"
    assert clamped.content == expected

    # Invalid / unsatisfiable ranges -> 416 with structured error and Content-Range.
    for bad_range in ("bytes=999999-", f"bytes={total}-{total + 5}", "bytes=abc-def", "items=0-1"):
        bad = client.get(
            "/api/cameras/front-door/recordings/stream",
            params={"clip_id": clip_id},
            headers={"Range": bad_range},
        )
        assert bad.status_code == 416
        assert bad.json()["error"]["code"] == "range_not_satisfiable"
        assert bad.headers["content-range"] == f"bytes */{total}"
        assert bad.headers["x-content-type-options"] == "nosniff"

    # Unknown safe clip id -> 404 clip_not_found.
    unknown = client.get(
        "/api/cameras/front-door/recordings/stream", params={"clip_id": "unknown-clip"}
    )
    assert unknown.status_code == 404
    assert unknown.json()["error"]["code"] == "clip_not_found"


def test_recording_stream_rejects_traversal_clip_ids(tmp_path):
    client, _app = make_client(tmp_path)
    outside = tmp_path / "secret.txt"
    outside.write_text("do-not-read", encoding="utf-8")

    for bad_clip in (
        "../../etc/passwd",
        "../secret.txt",
        "..",
        "a/b",
        "a\\b",
        "clip..id",
        ".hidden",
        "..%2Fsecret",
        "clip id with spaces",
        "clip;rm",
    ):
        response = client.get(
            "/api/cameras/front-door/recordings/stream", params={"clip_id": bad_clip}
        )
        assert response.status_code == 400
        assert response.json()["error"]["code"] == "invalid_clip_id"
    # Nothing escaped the cctv cache directory.
    cache_base = (tmp_path / "caches" / "cctv").resolve()
    entries = list(cache_base.rglob("*")) if cache_base.exists() else []
    assert all(str(p.resolve()).startswith(str(cache_base)) for p in entries)
    assert outside.read_text(encoding="utf-8") == "do-not-read"


def test_recording_stream_fifo_cache_quota_eviction(tmp_path):
    # Mock clip fixture is larger than 90 bytes; quota 150 bytes keeps only one clip.
    cache = CctvCacheManager(tmp_path / "caches", quota_bytes=150)
    settings = make_settings(
        tmp_path,
        camera=make_camera_config(tmp_path, adapter="mock"),
        cache_quota_mb=150 / (1024 * 1024),
    )
    client, _app = make_client(tmp_path, settings=settings, cache_manager=cache)

    clips = ["mock-20260115-001", "mock-20260115-002"]
    first = client.get("/api/cameras/front-door/recordings/stream", params={"clip_id": clips[0]})
    assert first.status_code == 200
    assert cache.total_bytes() <= 150
    names_after_first = [entry["name"] for entry in cache.list_entries()]
    assert len(names_after_first) == 1
    assert cache.read_bytes(names_after_first[0]) == first.content

    second = client.get("/api/cameras/front-door/recordings/stream", params={"clip_id": clips[1]})
    assert second.status_code == 200
    assert cache.total_bytes() <= 150
    names_after_second = [entry["name"] for entry in cache.list_entries()]
    assert len(names_after_second) == 1
    assert names_after_second[0] != names_after_first[0]
    assert cache.read_bytes(names_after_second[0]) == second.content
    # Oldest clip was evicted FIFO.
    assert cache.read_bytes(names_after_first[0]) is None


def test_cache_manager_canonical_guard_atomic_and_fifo(tmp_path):
    cache = CctvCacheManager(tmp_path / "caches", quota_bytes=18)
    assert cache.quota_bytes == 18

    for bad in ("../escape.bin", "/absolute.bin", "a/../../escape.bin", ""):
        with pytest.raises(ValueError):
            cache.safe_path(bad)
    with pytest.raises(ValueError):
        cache.write_atomic("../escape.bin", b"x")

    p1 = cache.write_atomic("old.bin", b"a" * 6)
    assert p1 is not None and p1.exists()
    os.utime(p1, (100.0, 100.0))
    p2 = cache.write_atomic("mid.bin", b"b" * 6)
    assert p2 is not None
    os.utime(p2, (200.0, 200.0))
    p3 = cache.write_atomic("new.bin", b"c" * 6)
    assert p3 is not None
    # Quota 18: writing third 6-byte file fits exactly (6+6+6) without eviction yet.
    assert cache.total_bytes() == 18
    assert p1.exists() and p2.exists() and p3.exists()

    p4 = cache.write_atomic("newest.bin", b"d" * 6)
    assert p4 is not None
    assert cache.total_bytes() <= 18
    # Oldest file (old.bin, mtime 100) evicted FIFO.
    assert not p1.exists()
    assert p2.exists() and p3.exists() and p4.exists()

    # Single payload larger than quota is not cached.
    too_big = cache.write_atomic("huge.bin", b"z" * 19)
    assert too_big is None
    assert not (cache.base_dir / "huge.bin").exists()
    assert not list(cache.base_dir.glob("*.tmp.*"))

    # Last-good snapshot helpers.
    lg = cache.write_last_good("front-door", b"jpeg-bytes")
    assert lg is not None
    assert cache.read_last_good("front-door") == b"jpeg-bytes"
    assert "front-door" in cache.last_good_timestamps()


# ---------------------------------------------------------------------------
# Phase 2 alerts stub
# ---------------------------------------------------------------------------

def test_phase2_alerts_disabled_stub_and_enabled_rows(tmp_path):
    client, app = make_client(tmp_path)
    alerts = client.get("/api/cameras/front-door/alerts")
    assert alerts.status_code == 200
    assert alerts.headers["cache-control"] == "no-store"
    body = alerts.json()
    assert body == {
        "enabled": False,
        "phase": 2,
        "alerts": [],
        "message": (
            "Phase 2 Camera Alerts (n8n + VLM Alert Verdict) are disabled until Phase 1 soak testing completes."
        ),
    }
    assert client.get("/api/cameras/nope/alerts").status_code == 404

    # When explicitly enabled, rows from the alert table schema are returned.
    enabled_settings = make_settings(tmp_path / "enabled", alerts_enabled=True)
    enabled_client, enabled_app = make_client(tmp_path / "enabled", settings=enabled_settings)
    enabled_app.state.store.insert_alert(
        camera_id="front-door",
        alert_type="motion",
        verdict="benign_presence",
        created_at_utc=epoch(2026, 1, 15, 12, 0),
        snapshot_path="/caches/cctv/alert.jpg",
        payload={"source": "test"},
    )
    enabled_alerts = enabled_client.get("/api/cameras/front-door/alerts").json()
    assert enabled_alerts["enabled"] is True
    assert enabled_alerts["phase"] == 2
    assert len(enabled_alerts["alerts"]) == 1
    item = enabled_alerts["alerts"][0]
    assert item["alert_type"] == "motion"
    assert item["verdict"] == "benign_presence"
    assert item["created_at_utc"] == "2026-01-15T12:00:00Z"


# ---------------------------------------------------------------------------
# Bearer auth 401 / 503 / dev override
# ---------------------------------------------------------------------------

def test_bearer_auth_401_503_and_dev_override(tmp_path):
    client, _app = make_client(tmp_path)
    missing = client.post("/api/cameras/front-door/reconnect")
    assert missing.status_code == 401
    assert missing.json()["error"]["code"] == "unauthorized"
    assert missing.headers["x-content-type-options"] == "nosniff"
    assert missing.headers["cache-control"] == "no-store"
    assert TOKEN not in missing.text

    for bad_token in ("", "CHANGE_ME_GENERATE_32_BYTE_RANDOM_TOKEN"):
        settings = make_settings(tmp_path, api_bearer_token=bad_token)
        c, _ = make_client(tmp_path, settings=settings)
        resp = c.post("/api/cameras/front-door/reconnect")
        assert resp.status_code == 503
        assert resp.json()["error"]["code"] == "auth_not_configured"

    insecure = make_settings(
        tmp_path,
        api_bearer_token="CHANGE_ME_GENERATE_32_BYTE_RANDOM_TOKEN",
        allow_insecure_dev_token=True,
    )
    c2, _ = make_client(tmp_path, settings=insecure)
    assert c2.post("/api/cameras/front-door/reconnect").status_code == 200


def test_go2rtc_manager_standalone(tmp_path):
    manager = Go2rtcManager(tmp_path / "data" / "go2rtc.yaml", base_url="http://127.0.0.1:1984")
    config = make_camera_config(tmp_path, adapter="rtsp_generic", host="192.0.2.105", password="test-cam-pass")
    adapter = create_camera_adapter(config)
    path = manager.write_config([config], {config.id: adapter})
    loaded = yaml.safe_load(path.read_text(encoding="utf-8"))
    assert loaded["api"]["listen"] == "127.0.0.1:1984"
    assert loaded["webrtc"]["listen"] == ":8555"
    assert loaded["rtsp"]["listen"] == "127.0.0.1:8554"
    assert loaded["streams"]["front-door_sub"] == ["rtsp://admin:test-cam-pass@192.0.2.105:554/stream2"]
    assert loaded["streams"]["front-door_main"] == ["rtsp://admin:test-cam-pass@192.0.2.105:554/stream1"]
    assert not list(path.parent.glob("*.tmp.*"))
    refreshed = manager.refresh([config], {config.id: adapter})
    assert refreshed == path


def test_diagnostics_endpoint_and_go2rtc_probe(tmp_path):
    class FakeGo2rtc:
        def __init__(self, config_path, **kwargs):
            self.config_path = Path(config_path)
            self.base_url = "http://127.0.0.1:1984"

        def write_config(self, cameras, adapters):
            self.config_path.parent.mkdir(parents=True, exist_ok=True)
            self.config_path.write_text("streams: {}\n", encoding="utf-8")
            return self.config_path

        def refresh(self, cameras, adapters):
            return self.write_config(cameras, adapters)

        async def probe_go2rtc(self, timeout=1.5):
            return {"running": True, "streams": ["front-door_sub", "front-door_main"], "error": None}

    settings = make_settings(
        tmp_path,
        camera=make_camera_config(tmp_path, adapter="mock", password="super-secret-cam-pass"),
    )
    client, _app = make_client(
        tmp_path,
        settings=settings,
        go2rtc_manager=FakeGo2rtc(settings.data_dir / "go2rtc.yaml"),
        now_fn=lambda: epoch(2026, 1, 15, 12, 0),
    )
    resp = client.get("/api/cameras/front-door/diagnostics")
    assert resp.status_code == 200
    body = resp.json()
    assert body["camera_id"] == "front-door"
    assert body["adapter"] == "mock"
    assert body["go2rtc_running"] is True
    assert body["go2rtc_streams"] == ["front-door_sub", "front-door_main"]
    assert set(body["ports"]) == {"dvrip", "rtsp", "onvif", "http"}
    assert body["auth_status"] == "ok"
    assert body["auth_ret"] == 100
    assert body["hint"]
    assert body["checked_at_utc"] == "2026-01-15T12:00:00Z"
    assert "super-secret-cam-pass" not in resp.text
    status = client.get("/api/cameras/front-door/status").json()
    assert status["go2rtc_running"] is True

    openapi = client.get("/openapi.json").json()
    op = openapi["paths"]["/api/cameras/{camera_id}/diagnostics"]["get"]
    assert op["operationId"] == "diagnose_camera"
    assert op["tags"] == ["cameras"]
    assert op["summary"] and op["description"]


def test_xiongmai_diagnose_auth_statuses(tmp_path):
    async def diagnose_with_ret(ret: int, device_type: str = "H264DVR 1.0") -> dict:
        async def handler(reader: asyncio.StreamReader, writer: asyncio.StreamWriter):
            try:
                frame = await read_dvrip_frame(reader)
                assert parse_dvrip_frame_header_msg_id(frame) == LOGIN_MESSAGE_ID
                writer.write(
                    build_dvrip_frame(
                        {"Ret": ret, "DeviceType": device_type},
                        msg_id=1001,
                        session_id=99,
                        sequence=0,
                    )
                )
                await writer.drain()
            finally:
                writer.close()
                try:
                    await writer.wait_closed()
                except Exception:
                    pass

        server = await asyncio.start_server(handler, "127.0.0.1", 0)
        port = server.sockets[0].getsockname()[1]
        try:
            config = make_camera_config(
                tmp_path,
                id="cam-diag",
                adapter="xiongmai_dvrip",
                host="127.0.0.1",
                dvrip_port=port,
                rtsp_port=1,
                onvif_port=1,
                http_port=1,
                password="diag-secret-pass",
            )
            adapter = XiongmaiDvripAdapter(config, timeout=1.0)
            result = await adapter.diagnose()
        finally:
            server.close()
            await server.wait_closed()
        return result

    ok = asyncio.run(diagnose_with_ret(100))
    assert ok["adapter"] == "xiongmai_dvrip"
    assert ok["auth_status"] == "ok"
    assert ok["auth_ret"] == 100
    assert ok["device_type"] == "H264DVR 1.0"
    assert ok["ports"]["dvrip"] is True
    assert ok["host_reachable"] is True
    assert "diag-secret-pass" not in json.dumps(ok)
    assert "diag-secret-pass" not in ok["hint"]

    wrong = asyncio.run(diagnose_with_ret(205))
    assert wrong["auth_status"] == "wrong_password"
    assert wrong["auth_ret"] == 205
    missing_user = asyncio.run(diagnose_with_ret(203))
    assert missing_user["auth_status"] == "user_not_found"
    other = asyncio.run(diagnose_with_ret(999))
    assert other["auth_status"] == "error_999"


def parse_dvrip_frame_header_msg_id(frame: dict) -> int:
    return int(frame.get("msg_id") or frame.get("offset") or 0)


def test_xiongmai_timeline_status_codes(tmp_path):
    async def scenario(ret_login: int, ret_query: int):
        async def handler(reader: asyncio.StreamReader, writer: asyncio.StreamWriter):
            try:
                await read_dvrip_frame(reader)
                writer.write(build_dvrip_frame({"Ret": ret_login}, msg_id=1001, session_id=7))
                await writer.drain()
                if ret_login == 100:
                    await read_dvrip_frame(reader)
                    writer.write(build_dvrip_frame({"Ret": ret_query}, msg_id=1441, session_id=7))
                    await writer.drain()
            finally:
                writer.close()
                try:
                    await writer.wait_closed()
                except Exception:
                    pass

        server = await asyncio.start_server(handler, "127.0.0.1", 0)
        port = server.sockets[0].getsockname()[1]
        try:
            config = make_camera_config(
                tmp_path,
                id="cam-status",
                adapter="xiongmai_dvrip",
                host="127.0.0.1",
                dvrip_port=port,
            )
            adapter = XiongmaiDvripAdapter(config, timeout=1.0)
            segments = await adapter.list_recordings("2026-01-15")
            return segments, adapter.last_timeline_status
        finally:
            server.close()
            await server.wait_closed()

    segments, status = asyncio.run(scenario(205, 100))
    assert segments == [] and status == "auth_failed_wrong_password"
    segments, status = asyncio.run(scenario(203, 100))
    assert segments == [] and status == "auth_failed_user_not_found"
    segments, status = asyncio.run(scenario(100, 511))
    assert segments == [] and status == "no_recordings"


def test_xiongmai_op_playback_download_protocol(tmp_path):
    raw_video = b"\x00\x00\x00\x01\x67\x42\x00\x1e" + b"video-bytes"

    async def scenario():
        received_claim: list[dict] = []

        async def handler(reader: asyncio.StreamReader, writer: asyncio.StreamWriter):
            try:
                frame = await read_dvrip_frame(reader)
                msg_id = int(frame.get("msg_id") or 0)
                if msg_id == LOGIN_MESSAGE_ID:
                    writer.write(
                        build_dvrip_frame(
                            {"Ret": 100, "SessionID": "0x00000042"},
                            msg_id=1001,
                            session_id=66,
                        )
                    )
                    await writer.drain()
                    start = await read_dvrip_frame(reader)
                    assert int(start["msg_id"]) == PLAYBACK_MESSAGE_ID
                    assert start["json"]["OPPlayBack"]["Action"] == "DownloadStart"
                    writer.write(build_dvrip_frame({"Ret": 100}, msg_id=1421, session_id=66))
                    await writer.drain()
                elif msg_id == PLAYBACK_CLAIM_ID:
                    received_claim.append(frame["json"])
                    writer.write(
                        build_dvrip_frame(
                            raw_video,
                            msg_id=1426,
                            session_id=66,
                            total=1,
                            current=1,
                        )
                    )
                    await writer.drain()
            finally:
                writer.close()
                try:
                    await writer.wait_closed()
                except Exception:
                    pass

        server = await asyncio.start_server(handler, "127.0.0.1", 0)
        port = server.sockets[0].getsockname()[1]
        try:
            config = make_camera_config(
                tmp_path,
                id="cam-play",
                adapter="xiongmai_dvrip",
                host="127.0.0.1",
                dvrip_port=port,
                password="play-secret-pass",
            )
            adapter = XiongmaiDvripAdapter(config, timeout=1.0)
            data = await adapter.stream_recording(
                encode_clip_id("/idea0/2026-01-15/10.00.00-10.01.30[0].dav")
            )
        finally:
            server.close()
            await server.wait_closed()
        return data, received_claim

    data, claims = asyncio.run(scenario())
    assert data
    assert claims
    assert claims[0]["OPPlayBack"]["Action"] == "Claim"
    assert "play-secret-pass" not in json.dumps(claims)


def test_xiongmai_0xff01_response_header_and_hevc_media_demux():
    from adapters.xiongmai_dvrip import demux_xiongmai_media, parse_dvrip_frame

    payload = b'{"Ret":100,"DeviceType ":"IPC"}\n\x00'
    hdr = HEADER_STRUCT.pack(b"\xff\x01", 0, 49, 0, 0, 0, 1001, len(payload))
    parsed = parse_dvrip_frame(hdr + payload)
    assert parsed["session_id"] == 49
    assert parsed["msg_id"] == 1001
    assert parsed["json"]["Ret"] == 100

    # Synthetic Xiongmai HEVC (0x53 -> low nibble 3) I-frame + P-frame + info packet
    nal_i = b"\x00\x00\x00\x01\x40\x01\x0c\x01"
    nal_p = b"\x00\x00\x00\x01\x02\x01\xaa\xbb"
    pkt_info = b"\x00\x00\x01\xf9\x0e\x00\x04\x00\x01\x02\x03\x04"
    pkt_i = b"\x00\x00\x01\xfc\x53\x0c\x20\x44\x00\x00\x00\x00" + len(nal_i).to_bytes(4, "little") + nal_i
    pkt_p = b"\x00\x00\x01\xfd" + len(nal_p).to_bytes(4, "little") + nal_p
    es, codec, was_container = demux_xiongmai_media(pkt_info + pkt_i + pkt_p)
    assert was_container is True
    assert codec == "hevc"
    assert es == nal_i + nal_p


def test_go2rtc_probe_go2rtc_mocked():
    def handler(request: httpx.Request) -> httpx.Response:
        assert request.url.path == "/api/streams"
        return httpx.Response(200, json={"front-door_sub": {}, "front-door_main": {}})

    manager = Go2rtcManager(
        "unused.yaml",
        base_url="http://127.0.0.1:1984",
        client_factory=lambda: httpx.AsyncClient(transport=httpx.MockTransport(handler)),
    )
    result = asyncio.run(manager.probe_go2rtc())
    assert result == {
        "running": True,
        "streams": ["front-door_sub", "front-door_main"],
        "error": None,
    }

    def failing(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("down", request=request)

    manager_down = Go2rtcManager(
        "unused.yaml",
        base_url="http://127.0.0.1:1984",
        client_factory=lambda: httpx.AsyncClient(transport=httpx.MockTransport(failing)),
    )
    down = asyncio.run(manager_down.probe_go2rtc())
    assert down["running"] is False
    assert down["streams"] == []
    assert down["error"] == "ConnectError"
