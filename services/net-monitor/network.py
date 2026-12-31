"""Non-netlink LAN discovery, LAN Sweep, Connectivity Blackbox, speedtest, Wi-Fi QR, and WoL."""

from __future__ import annotations

import asyncio
import inspect
import io
import ipaddress
import itertools
import json
import os
import re
import shutil
import socket
import subprocess
import time
from typing import Any, Callable

import httpx
import segno

_PING_TIME_RE = re.compile(r"time[=<]\s*([0-9.]+)\s*ms", re.IGNORECASE)
_IFCONFIG_INET_RE = re.compile(r"\binet\s+(?:addr:)?(\d{1,3}(?:\.\d{1,3}){3})")
_NMAP_HOST_RE = re.compile(r"^Host:\s+(\d{1,3}(?:\.\d{1,3}){3})\s+.*Status:\s+Up", re.IGNORECASE | re.MULTILINE)
_WIFI_SPECIAL_CHARS = set('\\;,:"')


def run_command(cmd: list[str], timeout: float = 5.0) -> subprocess.CompletedProcess[str]:
    return subprocess.run(cmd, capture_output=True, text=True, timeout=timeout, check=False)


def _is_usable_ipv4(value: Any) -> bool:
    if not isinstance(value, str) or not value.strip():
        return False
    try:
        addr = ipaddress.IPv4Address(value.strip())
    except ValueError:
        return False
    return not (addr.is_loopback or addr.is_unspecified or addr.is_multicast)


# ---------------------------------------------------------------------------
# Local LAN IP discovery (ADR-0004 compliant: UDP route, termux, ifconfig)
# ---------------------------------------------------------------------------

def udp_route_lan_ip(target: tuple[str, int] = ("8.8.8.8", 53)) -> str | None:
    """Discover the primary LAN IP via a UDP routing socket (no packet is sent)."""
    sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    try:
        sock.settimeout(0.5)
        sock.connect(target)
        candidate = sock.getsockname()[0]
        return candidate if _is_usable_ipv4(candidate) else None
    except OSError:
        return None
    finally:
        try:
            sock.close()
        except OSError:
            pass


def parse_termux_wifi_connectioninfo(raw: str | dict[str, Any]) -> str | None:
    try:
        data = json.loads(raw) if isinstance(raw, str) else raw
    except (ValueError, TypeError):
        return None
    if not isinstance(data, dict):
        return None
    for key in ("ip", "ip_address", "wifi_ip", "local_ip"):
        candidate = data.get(key)
        if _is_usable_ipv4(candidate):
            return str(candidate).strip()
    return None


def parse_ifconfig_lan_ip(text: str) -> str | None:
    if not text:
        return None
    for match in _IFCONFIG_INET_RE.finditer(text):
        candidate = match.group(1)
        if _is_usable_ipv4(candidate):
            return candidate
    return None


def get_lan_ip(
    *,
    udp_probe: Callable[[], str | None] | None = None,
    command_runner: Callable[..., Any] | None = None,
) -> str | None:
    """Resolve LAN IP via UDP route check, then termux-wifi-connectioninfo, then ifconfig."""
    probe = udp_probe or udp_route_lan_ip
    try:
        candidate = probe()
    except Exception:  # noqa: BLE001
        candidate = None
    if _is_usable_ipv4(candidate):
        return str(candidate).strip()

    def _run(cmd: list[str]) -> Any:
        runner = command_runner or run_command
        try:
            try:
                return runner(cmd, timeout=2.0)
            except TypeError:
                return runner(cmd)
        except Exception:  # noqa: BLE001
            return None

    def _available(binary: str) -> bool:
        return command_runner is not None or shutil.which(binary) is not None

    if _available("termux-wifi-connectioninfo"):
        result = _run(["termux-wifi-connectioninfo"])
        if result is not None and getattr(result, "returncode", 1) == 0:
            parsed = parse_termux_wifi_connectioninfo(getattr(result, "stdout", "") or "")
            if parsed:
                return parsed

    if _available("ifconfig"):
        result = _run(["ifconfig"])
        if result is not None and getattr(result, "returncode", 1) == 0:
            parsed = parse_ifconfig_lan_ip(getattr(result, "stdout", "") or "")
            if parsed:
                return parsed
    return None


def derive_subnet(lan_ip: str | None, configured_subnet: str | None = None) -> str | None:
    if configured_subnet and configured_subnet.strip():
        try:
            return str(ipaddress.ip_network(configured_subnet.strip(), strict=False))
        except ValueError:
            return None
    if not lan_ip:
        return None
    try:
        return str(ipaddress.ip_network(f"{lan_ip.strip()}/24", strict=False))
    except ValueError:
        return None


