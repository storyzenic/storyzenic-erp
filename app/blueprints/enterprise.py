"""Enterprise Modules (Frappe & Odoo Patterns): Chatter, Activities, Automations, PDF/Print, E-Sign, Helpdesk, Wiki, Leave Calendar, Vendors/POs."""
from __future__ import annotations

import calendar
from datetime import date, datetime, timedelta
from decimal import Decimal
from pathlib import Path
import re
import secrets
import uuid

from flask import Blueprint, Response, abort, g, jsonify, render_template, request
from psycopg.types.json import Jsonb

from app.audit import log_audit, push_notification
from app.automation_engine import (
    SUPPORTED_ACTIONS,
    SUPPORTED_TRIGGERS,
    process_pending_automation_runs,
)
from app.blueprints.accounting import post_balanced_journal
from app.db import db_cursor, query_all, query_one
from app.pdf_engine import build_invoice_pdf, build_payslip_pdf, build_proposal_pdf
from app.rbac import has_permission, require_login, require_module
from app.settings_engine import get_setting
from app.utils import d2, d4, today_dhaka, utc_now

enterprise_bp = Blueprint("enterprise", __name__)

CHATTER_ENTITIES = ("lead", "proposal", "client", "contract", "project", "deliverable", "invoice", "vendor", "support_ticket")
ACTIVITY_TYPES = ("call", "email", "meeting", "follow_up", "qc_review")


# ---------------------------------------------------------------------------
# 1. Universal Chatter & Scheduled Activities (Odoo Pattern)
# ---------------------------------------------------------------------------
_CHATTER_ENTITY_MODULE = {
    "lead": "crm",
    "proposal": "crm",
    "client": "clients",
    "contract": "clients",
    "project": "production",
    "deliverable": "production",
    "invoice": "accounting",
    "vendor": "vendors",
    "support_ticket": "helpdesk",
    "ticket": "helpdesk",
    "asset": "assets",
}


def _check_chatter_access(entity_type: str, action: str = "view") -> bool:
    from app.rbac import ROLE_OWNER, has_permission
    user = g.current_user
    if not user or user["designation_code"] == "client":
        return False
    if user["designation_code"] == ROLE_OWNER:
        return True
    mod = _CHATTER_ENTITY_MODULE.get(entity_type, "admin")
    return has_permission(user, mod, action)


@enterprise_bp.route("/api/chatter/<entity_type>/<int:entity_id>", methods=["GET"])
@require_login
def api_get_chatter(entity_type: str, entity_id: int):
    if g.current_user["designation_code"] == "client":
        return jsonify({"error": "Forbidden"}), 403
    if entity_type not in CHATTER_ENTITIES:
        return jsonify({"error": "Invalid entity_type"}), 400
    if not _check_chatter_access(entity_type, "view"):
        return jsonify({"error": "Forbidden: missing module access for chatter"}), 403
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
    if g.current_user["designation_code"] == "client":
        return jsonify({"error": "Clients cannot post internal chatter"}), 403
    if entity_type not in CHATTER_ENTITIES:
        return jsonify({"error": "Invalid entity_type"}), 400
    if not _check_chatter_access(entity_type, "view"):
        return jsonify({"error": "Forbidden: missing module access for chatter"}), 403

    data = request.get_json(silent=True) or {}
    body = (data.get("body") or "").strip()
    if not body:
        return jsonify({"error": "Message body is required"}), 400

    # Resolve @mentions against active internal users (username before @ or handle match)
    tokens = {t.lower() for t in re.findall(r"@([a-zA-Z0-9._-]+)", body)}
    mentioned_ids: list[int] = []
    if tokens:
        users = query_all("SELECT id, email, full_name FROM users WHERE status = 'active'")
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

    for uid in mentioned_ids:
        push_notification(
            title=f"{g.current_user['full_name']} mentioned you on {entity_type} #{entity_id}",
            body=body[:180],
            link="/",
            severity="info",
            user_id=uid,
        )
    log_audit("chatter_message_posted", entity_type, entity_id, new_data={"message_id": msg["id"], "mentions": mentioned_ids})
    return jsonify({"ok": True, "message": msg}), 201


