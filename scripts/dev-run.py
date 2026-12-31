#!/usr/bin/env python3
"""Cross-platform local runner for all Pocket Homelab isolated services.

Starts sys-monitor, service-registry, clock-service, net-monitor, cctv-bridge,
backup-sync, and dashboard gateway as separate processes matching ADR-0004.
"""

from __future__ import annotations

import os
import signal
import subprocess
import sys
import time
import urllib.error
import urllib.request
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent


def load_dotenv(env_path: Path) -> dict[str, str]:
    env = os.environ.copy()
    if not env_path.exists():
        return env
    for raw_line in env_path.read_text(encoding="utf-8").splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, val = line.split("=", 1)
        key = key.strip()
        val = val.strip().strip('"').strip("'")
        env.setdefault(key, val)
    return env


def resolve_python() -> str:
    win_venv = REPO_ROOT / ".venv" / "Scripts" / "python.exe"
    posix_venv = REPO_ROOT / ".venv" / "bin" / "python"
    if win_venv.exists():
        return str(win_venv)
    if posix_venv.exists():
        return str(posix_venv)
    return sys.executable


def main() -> int:
    env = load_dotenv(REPO_ROOT / ".env")
    env.setdefault("DATA_DIR", str(REPO_ROOT / "data"))
    env.setdefault("LOGS_DIR", str(REPO_ROOT / "logs"))
    env.setdefault("CACHE_DIR", str(REPO_ROOT / "caches"))
    for key in ("DATA_DIR", "LOGS_DIR", "CACHE_DIR"):
        Path(env[key]).mkdir(parents=True, exist_ok=True)

    python_bin = resolve_python()
    services = [
        ("sys-monitor", "127.0.0.1", int(env.get("SYS_MONITOR_PORT", "8001"))),
        ("service-registry", "127.0.0.1", int(env.get("SERVICE_REGISTRY_PORT", "8002"))),
        ("clock-service", "127.0.0.1", int(env.get("CLOCK_SERVICE_PORT", "8003"))),
        ("net-monitor", "127.0.0.1", int(env.get("NET_MONITOR_PORT", "8004"))),
        ("cctv-bridge", "127.0.0.1", int(env.get("CCTV_BRIDGE_PORT", "8005"))),
        ("backup-sync", "127.0.0.1", int(env.get("BACKUP_SYNC_PORT", "8006"))),
        ("dashboard", env.get("DASHBOARD_HOST", "0.0.0.0"), int(env.get("DASHBOARD_PORT", "8000"))),
    ]

    procs: list[tuple[str, int, subprocess.Popen[bytes]]] = []

    def stop_all(*_args: object) -> None:
        print("\nStopping Pocket Homelab services...")
        for name, _port, proc in procs:
            if proc.poll() is None:
                proc.terminate()
        deadline = time.time() + 5.0
        for name, _port, proc in procs:
            remaining = max(0.1, deadline - time.time())
            try:
                proc.wait(timeout=remaining)
            except subprocess.TimeoutExpired:
                proc.kill()
        sys.exit(0)

    signal.signal(signal.SIGINT, stop_all)
    if hasattr(signal, "SIGTERM"):
        signal.signal(signal.SIGTERM, stop_all)

    for name, host, port in services:
        svc_dir = REPO_ROOT / "services" / name
        if not (svc_dir / "app.py").exists():
            print(f"[SKIP] {name}: missing {svc_dir / 'app.py'}")
            continue
        cmd = [python_bin, "-m", "uvicorn", "app:app", "--host", host, "--port", str(port), "--log-level", "warning"]
        proc = subprocess.Popen(cmd, cwd=str(svc_dir), env=env)
        procs.append((name, port, proc))
        print(f"[START] {name:18s} -> http://{host}:{port} (pid={proc.pid})")

    time.sleep(2.0)
    print("\nHealth check:")
    for name, port, _proc in procs:
        url = f"http://127.0.0.1:{port}/health"
        try:
            with urllib.request.urlopen(url, timeout=3) as resp:
                print(f"  [OK]   {name:18s} ({resp.status})")
        except (urllib.error.URLError, TimeoutError) as exc:
            print(f"  [WAIT] {name:18s} ({exc})")

    print("\nPress Ctrl+C to stop all services.")
    while True:
        time.sleep(2.0)
        for name, _port, proc in procs:
            if proc.poll() is not None:
                print(f"[EXIT] {name} exited with code {proc.returncode}")
                stop_all()


if __name__ == "__main__":
    raise SystemExit(main())
