"""Outreach & Unified Email Inbox (Unibox) blueprint (Section 4.2.10)."""
from __future__ import annotations

from flask import Blueprint, g, jsonify, render_template, request

from app.auth import require_recent_auth
from app.db import query_all, query_one
from app.outreach_engine import (
    approve_draft,
    categorize_thread,
    check_domain_dns,
    create_draft,
    edit_draft,
    list_inbox_threads,
    list_mailboxes,
    pause_mailbox,
    reject_draft,
    reply_to_thread,
    upsert_mailbox,
)
from app.rbac import require_module
from app.safe_input import ValidationError, bounded_int, clean_text, register_input_error_handlers
from app.settings_engine import get_setting
from app.utils import get_json_object

outreach_bp = Blueprint("outreach", __name__)
register_input_error_handlers(outreach_bp)


@outreach_bp.route("/outreach")
@require_module("outreach", "view")
def outreach_page():
    drafts = query_all(
        """
        SELECT od.*, l.lead_name, l.contact_email, p.full_name AS person_name,
               m.email_address AS mailbox_email,
               u1.full_name AS creator_name, u2.full_name AS approver_name
        FROM outreach_drafts od
        LEFT JOIN leads l ON l.id = od.lead_id
        LEFT JOIN crm_people p ON p.id = od.person_id
        LEFT JOIN outreach_mailboxes m ON m.id = od.mailbox_id
        LEFT JOIN users u1 ON u1.id = od.created_by
        LEFT JOIN users u2 ON u2.id = od.approved_by
        ORDER BY CASE od.status WHEN 'pending_review' THEN 0 WHEN 'queued' THEN 1 WHEN 'approved' THEN 2 ELSE 3 END, od.id DESC
        LIMIT 200
        """
    )
    sequences = query_all(
        """
        SELECT s.*,
               (SELECT COUNT(*) FROM email_sequence_enrollments e WHERE e.sequence_id = s.id AND e.status = 'active') AS active_enrollments
        FROM email_sequences s
        ORDER BY s.id DESC
        LIMIT 100
        """
    )
    mailboxes = list_mailboxes()
    dns_checks = query_all(
        "SELECT DISTINCT ON (domain) * FROM outreach_dns_checks ORDER BY domain, checked_at DESC LIMIT 50"
    )
    leads = query_all("SELECT id, lead_name, contact_email FROM leads WHERE email_opt_out = FALSE ORDER BY id DESC LIMIT 100")
    return render_template(
        "outreach.html",
        drafts=drafts,
        sequences=sequences,
        mailboxes=mailboxes,
        dns_checks=dns_checks,
        leads=leads,
        sending_enabled=bool(get_setting("outreach", "sending_enabled", True)),
        global_daily_cap=int(get_setting("outreach", "global_daily_cap", 150) or 150),
    )


@outreach_bp.route("/outreach/inbox")
@require_module("outreach", "view")
def outreach_inbox_page():
    view_all = request.args.get("all") in ("1", "true", "yes")
    category = (request.args.get("category") or "").strip()
    threads = list_inbox_threads(g.current_user, view_all=view_all, category=category)
    selected_id = request.args.get("thread_id", type=int) or (int(threads[0]["id"]) if threads else None)
    selected_thread = None
    messages = []
    if selected_id:
        selected_thread = query_one("SELECT * FROM email_threads WHERE id = %s", (selected_id,))
        if selected_thread:
            messages = query_all(
                "SELECT * FROM email_messages WHERE thread_id = %s ORDER BY sent_at ASC, id ASC",
                (selected_id,),
            )
    return render_template(
        "outreach_inbox.html",
        threads=threads,
        selected_thread=selected_thread,
        messages=messages,
        view_all=view_all,
        category=category,
    )


@outreach_bp.route("/outreach/api/mailboxes", methods=["GET"])
@require_module("outreach", "view")
def api_outreach_mailboxes_list():
    return jsonify({"ok": True, "mailboxes": list_mailboxes()})


@outreach_bp.route("/outreach/api/mailboxes", methods=["POST"])
@require_module("outreach", "manage_settings")
@require_recent_auth
def api_outreach_mailboxes_create():
    data = get_json_object()
    try:
        mb = upsert_mailbox(g.current_user["id"], data)
    except ValidationError as exc:
        return jsonify({"error": str(exc)}), 400
    return jsonify({"ok": True, "mailbox": mb}), 201


@outreach_bp.route("/outreach/api/mailboxes/<int:mailbox_id>", methods=["PATCH"])
@require_module("outreach", "manage_settings")
@require_recent_auth
def api_outreach_mailboxes_patch(mailbox_id: int):
    data = get_json_object()
    try:
        mb = upsert_mailbox(g.current_user["id"], data, mailbox_id=mailbox_id)
    except LookupError as exc:
        return jsonify({"error": str(exc)}), 404
    except ValidationError as exc:
        return jsonify({"error": str(exc)}), 400
    return jsonify({"ok": True, "mailbox": mb})


@outreach_bp.route("/outreach/api/mailboxes/<int:mailbox_id>/pause", methods=["POST"])
@require_module("outreach", "edit")
def api_outreach_mailbox_pause(mailbox_id: int):
    data = get_json_object()
    reason = str(data.get("reason") or "Manual pause")
    try:
        mb = pause_mailbox(mailbox_id, g.current_user["id"], reason=reason)
    except LookupError as exc:
        return jsonify({"error": str(exc)}), 404
    return jsonify({"ok": True, "mailbox": mb})


