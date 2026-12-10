"""Enterprise Modules (Frappe & Odoo Patterns): Chatter, Activities, Automations, PDF/Print, E-Sign, Helpdesk, Wiki, Leave Calendar, Vendors/POs."""
from __future__ import annotations

import calendar
from datetime import date, timedelta
from decimal import Decimal, InvalidOperation
import hashlib
from pathlib import Path
import re
import secrets
import uuid
from urllib.parse import urlparse

from flask import Blueprint, Response, abort, current_app, g, jsonify, render_template, request
from psycopg.types.json import Jsonb
from werkzeug.utils import secure_filename

from app.adapters import get_connection_raw
from app.audit import log_audit, push_notification
from app.auth import recent_auth_ok
from app.automation_engine import (
    SUPPORTED_ACTIONS,
    SUPPORTED_TRIGGERS,
    process_pending_automation_runs,
)
from app.blueprints.accounting import (
    MissingFXRateError,
    fx_audit_meta,
    next_document_number,
    post_balanced_journal,
    resolve_fx_rate,
)
from app.crm_journey import lead_in_scope
from app.db import db_cursor, query_all, query_one
from app.entity_access import can_access_entity
from app.pdf_engine import build_invoice_pdf, build_payslip_pdf, build_proposal_pdf
from app.rbac import has_permission, is_superadmin_user, require_login, require_module
from app.safe_input import bounded_int, clean_email, clean_text, json_body, register_input_error_handlers
from app.site_urls import app_base_url
from app.settings_engine import get_setting
from app.utils import d2, d4, today_dhaka, utc_now

MAX_PDF_ROWS = 200
_PDF_HITS: dict[int, list[float]] = {}

enterprise_bp = Blueprint("enterprise", __name__)
register_input_error_handlers(enterprise_bp)

CHATTER_ENTITIES = ("lead", "proposal", "client", "contract", "project", "deliverable", "invoice", "vendor", "support_ticket", "organization", "person", "internal_task", "email_thread")
ACTIVITY_TYPES = ("call", "email", "meeting", "follow_up", "qc_review")


# ---------------------------------------------------------------------------
# 1. Universal Chatter & Scheduled Activities (Odoo Pattern)
# ---------------------------------------------------------------------------
_CHATTER_ENTITY_MODULE = {
    "lead": "crm",
    "proposal": "crm",
    "organization": "crm",
    "person": "crm",
    "client": "clients",
    "contract": "clients",
    "project": "production",
    "deliverable": "production",
    "internal_task": "production",
    "invoice": "accounting",
    "vendor": "vendors",
    "support_ticket": "helpdesk",
    "ticket": "helpdesk",
    "asset": "assets",
    "email_thread": "outreach",
}


def _check_chatter_access(entity_type: str, action: str = "view") -> bool:
    user = g.current_user
    if not user:
        return False
    if is_superadmin_user(user):
        return True
    mod = _CHATTER_ENTITY_MODULE.get(entity_type, "admin")
    return has_permission(user, mod, action)


def _entity_row_allowed(entity_type: str, entity_id: int):
    """403 response when the row is outside the caller's lead-ownership / editor-assignment scope."""
    if not can_access_entity(g.current_user, entity_type, entity_id):
        return jsonify({"error": "Forbidden: record is outside your assigned scope"}), 403
    return None


@enterprise_bp.route("/api/chatter/<entity_type>/<int:entity_id>", methods=["GET"])
@require_login
def api_get_chatter(entity_type: str, entity_id: int):
    if entity_type not in CHATTER_ENTITIES:
        return jsonify({"error": "Invalid entity_type"}), 400
    if not _check_chatter_access(entity_type, "view"):
        return jsonify({"error": "Forbidden: missing module access for chatter"}), 403
    denied = _entity_row_allowed(entity_type, entity_id)
    if denied:
        return denied
    messages = query_all(
        """
        SELECT cm.*, u.full_name AS author_name, d.name AS author_role
        FROM chatter_messages cm
        LEFT JOIN users u ON u.id = cm.author_id
        LEFT JOIN designations d ON d.id = u.designation_id
        WHERE cm.entity_type = %s AND cm.entity_id = %s
        ORDER BY cm.created_at DESC, cm.id DESC
        LIMIT 100
        """,
        (entity_type, entity_id),
    )
    activities = query_all(
        """
        SELECT sa.*, ua.full_name AS assigned_name, uc.full_name AS creator_name
        FROM scheduled_activities sa
        LEFT JOIN users ua ON ua.id = sa.assigned_to
        LEFT JOIN users uc ON uc.id = sa.created_by
        WHERE sa.entity_type = %s AND sa.entity_id = %s
        ORDER BY (sa.status = 'open') DESC, sa.due_date ASC, sa.id DESC
        """,
        (entity_type, entity_id),
    )
    return jsonify({"messages": messages, "activities": activities})


@enterprise_bp.route("/api/chatter/<entity_type>/<int:entity_id>/message", methods=["POST"])
@require_login
def api_post_chatter_message(entity_type: str, entity_id: int):
    if entity_type not in CHATTER_ENTITIES:
        return jsonify({"error": "Invalid entity_type"}), 400
    if not _check_chatter_access(entity_type, "edit"):
        return jsonify({"error": "Forbidden: posting requires edit access to the entity's module"}), 403
    denied = _entity_row_allowed(entity_type, entity_id)
    if denied:
        return denied

    data = request.get_json(silent=True) or {}
    body = (data.get("body") or "").strip()
    if not body:
        return jsonify({"error": "Message body is required"}), 400
    if len(body) > 4000:
        return jsonify({"error": "Message body is limited to 4000 characters"}), 400

    # Resolve @mentions against active internal users (username before @ or handle match)
    tokens = {t.lower() for t in re.findall(r"@([a-zA-Z0-9._-]+)", body)}
    mentioned_ids: list[int] = []
    if tokens:
        token_list = sorted(tokens)[:20]
        users = query_all(
            """
            SELECT id, email, full_name FROM users
            WHERE status = 'active'
              AND (lower(split_part(email, '@', 1)) = ANY(%s)
                   OR regexp_replace(lower(full_name), '[^a-z0-9]', '', 'g') = ANY(%s))
            """,
            (token_list, token_list),
        )
        for u in users:
            local = (u["email"].split("@")[0] or "").lower()
            slug_name = re.sub(r"[^a-z0-9]", "", (u["full_name"] or "").lower())
            if local in tokens or slug_name in tokens:
                mentioned_ids.append(u["id"])

    msg_type = "mention" if mentioned_ids else "note"
    with db_cursor(commit=True) as cur:
        cur.execute(
            """
            INSERT INTO chatter_messages (entity_type, entity_id, author_id, message_type, body, mentioned_user_ids)
            VALUES (%s, %s, %s, %s, %s, %s)
            RETURNING *
            """,
            (entity_type, entity_id, g.current_user["id"], msg_type, body, mentioned_ids),
        )
        msg = cur.fetchone()
        log_audit("chatter_message_posted", entity_type, entity_id, new_data={"message_id": msg["id"], "mentions": mentioned_ids}, cur=cur)

    for uid in mentioned_ids:
        push_notification(
            title=f"{g.current_user['full_name']} mentioned you on {entity_type} #{entity_id}",
            body=body[:180],
            link="/",
            severity="info",
            user_id=uid,
        )
    return jsonify({"ok": True, "message": msg}), 201


@enterprise_bp.route("/api/chatter/<entity_type>/<int:entity_id>/activity", methods=["POST"])
@require_login
def api_create_activity(entity_type: str, entity_id: int):
    if entity_type not in CHATTER_ENTITIES:
        return jsonify({"error": "Invalid entity_type"}), 400
    if not _check_chatter_access(entity_type, "edit"):
        return jsonify({"error": "Forbidden: missing module access for activity"}), 403
    denied = _entity_row_allowed(entity_type, entity_id)
    if denied:
        return denied
    data = request.get_json(silent=True) or {}
    atype = data.get("activity_type", "follow_up")
    if atype not in ACTIVITY_TYPES:
        return jsonify({"error": "Invalid activity_type"}), 400
    summary = (data.get("summary") or "").strip()
    if not summary:
        return jsonify({"error": "summary is required"}), 400

    with db_cursor(commit=True) as cur:
        cur.execute(
            """
            INSERT INTO scheduled_activities
                (entity_type, entity_id, activity_type, summary, note, due_date, assigned_to, created_by)
            VALUES (%s, %s, %s, %s, %s, %s, %s, %s)
            RETURNING *
            """,
            (
                entity_type,
                entity_id,
                atype,
                summary,
                (data.get("note") or "").strip(),
                data.get("due_date") or today_dhaka().isoformat(),
                data.get("assigned_to") or g.current_user["id"],
                g.current_user["id"],
            ),
        )
        act = cur.fetchone()
        log_audit("activity_scheduled", entity_type, entity_id, new_data={"activity_id": act["id"], "type": atype, "summary": summary}, cur=cur)
    return jsonify({"ok": True, "activity": act}), 201


@enterprise_bp.route("/api/activities/<int:activity_id>/done", methods=["POST"])
@require_login
def api_mark_activity_done(activity_id: int):
    act = query_one("SELECT * FROM scheduled_activities WHERE id = %s", (activity_id,))
    if not act:
        return jsonify({"error": "Activity not found"}), 404
    if not _check_chatter_access(act["entity_type"], "edit"):
        return jsonify({"error": "Forbidden: missing module access for activity"}), 403
    denied = _entity_row_allowed(act["entity_type"], act["entity_id"])
    if denied:
        return denied
    now = utc_now()
    with db_cursor(commit=True) as cur:
        cur.execute(
            "UPDATE scheduled_activities SET status = 'done', done_at = %s, done_by = %s WHERE id = %s RETURNING *",
            (now, g.current_user["id"], activity_id),
        )
        updated = cur.fetchone()
        cur.execute(
            """
            INSERT INTO chatter_messages (entity_type, entity_id, author_id, message_type, body)
            VALUES (%s, %s, %s, 'system', %s)
            """,
            (act["entity_type"], act["entity_id"], g.current_user["id"], f"Marked {act['activity_type']} done: {act['summary']}"),
        )
    log_audit("activity_completed", act["entity_type"], act["entity_id"], new_data={"activity_id": activity_id})
    return jsonify({"ok": True, "activity": updated})


# ---------------------------------------------------------------------------
# 2. Automation Rules Engine UI & API (Frappe Pattern)
# ---------------------------------------------------------------------------
@enterprise_bp.route("/automations")
@require_module("admin", "view")
def automations_home():
    from app.automation_engine import (
        SUPPORTED_ACTIONS_V1,
        SUPPORTED_ACTIONS_V2,
        SUPPORTED_TRIGGERS_V1,
        TRIGGER_FIELD_ALLOWLIST,
    )
    rules = query_all("SELECT * FROM automation_rules ORDER BY id DESC")
    runs = query_all(
        """
        SELECT r.*, ar.name AS rule_name
        FROM automation_runs r
        JOIN automation_rules ar ON ar.id = r.rule_id
        ORDER BY r.id DESC
        LIMIT 100
        """
    )
    allowlists = {k: sorted(v) for k, v in TRIGGER_FIELD_ALLOWLIST.items()}
    return render_template(
        "automations.html",
        rules=rules,
        runs=runs,
        triggers=SUPPORTED_TRIGGERS,
        actions=SUPPORTED_ACTIONS,
        triggers_v1=SUPPORTED_TRIGGERS_V1,
        actions_v1=SUPPORTED_ACTIONS_V1,
        actions_v2=SUPPORTED_ACTIONS_V2,
        trigger_allowlists=allowlists,
    )


