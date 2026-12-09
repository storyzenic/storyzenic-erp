"""Dynamic Module Settings & Custom Fields API blueprint."""
from __future__ import annotations

from decimal import Decimal, InvalidOperation
import re

from flask import Blueprint, g, jsonify, request

from app.approvals import create_approval_request
from app.audit import log_audit
from app.board_v3 import load_board_reference_data
from app.db import db_cursor, query_all, query_one
from app.edit_framework import jsonable
from app.entity_access import can_access_entity
from app.rbac import has_permission, is_superadmin_user, require_login, require_module
from app.safe_input import bounded_int, clean_text
from app.settings_engine import (
    MODULE_DEFAULTS,
    can_read_module_settings,
    VALID_CUSTOM_FIELD_ENTITIES,
    get_custom_fields,
    get_custom_values,
    get_module_settings,
    save_custom_values,
    save_module_settings,
    split_financial_settings,
    toggle_custom_field,
    upsert_custom_field,
    validate_module_settings,
)
from app.utils import get_json_object

settings_bp = Blueprint("settings_api", __name__)


def _can_modify_module_settings(user: dict, module_key: str) -> bool:
    eff_mod = "payroll" if module_key == "hr" else module_key
    return is_superadmin_user(user) or has_permission(user, eff_mod, "approve") or has_permission(user, eff_mod, "manage_settings")


@settings_bp.route("/settings/api/<module_key>", methods=["GET", "POST"])
@require_login
def api_module_settings(module_key: str):
    if module_key not in MODULE_DEFAULTS:
        return jsonify({"error": f"Unknown module_key: {module_key}"}), 404
    user = g.current_user
    if request.method == "GET":
        if not can_read_module_settings(user, module_key):
            return jsonify({"error": "Forbidden"}), 403
        entity_map = {"crm": "lead", "clients": "client", "contracts": "contract", "projects": "project", "production": "deliverable", "assets": "asset", "helpdesk": "ticket"}
        req_etype = (request.args.get("entity_type") or "").strip()
        etype = req_etype if req_etype in ("lead", "client", "contract", "project", "deliverable", "asset", "ticket") else entity_map.get(module_key)
        return jsonify({
            "ok": True,
            "module_key": module_key,
            "settings": get_module_settings(module_key),
            "custom_fields": get_custom_fields(etype) if etype else [],
        })

    if not _can_modify_module_settings(user, module_key):
        return jsonify({"error": f"Forbidden: Owner or {module_key}.approve permission required to modify these settings"}), 403
    data = get_json_object()
    updates = data.get("settings") if isinstance(data.get("settings"), dict) else data
    try:
        validated = validate_module_settings(module_key, updates)
    except ValueError as exc:
        return jsonify({"error": str(exc)}), 400
    immediate, financial = split_financial_settings(module_key, validated)
    pending_id = None
    if financial:
        pending_id = create_approval_request(
            entity_type="module_settings",
            entity_id=None,
            action_type="setting_change",
            payload={"module_key": module_key, "settings": financial},
            reason=f"Financial setting change: {module_key}.{', '.join(sorted(financial))}",
            creator_id=user["id"],
        )
    if immediate:
        save_module_settings(module_key, immediate, user["id"])
    body = {"ok": True, "module_key": module_key, "settings": get_module_settings(module_key)}
    if pending_id is not None:
        body["pending_approval_id"] = pending_id
        body["pending_settings"] = sorted(financial)
        return jsonify(body), 202
    return jsonify(body)