@enterprise_bp.route("/api/chatter/<entity_type>/<int:entity_id>/activity", methods=["POST"])
@require_login
def api_create_activity(entity_type: str, entity_id: int):
    if g.current_user["designation_code"] == "client":
        return jsonify({"error": "Forbidden"}), 403
    if entity_type not in CHATTER_ENTITIES:
        return jsonify({"error": "Invalid entity_type"}), 400
    if not _check_chatter_access(entity_type, "edit"):
        return jsonify({"error": "Forbidden: missing module access for activity"}), 403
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
    log_audit("activity_scheduled", entity_type, entity_id, new_data={"activity_id": act["id"], "type": atype, "summary": summary})
    return jsonify({"ok": True, "activity": act}), 201


@enterprise_bp.route("/api/activities/<int:activity_id>/done", methods=["POST"])
@require_login
def api_mark_activity_done(activity_id: int):
    if g.current_user["designation_code"] == "client":
        return jsonify({"error": "Forbidden"}), 403
    act = query_one("SELECT * FROM scheduled_activities WHERE id = %s", (activity_id,))
    if not act:
        return jsonify({"error": "Activity not found"}), 404
    if not _check_chatter_access(act["entity_type"], "edit"):
        return jsonify({"error": "Forbidden: missing module access for activity"}), 403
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
    return render_template(
        "automations.html",
        rules=rules,
        runs=runs,
        triggers=SUPPORTED_TRIGGERS,
        actions=SUPPORTED_ACTIONS,
    )


@enterprise_bp.route("/api/automations/rules", methods=["POST"])
@require_module("admin", "edit")
def api_create_automation_rule():
    data = request.get_json(silent=True) or {}
    name = (data.get("name") or "").strip()
    trig = data.get("trigger_event", "")
    act = data.get("action_type", "")
    if not name or trig not in SUPPORTED_TRIGGERS or act not in SUPPORTED_ACTIONS:
        return jsonify({"error": "Valid name, trigger_event, and action_type required"}), 400

    cond = data.get("condition_json") or {}
    acfg = data.get("action_config_json") or {}
    with db_cursor(commit=True) as cur:
        cur.execute(
            """
            INSERT INTO automation_rules (name, trigger_event, condition_json, action_type, action_config_json, is_enabled, created_by)
            VALUES (%s, %s, %s, %s, %s, %s, %s)
            RETURNING *
            """,
            (name, trig, Jsonb(cond), act, Jsonb(acfg), bool(data.get("is_enabled", True)), g.current_user["id"]),
        )
        rule = cur.fetchone()
    log_audit("automation_rule_created", "automation_rule", rule["id"], new_data={"name": name, "trigger": trig, "action": act})
    return jsonify({"ok": True, "rule": rule}), 201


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
def _can_view_invoice(inv: dict) -> bool:
    u = g.current_user
    if has_permission(u, "accounting", "view"):
        return True
    return u["designation_code"] == "client" and u.get("client_id") == inv["client_id"] and inv["status"] != "voided"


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
    lines = query_all("SELECT * FROM invoice_lines WHERE invoice_id = %s ORDER BY id", (invoice_id,))
    payments = query_all("SELECT * FROM payments WHERE invoice_id = %s AND status = 'posted' ORDER BY id", (invoice_id,))
    return render_template("print_document.html", doc_type="Invoice", invoice=inv, client_rec=client_rec, lines=lines, payments=payments)