@enterprise_bp.route("/api/automations/rules", methods=["POST"])
@require_module("admin", "edit")
def api_create_automation_rule():
    from app.automation_engine import validate_v2_rule_document
    from app.utils import get_json_object

    data = get_json_object()
    name = (data.get("name") or "").strip()
    trig = (data.get("trigger_event") or "").strip()
    if not name or not trig:
        return jsonify({"error": "Valid name and trigger_event required"}), 400

    engine_version = int(data.get("engine_version") or (2 if ("actions" in data or "actions_json" in data) else 1))
    if engine_version not in (1, 2):
        return jsonify({"error": "engine_version must be 1 or 2"}), 400

    cond = data.get("condition_json") or data.get("condition") or {}
    warning = ""

    if engine_version == 1:
        act = (data.get("action_type") or "").strip()
        if trig not in SUPPORTED_TRIGGERS or act not in SUPPORTED_ACTIONS:
            return jsonify({"error": "Valid name, trigger_event, and action_type required"}), 400
        acfg = data.get("action_config_json") or {}
        if act == "webhook_post":
            hook_url = str((acfg or {}).get("url") or "").strip()
            parsed_hook = urlparse(hook_url)
            if parsed_hook.scheme not in ("http", "https") or not parsed_hook.hostname or parsed_hook.username or parsed_hook.password:
                return jsonify({"error": "webhook_post requires action_config_json.url as an http(s) URL without credentials"}), 400
            if not (acfg or {}).get("live_http"):
                warning = "webhook_post without live_http=true only records an event; nothing is delivered"
        with db_cursor(commit=True) as cur:
            cur.execute(
                """
                INSERT INTO automation_rules
                    (name, description, trigger_event, condition_json, action_type, action_config_json,
                     engine_version, is_enabled, created_by, updated_by, updated_at)
                VALUES (%s, %s, %s, %s, %s, %s, 1, %s, %s, %s, %s)
                RETURNING *
                """,
                (
                    name,
                    (data.get("description") or "").strip()[:500],
                    trig,
                    Jsonb(cond),
                    act,
                    Jsonb(acfg),
                    bool(data.get("is_enabled", True)),
                    g.current_user["id"],
                    g.current_user["id"],
                    utc_now(),
                ),
            )
            rule = cur.fetchone()
            log_audit("automation_rule_created", "automation_rule", rule["id"], new_data={"name": name, "trigger": trig, "action": act}, cur=cur)
        resp = {"ok": True, "rule": rule}
        if warning:
            resp["warning"] = warning
        return jsonify(resp), 201

    # Engine v2 path
    try:
        validate_v2_rule_document(data)
    except ValueError as exc:
        return jsonify({"error": str(exc), "code": "invalid_v2_rule"}), 400

    trig_cfg = data.get("trigger_config_json") or data.get("trigger_config") or {}
    actions_list = data.get("actions_json") or data.get("actions") or []
    try:
        max_rph = int(data.get("max_runs_per_hour", 120))
    except (TypeError, ValueError):
        return jsonify({"error": "max_runs_per_hour must be an integer"}), 400
    if not (1 <= max_rph <= 3600):
        return jsonify({"error": "max_runs_per_hour must be between 1 and 3600"}), 400

    for step in actions_list:
        if step.get("type") == "webhook_post":
            hook_url = str(((step.get("config") or {}).get("url")) or "").strip()
            parsed_hook = urlparse(hook_url)
            if parsed_hook.scheme not in ("http", "https") or not parsed_hook.hostname or parsed_hook.username or parsed_hook.password:
                return jsonify({"error": "webhook_post requires config.url as an http(s) URL without credentials"}), 400

    with db_cursor(commit=True) as cur:
        cur.execute(
            """
            INSERT INTO automation_rules
                (name, description, trigger_event, trigger_config_json, condition_json,
                 action_type, action_config_json, actions_json, engine_version,
                 max_runs_per_hour, is_enabled, created_by, updated_by, updated_at)
            VALUES (%s, %s, %s, %s, %s, NULL, '{}'::jsonb, %s, 2, %s, %s, %s, %s, %s)
            RETURNING *
            """,
            (
                name,
                (data.get("description") or "").strip()[:500],
                trig,
                Jsonb(trig_cfg),
                Jsonb(cond),
                Jsonb(actions_list),
                max_rph,
                bool(data.get("is_enabled", True)),
                g.current_user["id"],
                g.current_user["id"],
                utc_now(),
            ),
        )
        rule = cur.fetchone()
        log_audit(
            "automation_rule_v2_created",
            "automation_rule",
            rule["id"],
            new_data={"name": name, "trigger": trig, "steps": len(actions_list)},
            cur=cur,
        )
    return jsonify({"ok": True, "rule": rule}), 201


@enterprise_bp.route("/api/automations/rules/<int:rule_id>", methods=["PATCH"])
@require_module("admin", "edit")
def api_update_automation_rule(rule_id: int):
    from app.automation_engine import validate_v2_rule_document
    from app.utils import get_json_object

    rule = query_one("SELECT * FROM automation_rules WHERE id = %s", (rule_id,))
    if not rule:
        return jsonify({"error": "Rule not found"}), 404
    data = get_json_object()
    if int(rule.get("engine_version") or 1) == 2 or "actions_json" in data or "actions" in data:
        doc = {
            "trigger_event": data.get("trigger_event") or rule["trigger_event"],
            "trigger_config_json": data.get("trigger_config_json") or data.get("trigger_config") or rule.get("trigger_config_json") or {},
            "condition_json": data.get("condition_json") if "condition_json" in data else (data.get("condition") if "condition" in data else (rule.get("condition_json") or {})),
            "actions_json": data.get("actions_json") or data.get("actions") or rule.get("actions_json") or [],
        }
        try:
            validate_v2_rule_document(doc)
        except ValueError as exc:
            return jsonify({"error": str(exc), "code": "invalid_v2_rule"}), 400
        with db_cursor(commit=True) as cur:
            cur.execute(
                """
                UPDATE automation_rules
                   SET name = COALESCE(%s, name),
                       description = COALESCE(%s, description),
                       trigger_event = %s,
                       trigger_config_json = %s,
                       condition_json = %s,
                       actions_json = %s,
                       engine_version = 2,
                       action_type = NULL,
                       max_runs_per_hour = COALESCE(%s, max_runs_per_hour),
                       is_enabled = COALESCE(%s, is_enabled),
                       updated_by = %s,
                       updated_at = %s
                 WHERE id = %s
                RETURNING *
                """,
                (
                    (data.get("name") or "").strip() or None,
                    data.get("description") if "description" in data else None,
                    doc["trigger_event"],
                    Jsonb(doc["trigger_config_json"]),
                    Jsonb(doc["condition_json"]),
                    Jsonb(doc["actions_json"]),
                    int(data["max_runs_per_hour"]) if "max_runs_per_hour" in data else None,
                    bool(data["is_enabled"]) if "is_enabled" in data else None,
                    g.current_user["id"],
                    utc_now(),
                    rule_id,
                ),
            )
            updated = cur.fetchone()
            log_audit("automation_rule_updated", "automation_rule", rule_id, new_data={"trigger": doc["trigger_event"]}, cur=cur)
        return jsonify({"ok": True, "rule": updated})
    with db_cursor(commit=True) as cur:
        cur.execute(
            """
            UPDATE automation_rules
               SET name = COALESCE(%s, name),
                   condition_json = COALESCE(%s, condition_json),
                   action_config_json = COALESCE(%s, action_config_json),
                   is_enabled = COALESCE(%s, is_enabled),
                   updated_by = %s,
                   updated_at = %s
             WHERE id = %s
            RETURNING *
            """,
            (
                (data.get("name") or "").strip() or None,
                Jsonb(data["condition_json"]) if "condition_json" in data else None,
                Jsonb(data["action_config_json"]) if "action_config_json" in data else None,
                bool(data["is_enabled"]) if "is_enabled" in data else None,
                g.current_user["id"],
                utc_now(),
                rule_id,
            ),
        )
        updated = cur.fetchone()
    return jsonify({"ok": True, "rule": updated})


@enterprise_bp.route("/api/automations/rules/<int:rule_id>/test", methods=["POST"])
@require_module("admin", "edit")
def api_test_automation_rule(rule_id: int):
    """Dry-run condition matching and template preview without committing side effects."""
    from app.automation_engine import matches_condition, _render_template
    from app.utils import get_json_object

    rule = query_one("SELECT * FROM automation_rules WHERE id = %s", (rule_id,))
    if not rule:
        return jsonify({"error": "Rule not found"}), 404
    data = get_json_object()
    payload = data.get("payload") or {}
    previous = data.get("previous")
    matched = matches_condition(rule.get("condition_json") or {}, payload, previous)
    previews = []
    for step in (rule.get("actions_json") or []):
        cfg = step.get("config") or {}
        rendered = {}
        for ck, cv in cfg.items():
            if isinstance(cv, str) and "{{" in cv:
                mode = "slack" if step.get("type") in ("notify_slack", "notify_discord") else ("html" if step.get("type") == "send_email" else "plain")
                rendered[ck] = _render_template(cv, payload, escape_mode=mode)
            else:
                rendered[ck] = cv
        previews.append({"type": step.get("type"), "rendered_config": rendered})
    return jsonify({"ok": True, "matched": matched, "step_previews": previews})


@enterprise_bp.route("/api/automations/rules/<int:rule_id>/toggle", methods=["POST"])
@require_module("admin", "edit")
def api_toggle_automation_rule(rule_id: int):
    rule = query_one("SELECT * FROM automation_rules WHERE id = %s", (rule_id,))
    if not rule:
        return jsonify({"error": "Rule not found"}), 404
    next_state = not bool(rule["is_enabled"])
    with db_cursor(commit=True) as cur:
        cur.execute("UPDATE automation_rules SET is_enabled = %s WHERE id = %s RETURNING *", (next_state, rule_id))
        updated = cur.fetchone()
    log_audit("automation_rule_toggled", "automation_rule", rule_id, new_data={"is_enabled": next_state})
    return jsonify({"ok": True, "rule": updated})


@enterprise_bp.route("/api/automations/run-due", methods=["POST"])
@require_module("admin", "edit")
def api_run_due_automations():
    res = process_pending_automation_runs()
    return jsonify({"ok": True, **res})


# ---------------------------------------------------------------------------
# 3. Branded Print & PDF Engine (Proposals, Invoices, Payslips)
# ---------------------------------------------------------------------------
def _pdf_allowed() -> bool:
    """Small per-process sliding-window throttle for PDF generation (edge rate limiting belongs in Caddy)."""
    if current_app.config.get("DISABLE_IP_RATE_LIMIT"):
        return True
    import time

    uid = int(g.current_user["id"])
    now = time.monotonic()
    hits = [t for t in _PDF_HITS.get(uid, []) if now - t < 60]
    if len(hits) >= 20:
        _PDF_HITS[uid] = hits
        return False
    hits.append(now)
    _PDF_HITS[uid] = hits
    return True


