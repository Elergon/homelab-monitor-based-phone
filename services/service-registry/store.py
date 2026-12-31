"""Atomic JSON persistence store for the Service Registry."""

from __future__ import annotations

import json
import os
import re
import threading
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable

from pydantic import ValidationError

from models import ProbeResult, RegisteredService, default_probe_result

_ATOMIC_LOCK = threading.RLock()


def utc_now_iso() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def atomic_write_json(path: str | os.PathLike[str], payload: Any) -> None:
    target = Path(path)
    target.parent.mkdir(parents=True, exist_ok=True)
    data = json.dumps(payload, indent=2, sort_keys=True, ensure_ascii=False)
    with _ATOMIC_LOCK:
        tmp = target.with_name(f"{target.name}.tmp.{os.getpid()}.{threading.get_ident()}")
        try:
            with open(tmp, "w", encoding="utf-8") as handle:
                handle.write(data)
                handle.flush()
                os.fsync(handle.fileno())
            os.replace(tmp, target)
            try:
                dir_fd = os.open(str(target.parent), os.O_RDONLY)
                try:
                    os.fsync(dir_fd)
                finally:
                    os.close(dir_fd)
            except OSError:
                pass
        finally:
            if tmp.exists():
                try:
                    tmp.unlink()
                except OSError:
                    pass


def read_json(path: str | os.PathLike[str], default: Any = None) -> Any:
    with _ATOMIC_LOCK:
        try:
            with open(path, "r", encoding="utf-8") as handle:
                return json.load(handle)
        except (FileNotFoundError, OSError, ValueError, json.JSONDecodeError):
            return default


class ServiceNotFoundError(KeyError):
    pass


class DuplicateServiceError(ValueError):
    pass


class ReadOnlyProtectedError(ValueError):
    pass


class InvalidReorderError(ValueError):
    pass


def build_default_services(
    *,
    phoneshare_hub_url: str = "http://127.0.0.1:8080",
    personal_agent_health_url: str = "http://127.0.0.1:8090/health",
    paperclip_health_url: str = "http://127.0.0.1:8091/health",
    media_laptop_host: str = "192.168.1.50",
    media_laptop_immich_url: str | None = None,
    media_laptop_samba_port: int = 445,
    main_pc_host: str = "192.168.1.60",
) -> list[dict[str, Any]]:
    """Clean built-in defaults seeded only on first boot."""
    immich_url = media_laptop_immich_url or f"http://{media_laptop_host}:2283"
    entries: list[dict[str, Any]] = [
        # Primary Host — local Services
        {
            "id": "dashboard",
            "name": "Dashboard",
            "host": "primary",
            "cluster": "services",
            "position": 0,
            "probe_type": "http",
            "probe_target": "http://127.0.0.1:8000/health",
            "open_url": "http://127.0.0.1:8000",
            "display_mode": "status_only",
            "read_only": False,
            "enabled": True,
            "kind": "service",
        },
        {
            "id": "cctv-bridge",
            "name": "CCTV Bridge",
            "host": "primary",
            "cluster": "services",
            "position": 1,
            "probe_type": "http",
            "probe_target": "http://127.0.0.1:8005/health",
            "open_url": None,
            "display_mode": "status_only",
            "read_only": False,
            "enabled": True,
            "kind": "service",
        },
        {
            "id": "clock-service",
            "name": "Clock Service",
            "host": "primary",
            "cluster": "services",
            "position": 2,
            "probe_type": "http",
            "probe_target": "http://127.0.0.1:8003/health",
            "open_url": None,
            "display_mode": "status_only",
            "read_only": False,
            "enabled": True,
            "kind": "service",
        },
        {
            "id": "net-monitor",
            "name": "Network Monitor",
            "host": "primary",
            "cluster": "services",
            "position": 3,
            "probe_type": "http",
            "probe_target": "http://127.0.0.1:8004/health",
            "open_url": None,
            "display_mode": "status_only",
            "read_only": False,
            "enabled": True,
            "kind": "service",
        },
        {
            "id": "sys-monitor",
            "name": "System Monitor",
            "host": "primary",
            "cluster": "services",
            "position": 4,
            "probe_type": "http",
            "probe_target": "http://127.0.0.1:8001/health",
            "open_url": None,
            "display_mode": "status_only",
            "read_only": False,
            "enabled": True,
            "kind": "service",
        },
        {
            "id": "backup-sync",
            "name": "Backup Sync",
            "host": "primary",
            "cluster": "services",
            "position": 5,
            "probe_type": "http",
            "probe_target": "http://127.0.0.1:8006/health",
            "open_url": None,
            "display_mode": "status_only",
            "read_only": False,
            "enabled": True,
            "kind": "service",
        },
        # Primary Host — External Services
        {
            "id": "phoneshare-hub",
            "name": "PhoneShare Hub",
            "host": "primary",
            "cluster": "apps",
            "position": 6,
            "probe_type": "http",
            "probe_target": phoneshare_hub_url,
            "open_url": phoneshare_hub_url,
            "display_mode": "link_and_qr",
            "read_only": False,
            "enabled": True,
            "kind": "external_service",
        },
        {
            "id": "personal-agent",
            "name": "Personal Agent",
            "host": "primary",
            "cluster": "info",
            "position": 7,
            "probe_type": "http",
            "probe_target": personal_agent_health_url,
            "open_url": None,
            "display_mode": "status_only",
            "read_only": True,
            "enabled": True,
            "kind": "external_service",
        },
        {
            "id": "paperclip",
            "name": "Paperclip",
            "host": "primary",
            "cluster": "info",
            "position": 8,
            "probe_type": "http",
            "probe_target": paperclip_health_url,
            "open_url": None,
            "display_mode": "status_only",
            "read_only": True,
            "enabled": True,
            "kind": "external_service",
        },
        # Intermittent Host — Linux Mint Media Laptop
        {
            "id": "media-laptop-immich",
            "name": "Immich",
            "host": "intermittent",
            "cluster": "apps",
            "position": 9,
            "probe_type": "http",
            "probe_target": immich_url,
            "open_url": immich_url,
            "display_mode": "tap_to_open",
            "read_only": False,
            "enabled": True,
            "kind": "big_service",
        },
        {
            "id": "media-laptop-samba",
            "name": "Samba Media Share",
            "host": "intermittent",
            "cluster": "services",
            "position": 10,
            "probe_type": "tcp",
            "probe_target": f"{media_laptop_host}:{media_laptop_samba_port}",
            "open_url": None,
            "display_mode": "status_only",
            "read_only": False,
            "enabled": True,
            "kind": "big_service",
        },
        # Worker Host — Main PC
        {
            "id": "main-pc-host",
            "name": "Main PC",
            "host": "worker",
            "cluster": "info",
            "position": 11,
            "probe_type": "icmp",
            "probe_target": main_pc_host,
            "open_url": None,
            "display_mode": "status_only",
            "read_only": False,
            "enabled": True,
            "kind": "big_service",
        },
    ]
    # Validate defaults on construction so seed mistakes surface in tests.
    return [RegisteredService.model_validate(entry).model_dump() for entry in entries]


