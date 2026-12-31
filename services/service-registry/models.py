"""Strict Pydantic schemas for the Service Registry and Service Probes."""

from __future__ import annotations

from typing import Any, Literal
from urllib.parse import urlsplit

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

HostName = Literal["primary", "intermittent", "worker"]
ServiceClusterName = Literal["services", "apps", "info"]
ProbeType = Literal["http", "tcp", "icmp"]
DisplayMode = Literal["link_and_qr", "tap_to_open", "status_only"]
ServiceKind = Literal["service", "big_service", "external_service"]
ProbeState = Literal["online", "offline", "offline_expected", "unknown"]
HostPowerStateName = Literal["online", "offline", "offline_expected", "unknown"]

HOST_LABELS: dict[str, str] = {
    "primary": "Primary Host",
    "intermittent": "Intermittent Host",
    "worker": "Worker Host",
}
CLUSTER_NAMES: tuple[str, ...] = ("services", "apps", "info")
HOST_NAMES: tuple[str, ...] = ("primary", "intermittent", "worker")


def validate_probe_target(probe_type: str, probe_target: str) -> str:
    target = (probe_target or "").strip()
    if not target:
        raise ValueError("probe_target must not be empty")
    if probe_type == "http":
        parsed = urlsplit(target)
        if parsed.scheme not in {"http", "https"} or not parsed.netloc:
            raise ValueError("http probe_target must be a valid http:// or https:// URL")
    elif probe_type == "tcp":
        host = ""
        port: int | None = None
        if "://" in target:
            parsed = urlsplit(target)
            host = parsed.hostname or ""
            try:
                port = parsed.port
            except ValueError:
                port = None
        elif ":" in target:
            host, _, port_text = target.rpartition(":")
            host = host.strip()
            try:
                port = int(port_text)
            except ValueError:
                port = None
        if not host or port is None or not (1 <= port <= 65535):
            raise ValueError("tcp probe_target must be host:port with a valid port (1-65535)")
    elif probe_type == "icmp":
        if any(ch.isspace() for ch in target) or "://" in target or "/" in target:
            raise ValueError("icmp probe_target must be a hostname or IP address")
    else:
        raise ValueError(f"unsupported probe_type: {probe_type}")
    return target


def validate_open_url(open_url: str | None) -> str | None:
    if open_url is None:
        return None
    value = open_url.strip()
    if not value:
        return None
    parsed = urlsplit(value)
    if parsed.scheme not in {"http", "https"} or not parsed.netloc:
        raise ValueError("open_url must be a valid http:// or https:// URL")
    return value


def default_probe_result() -> dict[str, Any]:
    return {
        "online": False,
        "state": "unknown",
        "latency_ms": None,
        "checked_at_utc": None,
        "status_note": "not_probed",
        "intermittent_expected_offline": False,
    }


class ProbeResult(BaseModel):
    model_config = ConfigDict(extra="forbid")
    online: bool = Field(description="Whether the Service Probe succeeded.")
    state: ProbeState = Field(description="Probe state, including expected offline for intermittent hosts.")
    latency_ms: float | None = Field(default=None, description="Probe latency in milliseconds.")
    checked_at_utc: str | None = Field(default=None, description="UTC timestamp of the last probe.")
    status_note: str = Field(default="", description="Human-readable probe result note.")
    intermittent_expected_offline: bool = Field(
        default=False,
        description="True when an offline result is expected for an Intermittent or Worker Host.",
    )


class RegisteredService(BaseModel):
    model_config = ConfigDict(extra="forbid")
    id: str = Field(pattern=r"^[a-z0-9][a-z0-9-]{0,62}$", description="Stable slug identifier.")
    name: str = Field(min_length=1, max_length=120, description="Display name.")
    host: HostName = Field(description="Host that owns the Service.")
    cluster: ServiceClusterName = Field(description="Service Cluster grouping.")
    position: int = Field(ge=0, description="Display order position.")
    probe_type: ProbeType = Field(description="Service Probe protocol.")
    probe_target: str = Field(min_length=1, max_length=2048, description="Probe URL, host:port, or hostname.")
    open_url: str | None = Field(default=None, max_length=2048, description="Optional access link.")
    display_mode: DisplayMode = Field(description="Dashboard presentation mode.")
    read_only: bool = Field(default=False, description="Read-only system-protected metadata flag.")
    enabled: bool = Field(default=True, description="Whether the entry is enabled.")
    kind: ServiceKind = Field(description="Registry entry kind.")

    @field_validator("id", "name", "probe_target")
    @classmethod
    def _strip_required(cls, value: str) -> str:
        stripped = value.strip()
        if not stripped:
            raise ValueError("value must not be blank")
        return stripped

    @field_validator("open_url")
    @classmethod
    def _clean_open_url(cls, value: str | None) -> str | None:
        return validate_open_url(value)

    @model_validator(mode="after")
    def _validate_target(self) -> "RegisteredService":
        self.probe_target = validate_probe_target(self.probe_type, self.probe_target)
        return self