def _pdf_response(pdf_bytes: bytes, filename: str) -> Response:
    safe = secure_filename(filename) or "document.pdf"
    return Response(
        pdf_bytes,
        mimetype="application/pdf",
        headers={"Content-Disposition": f'inline; filename="{safe}"', "Cache-Control": "no-store"},
    )


CLIENT_VISIBLE_INVOICE_STATUSES = ("sent", "partial", "paid")


def _can_view_invoice(inv: dict) -> bool:
    u = g.current_user
    return has_permission(u, "accounting", "view")


def _client_safe_credit_notes(credit_notes: list[dict]) -> list[dict]:
    return credit_notes


def _can_view_payslip(ps: dict) -> bool:
    u = g.current_user
    if has_permission(u, "payroll", "approve"):
        return True
    emp = query_one("SELECT id FROM employees WHERE user_id = %s", (u["id"],))
    return bool(emp and emp["id"] == ps["employee_id"])


@enterprise_bp.route("/print/invoice/<int:invoice_id>")
@require_login
def print_invoice_html(invoice_id: int):
    inv = query_one("SELECT * FROM invoices WHERE id = %s", (invoice_id,))
    if not inv:
        abort(404)
    if not _can_view_invoice(inv):
        abort(403)
    client_rec = query_one("SELECT * FROM clients WHERE id = %s", (inv["client_id"],)) or {}
    lines = query_all("SELECT * FROM invoice_lines WHERE invoice_id = %s ORDER BY id LIMIT %s", (invoice_id, MAX_PDF_ROWS))
    payments = query_all("SELECT * FROM payments WHERE invoice_id = %s AND status = 'posted' ORDER BY id LIMIT %s", (invoice_id, MAX_PDF_ROWS))
    credit_notes = _client_safe_credit_notes(query_all("SELECT * FROM credit_notes WHERE invoice_id = %s ORDER BY id LIMIT %s", (invoice_id, MAX_PDF_ROWS)))
    return render_template("print_document.html", doc_type="Invoice", invoice=inv, client_rec=client_rec, lines=lines, payments=payments, credit_notes=credit_notes)


@enterprise_bp.route("/pdf/invoice/<int:invoice_id>.pdf")
@require_login
def download_invoice_pdf(invoice_id: int):
    inv = query_one("SELECT * FROM invoices WHERE id = %s", (invoice_id,))
    if not inv:
        abort(404)
    if not _can_view_invoice(inv):
        abort(403)
    client_rec = query_one("SELECT * FROM clients WHERE id = %s", (inv["client_id"],)) or {}
    if not _pdf_allowed():
        return jsonify({"error": "Too many PDF requests; retry in a minute"}), 429
    lines = query_all("SELECT * FROM invoice_lines WHERE invoice_id = %s ORDER BY id LIMIT %s", (invoice_id, MAX_PDF_ROWS))
    payments = query_all("SELECT * FROM payments WHERE invoice_id = %s AND status = 'posted' ORDER BY id LIMIT %s", (invoice_id, MAX_PDF_ROWS))
    credit_notes = _client_safe_credit_notes(query_all("SELECT * FROM credit_notes WHERE invoice_id = %s ORDER BY id LIMIT %s", (invoice_id, MAX_PDF_ROWS)))
    pdf_bytes = build_invoice_pdf(inv, client_rec, lines, payments, credit_notes)
    return _pdf_response(pdf_bytes, f"{inv['invoice_number']}.pdf")


@enterprise_bp.route("/print/proposal/<int:proposal_id>")
@require_module("crm", "view")
def print_proposal_html(proposal_id: int):
    prop = query_one("SELECT * FROM proposals WHERE id = %s", (proposal_id,))
    if not prop:
        abort(404)
    lead = query_one("SELECT * FROM leads WHERE id = %s", (prop["lead_id"],)) or {}
    return render_template("print_document.html", doc_type="Proposal", proposal=prop, lead=lead, items=prop.get("line_items_json") or [])


@enterprise_bp.route("/pdf/proposal/<int:proposal_id>.pdf")
@require_module("crm", "view")
def download_proposal_pdf(proposal_id: int):
    prop = query_one("SELECT * FROM proposals WHERE id = %s", (proposal_id,))
    if not prop:
        abort(404)
    lead = query_one("SELECT * FROM leads WHERE id = %s", (prop["lead_id"],)) or {}
    if not _pdf_allowed():
        return jsonify({"error": "Too many PDF requests; retry in a minute"}), 429
    items = prop.get("line_items_json") or []
    pdf_bytes = build_proposal_pdf(prop, lead, items[:MAX_PDF_ROWS] if isinstance(items, list) else [])
    return _pdf_response(pdf_bytes, f"proposal-{proposal_id}.pdf")


@enterprise_bp.route("/print/payslip/<int:payslip_id>")
@require_login
def print_payslip_html(payslip_id: int):
    ps = query_one("SELECT * FROM payslips WHERE id = %s", (payslip_id,))
    if not ps:
        abort(404)
    if not _can_view_payslip(ps):
        abort(403)
    emp = query_one("SELECT * FROM employees WHERE id = %s", (ps["employee_id"],)) or {}
    run = query_one("SELECT * FROM payroll_runs WHERE id = %s", (ps["payroll_run_id"],)) or {}
    return render_template("print_document.html", doc_type="Payslip", payslip=ps, employee=emp, run=run)


@enterprise_bp.route("/pdf/payslip/<int:payslip_id>.pdf")
@require_login
def download_payslip_pdf(payslip_id: int):
    from app.payroll_engine import fetch_payslip_pdf_context

    ctx = fetch_payslip_pdf_context(payslip_id)
    if not ctx:
        abort(404)
    ps, emp, run, run_lines = ctx
    if not _can_view_payslip(ps):
        abort(403)
    if not _pdf_allowed():
        return jsonify({"error": "Too many PDF requests; retry in a minute"}), 429
    req_lang = request.args.get("lang")
    if req_lang is not None and req_lang.strip().lower() not in ("en", "bn", "bilingual"):
        return jsonify({"error": "lang must be en"}), 400
    pdf_bytes = build_payslip_pdf(ps, emp, run, lang="en", run_lines=run_lines)
    return _pdf_response(pdf_bytes, f"payslip-{ps['month_key']}-{ps['id']}.pdf")


# ---------------------------------------------------------------------------
# 4. Web E-Sign for Proposals & Contracts (Odoo Sign Pattern)
# ---------------------------------------------------------------------------
def _esign_code_hash(code: str) -> str:
    return hashlib.sha256(b"sz-esign:" + (code or "").strip().upper().encode()).hexdigest()


def _is_staff_mailbox(email: str) -> bool:
    """True when the address belongs to an active non-client user (staff cannot be the signer mailbox)."""
    addr = (email or "").strip().lower()
    if not addr or "@" not in addr:
        return False
    row = query_one(
        """
        SELECT 1 AS x
        FROM users u
        JOIN designations d ON d.id = u.designation_id
        WHERE lower(u.email) = %s AND u.status = 'active' AND d.code <> 'client'
        """,
        (addr,),
    )
    return row is not None


def _esign_delivery_is_live(delivery: dict) -> bool:
    if delivery.get("status") != "queued":
        return False
    provider = (delivery.get("provider") or "").strip()
    if not provider:
        return False
    conn = get_connection_raw(provider)
    return bool(conn and conn["is_enabled"] and not conn["sandbox_mode"])


@enterprise_bp.route("/api/esign/create", methods=["POST"])
@require_login
def api_create_esign():
    data = json_body()
    etype = data.get("entity_type")
    eid = bounded_int(data.get("entity_id"), 1, 2_147_483_647)
    if etype == "proposal":
        if not has_permission(g.current_user, "crm", "edit"):
            return jsonify({"error": "Forbidden"}), 403
        prop = query_one(
            "SELECT p.*, l.lead_name, l.brand_name, l.contact_email, l.owner_id FROM proposals p JOIN leads l ON l.id = p.lead_id WHERE p.id = %s",
            (eid,),
        )
        if not prop or not lead_in_scope(g.current_user, {"owner_id": prop["owner_id"]}):
            return jsonify({"error": "Proposal not found"}), 404
        title = prop["title"]
        rec_name = prop["lead_name"]
        rec_email = prop["contact_email"]
        snap = {
            "entity_type": "proposal",
            "title": prop["title"],
            "currency": prop["currency"],
            "total_amount": str(prop["total_amount"]),
            "deposit_percent": str(prop["deposit_percent"]),
            "billing_type": prop["billing_type"],
            "monthly_deliverables": prop["monthly_deliverables"],
            "included_revisions": prop["included_revisions"],
            "sla_turnaround_hours": prop["sla_turnaround_hours"],
            "line_items": prop.get("line_items_json") or [],
        }
    elif etype == "contract":
        if not has_permission(g.current_user, "clients", "edit"):
            return jsonify({"error": "Forbidden"}), 403
        ctr = query_one(
            """
            SELECT c.*, cl.company_name, cl.primary_contact_name, cl.primary_email,
                   cv.version_number, cv.billing_type, cv.monthly_fee, cv.currency,
                   cv.monthly_deliverables, cv.included_revisions, cv.sla_turnaround_hours, cv.terms_notes
            FROM contracts c
            JOIN clients cl ON cl.id = c.client_id
            JOIN contract_versions cv ON cv.contract_id = c.id AND cv.version_number = c.current_version
            WHERE c.id = %s
            """,
            (eid,),
        )
        if not ctr:
            return jsonify({"error": "Contract not found"}), 404
        title = f"{ctr['contract_code']} — {ctr['title']}"
        rec_name = ctr["primary_contact_name"] or ctr["company_name"]
        rec_email = ctr["primary_email"]
        snap = {
            "entity_type": "contract",
            "contract_code": ctr["contract_code"],
            "title": ctr["title"],
            "version": ctr["version_number"],
            "company_name": ctr["company_name"],
            "billing_type": ctr["billing_type"],
            "monthly_fee": str(ctr["monthly_fee"]),
            "currency": ctr["currency"],
            "monthly_deliverables": ctr["monthly_deliverables"],
            "included_revisions": ctr["included_revisions"],
            "sla_turnaround_hours": ctr["sla_turnaround_hours"],
            "terms_notes": ctr["terms_notes"],
        }
    else:
        return jsonify({"error": "entity_type must be proposal or contract"}), 400

    canonical_email = clean_email(rec_email) or ""
    override_email = clean_email(data.get("recipient_email")) if data.get("recipient_email") else ""
    if override_email is None:
        return jsonify({"error": "recipient_email must be a single valid e-mail address"}), 400
    if override_email and override_email.lower() != (canonical_email or "").lower():
        if not is_superadmin_user(g.current_user) or not recent_auth_ok():
            return jsonify({"error": "recipient_email must match the address already stored on the lead or client"}), 403
        recipient_email = override_email
    else:
        recipient_email = override_email or canonical_email
    if recipient_email and _is_staff_mailbox(recipient_email):
        return jsonify({"error": "The signing mailbox cannot belong to a staff account"}), 403
    recipient_name = clean_text(data.get("recipient_name"), 120, keep_newlines=False) or rec_name
    token = secrets.token_urlsafe(24)
    mailbox_code = secrets.token_hex(3).upper()
    code_hash = _esign_code_hash(mailbox_code)
    with db_cursor(commit=True) as cur:
        cur.execute(
            """
            INSERT INTO esign_requests
                (entity_type, entity_id, token, title, recipient_name, recipient_email, snapshot_json, created_by, sign_code_hash)
            VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s)
            RETURNING *
            """,
            (etype, eid, token, title, recipient_name, recipient_email, Jsonb(snap), g.current_user["id"], code_hash),
        )
        req_row = cur.fetchone()
    link = f"{app_base_url()}/sign/{token}"
    delivery = {"sent": False, "status": "no_recipient_email"}
    if recipient_email:
        from app.adapters import NotificationAdapter

        delivery = NotificationAdapter.send_email(
            recipient_email,
            f"Please review and sign: {title}"[:200],
            (
                f"Hello {recipient_name or 'there'},\n\n"
                f"Please review and sign the document using this private link:\n{link}\n\n"
                f"Mailbox code: {mailbox_code}\n\n"
                "Enter that code on the signing page. The link expires in 14 days."
            ),
            idempotency_key=f"esign:{req_row['id']}",
        )
    reveal_link = is_superadmin_user(g.current_user) or has_permission(g.current_user, "accounting", "view") or has_permission(g.current_user, "clients", "approve")
    live_delivery = _esign_delivery_is_live(delivery)
    log_audit(
        "esign_link_created",
        etype,
        eid,
        new_data={"esign_id": req_row["id"], "token_prefix": token[:8], "delivery": delivery.get("status"), "link_revealed": reveal_link, "mailbox_bound": bool(recipient_email)},
    )
    public_esign = {k: v for k, v in req_row.items() if k not in ("token", "sign_code_hash")}
    payload = {"ok": True, "esign": public_esign, "delivery": delivery.get("status")}
    if reveal_link:
        payload["sign_url"] = f"/sign/{token}"
        if not live_delivery:
            payload["mailbox_code"] = mailbox_code
    return jsonify(payload), 201


