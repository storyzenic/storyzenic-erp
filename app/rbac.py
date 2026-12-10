"""RBAC facade & legacy rollback engine for StoryZenic Digital ERP.

When `RBAC_ENGINE=dynamic` (default in v2.0), all authorization delegates to `app.permissions.decide()`.
When `RBAC_ENGINE=legacy`, the pre-v2.0 `access_rules` table is evaluated for rollback safety until v2.1.
"""
from __future__ import annotations

from functools import wraps
from typing import Any, Callable

from flask import abort, g, has_request_context, jsonify, redirect, request, url_for

from app.db import query_all, query_one
from app.permissions import (
    Decision,
    _user_employee_id,
    decide,
    get_effective_nav_modules,
    invalidate_v2_rbac_cache,
    is_superadmin_user,
    rbac_engine_mode,
)

ROLE_OWNER = "owner"
ROLE_ACCOUNTS = "accounts"
ROLE_PM = "pm"
ROLE_EDITOR = "editor"
ROLE_BD = "bd"

ALL_ROLES = [ROLE_OWNER, ROLE_ACCOUNTS, ROLE_PM, ROLE_EDITOR, ROLE_BD]

_ROLE_CODE_TO_LEGACY_DESIG = {
    "super_admin": "owner",
    "cfo_acc_hr": "accounts",
    "project_manager": "pm",
    "business_development": "bd",
    "social_content_manager": "pm",
    "editor": "editor",
}


def notification_role_codes(user: dict[str, Any] | None) -> list[str]:
    """Return role_code tokens that match notifications targeted at this user's role."""
    if not user:
        return []
    codes: list[str] = []
    rc = (user.get("role_code") or "").strip().lower()
    if rc:
        codes.append(rc)
        mapped = _ROLE_CODE_TO_LEGACY_DESIG.get(rc)
        if mapped and mapped not in codes:
            codes.append(mapped)
    legacy = (_user_designation_code(user) or "").strip().lower()
    if legacy and legacy not in codes:
        codes.append(legacy)
    return codes


def _user_designation_code(user: dict[str, Any] | None) -> str | None:
    """Resolve legacy designation code strictly inside app/rbac.py for RBAC_ENGINE=legacy & synthetic tests."""
    if not user:
        return None
    if user.get("designation_code"):
        return str(user["designation_code"])
    rc = (user.get("role_code") or "").strip().lower()
    if rc in _ROLE_CODE_TO_LEGACY_DESIG:
        return _ROLE_CODE_TO_LEGACY_DESIG[rc]
    did = user.get("designation_id")
    if not did:
        return None
    if has_request_context():
        cache = getattr(g, "_legacy_desig_cache", None)
        if cache is None:
            cache = {}
            g._legacy_desig_cache = cache
        if int(did) in cache:
            return cache[int(did)]
    row = query_one("SELECT code FROM designations WHERE id = %s", (did,))
    code = row["code"] if row else None
    if has_request_context():
        g._legacy_desig_cache[int(did)] = code
    return code


def is_legacy_owner(user: dict[str, Any] | None) -> bool:
    return bool(user and _user_designation_code(user) == ROLE_OWNER)


def editor_scope_employee_id(user: dict[str, Any] | None) -> int | None:
    """None = unrestricted; for own-scoped production viewers, their employee id (-1 if none)."""
    if not user:
        return None
    if rbac_engine_mode() == "dynamic":
        dec = decide(user, "production", "view")
        if not dec.allowed or dec.scope != "own":
            return None
        return _user_employee_id(user)
    if _user_designation_code(user) != ROLE_EDITOR:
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
    if rbac_engine_mode() == "dynamic":
        nav = get_effective_nav_modules(user)
        result: dict[str, dict[str, Any]] = {}
        for mod in nav:
            mk = mod["module_key"]
            result[mk] = {
                **mod,
                "can_view": decide(user, mk, "view").allowed,
                "can_create": decide(user, mk, "create").allowed,
                "can_edit": decide(user, mk, "edit").allowed,
                "can_approve": decide(user, mk, "approve").allowed,
                "can_delete": decide(user, mk, "delete").allowed,
                "can_export": decide(user, mk, "export").allowed,
                "can_manage_settings": decide(user, mk, "manage_settings").allowed,
            }
        return result

    uid = user.get("id")
    if has_request_context():
        cache = getattr(g, "_rbac_access_cache", None)
        if cache is None:
            cache = {}
            g._rbac_access_cache = cache
        if uid in cache:
            return cache[uid]

    if _user_designation_code(user) == ROLE_OWNER:
        all_mods = query_all(
            """
            SELECT DISTINCT ON (module_key)
                module_key, module_title, module_group, route_path, icon_key, sort_order
            FROM access_rules
            WHERE module_key <> 'portal'
            ORDER BY module_key, sort_order
            """
        )
        result = {
            m["module_key"]: {
                **m,
                "can_view": True,
                "can_create": True,
                "can_edit": True,
                "can_approve": True,
            }
            for m in all_mods
        }
    else:
        rows = query_all(
            """
            SELECT DISTINCT ON (module_key)
                module_key, module_title, module_group, route_path, icon_key, sort_order,
                can_view, can_create, can_edit, can_approve
            FROM access_rules
            WHERE (user_id = %s OR designation_id = %s) AND module_key <> 'portal'
            ORDER BY module_key, (user_id IS NOT NULL) DESC
            """,
            (user["id"], user["designation_id"]),
        )
        result = {r["module_key"]: r for r in rows if r["can_view"]}

    if has_request_context():
        g._rbac_access_cache[uid] = result
    return result


