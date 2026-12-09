"""Dedicated Unified Settings Hub (/settings) covering Org, Modules, Custom Fields, Security & Backup Export."""
from __future__ import annotations

import json
from urllib.parse import urlparse

from flask import Blueprint, Response, abort, g, jsonify, render_template, request
from psycopg import errors as pg_errors
from psycopg.types.json import Jsonb

from app.audit import log_audit
from app.auth import require_recent_auth
from app.board_v3 import load_board_reference_data
from app.db import db_cursor, query_all, query_one
from app.permissions import (
    archive_role,
    assign_user_role,
    create_role,
    replace_role_permissions,
    set_user_overrides,
)
from app.quick_wins import quick_wins_enabled, require_quick_wins
from app.rbac import has_permission, is_superadmin_user, require_login, require_module, require_superadmin
from app.safe_input import bounded_int
from app.settings_engine import (
    MODULE_DEFAULTS,
    can_read_module_settings,
    get_module_settings,
    validate_system_setting,
)
from app.site_urls import app_base_url, public_site_host
from app.utils import get_json_object, today_dhaka, utc_now

settings_hub_bp = Blueprint("settings_hub", __name__)

def _default_domains() -> tuple[str, str]:
    """Organisation-profile domain defaults come from APP_BASE_URL / PUBLIC_SITE_URL, never from a hard-coded domain."""
    return public_site_host().removeprefix("www."), (urlparse(app_base_url()).hostname or "localhost").lower()


def _require_settings_access():
    user = getattr(g, "current_user", None)
    if not user or not (
        is_superadmin_user(user)
        or has_permission(user, "settings", "view")
        or has_permission(user, "admin", "view")
    ):
        abort(403, description="Settings Hub requires admin access.")
    return user


@settings_hub_bp.route("/settings")
@require_login
def settings_home():
    user = _require_settings_access()
    tab = (request.args.get("tab") or "org").strip().lower()
    module_focus = (request.args.get("module") or "").strip().lower()
    if tab in MODULE_DEFAULTS:
        module_focus = tab
        tab = "modules"

    sys_rows = query_all("SELECT key, value_json, description, updated_at FROM system_settings ORDER BY key")
    sys_map = {r["key"]: r["value_json"] for r in sys_rows}

    default_primary, default_app = _default_domains()
    org_profile = sys_map.get("organization_profile") or {
        "company_name": "StoryZenic Digital",
        "legal_address": "Dhaka, Bangladesh",
        "primary_domain": default_primary,
        "app_domain": default_app,
        "timezone": "Asia/Dhaka",
        "functional_currency": "BDT",
        "reporting_currency": "USD",
        "invoice_footer": "Thank you for creating with StoryZenic Digital · Wise / Payoneer / Bank",
    }

    module_configs = {mk: get_module_settings(mk) for mk in MODULE_DEFAULTS.keys() if can_read_module_settings(user, mk)}
    custom_fields = query_all(
        "SELECT * FROM custom_field_definitions ORDER BY entity_type, sort_order, id"
    )
    devices = query_all("SELECT name, status, last_sync_at FROM devices ORDER BY id")
    recent_audit = (
        query_all("SELECT id, actor_email, action, entity_type, source, created_at FROM audit_log ORDER BY id DESC LIMIT 20")
        if has_permission(user, "audit", "view")
        else []
    )
    approvals_pending = (query_one("SELECT COUNT(*) AS c FROM approvals WHERE status = 'pending'") or {}).get("c", 0)
    db_ok = bool((query_one("SELECT 1 AS ok") or {}).get("ok") == 1)
    from app.policy import get_current_policy, list_policy_versions

    hr_policy_current = get_current_policy()
    hr_policy_versions = list_policy_versions()
    attendance_channels = query_all(
        "SELECT id, channel_key, display_name, role, priority, trust_level, health_status, is_enabled FROM attendance_channels ORDER BY priority"
    )
    v3 = quick_wins_enabled()
    hr_pending_approvals = _pending_hr_policy_approvals(user) if v3 else []
    if v3 and has_permission(user, "crm", "manage_settings"):
        v3_roles = query_all("SELECT code, name FROM roles WHERE archived_at IS NULL ORDER BY name")
        v3_staff_users = query_all(
            "SELECT id, full_name FROM users WHERE status = 'active' AND client_id IS NULL ORDER BY full_name"
        )
    else:
        v3_roles = []
        v3_staff_users = []

    v3_refs = load_board_reference_data(active_only=False)
    return render_template(
        "settings.html",
        active_tab=tab,
        module_focus=module_focus,
        org_profile=org_profile,
        sys_map=sys_map,
        module_configs=module_configs,
        custom_fields=custom_fields,
        devices=devices,
        recent_audit=recent_audit,
        approvals_pending=approvals_pending,
        db_ok=db_ok,
        is_owner=is_superadmin_user(user),
        hr_policy_current=hr_policy_current,
        hr_policy_versions=hr_policy_versions,
        attendance_channels=attendance_channels,
        today_dhaka_iso=today_dhaka().isoformat() if v3 else "",
        hr_pending_approvals=hr_pending_approvals,
        v3_roles=v3_roles,
        v3_staff_users=v3_staff_users,
        **v3_refs,
    )


