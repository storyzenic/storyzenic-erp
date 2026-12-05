"""White-Labeled Client Portal blueprint (strictly scoped to current_user.client_id)."""
from __future__ import annotations

from datetime import timedelta

from flask import Blueprint, g, jsonify, render_template, request

from app.audit import log_audit, push_notification
from app.blueprints.production import _maybe_generate_editor_pay_item
from app.db import db_cursor, query_all, query_one
from app.rbac import require_module
from app.utils import d2, is_valid_external_link, utc_now

portal_bp = Blueprint("portal", __name__)


def _client_scope() -> dict:
    cid = g.current_user.get("client_id")
    if not cid:
        return {}
    return query_one("SELECT * FROM clients WHERE id = %s", (cid,)) or {}


@portal_bp.route("/portal")
@require_module("portal", "view")
def index():
    cl = _client_scope()
    if not cl:
        return render_template("errors/403.html", message="No client profile linked to this account."), 403
    cid = cl["id"]

    contracts = query_all(
        """
        SELECT c.contract_code, c.title, cv.billing_type, cv.monthly_deliverables,
               cv.included_revisions, cv.extra_revision_fee, cv.currency, cv.retainer_credits_remaining
        FROM contracts c
        JOIN contract_versions cv ON cv.contract_id = c.id AND cv.version_number = c.current_version
        WHERE c.client_id = %s AND c.status = 'active'
        """,
        (cid,),
    )
    projects = query_all("SELECT id, title, status FROM projects WHERE client_id = %s ORDER BY id DESC", (cid,))
    deliverables = query_all(
        """
        SELECT d.id, d.title, d.stage, d.sla_status, d.due_at, d.revision_count,
               d.included_revisions_snapshot, d.client_approved_at, d.brief_notes,
               p.title AS project_title,
               CASE WHEN c.hide_editor_names THEN 'StoryZenic Studio Team' ELSE COALESCE(e.full_name, 'StoryZenic Studio Team') END AS editor_display
        FROM deliverables d
        JOIN projects p ON p.id = d.project_id
        JOIN clients c ON c.id = d.client_id
        LEFT JOIN employees e ON e.id = d.assigned_editor_id
        WHERE d.client_id = %s
        ORDER BY d.id DESC
        """,
        (cid,),
    )
    links = query_all(
        """
        SELECT al.deliverable_id, al.link_kind, al.version_label, al.url, al.created_at
        FROM asset_links al
        JOIN deliverables d ON d.id = al.deliverable_id
        WHERE d.client_id = %s AND al.link_kind <> 'working_project'
        ORDER BY al.created_at DESC
        """,
        (cid,),
    )
    links_by_deliv: dict[int, list[dict]] = {}
    for lk in links:
        links_by_deliv.setdefault(lk["deliverable_id"], []).append(lk)

    invoices = query_all(
        """
        SELECT id, invoice_number, milestone_type, currency, total_amount, issue_date, due_date, status
        FROM invoices
        WHERE client_id = %s AND status <> 'voided'
        ORDER BY id DESC
        """,
        (cid,),
    )
    tickets = query_all(
        """
        SELECT st.*, d.title AS deliverable_title
        FROM support_tickets st
        LEFT JOIN deliverables d ON d.id = st.deliverable_id
        WHERE st.client_id = %s
        ORDER BY st.id DESC
        """,
        (cid,),
    )
    ticket_replies = query_all(
        """
        SELECT tr.*
        FROM ticket_replies tr
        JOIN support_tickets st ON st.id = tr.ticket_id
        WHERE st.client_id = %s AND tr.is_internal = FALSE
        ORDER BY tr.created_at ASC
        """,
        (cid,),
    )
    replies_by_ticket: dict[int, list[dict]] = {}
    for rp in ticket_replies:
        replies_by_ticket.setdefault(rp["ticket_id"], []).append(rp)

    rc_rows = query_all(
        """
        SELECT rc.*
        FROM review_comments rc
        JOIN deliverables d ON d.id = rc.deliverable_id
        WHERE d.client_id = %s AND rc.author_type <> 'internal'
        ORDER BY rc.timecode_sec ASC, rc.id ASC
        """,
        (cid,),
    )
    comments_by_deliv: dict[int, list[dict]] = {}
    for rc in rc_rows:
        comments_by_deliv.setdefault(rc["deliverable_id"], []).append(rc)

    return render_template(
        "portal.html",
        client_rec=cl,
        contracts=contracts,
        projects=projects,
        deliverables=deliverables,
        links_by_deliv=links_by_deliv,
        comments_by_deliv=comments_by_deliv,
        invoices=invoices,
        tickets=tickets,
        replies_by_ticket=replies_by_ticket,
    )