class RegistryStore:
    """Thread-safe atomic store for registry entries and latest probe results."""

    def __init__(
        self,
        path: str | os.PathLike[str],
        defaults_provider: Callable[[], list[dict[str, Any]]] | None = None,
    ) -> None:
        self.path = Path(path)
        self._defaults_provider = defaults_provider or build_default_services
        self._lock = threading.RLock()
        self._services: dict[str, dict[str, Any]] = {}
        self._probe_results: dict[str, dict[str, Any]] = {}
        self._load_or_seed()

    def _load_or_seed(self) -> None:
        with self._lock:
            raw = read_json(self.path, None) if self.path.exists() else None
            if isinstance(raw, dict) and isinstance(raw.get("services"), list):
                try:
                    loaded: dict[str, dict[str, Any]] = {}
                    for item in raw["services"]:
                        service = RegisteredService.model_validate(item).model_dump()
                        loaded[service["id"]] = service
                    results_raw = raw.get("probe_results") or {}
                    results: dict[str, dict[str, Any]] = {}
                    if isinstance(results_raw, dict):
                        for service_id, result in results_raw.items():
                            results[str(service_id)] = ProbeResult.model_validate(result).model_dump()
                    self._services = loaded
                    self._probe_results = results
                    return
                except (ValidationError, ValueError, TypeError):
                    pass
            # First boot (missing file) or unreadable/corrupt state: seed clean defaults.
            for item in self._defaults_provider():
                service = RegisteredService.model_validate(item).model_dump()
                self._services[service["id"]] = service
            self._probe_results = {}
            self._persist()

    def _persist(self) -> None:
        services = sorted(self._services.values(), key=lambda s: (s["position"], s["id"]))
        payload = {
            "version": 1,
            "updated_at_utc": utc_now_iso(),
            "services": services,
            "probe_results": self._probe_results,
        }
        atomic_write_json(self.path, payload)

    # -- reads -------------------------------------------------------------
    def list_services(
        self,
        *,
        host: str | None = None,
        cluster: str | None = None,
        include_disabled: bool = False,
    ) -> list[dict[str, Any]]:
        with self._lock:
            items = [dict(service) for service in self._services.values()]
        if host:
            items = [item for item in items if item["host"] == host]
        if cluster:
            items = [item for item in items if item["cluster"] == cluster]
        if not include_disabled:
            items = [item for item in items if item.get("enabled", True)]
        items.sort(key=lambda s: (s["position"], s["id"]))
        return items

    def get(self, service_id: str) -> dict[str, Any] | None:
        with self._lock:
            item = self._services.get(service_id)
            return dict(item) if item is not None else None

    def get_probe_result(self, service_id: str) -> dict[str, Any]:
        with self._lock:
            result = self._probe_results.get(service_id)
            if result is None:
                return default_probe_result()
            return dict(result)

    def all_probe_results(self) -> dict[str, dict[str, Any]]:
        with self._lock:
            return {key: dict(value) for key, value in self._probe_results.items()}

    # -- writes ------------------------------------------------------------
    @staticmethod
    def _slugify(name: str) -> str:
        slug = re.sub(r"[^a-z0-9]+", "-", name.lower()).strip("-")
        slug = re.sub(r"-{2,}", "-", slug)
        if not slug:
            slug = "service"
        return slug[:63].rstrip("-") or "service"

    def _next_position(self) -> int:
        if not self._services:
            return 0
        return max(int(item["position"]) for item in self._services.values()) + 1

    def create(self, payload: dict[str, Any]) -> dict[str, Any]:
        with self._lock:
            data = dict(payload)
            service_id = data.get("id")
            if service_id:
                service_id = str(service_id).strip()
            else:
                base = self._slugify(str(data.get("name", "service")))
                candidate = base
                suffix = 2
                while candidate in self._services:
                    candidate = f"{base[:58]}-{suffix}"
                    suffix += 1
                service_id = candidate
            if service_id in self._services:
                raise DuplicateServiceError(f"Service '{service_id}' already exists")
            data["id"] = service_id
            if data.get("position") is None:
                data["position"] = self._next_position()
            service = RegisteredService.model_validate(data).model_dump()
            self._services[service["id"]] = service
            self._persist()
            return dict(service)

    def update(self, service_id: str, changes: dict[str, Any]) -> dict[str, Any]:
        with self._lock:
            existing = self._services.get(service_id)
            if existing is None:
                raise ServiceNotFoundError(service_id)
            if existing.get("read_only") and changes.get("read_only") is False:
                raise ReadOnlyProtectedError(
                    f"Service '{service_id}' has read_only=true and cannot be unlocked"
                )
            merged = dict(existing)
            merged.update(changes)
            merged["id"] = service_id
            service = RegisteredService.model_validate(merged).model_dump()
            self._services[service_id] = service
            self._persist()
            return dict(service)

    def delete(self, service_id: str) -> dict[str, Any]:
        with self._lock:
            existing = self._services.get(service_id)
            if existing is None:
                raise ServiceNotFoundError(service_id)
            if existing.get("read_only"):
                raise ReadOnlyProtectedError(
                    f"Service '{service_id}' has read_only=true and cannot be deleted"
                )
            removed = self._services.pop(service_id)
            self._probe_results.pop(service_id, None)
            ordered = sorted(self._services.values(), key=lambda s: (s["position"], s["id"]))
            for index, item in enumerate(ordered):
                item["position"] = index
            self._persist()
            return dict(removed)

    def reorder(self, ordered_ids: list[str]) -> list[dict[str, Any]]:
        with self._lock:
            if len(set(ordered_ids)) != len(ordered_ids):
                raise InvalidReorderError("ordered_ids contains duplicate IDs")
            unknown = [sid for sid in ordered_ids if sid not in self._services]
            if unknown:
                raise InvalidReorderError(f"Unknown service IDs: {', '.join(unknown)}")
            remaining = [
                item["id"]
                for item in sorted(
                    self._services.values(), key=lambda s: (s["position"], s["id"])
                )
                if item["id"] not in ordered_ids
            ]
            final_order = list(ordered_ids) + remaining
            for position, service_id in enumerate(final_order):
                self._services[service_id]["position"] = position
            self._persist()
            return self.list_services(include_disabled=True)

    def set_probe_results(self, results: dict[str, ProbeResult | dict[str, Any]]) -> None:
        with self._lock:
            for service_id, result in results.items():
                if service_id not in self._services:
                    continue
                if isinstance(result, ProbeResult):
                    model = result
                else:
                    model = ProbeResult.model_validate(result)
                self._probe_results[service_id] = model.model_dump()
            self._persist()
