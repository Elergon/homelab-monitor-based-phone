"""Hermes-ready OpenAPI 3.1 aggregator strictly filtered through tool-allowlist.json.

This module does NOT install, configure, or start a Hermes runtime. It only builds
a clean unified OpenAPI contract for a Home Agent to import later.
"""

from __future__ import annotations

import copy
import json
import re
from pathlib import Path
from typing import Any, Mapping

DEFAULT_ALLOWLIST_PATH = Path(__file__).resolve().parent / "tool-allowlist.json"
PATH_PARAM_RE = re.compile(r"{([^}]+)}")


def load_allowlist(path: str | Path | None = None) -> dict[str, Any]:
    target = Path(path) if path else DEFAULT_ALLOWLIST_PATH
    with open(target, "r", encoding="utf-8") as handle:
        data = json.load(handle)
    if not isinstance(data, dict) or not isinstance(data.get("tools"), list):
        raise ValueError("Invalid tool allowlist: missing tools list")
    return data


def _fallback_operation(tool: Mapping[str, Any]) -> dict[str, Any]:
    parameters = [
        {
            "name": name,
            "in": "path",
            "required": True,
            "schema": {"type": "string"},
            "description": f"Path parameter {name}.",
        }
        for name in PATH_PARAM_RE.findall(str(tool["path"]))
    ]
    operation: dict[str, Any] = {
        "operationId": tool["operation_id"],
        "summary": f"{'Read' if tool['access'] == 'read' else 'Scoped write'}: {tool['operation_id']}",
        "description": tool.get("description", tool["operation_id"]),
        "tags": [tool["service"], tool["access"]],
        "responses": {
            "200": {"description": "Successful response."},
            "401": {"description": "Unauthorized: valid Bearer token required for mutating requests."},
            "422": {"description": "Validation error."},
        },
    }
    if parameters:
        operation["parameters"] = parameters
    return operation


def _prepare_operation(
    tool: Mapping[str, Any], source_operation: Mapping[str, Any] | None
) -> dict[str, Any]:
    if source_operation is None:
        operation = _fallback_operation(tool)
    else:
        operation = copy.deepcopy(dict(source_operation))
        operation["operationId"] = tool["operation_id"]
        if not operation.get("summary"):
            operation["summary"] = f"{tool['access'].title()}: {tool['operation_id']}"
        if not operation.get("description"):
            operation["description"] = tool.get("description", tool["operation_id"])
        if not operation.get("tags"):
            operation["tags"] = [tool["service"], tool["access"]]
        if "parameters" not in operation:
            names = PATH_PARAM_RE.findall(str(tool["path"]))
            if names:
                operation["parameters"] = [
                    {
                        "name": name,
                        "in": "path",
                        "required": True,
                        "schema": {"type": "string"},
                    }
                    for name in names
                ]
        if "responses" not in operation:
            operation["responses"] = {"200": {"description": "Successful response."}}

    operation["x-home-agent-access"] = tool["access"]
    operation["x-home-agent-service"] = tool["service"]
    operation["x-home-agent-allowlisted"] = True
    operation["x-home-agent-operation-id"] = tool["operation_id"]
    if tool["access"] == "write":
        operation["security"] = [{"BearerAuth": []}]
        operation["x-home-agent-auth"] = "bearer_required"
    else:
        operation.pop("security", None)
        operation["x-home-agent-auth"] = "read_open_trusted_lan"
    return operation