# ---------------------------------------------------------------------------
# Active LAN Sweep (nmap -sn or bounded async TCP/ping sweep)
# ---------------------------------------------------------------------------

def parse_nmap_greppable(stdout: str) -> list[str]:
    found: set[str] = set()
    for match in _NMAP_HOST_RE.finditer(stdout or ""):
        candidate = match.group(1)
        try:
            ipaddress.IPv4Address(candidate)
            found.add(candidate)
        except ValueError:
            continue
    return sorted(found, key=lambda value: int(ipaddress.ip_address(value)))


def _ping_command(target: str, timeout: float) -> list[str]:
    if os.name == "nt":
        return ["ping", "-n", "1", "-w", str(max(1, int(timeout * 1000))), target]
    return ["ping", "-c", "1", "-W", str(max(1, int(round(timeout)))), target]


async def _default_host_probe(target: str, timeout: float) -> bool:
    for port in (80, 443, 445, 22, 8000, 8080):
        try:
            reader, writer = await asyncio.wait_for(
                asyncio.open_connection(target, port), timeout=min(0.35, timeout)
            )
            writer.close()
            try:
                await writer.wait_closed()
            except Exception:  # noqa: BLE001
                pass
            del reader
            return True
        except Exception:  # noqa: BLE001
            continue
    if shutil.which("ping") is not None:
        try:
            proc = await asyncio.create_subprocess_exec(
                *_ping_command(target, timeout),
                stdout=asyncio.subprocess.DEVNULL,
                stderr=asyncio.subprocess.DEVNULL,
            )
            code = await asyncio.wait_for(proc.wait(), timeout=timeout + 0.5)
            return code == 0
        except Exception:  # noqa: BLE001
            return False
    return False


async def _await_maybe(value: Any) -> Any:
    if inspect.isawaitable(value):
        return await value
    return value


async def run_lan_sweep(
    subnet: str,
    *,
    nmap_runner: Callable[..., Any] | None = None,
    host_probe: Callable[[str], Any] | None = None,
    use_nmap: bool | None = None,
    max_concurrency: int = 64,
    timeout: float = 1.0,
    now_fn: Callable[[], float] | None = None,
) -> dict[str, Any]:
    """Run an active LAN Sweep over subnet using nmap when available or async probes."""
    try:
        network = ipaddress.ip_network(subnet, strict=False)
    except ValueError as exc:
        raise ValueError(f"Invalid subnet: {subnet}") from exc
    if network.version != 4:
        raise ValueError("Only IPv4 LAN Sweep subnets are supported")

    started = time.perf_counter()
    active_ips: list[str] = []
    method: str | None = None
    scanned_hosts = 0

    if nmap_runner is not None:
        want_nmap = True
    elif use_nmap is False:
        want_nmap = False
    elif use_nmap is True:
        want_nmap = True
    else:
        want_nmap = shutil.which("nmap") is not None

    if want_nmap:
        cmd = ["nmap", "-sn", "-oG", "-", str(network)]
        try:
            if nmap_runner is not None:
                result = await _await_maybe(nmap_runner(cmd))
            else:
                result = await asyncio.to_thread(run_command, cmd, max(5.0, float(timeout) + 4.0))
            if result is not None and getattr(result, "returncode", 1) == 0:
                active_ips = parse_nmap_greppable(getattr(result, "stdout", "") or "")
                method = "nmap"
                host_total = network.num_addresses - (2 if network.prefixlen <= 30 else 0)
                scanned_hosts = max(0, int(host_total))
        except Exception:  # noqa: BLE001 - fall back to async probe sweep
            method = None

    if method is None:
        method = "async_probe"
        probe = host_probe or _default_host_probe
        hosts = list(itertools.islice(network.hosts(), 1024))
        scanned_hosts = len(hosts)
        semaphore = asyncio.Semaphore(max(1, int(max_concurrency)))

        async def _check(target: str) -> str | None:
            async with semaphore:
                try:
                    try:
                        outcome = probe(target)
                    except TypeError:
                        outcome = probe(target, timeout)
                    outcome = await _await_maybe(outcome)
                    return target if outcome else None
                except Exception:  # noqa: BLE001
                    return None

        if hosts:
            checked = await asyncio.gather(*(_check(str(host)) for host in hosts))
            active_ips = sorted(
                [ip for ip in checked if ip], key=lambda value: int(ipaddress.ip_address(value))
            )
        else:
            active_ips = []

    duration_ms = round((time.perf_counter() - started) * 1000.0, 2)
    moment = float(now_fn() if now_fn is not None else time.time())
    return {
        "scanned_at_epoch": moment,
        "subnet": str(network),
        "method": method,
        "active_ips": active_ips,
        "device_count": len(active_ips),
        "scanned_hosts": scanned_hosts,
        "duration_ms": duration_ms,
    }