@settings_bp.route("/settings/api/custom-fields", methods=["GET", "POST"])
@require_login
def api_custom_fields():
    user = g.current_user
    if request.method == "GET":
        etype = (request.args.get("entity_type") or "lead").strip()
        if etype not in VALID_CUSTOM_FIELD_ENTITIES:
            return jsonify({"error": f"Unsupported entity_type: {etype}"}), 400
        return jsonify({"ok": True, "fields": get_custom_fields(etype)})

    if not has_permission(user, "admin", "create"):
        return jsonify({"error": "Forbidden"}), 403
    data = get_json_object()
    etype = str(data.get("entity_type") or "").strip()
    label = str(data.get("label") or "").strip()
    if etype not in VALID_CUSTOM_FIELD_ENTITIES or not label:
        return jsonify({"error": "Valid entity_type and label required"}), 400
    fkey = re.sub(r"[^a-z0-9_]", "_", str(data.get("field_key") or label).lower()).strip("_")[:60]
    ftype = str(data.get("field_type") or "text").strip().lower()
    if ftype not in ("text", "number", "select", "date", "boolean", "url", "user", "record_ref"):
        return jsonify({"error": f"Invalid field_type '{ftype}'"}), 400
    ref_kind = str(data.get("ref_entity_kind") or "").strip().lower() or None
    try:
        fld = upsert_custom_field(
            entity_type=etype,
            field_key=fkey,
            label=label,
            field_type=ftype,
            options_json=data.get("options_json") or [],
            is_required=bool(data.get("is_required", False)),
            ref_entity_kind=ref_kind,
        )
    except ValueError as exc:
        return jsonify({"error": str(exc)}), 400
    return jsonify({"ok": True, "field": fld}), 201


@settings_bp.route("/settings/api/custom-fields/<int:field_id>/toggle", methods=["POST"])
@require_login
def api_toggle_custom_field(field_id: int):
    if not has_permission(g.current_user, "admin", "create"):
        return jsonify({"error": "Forbidden"}), 403
    updated = toggle_custom_field(field_id)
    if not updated:
        return jsonify({"error": "Field not found"}), 404
    return jsonify({"ok": True, "field": updated})


_ENTITY_MODULE_MAP = {
    "lead": "crm",
    "organization": "crm",
    "person": "crm",
    "client": "clients",
    "contract": "clients",
    "project": "production",
    "deliverable": "production",
    "internal_task": "production",
    "asset": "assets",
    "ticket": "helpdesk",
    "employee": "people",
}

_ENTITY_EXISTS_SQL = {
    "lead": "SELECT id FROM leads WHERE id = %s",
    "organization": "SELECT id FROM organizations WHERE id = %s",
    "person": "SELECT id FROM crm_people WHERE id = %s",
    "client": "SELECT id FROM clients WHERE id = %s",
    "contract": "SELECT id FROM contracts WHERE id = %s",
    "project": "SELECT id FROM projects WHERE id = %s",
    "deliverable": "SELECT id FROM deliverables WHERE id = %s",
    "internal_task": "SELECT id FROM internal_tasks WHERE id = %s",
    "asset": "SELECT id FROM hardware_assets WHERE id = %s",
    "ticket": "SELECT id FROM support_tickets WHERE id = %s",
    "employee": "SELECT id FROM employees WHERE id = %s",
}

def entity_access(user: dict, entity_type: str, entity_id: int) -> str:
    """Return 'ok', 'missing' or 'forbidden' for a custom-field target row (editors only reach their own work)."""
    if not query_one(_ENTITY_EXISTS_SQL[entity_type], (entity_id,)):
        return "missing"
    if not can_access_entity(user, entity_type, entity_id):
        return "forbidden"
    return "ok"


@settings_bp.route("/settings/api/custom-fields/<entity_type>/<int:entity_id>", methods=["GET", "POST"])
@require_login
def api_entity_custom_values(entity_type: str, entity_id: int):
    mod = _ENTITY_MODULE_MAP.get(entity_type)
    if not mod:
        return jsonify({"error": f"Unsupported entity_type: {entity_type}"}), 400
    user = g.current_user
    action = "view" if request.method == "GET" else "edit"
    if not is_superadmin_user(user) and not has_permission(user, mod, action):
        return jsonify({"error": f"Forbidden: {mod}.{action} permission required"}), 403
    access = entity_access(user, entity_type, entity_id)
    if access == "missing":
        return jsonify({"error": f"{entity_type} #{entity_id} not found"}), 404
    if access == "forbidden":
        return jsonify({"error": "Forbidden: record is not assigned to you"}), 403
    if request.method == "GET":
        return jsonify({"ok": True, "fields": get_custom_fields(entity_type), "values": get_custom_values(entity_type, entity_id)})
    data = get_json_object()
    values = data.get("values") if isinstance(data.get("values"), dict) else data
    try:
        vals = save_custom_values(entity_type, entity_id, values)
    except ValueError as exc:
        return jsonify({"error": str(exc)}), 400
    return jsonify({"ok": True, "values": vals})