def aggregate_openapi(
    allowlist: Mapping[str, Any] | None = None,
    specs_by_service: Mapping[str, Mapping[str, Any]] | None = None,
) -> dict[str, Any]:
    """Merge real service OpenAPI 3.1 schemas filtered strictly to allowlisted tools.

    Any offline service falls back to a static allowlist-derived operation so the
    unified Home Agent contract always contains every allowlisted tool.
    """
    data = dict(allowlist) if allowlist is not None else load_allowlist()
    specs = dict(specs_by_service or {})

    merged_schemas: dict[str, Any] = {}
    for service_name in sorted(specs):
        spec = specs.get(service_name) or {}
        components = spec.get("components") if isinstance(spec, dict) else None
        schemas = components.get("schemas") if isinstance(components, dict) else None
        if isinstance(schemas, dict):
            for schema_name, schema_value in schemas.items():
                merged_schemas.setdefault(schema_name, copy.deepcopy(schema_value))

    paths: dict[str, dict[str, Any]] = {}
    read_tools: list[str] = []
    write_tools: list[str] = []
    allowlisted_ids: list[str] = []

    for tool in data.get("tools", []):
        service_name = str(tool["service"])
        method = str(tool["method"]).lower()
        path = str(tool["path"])
        allowlisted_ids.append(str(tool["operation_id"]))
        if tool.get("access") == "write":
            write_tools.append(str(tool["operation_id"]))
        else:
            read_tools.append(str(tool["operation_id"]))
        spec = specs.get(service_name) or {}
        source_operation = None
        if isinstance(spec, dict):
            spec_paths = spec.get("paths") or {}
            if isinstance(spec_paths, dict):
                path_item = spec_paths.get(path) or {}
                if isinstance(path_item, dict):
                    possible = path_item.get(method)
                    if isinstance(possible, dict):
                        source_operation = possible
        operation = _prepare_operation(tool, source_operation)
        paths.setdefault(path, {})[method] = operation

    ordered_paths: dict[str, Any] = {}
    for path in sorted(paths):
        ordered_methods: dict[str, Any] = {}
        for method in sorted(paths[path]):
            ordered_methods[method] = paths[path][method]
        ordered_paths[path] = ordered_methods

    auth = data.get("auth") or {}
    forbidden = list(data.get("forbidden_capabilities") or [])
    doc: dict[str, Any] = {
        "openapi": "3.1.0",
        "info": {
            "title": "Pocket Homelab — Hermes-Ready Home Agent API",
            "version": str(data.get("schema_version", "1.0.0")),
            "description": (
                "Unified, strictly filtered Home Agent API contract for the Pocket Homelab "
                "Dashboard Gateway. Read tools are open on trusted LAN/Tailscale; scoped write "
                "tools require Authorization: Bearer <API_BEARER_TOKEN>. Hermes itself is NOT "
                "installed or started by this repository."
            ),
        },
        "servers": [
            {
                "url": str(data.get("gateway_base_url_template", "http://<primary-host-ip>:8000")),
                "description": "Pocket Homelab Dashboard Gateway",
            }
        ],
        "components": {
            "securitySchemes": {
                "BearerAuth": {
                    "type": "http",
                    "scheme": "bearer",
                    "bearerFormat": "token",
                    "description": "Authorization: Bearer <API_BEARER_TOKEN> for scoped write tools.",
                }
            },
            "schemas": merged_schemas,
        },
        "paths": ordered_paths,
        "x-home-agent-policy": {
            "schema_version": str(data.get("schema_version", "1.0.0")),
            "allowlist_source": "services/home-hermes/tool-allowlist.json",
            "gateway_base_url_template": str(
                data.get("gateway_base_url_template", "http://<primary-host-ip>:8000")
            ),
            "auth": {
                "read_methods": list(auth.get("read_methods") or ["GET"]),
                "write_methods": list(auth.get("write_methods") or ["POST", "PUT", "PATCH", "DELETE"]),
                "header": auth.get("header", "Authorization"),
                "scheme": auth.get("scheme", "Bearer"),
            },
            "forbidden_capabilities": forbidden,
            "read_tools": read_tools,
            "write_tools": write_tools,
            "allowlisted_operation_ids": allowlisted_ids,
            "tool_count": len(allowlisted_ids),
            "note": "Hermes runtime is intentionally not installed, configured, or started by this repository.",
        },
    }
    return doc


def load_openapi_spec_from_url(url: str, *, timeout: float = 2.0) -> dict[str, Any] | None:
    """Best-effort fetch of a live service OpenAPI document (pure sync helper)."""
    try:
        import httpx

        response = httpx.get(url, timeout=timeout, follow_redirects=True)
        if response.status_code == 200:
            payload = response.json()
            return payload if isinstance(payload, dict) else None
    except Exception:  # noqa: BLE001 - offline service falls back cleanly in aggregator
        return None
    return None


def aggregate_from_urls(
    service_urls: Mapping[str, str],
    *,
    allowlist: Mapping[str, Any] | None = None,
    timeout: float = 2.0,
) -> dict[str, Any]:
    specs: dict[str, dict[str, Any]] = {}
    for service_name, base_url in service_urls.items():
        spec = load_openapi_spec_from_url(f"{base_url.rstrip('/')}/openapi.json", timeout=timeout)
        if spec is not None:
            specs[service_name] = spec
    return aggregate_openapi(allowlist=allowlist, specs_by_service=specs)


__all__ = [
    "DEFAULT_ALLOWLIST_PATH",
    "aggregate_from_urls",
    "aggregate_openapi",
    "load_allowlist",
    "load_openapi_spec_from_url",
]