@settings_hub_bp.route("/settings/api/organization", methods=["POST"])
@require_login
def api_save_organization():
    user = _require_settings_access()
    if not has_permission(user, "admin", "edit"):
        return jsonify({"error": "admin.edit permission required"}), 403
    data = get_json_object()

    def text(key: str, default: str) -> str:
        raw = data.get(key)
        if raw is not None and not isinstance(raw, str):
            raise ValueError(f"{key} must be a string")
        return (raw or default).strip()

    default_primary, default_app = _default_domains()
    try:
        payload = validate_system_setting(
            "organization_profile",
            {
                "company_name": text("company_name", "StoryZenic Digital"),
                "legal_address": text("legal_address", "Dhaka, Bangladesh"),
                "primary_domain": text("primary_domain", default_primary),
                "app_domain": text("app_domain", default_app),
                "timezone": text("timezone", "Asia/Dhaka"),
                "functional_currency": text("functional_currency", "BDT"),
                "reporting_currency": text("reporting_currency", "USD"),
                "invoice_footer": text("invoice_footer", ""),
            },
        )
    except ValueError as exc:
        return jsonify({"error": str(exc)}), 400
    with db_cursor(commit=True) as cur:
        cur.execute("SELECT value_json FROM system_settings WHERE key = 'organization_profile' FOR UPDATE")
        old = cur.fetchone()
        cur.execute(
            """
            INSERT INTO system_settings (key, value_json, description, updated_by, updated_at)
            VALUES ('organization_profile', %s, 'Organization branding & legal details', %s, %s)
            ON CONFLICT (key) DO UPDATE SET
                value_json = EXCLUDED.value_json,
                updated_by = EXCLUDED.updated_by,
                updated_at = EXCLUDED.updated_at
            """,
            (Jsonb(payload), user["id"], utc_now()),
        )
        log_audit(
            "organization_settings_updated",
            "system_setting",
            "organization_profile",
            old_data=old["value_json"] if old else None,
            new_data=payload,
            cur=cur,
        )
    return jsonify({"ok": True, "organization_profile": payload})


@settings_hub_bp.route("/settings/export.json")
@require_login
def settings_export_json():
    user = _require_settings_access()
    if not is_superadmin_user(user):
        abort(403, description="Only Super Admin can export workspace configuration snapshots.")
    snapshot = {
        "exported_at_utc": utc_now().isoformat(),
        "system_settings": [dict(r) for r in query_all("SELECT key, value_json, description FROM system_settings ORDER BY key")],
        "module_settings": [dict(r) for r in query_all("SELECT module_key, setting_key, value_json FROM module_settings ORDER BY module_key, setting_key")],
        "custom_field_definitions": [dict(r) for r in query_all("SELECT entity_type, field_key, label, field_type, options_json, is_required, is_active FROM custom_field_definitions ORDER BY id")],
        "counts": {
            "clients": (query_one("SELECT COUNT(*) AS c FROM clients") or {}).get("c", 0),
            "contracts": (query_one("SELECT COUNT(*) AS c FROM contracts") or {}).get("c", 0),
            "deliverables": (query_one("SELECT COUNT(*) AS c FROM deliverables") or {}).get("c", 0),
            "invoices": (query_one("SELECT COUNT(*) AS c FROM invoices") or {}).get("c", 0),
            "calendar_events": (query_one("SELECT COUNT(*) AS c FROM calendar_events") or {}).get("c", 0),
        },
    }
    log_audit("settings_snapshot_exported", "system", 0)
    return Response(
        json.dumps(snapshot, indent=2, default=str),
        mimetype="application/json",
        headers={"Content-Disposition": "attachment; filename=storyzenic-config-snapshot.json"},
    )


