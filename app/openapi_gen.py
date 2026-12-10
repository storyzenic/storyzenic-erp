"""Deterministic OpenAPI 3.1 generator for all live /api/v1/* routes."""
from __future__ import annotations

import json
import re
from pathlib import Path
from typing import Any

from flask import Flask

_PARAM_RE = re.compile(r"<(?:(?P<conv>[a-zA-Z_][a-zA-Z0-9_]*):)?(?P<name>[a-zA-Z_][a-zA-Z0-9_]*)>")

_PAGINATED_GET_PATHS = frozenset({
    "/api/v1/tasks/my",
    "/api/v1/board",
    "/api/v1/time",
    "/api/v1/approvals",
    "/api/v1/deals",
})

_IDEMPOTENT_POST_PATHS = frozenset({
    "/api/v1/tasks/{task_id}/status",
    "/api/v1/tasks/{task_id}/comments",
    "/api/v1/time/start",
    "/api/v1/time/entries",
    "/api/v1/approvals/{approval_id}/decide",
    "/api/v1/attendance/check",
    "/api/v1/attendance/late-explanation",
    "/api/v1/attendance/leave-request",
    "/api/v1/deals/{deal_id}/log-call",
    "/api/v1/deals/{deal_id}/stage",
    "/api/v1/devices/register",
})

_PUBLIC_V1_PATHS = frozenset({
    "/api/v1/auth/token",
    "/api/v1/auth/refresh",
    "/api/v1/openapi.json",
})


def _flask_rule_to_openapi(rule_str: str) -> tuple[str, list[dict[str, Any]]]:
    params: list[dict[str, Any]] = []

    def _repl(match: re.Match[str]) -> str:
        conv = (match.group("conv") or "string").lower()
        name = match.group("name")
        schema_type = "integer" if conv == "int" else "string"
        params.append({
            "name": name,
            "in": "path",
            "required": True,
            "schema": {"type": schema_type},
        })
        return "{" + name + "}"

    openapi_path = _PARAM_RE.sub(_repl, rule_str)
    params.sort(key=lambda p: p["name"])
    return openapi_path, params


def _tag_for_path(openapi_path: str) -> str:
    parts = [p for p in openapi_path.strip("/").split("/") if p]
    if len(parts) >= 3:
        return parts[2]
    return "api_v1"


def _error_responses() -> dict[str, Any]:
    err_ref = {"$ref": "#/components/schemas/ErrorResponse"}
    return {
        "400": {"description": "Bad request or validation error", "content": {"application/json": {"schema": err_ref}}},
        "401": {"description": "Authentication required or invalid token", "content": {"application/json": {"schema": err_ref}}},
        "403": {"description": "Forbidden or CSRF/scope violation", "content": {"application/json": {"schema": err_ref}}},
        "404": {"description": "Resource not found", "content": {"application/json": {"schema": err_ref}}},
        "409": {"description": "Conflict (optimistic concurrency, timer, or idempotency)", "content": {"application/json": {"schema": err_ref}}},
        "422": {"description": "Domain guardrail validation failure", "content": {"application/json": {"schema": err_ref}}},
    }


