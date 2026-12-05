"""Dynamic Module Settings & Custom Fields API blueprint."""
from __future__ import annotations

import re

from flask import Blueprint, g, jsonify, request

from app.rbac import ROLE_OWNER, has_permission, require_login
from app.settings_engine import (
    MODULE_DEFAULTS,
    get_custom_fields,
    get_custom_values,
    get_module_settings,
    save_custom_values,
    save_module_settings,
    upsert_custom_field,
)

settings_bp = Blueprint("settings_api", __name__)


@settings_bp.route("/settings/api/<module_key>", methods=["GET", "POST"])
@require_login
def api_module_settings(module_key: str):
    if module_key not in MODULE_DEFAULTS:
        return jsonify({"error": f"Unknown module_key: {module_key}"}), 404
    user = g.current_user
    if request.method == "GET":
        if user["designation_code"] != ROLE_OWNER and not has_permission(user, module_key, "view") and not has_permission(user, "admin", "view"):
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

    # SZ-010: Only Owner or users with admin.approve may modify module settings (blocks editors disabling controls)
    if user["designation_code"] != ROLE_OWNER and not has_permission(user, "admin", "approve"):
        return jsonify({"error": "Forbidden: Owner or admin.approve permission required to modify settings"}), 403
    data = request.get_json(silent=True) or {}
    updates = data.get("settings") if isinstance(data.get("settings"), dict) else data
    try:
        updated = save_module_settings(module_key, updates, user["id"])
    except ValueError as exc:
        return jsonify({"error": str(exc)}), 400
    return jsonify({"ok": True, "module_key": module_key, "settings": updated})


@settings_bp.route("/settings/api/custom-fields", methods=["GET", "POST"])
@require_login
def api_custom_fields():
    user = g.current_user
    if request.method == "GET":
        etype = (request.args.get("entity_type") or "lead").strip()
        return jsonify({"ok": True, "fields": get_custom_fields(etype)})

    if user["designation_code"] not in (ROLE_OWNER, "pm", "accounts"):
        return jsonify({"error": "Forbidden"}), 403
    data = request.get_json(silent=True) or {}
    etype = (data.get("entity_type") or "").strip()
    label = (data.get("label") or "").strip()
    if etype not in ("lead", "client", "contract", "project", "deliverable", "asset", "ticket") or not label:
        return jsonify({"error": "Valid entity_type and label required"}), 400
    fkey = re.sub(r"[^a-z0-9_]", "_", (data.get("field_key") or label).lower()).strip("_")
    ftype = (data.get("field_type") or "text").strip().lower()
    if ftype not in ("text", "number", "select", "date", "boolean", "url"):
        return jsonify({"error": f"Invalid field_type '{ftype}'"}), 400
    fld = upsert_custom_field(
        entity_type=etype,
        field_key=fkey,
        label=label,
        field_type=ftype,
        options_json=data.get("options_json") or [],
        is_required=bool(data.get("is_required", False)),
    )
    return jsonify({"ok": True, "field": fld}), 201


@settings_bp.route("/settings/api/custom-fields/<int:field_id>/toggle", methods=["POST"])
@require_login
def api_toggle_custom_field(field_id: int):
    if g.current_user["designation_code"] not in (ROLE_OWNER, "pm", "accounts"):
        return jsonify({"error": "Forbidden"}), 403
    from app.db import db_cursor, query_one
    row = query_one("SELECT id, is_active FROM custom_field_definitions WHERE id = %s", (field_id,))
    if not row:
        return jsonify({"error": "Field not found"}), 404
    nxt = not bool(row["is_active"])
    with db_cursor(commit=True) as cur:
        cur.execute("UPDATE custom_field_definitions SET is_active = %s WHERE id = %s RETURNING *", (nxt, field_id))
        updated = cur.fetchone()
    return jsonify({"ok": True, "field": updated})


_ENTITY_MODULE_MAP = {
    "lead": "crm",
    "client": "clients",
    "contract": "clients",
    "project": "production",
    "deliverable": "production",
    "asset": "assets",
    "ticket": "helpdesk",
}


@settings_bp.route("/settings/api/custom-fields/<entity_type>/<int:entity_id>", methods=["GET", "POST"])
@require_login
def api_entity_custom_values(entity_type: str, entity_id: int):
    mod = _ENTITY_MODULE_MAP.get(entity_type)
    if not mod:
        return jsonify({"error": f"Unsupported entity_type: {entity_type}"}), 400
    user = g.current_user
    if user["designation_code"] == "client":
        return jsonify({"error": "Forbidden"}), 403
    action = "view" if request.method == "GET" else "edit"
    if user["designation_code"] != ROLE_OWNER and not has_permission(user, mod, action):
        return jsonify({"error": f"Forbidden: {mod}.{action} permission required"}), 403
    if request.method == "GET":
        return jsonify({"ok": True, "fields": get_custom_fields(entity_type), "values": get_custom_values(entity_type, entity_id)})
    data = request.get_json(silent=True) or {}
    try:
        vals = save_custom_values(entity_type, entity_id, data.get("values") or data)
    except ValueError as exc:
        return jsonify({"error": str(exc)}), 400
    return jsonify({"ok": True, "values": vals})
