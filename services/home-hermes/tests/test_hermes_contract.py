"""Hermes-ready contract tests across all six backend Services + Dashboard."""

from __future__ import annotations

import importlib.util
import json
import os
import sys
import tempfile
from pathlib import Path
from typing import Any

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

SERVICE_DIR = Path(__file__).resolve().parents[1]
SERVICES_ROOT = SERVICE_DIR.parent
REPO_ROOT = SERVICES_ROOT.parent
ALLOWLIST_PATH = SERVICE_DIR / "tool-allowlist.json"
TOKEN = "test-secret-token-12345"

_BOOT_DIR = Path(tempfile.mkdtemp(prefix="hermes-contract-test-"))
os.environ["DATA_DIR"] = str(_BOOT_DIR / "data")
os.environ["CACHE_DIR"] = str(_BOOT_DIR / "caches")
os.environ["LOGS_DIR"] = str(_BOOT_DIR / "logs")
os.environ["API_BEARER_TOKEN"] = TOKEN
os.environ["ALLOW_INSECURE_DEV_TOKEN"] = "false"

if str(SERVICE_DIR) not in sys.path:
    sys.path.insert(0, str(SERVICE_DIR))

from openapi_aggregator import aggregate_openapi, load_allowlist  # noqa: E402

SERVICES = (
    "sys-monitor",
    "service-registry",
    "clock-service",
    "net-monitor",
    "cctv-bridge",
    "backup-sync",
    "dashboard",
)
SIBLING_MODULE_ROOTS = {
    "app",
    "store",
    "storage",
    "models",
    "telemetry",
    "display",
    "prober",
    "scheduler",
    "network",
    "adapters",
    "go2rtc_manager",
    "cache_quota",
    "snapshotter",
}
PATH_PARAM_DEFAULTS = {
    "alarm_id": "1",
    "timer_id": "1",
    "camera_id": "front-door",
    "schedule_id": "main-pc-full",
    "service_id": "front-door",
}


def _clear_sibling_modules() -> None:
    for name in list(sys.modules):
        root = name.split(".", 1)[0]
        if root in SIBLING_MODULE_ROOTS:
            sys.modules.pop(name, None)


def _load_service_app(service: str) -> FastAPI:
    """Safely import a real FastAPI app from a sibling Service on Python 3.14+.

    Registers sys.modules[module_name] BEFORE exec_module (dataclass gotcha) and
    isolates conflicting generic module names between Services.
    """
    _clear_sibling_modules()
    service_path = SERVICES_ROOT / service
    service_dir = str(service_path)
    while service_dir in sys.path:
        sys.path.remove(service_dir)
    sys.path.insert(0, service_dir)

    boot = _BOOT_DIR / service
    os.environ["DATA_DIR"] = str(boot / "data")
    os.environ["CACHE_DIR"] = str(boot / "caches")
    os.environ["LOGS_DIR"] = str(boot / "logs")
    os.environ["API_BEARER_TOKEN"] = TOKEN
    os.environ["ALLOW_INSECURE_DEV_TOKEN"] = "false"
    os.environ.setdefault("CAMERA_ADAPTER", "mock")

    module_name = f"contract_{service.replace('-', '_')}_app"
    spec = importlib.util.spec_from_file_location(module_name, service_path / "app.py")
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[module_name] = module
    spec.loader.exec_module(module)
    app = getattr(module, "app", None)
    assert isinstance(app, FastAPI), f"{service} app.py did not expose a FastAPI app"
    return app


@pytest.fixture(scope="module")
def loaded_apps() -> dict[str, FastAPI]:
    apps: dict[str, FastAPI] = {}
    for service in SERVICES:
        apps[service] = _load_service_app(service)
    return apps


def _concrete_path(path: str) -> str:
    concrete = path
    for name, value in PATH_PARAM_DEFAULTS.items():
        concrete = concrete.replace("{" + name + "}", value)
    assert "{" not in concrete, f"Unresolved path parameter in {path}"
    return concrete


