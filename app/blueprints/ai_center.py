"""AI Command Center blueprint (Section 4.2.11)."""
from __future__ import annotations

from flask import Blueprint, g, jsonify, render_template, request

from app.ai_center import (
    BudgetExhaustedError,
    answer_readonly_qa,
    approve_ai_job,
    get_ai_budget_status,
    process_one_ai_job,
    queue_ai_job,
    reject_ai_job,
)
from app.db import query_all
from app.rbac import require_module
from app.safe_input import ValidationError, bounded_int, register_input_error_handlers
from app.utils import get_json_object

ai_bp = Blueprint("ai", __name__)
register_input_error_handlers(ai_bp)


@ai_bp.route("/ai")
@require_module("ai", "view")
def ai_command_center_page():
    jobs = query_all(
        """
        SELECT aj.*, u1.full_name AS requested_by_name, u2.full_name AS reviewed_by_name
        FROM ai_jobs aj
        LEFT JOIN users u1 ON u1.id = aj.requested_by
        LEFT JOIN users u2 ON u2.id = aj.reviewed_by
        ORDER BY CASE aj.status WHEN 'awaiting_review' THEN 0 WHEN 'fallback_done' THEN 1 WHEN 'queued' THEN 2 ELSE 3 END, aj.id DESC
        LIMIT 150
        """
    )
    selected_id = request.args.get("job_id", type=int) or (int(jobs[0]["id"]) if jobs else None)
    selected = next((j for j in jobs if int(j["id"]) == selected_id), None) if selected_id else None
    budget = get_ai_budget_status()
    leads = query_all("SELECT id, lead_name FROM leads ORDER BY id DESC LIMIT 50")
    from app.crm_service import is_crm_v3

    outreach_drafts_pending = (
        query_all(
            """
            SELECT od.*, l.lead_name, p.full_name AS person_name
            FROM outreach_drafts od
            LEFT JOIN leads l ON l.id = od.lead_id
            LEFT JOIN crm_people p ON p.id = od.person_id
            WHERE od.status = 'pending_review'
            ORDER BY od.id DESC LIMIT 100
            """
        )
        if is_crm_v3()
        else []
    )
    return render_template(
        "ai_center.html",
        jobs=jobs,
        selected_job=selected,
        budget=budget,
        leads=leads,
        outreach_drafts_pending=outreach_drafts_pending,
    )


@ai_bp.route("/ai/api/jobs", methods=["POST"])
@require_module("ai", "create")
def api_ai_queue_job():
    data = get_json_object()
    job_type = str(data.get("job_type") or "").strip()
    entity_kind = str(data.get("entity_kind") or "").strip()
    entity_id = bounded_int(data.get("entity_id"), 1, 10_000_000)
    provider = str(data.get("provider") or "").strip().lower()
    try:
        job = queue_ai_job(g.current_user["id"], job_type, entity_kind, entity_id, provider=provider)
        if data.get("process_now"):
            job = process_one_ai_job(int(job["id"]))
    except BudgetExhaustedError as exc:
        return jsonify({"error": str(exc)}), 402
    except LookupError as exc:
        return jsonify({"error": str(exc)}), 404
    except ValidationError as exc:
        return jsonify({"error": str(exc)}), 400
    return jsonify({"ok": True, "job": job}), 201


@ai_bp.route("/ai/api/jobs/<int:job_id>/approve", methods=["POST"])
@require_module("ai", "approve")
def api_ai_approve_job(job_id: int):
    data = get_json_object()
    edited_output = data.get("output_json") if isinstance(data.get("output_json"), dict) else None
    note = str(data.get("review_note") or data.get("note") or "")
    try:
        res = approve_ai_job(job_id, g.current_user["id"], edited_output=edited_output, review_note=note)
    except LookupError as exc:
        return jsonify({"error": str(exc)}), 404
    except (ValidationError, ValueError) as exc:
        return jsonify({"error": str(exc)}), 400
    return jsonify({"ok": True, **res})


@ai_bp.route("/ai/api/jobs/<int:job_id>/reject", methods=["POST"])
@require_module("ai", "approve")
def api_ai_reject_job(job_id: int):
    data = get_json_object()
    note = str(data.get("review_note") or data.get("note") or "")
    try:
        job = reject_ai_job(job_id, g.current_user["id"], review_note=note)
    except LookupError as exc:
        return jsonify({"error": str(exc)}), 404
    except ValidationError as exc:
        return jsonify({"error": str(exc)}), 400
    return jsonify({"ok": True, "job": job})


@ai_bp.route("/ai/api/budget", methods=["GET"])
@require_module("ai", "view")
def api_ai_budget():
    return jsonify({"ok": True, **get_ai_budget_status()})


@ai_bp.route("/ai/api/v3/qa", methods=["POST"])
@require_module("ai", "view")
def api_ai_v3_qa():
    """Strictly read-only business Q&A from RBAC-scoped DB snapshots."""
    data = get_json_object()
    try:
        res = answer_readonly_qa(g.current_user, str(data.get("question") or ""))
    except ValidationError as exc:
        return jsonify({"error": str(exc)}), 400
    return jsonify(res)