@enterprise_bp.route("/sign/<token>", methods=["GET", "POST"])
def public_esign(token: str):
    req_row = query_one("SELECT * FROM esign_requests WHERE token = %s", (token,))
    if not req_row:
        abort(404)

    if request.method == "POST":
        if req_row["status"] != "pending":
            return render_template("esign_public.html", esign=req_row, error="This signature link is already finalized."), 409
        if req_row["expires_at"] and req_row["expires_at"] < utc_now():
            with db_cursor(commit=True) as cur:
                cur.execute("UPDATE esign_requests SET status = 'expired' WHERE id = %s", (req_row["id"],))
            req_row["status"] = "expired"
            return render_template("esign_public.html", esign=req_row, error="This signature link has expired."), 410

        action = (request.form.get("decision") or "").strip().lower()
        if action not in ("signed", "declined"):
            return render_template("esign_public.html", esign=req_row, error="Invalid e-signature decision."), 400
        signer_name = (request.form.get("signer_name") or "").strip()[:120]
        sig_note = (request.form.get("signature_note") or "").strip()[:1000]
        if action == "signed" and not signer_name:
            return render_template("esign_public.html", esign=req_row, error="Please enter your full legal name to sign."), 400

        viewer = getattr(g, "current_user", None)
        if viewer:
            return render_template("esign_public.html", esign=req_row, error="Staff accounts cannot sign on behalf of a client. Ask the client to open the link."), 403
        creator = query_one("SELECT full_name FROM users WHERE id = %s", (req_row.get("created_by"),)) if req_row.get("created_by") else None
        if action == "signed" and creator and signer_name.strip().lower() == (creator["full_name"] or "").strip().lower():
            return render_template("esign_public.html", esign=req_row, error="The sender cannot sign their own request."), 403
        if action == "signed" and _is_staff_mailbox(req_row.get("recipient_email") or ""):
            return render_template("esign_public.html", esign=req_row, error="This request is bound to a staff mailbox and cannot be signed."), 403
        bound_hash = (req_row.get("sign_code_hash") or "").strip()
        if action == "signed" and bound_hash:
            supplied = (request.form.get("mailbox_code") or "").strip()
            if not supplied or not secrets.compare_digest(_esign_code_hash(supplied), bound_hash):
                return render_template("esign_public.html", esign=req_row, error="Enter the mailbox code that was sent to the signing address."), 400

        new_status = action
        # Trust remote_addr resolved by ProxyFix when TRUST_PROXY=1 (never spoofable raw X-Forwarded-For)
        client_ip = (request.remote_addr or "").strip()[:64]
        ua = (request.headers.get("User-Agent") or "")[:300]
        now = utc_now()
        import hashlib as _hashlib
        import json as _json
        doc_hash = _hashlib.sha256(
            _json.dumps(
                {
                    "id": req_row["id"],
                    "entity_type": req_row["entity_type"],
                    "entity_id": req_row["entity_id"],
                    "title": req_row["title"],
                    "snapshot": req_row.get("snapshot_json") or {},
                },
                sort_keys=True,
                default=str,
            ).encode("utf-8")
        ).hexdigest()

        with db_cursor(commit=True) as cur:
            cur.execute(
                """
                UPDATE esign_requests
                SET status = %s,
                    signer_name = %s,
                    signer_ip = %s,
                    signer_user_agent = %s,
                    signature_note = %s,
                    snapshot_json = COALESCE(snapshot_json, '{}'::jsonb) || %s,
                    signed_at = %s,
                    sign_code_verified_at = CASE WHEN %s = 'signed' AND sign_code_hash <> '' THEN %s ELSE sign_code_verified_at END
                WHERE id = %s AND status = 'pending'
                RETURNING *
                """,
                (
                    new_status,
                    signer_name or req_row["recipient_name"],
                    client_ip,
                    ua,
                    sig_note,
                    Jsonb({"document_sha256": doc_hash}),
                    now,
                    new_status,
                    now,
                    req_row["id"],
                ),
            )
            req_row = cur.fetchone()
            if req_row is None:
                current = query_one("SELECT * FROM esign_requests WHERE token = %s", (token,)) or {}
                return render_template("esign_public.html", esign=current, error="This signature link was already finalized."), 409
            if req_row["entity_type"] == "proposal":
                if new_status == "signed":
                    cur.execute("UPDATE proposals SET status = 'accepted' WHERE id = %s AND status IN ('draft', 'sent')", (req_row["entity_id"],))
                elif new_status == "declined":
                    cur.execute("UPDATE proposals SET status = 'declined' WHERE id = %s AND status IN ('draft', 'sent')", (req_row["entity_id"],))
                cur.execute("SELECT lead_id FROM proposals WHERE id = %s", (req_row["entity_id"],))
                prop_meta = cur.fetchone()
                if prop_meta:
                    from app.crm_journey import recompute_lead_score, record_touchpoint

                    record_touchpoint(
                        prop_meta["lead_id"],
                        None,
                        f"esign_{new_status}",
                        f"Proposal E-Sign {new_status.title()}",
                        f"Signer: {signer_name or req_row['recipient_name']}",
                        {"esign_id": req_row["id"], "proposal_id": req_row["entity_id"]},
                        cur=cur,
                    )
                    recompute_lead_score(prop_meta["lead_id"], cur=cur)
            elif new_status == "signed" and req_row["entity_type"] == "contract":
                cur.execute("UPDATE contracts SET status = 'active' WHERE id = %s AND status = 'paused'", (req_row["entity_id"],))
            cur.execute(
                """
                INSERT INTO chatter_messages (entity_type, entity_id, message_type, body)
                VALUES (%s, %s, 'system', %s)
                """,
                (req_row["entity_type"], req_row["entity_id"], f"Client e-sign {new_status} by {signer_name} ({client_ip}, sha256={doc_hash[:12]})"),
            )
            log_audit(
                f"esign_{new_status}",
                req_row["entity_type"],
                req_row["entity_id"],
                new_data={"esign_id": req_row["id"], "signer_name": signer_name, "ip": client_ip, "document_sha256": doc_hash},
                source="esign",
                cur=cur,
            )
        push_notification(
            title=f"E-Sign {new_status.title()}: {req_row['title']}",
            body=f"Signed by {signer_name} ({client_ip})",
            link="/crm" if req_row["entity_type"] == "proposal" else "/clients",
            severity="success" if new_status == "signed" else "warn",
            role_code="owner",
        )
    return render_template("esign_public.html", esign=req_row, error=None)


# ---------------------------------------------------------------------------
# 5. Client Helpdesk Tickets (Odoo Helpdesk Pattern)
# ---------------------------------------------------------------------------
@enterprise_bp.route("/helpdesk")
@require_module("helpdesk", "view")
def helpdesk_home():
    tickets = query_all(
        """
        SELECT st.*, c.company_name AS client_name, d.title AS deliverable_title,
               u.full_name AS assigned_name
        FROM support_tickets st
        JOIN clients c ON c.id = st.client_id
        LEFT JOIN deliverables d ON d.id = st.deliverable_id
        LEFT JOIN users u ON u.id = st.assigned_to
        ORDER BY (st.status IN ('open','in_progress')) DESC, st.id DESC
        LIMIT 300
        """
    )
    clients = query_all("SELECT id, company_name FROM clients ORDER BY company_name")
    deliverables = query_all("SELECT id, title, client_id FROM deliverables ORDER BY id DESC LIMIT 100")
    staff = query_all("SELECT u.id, u.full_name FROM users u JOIN designations d ON d.id = u.designation_id WHERE u.status = 'active' AND d.code <> 'client' ORDER BY u.full_name")
    ticket_ids = [t["id"] for t in tickets]
    replies = query_all("SELECT tr.* FROM ticket_replies tr WHERE tr.ticket_id = ANY(%s) ORDER BY tr.created_at ASC", (ticket_ids,)) if ticket_ids else []
    replies_by_ticket: dict[int, list[dict]] = {}
    for rp in replies:
        replies_by_ticket.setdefault(rp["ticket_id"], []).append(rp)
    return render_template(
        "helpdesk.html",
        tickets=tickets,
        clients=clients,
        deliverables=deliverables,
        staff=staff,
        replies_by_ticket=replies_by_ticket,
    )