@outreach_bp.route("/outreach/api/dns/<domain>", methods=["GET"])
@require_module("outreach", "view")
def api_outreach_dns(domain: str):
    dom = (domain or "").strip().lower()
    row = query_one("SELECT * FROM outreach_dns_checks WHERE domain = %s ORDER BY checked_at DESC LIMIT 1", (dom,))
    if not row or request.args.get("refresh") in ("1", "true"):
        try:
            row = check_domain_dns(dom)
        except ValidationError as exc:
            return jsonify({"error": str(exc)}), 400
    return jsonify({"ok": True, "dns": row})


@outreach_bp.route("/outreach/api/drafts", methods=["GET"])
@require_module("outreach", "view")
def api_outreach_drafts_list():
    status = (request.args.get("status") or "").strip()
    if status:
        rows = query_all("SELECT * FROM outreach_drafts WHERE status = %s ORDER BY id DESC LIMIT 100", (status,))
    else:
        rows = query_all("SELECT * FROM outreach_drafts ORDER BY id DESC LIMIT 100")
    return jsonify({"ok": True, "drafts": rows})


@outreach_bp.route("/outreach/api/drafts", methods=["POST"])
@require_module("outreach", "create")
def api_outreach_drafts_create():
    data = get_json_object()
    try:
        draft = create_draft(
            g.current_user["id"],
            subject=str(data.get("subject") or ""),
            body_text=str(data.get("body_text") or ""),
            origin="human",
            channel=str(data.get("channel") or "email"),
            lead_id=bounded_int(data["lead_id"], 1, 10_000_000) if data.get("lead_id") else None,
            person_id=bounded_int(data["person_id"], 1, 10_000_000) if data.get("person_id") else None,
            mailbox_id=bounded_int(data["mailbox_id"], 1, 10_000_000) if data.get("mailbox_id") else None,
        )
    except ValidationError as exc:
        return jsonify({"error": str(exc)}), 400
    return jsonify({"ok": True, "draft": draft}), 201


@outreach_bp.route("/outreach/api/drafts/<int:draft_id>", methods=["PATCH"])
@require_module("outreach", "edit")
def api_outreach_draft_edit(draft_id: int):
    data = get_json_object()
    try:
        draft = edit_draft(draft_id, g.current_user["id"], data)
    except LookupError as exc:
        return jsonify({"error": str(exc)}), 404
    except ValidationError as exc:
        return jsonify({"error": str(exc)}), 400
    return jsonify({"ok": True, "draft": draft})


@outreach_bp.route("/outreach/api/drafts/<int:draft_id>/approve", methods=["POST"])
@require_module("outreach", "approve")
def api_outreach_draft_approve(draft_id: int):
    try:
        draft = approve_draft(draft_id, g.current_user["id"])
    except LookupError as exc:
        return jsonify({"error": str(exc)}), 404
    except ValidationError as exc:
        return jsonify({"error": str(exc)}), 400
    return jsonify({"ok": True, "draft": draft})


@outreach_bp.route("/outreach/api/drafts/<int:draft_id>/reject", methods=["POST"])
@require_module("outreach", "approve")
def api_outreach_draft_reject(draft_id: int):
    data = get_json_object()
    reason = clean_text(data.get("reason") or "", 300, keep_newlines=False)
    try:
        draft = reject_draft(draft_id, g.current_user["id"], reason=reason)
    except LookupError as exc:
        return jsonify({"error": str(exc)}), 404
    except ValidationError as exc:
        return jsonify({"error": str(exc)}), 400
    return jsonify({"ok": True, "draft": draft})


@outreach_bp.route("/outreach/api/threads/<int:thread_id>", methods=["GET"])
@require_module("outreach", "view")
def api_outreach_thread_detail(thread_id: int):
    th = query_one("SELECT * FROM email_threads WHERE id = %s", (thread_id,))
    if not th:
        return jsonify({"error": "Thread not found"}), 404
    msgs = query_all("SELECT * FROM email_messages WHERE thread_id = %s ORDER BY sent_at ASC, id ASC", (thread_id,))
    return jsonify({"ok": True, "thread": th, "messages": msgs})


@outreach_bp.route("/outreach/api/threads/<int:thread_id>/categorize", methods=["POST"])
@require_module("outreach", "edit")
def api_outreach_thread_categorize(thread_id: int):
    data = get_json_object()
    try:
        th = categorize_thread(thread_id, str(data.get("category") or ""), g.current_user["id"])
    except LookupError as exc:
        return jsonify({"error": str(exc)}), 404
    except ValidationError as exc:
        return jsonify({"error": str(exc)}), 400
    return jsonify({"ok": True, "thread": th})


@outreach_bp.route("/outreach/api/threads/<int:thread_id>/reply", methods=["POST"])
@require_module("outreach", "create")
def api_outreach_thread_reply(thread_id: int):
    data = get_json_object()
    try:
        draft = reply_to_thread(
            thread_id,
            g.current_user["id"],
            body_text=str(data.get("body_text") or ""),
            subject=data.get("subject"),
        )
    except LookupError as exc:
        return jsonify({"error": str(exc)}), 404
    except ValidationError as exc:
        return jsonify({"error": str(exc)}), 400
    return jsonify({"ok": True, "draft": draft}), 201