@settings_hub_bp.route("/settings/roles")
@require_superadmin
def settings_roles_page():
    roles = query_all(
        """
        SELECT r.*,
               (SELECT COUNT(*) FROM users u WHERE u.role_id = r.id AND u.status = 'active') AS active_user_count
        FROM roles r
        ORDER BY r.is_superadmin DESC, r.is_system DESC, r.id ASC
        """
    )
    modules = query_all("SELECT * FROM app_modules ORDER BY sort_order ASC, module_key ASC")
    perms = query_all("SELECT role_id, module_key, action, data_scope FROM role_permissions ORDER BY role_id, module_key, action")
    users = query_all(
        """
        SELECT u.id, u.full_name, u.email, u.role_id, u.status, r.name AS role_name, r.code AS role_code
        FROM users u
        LEFT JOIN roles r ON r.id = u.role_id
        WHERE u.status = 'active'
        ORDER BY u.full_name
        """
    )
    overrides = query_all("SELECT * FROM user_permission_overrides ORDER BY user_id, module_key, action")
    return render_template(
        "settings_roles.html",
        roles=roles,
        modules=modules,
        perms=perms,
        users=users,
        overrides=overrides,
    )


@settings_hub_bp.route("/settings/api/roles", methods=["POST"])
@require_superadmin
@require_recent_auth
def api_create_role():
    data = get_json_object()
    allowed = {"code", "name", "description", "requires_mfa", "is_superadmin", "clone_from_role_id"}
    unknown = sorted(set(data.keys()) - allowed)
    if unknown:
        return jsonify({"error": f"Unknown fields: {', '.join(unknown)}", "code": "unknown_fields"}), 400
    clone_id = bounded_int(data.get("clone_from_role_id"), 1, 2_147_483_647, default=None) if data.get("clone_from_role_id") else None
    try:
        role = create_role(
            code=str(data.get("code") or ""),
            name=str(data.get("name") or ""),
            description=str(data.get("description") or ""),
            requires_mfa=bool(data.get("requires_mfa", False)),
            is_superadmin=bool(data.get("is_superadmin", False)),
            clone_from_role_id=clone_id,
            actor=g.current_user,
        )
    except PermissionError as exc:
        return jsonify({"error": str(exc), "code": "forbidden"}), 403
    except ValueError as exc:
        return jsonify({"error": str(exc), "code": "validation_error"}), 400
    except pg_errors.UniqueViolation:
        return jsonify({"error": "Role code or name already exists", "code": "conflict"}), 409
    return jsonify({"ok": True, "role": role}), 201


@settings_hub_bp.route("/settings/api/roles/<int:role_id>/permissions", methods=["PUT"])
@require_superadmin
@require_recent_auth
def api_replace_role_permissions(role_id: int):
    data = get_json_object()
    allowed = {"grants", "confirm_sensitive"}
    unknown = sorted(set(data.keys()) - allowed)
    if unknown:
        return jsonify({"error": f"Unknown fields: {', '.join(unknown)}", "code": "unknown_fields"}), 400
    grants = data.get("grants")
    if not isinstance(grants, list):
        return jsonify({"error": "grants must be a list", "code": "validation_error"}), 400
    try:
        res = replace_role_permissions(
            role_id,
            grants,
            actor=g.current_user,
            confirm_sensitive=bool(data.get("confirm_sensitive", False)),
        )
    except PermissionError as exc:
        return jsonify({"error": str(exc), "code": "forbidden"}), 403
    except LookupError as exc:
        return jsonify({"error": str(exc), "code": "not_found"}), 404
    except ValueError as exc:
        return jsonify({"error": str(exc), "code": "confirmation_required" if "Confirmation required" in str(exc) else "validation_error"}), 400
    return jsonify({"ok": True, **res})