@enterprise_bp.route("/helpdesk/api/tickets", methods=["POST"])
@require_login
def api_create_ticket():
    u = g.current_user
    data = request.get_json(silent=True) or {}
    if not has_permission(u, "helpdesk", "create"):
        return jsonify({"error": "Forbidden"}), 403
    client_id = data.get("client_id")
    if not query_one("SELECT id FROM clients WHERE id = %s", (client_id,)):
        return jsonify({"error": "Client not found"}), 404

    subject = (data.get("subject") or "").strip()
    description = (data.get("description") or "").strip()
    if not subject or not description:
        return jsonify({"error": "subject and description required"}), 400

    deliverable_id = data.get("deliverable_id") or None
    assigned_to = data.get("assigned_to") or None
    try:
        if deliverable_id is not None:
            deliverable_id = int(deliverable_id)
            if not query_one("SELECT id FROM deliverables WHERE id = %s AND client_id = %s", (deliverable_id, client_id)):
                return jsonify({"error": "deliverable_id does not belong to this client"}), 400
        if assigned_to is not None:
            assigned_to = int(assigned_to)
            if not query_one(
                "SELECT u.id FROM users u JOIN designations d ON d.id = u.designation_id WHERE u.id = %s AND u.status = 'active' AND d.code <> 'client'",
                (assigned_to,),
            ):
                return jsonify({"error": "assigned_to must be an active staff user"}), 400
    except (TypeError, ValueError):
        return jsonify({"error": "deliverable_id and assigned_to must be integers"}), 400
    subject, description = subject[:200], description[:5000]

    priority = data.get("priority", "normal")
    if priority not in ("low", "normal", "high", "urgent"):
        priority = "normal"
    sla_map = get_setting("helpdesk", "priority_slas_hours", {"urgent": 4, "high": 12, "normal": 24, "low": 48})
    sla_hours = int((sla_map or {}).get(priority, 24))
    now = utc_now()

    with db_cursor(commit=True) as cur:
        code = f"TKT-{next_document_number(cur, 'support_ticket'):06d}"
        cur.execute(
            """
            INSERT INTO support_tickets
                (ticket_code, client_id, deliverable_id, subject, description, priority, sla_hours, due_at, status, assigned_to, created_by)
            VALUES (%s, %s, %s, %s, %s, %s, %s, %s, 'open', %s, %s)
            RETURNING *
            """,
            (code, client_id, deliverable_id, subject, description, priority, sla_hours, now + timedelta(hours=sla_hours), assigned_to, u["id"]),
        )
        tkt = cur.fetchone()
    log_audit("ticket_created", "support_ticket", tkt["id"], new_data={"ticket_code": code, "priority": priority})
    push_notification(title=f"Support Ticket {code}: {subject}", body=description[:150], link="/helpdesk", severity="warn" if priority in ("high", "urgent") else "info", role_code="pm")
    return jsonify({"ok": True, "ticket": tkt}), 201


@enterprise_bp.route("/helpdesk/api/tickets/<int:ticket_id>/reply", methods=["POST"])
@require_login
def api_reply_ticket(ticket_id: int):
    u = g.current_user
    tkt = query_one("SELECT * FROM support_tickets WHERE id = %s", (ticket_id,))
    if not tkt:
        return jsonify({"error": "Ticket not found"}), 404
    if not has_permission(u, "helpdesk", "edit"):
        return jsonify({"error": "Forbidden"}), 403

    data = request.get_json(silent=True) or {}
    body = (data.get("body") or "").strip()
    if not body:
        return jsonify({"error": "Reply body required"}), 400
    is_internal = bool(data.get("is_internal", False))
    label = f"{u['full_name']} ({u.get('role_name') or u['designation_name']})"

    with db_cursor(commit=True) as cur:
        cur.execute(
            "INSERT INTO ticket_replies (ticket_id, author_id, author_label, is_internal, body) VALUES (%s, %s, %s, %s, %s) RETURNING *",
            (ticket_id, u["id"], label, is_internal, body),
        )
        reply = cur.fetchone()
        cur.execute("UPDATE support_tickets SET updated_at = %s WHERE id = %s", (utc_now(), ticket_id))
    log_audit("ticket_replied", "support_ticket", ticket_id, new_data={"reply_id": reply["id"], "internal": is_internal})
    return jsonify({"ok": True, "reply": reply}), 201


@enterprise_bp.route("/helpdesk/api/tickets/<int:ticket_id>/status", methods=["POST"])
@require_module("helpdesk", "edit")
def api_update_ticket_status(ticket_id: int):
    data = request.get_json(silent=True) or {}
    status = data.get("status", "")
    if status not in ("open", "in_progress", "waiting_client", "resolved", "closed"):
        return jsonify({"error": "Invalid status"}), 400
    resolved_at = utc_now() if status in ("resolved", "closed") else None
    with db_cursor(commit=True) as cur:
        cur.execute(
            "UPDATE support_tickets SET status = %s, resolved_at = COALESCE(%s, resolved_at), updated_at = %s WHERE id = %s RETURNING *",
            (status, resolved_at, utc_now(), ticket_id),
        )
        tkt = cur.fetchone()
    if not tkt:
        return jsonify({"error": "Ticket not found"}), 404
    log_audit("ticket_status_updated", "support_ticket", ticket_id, new_data={"status": status})
    return jsonify({"ok": True, "ticket": tkt})


# ---------------------------------------------------------------------------
# 6. Internal Wiki / SOP Hub (Frappe Wiki Pattern)
# ---------------------------------------------------------------------------
def sync_sops_to_wiki() -> int:
    """Import EN & BN SOP markdown docs from docs/sop/* if not yet present in wiki_pages."""
    root = Path(__file__).resolve().parents[2] / "docs" / "sop"
    inserted = 0
    for lang in ("en", "bn"):
        folder = root / lang
        if not folder.exists():
            continue
        for md_file in sorted(folder.glob("*.md")):
            slug = f"sop-{lang}-{md_file.stem}"
            existing = query_one("SELECT id FROM wiki_pages WHERE slug = %s", (slug,))
            if existing:
                continue
            content = md_file.read_text(encoding="utf-8")
            first_line = next((ln.lstrip("# ").strip() for ln in content.splitlines() if ln.strip()), md_file.stem)
            with db_cursor(commit=True) as cur:
                cur.execute(
                    """
                    INSERT INTO wiki_pages (slug, title, category, lang, content_md, source_file)
                    VALUES (%s, %s, 'SOP', %s, %s, %s)
                    ON CONFLICT (slug) DO NOTHING
                    """,
                    (slug, first_line, lang, content, f"docs/sop/{lang}/{md_file.name}"),
                )
                inserted += cur.rowcount
    return inserted


_WIKI_BOOT_SYNCED = False


@enterprise_bp.route("/wiki")
@require_module("wiki", "view")
def wiki_home():
    global _WIKI_BOOT_SYNCED
    if not _WIKI_BOOT_SYNCED:
        sync_sops_to_wiki()
        _WIKI_BOOT_SYNCED = True
    q = (request.args.get("q") or "").strip().lower()
    lang = (request.args.get("lang") or "all").strip().lower()
    compare = request.args.get("compare") == "1"
    all_pages = query_all(
        """
        SELECT w.*, u.full_name AS editor_name
        FROM wiki_pages w
        LEFT JOIN users u ON u.id = w.updated_by
        WHERE w.archived_at IS NULL
        ORDER BY w.sort_order ASC, w.lang, w.slug
        """
    )
    pages = all_pages
    if q:
        pages = [p for p in pages if q in p["title"].lower() or q in p["content_md"].lower() or q in p["category"].lower()]
    if lang in ("en", "bn", "bilingual"):
        pages = [p for p in pages if p["lang"] == lang]
    selected_slug = (request.args.get("page") or "").strip()
    active_page = next((p for p in pages if p["slug"] == selected_slug), pages[0] if pages else None)

    by_id = {p["id"]: p for p in all_pages}
    children_map: dict[int | None, list[dict]] = {}
    for p in pages:
        pid = p.get("parent_id") if p.get("parent_id") in by_id else None
        children_map.setdefault(pid, []).append(p)
    tree_rows: list[dict] = []

    def _walk(pid: int | None, depth: int) -> None:
        for item in children_map.get(pid, []):
            tree_rows.append({"page": item, "depth": depth})
            if depth < 5:
                _walk(item["id"], depth + 1)

    _walk(None, 0)

    from app.markdown_utils import render_sop_markdown

    rendered = render_sop_markdown(active_page["content_md"]) if active_page else {"html": "", "toc": [], "read_minutes": 1, "word_count": 0}
    paired_page = None
    paired_rendered = None
    if active_page and active_page["lang"] in ("en", "bn"):
        other_lang = "bn" if active_page["lang"] == "en" else "en"
        base_stem = re.sub(r"^sop-(?:en|bn)-", "", active_page["slug"])
        num_match = re.match(r"^(\d+)-", base_stem)
        paired_slug = f"sop-{other_lang}-{base_stem}"
        paired_page = next((p for p in all_pages if p["slug"] == paired_slug), None)
        if not paired_page and num_match:
            prefix = f"sop-{other_lang}-{num_match.group(1)}-"
            paired_page = next((p for p in all_pages if p["slug"].startswith(prefix)), None)
        if paired_page and compare:
            paired_rendered = render_sop_markdown(paired_page["content_md"])

    active_links = []
    if active_page:
        active_links = query_all(
            """
            SELECT l.*, c.company_name AS client_name
            FROM wiki_page_links l
            LEFT JOIN clients c ON c.id = l.client_id
            WHERE l.page_id = %s
            ORDER BY l.id
            """,
            (active_page["id"],),
        )

    return render_template(
        "wiki.html",
        pages=pages,
        all_pages=all_pages,
        tree_rows=tree_rows,
        active_page=active_page,
        active_links=active_links,
        rendered=rendered,
        paired_page=paired_page,
        paired_rendered=paired_rendered,
        compare=compare,
        search_q=q,
        lang_filter=lang,
    )


@enterprise_bp.route("/wiki/api/preview", methods=["POST"])
@require_module("wiki", "view")
def api_preview_wiki_markdown():
    from app.markdown_utils import render_sop_markdown
    data = request.get_json(silent=True) or {}
    res = render_sop_markdown(data.get("content_md") or "")
    return jsonify({"ok": True, "html": str(res["html"]), "toc": res["toc"], "read_minutes": res["read_minutes"]})


def _wiki_subtree_depth(page_id: int) -> int:
    rows = query_all("SELECT id, parent_id FROM wiki_pages WHERE archived_at IS NULL")
    children: dict[int, list[int]] = {}
    for r in rows:
        if r.get("parent_id"):
            children.setdefault(int(r["parent_id"]), []).append(int(r["id"]))

    def _height(nid: int, seen: set[int]) -> int:
        if nid in seen:
            return 0
        seen.add(nid)
        kids = children.get(nid, [])
        if not kids:
            return 0
        return 1 + max(_height(k, seen) for k in kids)

    return _height(page_id, set())