# ---------------------------------------------------------------------------
# Allowlist & learning kit
# ---------------------------------------------------------------------------

def test_tool_allowlist_structure_and_learning_kit_files():
    allowlist = load_allowlist(ALLOWLIST_PATH)
    assert allowlist["schema_version"] == "1.0.0"
    assert allowlist["gateway_base_url_template"] == "http://<primary-host-ip>:8000"
    assert allowlist["auth"] == {
        "read_methods": ["GET"],
        "write_methods": ["POST", "PUT", "PATCH", "DELETE"],
        "header": "Authorization",
        "scheme": "Bearer",
    }
    assert allowlist["forbidden_capabilities"] == [
        "arbitrary_shell_execution",
        "host_filesystem_browsing",
        "dotenv_secret_modification",
        "personal_agent_control",
        "paperclip_control",
        "external_unallowlisted_http",
    ]
    tools = allowlist["tools"]
    assert len(tools) == 48
    operation_ids = [tool["operation_id"] for tool in tools]
    assert len(set(operation_ids)) == 48
    assert sum(1 for tool in tools if tool["access"] == "read") == 23
    assert sum(1 for tool in tools if tool["access"] == "write") == 25
    for tool in tools:
        assert set(tool) == {"operation_id", "method", "path", "service", "access", "description"}
        assert tool["service"] in SERVICES
        assert tool["path"].startswith("/api/")
        assert tool["description"]
        if tool["access"] == "read":
            assert tool["method"] == "GET"
        else:
            assert tool["method"] in {"POST", "PUT", "PATCH", "DELETE"}

    env_example = (SERVICE_DIR / ".env.example").read_text(encoding="utf-8")
    for key in (
        "HOME_AGENT_GATEWAY_URL=",
        "API_BEARER_TOKEN=",
        "HOME_AGENT_PROVIDER=opencode-go",
        "HOME_AGENT_MODEL=deepseek-v4.1-flash",
        "OPENCODE_GO_MODELS_API_KEY=",
    ):
        assert key in env_example
    assert TOKEN not in env_example
    assert "CHANGE_ME_" in env_example

    readme = (SERVICE_DIR / "README.md").read_text(encoding="utf-8")
    for phrase in (
        "Home Agent",
        "Personal Agent",
        "OpenCode Go",
        "DeepSeek V4.1 Flash",
        "Models only",
        "/api/agent/tools",
        "/api/agent/openapi.json",
        "/api/alarms",
        "/api/timers",
        "/api/backups/agent-sync",
        "/api/wol/main-pc",
        "arbitrary_shell_execution",
        "host_filesystem_browsing",
        "does **NOT** install",
    ):
        assert phrase in readme
    assert "curl -s" in readme


# ---------------------------------------------------------------------------
# Contract: every allowlisted tool exists in real service OpenAPI
# ---------------------------------------------------------------------------

def test_every_allowlisted_tool_exists_in_real_service_openapi(loaded_apps):
    allowlist = load_allowlist(ALLOWLIST_PATH)
    specs = {name: app.openapi() for name, app in loaded_apps.items()}
    for name, spec in specs.items():
        assert spec["openapi"] == "3.1.0", f"{name} must expose OpenAPI 3.1.0"

    for tool in allowlist["tools"]:
        spec = specs[tool["service"]]
        method = tool["method"].lower()
        path = tool["path"]
        assert path in spec["paths"], f"{tool['service']} missing path {path}"
        assert method in spec["paths"][path], f"{tool['service']} missing {method.upper()} {path}"
        operation = spec["paths"][path][method]
        assert operation.get("operationId") == tool["operation_id"], (
            f"{tool['service']} {method.upper()} {path} operationId mismatch"
        )
        assert operation.get("summary")
        assert operation.get("description")
        assert operation.get("tags")


