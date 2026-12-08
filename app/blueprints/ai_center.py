"""AI Command Center blueprint (Section 4.2.11)."""
from __future__ import annotations

from flask import Blueprint, g, jsonify, render_template, request

from app.ai_center import (
    BudgetExhaustedError,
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
    return render_template("ai_center.html", jobs=jobs, selected_job=selected, budget=budget, leads=leads)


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