@portal_bp.route("/portal/api/briefs", methods=["POST"])
@require_module("portal", "create")
def api_submit_brief():
    cl = _client_scope()
    if not cl:
        return jsonify({"error": "No client scope"}), 403
    data = request.get_json(silent=True) or {}
    proj = query_one("SELECT * FROM projects WHERE id = %s AND client_id = %s", (data.get("project_id"), cl["id"]))
    if not proj:
        return jsonify({"error": "Project not found for your account"}), 404
    title = (data.get("title") or "").strip()
    footage_url = (data.get("raw_footage_url") or "").strip()
    if not title or not is_valid_external_link(footage_url):
        return jsonify({"error": "Title and valid http/https raw_footage_url required"}), 400

    now = utc_now()
    with db_cursor(commit=True) as cur:
        if proj["contract_id"]:
            cur.execute(
                """
                SELECT cv.billing_type, cv.monthly_deliverables, cv.retainer_credits_remaining
                FROM contract_versions cv
                JOIN contracts c ON c.id = cv.contract_id AND c.current_version = cv.version_number
                WHERE c.id = %s
                FOR UPDATE OF cv
                """,
                (proj["contract_id"],),
            )
            cv_row = cur.fetchone()
            if cv_row and (cv_row["billing_type"] == "retainer" or int(cv_row["monthly_deliverables"] or 0) > 0):
                if int(cv_row["retainer_credits_remaining"] or 0) <= 0:
                    return jsonify({"error": "Retainer credits exhausted for this cycle. Contact your producer to top up or renew."}), 402
        cur.execute(
            """
            INSERT INTO deliverables
                (project_id, client_id, title, stage, sla_hours, footage_received_at, due_at, sla_status, brief_notes)
            VALUES (%s, %s, %s, 'footage_received', 48, %s, %s, 'on_track', %s)
            RETURNING id
            """,
            (proj["id"], cl["id"], title, now, now + timedelta(hours=48), (data.get("brief_notes") or "").strip()),
        )
        did = cur.fetchone()["id"]
        cur.execute(
            "INSERT INTO asset_links (deliverable_id, link_kind, version_label, url, access_note, added_by) VALUES (%s, 'raw_footage', 'raw', %s, 'Submitted via Client Portal', %s)",
            (did, footage_url, g.current_user["id"]),
        )
        if proj["contract_id"]:
            cur.execute(
                """
                UPDATE contract_versions cv
                SET retainer_credits_remaining = GREATEST(0, retainer_credits_remaining - 1)
                FROM contracts c
                WHERE cv.contract_id = c.id AND c.id = %s AND cv.version_number = c.current_version
                """,
                (proj["contract_id"],),
            )
    log_audit("portal_brief_submitted", "deliverable", did, new_data={"title": title, "client_id": cl["id"]})
    push_notification(title=f"New Client Brief: {title}", body=cl["company_name"], link="/production", severity="info", role_code="pm")
    return jsonify({"ok": True, "deliverable_id": did}), 201


@portal_bp.route("/portal/api/deliverables/<int:deliv_id>/decision", methods=["POST"])
@require_module("portal", "approve")
def api_client_decision(deliv_id: int):
    from app.blueprints.production import execute_stage_transition

    cl = _client_scope()
    if not cl:
        return jsonify({"error": "No client scope"}), 403
    deliv = query_one("SELECT * FROM deliverables WHERE id = %s AND client_id = %s", (deliv_id, cl["id"]))
    if not deliv:
        return jsonify({"error": "Deliverable not found"}), 404
    if deliv["stage"] != "client_review":
        return jsonify({"error": f"Deliverable is in '{deliv['stage']}' stage; client decision is only allowed during 'client_review'."}), 409

    data = request.get_json(silent=True) or {}
    decision = data.get("decision")
    notes = (data.get("notes") or "").strip()
    if decision not in ("approve", "revision"):
        return jsonify({"error": "decision must be 'approve' or 'revision'"}), 400

    target_stage = "final_delivery" if decision == "approve" else "revisions"
    payload, code = execute_stage_transition(
        deliv_id,
        target_stage,
        g.current_user["id"],
        note=notes or ("Client approved via portal" if decision == "approve" else "Client requested revision via portal"),
    )
    if code >= 400:
        return jsonify(payload), code

    if decision == "approve":
        with db_cursor(commit=True) as cur:
            cur.execute(
                "UPDATE deliverables SET client_approved_at = COALESCE(client_approved_at, NOW() AT TIME ZONE 'UTC') WHERE id = %s",
                (deliv_id,),
            )
        log_audit("portal_cut_approved", "deliverable", deliv_id)
        return jsonify({"ok": True, "stage": "final_delivery"})

    log_audit("portal_revision_requested", "deliverable", deliv_id, new_data={"notes": notes})
    return jsonify({
        "ok": True,
        "stage": "revisions",
        "overage_flagged": bool(payload.get("overage_triggered") or payload.get("overage_flagged")),
    })


@portal_bp.route("/portal/api/deliverables/<int:deliv_id>/review-comments", methods=["POST"])
@require_module("portal", "edit")
def api_portal_add_review_comment(deliv_id: int):
    """Allow strictly scoped client portal user to pin a timecode comment on their own cut."""
    from app.blueprints.production import parse_timecode_sec

    cl = _client_scope()
    if not cl:
        return jsonify({"error": "No client scope"}), 403
    deliv = query_one("SELECT id, title FROM deliverables WHERE id = %s AND client_id = %s", (deliv_id, cl["id"]))
    if not deliv:
        return jsonify({"error": "Deliverable not found"}), 404
    data = request.get_json(silent=True) or {}
    body = (data.get("body") or "").strip()
    if not body:
        return jsonify({"error": "Comment body required"}), 400
    tc_sec, tc_lbl = parse_timecode_sec(data.get("timecode") or "00:00")
    cat = data.get("category", "cut")
    if cat not in ("cut", "color", "sound", "vfx", "caption", "general"):
        cat = "general"
    with db_cursor(commit=True) as cur:
        cur.execute(
            """
            INSERT INTO review_comments (deliverable_id, timecode_sec, timecode_label, author_type, author_id, author_name, body, category)
            VALUES (%s, %s, %s, 'client', %s, %s, %s, %s)
            RETURNING *
            """,
            (deliv_id, tc_sec, tc_lbl, g.current_user["id"], cl["company_name"], body, cat),
        )
        c = cur.fetchone()
    log_audit("portal_review_comment", "deliverable", deliv_id, new_data={"timecode": tc_lbl})
    return jsonify({"ok": True, "comment": c}), 201
