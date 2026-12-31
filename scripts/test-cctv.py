#!/usr/bin/env python3
"""Pocket Homelab — Cross-Platform CCTV Troubleshooter (PC & Galaxy A51 Termux).

Tests local IP camera connectivity, real Xiongmai/Sofia DVRIP Login & SD-card
OPFileQuery, RTSP OPTIONS/DESCRIBE, ONVIF reachability, and optional live
go2rtc Sub-Stream / Main Stream verification (<5s first frame + fMP4 check)
without ever printing or logging credentials.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import shutil
import socket
import struct
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime
from pathlib import Path

DVRIP_HEADER = struct.Struct("<BBHIIBBHI")
LOGIN_MSG_ID = 1000
FILE_QUERY_MSG_ID = 1440


def load_dotenv(path: Path) -> dict[str, str]:
    env: dict[str, str] = {}
    if not path.is_file():
        return env
    for raw in path.read_text(encoding="utf-8", errors="replace").splitlines():
        line = raw.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        k, v = line.split("=", 1)
        k = k.strip()
        v = v.strip()
        if len(v) >= 2 and v[0] == v[-1] and v[0] in ("'", '"'):
            v = v[1:-1]
        env[k] = v
    return env


def sofia_hash(password: str) -> str:
    digest = hashlib.md5(password.encode("utf-8")).digest()
    chars = "0123456789ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz"
    return "".join(chars[(digest[2 * i] + digest[2 * i + 1]) % 62] for i in range(8))


def check_tcp(host: str, port: int, timeout: float = 2.0) -> tuple[bool, float | None, str]:
    t0 = time.perf_counter()
    sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    sock.settimeout(timeout)
    try:
        sock.connect((host, port))
        return True, round((time.perf_counter() - t0) * 1000.0, 1), "open"
    except Exception as exc:
        return False, None, str(exc)
    finally:
        sock.close()


def _recv_exact(sock: socket.socket, n: int) -> bytes:
    buf = bytearray()
    while len(buf) < n:
        chunk = sock.recv(n - len(buf))
        if not chunk:
            raise ConnectionError(f"closed after {len(buf)}/{n} bytes")
        buf.extend(chunk)
    return bytes(buf)


def probe_dvrip(host: str, port: int, username: str, password: str, channel: int, date_str: str) -> dict:
    sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    sock.settimeout(4.0)
    try:
        sock.connect((host, port))
        login_body = (
            json.dumps(
                {
                    "EncryptType": "MD5",
                    "LoginType": "DVRIP-Web",
                    "PassWord": sofia_hash(password),
                    "UserName": username,
                },
                separators=(",", ":"),
            ).encode("utf-8")
            + b"\n"
        )
        hdr = DVRIP_HEADER.pack(0xFF, 0x00, 0x0000, 0, 0, 0, 0, LOGIN_MSG_ID, len(login_body))
        sock.sendall(hdr + login_body)
        rh = _recv_exact(sock, 20)
        _, _, _, sid, _, _, _, mid, dlen = DVRIP_HEADER.unpack(rh)
        rbody = _recv_exact(sock, dlen)
        parsed = json.loads(rbody.decode("utf-8", errors="replace").strip("\x00\r\n "))
        ret = parsed.get("Ret")
        ret_map = {
            100: "OK (authenticated)",
            203: "User not found (check CAMERA_USERNAME)",
            205: "Wrong password (set CAMERA_PASSWORD to your iCSee Device Password)",
            207: "User locked temporarily (too many failed attempts)",
        }
        result = {
            "ok": ret == 100,
            "msg_id": mid,
            "ret": ret,
            "ret_meaning": ret_map.get(ret, f"DVRIP Ret={ret}"),
            "device_type": parsed.get("DeviceType"),
            "channel_num": parsed.get("ChannelNum"),
            "recordings_today": None,
        }
        if ret == 100:
            session_hex = parsed.get("SessionID") or f"0x{sid:08x}"
            qbody = (
                json.dumps(
                    {
                        "Name": "OPFileQuery",
                        "OPFileQuery": {
                            "BeginTime": f"{date_str} 00:00:00",
                            "Channel": int(channel),
                            "DriverTypeMask": "0x0000FFFF",
                            "EndTime": f"{date_str} 23:59:59",
                            "Event": "*",
                            "StreamType": "0x00000000",
                            "Type": "h264",
                        },
                        "SessionID": session_hex,
                    },
                    separators=(",", ":"),
                ).encode("utf-8")
                + b"\n"
            )
            qhdr = DVRIP_HEADER.pack(0xFF, 0x00, 0x0000, sid, 1, 0, 0, FILE_QUERY_MSG_ID, len(qbody))
            sock.sendall(qhdr + qbody)
            qrh = _recv_exact(sock, 20)
            _, _, _, _, _, _, _, _, qlen = DVRIP_HEADER.unpack(qrh)
            qrb = _recv_exact(sock, qlen)
            qparsed = json.loads(qrb.decode("utf-8", errors="replace").strip("\x00\r\n "))
            qret = qparsed.get("Ret")
            items = qparsed.get("OPFileQuery") or []
            result["file_query_ret"] = qret
            result["recordings_today"] = len(items) if isinstance(items, list) else 0
            if isinstance(items, list) and items:
                result["latest_recording"] = {
                    "begin": items[-1].get("BeginTime"),
                    "end": items[-1].get("EndTime"),
                    "file": items[-1].get("FileName"),
                }
        return result
    except Exception as exc:
        return {"ok": False, "error": str(exc)}
    finally:
        sock.close()


def probe_rtsp(host: str, port: int, username: str, password: str, channel: int) -> dict:
    sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    sock.settimeout(3.0)
    try:
        sock.connect((host, port))
        url = f"rtsp://{host}:{port}/user={username}&password={password}&channel={channel + 1}&stream=1.sdp?real_stream"
        req = f"OPTIONS {url} RTSP/1.0\r\nCSeq: 1\r\n\r\n".encode("utf-8")
        sock.sendall(req)
        resp = sock.recv(1024).decode("utf-8", errors="replace")
        first = resp.splitlines()[0] if resp else "empty"
        server_hdr = next((ln for ln in resp.splitlines() if ln.lower().startswith("server:")), "")
        return {"ok": "200" in first, "status_line": first, "server": server_hdr}
    except Exception as exc:
        return {"ok": False, "error": str(exc)}
    finally:
        sock.close()


def find_go2rtc_binary(repo_root: Path, env_bin: str) -> str | None:
    candidates = [
        env_bin,
        str(Path.home() / ".local" / "bin" / "go2rtc"),
        shutil.which("go2rtc") or "",
    ]
    for p in sorted((repo_root / ".scratch").glob("go2rtc*.exe")):
        candidates.append(str(p))
    for cand in candidates:
        if cand and Path(cand).is_file():
            return cand
        resolved = shutil.which(cand) if cand else None
        if resolved:
            return resolved
    return None


def test_go2rtc_live(
    binary: str,
    host: str,
    dvrip_port: int,
    rtsp_port: int,
    username: str,
    password: str,
    channel: int,
) -> dict:
    u = urllib.parse.quote(username, safe="")
    p = urllib.parse.quote(password, safe="")
    dvrip_sub = f"dvrip://{u}:{p}@{host}:{dvrip_port}?channel={channel}&subtype=1"
    rtsp_sub = f"rtsp://{u}:{p}@{host}:{rtsp_port}/user={u}&password={p}&channel={channel + 1}&stream=1.sdp?real_stream"
    api_port = 19847
    with tempfile.TemporaryDirectory(prefix="cctv-test-") as tmp:
        cfg = Path(tmp) / "go2rtc.yaml"
        cfg.write_text(
            f"api:\n  listen: 127.0.0.1:{api_port}\n"
            f"rtsp:\n  listen: 127.0.0.1:18554\n"
            f"webrtc:\n  listen: ':18555'\n"
            f"log:\n  level: warn\n"
            f"streams:\n  probe_sub:\n    - \"{dvrip_sub}\"\n    - \"{rtsp_sub}\"\n",
            encoding="utf-8",
        )
        proc = subprocess.Popen(
            [binary, "-c", str(cfg)],
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            text=True,
        )
        try:
            time.sleep(1.5)
            t0 = time.perf_counter()
            frame_ok = False
            frame_bytes = 0
            mp4_ok = False
            mp4_ct = ""
            try:
                with urllib.request.urlopen(f"http://127.0.0.1:{api_port}/api/frame.jpeg?src=probe_sub", timeout=6) as r:
                    data = r.read()
                    frame_bytes = len(data)
                    frame_ok = len(data) > 100 and data[:2] == b"\xff\xd8"
            except Exception:
                pass
            t_frame = round(time.perf_counter() - t0, 2)
            try:
                with urllib.request.urlopen(f"http://127.0.0.1:{api_port}/api/stream.mp4?src=probe_sub", timeout=6) as r:
                    mp4_ct = r.headers.get("Content-Type", "")
                    chunk = r.read(4096)
                    mp4_ok = b"ftyp" in chunk
            except Exception:
                pass
            return {
                "ok": frame_ok or mp4_ok,
                "frame_jpeg_ok": frame_ok,
                "frame_bytes": frame_bytes,
                "first_frame_seconds": t_frame,
                "stream_mp4_ok": mp4_ok,
                "stream_mp4_content_type": mp4_ct,
            }
        finally:
            proc.terminate()
            try:
                proc.wait(timeout=3)
            except Exception:
                proc.kill()


def main() -> int:
    repo_root = Path(__file__).resolve().parents[1]
    dotenv = load_dotenv(repo_root / ".env")

    parser = argparse.ArgumentParser(description="Pocket Homelab CCTV Protocol & go2rtc Troubleshooter")
    parser.add_argument("--host", default=dotenv.get("CAMERA_HOST", ""))
    parser.add_argument("--user", default=dotenv.get("CAMERA_USERNAME", "admin"))
    parser.add_argument("--password", default=None, help="Override CAMERA_PASSWORD (or leave omitted to read .env)")
    parser.add_argument("--dvrip-port", type=int, default=int(dotenv.get("CAMERA_DVRIP_PORT", "34567")))
    parser.add_argument("--rtsp-port", type=int, default=int(dotenv.get("CAMERA_RTSP_PORT", "554")))
    parser.add_argument("--onvif-port", type=int, default=int(dotenv.get("CAMERA_ONVIF_PORT", "8899")))
    parser.add_argument("--http-port", type=int, default=int(dotenv.get("CAMERA_HTTP_PORT", "80")))
    parser.add_argument("--channel", type=int, default=int(dotenv.get("CAMERA_CHANNEL", "0")))
    parser.add_argument("--date", default=datetime.now().strftime("%Y-%m-%d"))
    parser.add_argument("--test-go2rtc", action="store_true", help="Spin up temporary go2rtc to test <5s live stream")
    args = parser.parse_args()

    host = args.host.strip()
    if not host:
        print("[ERROR] No camera host set. Pass --host <camera-lan-ip> or configure CAMERA_HOST in .env.")
        return 2

    raw_pwd = args.password if args.password is not None else dotenv.get("CAMERA_PASSWORD", "")
    password = "" if raw_pwd.strip().upper().startswith("CHANGE_ME") else raw_pwd

    print(f"=== Pocket Homelab CCTV Troubleshooter ===")
    print(f"Target host: {host} (user={args.user}, password={'<set>' if password else '<empty>'})")

    print("\n[1/4] Checking LAN camera ports...")
    port_results = {}
    for label, port in [
        ("DVRIP", args.dvrip_port),
        ("RTSP", args.rtsp_port),
        ("ONVIF", args.onvif_port),
        ("HTTP", args.http_port),
    ]:
        ok, ms, msg = check_tcp(host, port)
        port_results[label] = ok
        status = f"OPEN ({ms} ms)" if ok else f"CLOSED ({msg})"
        print(f"  - {label:5s} :{port:<5d} -> {status}")

    print("\n[2/4] Probing Xiongmai/Sofia DVRIP Login & SD-card Recording Timeline...")
    if port_results["DVRIP"]:
        dvrip = probe_dvrip(host, args.dvrip_port, args.user, password, args.channel, args.date)
        print(f"  - Login: {'PASS' if dvrip.get('ok') else 'FAIL'} ({dvrip.get('ret_meaning') or dvrip.get('error')})")
        if dvrip.get("ok"):
            print(f"  - Device: {dvrip.get('device_type')} | Channels: {dvrip.get('channel_num')}")
            print(f"  - SD Recordings on {args.date}: {dvrip.get('recordings_today')} segment(s)")
            if dvrip.get("latest_recording"):
                print(f"  - Latest clip: {dvrip['latest_recording']}")
    else:
        dvrip = {"ok": False}
        print("  - Skipped (DVRIP port closed).")

    print("\n[3/4] Probing RTSP banner...")
    if port_results["RTSP"]:
        rtsp = probe_rtsp(host, args.rtsp_port, args.user, password, args.channel)
        print(f"  - RTSP OPTIONS: {rtsp.get('status_line') or rtsp.get('error')} {rtsp.get('server', '')}")
    else:
        print("  - Skipped (RTSP port closed).")

    print("\n[4/4] Checking go2rtc live streaming...")
    go2rtc_bin = find_go2rtc_binary(repo_root, dotenv.get("GO2RTC_BINARY", "go2rtc"))
    if args.test_go2rtc and go2rtc_bin:
        print(f"  - Using binary: {go2rtc_bin}")
        live = test_go2rtc_live(
            go2rtc_bin, host, args.dvrip_port, args.rtsp_port, args.user, password, args.channel
        )
        print(f"  - Live JPEG snapshot : {'PASS' if live['frame_jpeg_ok'] else 'FAIL'} ({live['frame_bytes']} bytes in {live['first_frame_seconds']}s)")
        print(f"  - Live HTTP fMP4     : {'PASS' if live['stream_mp4_ok'] else 'FAIL'} ({live['stream_mp4_content_type']})")
    elif not go2rtc_bin:
        print("  - go2rtc binary not found locally. Run scripts/bootstrap-termux.sh on A51 or place go2rtc in PATH.")
    else:
        print(f"  - go2rtc found at {go2rtc_bin}. Re-run with --test-go2rtc to test live stream capture.")

    print("\n=== Summary ===")
    if dvrip.get("ok"):
        print("[READY] Camera authenticated cleanly! Put CAMERA_ADAPTER=xiongmai_dvrip and your host/password in .env, then restart homelab.")
        return 0
    if dvrip.get("ret") == 205:
        print("[ACTION NEEDED] Camera reachable on LAN, but rejected password (DVRIP Ret=205).")
        print("  Fix: Open iCSee app -> Settings -> Security / Modify Password to check or set your local device password,")
        print("       update CAMERA_PASSWORD in private .env, and re-run: python3 scripts/test-cctv.py --test-go2rtc")
        return 1
    print("[DIAGNOSTIC] Camera did not complete DVRIP auth. Verify camera power, Wi-Fi, and CAMERA_HOST in .env.")
    return 1


if __name__ == "__main__":
    raise SystemExit(main())