# ---------------------------------------------------------------------------
# Connectivity Blackbox (WAN latency/outage tracking)
# ---------------------------------------------------------------------------

def parse_ping_latency_ms(stdout: str) -> float | None:
    match = _PING_TIME_RE.search(stdout or "")
    if not match:
        return None
    try:
        return float(match.group(1))
    except ValueError:
        return None


async def default_wan_probe(target: str, timeout: float = 1.0) -> tuple[bool, float | None]:
    started = time.perf_counter()
    if shutil.which("ping") is not None:
        cmd = _ping_command(target, timeout)
        try:
            result = await asyncio.to_thread(
                subprocess.run,
                cmd,
                capture_output=True,
                text=True,
                timeout=timeout + 1.5,
                check=False,
            )
            if getattr(result, "returncode", 1) == 0:
                parsed = parse_ping_latency_ms(getattr(result, "stdout", "") or "")
                latency = parsed if parsed is not None else round((time.perf_counter() - started) * 1000.0, 2)
                return True, latency
            return False, None
        except Exception:  # noqa: BLE001
            return False, None
    # Ping binary unavailable: fall back to a lightweight TCP reachability probe.
    try:
        reader, writer = await asyncio.wait_for(
            asyncio.open_connection(target, 443), timeout=float(timeout)
        )
        latency = round((time.perf_counter() - started) * 1000.0, 2)
        writer.close()
        try:
            await writer.wait_closed()
        except Exception:  # noqa: BLE001
            pass
        del reader
        return True, latency
    except Exception:  # noqa: BLE001
        return False, None


class ConnectivityBlackbox:
    """Collects WAN reachability samples and maintains outage records."""

    def __init__(
        self,
        store,
        targets: list[str],
        *,
        probe_fn: Callable[..., Any] | None = None,
        timeout: float = 1.0,
        now_fn: Callable[[], float] | None = None,
    ) -> None:
        self.store = store
        self.targets = [str(target).strip() for target in targets if str(target).strip()]
        if not self.targets:
            self.targets = ["1.1.1.1", "8.8.8.8"]
        self.probe_fn = probe_fn or default_wan_probe
        self.timeout = float(timeout)
        self.now_fn = now_fn or time.time

    async def collect_once(self, now: float | None = None) -> dict[str, Any]:
        moment = float(self.now_fn() if now is None else now)

        async def _probe(target: str) -> dict[str, Any]:
            online = False
            latency: float | None = None
            try:
                try:
                    result = self.probe_fn(target, self.timeout)
                except TypeError:
                    result = self.probe_fn(target)
                result = await _await_maybe(result)
                if isinstance(result, dict):
                    online = bool(result.get("online", False))
                    raw_latency = result.get("latency_ms")
                else:
                    online = bool(result[0])
                    raw_latency = result[1] if len(result) > 1 else None
                latency = float(raw_latency) if raw_latency is not None else None
            except Exception:  # noqa: BLE001 - failed probe counts as offline sample
                online = False
                latency = None
            return {"target": target, "online": online, "latency_ms": latency}

        results = await asyncio.gather(*(_probe(target) for target in self.targets))
        self.store.record_wan_round(moment, results)
        return {"timestamp_utc": moment, "samples": results}


def summarize_samples(samples: list[dict[str, Any]]) -> dict[str, Any]:
    total = len(samples)
    successful = [sample for sample in samples if sample.get("online")]
    success_count = len(successful)
    failed_count = total - success_count
    latencies = [
        float(sample["latency_ms"])
        for sample in successful
        if sample.get("latency_ms") is not None
    ]
    average_latency = round(sum(latencies) / len(latencies), 2) if latencies else None
    uptime = round((success_count / total * 100.0), 2) if total else 0.0
    loss = round((failed_count / total * 100.0), 2) if total else 0.0
    return {
        "sample_count": total,
        "successful_samples": success_count,
        "failed_samples": failed_count,
        "average_latency_ms": average_latency,
        "uptime_percent": uptime,
        "packet_loss_percent": loss,
    }


def wan_status_from_latest(latest_samples: list[dict[str, Any]]) -> str:
    if not latest_samples:
        return "offline"
    online_count = sum(1 for sample in latest_samples if sample.get("online"))
    if online_count == len(latest_samples):
        return "online"
    if online_count == 0:
        return "offline"
    return "degraded"


# ---------------------------------------------------------------------------
# On-demand Speedtest (real HTTP download/latency measurement)
# ---------------------------------------------------------------------------