@enterprise_bp.route("/pdf/invoice/<int:invoice_id>.pdf")
@require_login
def download_invoice_pdf(invoice_id: int):
    inv = query_one("SELECT * FROM invoices WHERE id = %s", (invoice_id,))
    if not inv:
        abort(404)
    if not _can_view_invoice(inv):
        abort(403)
    client_rec = query_one("SELECT * FROM clients WHERE id = %s", (inv["client_id"],)) or {}
    lines = query_all("SELECT * FROM invoice_lines WHERE invoice_id = %s ORDER BY id", (invoice_id,))
    payments = query_all("SELECT * FROM payments WHERE invoice_id = %s AND status = 'posted' ORDER BY id", (invoice_id,))
    pdf_bytes = build_invoice_pdf(inv, client_rec, lines, payments)
    return Response(pdf_bytes, mimetype="application/pdf", headers={"Content-Disposition": f'inline; filename="{inv["invoice_number"]}.pdf"'})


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
    pdf_bytes = build_proposal_pdf(prop, lead, prop.get("line_items_json") or [])
    return Response(pdf_bytes, mimetype="application/pdf", headers={"Content-Disposition": f'inline; filename="proposal-{proposal_id}.pdf"'})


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
    ps = query_one("SELECT * FROM payslips WHERE id = %s", (payslip_id,))
    if not ps:
        abort(404)
    if not _can_view_payslip(ps):
        abort(403)
    emp = query_one("SELECT * FROM employees WHERE id = %s", (ps["employee_id"],)) or {}
    run = query_one("SELECT * FROM payroll_runs WHERE id = %s", (ps["payroll_run_id"],)) or {}
    pdf_bytes = build_payslip_pdf(ps, emp, run)
    return Response(pdf_bytes, mimetype="application/pdf", headers={"Content-Disposition": f'inline; filename="payslip-{ps["month_key"]}-{ps["id"]}.pdf"'})