# ---------------------------------------------------------------------------
# ERP v3 Phase 1: Work statuses, work types & subtask types settings endpoints
# ---------------------------------------------------------------------------

_WORK_HEX_RE = re.compile(r"^#[0-9A-Fa-f]{6}$")


@settings_bp.route("/settings/api/work-config", methods=["GET"])
@require_module("production", "view")
def api_get_work_config():
    refs = load_board_reference_data(active_only=False)
    rules = query_all("SELECT role_code, from_status, to_status FROM status_transition_rules ORDER BY role_code, from_status, to_status")
    return jsonify({"ok": True, **refs, "transition_rules": rules})


@settings_bp.route("/settings/api/work-statuses/<key>", methods=["PATCH"])
@require_module("production", "manage_settings")
def api_update_work_status(key: str):
    row = query_one("SELECT * FROM work_statuses WHERE key = %s", (key,))
    if not row:
        return jsonify({"error": "Work status not found"}), 404
    data = get_json_object()
    label = clean_text(data["label"], 60, keep_newlines=False) if "label" in data else row["label"]
    if not label:
        return jsonify({"error": "label must not be empty"}), 400
    c_dark = str(data.get("color_dark") or row["color_dark"]).strip()
    c_light = str(data.get("color_light") or row["color_light"]).strip()
    if not (_WORK_HEX_RE.fullmatch(c_dark) and _WORK_HEX_RE.fullmatch(c_light)):
        return jsonify({"error": "color_dark and color_light must be 6-digit hex colors"}), 400
    sort_order = bounded_int(data["sort_order"], 0, 10000) if "sort_order" in data and data["sort_order"] is not None else row["sort_order"]
    is_active = bool(data["is_active"]) if "is_active" in data else bool(row["is_active"])

    with db_cursor(commit=True) as cur:
        cur.execute(
            """
            UPDATE work_statuses
            SET label = %s, color_dark = %s, color_light = %s, sort_order = %s, is_active = %s, updated_at = NOW()
            WHERE key = %s
            RETURNING *
            """,
            (label, c_dark, c_light, sort_order, is_active, key),
        )
        updated = cur.fetchone()
        log_audit("work_status_updated", "work_status", key, old_data=jsonable(row), new_data=jsonable(updated), cur=cur)
    return jsonify({"ok": True, "work_status": updated})


