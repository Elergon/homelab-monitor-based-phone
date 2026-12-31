# Bring Your Own IP Camera — Reusable Agent Setup Guide

This repository ships with a pluggable `CameraAdapter` interface in `services/cctv-bridge/` and a reference `XiongmaiDvripAdapter` (DVRIP TCP `34567` + RTSP `554` + ONVIF `8899`).

If your home IP camera uses a different brand or protocol (e.g., Tapo, Reolink, Hikvision, Dahua, Wyze RTSP, Amcrest, EZVIZ, Tuya local RTSP), hand the prompt below to your AI coding agent so it can discover your camera's local LAN protocol and add a drop-in adapter cleanly—**without committing your camera IP, password, or vendor APKs to Git**.

---

## Copy-Paste Prompt for Your AI Coding Agent

```text
You are helping me connect my local IP camera to `homelab-monitor-based-phone` (`services/cctv-bridge`).

HARD RULES:
1. NEVER hardcode or commit my camera IP, username, password, RTSP URL with credentials, or proprietary APKs into Git. Store all camera connection details strictly in `.env` (which is gitignored).
2. NEVER modify or repackage proprietary vendor mobile apps. Use local LAN protocols only (RTSP, ONVIF, DVRIP, HTTP CGI, or vendor local LAN APIs) so the stock mobile app keeps working untouched.
3. Keep continuous recording on the camera's own SD card—do NOT implement 24/7 video recording or CPU FFmpeg video transcoding on the Primary Host phone.
4. Keep resident memory low (~25–45 MB for go2rtc Sub-Stream) with fast auto-reconnect for weak Wi-Fi.

STEP 1 — DISCOVER LOCAL CAMERA PORTS & PROTOCOLS:
Ask me for my camera brand/model and local LAN IP (only to test locally, never to commit), then probe standard local LAN ports:
- TCP 554 / 8554 (RTSP)
- TCP 34567 (Xiongmai / iCSee DVRIP)
- TCP 8899 / 8000 / 2020 / 80 (ONVIF / HTTP CGI)
- TCP 9000 / 37777 (Reolink / Dahua binary protocols)

Identify:
- Low-bitrate Sub-Stream URL (kept warm 24/7 in go2rtc for <5s playback)
- High-resolution Main Stream URL (opened on demand only)
- Snapshot endpoint (HTTP JPEG or go2rtc `/api/frame.jpeg`)
- SD-card Recording Timeline query method (ONVIF Profile G, DVRIP OPFileQuery, Reolink CGI, Hikvision ISAPI, or `supported: false` fallback if the camera does not expose SD timeline over LAN)

STEP 2 — IMPLEMENT A PLUGGABLE `CameraAdapter`:
Read `services/cctv-bridge/adapters/base.py` and `services/cctv-bridge/adapters/xiongmai_dvrip.py`.
Create a new adapter file `services/cctv-bridge/adapters/<brand>.py` implementing `CameraAdapter`:
- `stream_urls() -> CameraStreamURLs` (sub-stream & main-stream go2rtc source URLs)
- `health() -> AdapterHealth`
- `snapshot() -> bytes | None`
- `list_recordings(date_str: str) -> list[RecordingSegment]`
- `stream_recording(clip_id: str) -> AsyncIterator[bytes]`

Register the new adapter in `services/cctv-bridge/adapters/__init__.py` so selecting `CAMERA_ADAPTER=<brand>` in `.env` activates it without modifying any other service or the Dashboard UI.

STEP 3 — VERIFY:
1. Update my local `.env` (never `.env.example` with real values) and verify `go2rtc` streams the Sub-Stream in <5 seconds with zero CPU transcoding.
2. Add unit tests under `services/cctv-bridge/tests/` using mocked socket/HTTP responses (zero real IPs or credentials).
3. Run `scripts/pre-commit-secret-check.sh` to verify zero credentials are staged before committing the new adapter.
```

---

## Common Local LAN URL Reference (Placeholders Only)

| Camera Family | Typical `go2rtc` Sub-Stream Source | Typical `go2rtc` Main Stream Source | Notes |
| :--- | :--- | :--- | :--- |
| **Xiongmai / iCSee (Built-In Default)** | `dvrip://admin:${PASS}@${HOST}:34567?channel=0&subtype=1` | `dvrip://admin:${PASS}@${HOST}:34567?channel=0&subtype=0` | Ports `34567`, `554`, `8899`, `80`. Supports SD timeline over TCP `34567`. |
| **Generic ONVIF / RTSP** | `rtsp://${USER}:${PASS}@${HOST}:554/stream2` | `rtsp://${USER}:${PASS}@${HOST}:554/stream1` | Enable local RTSP/Camera Account in vendor app settings first. |
| **TP-Link Tapo** | `rtsp://${USER}:${PASS}@${HOST}:554/stream2` | `rtsp://${USER}:${PASS}@${HOST}:554/stream1` | Create a Camera Account in Tapo app *Advanced Settings*. |
| **Reolink** | `rtsp://${USER}:${PASS}@${HOST}:554/h264Preview_01_sub` | `rtsp://${USER}:${PASS}@${HOST}:554/h264Preview_01_main` | Enable RTSP/ONVIF in Reolink client network port settings. |
| **Hikvision** | `rtsp://${USER}:${PASS}@${HOST}:554/Streaming/Channels/102` | `rtsp://${USER}:${PASS}@${HOST}:554/Streaming/Channels/101` | Supports ISAPI SD-card search on HTTP/HTTPS. |
| **Dahua / Amcrest** | `rtsp://${USER}:${PASS}@${HOST}:554/cam/realmonitor?channel=1&subtype=1` | `rtsp://${USER}:${PASS}@${HOST}:554/cam/realmonitor?channel=1&subtype=0` | Supports CGI mediaFileFind for SD recordings. |