@enterprise_bp.route("/wiki/api/pages", methods=["POST"])
@require_module("wiki", "edit")
def api_upsert_wiki_page():
    from app.utils import get_json_object

    data = get_json_object()
    slug = re.sub(r"[^a-z0-9-]", "-", (data.get("slug") or data.get("title") or "").strip().lower()).strip("-")
    title = (data.get("title") or "").strip()
    content_md = (data.get("content_md") or "").strip()
    if not slug or not title or not content_md:
        return jsonify({"error": "title, slug, and content_md are required"}), 400
    lang = data.get("lang", "en")
    if lang not in ("en", "bn", "bilingual"):
        lang = "en"

    parent_id = data.get("parent_id")
    if parent_id in ("", None, 0, "0"):
        parent_id = None
    else:
        try:
            parent_id = int(parent_id)
        except (TypeError, ValueError):
            return jsonify({"error": "Invalid parent_id"}), 400

    sort_order = int(data.get("sort_order") or 100)
    archived = data.get("archived")

    existing = query_one("SELECT id FROM wiki_pages WHERE slug = %s", (slug,))
    if parent_id is not None:
        if existing and parent_id == int(existing["id"]):
            return jsonify({"error": "Wiki page cannot be its own parent"}), 400
        anc_row = query_one(
            """
            WITH RECURSIVE up(id, parent_id, depth) AS (
                SELECT id, parent_id, 1 FROM wiki_pages WHERE id = %s
                UNION ALL
                SELECT w.id, w.parent_id, up.depth + 1
                FROM wiki_pages w JOIN up ON w.id = up.parent_id
                WHERE up.depth < 12
            )
            SELECT COUNT(*) AS hits, COALESCE(MAX(depth), 0) AS max_d,
                   BOOL_OR(id = %s) AS has_loop
            FROM up
            """,
            (parent_id, int(existing["id"]) if existing else -1),
        )
        if not anc_row or int(anc_row["hits"] or 0) == 0:
            return jsonify({"error": "Parent page not found"}), 404
        if anc_row.get("has_loop"):
            return jsonify({"error": "Wiki page cannot be its own ancestor"}), 400
        subtree_h = _wiki_subtree_depth(int(existing["id"])) if existing else 0
        if int(anc_row["max_d"] or 0) + 1 + subtree_h > 5:
            return jsonify({"error": "Wiki nesting is limited to 5 levels"}), 400

    try:
        with db_cursor(commit=True) as cur:
            cur.execute(
                """
                INSERT INTO wiki_pages (slug, title, category, lang, content_md, parent_id, sort_order, archived_at, version, updated_by, updated_at)
                VALUES (%s, %s, %s, %s, %s, %s, %s, %s, 1, %s, %s)
                ON CONFLICT (slug) DO UPDATE SET
                    title = EXCLUDED.title,
                    category = EXCLUDED.category,
                    lang = EXCLUDED.lang,
                    content_md = EXCLUDED.content_md,
                    parent_id = EXCLUDED.parent_id,
                    sort_order = EXCLUDED.sort_order,
                    archived_at = CASE
                        WHEN %s IS TRUE THEN NOW()
                        WHEN %s IS FALSE THEN NULL
                        ELSE wiki_pages.archived_at
                    END,
                    version = wiki_pages.version + 1,
                    updated_by = EXCLUDED.updated_by,
                    updated_at = EXCLUDED.updated_at
                RETURNING *
                """,
                (
                    slug,
                    title,
                    (data.get("category") or "SOP").strip(),
                    lang,
                    content_md,
                    parent_id,
                    sort_order,
                    utc_now() if archived is True else None,
                    g.current_user["id"],
                    utc_now(),
                    True if archived is True else None,
                    False if archived is False else None,
                ),
            )
            page = cur.fetchone()
            if "links" in data and isinstance(data["links"], list):
                cur.execute("DELETE FROM wiki_page_links WHERE page_id = %s", (page["id"],))
                for lnk in data["links"]:
                    if not isinstance(lnk, dict):
                        continue
                    dt = (lnk.get("deliverable_type") or "").strip() or None
                    cid = int(lnk["client_id"]) if lnk.get("client_id") else None
                    sk = (lnk.get("stage_key") or "").strip() or None
                    if dt or cid or sk:
                        cur.execute(
                            "INSERT INTO wiki_page_links (page_id, deliverable_type, client_id, stage_key) VALUES (%s, %s, %s, %s)",
                            (page["id"], dt, cid, sk),
                        )
            log_audit("wiki_page_saved", "wiki_page", page["id"], new_data={"slug": slug, "version": page["version"], "parent_id": parent_id}, cur=cur)
    except Exception as exc:
        msg = str(exc)
        if "Wiki" in msg or "ancestor" in msg or "5 levels" in msg:
            return jsonify({"error": msg}), 400
        raise
    return jsonify({"ok": True, "page": page}), 201


@enterprise_bp.route("/wiki/api/context-links")
@require_module("wiki", "view")
def api_wiki_context_links():
    dtype = (request.args.get("deliverable_type") or "").strip() or None
    stage_key = (request.args.get("stage_key") or "").strip() or None
    client_raw = (request.args.get("client_id") or "").strip()
    client_id = int(client_raw) if client_raw.isdigit() else None
    rows = query_all(
        """
        SELECT DISTINCT w.id, w.slug, w.title, w.category, w.lang
        FROM wiki_page_links l
        JOIN wiki_pages w ON w.id = l.page_id
        WHERE w.archived_at IS NULL
          AND (
              (%s::text IS NOT NULL AND l.deliverable_type = %s::text)
              OR (%s::int IS NOT NULL AND l.client_id = %s::int)
              OR (%s::text IS NOT NULL AND l.stage_key = %s::text)
          )
        ORDER BY w.title
        LIMIT 25
        """,
        (dtype, dtype, client_id, client_id, stage_key, stage_key),
    )
    return jsonify({"ok": True, "pages": rows})


# ---------------------------------------------------------------------------
# 7. Leave & Holiday Calendar + Shift Swaps
# ---------------------------------------------------------------------------
@enterprise_bp.route("/leave-calendar")
@require_module("attendance", "view")
def leave_calendar():
    month_param = (request.args.get("month") or today_dhaka().strftime("%Y-%m")).strip()
    try:
        year, month = [int(x) for x in month_param.split("-")[:2]]
        first_day = date(year, month, 1)
    except Exception:
        first_day = today_dhaka().replace(day=1)
        year, month = first_day.year, first_day.month
        month_param = first_day.strftime("%Y-%m")

    last_day_num = calendar.monthrange(year, month)[1]
    last_day = date(year, month, last_day_num)

    holidays = query_all("SELECT * FROM holidays WHERE holiday_date BETWEEN %s AND %s", (first_day, last_day))
    hol_map = {h["holiday_date"].isoformat(): h for h in holidays}
    leaves = query_all(
        """
        SELECT lr.*, e.full_name AS employee_name
        FROM leave_requests lr
        JOIN employees e ON e.id = lr.employee_id
        WHERE lr.leave_date BETWEEN %s AND %s
        ORDER BY lr.leave_date
        """,
        (first_day, last_day),
    )
    leaves_by_day: dict[str, list[dict]] = {}
    for lv in leaves:
        leaves_by_day.setdefault(lv["leave_date"].isoformat(), []).append(lv)

    swaps = query_all(
        """
        SELECT ss.*, er.full_name AS requester_name, et.full_name AS target_name, s.name AS shift_name
        FROM shift_swap_requests ss
        JOIN employees er ON er.id = ss.requester_id
        LEFT JOIN employees et ON et.id = ss.target_employee_id
        LEFT JOIN shifts s ON s.id = ss.target_shift_id
        ORDER BY ss.id DESC LIMIT 50
        """
    )
    employees = query_all("SELECT id, full_name FROM employees WHERE status = 'active' ORDER BY full_name")
    shifts = query_all("SELECT id, name, start_time, end_time FROM shifts ORDER BY id")

    days = []
    for dnum in range(1, last_day_num + 1):
        d = date(year, month, dnum)
        iso = d.isoformat()
        days.append({
            "date": iso,
            "day": dnum,
            "weekday": d.strftime("%a"),
            "is_friday": d.strftime("%A") == "Friday",
            "holiday": hol_map.get(iso),
            "leaves": leaves_by_day.get(iso, []),
        })

    return render_template(
        "leave_calendar.html",
        month_key=month_param,
        days=days,
        swaps=swaps,
        employees=employees,
        shifts=shifts,
    )


@enterprise_bp.route("/attendance/api/shift-swaps", methods=["POST"])
@require_module("attendance", "create")
def api_request_shift_swap():
    data = request.get_json(silent=True) or {}
    emp = query_one("SELECT id FROM employees WHERE user_id = %s", (g.current_user["id"],))
    manager = has_permission(g.current_user, "attendance", "approve")
    try:
        req_id = int(data.get("requester_id") or (emp["id"] if emp else 0))
        swap_date = date.fromisoformat(str(data.get("swap_date") or ""))
        swap_end = date.fromisoformat(str(data["swap_end_date"])) if data.get("swap_end_date") else swap_date
    except (TypeError, ValueError):
        return jsonify({"error": "requester_id and a valid swap_date (YYYY-MM-DD) are required"}), 400
    if not req_id:
        return jsonify({"error": "requester_id and swap_date required"}), 400
    if not manager and (not emp or emp["id"] != req_id):
        return jsonify({"error": "You can only request a shift swap for yourself"}), 403
    if not query_one("SELECT id FROM employees WHERE id = %s", (req_id,)):
        return jsonify({"error": "Employee not found"}), 404
    today = today_dhaka()
    if swap_date < today - timedelta(days=31) or swap_date > today + timedelta(days=90) or swap_end < swap_date or (swap_end - swap_date).days > 30:
        return jsonify({"error": "swap dates must be within -31/+90 days of today and span at most 31 days"}), 400
    with db_cursor(commit=True) as cur:
        cur.execute(
            """
            INSERT INTO shift_swap_requests
                (requester_id, target_employee_id, swap_date, swap_end_date, target_shift_id, reason, creator_user_id)
            VALUES (%s, %s, %s, %s, %s, %s, %s)
            RETURNING *
            """,
            (
                req_id,
                data.get("target_employee_id") or None,
                swap_date,
                swap_end,
                data.get("target_shift_id") or None,
                (data.get("reason") or "").strip()[:500],
                g.current_user["id"],
            ),
        )
        row = cur.fetchone()
        log_audit("shift_swap_requested", "shift_swap", row["id"], new_data={"swap_date": swap_date.isoformat(), "swap_end_date": swap_end.isoformat()}, cur=cur)
    return jsonify({"ok": True, "shift_swap": row}), 201


@enterprise_bp.route("/attendance/api/shift-swaps/<int:swap_id>/decide", methods=["POST"])
@require_module("attendance", "approve")
def api_decide_shift_swap(swap_id: int):
    row = query_one("SELECT * FROM shift_swap_requests WHERE id = %s", (swap_id,))
    if not row:
        return jsonify({"error": "Shift swap request not found"}), 404
    if row["creator_user_id"] == g.current_user["id"]:
        return jsonify({"error": "Dual-control violation: cannot approve own shift swap"}), 403
    if row["status"] != "pending":
        return jsonify({"error": f"Already {row['status']}"}), 409
    data = request.get_json(silent=True) or {}
    decision = data.get("decision", "approved")
    if decision not in ("approved", "rejected"):
        return jsonify({"error": "decision must be approved or rejected"}), 400
    with db_cursor(commit=True) as cur:
        cur.execute(
            """
            UPDATE shift_swap_requests
            SET status = %s, approver_user_id = %s, decided_at = %s
            WHERE id = %s AND status = 'pending' AND creator_user_id <> %s
            RETURNING *
            """,
            (decision, g.current_user["id"], utc_now(), swap_id, g.current_user["id"]),
        )
        updated = cur.fetchone()
        if not updated:
            return jsonify({"error": "Shift swap already decided or dual-control conflict"}), 409
        if decision == "approved" and updated.get("target_employee_id"):
            swap_start = updated["swap_date"]
            swap_end = updated.get("swap_end_date") or swap_start
            cur.execute(
                "SELECT shift_id FROM shift_assignments WHERE employee_id = %s AND effective_from <= %s ORDER BY effective_from DESC LIMIT 1",
                (updated["requester_id"], swap_start),
            )
            prev_sh = cur.fetchone()
            cur.execute(
                "SELECT shift_id FROM shift_assignments WHERE employee_id = %s ORDER BY effective_from DESC LIMIT 1",
                (updated["target_employee_id"],),
            )
            tgt_sh = cur.fetchone()
            if tgt_sh:
                cur.execute(
                    "INSERT INTO shift_assignments (employee_id, shift_id, effective_from, effective_to) VALUES (%s, %s, %s, %s)",
                    (updated["requester_id"], tgt_sh["shift_id"], swap_start, swap_end),
                )
                if prev_sh:
                    cur.execute(
                        "INSERT INTO shift_assignments (employee_id, shift_id, effective_from) VALUES (%s, %s, %s)",
                        (updated["requester_id"], prev_sh["shift_id"], swap_end + timedelta(days=1)),
                    )
        log_audit(f"shift_swap_{decision}", "shift_swap", swap_id, cur=cur)
    return jsonify({"ok": True, "shift_swap": updated})