@settings_hub_bp.route("/settings/api/roles/<int:role_id>/archive", methods=["POST"])
@require_superadmin
@require_recent_auth
def api_archive_role(role_id: int):
    try:
        updated = archive_role(role_id, actor=g.current_user)
    except PermissionError as exc:
        return jsonify({"error": str(exc), "code": "forbidden"}), 403
    except LookupError as exc:
        return jsonify({"error": str(exc), "code": "not_found"}), 404
    except (RuntimeError, pg_errors.RaiseException) as exc:
        return jsonify({"error": str(exc).splitlines()[0], "code": "conflict"}), 409
    except ValueError as exc:
        return jsonify({"error": str(exc), "code": "validation_error"}), 400
    return jsonify({"ok": True, "role": updated})


@settings_hub_bp.route("/settings/api/roles/<int:role_id>/preview", methods=["GET"])
@require_superadmin
def api_preview_role(role_id: int):
    role = query_one("SELECT * FROM roles WHERE id = %s", (role_id,))
    if not role:
        return jsonify({"error": "Role not found", "code": "not_found"}), 404
    if role.get("is_superadmin"):
        nav = query_all("SELECT module_key, title, nav_group, route_path, icon_key FROM app_modules ORDER BY sort_order ASC")
        grants = [{"module_key": m["module_key"], "action": "all", "data_scope": "all"} for m in nav]
    else:
        grants = query_all("SELECT module_key, action, data_scope FROM role_permissions WHERE role_id = %s ORDER BY module_key, action", (role_id,))
        view_keys = {g_row["module_key"] for g_row in grants if g_row["action"] == "view"}
        nav = query_all("SELECT module_key, title, nav_group, route_path, icon_key FROM app_modules WHERE module_key = ANY(%s) ORDER BY sort_order ASC", (list(view_keys) or [""],))
    return jsonify({"ok": True, "role": role, "nav": nav, "grants": grants})


@settings_hub_bp.route("/settings/api/users/<int:user_id>/role", methods=["PUT"])
@require_superadmin
@require_recent_auth
def api_assign_user_role(user_id: int):
    data = get_json_object()
    role_id = bounded_int(data.get("role_id"), 1, 2_147_483_647, default=None)
    if role_id is None:
        return jsonify({"error": "role_id is required", "code": "validation_error"}), 400
    try:
        updated = assign_user_role(user_id, role_id, actor=g.current_user)
    except PermissionError as exc:
        return jsonify({"error": str(exc), "code": "forbidden"}), 403
    except LookupError as exc:
        return jsonify({"error": str(exc), "code": "not_found"}), 404
    except (pg_errors.RaiseException, pg_errors.CheckViolation) as exc:
        return jsonify({"error": str(exc).splitlines()[0], "code": "conflict"}), 409
    except ValueError as exc:
        return jsonify({"error": str(exc), "code": "validation_error"}), 400
    return jsonify({"ok": True, "user": updated})


@settings_hub_bp.route("/settings/api/users/<int:user_id>/overrides", methods=["PUT"])
@require_superadmin
@require_recent_auth
def api_set_user_overrides(user_id: int):
    data = get_json_object()
    overrides = data.get("overrides")
    if not isinstance(overrides, list):
        return jsonify({"error": "overrides must be a list", "code": "validation_error"}), 400
    try:
        res = set_user_overrides(user_id, overrides, actor=g.current_user)
    except PermissionError as exc:
        return jsonify({"error": str(exc), "code": "forbidden"}), 403
    except LookupError as exc:
        return jsonify({"error": str(exc), "code": "not_found"}), 404
    except ValueError as exc:
        return jsonify({"error": str(exc), "code": "validation_error"}), 400
    return jsonify({"ok": True, **res})


