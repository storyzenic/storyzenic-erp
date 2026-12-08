"""Dynamic Module Settings & Custom Fields API blueprint."""
from __future__ import annotations

import re

from flask import Blueprint, g, jsonify, request

from app.approvals import create_approval_request
from app.db import query_one
from app.entity_access import can_access_entity
from app.rbac import has_permission, is_superadmin_user, require_login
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