# ---------------------------------------------------------------------------
# 8. Vendors & Purchase Orders (Frappe Buying / AP Pattern)
# ---------------------------------------------------------------------------
@enterprise_bp.route("/vendors")
@require_module("vendors", "view")
def vendors_home():
    vendors = query_all("SELECT * FROM vendors ORDER BY id DESC LIMIT 500")
    pos = query_all(
        """
        SELECT po.*, v.name AS vendor_name, v.vendor_type, p.title AS project_title
        FROM purchase_orders po
        JOIN vendors v ON v.id = po.vendor_id
        LEFT JOIN projects p ON p.id = po.project_id
        ORDER BY po.id DESC
        LIMIT 500
        """
    )
    projects = query_all("SELECT id, title FROM projects ORDER BY id DESC LIMIT 300")
    return render_template("vendors.html", vendors=vendors, purchase_orders=pos, projects=projects)


@enterprise_bp.route("/vendors/api/vendors", methods=["POST"])
@require_module("vendors", "create")
def api_create_vendor():
    data = request.get_json(silent=True) or {}
    name = (data.get("name") or "").strip()
    if not name:
        return jsonify({"error": "Vendor name is required"}), 400
    vtype = data.get("vendor_type", "freelancer")
    if vtype not in ("freelancer", "hardware", "software", "agency", "other"):
        vtype = "freelancer"
    code = f"VND-{uuid.uuid4().hex[:5].upper()}"
    with db_cursor(commit=True) as cur:
        cur.execute(
            """
            INSERT INTO vendors (vendor_code, name, vendor_type, contact_name, email, phone, payment_method, currency, notes)
            VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s)
            RETURNING *
            """,
            (
                code,
                name,
                vtype,
                (data.get("contact_name") or "").strip(),
                (data.get("email") or "").strip(),
                (data.get("phone") or "").strip(),
                (data.get("payment_method") or "Bank / bKash").strip(),
                data.get("currency", "BDT"),
                (data.get("notes") or "").strip(),
            ),
        )
        v = cur.fetchone()
        log_audit("vendor_created", "vendor", v["id"], new_data={"vendor_code": code, "name": name}, cur=cur)
    return jsonify({"ok": True, "vendor": v}), 201


@enterprise_bp.route("/vendors/api/purchase-orders", methods=["POST"])
@require_module("vendors", "create")
def api_create_po():
    data = request.get_json(silent=True) or {}
    try:
        vendor_id = int(data.get("vendor_id"))
    except (TypeError, ValueError):
        return jsonify({"error": "vendor_id must be an integer"}), 400
    vendor = query_one("SELECT id, currency FROM vendors WHERE id = %s", (vendor_id,))
    if not vendor:
        return jsonify({"error": "Vendor not found"}), 404
    desc = (data.get("description") or "").strip()[:500]
    try:
        amt = d2(data.get("amount", 0))
        ait_pct = d2(data.get("ait_tds_percent", 0))
        project_id = int(data["project_id"]) if data.get("project_id") else None
        expected_date = date.fromisoformat(str(data["expected_date"])) if data.get("expected_date") else None
    except (InvalidOperation, ValueError, TypeError):
        return jsonify({"error": "Invalid amount, ait_tds_percent, project_id or expected_date"}), 400
    if not desc or amt <= Decimal("0.00"):
        return jsonify({"error": "description and positive amount required"}), 400
    if ait_pct < Decimal("0.00") or ait_pct > Decimal("100.00"):
        return jsonify({"error": "ait_tds_percent must be between 0 and 100"}), 400
    if project_id is not None and not query_one("SELECT id FROM projects WHERE id = %s", (project_id,)):
        return jsonify({"error": "Project not found"}), 404

    curr = (data.get("currency") or vendor.get("currency") or "BDT").strip().upper()
    if vendor.get("currency") and curr != vendor["currency"]:
        return jsonify({"error": f"PO currency {curr} does not match vendor currency {vendor['currency']}"}), 400
    try:
        fx_rate = resolve_fx_rate(curr, override_rate=data.get("fx_rate_to_bdt"))
    except MissingFXRateError as exc:
        return jsonify({"error": str(exc)}), 422
    except ValueError as exc:
        return jsonify({"error": str(exc)}), 400
    amt_bdt = d2(amt * fx_rate)
    with db_cursor(commit=True) as cur:
        po_num = f"PO-{today_dhaka().strftime('%Y%m')}-{next_document_number(cur, 'purchase_order'):06d}"
        cur.execute(
            """
            INSERT INTO purchase_orders
                (po_number, vendor_id, project_id, description, currency, amount, fx_rate_to_bdt, amount_bdt, expected_date, status, created_by, ait_tds_percent)
            VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, 'draft', %s, %s)
            RETURNING *
            """,
            (po_num, vendor_id, project_id, desc, curr, amt, fx_rate, amt_bdt, expected_date, g.current_user["id"], ait_pct),
        )
        po = cur.fetchone()
        audit_new = {"po_number": po_num, "amount_bdt": str(amt_bdt), "ait_tds_percent": str(ait_pct)}
        audit_new.update(fx_audit_meta(curr, data.get("fx_rate_to_bdt"), fx_rate, None, cur))
        log_audit("po_created", "purchase_order", po["id"], new_data=audit_new, cur=cur)
    return jsonify({"ok": True, "purchase_order": po}), 201


def _po_accounts() -> tuple[dict | None, dict | None, dict | None]:
    """Expense (5400), accounts payable (2010) and TDS payable (2200); no silent fallback to payroll accounts."""
    return (
        query_one("SELECT id FROM accounts WHERE code = '5400'"),
        query_one("SELECT id FROM accounts WHERE code = '2010'"),
        query_one("SELECT id FROM accounts WHERE code = '2200'"),
    )


@enterprise_bp.route("/vendors/api/purchase-orders/<int:po_id>/post-bill", methods=["POST"])
@require_module("vendors", "approve")
def api_post_po_bill(po_id: int):
    exp_acc, ap_acc, tds_acc = _po_accounts()
    if not exp_acc or not ap_acc:
        return jsonify({"error": "Chart of accounts is missing expense (5400) or accounts payable (2010); vendor bills are never posted to payroll accounts"}), 409

    with db_cursor(commit=True) as cur:
        cur.execute(
            "SELECT po.*, v.name AS vendor_name FROM purchase_orders po JOIN vendors v ON v.id = po.vendor_id WHERE po.id = %s FOR UPDATE OF po",
            (po_id,),
        )
        po = cur.fetchone()
        if not po:
            return jsonify({"error": "Purchase order not found"}), 404
        if po["status"] in ("billed", "paid", "voided"):
            return jsonify({"error": f"Cannot post bill from status {po['status']}"}), 409
        if po.get("created_by") == g.current_user["id"]:
            return jsonify({"error": "Dual-control violation: PO creator cannot approve and post bill for their own purchase order"}), 403

        amt_bdt = d2(po["amount_bdt"])
        ait_pct = d2(po.get("ait_tds_percent") or 0)
        ait_fx = d2(po["amount"] * ait_pct / Decimal("100.00")) if ait_pct > 0 else Decimal("0.00")
        ait_bdt = min(d2(ait_fx * d4(po["fx_rate_to_bdt"])), amt_bdt) if ait_fx > 0 else Decimal("0.00")
        if ait_bdt > Decimal("0.00") and not tds_acc:
            return jsonify({"error": "Chart of accounts is missing tax payable account 2200 for vendor AIT/TDS"}), 409
        net_bdt = d2(amt_bdt - ait_bdt)
        net_fx = d2(po["amount"] - ait_fx)
        lines = [
            {"account_id": exp_acc["id"], "debit_bdt": amt_bdt, "credit_bdt": 0, "currency": po["currency"], "amount_fx": po["amount"], "fx_rate": po["fx_rate_to_bdt"], "memo": po["description"]},
            {"account_id": ap_acc["id"], "debit_bdt": 0, "credit_bdt": net_bdt, "currency": po["currency"], "amount_fx": net_fx, "fx_rate": po["fx_rate_to_bdt"], "memo": f"AP {po['vendor_name']}"},
        ]
        if ait_bdt > Decimal("0.00"):
            lines.append({"account_id": tds_acc["id"], "debit_bdt": 0, "credit_bdt": ait_bdt, "currency": po["currency"], "amount_fx": ait_fx, "fx_rate": po["fx_rate_to_bdt"], "memo": f"AIT/TDS {ait_pct}% {po['po_number']}"})
        je_id = post_balanced_journal(cur, today_dhaka(), "purchase_order", po_id, f"PO Bill {po['po_number']} ({po['vendor_name']})", lines, g.current_user["id"])
        cur.execute(
            """
            INSERT INTO expenses (expense_date, category, description, currency, amount, fx_rate_to_bdt, amount_bdt, project_id, status, creator_id, approver_id, journal_entry_id)
            VALUES (%s, 'vendor_po', %s, %s, %s, %s, %s, %s, 'approved', %s, %s, %s)
            RETURNING id
            """,
            (today_dhaka(), f"{po['vendor_name']} - {po['po_number']}: {po['description']}", po["currency"], po["amount"], po["fx_rate_to_bdt"], amt_bdt, po["project_id"], po["created_by"] or g.current_user["id"], g.current_user["id"], je_id),
        )
        exp_id = cur.fetchone()["id"]
        cur.execute(
            "UPDATE purchase_orders SET status = 'billed', expense_id = %s, journal_entry_id = %s, approved_by = %s, ait_tds_bdt = %s WHERE id = %s RETURNING *",
            (exp_id, je_id, g.current_user["id"], ait_bdt, po_id),
        )
        updated = cur.fetchone()
        log_audit("po_billed", "purchase_order", po_id, new_data={"expense_id": exp_id, "journal_entry_id": je_id, "ait_tds_bdt": str(ait_bdt), "net_payable_bdt": str(net_bdt)}, cur=cur)
    return jsonify({"ok": True, "purchase_order": updated, "expense_id": exp_id, "journal_entry_id": je_id})