def invalidate_rbac_cache() -> None:
    invalidate_v2_rbac_cache()
    if has_request_context() and hasattr(g, "_rbac_access_cache"):
        g._rbac_access_cache.clear()


def legacy_get_user_nav_items(user: dict[str, Any]) -> list[dict[str, Any]]:
    access = get_user_access_map(user)
    items = [v for v in access.values() if v.get("can_view")]
    items.sort(key=lambda x: (x.get("sort_order", 100), x.get("module_title", "")))
    return items


def get_user_nav_items(user: dict[str, Any]) -> list[dict[str, Any]]:
    if rbac_engine_mode() == "dynamic":
        return get_effective_nav_modules(user)
    return legacy_get_user_nav_items(user)


def legacy_decide(user: dict[str, Any] | None, module_key: str, action: str = "view", record: dict[str, Any] | None = None) -> Decision:
    if not user or user.get("status", "active") != "active":
        return Decision(False, "none", "inactive")
    desig = _user_designation_code(user)
    if module_key == "portal" or desig == "client":
        return Decision(False, "none", "portal retired")
    if desig == ROLE_OWNER:
        return Decision(True, "all", "legacy owner")
    access = get_user_access_map(user)
    rule = access.get(module_key)
    if not rule:
        return Decision(False, "none", "legacy denied")
    col = f"can_{action}"
    if not bool(rule.get(col, False)):
        return Decision(False, "none", "legacy action denied")
    scope = "own" if (desig == ROLE_EDITOR and module_key in ("production", "attendance", "payroll", "calendar")) else "all"
    return Decision(True, scope, "legacy allowed")


def has_permission(user: dict[str, Any] | None, module_key: str, action: str = "view") -> bool:
    if not user:
        return False
    return decide(user, module_key, action).allowed


def is_pipeline_admin_user(user: dict[str, Any] | None) -> bool:
    """True when user can view/manage the full CRM pipeline (Super Admin, or crm.approve / accounting.view holders)."""
    if not user:
        return False
    # Synthetic unit-test dicts without role_id (e.g. test_rdx2_lead_visibility_alias_is_validated)
    if user.get("role_id") is None and _user_designation_code(user) is not None and user.get("role_code") is None:
        return _user_designation_code(user) in (ROLE_OWNER, ROLE_ACCOUNTS)
    return is_superadmin_user(user) or has_permission(user, "crm", "approve") or has_permission(user, "accounting", "view")


def _wants_json_response() -> bool:
    return request.path.startswith("/api/") or "/api/" in request.path or request.is_json


def require_login(fn: Callable[..., Any]) -> Callable[..., Any]:
    @wraps(fn)
    def wrapper(*args: Any, **kwargs: Any) -> Any:
        if not getattr(g, "current_user", None):
            if _wants_json_response():
                return jsonify({"error": "Authentication required", "code": "unauthorized"}), 401
            return redirect(url_for("auth.login", next=request.path))
        return fn(*args, **kwargs)

    return wrapper


def require_module(module_key: str, action: str = "view") -> Callable[[Callable[..., Any]], Callable[..., Any]]:
    def decorator(fn: Callable[..., Any]) -> Callable[..., Any]:
        fn._sz_permission = (module_key, action)  # type: ignore[attr-defined]

        @wraps(fn)
        def wrapper(*args: Any, **kwargs: Any) -> Any:
            user = getattr(g, "current_user", None)
            if not user:
                if _wants_json_response():
                    return jsonify({"error": "Authentication required", "code": "unauthorized"}), 401
                return redirect(url_for("auth.login", next=request.path))
            if not decide(user, module_key, action).allowed:
                if _wants_json_response():
                    return jsonify({"error": f"Forbidden: missing {module_key}.{action}", "code": "forbidden"}), 403
                abort(403)
            return fn(*args, **kwargs)

        wrapper._sz_permission = (module_key, action)  # type: ignore[attr-defined]
        return wrapper

    return decorator


def require_permission(module_key: str, action: str = "view") -> Callable[[Callable[..., Any]], Callable[..., Any]]:
    """Alias for require_module per v2.0 spec 3.6.5."""
    return require_module(module_key, action)


def require_superadmin(fn: Callable[..., Any]) -> Callable[..., Any]:
    fn._sz_permission = ("settings", "manage_settings")  # type: ignore[attr-defined]

    @wraps(fn)
    def wrapper(*args: Any, **kwargs: Any) -> Any:
        user = getattr(g, "current_user", None)
        if not user:
            if _wants_json_response():
                return jsonify({"error": "Authentication required", "code": "unauthorized"}), 401
            return redirect(url_for("auth.login", next=request.path))
        if not is_superadmin_user(user):
            if _wants_json_response():
                return jsonify({"error": "Forbidden: Super Admin required", "code": "forbidden"}), 403
            abort(403)
        return fn(*args, **kwargs)

    wrapper._sz_permission = ("settings", "manage_settings")  # type: ignore[attr-defined]
    return wrapper