def test_backend_services_expose_extra_non_allowlisted_endpoints(loaded_apps):
    """Sanity check that aggregation truly filters real specs rather than using stubs."""
    sys_spec = loaded_apps["sys-monitor"].openapi()
    assert "/api/system/telemetry" in sys_spec["paths"]
    registry_spec = loaded_apps["service-registry"].openapi()
    assert "post" in registry_spec["paths"]["/api/registry/services"]
    cctv_spec = loaded_apps["cctv-bridge"].openapi()
    assert "/api/cameras/{camera_id}/alerts" in cctv_spec["paths"]
    dashboard_spec = loaded_apps["dashboard"].openapi()
    assert "/api/prefs" in dashboard_spec["paths"]
    assert "/api/auth/status" in dashboard_spec["paths"]


# ---------------------------------------------------------------------------
# Security: every write tool returns 401 without a valid Bearer token
# ---------------------------------------------------------------------------

def test_every_write_tool_requires_bearer_auth(loaded_apps):
    allowlist = load_allowlist(ALLOWLIST_PATH)
    write_tools = [tool for tool in allowlist["tools"] if tool["access"] == "write"]
    assert len(write_tools) == 25
    clients = {name: TestClient(app) for name, app in loaded_apps.items()}
    for tool in write_tools:
        client = clients[tool["service"]]
        path = _concrete_path(tool["path"])
        response = client.request(tool["method"], path)
        assert response.status_code == 401, (
            f"{tool['operation_id']} {tool['method']} {path} should require Bearer auth"
        )
        body = response.json()
        assert body["error"]["code"] == "unauthorized"
        assert response.headers.get("x-content-type-options") == "nosniff"
        assert response.headers.get("cache-control") == "no-store"

        wrong = client.request(
            tool["method"], path, headers={"Authorization": "Bearer definitely-wrong-token"}
        )
        assert wrong.status_code == 401
        assert wrong.json()["error"]["code"] == "unauthorized"


def test_every_read_tool_is_open_without_bearer_token(loaded_apps):
    allowlist = load_allowlist(ALLOWLIST_PATH)
    read_tools = [tool for tool in allowlist["tools"] if tool["access"] == "read"]
    assert len(read_tools) == 23
    clients = {name: TestClient(app) for name, app in loaded_apps.items()}
    for tool in read_tools:
        client = clients[tool["service"]]
        path = _concrete_path(tool["path"])
        response = client.get(path)
        assert response.status_code not in (401, 503), (
            f"Read tool {tool['operation_id']} should be open on trusted LAN (got {response.status_code})"
        )


# ---------------------------------------------------------------------------
# OpenAPI aggregator: unified Hermes-ready OpenAPI 3.1.0 document
# ---------------------------------------------------------------------------