async def run_http_speedtest(
    url: str,
    *,
    client_factory: Callable[[], Any] | None = None,
    timeout: float = 20.0,
    max_bytes: int = 5_000_000,
) -> dict[str, Any]:
    factory = client_factory or (
        lambda: httpx.AsyncClient(timeout=timeout, follow_redirects=True)
    )
    started = time.perf_counter()
    first_byte: float | None = None
    total_bytes = 0
    async with factory() as client:
        async with client.stream("GET", url) as response:
            response.raise_for_status()
            async for chunk in response.aiter_bytes():
                if not chunk:
                    continue
                now = time.perf_counter()
                if first_byte is None:
                    first_byte = now
                total_bytes += len(chunk)
                if max_bytes and total_bytes >= max_bytes:
                    break
    finished = time.perf_counter()
    elapsed = max(1e-6, finished - started)
    ttfb = (first_byte if first_byte is not None else finished) - started
    download_mbps = (total_bytes * 8.0) / (elapsed * 1_000_000.0)
    return {
        "download_mbps": round(download_mbps, 2),
        "latency_ms": round(max(0.0, ttfb) * 1000.0, 2),
        "source": "http_download",
        "bytes_downloaded": total_bytes,
    }


# ---------------------------------------------------------------------------
# Home Wi-Fi QR (pure-Python segno SVG)
# ---------------------------------------------------------------------------

def is_placeholder_wifi_value(value: str | None) -> bool:
    if value is None:
        return True
    stripped = str(value).strip()
    if not stripped:
        return True
    return stripped.upper().startswith("CHANGE_ME")


def escape_wifi_qr(value: str) -> str:
    pieces: list[str] = []
    for char in str(value):
        if char in _WIFI_SPECIAL_CHARS:
            pieces.append("\\")
        pieces.append(char)
    return "".join(pieces)


def build_wifi_qr_payload(ssid: str, password: str, security: str = "WPA") -> str:
    sec = (security or "WPA").strip() or "WPA"
    return (
        f"WIFI:T:{escape_wifi_qr(sec)};"
        f"S:{escape_wifi_qr(ssid)};"
        f"P:{escape_wifi_qr(password)};;"
    )


def redact_wifi_uri(ssid: str, security: str = "WPA") -> str:
    sec = (security or "WPA").strip() or "WPA"
    return f"WIFI:T:{escape_wifi_qr(sec)};S:{escape_wifi_qr(ssid)};P:********;;"


def generate_wifi_qr_svg(payload: str) -> str:
    qr = segno.make(payload, error="m")
    buffer = io.BytesIO()
    qr.save(
        buffer,
        kind="svg",
        scale=6,
        border=2,
        xmldecl=False,
        dark="#000000",
        light="#ffffff",
    )
    return buffer.getvalue().decode("utf-8")


# ---------------------------------------------------------------------------
# Main PC Wake-on-LAN (102-byte magic packet over UDP broadcast)
# ---------------------------------------------------------------------------

def normalize_mac(mac: str) -> str:
    raw = (mac or "").strip()
    if not raw:
        raise ValueError("MAIN_PC_MAC is unset")
    if re.fullmatch(r"[0-9A-Fa-f]{12}", raw):
        clean = raw
    elif re.fullmatch(r"(?:[0-9A-Fa-f]{2}[:-]){5}[0-9A-Fa-f]{2}", raw):
        clean = raw.replace(":", "").replace("-", "")
    else:
        raise ValueError("Invalid MAC address")
    lowered = clean.lower()
    if lowered == "000000000000":
        raise ValueError("MAC address must not be all zero")
    if lowered == "ffffffffffff":
        raise ValueError("Broadcast MAC address is not a valid target")
    return ":".join(clean[index:index + 2] for index in range(0, 12, 2)).upper()


def build_wol_packet(mac: str) -> bytes:
    canonical = normalize_mac(mac)
    clean = canonical.replace(":", "")
    return b"\xff" * 6 + bytes.fromhex(clean) * 16


def _default_udp_sender(packet: bytes, broadcast: str, port: int) -> None:
    sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    try:
        sock.setsockopt(socket.SOL_SOCKET, socket.SO_BROADCAST, 1)
        sock.sendto(packet, (broadcast, int(port)))
    finally:
        sock.close()


def send_wol_packet(
    packet: bytes,
    broadcast: str,
    port: int = 9,
    *,
    sender: Callable[[bytes, str, int], Any] | None = None,
) -> None:
    if not broadcast or not str(broadcast).strip():
        raise ValueError("MAIN_PC_WOL_BROADCAST is unset")
    if not (1 <= int(port) <= 65535):
        raise ValueError("Invalid Wake-on-LAN port")
    send = sender or _default_udp_sender
    send(packet, str(broadcast).strip(), int(port))