class RegisteredServiceCreate(BaseModel):
    model_config = ConfigDict(extra="forbid")
    id: str | None = Field(
        default=None,
        pattern=r"^[a-z0-9][a-z0-9-]{0,62}$",
        description="Optional slug; auto-generated from name when omitted.",
    )
    name: str = Field(min_length=1, max_length=120, description="Display name.")
    host: HostName = Field(description="Host that owns the Service.")
    cluster: ServiceClusterName = Field(description="Service Cluster grouping.")
    position: int | None = Field(default=None, ge=0, description="Display order position (appended if omitted).")
    probe_type: ProbeType = Field(description="Service Probe protocol.")
    probe_target: str = Field(min_length=1, max_length=2048, description="Probe URL, host:port, or hostname.")
    open_url: str | None = Field(default=None, max_length=2048, description="Optional access link.")
    display_mode: DisplayMode = Field(default="status_only", description="Dashboard presentation mode.")
    read_only: bool = Field(default=False, description="Read-only system-protected metadata flag.")
    enabled: bool = Field(default=True, description="Whether the entry is enabled.")
    kind: ServiceKind = Field(default="service", description="Registry entry kind.")

    @field_validator("id")
    @classmethod
    def _clean_id(cls, value: str | None) -> str | None:
        if value is None:
            return None
        return value.strip()

    @field_validator("name", "probe_target")
    @classmethod
    def _strip_text(cls, value: str) -> str:
        stripped = value.strip()
        if not stripped:
            raise ValueError("value must not be blank")
        return stripped

    @field_validator("open_url")
    @classmethod
    def _clean_open_url(cls, value: str | None) -> str | None:
        return validate_open_url(value)

    @model_validator(mode="after")
    def _validate_target(self) -> "RegisteredServiceCreate":
        self.probe_target = validate_probe_target(self.probe_type, self.probe_target)
        return self


class RegisteredServiceUpdate(BaseModel):
    model_config = ConfigDict(extra="forbid")
    name: str | None = Field(default=None, min_length=1, max_length=120)
    host: HostName | None = None
    cluster: ServiceClusterName | None = None
    position: int | None = Field(default=None, ge=0)
    probe_type: ProbeType | None = None
    probe_target: str | None = Field(default=None, min_length=1, max_length=2048)
    open_url: str | None = None
    display_mode: DisplayMode | None = None
    read_only: bool | None = None
    enabled: bool | None = None
    kind: ServiceKind | None = None

    @field_validator("name", "probe_target")
    @classmethod
    def _strip_optional(cls, value: str | None) -> str | None:
        if value is None:
            return None
        stripped = value.strip()
        if not stripped:
            raise ValueError("value must not be blank")
        return stripped

    @field_validator("open_url")
    @classmethod
    def _clean_open_url(cls, value: str | None) -> str | None:
        return validate_open_url(value)


class RegisteredServiceResponse(RegisteredService):
    model_config = ConfigDict(extra="ignore")
    online: bool = False
    state: ProbeState = "unknown"
    latency_ms: float | None = None
    checked_at_utc: str | None = None
    status_note: str = "not_probed"
    intermittent_expected_offline: bool = False


class ServiceListResponse(BaseModel):
    services: list[RegisteredServiceResponse]
    count: int


class DeleteServiceResponse(BaseModel):
    deleted: bool
    id: str


class ReorderServicesRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    ordered_ids: list[str] = Field(min_length=1, description="Service IDs in desired display order.")


class ClusterSummary(BaseModel):
    name: str
    total: int
    online: int
    offline: int
    offline_expected: int
    unknown: int
    services: list[RegisteredServiceResponse]


class HostPowerState(BaseModel):
    host: str
    label: str
    state: HostPowerStateName
    expected_offline: bool
    online_services: int
    total_services: int
    service_ids: list[str]
    note: str


class ProbeStatusResponse(BaseModel):
    generated_at_utc: str
    last_probe_at_utc: str | None
    clusters: dict[str, ClusterSummary]
    hosts: dict[str, HostPowerState]


class ProbeRunResponse(BaseModel):
    checked_at_utc: str
    count: int
    results: list[RegisteredServiceResponse]
    status: ProbeStatusResponse


class HealthResponse(BaseModel):
    service: str
    status: str
    version: str
    uptime_seconds: float
    timestamp_utc: str
    details: dict[str, Any] = Field(default_factory=dict)