# ---------------------------------------------------------------------------
# 4. Web E-Sign for Proposals & Contracts (Odoo Sign Pattern)
# ---------------------------------------------------------------------------
@enterprise_bp.route("/api/esign/create", methods=["POST"])
@require_login
def api_create_esign():
    data = request.get_json(silent=True) or {}
    etype = data.get("entity_type")
    eid = data.get("entity_id")
    if etype == "proposal":
        if not has_permission(g.current_user, "crm", "edit"):
            return jsonify({"error": "Forbidden"}), 403
        prop = query_one("SELECT p.*, l.lead_name, l.brand_name, l.contact_email FROM proposals p JOIN leads l ON l.id = p.lead_id WHERE p.id = %s", (eid,))
        if not prop:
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

    token = secrets.token_urlsafe(24)
    with db_cursor(commit=True) as cur:
        cur.execute(
            """
            INSERT INTO esign_requests
                (entity_type, entity_id, token, title, recipient_name, recipient_email, snapshot_json, created_by)
            VALUES (%s, %s, %s, %s, %s, %s, %s, %s)
            RETURNING *
            """,
            (etype, int(eid), token, title, data.get("recipient_name") or rec_name, data.get("recipient_email") or rec_email, Jsonb(snap), g.current_user["id"]),
        )
        req_row = cur.fetchone()
    log_audit("esign_link_created", etype, eid, new_data={"esign_id": req_row["id"], "token_prefix": token[:8]})
    return jsonify({"ok": True, "esign": req_row, "sign_url": f"/sign/{token}"}), 201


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
        signer_name = (request.form.get("signer_name") or "").strip()
        sig_note = (request.form.get("signature_note") or "").strip()
        if action == "signed" and not signer_name:
            return render_template("esign_public.html", esign=req_row, error="Please enter your full legal name to sign."), 400

        new_status = action
        # Trust remote_addr resolved by ProxyFix when TRUST_PROXY=1 (never spoofable raw X-Forwarded-For)
        client_ip = (request.remote_addr or "").strip()[:64]
        ua = (request.headers.get("User-Agent") or "")[:300]
        now = utc_now()
        import hashlib as _hashlib, json as _json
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
                    signed_at = %s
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
                    req_row["id"],
                ),
            )
            req_row = cur.fetchone()
            if new_status == "signed" and req_row["entity_type"] == "proposal":
                cur.execute("UPDATE proposals SET status = 'accepted' WHERE id = %s AND status IN ('draft', 'sent')", (req_row["entity_id"],))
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
        """
    )
    clients = query_all("SELECT id, company_name FROM clients ORDER BY company_name")
    deliverables = query_all("SELECT id, title, client_id FROM deliverables ORDER BY id DESC LIMIT 100")
    staff = query_all("SELECT u.id, u.full_name FROM users u JOIN designations d ON d.id = u.designation_id WHERE u.status = 'active' AND d.code <> 'client' ORDER BY u.full_name")
    replies = query_all("SELECT tr.* FROM ticket_replies tr ORDER BY tr.created_at ASC")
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
    if u["designation_code"] == "client":
        if not u.get("client_id"):
            return jsonify({"error": "No client profile linked"}), 403
        client_id = u["client_id"]
    else:
        if not has_permission(u, "helpdesk", "create"):
            return jsonify({"error": "Forbidden"}), 403
        client_id = data.get("client_id")
        if not query_one("SELECT id FROM clients WHERE id = %s", (client_id,)):
            return jsonify({"error": "Client not found"}), 404

    subject = (data.get("subject") or "").strip()
    description = (data.get("description") or "").strip()
    if not subject or not description:
        return jsonify({"error": "subject and description required"}), 400

    priority = data.get("priority", "normal")
    if priority not in ("low", "normal", "high", "urgent"):
        priority = "normal"
    sla_map = get_setting("helpdesk", "priority_slas_hours", {"urgent": 4, "high": 12, "normal": 24, "low": 48})
    sla_hours = int((sla_map or {}).get(priority, 24))
    code = f"TKT-{uuid.uuid4().hex[:6].upper()}"
    now = utc_now()

    with db_cursor(commit=True) as cur:
        cur.execute(
            """
            INSERT INTO support_tickets
                (ticket_code, client_id, deliverable_id, subject, description, priority, sla_hours, due_at, status, assigned_to, created_by)
            VALUES (%s, %s, %s, %s, %s, %s, %s, %s, 'open', %s, %s)
            RETURNING *
            """,
            (code, client_id, data.get("deliverable_id") or None, subject, description, priority, sla_hours, now + timedelta(hours=sla_hours), data.get("assigned_to") or None, u["id"]),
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
    is_client = u["designation_code"] == "client"
    if is_client:
        if u.get("client_id") != tkt["client_id"]:
            return jsonify({"error": "Forbidden"}), 403
    elif not has_permission(u, "helpdesk", "edit"):
        return jsonify({"error": "Forbidden"}), 403

    data = request.get_json(silent=True) or {}
    body = (data.get("body") or "").strip()
    if not body:
        return jsonify({"error": "Reply body required"}), 400
    is_internal = False if is_client else bool(data.get("is_internal", False))
    label = u["full_name"] if is_client else f"{u['full_name']} ({u['designation_name']})"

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
    all_pages = query_all("SELECT w.*, u.full_name AS editor_name FROM wiki_pages w LEFT JOIN users u ON u.id = w.updated_by ORDER BY w.lang, w.slug")
    pages = all_pages
    if q:
        pages = [p for p in pages if q in p["title"].lower() or q in p["content_md"].lower() or q in p["category"].lower()]
    if lang in ("en", "bn", "bilingual"):
        pages = [p for p in pages if p["lang"] == lang]
    selected_slug = (request.args.get("page") or "").strip()
    active_page = next((p for p in pages if p["slug"] == selected_slug), pages[0] if pages else None)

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

    return render_template(
        "wiki.html",
        pages=pages,
        active_page=active_page,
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


@enterprise_bp.route("/wiki/api/pages", methods=["POST"])
@require_module("wiki", "edit")
def api_upsert_wiki_page():
    data = request.get_json(silent=True) or {}
    slug = re.sub(r"[^a-z0-9-]", "-", (data.get("slug") or data.get("title") or "").strip().lower()).strip("-")
    title = (data.get("title") or "").strip()
    content_md = (data.get("content_md") or "").strip()
    if not slug or not title or not content_md:
        return jsonify({"error": "title, slug, and content_md are required"}), 400
    lang = data.get("lang", "en")
    if lang not in ("en", "bn", "bilingual"):
        lang = "en"
    with db_cursor(commit=True) as cur:
        cur.execute(
            """
            INSERT INTO wiki_pages (slug, title, category, lang, content_md, version, updated_by, updated_at)
            VALUES (%s, %s, %s, %s, %s, 1, %s, %s)
            ON CONFLICT (slug) DO UPDATE SET
                title = EXCLUDED.title,
                category = EXCLUDED.category,
                lang = EXCLUDED.lang,
                content_md = EXCLUDED.content_md,
                version = wiki_pages.version + 1,
                updated_by = EXCLUDED.updated_by,
                updated_at = EXCLUDED.updated_at
            RETURNING *
            """,
            (slug, title, (data.get("category") or "SOP").strip(), lang, content_md, g.current_user["id"], utc_now()),
        )
        page = cur.fetchone()
    log_audit("wiki_page_saved", "wiki_page", page["id"], new_data={"slug": slug, "version": page["version"]})
    return jsonify({"ok": True, "page": page}), 201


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
    req_id = data.get("requester_id") or (emp["id"] if emp else None)
    if not req_id or not data.get("swap_date"):
        return jsonify({"error": "requester_id and swap_date required"}), 400
    with db_cursor(commit=True) as cur:
        cur.execute(
            """
            INSERT INTO shift_swap_requests
                (requester_id, target_employee_id, swap_date, target_shift_id, reason, creator_user_id)
            VALUES (%s, %s, %s, %s, %s, %s)
            RETURNING *
            """,
            (
                req_id,
                data.get("target_employee_id") or None,
                data["swap_date"],
                data.get("target_shift_id") or None,
                (data.get("reason") or "").strip(),
                g.current_user["id"],
            ),
        )
        row = cur.fetchone()
    log_audit("shift_swap_requested", "shift_swap", row["id"], new_data={"swap_date": str(data["swap_date"])})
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
            cur.execute(
                "SELECT shift_id FROM shift_assignments WHERE employee_id = %s ORDER BY effective_from DESC LIMIT 1",
                (updated["target_employee_id"],),
            )
            tgt_sh = cur.fetchone()
            if tgt_sh:
                cur.execute(
                    "INSERT INTO shift_assignments (employee_id, shift_id, effective_from) VALUES (%s, %s, %s)",
                    (updated["requester_id"], tgt_sh["shift_id"], updated["swap_date"]),
                )
    log_audit(f"shift_swap_{decision}", "shift_swap", swap_id)
    return jsonify({"ok": True, "shift_swap": updated})


# ---------------------------------------------------------------------------
# 8. Vendors & Purchase Orders (Frappe Buying / AP Pattern)
# ---------------------------------------------------------------------------
@enterprise_bp.route("/vendors")
@require_module("vendors", "view")
def vendors_home():
    vendors = query_all("SELECT * FROM vendors ORDER BY id DESC")
    pos = query_all(
        """
        SELECT po.*, v.name AS vendor_name, v.vendor_type, p.title AS project_title
        FROM purchase_orders po
        JOIN vendors v ON v.id = po.vendor_id
        LEFT JOIN projects p ON p.id = po.project_id
        ORDER BY po.id DESC
        """
    )
    projects = query_all("SELECT id, title FROM projects ORDER BY id DESC")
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
    log_audit("vendor_created", "vendor", v["id"], new_data={"vendor_code": code, "name": name})
    return jsonify({"ok": True, "vendor": v}), 201


@enterprise_bp.route("/vendors/api/purchase-orders", methods=["POST"])
@require_module("vendors", "create")
def api_create_po():
    data = request.get_json(silent=True) or {}
    vendor_id = data.get("vendor_id")
    if not query_one("SELECT id FROM vendors WHERE id = %s", (vendor_id,)):
        return jsonify({"error": "Vendor not found"}), 404
    desc = (data.get("description") or "").strip()
    amt = d2(data.get("amount", 0))
    if not desc or amt <= Decimal("0.00"):
        return jsonify({"error": "description and positive amount required"}), 400
    from app.blueprints.accounting import MissingFXRateError, resolve_fx_rate

    curr = (data.get("currency") or "BDT").strip().upper()
    try:
        fx_rate = resolve_fx_rate(curr, override_rate=data.get("fx_rate_to_bdt"))
    except MissingFXRateError as exc:
        return jsonify({"error": str(exc)}), 422
    except ValueError as exc:
        return jsonify({"error": str(exc)}), 400
    amt_bdt = d2(amt * fx_rate)
    po_num = f"PO-{date.today().strftime('%Y%m')}-{uuid.uuid4().hex[:5].upper()}"
    with db_cursor(commit=True) as cur:
        cur.execute(
            """
            INSERT INTO purchase_orders
                (po_number, vendor_id, project_id, description, currency, amount, fx_rate_to_bdt, amount_bdt, expected_date, status, created_by)
            VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, 'draft', %s)
            RETURNING *
            """,
            (po_num, vendor_id, data.get("project_id") or None, desc, curr, amt, fx_rate, amt_bdt, data.get("expected_date") or None, g.current_user["id"]),
        )
        po = cur.fetchone()
    log_audit("po_created", "purchase_order", po["id"], new_data={"po_number": po_num, "amount_bdt": str(amt_bdt)})
    return jsonify({"ok": True, "purchase_order": po}), 201


@enterprise_bp.route("/vendors/api/purchase-orders/<int:po_id>/post-bill", methods=["POST"])
@require_module("vendors", "approve")
def api_post_po_bill(po_id: int):
    po = query_one("SELECT po.*, v.name AS vendor_name FROM purchase_orders po JOIN vendors v ON v.id = po.vendor_id WHERE po.id = %s", (po_id,))
    if not po:
        return jsonify({"error": "Purchase order not found"}), 404
    if po["status"] in ("billed", "paid", "voided"):
        return jsonify({"error": f"Cannot post bill from status {po['status']}"}), 409
    if po.get("created_by") == g.current_user["id"]:
        return jsonify({"error": "Dual-control violation: PO creator cannot approve and post bill for their own purchase order"}), 403

    exp_acc = query_one("SELECT id FROM accounts WHERE code = '5400'") or query_one("SELECT id FROM accounts WHERE code = '5000'")
    ap_acc = query_one("SELECT id FROM accounts WHERE code = '2010'") or query_one("SELECT id FROM accounts WHERE code = '2100'")
    amt_bdt = d2(po["amount_bdt"])

    with db_cursor(commit=True) as cur:
        cur.execute("SELECT status FROM purchase_orders WHERE id = %s FOR UPDATE", (po_id,))
        po_lk = cur.fetchone()
        if not po_lk or po_lk["status"] in ("billed", "paid", "voided"):
            return jsonify({"error": "Purchase order already processed"}), 409
        je_id = post_balanced_journal(
            cur,
            date.today(),
            "purchase_order",
            po_id,
            f"PO Bill {po['po_number']} ({po['vendor_name']})",
            [
                {"account_id": exp_acc["id"], "debit_bdt": amt_bdt, "credit_bdt": 0, "currency": po["currency"], "amount_fx": po["amount"], "fx_rate": po["fx_rate_to_bdt"], "memo": po["description"]},
                {"account_id": ap_acc["id"], "debit_bdt": 0, "credit_bdt": amt_bdt, "currency": po["currency"], "amount_fx": po["amount"], "fx_rate": po["fx_rate_to_bdt"], "memo": f"AP {po['vendor_name']}"},
            ],
            g.current_user["id"],
        )
        cur.execute(
            """
            INSERT INTO expenses (expense_date, category, description, currency, amount, fx_rate_to_bdt, amount_bdt, project_id, status, creator_id, approver_id, journal_entry_id)
            VALUES (CURRENT_DATE, 'vendor_po', %s, %s, %s, %s, %s, %s, 'approved', %s, %s, %s)
            RETURNING id
            """,
            (f"{po['vendor_name']} - {po['po_number']}: {po['description']}", po["currency"], po["amount"], po["fx_rate_to_bdt"], amt_bdt, po["project_id"], po["created_by"] or g.current_user["id"], g.current_user["id"], je_id),
        )
        exp_id = cur.fetchone()["id"]
        cur.execute(
            "UPDATE purchase_orders SET status = 'billed', expense_id = %s, journal_entry_id = %s, approved_by = %s WHERE id = %s RETURNING *",
            (exp_id, je_id, g.current_user["id"], po_id),
        )
        updated = cur.fetchone()
    log_audit("po_billed", "purchase_order", po_id, new_data={"expense_id": exp_id, "journal_entry_id": je_id})
    return jsonify({"ok": True, "purchase_order": updated, "expense_id": exp_id, "journal_entry_id": je_id})


@enterprise_bp.route("/vendors/api/purchase-orders/<int:po_id>/void", methods=["POST"])
@require_module("vendors", "approve")
def api_void_po(po_id: int):
    po = query_one("SELECT * FROM purchase_orders WHERE id = %s", (po_id,))
    if not po:
        return jsonify({"error": "Purchase order not found"}), 404
    if po["status"] == "voided":
        return jsonify({"ok": True, "status": "voided"})

    with db_cursor(commit=True) as cur:
        cur.execute("SELECT status FROM purchase_orders WHERE id = %s FOR UPDATE", (po_id,))
        po_lk = cur.fetchone()
        if not po_lk or po_lk["status"] == "voided":
            return jsonify({"ok": True, "status": "voided"})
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
                post_balanced_journal(cur, date.today(), "purchase_order_void", po_id, f"Void {po['po_number']}", rev, g.current_user["id"])
        if po["expense_id"]:
            cur.execute("UPDATE expenses SET status = 'voided' WHERE id = %s", (po["expense_id"],))
        cur.execute("UPDATE purchase_orders SET status = 'voided' WHERE id = %s RETURNING *", (po_id,))
        updated = cur.fetchone()
    log_audit("po_voided", "purchase_order", po_id)
    return jsonify({"ok": True, "purchase_order": updated})


@enterprise_bp.route("/leave-calendar/api/leaves", methods=["POST"])
@require_login
def api_create_leave_request():
    data = request.get_json(silent=True) or {}
    role = g.current_user.get("designation_code")
    own_emp = query_one("SELECT id FROM employees WHERE user_id = %s", (g.current_user["id"],))
    emp_id = data.get("employee_id") if role in ("owner", "pm", "accounts") and data.get("employee_id") else (own_emp["id"] if own_emp else None)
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
    log_audit("leave_requested", "leave_request", row["id"], new_data={"employee_id": emp_id, "leave_date": leave_date, "leave_type": leave_type})
    return jsonify({"ok": True, "leave_request": row}), 201


@enterprise_bp.route("/leave-calendar/api/leaves/<int:leave_id>/decide", methods=["POST"])
@require_module("attendance", "approve")
def api_decide_leave_request(leave_id: int):
    data = request.get_json(silent=True) or {}
    decision = (data.get("decision") or "approved").strip()
    if decision not in ("approved", "rejected"):
        return jsonify({"error": "decision must be approved or rejected"}), 400
    now = utc_now()
    with db_cursor(commit=True) as cur:
        cur.execute("SELECT * FROM leave_requests WHERE id = %s FOR UPDATE", (leave_id,))
        lr = cur.fetchone()
        if not lr:
            return jsonify({"error": "Leave request not found"}), 404
        if lr["status"] != "pending":
            return jsonify({"error": f"Leave request already {lr['status']}"}), 409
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
    log_audit(f"leave_{decision}", "leave_request", leave_id)
    return jsonify({"ok": True, "leave_request": updated})


@enterprise_bp.route("/leave-calendar/api/holidays", methods=["POST"])
@require_module("attendance", "approve")
def api_create_holiday():
    data = request.get_json(silent=True) or {}
    hdate = (data.get("holiday_date") or "").strip()
    name = (data.get("name") or "").strip()
    if not hdate or not name:
        return jsonify({"error": "holiday_date and name are required"}), 400
    with db_cursor(commit=True) as cur:
        cur.execute(
            """
            INSERT INTO holidays (holiday_date, name)
            VALUES (%s, %s)
            ON CONFLICT (holiday_date) DO UPDATE SET name = EXCLUDED.name
            RETURNING *
            """,
            (hdate, name),
        )
        row = cur.fetchone()
    log_audit("holiday_created", "holiday", row["id"], new_data={"holiday_date": hdate, "name": name})
    return jsonify({"ok": True, "holiday": row}), 201