@enterprise_bp.route("/vendors/api/purchase-orders/<int:po_id>/pay", methods=["POST"])
@require_module("vendors", "approve")
def api_pay_po_bill(po_id: int):
    """Settle a posted vendor bill: DR 2010 Accounts Payable (net of AIT/TDS) / CR cash or bank."""
    data = request.get_json(silent=True) or {}
    cash_code = str(data.get("account_code") or "1010").strip()
    if cash_code not in ("1010", "1020", "1030"):
        return jsonify({"error": "account_code must be 1010, 1020 or 1030"}), 400
    reference = (data.get("reference") or "").strip()[:120]
    if not reference:
        return jsonify({"error": "A bank / wallet payment reference is required"}), 400
    cash_acc = query_one("SELECT id FROM accounts WHERE code = %s AND account_type = 'ASSET'", (cash_code,))
    ap_acc = query_one("SELECT id FROM accounts WHERE code = '2010'")
    if not cash_acc or not ap_acc:
        return jsonify({"error": "Chart of accounts is missing the cash or accounts payable (2010) account"}), 409
    with db_cursor(commit=True) as cur:
        cur.execute("SELECT po.*, v.name AS vendor_name FROM purchase_orders po JOIN vendors v ON v.id = po.vendor_id WHERE po.id = %s FOR UPDATE OF po", (po_id,))
        po = cur.fetchone()
        if not po:
            return jsonify({"error": "Purchase order not found"}), 404
        if po["status"] != "billed":
            return jsonify({"error": f"Only billed purchase orders can be paid (status is {po['status']})"}), 409
        if po.get("created_by") == g.current_user["id"]:
            return jsonify({"error": "Dual-control violation: the PO creator cannot pay their own purchase order"}), 403
        if po.get("approved_by") == g.current_user["id"]:
            return jsonify({"error": "Dual-control violation: the user who approved and billed this purchase order cannot also pay it"}), 403
        net_bdt = d2(d2(po["amount_bdt"]) - d2(po.get("ait_tds_bdt") or 0))
        ait_fx = d2(po["amount"] * d2(po.get("ait_tds_percent") or 0) / Decimal("100.00"))
        net_fx = d2(po["amount"] - ait_fx)
        je_id = post_balanced_journal(
            cur,
            today_dhaka(),
            "purchase_order_payment",
            po_id,
            f"Pay vendor bill {po['po_number']} ({po['vendor_name']}) ref {reference}",
            [
                {"account_id": ap_acc["id"], "debit_bdt": net_bdt, "credit_bdt": 0, "currency": po["currency"], "amount_fx": net_fx, "fx_rate": po["fx_rate_to_bdt"], "memo": f"Settle AP {po['po_number']}"},
                {"account_id": cash_acc["id"], "debit_bdt": 0, "credit_bdt": net_bdt, "currency": po["currency"], "amount_fx": net_fx, "fx_rate": po["fx_rate_to_bdt"], "memo": f"Vendor payment {reference}"},
            ],
            g.current_user["id"],
        )
        cur.execute(
            """
            UPDATE purchase_orders SET status = 'paid', payment_journal_entry_id = %s, paid_by = %s, paid_at = (NOW() AT TIME ZONE 'UTC')
            WHERE id = %s RETURNING *
            """,
            (je_id, g.current_user["id"], po_id),
        )
        updated = cur.fetchone()
        if po["expense_id"]:
            cur.execute("UPDATE expenses SET status = 'paid', paid_by = %s, paid_at = (NOW() AT TIME ZONE 'UTC') WHERE id = %s", (g.current_user["id"], po["expense_id"]))
        log_audit("po_paid", "purchase_order", po_id, new_data={"journal_entry_id": je_id, "net_bdt": str(net_bdt), "reference": reference}, cur=cur)
    return jsonify({"ok": True, "purchase_order": updated, "journal_entry_id": je_id})


@enterprise_bp.route("/vendors/api/purchase-orders/<int:po_id>/void", methods=["POST"])
@require_module("vendors", "approve")
def api_void_po(po_id: int):
    data = request.get_json(silent=True) or {}
    reason = (data.get("reason") or "").strip()[:500]
    if not reason:
        return jsonify({"error": "A void reason is required"}), 400

    with db_cursor(commit=True) as cur:
        cur.execute("SELECT * FROM purchase_orders WHERE id = %s FOR UPDATE", (po_id,))
        po = cur.fetchone()
        if not po:
            return jsonify({"error": "Purchase order not found"}), 404
        if po["status"] == "voided":
            return jsonify({"ok": True, "status": "voided"})
        if po["status"] == "paid":
            return jsonify({"error": "A paid purchase order cannot be voided; reverse the vendor payment first"}), 409
        if po["journal_entry_id"] and po.get("created_by") == g.current_user["id"]:
            return jsonify({"error": "Dual-control violation: the creator cannot void their own billed purchase order"}), 403
        if po["journal_entry_id"]:
            cur.execute("SELECT * FROM journal_lines WHERE journal_entry_id = %s", (po["journal_entry_id"],))
            orig = cur.fetchall()
            if orig:
                rev = [
                    {
                        "account_id": l["account_id"],
                        "debit_bdt": l["credit_bdt"],
                        "credit_bdt": l["debit_bdt"],
                        "currency": l["currency"],
                        "amount_fx": l["amount_fx"],
                        "fx_rate": l["fx_rate"],
                        "memo": f"Void PO {po['po_number']}",
                    }
                    for l in orig
                ]
                post_balanced_journal(
                    cur, today_dhaka(), "purchase_order_void", po_id, f"Void {po['po_number']}: {reason}", rev,
                    g.current_user["id"], reversed_entry_id=po["journal_entry_id"],
                )
        if po["expense_id"]:
            cur.execute("UPDATE expenses SET status = 'voided' WHERE id = %s", (po["expense_id"],))
        cur.execute(
            "UPDATE purchase_orders SET status = 'voided', void_reason = %s, voided_by = %s WHERE id = %s RETURNING *",
            (reason, g.current_user["id"], po_id),
        )
        updated = cur.fetchone()
        log_audit("po_voided", "purchase_order", po_id, old_data={"status": po["status"]}, new_data={"status": "voided", "reason": reason}, cur=cur)
    return jsonify({"ok": True, "purchase_order": updated})


@enterprise_bp.route("/leave-calendar/api/leaves", methods=["POST"])
@require_login
def api_create_leave_request():
    data = request.get_json(silent=True) or {}
    can_proxy = is_superadmin_user(g.current_user) or has_permission(g.current_user, "attendance", "approve")
    own_emp = query_one("SELECT id FROM employees WHERE user_id = %s", (g.current_user["id"],))
    emp_id = data.get("employee_id") if can_proxy and data.get("employee_id") else (own_emp["id"] if own_emp else None)
    leave_date = (data.get("leave_date") or "").strip()
    leave_type = (data.get("leave_type") or "casual").strip().lower()
    if leave_type not in ("casual", "sick", "annual", "unpaid"):
        return jsonify({"error": "leave_type must be casual, sick, annual, or unpaid"}), 400
    if not emp_id or not leave_date:
        return jsonify({"error": "employee_id and leave_date are required"}), 400
    try:
        date.fromisoformat(leave_date)
    except ValueError:
        return jsonify({"error": "leave_date must be YYYY-MM-DD"}), 400
    if not query_one("SELECT id FROM employees WHERE id = %s", (emp_id,)):
        return jsonify({"error": "Employee not found"}), 404
    with db_cursor(commit=True) as cur:
        cur.execute(
            """
            INSERT INTO leave_requests (employee_id, leave_date, leave_type, reason, status)
            VALUES (%s, %s, %s, %s, 'pending')
            RETURNING *
            """,
            (emp_id, leave_date, leave_type, (data.get("reason") or "").strip()),
        )
        row = cur.fetchone()
        log_audit("leave_requested", "leave_request", row["id"], new_data={"employee_id": emp_id, "leave_date": leave_date, "leave_type": leave_type}, cur=cur)
    return jsonify({"ok": True, "leave_request": row}), 201


@enterprise_bp.route("/leave-calendar/api/leaves/<int:leave_id>/decide", methods=["POST"])
@require_module("attendance", "approve")
def api_decide_leave_request(leave_id: int):
    data = request.get_json(silent=True) or {}
    decision = (data.get("decision") or "approved").strip()
    if decision not in ("approved", "rejected"):
        return jsonify({"error": "decision must be approved or rejected"}), 400
    now = utc_now()
    approver_emp = query_one("SELECT id FROM employees WHERE user_id = %s", (g.current_user["id"],))
    with db_cursor(commit=True) as cur:
        cur.execute("SELECT * FROM leave_requests WHERE id = %s FOR UPDATE", (leave_id,))
        lr = cur.fetchone()
        if not lr:
            return jsonify({"error": "Leave request not found"}), 404
        if lr["status"] != "pending":
            return jsonify({"error": f"Leave request already {lr['status']}"}), 409
        if approver_emp and approver_emp["id"] == lr["employee_id"]:
            return jsonify({"error": "Dual-control violation: you cannot decide your own leave request"}), 403
        if decision == "approved":
            cur.execute(
                "SELECT locked_by_payroll FROM attendance_days WHERE employee_id = %s AND work_date = %s",
                (lr["employee_id"], lr["leave_date"]),
            )
            day = cur.fetchone()
            if day and day["locked_by_payroll"]:
                return jsonify({"error": "Attendance for that day is locked by a finalized payroll run"}), 409
        cur.execute(
            "UPDATE leave_requests SET status = %s, approved_by = %s, decided_at = %s WHERE id = %s RETURNING *",
            (decision, g.current_user["id"], now, leave_id),
        )
        updated = cur.fetchone()
        if decision == "approved":
            cur.execute(
                """
                INSERT INTO attendance_days (employee_id, work_date, status, source)
                VALUES (%s, %s, 'on_leave', 'manual')
                ON CONFLICT (employee_id, work_date) DO UPDATE SET status = 'on_leave', source = 'manual'
                WHERE attendance_days.locked_by_payroll = FALSE
                """,
                (lr["employee_id"], lr["leave_date"]),
            )
        log_audit(f"leave_{decision}", "leave_request", leave_id, cur=cur)
    return jsonify({"ok": True, "leave_request": updated})


@enterprise_bp.route("/leave-calendar/api/holidays", methods=["POST"])
@require_module("attendance", "approve")
def api_create_holiday():
    data = request.get_json(silent=True) or {}
    name = (data.get("name") or "").strip()[:120]
    try:
        hdate = date.fromisoformat((data.get("holiday_date") or "").strip())
    except ValueError:
        return jsonify({"error": "holiday_date must be YYYY-MM-DD"}), 400
    if not name:
        return jsonify({"error": "holiday_date and name are required"}), 400
    today = today_dhaka()
    if hdate < today - timedelta(days=60) or hdate > today + timedelta(days=800):
        return jsonify({"error": "holiday_date must be within the last 60 days or the next ~2 years"}), 400
    with db_cursor(commit=True) as cur:
        cur.execute("SELECT * FROM holidays WHERE holiday_date = %s FOR UPDATE", (hdate,))
        existing = cur.fetchone()
        if existing:
            if existing["name"] == name:
                return jsonify({"ok": True, "holiday": existing}), 200
            if not data.get("overwrite"):
                return jsonify({"error": f"A holiday already exists on {hdate}: '{existing['name']}'. Pass overwrite=true to rename it."}), 409
            cur.execute("UPDATE holidays SET name = %s WHERE id = %s RETURNING *", (name, existing["id"]))
        else:
            cur.execute("INSERT INTO holidays (holiday_date, name) VALUES (%s, %s) RETURNING *", (hdate, name))
        row = cur.fetchone()
        log_audit(
            "holiday_created" if not existing else "holiday_renamed", "holiday", row["id"],
            old_data={"name": existing["name"]} if existing else None,
            new_data={"holiday_date": hdate.isoformat(), "name": name},
            cur=cur,
        )
    return jsonify({"ok": True, "holiday": row}), 201