@settings_hub_bp.route("/settings/api/hr/policy-versions/simulate", methods=["POST"])
@require_module("payroll", "manage_settings")
def api_simulate_hr_policy():
    """Dry-run an HR policy draft against a past month inside a rolled-back savepoint (Section 4.2.12)."""
    from app.policy import simulate_policy_change

    data = get_json_object()
    month_key = str(data.get("month_key") or "").strip()
    policy_json = data.get("policy_json")
    if not isinstance(policy_json, dict):
        return jsonify({"error": "policy_json object is required", "code": "validation_error"}), 400
    eff = None
    if data.get("effective_from"):
        from datetime import date as _date

        try:
            eff = _date.fromisoformat(str(data["effective_from"]))
        except ValueError:
            return jsonify({"error": "Invalid effective_from date", "code": "validation_error"}), 400
    try:
        sim = simulate_policy_change(month_key, policy_json, effective_from=eff)
    except ValueError as exc:
        return jsonify({"error": str(exc), "code": "validation_error"}), 400
    return jsonify({"ok": True, "simulation": sim})


@settings_hub_bp.route("/settings/api/hr/policy-versions", methods=["GET"])
@require_module("payroll", "view")
def api_hr_policy_versions():
    from app.policy import list_policy_versions

    return jsonify({"ok": True, "versions": list_policy_versions()})


@settings_hub_bp.route("/settings/api/hr/policy-versions", methods=["POST"])
@require_module("payroll", "manage_settings")
@require_recent_auth
def api_create_hr_policy_approval():
    """Bundle hr.* changes + effective_from + simulation diff into one dual-control approval (202)."""
    from datetime import date as _date
    from app.approvals import PendingApprovalConflict
    from app.policy import create_hr_policy_approval

    data = get_json_object()
    allowed = {"effective_from", "policy_json", "reason", "simulation_month"}
    unknown = sorted(set(data.keys()) - allowed)
    if unknown:
        return jsonify({"error": f"Unknown fields: {', '.join(unknown)}", "code": "unknown_fields"}), 400
    try:
        eff = _date.fromisoformat(str(data.get("effective_from") or ""))
    except ValueError:
        return jsonify({"error": "Valid effective_from (YYYY-MM-DD) is required", "code": "validation_error"}), 400
    policy_json = data.get("policy_json")
    if not isinstance(policy_json, dict):
        return jsonify({"error": "policy_json object is required", "code": "validation_error"}), 400
    try:
        aid, payload = create_hr_policy_approval(
            policy_json,
            eff,
            str(data.get("reason") or ""),
            g.current_user["id"],
            simulation_month=str(data.get("simulation_month") or "").strip() or None,
        )
    except PendingApprovalConflict as exc:
        return jsonify({"error": str(exc), "code": "conflict", "pending_approval_id": exc.approval_id}), 409
    except ValueError as exc:
        return jsonify({"error": str(exc), "code": "validation_error"}), 400
    return jsonify({"ok": True, "pending_approval": True, "approval_id": aid, "diff": payload["diff"], "simulation": payload["simulation"]}), 202


# ---------------------------------------------------------------------------
# ERP v3 Phase 0: HR rule values as plain fields (QUICK_WINS_V3=on). Each submit becomes a new effective-dated HR
# policy version through the existing dual-control hr_policy_version approval (HTTP 202 for every caller).
# ---------------------------------------------------------------------------
HR_RULE_FIELDS = {
    "late_grace_minutes": ("late", "grace_minutes"),
    "friday_lunch_bdt": ("off_day", "lunch_amount_bdt"),
}
HR_GRACE_MIN, HR_GRACE_MAX = 15, 20
HR_LUNCH_MAX_BDT = 10000


def _hr_rule_values(policy: dict) -> dict:
    return {name: (policy.get(sec) or {}).get(key) for name, (sec, key) in HR_RULE_FIELDS.items()}


def _pending_hr_policy_approvals(user: dict) -> list[dict]:
    if not has_permission(user, "payroll", "manage_settings"):
        return []
    rows = query_all(
        """
        SELECT id, payload_json, created_at, creator_id FROM approvals
        WHERE entity_type = 'hr_policy_version' AND status = 'pending'
        ORDER BY id DESC LIMIT 10
        """
    )
    return [
        {
            "approval_id": p["id"],
            "effective_from": (p["payload_json"] or {}).get("effective_from"),
            "diff": (p["payload_json"] or {}).get("diff", []),
            "created_at": p["created_at"].isoformat() if p.get("created_at") else None,
        }
        for p in rows
    ]