def test_openapi_aggregator_builds_filtered_hermes_document(loaded_apps):
    allowlist = load_allowlist(ALLOWLIST_PATH)
    specs = {name: app.openapi() for name, app in loaded_apps.items()}
    doc = aggregate_openapi(allowlist, specs)

    assert doc["openapi"] == "3.1.0"
    assert doc["servers"][0]["url"] == "http://<primary-host-ip>:8000"
    assert doc["components"]["securitySchemes"]["BearerAuth"]["type"] == "http"
    assert doc["components"]["securitySchemes"]["BearerAuth"]["scheme"] == "bearer"
    policy = doc["x-home-agent-policy"]
    assert policy["schema_version"] == "1.0.0"
    assert policy["tool_count"] == 48
    assert policy["forbidden_capabilities"] == allowlist["forbidden_capabilities"]
    assert len(policy["read_tools"]) == 23
    assert len(policy["write_tools"]) == 25
    assert "Hermes runtime" in policy["note"]

    allowed_pairs = {(tool["path"], tool["method"].lower()): tool for tool in allowlist["tools"]}
    doc_pairs = set()
    for path, methods in doc["paths"].items():
        for method, operation in methods.items():
            doc_pairs.add((path, method))
            tool = allowed_pairs[(path, method)]
            assert operation["operationId"] == tool["operation_id"]
            assert operation["x-home-agent-allowlisted"] is True
            assert operation["x-home-agent-service"] == tool["service"]
            assert operation["x-home-agent-access"] == tool["access"]
            if tool["access"] == "write":
                assert operation["security"] == [{"BearerAuth": []}]
                assert operation["x-home-agent-auth"] == "bearer_required"
            else:
                assert "security" not in operation
                assert operation["x-home-agent-auth"] == "read_open_trusted_lan"
            assert operation.get("summary")
            assert operation.get("description")
    assert doc_pairs == set(allowed_pairs)

    # Zero non-allowlisted paths/methods from the real service OpenAPI specs leak in.
    forbidden_paths = {
        "/api/prefs",
        "/api/auth/status",
        "/api/cameras/{camera_id}/alerts",
        "/api/agent/tools",
        "/api/agent/openapi.json",
        "/health",
    }
    assert not (set(doc["paths"]) & forbidden_paths)
    assert "post" not in doc["paths"].get("/api/registry/services", {})
    assert set(doc["paths"].get("/api/backups/schedules/{schedule_id}", {})) == {"put"}
    assert set(doc["paths"].get("/api/cameras/{camera_id}/status", {})) == {"get"}
    assert set(doc["paths"].get("/api/alarms/{alarm_id}", {})) == {"patch", "delete"}

    # Real service operation descriptions/metadata are preserved when available.
    telemetry_op = doc["paths"]["/api/system/telemetry"]["get"]
    assert "Primary Host" in telemetry_op["description"]
    assert telemetry_op["description"] != "Read Primary Host battery, Thermal Guard state, memory, storage, uptime, and host model telemetry."
    assert telemetry_op.get("responses")


def test_openapi_aggregator_offline_fallback_still_complete():
    allowlist = load_allowlist(ALLOWLIST_PATH)
    doc = aggregate_openapi(allowlist, specs_by_service={})
    assert doc["openapi"] == "3.1.0"
    allowed_pairs = {(tool["path"], tool["method"].lower()) for tool in allowlist["tools"]}
    doc_pairs = {
        (path, method) for path, methods in doc["paths"].items() for method in methods
    }
    assert doc_pairs == allowed_pairs
    for path, methods in doc["paths"].items():
        for method, operation in methods.items():
            if operation["x-home-agent-access"] == "write":
                assert operation["security"] == [{"BearerAuth": []}]
            else:
                assert "security" not in operation
            assert operation["operationId"]
            assert operation["responses"]
    assert doc["x-home-agent-policy"]["tool_count"] == 48
    # Path parameters from allowlist paths exist in fallback schema.
    status_params = doc["paths"]["/api/cameras/{camera_id}/status"]["get"]["parameters"]
    assert status_params[0]["name"] == "camera_id"
    assert status_params[0]["in"] == "path"


def test_forbidden_capabilities_and_no_agent_endpoints_in_allowlist(loaded_apps):
    allowlist = load_allowlist(ALLOWLIST_PATH)
    operation_ids = {tool["operation_id"] for tool in allowlist["tools"]}
    assert "update_dashboard_prefs" not in operation_ids
    assert "create_registered_service" not in operation_ids
    assert "delete_registered_service" not in operation_ids
    assert "run_service_probes" not in operation_ids
    assert "get_camera_snapshot" not in operation_ids
    assert "list_camera_alerts" not in operation_ids
    assert "list_hermes_tools" not in operation_ids
    assert "get_hermes_openapi" not in operation_ids
    assert "dashboard_health" not in operation_ids

    doc = aggregate_openapi(
        allowlist, {name: app.openapi() for name, app in loaded_apps.items()}
    )
    serialized = json.dumps(doc).lower()
    assert "personal_agent_control" in serialized
    assert "paperclip_control" in serialized
    assert "arbitrary_shell_execution" in serialized
    assert "dotenv_secret_modification" in serialized
    assert "https://fonts." not in serialized