@settings_bp.route("/settings/api/work-types/<key>", methods=["PATCH"])
@require_module("production", "manage_settings")
def api_update_work_type(key: str):
    row = query_one("SELECT * FROM work_types WHERE key = %s", (key,))
    if not row:
        return jsonify({"error": "Work type not found"}), 404
    data = get_json_object()
    label = clean_text(data["label"], 80, keep_newlines=False) if "label" in data else row["label"]
    if not label:
        return jsonify({"error": "label must not be empty"}), 400
    est_min = bounded_int(data["default_estimate_minutes"], 0, 100_000) if ("default_estimate_minutes" in data and data["default_estimate_minutes"] is not None) else (None if "default_estimate_minutes" in data else row.get("default_estimate_minutes"))
    sla_hrs = bounded_int(data["default_sla_hours"], 1, 24 * 365) if ("default_sla_hours" in data and data["default_sla_hours"] is not None) else (None if "default_sla_hours" in data else row.get("default_sla_hours"))
    tpl_id = bounded_int(data["checklist_template_id"], 1, 2**31 - 1) if ("checklist_template_id" in data and data["checklist_template_id"] is not None) else (None if "checklist_template_id" in data else row.get("checklist_template_id"))
    is_active = bool(data["is_active"]) if "is_active" in data else bool(row["is_active"])

    pending_id = None
    if "points" in data and data["points"] is not None:
        try:
            new_pts = Decimal(str(data["points"]).strip()).quantize(Decimal("0.01"))
        except (InvalidOperation, ValueError):
            return jsonify({"error": "points must be numeric"}), 400
        if new_pts < Decimal("0") or new_pts > Decimal("1000"):
            return jsonify({"error": "points must be between 0 and 1000"}), 400
        if new_pts != Decimal(str(row["points"])).quantize(Decimal("0.01")):
            pending_id = create_approval_request(
                entity_type="work_type_points",
                entity_id=None,
                action_type="setting_change",
                payload={"key": key, "points": str(new_pts)},
                reason=clean_text(data.get("reason") or f"Change points for work type '{key}' to {new_pts}", 500),
                creator_id=g.current_user["id"],
            )

    with db_cursor(commit=True) as cur:
        cur.execute(
            """
            UPDATE work_types
            SET label = %s, default_estimate_minutes = %s, default_sla_hours = %s,
                checklist_template_id = %s, is_active = %s, updated_at = NOW()
            WHERE key = %s
            RETURNING *
            """,
            (label, est_min, sla_hrs, tpl_id, is_active, key),
        )
        updated = cur.fetchone()
        log_audit("work_type_updated", "work_type", key, old_data=jsonable(row), new_data=jsonable(updated), cur=cur)

    body = {"ok": True, "work_type": updated}
    if pending_id is not None:
        body["pending_approval_id"] = pending_id
        return jsonify(body), 202
    return jsonify(body)


@settings_bp.route("/settings/api/subtask-types/<key>", methods=["PATCH"])
@require_module("production", "manage_settings")
def api_update_subtask_type(key: str):
    row = query_one("SELECT * FROM subtask_types WHERE key = %s", (key,))
    if not row:
        return jsonify({"error": "Subtask type not found"}), 404
    data = get_json_object()
    label = clean_text(data["label"], 80, keep_newlines=False) if "label" in data else row["label"]
    if not label:
        return jsonify({"error": "label must not be empty"}), 400
    sort_order = bounded_int(data["sort_order"], 0, 10000) if "sort_order" in data and data["sort_order"] is not None else row["sort_order"]
    is_active = bool(data["is_active"]) if "is_active" in data else bool(row["is_active"])

    pending_id = None
    if "points" in data and data["points"] is not None:
        try:
            new_pts = Decimal(str(data["points"]).strip()).quantize(Decimal("0.01"))
        except (InvalidOperation, ValueError):
            return jsonify({"error": "points must be numeric"}), 400
        if new_pts < Decimal("0") or new_pts > Decimal("1000"):
            return jsonify({"error": "points must be between 0 and 1000"}), 400
        if new_pts != Decimal(str(row["points"])).quantize(Decimal("0.01")):
            pending_id = create_approval_request(
                entity_type="subtask_type_points",
                entity_id=None,
                action_type="setting_change",
                payload={"key": key, "points": str(new_pts)},
                reason=clean_text(data.get("reason") or f"Change points for subtask type '{key}' to {new_pts}", 500),
                creator_id=g.current_user["id"],
            )

    with db_cursor(commit=True) as cur:
        cur.execute(
            """
            UPDATE subtask_types
            SET label = %s, sort_order = %s, is_active = %s, updated_at = NOW()
            WHERE key = %s
            RETURNING *
            """,
            (label, sort_order, is_active, key),
        )
        updated = cur.fetchone()
        log_audit("subtask_type_updated", "subtask_type", key, old_data=jsonable(row), new_data=jsonable(updated), cur=cur)

    body = {"ok": True, "subtask_type": updated}
    if pending_id is not None:
        body["pending_approval_id"] = pending_id
        return jsonify(body), 202
    return jsonify(body)