@settings_hub_bp.route("/settings/api/hr/rule-values", methods=["GET"])
@require_module("payroll", "view")
@require_quick_wins
def api_hr_rule_values():
    from app.policy import get_current_policy

    current = get_current_policy()
    return jsonify({
        "ok": True,
        "values": _hr_rule_values(current["policy"]),
        "effective_from": current["effective_from"].isoformat(),
        "policy_version_id": current["id"],
        "fields": {
            "late_grace_minutes": {"label": "Late grace, minutes", "min": HR_GRACE_MIN, "max": HR_GRACE_MAX, "type": "integer"},
            "friday_lunch_bdt": {"label": "Friday lunch, BDT", "min": 0, "max": HR_LUNCH_MAX_BDT, "type": "money"},
        },
        "pending": _pending_hr_policy_approvals(g.current_user),
    })


@settings_hub_bp.route("/settings/api/hr/rule-values", methods=["POST"])
@require_module("payroll", "manage_settings")
@require_quick_wins
@require_recent_auth
def api_submit_hr_rule_values():
    """Plain-field form: late grace (15 to 20 minutes) and Friday lunch (BDT, 0 or more). Unsent fields keep their value."""
    import copy
    from datetime import date as _date
    from decimal import Decimal, InvalidOperation

    from app.approvals import PendingApprovalConflict
    from app.policy import create_hr_policy_approval, get_current_policy
    from app.utils import today_dhaka

    data = get_json_object()
    allowed = set(HR_RULE_FIELDS) | {"effective_from", "reason"}
    unknown = sorted(set(data) - allowed)
    if unknown:
        return jsonify({"error": f"Unknown fields: {', '.join(unknown)}", "code": "unknown_fields", "fields": unknown}), 400
    if not any(k in data for k in HR_RULE_FIELDS):
        return jsonify({"error": "Send late_grace_minutes and/or friday_lunch_bdt", "code": "no_changes"}), 400
    errors: dict[str, str] = {}
    grace = None
    if "late_grace_minutes" in data:
        raw = data["late_grace_minutes"]
        if isinstance(raw, bool) or not isinstance(raw, (int, str)) or not str(raw).strip().isdigit():
            errors["late_grace_minutes"] = f"must be a whole number from {HR_GRACE_MIN} to {HR_GRACE_MAX}"
        else:
            grace = int(str(raw).strip())
            if not HR_GRACE_MIN <= grace <= HR_GRACE_MAX:
                errors["late_grace_minutes"] = f"must be a whole number from {HR_GRACE_MIN} to {HR_GRACE_MAX}"
    lunch = None
    if "friday_lunch_bdt" in data:
        raw = data["friday_lunch_bdt"]
        try:
            if isinstance(raw, bool) or not isinstance(raw, (int, float, str)):
                raise InvalidOperation
            lunch = Decimal(str(raw).strip())
            if not lunch.is_finite() or lunch < 0 or lunch > HR_LUNCH_MAX_BDT:
                raise InvalidOperation
        except (InvalidOperation, ValueError):
            errors["friday_lunch_bdt"] = f"must be an amount from 0 to {HR_LUNCH_MAX_BDT}"
    if data.get("effective_from") not in (None, ""):
        try:
            eff = _date.fromisoformat(str(data["effective_from"]))
        except ValueError:
            errors["effective_from"] = "must be YYYY-MM-DD"
    else:
        eff = today_dhaka()
    if errors:
        return jsonify({"error": "Some fields are invalid", "code": "validation_error", "fields": errors}), 400

    proposed = copy.deepcopy(get_current_policy(eff)["policy"])
    if grace is not None:
        proposed["late"]["grace_minutes"] = grace
    if lunch is not None:
        proposed["off_day"]["lunch_amount_bdt"] = f"{lunch.quantize(Decimal('0.01'))}"
    try:
        aid, payload = create_hr_policy_approval(proposed, eff, str(data.get("reason") or ""), g.current_user["id"])
    except PendingApprovalConflict as exc:
        return jsonify({"error": str(exc), "code": "conflict", "pending_approval_id": exc.approval_id}), 409
    except ValueError as exc:
        return jsonify({"error": str(exc), "code": "validation_error"}), 400
    return jsonify({
        "ok": True,
        "pending_approval": True,
        "approval_id": aid,
        "effective_from": eff.isoformat(),
        "diff": payload["diff"],
    }), 202
