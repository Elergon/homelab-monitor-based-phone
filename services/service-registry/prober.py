"""Async Service Probe engine supporting http, tcp, and icmp probes."""

from __future__ import annotations

import asyncio
import re
import shutil
import subprocess
import time
from datetime import datetime, timezone
from typing import Any, Awaitable, Callable, Mapping
from urllib.parse import urlsplit

import httpx

from models import ProbeResult

_PING_TIME_RE = re.compile(r"time[=<]\s*([0-9.]+)\s*ms", re.IGNORECASE)


def utc_iso(epoch: float | None = None) -> str:
    moment = datetime.fromtimestamp(time.time() if epoch is None else epoch, tz=timezone.utc)
    return moment.strftime("%Y-%m-%dT%H:%M:%SZ")


def parse_tcp_target(target: str) -> tuple[str, int]:
    value = (target or "").strip()
    if "://" in value:
        parsed = urlsplit(value)
        host = parsed.hostname or ""
        port = parsed.port
    else:
        host, sep, port_text = value.rpartition(":")
        if not sep:
            raise ValueError("missing port")
        try:
            port = int(port_text)
        except ValueError as exc:
            raise ValueError("invalid port") from exc
    if not host or port is None or not (1 <= port <= 65535):
        raise ValueError("invalid tcp target")
    return host, int(port)


def build_ping_command(target: str, timeout: float) -> list[str]:
    if shutil.os.name == "nt":
        return ["ping", "-n", "1", "-w", str(max(1, int(timeout * 1000))), target]
    return ["ping", "-c", "1", "-W", str(max(1, int(round(timeout)))), target]


class ServiceProber:
    """Executes Service Probes with graceful offline classification."""

    def __init__(
        self,
        *,
        http_timeout: float = 3.0,
        tcp_timeout: float = 2.0,
        icmp_timeout: float = 2.0,
        http_client_factory: Callable[[], Any] | None = None,
        tcp_connector: Callable[[str, int, float], Awaitable[None]] | None = None,
        ping_runner: Callable[..., Any] | None = None,
        now_fn: Callable[[], float] | None = None,
    ) -> None:
        self.http_timeout = float(http_timeout)
        self.tcp_timeout = float(tcp_timeout)
        self.icmp_timeout = float(icmp_timeout)
        self._http_client_factory = http_client_factory
        self._tcp_connector = tcp_connector
        self._ping_runner = ping_runner
        self.now_fn = now_fn or time.time

    # -- individual probe protocols --------------------------------------
    def _default_http_client(self) -> httpx.AsyncClient:
        return httpx.AsyncClient(timeout=self.http_timeout, follow_redirects=True)

    async def _probe_http(self, target: str) -> tuple[bool, float | None, str]:
        started = time.perf_counter()
        factory = self._http_client_factory or self._default_http_client
        try:
            async with factory() as client:
                response = await client.get(target, timeout=self.http_timeout)
            latency_ms = round((time.perf_counter() - started) * 1000.0, 2)
            status = int(getattr(response, "status_code", 0))
            if 0 < status < 500:
                return True, latency_ms, f"http_{status}"
            return False, latency_ms, f"http_{status}" if status else "http_error"
        except httpx.TimeoutException:
            return False, None, "timeout"
        except httpx.ConnectError:
            return False, None, "connection_error"
        except httpx.HTTPError as exc:
            return False, None, f"http_error: {exc.__class__.__name__}"
        except Exception as exc:  # noqa: BLE001 - probe must never crash the registry
            return False, None, f"http_error: {exc.__class__.__name__}"

    @staticmethod
    async def _default_tcp_connect(host: str, port: int, timeout: float) -> None:
        reader, writer = await asyncio.wait_for(asyncio.open_connection(host, port), timeout=timeout)
        try:
            writer.close()
            wait_closed = getattr(writer, "wait_closed", None)
            if wait_closed is not None:
                try:
                    await wait_closed()
                except Exception:
                    pass
        finally:
            try:
                del reader
            except Exception:
                pass

    async def _probe_tcp(self, target: str) -> tuple[bool, float | None, str]:
        started = time.perf_counter()
        try:
            host, port = parse_tcp_target(target)
        except ValueError:
            return False, None, "invalid_target"
        connector = self._tcp_connector or self._default_tcp_connect
        try:
            await connector(host, port, self.tcp_timeout)
            latency_ms = round((time.perf_counter() - started) * 1000.0, 2)
            return True, latency_ms, "tcp_connected"
        except asyncio.TimeoutError:
            return False, None, "timeout"
        except (ConnectionRefusedError, OSError):
            return False, None, "connection_refused"
        except Exception as exc:  # noqa: BLE001
            return False, None, f"tcp_error: {exc.__class__.__name__}"

    def _run_ping(self, cmd: list[str], timeout: float) -> Any:
        if self._ping_runner is not None:
            try:
                return self._ping_runner(cmd, timeout=timeout)
            except TypeError:
                return self._ping_runner(cmd)
        if shutil.which(cmd[0]) is None:
            return None
        return subprocess.run(cmd, capture_output=True, text=True, timeout=timeout, check=False)

    async def _probe_icmp(self, target: str) -> tuple[bool, float | None, str]:
        target = (target or "").strip()
        if not target or any(ch.isspace() for ch in target):
            return False, None, "invalid_target"
        cmd = build_ping_command(target, self.icmp_timeout)
        started = time.perf_counter()
        try:
            result = await asyncio.to_thread(self._run_ping, cmd, self.icmp_timeout + 1.0)
        except subprocess.TimeoutExpired:
            return False, None, "timeout"
        except Exception as exc:  # noqa: BLE001
            return False, None, f"icmp_error: {exc.__class__.__name__}"
        elapsed_ms = round((time.perf_counter() - started) * 1000.0, 2)
        if result is None:
            return False, None, "ping_unavailable"
        stdout = getattr(result, "stdout", "") or ""
        if getattr(result, "returncode", 1) == 0:
            match = _PING_TIME_RE.search(stdout)
            latency_ms = round(float(match.group(1)), 2) if match else elapsed_ms
            return True, latency_ms, "icmp_ok"
        return False, None, "icmp_unreachable"

    # -- public API -------------------------------------------------------
    async def probe(self, service: Mapping[str, Any], now: float | None = None) -> ProbeResult:
        probe_type = str(service.get("probe_type", ""))
        target = str(service.get("probe_target", ""))
        host = str(service.get("host", "primary"))
        if probe_type == "http":
            online, latency_ms, note = await self._probe_http(target)
        elif probe_type == "tcp":
            online, latency_ms, note = await self._probe_tcp(target)
        elif probe_type == "icmp":
            online, latency_ms, note = await self._probe_icmp(target)
        else:
            online, latency_ms, note = False, None, "unsupported_probe_type"

        checked_at = utc_iso(self.now_fn() if now is None else now)
        if online:
            state = "online"
            expected = False
        elif host in {"intermittent", "worker"}:
            state = "offline_expected"
            expected = True
            note = f"offline_expected: {note}"
        else:
            state = "offline"
            expected = False
        return ProbeResult(
            online=bool(online),
            state=state,
            latency_ms=latency_ms,
            checked_at_utc=checked_at,
            status_note=note,
            intermittent_expected_offline=expected,
        )

    async def probe_many(
        self, services: list[Mapping[str, Any]], now: float | None = None
    ) -> dict[str, ProbeResult]:
        if not services:
            return {}
        moment = self.now_fn() if now is None else now
        results = await asyncio.gather(*(self.probe(service, now=moment) for service in services))
        return {str(service["id"]): result for service, result in zip(services, results)}
