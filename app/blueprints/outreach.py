"""Outreach & Unified Email Inbox (Unibox) blueprint (Section 4.2.10)."""
from __future__ import annotations

from flask import Blueprint, g, jsonify, render_template, request

from app.audit import log_audit
from app.auth import require_recent_auth
from app.db import db_cursor, query_all, query_one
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
    from app.crm_service import is_crm_v3

    sequences_v3 = []
    youtube_searches = []
    prospect_queue = []
    if is_crm_v3():
        from app.playbooks_v3 import list_prospect_queue, list_youtube_searches

        sequences_v3 = _list_sequences_v3()
        youtube_searches = list_youtube_searches(g.current_user)
        prospect_queue = list_prospect_queue()
    return render_template(
        "outreach.html",
        drafts=drafts,
        sequences=sequences,
        sequences_v3=sequences_v3,
        youtube_searches=youtube_searches,
        prospect_queue=prospect_queue,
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


# ---------------------------------------------------------------------------
# ERP v3 Phase 5: Consolidated Sequences, YouTube Searches & Prospect Queue
# ---------------------------------------------------------------------------

def _list_sequences_v3() -> list[dict]:
    seqs = query_all(
        """
        SELECT s.*,
               (SELECT COUNT(*) FROM email_sequence_enrollments e WHERE e.sequence_id = s.id AND e.status = 'active') AS active_enrollments
        FROM email_sequences s
        ORDER BY s.id DESC
        LIMIT 100
        """
    )
    seq_ids = [int(s["id"]) for s in seqs]
    steps_by_seq: dict[int, list[dict]] = {}
    if seq_ids:
        steps = query_all(
            """
            SELECT st.*,
                   COALESCE((SELECT COUNT(*) FROM email_deliveries ed WHERE ed.sequence_id = st.sequence_id AND ed.step_order = st.step_order AND ed.status <> 'queued'), 0) AS sent_count,
                   COALESCE((SELECT COUNT(*) FROM email_deliveries ed WHERE ed.sequence_id = st.sequence_id AND ed.step_order = st.step_order AND ed.opened_at IS NOT NULL), 0) AS opened_count,
                   COALESCE((SELECT COUNT(*) FROM email_deliveries ed WHERE ed.sequence_id = st.sequence_id AND ed.step_order = st.step_order AND ed.status = 'replied'), 0) AS replied_count,
                   COALESCE((SELECT COUNT(*) FROM email_deliveries ed WHERE ed.sequence_id = st.sequence_id AND ed.step_order = st.step_order AND ed.status = 'bounced'), 0) AS bounced_count
            FROM email_sequence_steps st
            WHERE st.sequence_id = ANY(%s)
            ORDER BY st.sequence_id, st.step_order ASC
            """,
            (seq_ids,),
        )
        for st in steps:
            steps_by_seq.setdefault(int(st["sequence_id"]), []).append(st)
    for s in seqs:
        s["steps"] = steps_by_seq.get(int(s["id"]), [])
    return seqs


@outreach_bp.route("/outreach/api/v3/sequences", methods=["GET", "POST"])
@require_module("outreach", "view")
def api_v3_sequences():
    if request.method == "GET":
        return jsonify({"ok": True, "sequences": _list_sequences_v3()})
    from app.rbac import has_permission

    if not has_permission(g.current_user, "outreach", "create"):
        return jsonify({"error": "Forbidden"}), 403
    data = get_json_object()
    name = clean_text(data.get("name"), 140, keep_newlines=False)
    if not name:
        return jsonify({"error": "Sequence name is required"}), 400
    desc = clean_text(data.get("description") or "", 500)
    trig = str(data.get("trigger_type") or "manual").strip()
    if trig not in ("manual", "lead_created", "proposal_sent", "client_onboarded"):
        return jsonify({"error": "Invalid trigger_type"}), 400
    mailbox_pool = [bounded_int(x, 1, 10_000_000) for x in (data.get("mailbox_pool") or [])[:20]]
    steps = data.get("steps") if isinstance(data.get("steps"), list) else []

    with db_cursor(commit=True) as cur:
        cur.execute(
            """
            INSERT INTO email_sequences (
                name, description, trigger_type, stop_on_reply, stop_on_bounce,
                mailbox_pool, require_draft_approval, is_active, created_by
            )
            VALUES (%s, %s, %s, %s, %s, %s, %s, TRUE, %s)
            RETURNING *
            """,
            (
                name,
                desc,
                trig,
                bool(data.get("stop_on_reply", True)),
                bool(data.get("stop_on_bounce", True)),
                mailbox_pool,
                bool(data.get("require_draft_approval", True)),
                g.current_user["id"],
            ),
        )
        seq = cur.fetchone()
        for idx, st in enumerate(steps[:20], start=1):
            if not isinstance(st, dict):
                continue
            subj = clean_text(st.get("subject") or "", 300, keep_newlines=False)
            body = str(st.get("body_text") or "").strip()[:20000]
            if not subj or not body:
                continue
            cur.execute(
                """
                INSERT INTO email_sequence_steps (sequence_id, step_order, delay_days, subject, body_text)
                VALUES (%s, %s, %s, %s, %s)
                ON CONFLICT (sequence_id, step_order) DO UPDATE SET delay_days = EXCLUDED.delay_days, subject = EXCLUDED.subject, body_text = EXCLUDED.body_text
                """,
                (seq["id"], bounded_int(st.get("step_order", idx), 1, 50), bounded_int(st.get("delay_days", 0), 0, 180), subj, body),
            )
        log_audit("outreach_sequence_created", "email_sequence", seq["id"], new_data={"name": name, "steps": len(steps)}, cur=cur)
    return jsonify({"ok": True, "sequence": seq}), 201


@outreach_bp.route("/outreach/api/v3/sequences/<int:seq_id>/steps", methods=["POST"])
@require_module("outreach", "edit")
def api_v3_sequence_add_step(seq_id: int):
    if not query_one("SELECT id FROM email_sequences WHERE id = %s", (seq_id,)):
        return jsonify({"error": "Sequence not found"}), 404
    data = get_json_object()
    subj = clean_text(data.get("subject") or "", 300, keep_newlines=False)
    body = str(data.get("body_text") or "").strip()[:20000]
    if not subj or not body:
        return jsonify({"error": "subject and body_text are required"}), 400
    step_order = bounded_int(data.get("step_order") or 1, 1, 50)
    delay_days = bounded_int(data.get("delay_days") or 0, 0, 180)
    with db_cursor(commit=True) as cur:
        cur.execute(
            """
            INSERT INTO email_sequence_steps (sequence_id, step_order, delay_days, subject, body_text)
            VALUES (%s, %s, %s, %s, %s)
            ON CONFLICT (sequence_id, step_order) DO UPDATE SET delay_days = EXCLUDED.delay_days, subject = EXCLUDED.subject, body_text = EXCLUDED.body_text
            RETURNING *
            """,
            (seq_id, step_order, delay_days, subj, body),
        )
        step = cur.fetchone()
    return jsonify({"ok": True, "step": step}), 201


@outreach_bp.route("/outreach/api/v3/youtube-searches", methods=["GET", "POST"])
@require_module("outreach", "view")
def api_v3_youtube_searches():
    from app.playbooks_v3 import create_youtube_search, list_youtube_searches
    from app.rbac import has_permission

    if request.method == "GET":
        return jsonify({"ok": True, "searches": list_youtube_searches(g.current_user)})
    if not has_permission(g.current_user, "outreach", "create"):
        return jsonify({"error": "Forbidden"}), 403
    try:
        search = create_youtube_search(g.current_user["id"], get_json_object())
    except ValidationError as exc:
        return jsonify({"error": str(exc)}), 400
    return jsonify({"ok": True, "search": search}), 201


@outreach_bp.route("/outreach/api/v3/youtube-searches/<int:search_id>/refresh", methods=["POST"])
@require_module("outreach", "edit")
def api_v3_refresh_youtube_search(search_id: int):
    from app.playbooks_v3 import refresh_youtube_search

    data = get_json_object()
    cands = data.get("candidates") if isinstance(data.get("candidates"), list) else None
    try:
        res = refresh_youtube_search(search_id, g.current_user["id"], candidates_override=cands)
    except LookupError as exc:
        return jsonify({"error": str(exc)}), 404
    return jsonify(res)


@outreach_bp.route("/outreach/api/v3/prospect-queue", methods=["GET"])
@require_module("outreach", "view")
def api_v3_prospect_queue():
    from app.playbooks_v3 import list_prospect_queue

    return jsonify({"ok": True, "items": list_prospect_queue()})


@outreach_bp.route("/outreach/api/v3/prospect-queue/<item_id>/decide", methods=["POST"])
@require_module("outreach", "approve")
def api_v3_decide_prospect(item_id: str):
    from app.playbooks_v3 import decide_prospect_candidate

    data = get_json_object()
    seq_id = bounded_int(data["sequence_id"], 1, 10_000_000) if data.get("sequence_id") else None
    try:
        res = decide_prospect_candidate(
            item_id,
            str(data.get("decision") or ""),
            g.current_user["id"],
            sequence_id=seq_id,
            reason=str(data.get("reason") or ""),
        )
    except LookupError as exc:
        return jsonify({"error": str(exc)}), 404
    except ValidationError as exc:
        return jsonify({"error": str(exc)}), 400
    return jsonify(res)
