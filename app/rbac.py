"""Designation-based RBAC driven by database access_rules (with per-request caching)."""
from __future__ import annotations

from functools import wraps
from typing import Any, Callable

from flask import abort, g, has_request_context, jsonify, redirect, request, url_for

from app.db import query_all, query_one

ROLE_OWNER = "owner"
ROLE_ACCOUNTS = "accounts"
ROLE_PM = "pm"
ROLE_EDITOR = "editor"
ROLE_BD = "bd"
ROLE_CLIENT = "client"

ALL_ROLES = [ROLE_OWNER, ROLE_ACCOUNTS, ROLE_PM, ROLE_EDITOR, ROLE_BD, ROLE_CLIENT]


PORTAL_MODULE = "portal"


def _module_allowed_for_designation(user: dict[str, Any], module_key: str) -> bool:
    """External `client` users may only ever touch the portal module; staff never hold portal rights."""
    is_client = user.get("designation_code") == ROLE_CLIENT
    return (module_key == PORTAL_MODULE) == is_client


def editor_scope_employee_id(user: dict[str, Any] | None) -> int | None:
    """None = unrestricted; for editors the employee id they are assigned to (-1 when they have no employee row)."""
    if not user or user.get("designation_code") != ROLE_EDITOR:
        return None
    if has_request_context():
        cache = getattr(g, "_editor_scope_cache", None)
        if cache is None:
            cache = {}
            g._editor_scope_cache = cache
        if user["id"] in cache:
            return cache[user["id"]]
    row = query_one("SELECT id FROM employees WHERE user_id = %s", (user["id"],))
    scope = int(row["id"]) if row else -1
    if has_request_context():
        g._editor_scope_cache[user["id"]] = scope
    return scope


def get_user_access_map(user: dict[str, Any]) -> dict[str, dict[str, Any]]:
    """Return effective permissions keyed by module_key for the user (cached per request on flask.g)."""
    if not user:
        return {}
    uid = user.get("id")
    if has_request_context():
        cache = getattr(g, "_rbac_access_cache", None)
        if cache is None:
            cache = {}
            g._rbac_access_cache = cache
        if uid in cache:
            return cache[uid]

    if user.get("designation_code") == ROLE_OWNER:
        all_mods = query_all(
            """
            SELECT DISTINCT ON (module_key)
                module_key, module_title, module_group, route_path, icon_key, sort_order
            FROM access_rules
            ORDER BY module_key, sort_order
            """
        )
        result = {}
        for m in all_mods:
            if m["module_key"] == "portal":
                continue
            result[m["module_key"]] = {
                **m,
                "can_view": True,
                "can_create": True,
                "can_edit": True,
                "can_approve": True,
            }
    else:
        rows = query_all(
            """
            SELECT DISTINCT ON (module_key)
                module_key, module_title, module_group, route_path, icon_key, sort_order,
                can_view, can_create, can_edit, can_approve
            FROM access_rules
            WHERE (user_id = %s OR designation_id = %s)
            ORDER BY module_key, (user_id IS NOT NULL) DESC
            """,
            (user["id"], user["designation_id"]),
        )
        result = {r["module_key"]: r for r in rows if r["can_view"] and _module_allowed_for_designation(user, r["module_key"])}

    if has_request_context():
        g._rbac_access_cache[uid] = result
    return result


def invalidate_rbac_cache() -> None:
    if has_request_context() and hasattr(g, "_rbac_access_cache"):
        g._rbac_access_cache.clear()


def get_user_nav_items(user: dict[str, Any]) -> list[dict[str, Any]]:
    access = get_user_access_map(user)
    items = [v for v in access.values() if v.get("can_view")]
    items.sort(key=lambda x: (x.get("sort_order", 100), x.get("module_title", "")))
    return items


def has_permission(user: dict[str, Any] | None, module_key: str, action: str = "view") -> bool:
    if not user:
        return False
    if not _module_allowed_for_designation(user, module_key):
        return False
    if user.get("designation_code") == ROLE_OWNER:
        return True
    access = get_user_access_map(user)
    rule = access.get(module_key)
    if not rule:
        return False
    col = f"can_{action}"
    return bool(rule.get(col, False))


def require_login(fn: Callable[..., Any]) -> Callable[..., Any]:
    @wraps(fn)
    def wrapper(*args: Any, **kwargs: Any) -> Any:
        if not getattr(g, "current_user", None):
            if request.path.startswith("/api/") or "/api/" in request.path or request.is_json:
                return jsonify({"error": "Authentication required"}), 401
            return redirect(url_for("auth.login", next=request.path))
        return fn(*args, **kwargs)

    return wrapper


def require_module(module_key: str, action: str = "view") -> Callable[[Callable[..., Any]], Callable[..., Any]]:
    def decorator(fn: Callable[..., Any]) -> Callable[..., Any]:
        @wraps(fn)
        def wrapper(*args: Any, **kwargs: Any) -> Any:
            user = getattr(g, "current_user", None)
            if not user:
                if request.path.startswith("/api/") or "/api/" in request.path or request.is_json:
                    return jsonify({"error": "Authentication required"}), 401
                return redirect(url_for("auth.login", next=request.path))
            if not has_permission(user, module_key, action):
                if request.path.startswith("/api/") or "/api/" in request.path or request.is_json:
                    return jsonify({"error": f"Forbidden: missing {module_key}.{action}"}), 403
                abort(403)
            return fn(*args, **kwargs)

        return wrapper

    return decorator


def require_roles(*role_codes: str) -> Callable[[Callable[..., Any]], Callable[..., Any]]:
    def decorator(fn: Callable[..., Any]) -> Callable[..., Any]:
        @wraps(fn)
        def wrapper(*args: Any, **kwargs: Any) -> Any:
            user = getattr(g, "current_user", None)
            if not user:
                if request.path.startswith("/api/") or "/api/" in request.path or request.is_json:
                    return jsonify({"error": "Authentication required"}), 401
                return redirect(url_for("auth.login", next=request.path))
            if user.get("designation_code") not in role_codes:
                if request.path.startswith("/api/") or "/api/" in request.path or request.is_json:
                    return jsonify({"error": "Forbidden for this designation"}), 403
                abort(403)
            return fn(*args, **kwargs)

        return wrapper

    return decorator