def generate_openapi_spec(app: Flask) -> dict[str, Any]:
    """Build a deterministic OpenAPI 3.1.0 document from live /api/v1/* Flask routes."""
    paths: dict[str, dict[str, Any]] = {}

    rules = sorted(
        (r for r in app.url_map.iter_rules() if r.rule.startswith("/api/v1/")),
        key=lambda r: r.rule,
    )
    for rule in rules:
        openapi_path, path_params = _flask_rule_to_openapi(rule.rule)
        methods = sorted(m for m in (rule.methods or set()) if m in ("GET", "POST", "PUT", "PATCH", "DELETE"))
        if not methods:
            continue
        view_fn = app.view_functions.get(rule.endpoint)
        doc = (getattr(view_fn, "__doc__", None) or "").strip().splitlines()[0] if view_fn and getattr(view_fn, "__doc__", None) else rule.endpoint
        tag = _tag_for_path(openapi_path)

        path_entry = paths.setdefault(openapi_path, {})
        for method in methods:
            m_lower = method.lower()
            op_params: list[dict[str, Any]] = [dict(p) for p in path_params]
            if m_lower == "get" and openapi_path in _PAGINATED_GET_PATHS:
                op_params.extend([
                    {"name": "cursor", "in": "query", "required": False, "schema": {"type": "string"}},
                    {"name": "limit", "in": "query", "required": False, "schema": {"type": "integer", "minimum": 1, "maximum": 100, "default": 50}},
                    {"name": "updated_since", "in": "query", "required": False, "schema": {"type": "string", "format": "date-time"}},
                ])
            if m_lower == "post" and openapi_path in _IDEMPOTENT_POST_PATHS:
                op_params.append({
                    "name": "Idempotency-Key",
                    "in": "header",
                    "required": False,
                    "schema": {"type": "string", "minLength": 1, "maxLength": 128},
                })

            op: dict[str, Any] = {
                "operationId": f"{m_lower}_{rule.endpoint.replace('.', '_')}",
                "summary": doc,
                "tags": [tag],
                "responses": {
                    "200" if m_lower != "post" else "200": {
                        "description": "Success",
                        "content": {"application/json": {"schema": {"type": "object"}}},
                    },
                    **_error_responses(),
                },
            }
            if op_params:
                op["parameters"] = op_params
            if m_lower in ("post", "put", "patch"):
                op["requestBody"] = {
                    "required": False,
                    "content": {"application/json": {"schema": {"type": "object"}}},
                }
            if openapi_path not in _PUBLIC_V1_PATHS:
                op["security"] = [{"BearerAuth": []}, {"SessionCookieAuth": []}]
            path_entry[m_lower] = op

    sorted_paths = {k: paths[k] for k in sorted(paths.keys())}
    return {
        "openapi": "3.1.0",
        "info": {
            "title": "StoryZenic Digital ERP API",
            "version": "1.0.0",
            "description": "Mobile & native app readiness API v1 (Bearer token auth, cursor pagination, optimistic concurrency, idempotency).",
        },
        "paths": sorted_paths,
        "components": {
            "securitySchemes": {
                "BearerAuth": {
                    "type": "http",
                    "scheme": "bearer",
                    "bearerFormat": "SZV1",
                    "description": "Short-lived HMAC-signed access token issued by POST /api/v1/auth/token.",
                },
                "SessionCookieAuth": {
                    "type": "apiKey",
                    "in": "cookie",
                    "name": "session",
                    "description": "Authenticated browser session cookie (requires X-CSRF-Token on state-changing requests).",
                },
            },
            "schemas": {
                "ErrorDetail": {
                    "type": "object",
                    "required": ["code", "message", "fields"],
                    "properties": {
                        "code": {"type": "string"},
                        "message": {"type": "string"},
                        "fields": {"type": "object", "additionalProperties": {"type": "string"}},
                    },
                },
                "ErrorResponse": {
                    "type": "object",
                    "required": ["error"],
                    "properties": {
                        "error": {"$ref": "#/components/schemas/ErrorDetail"},
                        "request_id": {"type": "string"},
                    },
                },
                "PaginationMeta": {
                    "type": "object",
                    "required": ["limit", "next_cursor", "has_more"],
                    "properties": {
                        "limit": {"type": "integer"},
                        "next_cursor": {"type": ["string", "null"]},
                        "has_more": {"type": "boolean"},
                    },
                },
            },
        },
    }


def render_openapi_json(app: Flask) -> str:
    return json.dumps(generate_openapi_spec(app), indent=2, sort_keys=True) + "\n"


def write_openapi_spec(app: Flask, output_path: Path | None = None) -> Path:
    target = output_path or (Path(__file__).resolve().parents[1] / "docs" / "api" / "openapi.json")
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(render_openapi_json(app), encoding="utf-8")
    return target


if __name__ == "__main__":
    from app import create_app

    flask_app = create_app({"TESTING": True})
    written = write_openapi_spec(flask_app)
    print(f"Wrote {written}")
