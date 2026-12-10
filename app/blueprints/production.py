"""Production Pipeline blueprint: 7-stage Kanban, Revision Overage Guard, SLA Timers, Links-Only Assets."""
from __future__ import annotations

from datetime import datetime, timedelta
from decimal import Decimal, InvalidOperation
import re
from typing import Any

from flask import Blueprint, g, jsonify, render_template, request
from psycopg.types.json import Jsonb

from app.audit import log_audit, push_notification
from app.board_v3 import (
    ACTIVE_TIMER_STATUSES,
    CLOSED_STATUSES,
    REVISION_CAUSES,
    STOP_TIMER_STATUSES,
    is_board_v3,
    legacy_stage_for_status,
    load_board_reference_data,
    resolve_user_role_code,
    user_transition_rules,
    v3_status_for_stage,
)
from app.db import db_cursor, query_all, query_one
from app.gamification import (
    is_gamification_active,
    normalize_fault_scope,
    on_deliverable_completed,
    on_deliverable_delivered,
    on_deliverable_rejected,
    on_deliverable_revision,
    validate_revision_cause_actor,
)
from app.permissions import decide, scope_sql
from app.rbac import editor_scope_employee_id, has_permission, is_superadmin_user, require_module
from app.safe_input import bounded_decimal, bounded_int, clean_text, json_body, register_input_error_handlers, validate_asset_link
from app.settings_engine import get_custom_fields, get_custom_values, get_setting
from app.utils import d2, today_dhaka, utc_now
from app.work_service import (
    auto_start_deliverable_timer,
    check_or_override_qc_gate,
    compute_time_in_status,
    ensure_deliverable_checklist_for_round,
    load_holiday_dates,
    query_work_items,
    stop_deliverable_running_timers,
)
from app.edit_framework import (
    EditError,
    EntitySpec,
    FieldSpec,
    editable_fields,
    field_history,
    jsonable,
    patch_entity,
    v_decimal,
    v_int,
    v_text,
)
from app.entity_access import can_access_entity
from app.quick_wins import require_quick_wins
from app.safe_input import ValidationError
from app.utils import DHAKA_TZ, get_json_object

production_bp = Blueprint("production", __name__)
register_input_error_handlers(production_bp)

STAGES = [
    ("footage_received", "Footage Received"),
    ("rough_cut", "Rough Cut"),
    ("sound_color", "Sound & Color"),
    ("internal_qc", "Internal QC"),
    ("client_review", "Client Review"),
    ("revisions", "Revisions"),
    ("final_delivery", "Final Delivery"),
]
STAGE_KEYS = [s[0] for s in STAGES]

_EDITOR_STAGE_TRANSITIONS: dict[str, set[str]] = {
    "footage_received": {"rough_cut"},
    "rough_cut": {"sound_color", "footage_received"},
    "sound_color": {"internal_qc", "rough_cut"},
    "internal_qc": {"client_review", "revisions", "sound_color"},
    "client_review": set(),
    "revisions": {"internal_qc", "client_review", "final_delivery"},
    "final_delivery": set(),
}


def can_access_deliverable(user: dict[str, Any] | None, deliv: dict[str, Any] | None) -> bool:
    """Enforce assignment scoping based on production.view data_scope."""
    if not user or not deliv:
        return False
    scope_emp = editor_scope_employee_id(user)
    if scope_emp is not None:
        return deliv.get("assigned_editor_id") == scope_emp
    return has_permission(user, "production", "view")


@production_bp.route("/production")
@require_module("production", "view")
def production_board():
    user = g.current_user
    scope_emp = editor_scope_employee_id(user)
    where_clause = ""
    params: tuple = ()
    if scope_emp is not None:
        where_clause = "WHERE d.assigned_editor_id = %s"
        params = (scope_emp,)

    try:
        page = max(1, int(request.args.get("page", 1)))
    except (TypeError, ValueError):
        page = 1
    try:
        per_page = min(200, max(10, int(request.args.get("per_page", 100))))
    except (TypeError, ValueError):
        per_page = 100
    offset = (page - 1) * per_page

    cnt_row = query_one(f"SELECT COUNT(*) AS c FROM deliverables d {where_clause}", params)  # nosec B608  # where clause is a fixed literal chosen by role; values bound, see docs/security/SQL_REVIEW.md
    total_deliverables = int(cnt_row["c"] or 0) if cnt_row else 0
    total_pages = max(1, (total_deliverables + per_page - 1) // per_page)
    if page > total_pages:
        page = total_pages
        offset = (page - 1) * per_page

    deliverables = query_all(
        f"""
        SELECT d.*, p.title AS project_title, c.company_name AS client_name,
               e.full_name AS editor_name,
               cv.extra_revision_fee
        FROM deliverables d
        JOIN projects p ON p.id = d.project_id
        JOIN clients c ON c.id = d.client_id
        LEFT JOIN employees e ON e.id = d.assigned_editor_id
        LEFT JOIN contracts ctr ON ctr.id = p.contract_id
        LEFT JOIN contract_versions cv ON cv.contract_id = ctr.id AND cv.version_number = ctr.current_version
        {where_clause}
        ORDER BY d.due_at ASC, d.id DESC
        LIMIT %s OFFSET %s
        """,  # nosec B608  # where clause is a fixed literal chosen by role; values bound, see docs/security/SQL_REVIEW.md
        (*params, per_page, offset),
    )
    deliv_ids = [d["id"] for d in deliverables]
    if deliv_ids:
        links = query_all(
            "SELECT * FROM asset_links WHERE deliverable_id = ANY(%s) ORDER BY created_at DESC",
            (deliv_ids,),
        )
        review_counts_rows = query_all(
            """
            SELECT deliverable_id,
                   COUNT(*) AS total_comments,
                   COUNT(*) FILTER (WHERE NOT resolved) AS unresolved_comments
            FROM review_comments
            WHERE deliverable_id = ANY(%s)
            GROUP BY deliverable_id
            """,
            (deliv_ids,),
        )
    else:
        links = []
        review_counts_rows = []
    links_by_deliv: dict[int, list[dict]] = {}
    for lk in links:
        links_by_deliv.setdefault(lk["deliverable_id"], []).append(lk)
    review_counts = {r["deliverable_id"]: r for r in review_counts_rows}

    can_create_deliverables = has_permission(user, "production", "create")
    if can_create_deliverables and not where_clause:
        projects = query_all("SELECT p.id, p.title, c.company_name FROM projects p JOIN clients c ON c.id = p.client_id WHERE p.status = 'active' ORDER BY p.id DESC")
        editors = query_all("SELECT id, full_name, skill_tags FROM employees WHERE status = 'active' ORDER BY full_name")
        clients_list = query_all("SELECT id, company_name FROM clients ORDER BY company_name")
        packages = query_all("SELECT * FROM packages WHERE is_active = TRUE ORDER BY id")
    else:
        projects = []
        editors = sorted({d["editor_name"] for d in deliverables if d.get("editor_name")})
        editors = [{"id": i, "full_name": n, "skill_tags": []} for i, n in enumerate(editors)]
        clients_list = sorted({d["client_name"] for d in deliverables if d.get("client_name")})
        clients_list = [{"id": i, "company_name": n} for i, n in enumerate(clients_list)]
        packages = []
    if where_clause:
        review_queue = query_all(
            """
            SELECT rc.*, d.title AS deliverable_title, d.stage AS deliverable_stage, cl.company_name AS client_name
            FROM review_comments rc
            JOIN deliverables d ON d.id = rc.deliverable_id
            JOIN clients cl ON cl.id = d.client_id
            WHERE NOT rc.resolved AND d.assigned_editor_id = %s
            ORDER BY rc.created_at DESC
            LIMIT 50
            """,
            params,
        )
    else:
        review_queue = query_all(
            """
            SELECT rc.*, d.title AS deliverable_title, d.stage AS deliverable_stage, cl.company_name AS client_name
            FROM review_comments rc
            JOIN deliverables d ON d.id = rc.deliverable_id
            JOIN clients cl ON cl.id = d.client_id
            WHERE NOT rc.resolved
            ORDER BY rc.created_at DESC
            LIMIT 50
            """
        )
    active_view = (request.args.get("view") or "board").strip().lower()
    if active_view not in ("board", "list", "table", "gantt", "calendar"):
        active_view = "board"
    saved_view_id = bounded_int(request.args.get("saved"), 1, 10_000_000, default=0) if request.args.get("saved") else None
    wip_limits = get_setting("production", "wip_limits", {}) or {}
    saved_views = query_all(
        """
        SELECT * FROM saved_views
        WHERE module_key = 'production'
          AND (owner_user_id = %s OR visibility = 'everyone' OR (visibility = 'role' AND shared_role_id = %s))
        ORDER BY is_default_for_owner DESC, id DESC
        """,
        (user["id"], user.get("role_id")),
    )
    work_bundle = query_work_items(user, {"view": active_view, "include_tasks": active_view != "board"})
    stage_counts: dict[str, int] = {}
    for dv in deliverables:
        stage_counts[dv["stage"]] = stage_counts.get(dv["stage"], 0) + 1
    work_templates = query_all("SELECT id, name, project_type FROM work_templates WHERE is_active = TRUE ORDER BY id")
    holidays_list = [h.isoformat() for h in sorted(load_holiday_dates())]
    time_in_status = compute_time_in_status()
    v3_refs = load_board_reference_data()

    return render_template(
        "production.html",
        stages=STAGES,
        deliverables=deliverables,
        links_by_deliv=links_by_deliv,
        review_counts=review_counts,
        review_queue=review_queue,
        packages=packages,
        clients_list=clients_list,
        projects=projects,
        editors=editors,
        page=page,
        per_page=per_page,
        total_deliverables=total_deliverables,
        total_pages=total_pages,
        active_view=active_view,
        saved_view_id=saved_view_id,
        saved_views=saved_views,
        wip_limits=wip_limits,
        stage_counts=stage_counts,
        work_items=work_bundle["items"],
        work_groups=work_bundle["groups"],
        dependencies=work_bundle["dependencies"],
        work_templates=work_templates,
        holidays_list=holidays_list,
        time_in_status=time_in_status,
        **v3_refs,
    )


@production_bp.route("/production/api/deliverables", methods=["POST"])
@require_module("production", "create")
def api_create_deliverable():
    data = json_body()
    project_id = bounded_int(data.get("project_id"), 1, 2**31 - 1, default=0)
    proj = query_one(
        """
        SELECT p.*, cv.included_revisions, cv.sla_turnaround_hours
        FROM projects p
        LEFT JOIN contracts ctr ON ctr.id = p.contract_id
        LEFT JOIN contract_versions cv ON cv.contract_id = ctr.id AND cv.version_number = ctr.current_version
        WHERE p.id = %s
        """,
        (project_id,),
    )
    if not proj:
        return jsonify({"error": "Project not found"}), 404

    title = clean_text(data.get("title"), 200, keep_newlines=False)
    if not title:
        return jsonify({"error": "title is required"}), 400

    raw_url_in = data.get("raw_footage_url")
    raw_url = validate_asset_link(raw_url_in) if isinstance(raw_url_in, str) and raw_url_in.strip() else ""
    if raw_url_in not in (None, "") and not raw_url:
        return jsonify({"error": "raw_footage_url must be an https link on an allowed host (no file uploads)"}), 400

    dtype = clean_text(data.get("deliverable_type", "YouTube Video"), 60, keep_newlines=False) or "YouTube Video"
    turnaround_map = get_setting("production", "default_turnaround_hours", {}) or {}
    default_tat = turnaround_map.get(dtype, 48) if isinstance(turnaround_map, dict) else 48
    sla_hours = bounded_int(data.get("sla_hours") or proj["sla_turnaround_hours"] or default_tat, 1, 24 * 365)
    included_revs = bounded_int(data.get("included_revisions") if data.get("included_revisions") is not None else (proj["included_revisions"] or 2), 0, 100)
    editor_id_in = data.get("assigned_editor_id")
    editor_id = bounded_int(editor_id_in, 1, 2**31 - 1) if editor_id_in not in (None, "", 0) else None
    if editor_id is not None and not query_one("SELECT id FROM employees WHERE id = %s AND status = 'active'", (editor_id,)):
        return jsonify({"error": "assigned_editor_id does not match an active employee"}), 400
    est_hours = bounded_decimal(data.get("estimated_hours"), Decimal("0"), Decimal("100000"), default=Decimal("12"))
    finished_min = bounded_decimal(data.get("finished_minutes"), Decimal("0"), Decimal("100000"), default=Decimal("15"))
    now = utc_now()
    due_at = now + timedelta(hours=sla_hours)

    with db_cursor(commit=True) as cur:
        cur.execute(
            """
            INSERT INTO deliverables
                (project_id, client_id, title, deliverable_type, work_type_key, stage, status, assigned_editor_id,
                 estimated_hours, finished_minutes, sla_hours, footage_received_at, due_at,
                 sla_status, included_revisions_snapshot, brief_notes)
            VALUES (%s, %s, %s, %s, %s, 'footage_received', 'to_do', %s, %s, %s, %s, %s, %s, 'on_track', %s, %s)
            RETURNING *
            """,
            (
                project_id,
                proj["client_id"],
                title,
                dtype,
                _resolve_work_type_key(dtype),
                editor_id,
                est_hours,
                finished_min,
                sla_hours,
                now,
                due_at,
                included_revs,
                clean_text(data.get("brief_notes"), 2000),
            ),
        )
        deliv = cur.fetchone()
        cur.execute(
            "INSERT INTO deliverable_stages (deliverable_id, from_stage, to_stage, from_status, to_status, changed_by, note) VALUES (%s, NULL, 'footage_received', NULL, 'to_do', %s, 'Deliverable created')",
            (deliv["id"], g.current_user["id"]),
        )
        if raw_url:
            cur.execute(
                "INSERT INTO asset_links (deliverable_id, link_kind, version_label, url, access_note, added_by) VALUES (%s, 'raw_footage', 'raw', %s, 'Initial footage folder', %s)",
                (deliv["id"], raw_url, g.current_user["id"]),
            )
    log_audit("deliverable_created", "deliverable", deliv["id"], new_data={"title": title, "sla_hours": sla_hours})
    return jsonify({"ok": True, "deliverable": deliv}), 201


def _maybe_generate_editor_pay_item(cur, deliv: dict, trigger_event: str, actor_id: int) -> dict | None:
    """Create a pending pay_item when earning_trigger matches and check Payout Budget Ceiling."""
    editor_id = deliv.get("assigned_editor_id")
    if not editor_id:
        return None
    cur.execute(
        """
        SELECT * FROM pay_profiles
        WHERE employee_id = %s AND status = 'active'
          AND pay_type IN ('per_project', 'hybrid')
          AND earning_trigger = %s
        ORDER BY effective_from DESC LIMIT 1
        """,
        (editor_id, trigger_event),
    )
    prof = cur.fetchone()
    if not prof:
        return None

    # Prevent duplicate payout for the same deliverable
    cur.execute(
        "SELECT id FROM pay_items WHERE deliverable_id = %s AND employee_id = %s AND source_type = 'project' AND status <> 'voided'",
        (deliv["id"], editor_id),
    )
    if cur.fetchone():
        return None

    cur.execute("SELECT * FROM projects WHERE id = %s", (deliv["project_id"],))
    proj = cur.fetchone()
    basis = prof["per_project_basis"] or "deliverable"
    rate = d2(prof["per_project_rate"])
    if basis == "minute":
        amt = d2(rate * d2(deliv["finished_minutes"] or 1))
    elif basis == "percent" and proj:
        amt = d2(d2(proj["budget_amount"]) * (rate / Decimal("100.00")))
    else:
        amt = rate

    if amt <= Decimal("0.00"):
        return None

    from app.blueprints.accounting import resolve_fx_rate

    curr = prof["currency"] or "BDT"
    fx_rate = resolve_fx_rate(curr, cur=cur)
    amt_bdt = d2(amt * fx_rate)

    # Check Project Payout Budget Ceiling
    budget_flag = False
    if proj and d2(proj["budget_amount"]) > Decimal("0.00"):
        pfx = resolve_fx_rate(proj["currency"], cur=cur)
        proj_rev_bdt = d2(d2(proj["budget_amount"]) * pfx)

        cur.execute(
            "SELECT COALESCE(SUM(amount_bdt), 0) AS total_paid FROM pay_items WHERE project_id = %s AND status <> 'voided' AND source_type IN ('project', 'bonus')",
            (proj["id"],),
        )
        existing_bdt = d2(cur.fetchone()["total_paid"])
        ceiling_pct = d2(proj["payout_ceiling_percent"] or get_setting("payroll", "payout_budget_ceiling_percent", 35.0))
        if proj_rev_bdt > Decimal("0.00") and ((existing_bdt + amt_bdt) / proj_rev_bdt * Decimal("100.00")) > ceiling_pct:
            budget_flag = True
            push_notification(
                title=f"RED FLAG: Payout Ceiling Exceeded ({proj['title']})",
                body=f"Total editor payouts exceed {ceiling_pct}% of project revenue.",
                link="/payroll",
                severity="danger",
                role_code="accounts",
                commit=False,
            )

    cur.execute(
        """
        INSERT INTO pay_items
            (employee_id, source_type, project_id, deliverable_id, description, amount, currency,
             fx_rate_to_bdt, amount_bdt, status, budget_flag_triggered, creator_id)
        VALUES (%s, 'project', %s, %s, %s, %s, %s, %s, %s, 'pending', %s, %s)
        RETURNING *
        """,
        (
            editor_id,
            deliv["project_id"],
            deliv["id"],
            f"Deliverable payout: {deliv['title']} ({basis})",
            amt,
            curr,
            fx_rate,
            amt_bdt,
            budget_flag,
            actor_id,
        ),
    )
    return cur.fetchone()


def _validate_stage_transition_for_actor(
    actor: dict[str, Any] | None,
    deliv: dict[str, Any],
    from_stage: str,
    to_stage: str,
) -> tuple[dict, int] | None:
    if not actor:
        return {"error": "Forbidden: actor user not found"}, 403
    if has_permission(actor, "production", "approve"):
        return None
    if not can_access_deliverable(actor, deliv):
        return {"error": "Forbidden: deliverable is not assigned to you"}, 403
    allowed_targets = _EDITOR_STAGE_TRANSITIONS.get(from_stage, set())
    if to_stage not in allowed_targets:
        return {"error": f"Stage transition from '{from_stage}' to '{to_stage}' requires PM/Owner approval."}, 409
    if to_stage == "final_delivery" and not deliv.get("client_approved_at"):
        return {"error": "Client approval is required before an editor can ship final delivery (PM/Owner can override)."}, 409
    return None


def execute_stage_transition(
    deliv_id: int,
    to_stage: str,
    actor_user_id: int | None,
    note: str = "",
    link_url: str = "",
    version_label: str = "",
    integration_actor: str | None = None,
    qc_override_reason: str = "",
    revision_cause: str = "",
    fault_scope: dict[str, Any] | None = None,
) -> tuple[dict, int]:
    """Perform deliverable stage transition with state machine, RBAC, SLA pause/resume & revision overage guard.

    ``integration_actor`` (e.g. "frameio") performs a signed-webhook transition without impersonating a human user:
    the actor id is NULL in revisions/stages/audit and only client_review -> revisions is permitted.
    """
    if to_stage not in STAGE_KEYS:
        return {"error": "Invalid target stage"}, 400

    if integration_actor:
        actor = None
        actor_user_id = None
    else:
        actor = query_one(
            """
            SELECT u.id, u.designation_id, u.role_id, u.client_id, u.status, u.totp_enabled,
                   r.code AS role_code, r.is_superadmin, r.requires_mfa AS role_requires_mfa,
                   r.archived_at AS role_archived_at
            FROM users u
            LEFT JOIN roles r ON r.id = u.role_id
            WHERE u.id = %s AND u.status = 'active'
            """,
            (actor_user_id,),
        )
    lock_overage = bool(get_setting("production", "revision_overage_lock", True))
    pause_enabled = bool(get_setting("production", "sla_pause_on_client_review", True))
    now_utc = utc_now()
    overage_triggered = False
    clean_cause = (revision_cause or "").strip().lower()
    if clean_cause and clean_cause not in REVISION_CAUSES:
        return {"error": f"revision_cause must be one of {sorted(REVISION_CAUSES)}", "code": "validation_error"}, 400

    with db_cursor(commit=True) as cur:
        cur.execute("SELECT * FROM deliverables WHERE id = %s FOR UPDATE", (deliv_id,))
        locked_d = cur.fetchone()
        if not locked_d:
            return {"error": "Deliverable not found"}, 404
        cur.execute(
            """
            SELECT p.pm_id, cv.extra_revision_fee
            FROM projects p
            LEFT JOIN contracts ctr ON ctr.id = p.contract_id
            LEFT JOIN contract_versions cv ON cv.contract_id = ctr.id AND cv.version_number = ctr.current_version
            WHERE p.id = %s
            """,
            (locked_d["project_id"],),
        )
        proj_meta = cur.fetchone() or {}

        from_stage = locked_d["stage"]
        if integration_actor:
            gate_err_locked = None
            if integration_actor == "clickup":
                pass
            elif from_stage != "client_review" or to_stage != "revisions":
                gate_err_locked = ({"error": f"Integration '{integration_actor}' may only request revisions during client_review."}, 409)
        else:
            gate_err_locked = _validate_stage_transition_for_actor(actor, locked_d, from_stage, to_stage)
        if gate_err_locked:
            return gate_err_locked
        qc_err = check_or_override_qc_gate(cur, locked_d, actor, actor_user_id, from_stage, to_stage, override_reason=qc_override_reason)
        if qc_err:
            return qc_err
        wip_limits = get_setting("production", "wip_limits", {}) or {}
        if isinstance(wip_limits, dict) and to_stage in wip_limits and to_stage != from_stage:
            wip_lim = int(wip_limits[to_stage])
            cur.execute("SELECT COUNT(*) AS c FROM deliverables WHERE stage = %s", (to_stage,))
            cur_wip = int(cur.fetchone()["c"] or 0)
            if cur_wip >= wip_lim and not (note or "").strip():
                return {
                    "error": f"WIP limit ({cur_wip}/{wip_lim}) reached in '{to_stage}'; provide a note/reason to move into a full column",
                    "wip_limit_exceeded": True,
                    "stage": to_stage,
                    "limit": wip_lim,
                }, 409
        if lock_overage and from_stage == "revisions" and locked_d["extra_revision_overage_flagged"] and not locked_d["extra_revision_approved"]:
            return {"error": "Revision overage flag active: PM must approve extra revision charge before moving forward."}, 409

        new_rev_count = locked_d["revision_count"]
        overage_flagged = locked_d["extra_revision_overage_flagged"]
        overage_approved = locked_d["extra_revision_approved"]
        new_sla_status = "delivered" if to_stage == "final_delivery" else locked_d["sla_status"]

        # RecReview Dual-Deadline SLA Pause Engine calculated strictly under row lock
        new_paused_at = locked_d.get("sla_paused_at")
        new_paused_seconds = int(locked_d.get("sla_paused_seconds") or 0)
        new_due_at = locked_d["due_at"]
        if pause_enabled:
            if to_stage == "client_review" and from_stage != "client_review":
                new_paused_at = now_utc
            elif from_stage == "client_review" and to_stage != "client_review" and locked_d.get("sla_paused_at"):
                paused_delta = max(0, int((now_utc - locked_d["sla_paused_at"]).total_seconds()))
                new_paused_seconds += paused_delta
                new_due_at = locked_d["due_at"] + timedelta(seconds=paused_delta)
                new_paused_at = None
            elif to_stage == "final_delivery":
                new_paused_at = None

        # Increment client revision counter only on client_review -> revisions (never on internal_qc)
        if from_stage == "client_review" and to_stage == "revisions":
            if is_gamification_active():
                if not clean_cause and not integration_actor:
                    return {
                        "error": "A revision cause is required when returning a delivered item for revision.",
                        "code": "revision_cause_required",
                        "needs_revision_cause": True,
                    }, 422
                if actor_user_id is not None:
                    cause_err = validate_revision_cause_actor(cur, locked_d, actor_user_id)
                    if cause_err:
                        return cause_err
            f_scope = normalize_fault_scope(cur, deliv_id, clean_cause, fault_scope) if clean_cause else {}
            new_rev_count = (locked_d["revision_count"] or 0) + 1
            if new_rev_count > (locked_d["included_revisions_snapshot"] or 0):
                overage_triggered = True
                overage_flagged = True
                overage_approved = False
                fee = d2(proj_meta.get("extra_revision_fee") or 150)
                cur.execute(
                    """
                    INSERT INTO revisions (
                        deliverable_id, round_number, requested_by_type, requested_by_id, notes,
                        is_overage, overage_fee, cause, cause_set_by, cause_set_at, fault_scope
                    )
                    VALUES (%s, %s, 'client', %s, %s, TRUE, %s, %s, %s, %s, %s)
                    RETURNING id
                    """,
                    (
                        deliv_id, new_rev_count, actor_user_id, note or "Extra revision round", fee,
                        clean_cause or None, actor_user_id if clean_cause else None,
                        now_utc if clean_cause else None, Jsonb(f_scope),
                    ),
                )
                rev_id = int(cur.fetchone()["id"])
                push_notification(
                    title=f"Revision Overage Flag: {locked_d['title']}",
                    body=f"Round {new_rev_count} exceeds contract limit ({locked_d['included_revisions_snapshot']}). PM approval required.",
                    link="/production",
                    severity="danger",
                    user_id=proj_meta.get("pm_id"),
                    role_code="pm" if not proj_meta.get("pm_id") else None,
                    commit=False,
                )
            else:
                cur.execute(
                    """
                    INSERT INTO revisions (
                        deliverable_id, round_number, requested_by_type, requested_by_id, notes,
                        is_overage, cause, cause_set_by, cause_set_at, fault_scope
                    )
                    VALUES (%s, %s, 'client', %s, %s, FALSE, %s, %s, %s, %s)
                    RETURNING id
                    """,
                    (
                        deliv_id, new_rev_count, actor_user_id, note or f"Revision round {new_rev_count}",
                        clean_cause or None, actor_user_id if clean_cause else None,
                        now_utc if clean_cause else None, Jsonb(f_scope),
                    ),
                )
                rev_id = int(cur.fetchone()["id"])
            if clean_cause:
                on_deliverable_revision(cur, deliv_id, rev_id, clean_cause, f_scope, note, actor_user_id)

        synced_status = v3_status_for_stage(to_stage)
        cur.execute(
            """
            UPDATE deliverables
            SET stage = %s,
                status = %s,
                revision_count = %s,
                extra_revision_overage_flagged = %s,
                extra_revision_approved = %s,
                sla_status = %s,
                sla_paused_at = %s,
                sla_paused_seconds = %s,
                due_at = %s,
                delivered_at = CASE WHEN %s = 'final_delivery' THEN COALESCE(delivered_at, NOW()) ELSE delivered_at END,
                updated_at = NOW()
            WHERE id = %s
            RETURNING *
            """,
            (
                to_stage,
                synced_status,
                new_rev_count,
                overage_flagged,
                overage_approved,
                new_sla_status,
                new_paused_at,
                new_paused_seconds,
                new_due_at,
                to_stage,
                deliv_id,
            ),
        )
        updated = cur.fetchone()
        cur.execute(
            "INSERT INTO deliverable_stages (deliverable_id, from_stage, to_stage, from_status, to_status, changed_by, note) VALUES (%s, %s, %s, %s, %s, %s, %s)",
            (deliv_id, from_stage, to_stage, locked_d.get("status"), synced_status, actor_user_id, note),
        )

        if link_url:
            link_url = validate_asset_link(link_url)
            if not link_url:
                raise ValueError("Invalid external link URL (https on an allowed host required)")
            kind = "final_delivery" if to_stage == "final_delivery" else "review_v"
            cur.execute(
                "INSERT INTO asset_links (deliverable_id, link_kind, version_label, url, access_note, added_by) VALUES (%s, %s, %s, %s, %s, %s)",
                (deliv_id, kind, version_label or f"v{new_rev_count + 1}", link_url, note, actor_user_id),
            )

        pay_item = None
        if to_stage == "client_review":
            on_deliverable_delivered(cur, updated, actor_user_id, now_utc=now_utc)
        if to_stage == "final_delivery":
            pay_item = _maybe_generate_editor_pay_item(cur, updated, "final_delivery", actor_user_id)
            on_deliverable_completed(cur, updated, actor_user_id, now_utc=now_utc)

        log_audit(
            "deliverable_stage_changed",
            "deliverable",
            deliv_id,
            old_data={"stage": from_stage, "revision_count": locked_d["revision_count"]},
            new_data={
                "stage": to_stage,
                "revision_count": new_rev_count,
                "overage_triggered": overage_triggered,
                "sla_paused_seconds": new_paused_seconds,
                "pay_item_id": pay_item["id"] if pay_item else None,
            },
            actor_id=actor_user_id,
            actor_email=f"{integration_actor}@integration" if integration_actor else None,
            source=integration_actor or "web",
            cur=cur,
        )
    from app.automation_engine import trigger_automations
    payload_evt = {
        "entity_type": "deliverable",
        "entity_id": deliv_id,
        "deliverable_id": deliv_id,
        "title": updated["title"],
        "from_stage": from_stage,
        "stage": to_stage,
        "to_stage": to_stage,
        "owner_id": proj_meta.get("pm_id"),
        "deliverable": {
            "id": deliv_id,
            "title": updated["title"],
            "priority": int(updated.get("priority") or 3),
            "stage": to_stage,
            "revision_count": new_rev_count,
        },
        "project": {"id": updated["project_id"], "pm_id": proj_meta.get("pm_id")},
    }
    trigger_automations(
        "deliverable.stage_changed",
        payload_evt,
        idempotency_key_base=f"deliv.stage:{deliv_id}:{to_stage}:{new_rev_count}",
        previous={"deliverable": {"stage": from_stage}, "stage": from_stage},
    )
    if overage_triggered:
        trigger_automations(
            "deliverable.revision_overage",
            {**payload_evt, "revision_count": new_rev_count, "included": int(locked_d.get("included_revisions_snapshot") or 0)},
            idempotency_key_base=f"deliv.overage:{deliv_id}:{new_rev_count}",
        )
    if integration_actor != "clickup":
        try:
            from app.clickup_sync import enqueue_clickup_push
            enqueue_clickup_push("deliverable", deliv_id)
        except Exception:
            import logging
            logging.getLogger("storyzenic.production").debug("clickup enqueue skipped", exc_info=True)
    return {"ok": True, "deliverable": updated, "overage_triggered": overage_triggered, "sla_paused_seconds": new_paused_seconds}, 200


@production_bp.route("/production/api/deliverables/<int:deliv_id>/transition", methods=["POST"])
@require_module("production", "edit")
def api_transition_deliverable(deliv_id: int):
    data = json_body()
    payload, code = execute_stage_transition(
        deliv_id=deliv_id,
        to_stage=clean_text(data.get("to_stage"), 40, keep_newlines=False),
        actor_user_id=g.current_user["id"],
        note=clean_text(data.get("note"), 500),
        link_url=clean_text(data.get("link_url"), 2048, keep_newlines=False),
        version_label=clean_text(data.get("version_label"), 40, keep_newlines=False),
        qc_override_reason=clean_text(data.get("qc_override_reason") or "", 500),
        revision_cause=clean_text(data.get("revision_cause") or "", 40, keep_newlines=False),
        fault_scope=data.get("fault_scope") if isinstance(data.get("fault_scope"), dict) else None,
    )
    return jsonify(payload), code


@production_bp.route("/production/api/deliverables/<int:deliv_id>/approve-overage", methods=["POST"])
@require_module("production", "approve")
def api_approve_overage(deliv_id: int):
    """Approve (or, owner only, waive/reduce) an extra revision overage.

    Dual control: the approver must differ from the user who triggered the overage round. Fees are capped at the
    contract rate; waiving or reducing a fee is owner-only and needs a reason. The state flip is a single
    conditional UPDATE so concurrent approvals cannot double-bill, and the audit row shares the transaction.
    """
    data = json_body()
    bill_client = data.get("bill_client", True)
    if not isinstance(bill_client, bool):
        return jsonify({"error": "bill_client must be a boolean"}), 400
    reason = clean_text(data.get("reason"), 500, keep_newlines=False)
    actor = g.current_user
    deliv = query_one(
        """
        SELECT d.*, p.contract_id, cv.extra_revision_fee, cv.currency
        FROM deliverables d
        JOIN projects p ON p.id = d.project_id
        LEFT JOIN contracts ctr ON ctr.id = p.contract_id
        LEFT JOIN contract_versions cv ON cv.contract_id = ctr.id AND cv.version_number = ctr.current_version
        WHERE d.id = %s
        """,
        (deliv_id,),
    )
    if not deliv:
        return jsonify({"error": "Deliverable not found"}), 404

    if not deliv.get("extra_revision_overage_flagged"):
        return jsonify({"error": "No active extra-revision overage flag on this deliverable."}), 409
    if deliv.get("extra_revision_approved"):
        return jsonify({"error": "Extra-revision overage has already been approved for this deliverable."}), 409

    contract_fee = d2(deliv.get("extra_revision_fee") or 150)
    try:
        raw_fee = data.get("overage_fee")
        fee = d2(raw_fee if raw_fee not in (None, "") else contract_fee) if bill_client else Decimal("0.00")
    except (InvalidOperation, ValueError, TypeError):
        return jsonify({"error": "Invalid numeric overage_fee"}), 400
    if fee < Decimal("0.00"):
        return jsonify({"error": "overage_fee must be non-negative"}), 400
    if fee > contract_fee:
        return jsonify({"error": f"overage_fee cannot exceed the contract rate ({contract_fee})"}), 400
    is_waiver = (not bill_client) or fee < contract_fee
    if is_waiver:
        if not is_superadmin_user(actor):
            return jsonify({"error": "Only the owner can waive or reduce an overage fee"}), 403
        if len(reason) < 5:
            return jsonify({"error": "A reason is required when waiving or reducing an overage fee"}), 400

    with db_cursor(commit=True) as cur:
        cur.execute(
            "SELECT id, requested_by_id FROM revisions WHERE deliverable_id = %s AND is_overage = TRUE ORDER BY id DESC LIMIT 1 FOR UPDATE",
            (deliv_id,),
        )
        rev = cur.fetchone()
        if rev and rev["requested_by_id"] == actor["id"]:
            return jsonify({"error": "Dual-control violation: the user who triggered the overage cannot approve or waive it"}), 403
        cur.execute(
            """
            UPDATE deliverables
            SET extra_revision_approved = TRUE,
                extra_revision_fee_applied = extra_revision_fee_applied + %s,
                updated_at = (NOW() AT TIME ZONE 'UTC')
            WHERE id = %s AND extra_revision_approved = FALSE AND extra_revision_overage_flagged = TRUE
            RETURNING id
            """,
            (fee, deliv_id),
        )
        if not cur.fetchone():
            return jsonify({"error": "Extra-revision overage has already been approved for this deliverable."}), 409
        if rev:
            cur.execute(
                "UPDATE revisions SET pm_approved = TRUE, pm_approver_id = %s, overage_fee = %s, overage_reason = %s WHERE id = %s",
                (actor["id"], fee, reason, rev["id"]),
            )
        log_audit(
            "revision_overage_approved",
            "deliverable",
            deliv_id,
            new_data={
                "bill_client": bill_client,
                "fee": str(fee),
                "contract_fee": str(contract_fee),
                "waiver": is_waiver,
                "reason": reason,
                "requested_by_id": rev["requested_by_id"] if rev else None,
                "approver_id": actor["id"],
            },
            cur=cur,
        )
    return jsonify({"ok": True, "fee_applied": str(fee)})


@production_bp.route("/production/api/deliverables/<int:deliv_id>/links", methods=["POST"])
@require_module("production", "edit")
def api_add_asset_link(deliv_id: int):
    """Links-only policy: strictly forbid binary video file uploads and store validated external URLs."""
    if request.files:
        return jsonify({"error": "Links-only policy: binary file uploads are forbidden. Paste a Drive/Dropbox/Frame.io URL."}), 400
    deliv = query_one("SELECT id, assigned_editor_id, client_id, client_approved_at FROM deliverables WHERE id = %s", (deliv_id,))
    if not deliv:
        return jsonify({"error": "Deliverable not found"}), 404
    if not can_access_deliverable(g.current_user, deliv):
        return jsonify({"error": "Forbidden: deliverable is not assigned to you"}), 403
    data = json_body()
    url_in = data.get("url")
    kind = data.get("link_kind", "review_v")
    if kind not in ("raw_footage", "working_project", "review_v", "final_delivery"):
        return jsonify({"error": "Invalid link_kind"}), 400
    if kind == "final_delivery" and not deliv.get("client_approved_at") and not has_permission(g.current_user, "production", "approve"):
        return jsonify({"error": "final_delivery links require client approval or production.approve"}), 403
    url = validate_asset_link(url_in) if isinstance(url_in, str) else ""
    if not url:
        return jsonify({"error": "A valid https URL on an allowed host is required (no credentials in the URL)"}), 400

    with db_cursor(commit=True) as cur:
        cur.execute(
            """
            INSERT INTO asset_links (deliverable_id, link_kind, version_label, url, access_note, added_by)
            VALUES (%s, %s, %s, %s, %s, %s)
            RETURNING *
            """,
            (deliv_id, kind, clean_text(data.get("version_label") or "v1", 40, keep_newlines=False), url, clean_text(data.get("access_note"), 500), g.current_user["id"]),
        )
        link = cur.fetchone()
    log_audit("asset_link_added", "deliverable", deliv_id, new_data={"kind": kind, "url": url})
    return jsonify({"ok": True, "link": link}), 201


def parse_timecode_sec(raw_tc: Any) -> tuple[float, str]:
    """Parse MM:SS or HH:MM:SS or numeric seconds into (seconds, canonical MM:SS label)."""
    if raw_tc is None:
        return 0.0, "00:00"
    txt = str(raw_tc).strip()
    if ":" in txt:
        parts = [p for p in txt.split(":") if p.strip().isdigit()]
        try:
            if len(parts) == 2:
                sec = int(parts[0]) * 60 + int(parts[1])
            elif len(parts) == 3:
                sec = int(parts[0]) * 3600 + int(parts[1]) * 60 + int(parts[2])
            else:
                sec = 0
        except Exception:
            sec = 0
    else:
        try:
            sec = max(0, int(float(txt)))
        except Exception:
            sec = 0
    mins, rem = divmod(sec, 60)
    hrs, mins = divmod(mins, 60)
    lbl = f"{hrs:02d}:{mins:02d}:{rem:02d}" if hrs else f"{mins:02d}:{rem:02d}"
    return float(sec), lbl


@production_bp.route("/production/api/deliverables/<int:deliv_id>/log-hours", methods=["POST"])
@require_module("production", "edit")
def api_log_deliverable_hours(deliv_id: int):
    deliv = query_one("SELECT id, assigned_editor_id, client_id FROM deliverables WHERE id = %s", (deliv_id,))
    if not deliv:
        return jsonify({"error": "Deliverable not found"}), 404
    if not can_access_deliverable(g.current_user, deliv):
        return jsonify({"error": "Forbidden: deliverable is not assigned to you"}), 403
    data = json_body()
    try:
        hrs = d2(data.get("hours") or 0)
    except (InvalidOperation, ValueError, TypeError):
        return jsonify({"error": "Valid numeric hours value required"}), 400
    if hrs <= 0:
        return jsonify({"error": "Positive hours value required"}), 400
    with db_cursor(commit=True) as cur:
        cur.execute(
            """
            UPDATE deliverables
            SET logged_hours = logged_hours + %s, updated_at = (NOW() AT TIME ZONE 'UTC')
            WHERE id = %s
            RETURNING id, title, logged_hours, is_billable
            """,
            (hrs, deliv_id),
        )
        row = cur.fetchone()
        if not row:
            return jsonify({"error": "Deliverable not found"}), 404
        cur.execute("SELECT id FROM employees WHERE user_id = %s", (g.current_user["id"],))
        emp_r = cur.fetchone()
        entry_emp_id = emp_r["id"] if emp_r else deliv.get("assigned_editor_id")
        if entry_emp_id:
            rem_sec = max(1, int(float(hrs) * 3600))
            end_ts = utc_now()
            while rem_sec > 0:
                seg_sec = min(rem_sec, 16 * 3600)
                start_ts = end_ts - timedelta(seconds=seg_sec)
                cur.execute(
                    """
                    INSERT INTO time_entries
                        (employee_id, deliverable_id, started_at, ended_at, source, is_billable, note, status, created_by)
                    VALUES (%s, %s, %s, %s, 'legacy_log_hours', %s, %s, 'active', %s)
                    """,
                    (entry_emp_id, deliv_id, start_ts, end_ts, bool(row.get("is_billable", True)), clean_text(data.get("note") or "Logged hours", 500), g.current_user["id"]),
                )
                rem_sec -= seg_sec
                end_ts = start_ts
    log_audit("deliverable_hours_logged", "deliverable", deliv_id, new_data={"added_hours": str(hrs), "total_logged": str(row["logged_hours"])})
    return jsonify({"ok": True, "deliverable": row})


@production_bp.route("/production/api/deliverables/<int:deliv_id>/review-comments", methods=["GET"])
@require_module("production", "view")
def api_list_review_comments(deliv_id: int):
    deliv = query_one("SELECT id, title, stage, client_id, assigned_editor_id FROM deliverables WHERE id = %s", (deliv_id,))
    if not deliv:
        return jsonify({"error": "Deliverable not found"}), 404
    if not can_access_deliverable(g.current_user, deliv):
        return jsonify({"error": "Forbidden: deliverable is not assigned to you"}), 403
    comments = query_all(
        """
        SELECT rc.*, u.full_name AS resolved_by_name
        FROM review_comments rc
        LEFT JOIN users u ON u.id = rc.resolved_by
        WHERE rc.deliverable_id = %s
        ORDER BY rc.timecode_sec ASC, rc.id ASC
        """,
        (deliv_id,),
    )
    style_rules = query_all(
        "SELECT id, category, rule_title, content FROM client_style_memory WHERE client_id = %s AND is_active = TRUE AND review_status = 'approved' ORDER BY id DESC LIMIT 12",
        (deliv["client_id"],),
    )
    return jsonify({"deliverable": deliv, "comments": comments, "style_rules": style_rules})


@production_bp.route("/production/api/deliverables/<int:deliv_id>/review-comments", methods=["POST"])
@require_module("production", "edit")
def api_add_review_comment(deliv_id: int):
    deliv = query_one("SELECT id, assigned_editor_id, client_id FROM deliverables WHERE id = %s", (deliv_id,))
    if not deliv:
        return jsonify({"error": "Deliverable not found"}), 404
    if not can_access_deliverable(g.current_user, deliv):
        return jsonify({"error": "Forbidden: deliverable is not assigned to you"}), 403
    data = json_body()
    body = clean_text(data.get("body"), 2000)
    if not body:
        return jsonify({"error": "Comment body is required"}), 400
    tc_sec, tc_lbl = parse_timecode_sec(clean_text(data.get("timecode") or data.get("timecode_sec") or "00:00", 20, keep_newlines=False))
    cat = data.get("category", "cut")
    if cat not in ("cut", "color", "sound", "vfx", "caption", "general"):
        cat = "general"
    asset_link_id = bounded_int(data.get("asset_link_id"), 1, 2**31 - 1) if data.get("asset_link_id") else None
    if asset_link_id is not None and not query_one("SELECT id FROM asset_links WHERE id = %s AND deliverable_id = %s", (asset_link_id, deliv_id)):
        return jsonify({"error": "asset_link_id does not belong to this deliverable"}), 400
    with db_cursor(commit=True) as cur:
        cur.execute(
            """
            INSERT INTO review_comments (deliverable_id, asset_link_id, timecode_sec, timecode_label, author_type, author_id, author_name, body, category)
            VALUES (%s, %s, %s, %s, 'internal', %s, %s, %s, %s)
            RETURNING *
            """,
            (deliv_id, asset_link_id, tc_sec, tc_lbl, g.current_user["id"], g.current_user["full_name"], body, cat),
        )
        c = cur.fetchone()
    log_audit("review_comment_added", "deliverable", deliv_id, new_data={"timecode": tc_lbl, "category": cat})
    return jsonify({"ok": True, "comment": c}), 201


@production_bp.route("/production/api/review-comments/<int:comment_id>/resolve", methods=["POST"])
@require_module("production", "edit")
def api_resolve_review_comment(comment_id: int):
    existing = query_one(
        """
        SELECT rc.id, d.assigned_editor_id, d.client_id
        FROM review_comments rc
        JOIN deliverables d ON d.id = rc.deliverable_id
        WHERE rc.id = %s
        """,
        (comment_id,),
    )
    if not existing:
        return jsonify({"error": "Comment not found"}), 404
    if not can_access_deliverable(g.current_user, existing):
        return jsonify({"error": "Forbidden: deliverable is not assigned to you"}), 403
    data = json_body()
    resolved = bool(data.get("resolved", True))
    with db_cursor(commit=True) as cur:
        cur.execute(
            """
            UPDATE review_comments
            SET resolved = %s,
                resolved_by = CASE WHEN %s THEN %s ELSE NULL END,
                resolved_at = CASE WHEN %s THEN (NOW() AT TIME ZONE 'UTC') ELSE NULL END
            WHERE id = %s
            RETURNING *
            """,
            (resolved, resolved, g.current_user["id"], resolved, comment_id),
        )
        c = cur.fetchone()
    if not c:
        return jsonify({"error": "Comment not found"}), 404
    log_audit("review_comment_resolved", "review_comment", comment_id, new_data={"resolved": resolved})
    return jsonify({"ok": True, "comment": c})


@production_bp.route("/production/api/deliverables/<int:deliv_id>/convert-comments-revision", methods=["POST"])
@require_module("production", "edit")
def api_convert_comments_to_revision(deliv_id: int):
    """Aggregate unresolved timecoded comments and move deliverable into 'revisions' round."""
    deliv = query_one("SELECT id, assigned_editor_id, client_id FROM deliverables WHERE id = %s", (deliv_id,))
    if not deliv:
        return jsonify({"error": "Deliverable not found"}), 404
    if not can_access_deliverable(g.current_user, deliv):
        return jsonify({"error": "Forbidden: deliverable is not assigned to you"}), 403
    unresolved = query_all(
        "SELECT timecode_label, category, body FROM review_comments WHERE deliverable_id = %s AND NOT resolved ORDER BY timecode_sec ASC, id ASC",
        (deliv_id,),
    )
    if not unresolved:
        return jsonify({"error": "No unresolved comments to convert"}), 400
    summary_note = "; ".join(f"[{r['timecode_label']} {r['category']}] {r['body']}" for r in unresolved[:8])
    payload, code = execute_stage_transition(
        deliv_id=deliv_id,
        to_stage="revisions",
        actor_user_id=g.current_user["id"],
        note=f"Timecode feedback batch ({len(unresolved)} notes): {summary_note}",
    )
    return jsonify({**payload, "converted_comments": len(unresolved)}), code


# ---------------------------------------------------------------------------
# ERP v3 Phase 0: deliverable inline edit (QUICK_WINS_V3=on). Non-financial fields only: revision fees, included
# revisions, finished minutes (pay basis), billable flag, stage and SLA clock fields are not in the allow-list.
# ---------------------------------------------------------------------------

def _resolve_work_type_key(dtype: str) -> str:
    """Map free-text v2 deliverable_type into a valid work_types.key."""
    norm = (dtype or "").strip().lower()
    mapping = {
        "long_form": "long_form",
        "youtube video": "long_form",
        "youtube long-form": "long_form",
        "vsl": "long_form",
        "short_form": "short_form",
        "shorts pack": "short_form",
        "shorts": "short_form",
        "short": "short_form",
        "reel": "short_form",
        "tiktok": "short_form",
        "demo_video": "demo_video",
        "demo video": "demo_video",
        "demo": "demo_video",
        "thumbnail_pack": "thumbnail_pack",
        "thumbnail pack": "thumbnail_pack",
        "thumbnail": "thumbnail_pack",
        "internal": "internal",
        "internal task": "internal",
    }
    key = mapping.get(norm, "long_form")
    if query_one("SELECT 1 FROM work_types WHERE key = %s", (key,)):
        return key
    return "long_form"


def _deliverable_delivered(row: dict[str, Any]) -> bool:
    return (
        row.get("stage") == "final_delivery"
        or row.get("status") in ("delivered", "client_feedback", "completed")
        or row.get("delivered_at") is not None
    )


def _deliverable_started(row: dict[str, Any]) -> bool:
    return row.get("status") in ("in_progress", "in_review", "in_revision", "delivered", "client_feedback", "completed")


def _v_work_type(value: Any, _row: dict[str, Any]) -> str:
    if not isinstance(value, str) or not value.strip():
        raise ValidationError("work_type_key is required")
    key = value.strip().lower()
    if not query_one("SELECT 1 FROM work_types WHERE key = %s AND is_active = TRUE", (key,)):
        raise ValidationError("unknown or inactive work_type_key")
    return key


def _v_start_on(value: Any, _row: dict[str, Any]):
    from datetime import date as _date

    if value in (None, ""):
        return None
    if not isinstance(value, str):
        raise ValidationError("must be YYYY-MM-DD")
    try:
        return _date.fromisoformat(value.strip()[:10])
    except ValueError:
        raise ValidationError("must be YYYY-MM-DD") from None


def _v_project(value: Any, _row: dict[str, Any]) -> int:
    pid = bounded_int(value, 1, 2**31 - 1)
    if not query_one("SELECT id FROM projects WHERE id = %s", (pid,)):
        raise ValidationError("project not found")
    return pid


def _v_client(value: Any, _row: dict[str, Any]) -> int:
    cid = bounded_int(value, 1, 2**31 - 1)
    if not query_one("SELECT id FROM clients WHERE id = %s", (cid,)):
        raise ValidationError("client not found")
    return cid


def _v_assignee(value: Any, _row: dict[str, Any]) -> int | None:
    if value is None:
        return None
    eid = bounded_int(value, 1, 2**31 - 1)
    if not query_one("SELECT id FROM employees WHERE id = %s AND status = 'active'", (eid,)):
        raise ValidationError("must be an active employee")
    return eid


def _v_due_at(value: Any, row: dict[str, Any]):
    from datetime import date as _date, datetime as _datetime

    if not isinstance(value, str) or not value.strip():
        raise ValidationError("must be an ISO date or date-time")
    text = value.strip()
    try:
        if len(text) == 10:
            day = _date.fromisoformat(text)
            current = row.get("due_at")
            tod = current.astimezone(DHAKA_TZ).timetz().replace(tzinfo=None) if isinstance(current, _datetime) else _datetime.min.time()
            parsed = _datetime.combine(day, tod, tzinfo=DHAKA_TZ)
        else:
            parsed = _datetime.fromisoformat(text.replace("Z", "+00:00"))
            if parsed.tzinfo is None:
                parsed = parsed.replace(tzinfo=DHAKA_TZ)
    except ValueError:
        raise ValidationError("must be an ISO date or date-time") from None
    if not (2000 <= parsed.year <= 2100):
        raise ValidationError("year out of range")
    return parsed


def _finalize_deliverable(cur: Any, row: dict[str, Any], changes: dict[str, Any], cleaned: dict[str, Any], _user: dict[str, Any]) -> dict[str, Any]:
    project_id = cleaned.get("project_id", row["project_id"])
    if "project_id" in changes or "client_id" in cleaned:
        cur.execute("SELECT client_id FROM projects WHERE id = %s", (project_id,))
        proj = cur.fetchone()
        project_client = proj["client_id"] if proj else None
        if "client_id" in cleaned and cleaned["client_id"] != project_client:
            raise EditError(400, "validation_error", "Some fields are invalid", fields={"client_id": "must be the client of the deliverable's project"})
        if project_client != row["client_id"]:
            changes["client_id"] = project_client
        else:
            changes.pop("client_id", None)
    if "sla_hours" in changes and "due_at" not in cleaned:
        delta = timedelta(hours=int(changes["sla_hours"]) - int(row["sla_hours"]))
        changes["due_at"] = row["due_at"] + delta
    if "work_type_key" in changes:
        if _deliverable_started(row) and not decide(_user, "production", "approve").allowed:
            raise EditError(
                403,
                "field_forbidden",
                "Changing work_type_key after work has started requires PM approval rights (production.approve)",
                fields=["work_type_key"],
            )
        cur.execute("SELECT label, checklist_template_id FROM work_types WHERE key = %s", (changes["work_type_key"],))
        wt = cur.fetchone()
        if wt:
            if "deliverable_type" not in changes:
                changes["deliverable_type"] = wt["label"]
            if wt.get("checklist_template_id") and not row.get("checklist_template_id"):
                changes["checklist_template_id"] = wt["checklist_template_id"]
    return changes


def _after_deliverable_update(cur: Any, old_row: dict[str, Any], new_row: dict[str, Any], columns: list[str], _reason: str) -> None:
    if "assigned_editor_id" in columns and old_row.get("assigned_editor_id") != new_row.get("assigned_editor_id"):
        old_emp = old_row.get("assigned_editor_id")
        if old_emp:
            from app.work_service import auto_stop_employee_timer

            actor_id = getattr(g, "current_user", {}).get("id") if getattr(g, "current_user", None) else None
            auto_stop_employee_timer(cur, int(old_emp), actor_id, deliverable_id=int(old_row["id"]), auto_stopped=True, reason="reassigned")


DELIVERABLE_SPEC = EntitySpec(
    entity_type="deliverable",
    table="deliverables",
    module="production",
    access_type="deliverable",
    scope_record=lambda row: {"id": row["id"], "project_id": row["project_id"], "assigned_editor_id": row.get("assigned_editor_id")},
    response_key="deliverable",
    finalize=_finalize_deliverable,
    after_update=_after_deliverable_update,
    fields={
        "title": FieldSpec(v_text(1, 200)),
        "brief_notes": FieldSpec(v_text(0, 4000, multiline=True)),
        # Free text until Phase 1 turns it into the controlled work type list.
        "deliverable_type": FieldSpec(v_text(1, 60)),
        "work_type_key": FieldSpec(_v_work_type, controlled_if=_deliverable_started),
        "estimated_hours": FieldSpec(v_decimal(Decimal("0"), Decimal("100000"))),
        "priority": FieldSpec(v_int(1, 4)),
        "start_on": FieldSpec(_v_start_on, min_scope="team"),
        # Planning fields: own-scope roles (editors) cannot re-plan or hand off their own work.
        "sla_hours": FieldSpec(v_int(1, 24 * 365), min_scope="team", controlled_if=_deliverable_delivered),
        "project_id": FieldSpec(_v_project, min_scope="team"),
        "client_id": FieldSpec(_v_client, min_scope="team"),
        "assigned_editor_id": FieldSpec(_v_assignee, min_scope="team"),
        "due_at": FieldSpec(_v_due_at, min_scope="team", controlled_if=_deliverable_delivered),
    },
)


@production_bp.route("/production/api/deliverables/<int:deliv_id>", methods=["GET"])
@require_module("production", "view")
@require_quick_wins
def api_get_deliverable(deliv_id: int):
    deliv = query_one("SELECT * FROM deliverables WHERE id = %s", (deliv_id,))
    if not deliv:
        return jsonify({"error": "Deliverable not found", "code": "not_found"}), 404
    if not can_access_entity(g.current_user, "deliverable", deliv_id):
        return jsonify({"error": "Forbidden: record is outside your assigned scope", "code": "forbidden_scope"}), 403
    ed_fields = editable_fields(DELIVERABLE_SPEC, deliv, deliv_id, g.current_user)
    options: dict[str, list[dict[str, Any]]] = {}
    if "project_id" in ed_fields:
        proj_rows = query_all(
            """
            SELECT p.id, p.title, c.company_name
            FROM projects p JOIN clients c ON c.id = p.client_id
            WHERE p.status = 'active' OR p.id = %s
            ORDER BY p.id DESC
            """,
            (deliv["project_id"],),
        )
        options["project_id"] = [{"value": p["id"], "label": f"{p['company_name']} — {p['title']}"} for p in proj_rows]
    if "assigned_editor_id" in ed_fields:
        ed_rows = query_all(
            "SELECT id, full_name FROM employees WHERE status = 'active' OR id = %s ORDER BY full_name",
            (deliv.get("assigned_editor_id") or -1,),
        )
        options["assigned_editor_id"] = [{"value": e["id"], "label": e["full_name"]} for e in ed_rows]
    labels: dict[str, str] = {}
    proj = query_one(
        "SELECT p.title, c.company_name FROM projects p JOIN clients c ON c.id = p.client_id WHERE p.id = %s",
        (deliv["project_id"],),
    )
    if proj:
        labels["project_id"] = f"{proj['company_name']} — {proj['title']}"
    if deliv.get("assigned_editor_id"):
        emp = query_one("SELECT full_name FROM employees WHERE id = %s", (deliv["assigned_editor_id"],))
        if emp:
            labels["assigned_editor_id"] = emp["full_name"]
    return jsonify({
        "ok": True,
        "deliverable": jsonable(deliv),
        "editable_fields": ed_fields,
        "options": options,
        "labels": labels,
        "history": field_history("deliverable", deliv_id),
    })


@production_bp.route("/production/api/deliverables/<int:deliv_id>", methods=["PATCH"])
@require_module("production", "edit")
@require_quick_wins
def api_update_deliverable(deliv_id: int):
    try:
        body, status = patch_entity(DELIVERABLE_SPEC, deliv_id, get_json_object(), g.current_user)
    except EditError as exc:
        return exc.response()
    return jsonify(body), status


# ---------------------------------------------------------------------------
# ERP v3 Phase 1: ClickUp-parity Board v3 APIs, 10-status transitions, quick-add, task detail & tags
# ---------------------------------------------------------------------------

_TAG_SLUG_RE = re.compile(r"^[a-z0-9][a-z0-9_-]{0,59}$")
_HEX_RE = re.compile(r"^#[0-9A-Fa-f]{6}$")


def _format_task_code(prefix: str | None, seq: int | None) -> str:
    pfx = (prefix or "TASK").strip()
    return f"{pfx} #{int(seq or 0)}" if seq else pfx


def _validate_v3_transition_for_actor(
    cur: Any,
    actor: dict[str, Any],
    deliv: dict[str, Any],
    from_status: str,
    to_status: str,
) -> tuple[dict[str, Any], int] | None:
    if from_status in CLOSED_STATUSES and to_status not in CLOSED_STATUSES:
        if not has_permission(actor, "production", "approve"):
            return {"error": f"Moving out of '{from_status}' requires PM or Super Admin approval.", "code": "transition_forbidden"}, 403
    if to_status == "rejected" and not has_permission(actor, "production", "approve"):
        return {"error": "Moving a deliverable to 'rejected' requires PM or Super Admin permission.", "code": "transition_forbidden"}, 403
    if has_permission(actor, "production", "approve"):
        return None
    if not can_access_deliverable(actor, deliv):
        return {"error": "Forbidden: deliverable is not assigned to you"}, 403
    role_code = resolve_user_role_code(actor)
    if not role_code:
        return {"error": "Role has no status transition rules", "code": "transition_forbidden"}, 403
    cur.execute(
        "SELECT 1 FROM status_transition_rules WHERE role_code = %s AND from_status = %s AND to_status = %s",
        (role_code, from_status, to_status),
    )
    if not cur.fetchone():
        return {
            "error": f"Status transition from '{from_status}' to '{to_status}' is not permitted for your role.",
            "code": "transition_forbidden",
        }, 403
    return None


def _deliverable_tags(cur: Any, deliv_id: int) -> list[dict[str, Any]]:
    cur.execute(
        """
        SELECT t.id, t.name, t.slug, t.color
        FROM deliverable_tags dt
        JOIN tags t ON t.id = dt.tag_id
        WHERE dt.deliverable_id = %s
        ORDER BY LOWER(t.name), t.id
        """,
        (deliv_id,),
    )
    return cur.fetchall()


def execute_v3_transition(
    deliv_id: int,
    to_status: str,
    actor_user_id: int,
    *,
    note: str = "",
    reason: str = "",
    link_url: str = "",
    version_label: str = "",
    qc_override_reason: str = "",
    revision_cause: str = "",
    fault_scope: dict[str, Any] | None = None,
) -> tuple[dict[str, Any], int]:
    """Execute a Phase 1 10-status transition enforcing all §3.3 rules inside one DB transaction."""
    clean_to = (to_status or "").strip().lower()
    if not query_one("SELECT 1 FROM work_statuses WHERE key = %s AND is_active = TRUE", (clean_to,)):
        return {"error": f"Invalid target status '{to_status}'", "code": "invalid_status"}, 400

    actor = query_one(
        """
        SELECT u.id, u.designation_id, u.role_id, u.client_id, u.status, u.totp_enabled, u.full_name,
               r.code AS role_code, r.is_superadmin, r.requires_mfa AS role_requires_mfa,
               r.archived_at AS role_archived_at
        FROM users u
        LEFT JOIN roles r ON r.id = u.role_id
        WHERE u.id = %s AND u.status = 'active'
        """,
        (actor_user_id,),
    )
    if not actor:
        return {"error": "Forbidden: actor user not found"}, 403

    clean_note = clean_text(note or "", 500)
    clean_reason = clean_text(reason or note or "", 500)
    clean_cause = (revision_cause or "").strip().lower()
    if clean_cause and clean_cause not in REVISION_CAUSES:
        return {"error": f"revision_cause must be one of {sorted(REVISION_CAUSES)}", "code": "validation_error"}, 400

    lock_overage = bool(get_setting("production", "revision_overage_lock", True))
    auto_timer_enabled = bool(get_setting("production", "auto_timer", True))
    now_utc = utc_now()
    today_d = today_dhaka()
    overage_triggered = False

    with db_cursor(commit=True) as cur:
        cur.execute("SELECT * FROM deliverables WHERE id = %s FOR UPDATE", (deliv_id,))
        locked_d = cur.fetchone()
        if not locked_d:
            return {"error": "Deliverable not found", "code": "not_found"}, 404

        from_status = locked_d.get("status") or v3_status_for_stage(locked_d["stage"])
        from_stage = locked_d["stage"]
        if clean_to == from_status:
            return {"ok": True, "deliverable": jsonable(locked_d), "noop": True}, 200

        role_err = _validate_v3_transition_for_actor(cur, actor, locked_d, from_status, clean_to)
        if role_err:
            return role_err

        if lock_overage and from_status == "in_revision" and locked_d.get("extra_revision_overage_flagged") and not locked_d.get("extra_revision_approved"):
            return {
                "error": "Revision overage flag active: PM must approve extra revision charge before moving forward.",
                "code": "overage_blocked",
                "overage_blocked": True,
            }, 409

        if from_status in CLOSED_STATUSES and clean_to not in CLOSED_STATUSES and len(clean_reason) < 5:
            return {"error": f"A reason (5+ characters) is required to reopen from '{from_status}'.", "code": "reason_required"}, 400

        if clean_to in ("rejected", "on_hold") and len(clean_reason) < 5:
            return {"error": f"A reason (5+ characters) is required to move to '{clean_to}'.", "code": "reason_required"}, 400

        wip_limits = get_setting("production", "wip_limits", {}) or {}
        if isinstance(wip_limits, dict) and clean_to in wip_limits:
            wip_lim = int(wip_limits[clean_to])
            cur.execute("SELECT COUNT(*) AS c FROM deliverables WHERE status = %s", (clean_to,))
            cur_wip = int(cur.fetchone()["c"] or 0)
            if cur_wip >= wip_lim and not (clean_note or clean_reason):
                return {
                    "error": f"WIP limit ({cur_wip}/{wip_lim}) reached in '{clean_to}'; provide a note to move into a full column",
                    "code": "wip_limit_exceeded",
                    "wip_limit_exceeded": True,
                    "status": clean_to,
                    "limit": wip_lim,
                }, 409

        # Validated link if provided in request
        validated_link = ""
        if link_url and link_url.strip():
            validated_link = validate_asset_link(link_url.strip())
            if not validated_link:
                return {"error": "Invalid external link URL (https on an allowed host required)", "code": "invalid_link"}, 400

        # Rule: awaiting_assets -> to_do needs valid footage link
        if from_status == "awaiting_assets" and clean_to == "to_do":
            cur.execute("SELECT 1 FROM asset_links WHERE deliverable_id = %s AND link_kind = 'raw_footage' LIMIT 1", (deliv_id,))
            has_footage = bool(cur.fetchone()) or bool(validated_link)
            if not has_footage:
                return {
                    "error": "A valid footage link is required to move from awaiting_assets to to_do",
                    "code": "footage_link_required",
                    "required_field": "link_url",
                }, 422

        # Rule: -> in_progress / in_revision needs an assignee
        if clean_to in ACTIVE_TIMER_STATUSES and not locked_d.get("assigned_editor_id"):
            return {
                "error": f"An assignee is required before moving to '{clean_to}'.",
                "code": "assignee_required",
            }, 422

        # Rule: in_review -> delivered needs 3-pass QC gate/override + review link
        if from_status == "in_review" and clean_to == "delivered":
            qc_err = check_or_override_qc_gate(cur, locked_d, actor, actor_user_id, "internal_qc", "client_review", override_reason=qc_override_reason)
            if qc_err:
                return qc_err
            cur.execute("SELECT 1 FROM asset_links WHERE deliverable_id = %s AND link_kind IN ('review_v', 'final_delivery') LIMIT 1", (deliv_id,))
            has_review_link = bool(cur.fetchone()) or bool(validated_link)
            if not has_review_link:
                return {
                    "error": "A valid review link is required to mark deliverable as delivered",
                    "code": "review_link_required",
                    "required_field": "link_url",
                }, 422

        # Rule: -> completed needs final link or client approval
        if clean_to == "completed":
            cur.execute("SELECT 1 FROM asset_links WHERE deliverable_id = %s AND link_kind = 'final_delivery' LIMIT 1", (deliv_id,))
            has_final_link = bool(cur.fetchone()) or bool(validated_link)
            if not has_final_link and not locked_d.get("client_approved_at"):
                return {
                    "error": "A final delivery link or recorded client approval is required to complete this deliverable.",
                    "code": "final_link_required",
                    "required_field": "link_url",
                }, 422

        # Reopening from completed/rejected: void un-finalized pay items (never delete)
        voided_pay_item_ids: list[int] = []
        if from_status in CLOSED_STATUSES and clean_to not in CLOSED_STATUSES:
            cur.execute(
                """
                SELECT pi.id, pi.payroll_run_id, pr.status AS run_status
                FROM pay_items pi
                LEFT JOIN payroll_runs pr ON pr.id = pi.payroll_run_id
                WHERE pi.deliverable_id = %s AND pi.source_type = 'project' AND pi.status <> 'voided'
                FOR UPDATE OF pi
                """,
                (deliv_id,),
            )
            p_rows = cur.fetchall()
            for pr_row in p_rows:
                if pr_row.get("payroll_run_id") and pr_row.get("run_status") not in ("voided", "superseded"):
                    return {
                        "error": "Cannot reopen deliverable: editor pay item is already attached to a payroll run.",
                        "code": "payroll_locked",
                    }, 409
            for pr_row in p_rows:
                cur.execute("UPDATE pay_items SET status = 'voided' WHERE id = %s RETURNING id", (pr_row["id"],))
                voided_pay_item_ids.append(int(pr_row["id"]))
                log_audit(
                    "pay_item_voided",
                    "pay_item",
                    pr_row["id"],
                    old_data={"status": "pending"},
                    new_data={"status": "voided", "reason": f"Deliverable reopened: {clean_reason}"},
                    actor_id=actor_user_id,
                    cur=cur,
                )

        # Fetch project metadata for overage fee & PM notifications
        cur.execute(
            """
            SELECT p.pm_id, cv.extra_revision_fee
            FROM projects p
            LEFT JOIN contracts ctr ON ctr.id = p.contract_id
            LEFT JOIN contract_versions cv ON cv.contract_id = ctr.id AND cv.version_number = ctr.current_version
            WHERE p.id = %s
            """,
            (locked_d["project_id"],),
        )
        proj_meta = cur.fetchone() or {}

        new_rev_count = int(locked_d.get("revision_count") or 0)
        overage_flagged = bool(locked_d.get("extra_revision_overage_flagged"))
        overage_approved = bool(locked_d.get("extra_revision_approved"))
        new_sla_status = "delivered" if clean_to == "completed" else ("on_track" if from_status in CLOSED_STATUSES else locked_d["sla_status"])
        new_footage_at = locked_d.get("footage_received_at")
        new_paused_at = locked_d.get("sla_paused_at")
        new_paused_seconds = int(locked_d.get("sla_paused_seconds") or 0)
        new_due_at = locked_d["due_at"]

        if from_status == "awaiting_assets" and clean_to == "to_do":
            new_footage_at = now_utc
            new_paused_at = None
            new_sla_status = "on_track"
            new_due_at = now_utc + timedelta(hours=int(locked_d.get("sla_hours") or 48))
        elif clean_to == "awaiting_assets":
            if from_status != "awaiting_assets" and not new_paused_at:
                new_paused_at = now_utc
        elif clean_to in ("delivered", "on_hold"):
            if not new_paused_at:
                new_paused_at = now_utc
        elif clean_to in CLOSED_STATUSES:
            new_paused_at = None
        else:
            # Resuming active/open work from a paused state extends due_at by paused duration
            if new_paused_at is not None:
                paused_delta = max(0, int((now_utc - new_paused_at).total_seconds()))
                new_paused_seconds += paused_delta
                new_due_at = new_due_at + timedelta(seconds=paused_delta)
                new_paused_at = None

        # Client revision round only increments when leaving 'delivered' into 'client_feedback' or 'in_revision'
        if from_status == "delivered" and clean_to in ("client_feedback", "in_revision"):
            if is_gamification_active():
                if not clean_cause:
                    return {
                        "error": "A revision cause is required when returning a delivered item for revision.",
                        "code": "revision_cause_required",
                        "needs_revision_cause": True,
                    }, 422
                cause_err = validate_revision_cause_actor(cur, locked_d, actor_user_id)
                if cause_err:
                    return cause_err
            f_scope = normalize_fault_scope(cur, deliv_id, clean_cause, fault_scope) if clean_cause else {}
            new_rev_count += 1
            cause_prefix = f"[{clean_cause}] " if clean_cause else ""
            rev_note = f"{cause_prefix}{clean_reason or clean_note or f'Revision round {new_rev_count}'}"
            if new_rev_count > int(locked_d.get("included_revisions_snapshot") or 0):
                overage_triggered = True
                overage_flagged = True
                overage_approved = False
                fee = d2(proj_meta.get("extra_revision_fee") or 150)
                cur.execute(
                    """
                    INSERT INTO revisions (
                        deliverable_id, round_number, requested_by_type, requested_by_id, notes,
                        is_overage, overage_fee, cause, cause_set_by, cause_set_at, fault_scope
                    )
                    VALUES (%s, %s, 'client', %s, %s, TRUE, %s, %s, %s, %s, %s)
                    RETURNING id
                    """,
                    (
                        deliv_id, new_rev_count, actor_user_id, rev_note, fee,
                        clean_cause or None, actor_user_id if clean_cause else None,
                        now_utc if clean_cause else None, Jsonb(f_scope),
                    ),
                )
                rev_id = int(cur.fetchone()["id"])
                push_notification(
                    title=f"Revision Overage Flag: {locked_d['title']}",
                    body=f"Round {new_rev_count} exceeds contract limit ({locked_d['included_revisions_snapshot']}). PM approval required.",
                    link="/production",
                    severity="danger",
                    user_id=proj_meta.get("pm_id"),
                    role_code="pm" if not proj_meta.get("pm_id") else None,
                    commit=False,
                )
            else:
                cur.execute(
                    """
                    INSERT INTO revisions (
                        deliverable_id, round_number, requested_by_type, requested_by_id, notes,
                        is_overage, cause, cause_set_by, cause_set_at, fault_scope
                    )
                    VALUES (%s, %s, 'client', %s, %s, FALSE, %s, %s, %s, %s)
                    RETURNING id
                    """,
                    (
                        deliv_id, new_rev_count, actor_user_id, rev_note,
                        clean_cause or None, actor_user_id if clean_cause else None,
                        now_utc if clean_cause else None, Jsonb(f_scope),
                    ),
                )
                rev_id = int(cur.fetchone()["id"])
            if clean_cause:
                on_deliverable_revision(cur, deliv_id, rev_id, clean_cause, f_scope, rev_note, actor_user_id)

        # Keep stage synced while BOARD_STATUS_MODEL=legacy
        new_stage = legacy_stage_for_status(clean_to, from_stage) if not is_board_v3() else from_stage
        history_to_stage = legacy_stage_for_status(clean_to, from_stage)

        cur.execute(
            """
            UPDATE deliverables
            SET status = %s,
                stage = %s,
                revision_count = %s,
                extra_revision_overage_flagged = %s,
                extra_revision_approved = %s,
                sla_status = %s,
                footage_received_at = %s,
                sla_paused_at = %s,
                sla_paused_seconds = %s,
                due_at = %s,
                delivered_at = CASE WHEN %s = 'completed' THEN COALESCE(delivered_at, NOW()) ELSE delivered_at END,
                updated_at = NOW()
            WHERE id = %s
            RETURNING *
            """,
            (
                clean_to,
                new_stage,
                new_rev_count,
                overage_flagged,
                overage_approved,
                new_sla_status,
                new_footage_at,
                new_paused_at,
                new_paused_seconds,
                new_due_at,
                clean_to,
                deliv_id,
            ),
        )
        updated = cur.fetchone()
        cur.execute(
            """
            INSERT INTO deliverable_stages (deliverable_id, from_stage, to_stage, from_status, to_status, changed_by, note)
            VALUES (%s, %s, %s, %s, %s, %s, %s)
            """,
            (deliv_id, from_stage, history_to_stage, from_status, clean_to, actor_user_id, clean_reason or clean_note),
        )

        if validated_link:
            if from_status == "awaiting_assets" and clean_to == "to_do":
                lkind = "raw_footage"
            elif clean_to == "completed":
                lkind = "final_delivery"
            else:
                lkind = "review_v"
            cur.execute(
                "INSERT INTO asset_links (deliverable_id, link_kind, version_label, url, access_note, added_by) VALUES (%s, %s, %s, %s, %s, %s)",
                (deliv_id, lkind, version_label or f"v{new_rev_count + 1}", validated_link, clean_reason or clean_note, actor_user_id),
            )

        # Auto-timer transitions (§3.7)
        auto_timer_action = None
        if clean_to in STOP_TIMER_STATUSES:
            stopped = stop_deliverable_running_timers(cur, deliv_id, actor_user_id, reason=f"transition_to_{clean_to}")
            if stopped:
                auto_timer_action = "stopped"
        elif clean_to in ACTIVE_TIMER_STATUSES and auto_timer_enabled and updated.get("assigned_editor_id"):
            cur.execute("SELECT id, user_id, status FROM employees WHERE id = %s", (updated["assigned_editor_id"],))
            emp_row = cur.fetchone()
            if emp_row and emp_row.get("status") == "active":
                cur.execute(
                    "SELECT 1 FROM leave_requests WHERE employee_id = %s AND leave_date = %s AND status = 'approved' LIMIT 1",
                    (emp_row["id"], today_d),
                )
                on_leave = bool(cur.fetchone())
                if not on_leave:
                    if emp_row.get("user_id") == actor_user_id:
                        auto_start_deliverable_timer(cur, deliv_id, emp_row["id"], actor_user_id)
                        auto_timer_action = "started"
                    elif emp_row.get("user_id"):
                        push_notification(
                            title=f"Start timer: {updated['title']}",
                            body=f"{actor['full_name']} moved this task to {clean_to.replace('_', ' ')}. Tap to start timer.",
                            link=f"/production?highlight={deliv_id}&start_timer=1",
                            severity="info",
                            user_id=emp_row["user_id"],
                            commit=False,
                        )
                        auto_timer_action = "notified"

        pay_item = None
        if clean_to == "delivered":
            on_deliverable_delivered(cur, updated, actor_user_id, now_utc=now_utc)
        elif clean_to == "rejected":
            on_deliverable_rejected(cur, deliv_id, clean_reason, actor_user_id)
        elif clean_to == "completed":
            pay_item = _maybe_generate_editor_pay_item(cur, updated, "final_delivery", actor_user_id)
            on_deliverable_completed(cur, updated, actor_user_id, now_utc=now_utc)

        log_audit(
            "deliverable_status_changed",
            "deliverable",
            deliv_id,
            old_data={"status": from_status, "stage": from_stage, "revision_count": locked_d["revision_count"]},
            new_data={
                "status": clean_to,
                "stage": new_stage,
                "revision_count": new_rev_count,
                "revision_cause": clean_cause or None,
                "reason": clean_reason or None,
                "overage_triggered": overage_triggered,
                "sla_paused_seconds": new_paused_seconds,
                "pay_item_id": pay_item["id"] if pay_item else None,
                "voided_pay_item_ids": voided_pay_item_ids,
                "auto_timer": auto_timer_action,
            },
            actor_id=actor_user_id,
            cur=cur,
        )

    from app.crm_service import is_crm_v3

    if is_crm_v3() and from_status != clean_to:
        try:
            from app.automation_engine import trigger_automations

            trigger_automations(
                "deliverable.status_changed",
                {
                    "entity_type": "deliverable",
                    "entity_id": deliv_id,
                    "deliverable_id": deliv_id,
                    "title": updated["title"],
                    "status": clean_to,
                    "from_status": from_status,
                    "to_status": clean_to,
                    "stage": new_stage,
                    "deliverable": {"id": deliv_id, "title": updated["title"], "priority": int(updated.get("priority") or 3), "stage": new_stage},
                    "client": {"id": updated["client_id"]},
                },
                idempotency_key_base=f"deliv.status:{deliv_id}:{clean_to}:{updated['updated_at'].isoformat()}",
            )
        except Exception:
            import logging

            logging.getLogger("storyzenic.production").warning("deliverable.status_changed automation trigger failed", exc_info=True)

    return {
        "ok": True,
        "deliverable": jsonable(updated),
        "from_status": from_status,
        "to_status": clean_to,
        "overage_triggered": overage_triggered,
        "sla_paused_seconds": new_paused_seconds,
        "auto_timer": auto_timer_action,
        "voided_pay_item_ids": voided_pay_item_ids,
    }, 200


@production_bp.route("/production/api/v3/board", methods=["GET"])
@require_module("production", "view")
def api_v3_board():
    user = g.current_user
    pred_d, params_d = scope_sql(user, "production", "view", alias="d")
    rows = query_all(
        f"""
        SELECT d.*, p.title AS project_title, p.pm_id, c.company_name, c.task_prefix,
               e.full_name AS editor_name
        FROM deliverables d
        JOIN projects p ON p.id = d.project_id
        JOIN clients c ON c.id = d.client_id
        LEFT JOIN employees e ON e.id = d.assigned_editor_id
        WHERE {pred_d}
        ORDER BY d.board_rank NULLS LAST, d.due_at ASC NULLS LAST, d.id DESC
        LIMIT 500
        """,  # nosec B608  # pred_d comes from literal scope_sql allow-list; values bound, see docs/security/SQL_REVIEW.md
        params_d,
    )

    emp_row = query_one("SELECT id FROM employees WHERE user_id = %s", (user["id"],))
    my_emp_id = int(emp_row["id"]) if emp_row else None
    today_d = today_dhaka()
    now_utc = utc_now()

    deliv_ids = [int(r["id"]) for r in rows]
    tracked_map: dict[int, int] = {}
    sub_counts: dict[int, dict[str, int]] = {}
    chk_counts: dict[int, dict[str, int]] = {}
    tags_map: dict[int, list[dict[str, Any]]] = {}
    my_running_deliv_ids: set[int] = set()

    if deliv_ids:
        te_rows = query_all(
            """
            SELECT deliverable_id,
                   COALESCE(SUM(duration_seconds) FILTER (WHERE ended_at IS NOT NULL), 0) AS total_sec
            FROM time_entries
            WHERE deliverable_id = ANY(%s) AND status = 'active'
            GROUP BY deliverable_id
            """,
            (deliv_ids,),
        )
        tracked_map = {int(r["deliverable_id"]): int((r["total_sec"] or 0) // 60) for r in te_rows}

        if my_emp_id is not None:
            run_rows = query_all(
                """
                SELECT deliverable_id, started_at
                FROM time_entries
                WHERE employee_id = %s AND deliverable_id = ANY(%s) AND ended_at IS NULL AND status = 'active'
                """,
                (my_emp_id, deliv_ids),
            )
            for rr in run_rows:
                did = int(rr["deliverable_id"])
                my_running_deliv_ids.add(did)
                elapsed_min = max(0, int((now_utc - rr["started_at"]).total_seconds() // 60))
                tracked_map[did] = tracked_map.get(did, 0) + elapsed_min

        st_rows = query_all(
            """
            SELECT ds.id, ds.deliverable_id, ds.title, ds.status, ds.due_on,
                   ds.subtask_type_key, ds.assignee_employee_id, e.full_name AS assignee_name
            FROM deliverable_subtasks ds
            LEFT JOIN employees e ON e.id = ds.assignee_employee_id
            WHERE ds.deliverable_id = ANY(%s)
            ORDER BY ds.sort_order ASC, ds.id ASC
            """,
            (deliv_ids,),
        )
        sub_list_map: dict[int, list[dict[str, Any]]] = {}
        sub_counts = {}
        for sr in st_rows:
            did_s = int(sr["deliverable_id"])
            bucket = sub_counts.setdefault(did_s, {"total": 0, "done": 0, "overdue": 0})
            bucket["total"] += 1
            if sr["status"] == "done":
                bucket["done"] += 1
            elif sr["status"] not in ("done", "cancelled") and sr.get("due_on") and sr["due_on"] < today_d:
                bucket["overdue"] += 1
            if sr.get("subtask_type_key"):
                sub_list_map.setdefault(did_s, []).append({
                    "id": int(sr["id"]),
                    "title": sr["title"],
                    "subtask_type_key": sr["subtask_type_key"],
                    "assignee_name": sr.get("assignee_name") or "Unassigned",
                    "status": sr["status"],
                })

        chk_rows = query_all(
            """
            SELECT dci.deliverable_id,
                   COUNT(*) AS total,
                   COUNT(*) FILTER (WHERE dci.checked_at IS NOT NULL) AS done
            FROM deliverable_checklist_items dci
            JOIN deliverables d ON d.id = dci.deliverable_id
            WHERE dci.deliverable_id = ANY(%s)
              AND dci.revision_round = COALESCE(d.revision_count, 0)
            GROUP BY dci.deliverable_id
            """,
            (deliv_ids,),
        )
        chk_counts = {int(r["deliverable_id"]): {"total": int(r["total"]), "done": int(r["done"])} for r in chk_rows}

        dt_rows = query_all(
            """
            SELECT dt.deliverable_id, t.id, t.name, t.slug, t.color
            FROM deliverable_tags dt
            JOIN tags t ON t.id = dt.tag_id
            WHERE dt.deliverable_id = ANY(%s)
            ORDER BY LOWER(t.name), t.id
            """,
            (deliv_ids,),
        )
        for tr in dt_rows:
            tags_map.setdefault(int(tr["deliverable_id"]), []).append(
                {"id": int(tr["id"]), "name": tr["name"], "slug": tr["slug"], "color": tr["color"]}
            )

    # Optional query filters
    status_f = {s.strip().lower() for s in (request.args.get("status") or "").split(",") if s.strip()}
    assignee_f = (request.args.get("assignee") or "").strip().lower()
    client_f = (request.args.get("client_id") or request.args.get("client") or "").strip()
    wt_f = (request.args.get("work_type_key") or request.args.get("work_type") or "").strip().lower()
    pri_f = (request.args.get("priority") or "").strip()
    due_f = (request.args.get("due") or "").strip().lower()
    tag_f = (request.args.get("tag_id") or request.args.get("tag") or "").strip().lower()
    overdue_sub_f = (request.args.get("has_overdue_subtasks") or "").strip().lower() in ("1", "true", "yes")
    q_f = (request.args.get("q") or "").strip().lower()

    items: list[dict[str, Any]] = []
    for r in rows:
        did = int(r["id"])
        st = r.get("status") or v3_status_for_stage(r["stage"])
        due_at = r.get("due_at")
        due_d = due_at.astimezone(DHAKA_TZ).date() if isinstance(due_at, datetime) else None
        sc = sub_counts.get(did, {"total": 0, "done": 0, "overdue": 0})
        cc = chk_counts.get(did, {"total": 0, "done": 0})
        it_tags = tags_map.get(did, [])
        overage_blocked = bool(r.get("extra_revision_overage_flagged") and not r.get("extra_revision_approved"))
        if st in CLOSED_STATUSES:
            sla_state = "stopped"
        elif st == "awaiting_assets":
            sla_state = "not_started"
        elif r.get("sla_paused_at") is not None:
            sla_state = "paused"
        else:
            sla_state = r.get("sla_status") or "on_track"

        task_code = _format_task_code(r.get("task_prefix"), r.get("seq"))

        if status_f and st not in status_f:
            continue
        if assignee_f:
            if assignee_f == "me":
                if my_emp_id is None or r.get("assigned_editor_id") != my_emp_id:
                    continue
            elif assignee_f == "unassigned":
                if r.get("assigned_editor_id") is not None:
                    continue
            elif str(r.get("assigned_editor_id") or "") != assignee_f:
                continue
        if client_f and str(r.get("client_id") or "") != client_f:
            continue
        if wt_f and (r.get("work_type_key") or "") != wt_f:
            continue
        if pri_f and str(r.get("priority") or "") != pri_f:
            continue
        if due_f == "overdue" and (not due_d or due_d >= today_d or st in CLOSED_STATUSES):
            continue
        if due_f == "today" and due_d != today_d:
            continue
        if due_f == "week" and (not due_d or due_d < today_d or due_d > today_d + timedelta(days=7)):
            continue
        if tag_f and not any(str(t["id"]) == tag_f or t["slug"].lower() == tag_f or t["name"].lower() == tag_f for t in it_tags):
            continue
        if overdue_sub_f and sc["overdue"] == 0:
            continue
        if q_f and q_f not in f"{task_code} {r['title']} {r.get('company_name', '')} {r.get('editor_name') or ''}".lower():
            continue

        items.append({
            "id": did,
            "kind": "deliverable",
            "task_code": task_code,
            "title": r["title"],
            "status": st,
            "stage": r["stage"],
            "priority": int(r.get("priority") or 3),
            "start_on": r["start_on"].isoformat() if r.get("start_on") else None,
            "due_at": due_at.isoformat() if isinstance(due_at, datetime) else None,
            "due_on": due_d.isoformat() if due_d else None,
            "sla_paused_at": r["sla_paused_at"].isoformat() if isinstance(r.get("sla_paused_at"), datetime) else None,
            "sla_status": r.get("sla_status") or "on_track",
            "sla_state": sla_state,
            "revision_count": int(r.get("revision_count") or 0),
            "included_revisions_snapshot": int(r.get("included_revisions_snapshot") or 0),
            "revision_overage_approved": bool(r.get("extra_revision_approved")),
            "extra_revision_overage_flagged": bool(r.get("extra_revision_overage_flagged")),
            "overage_blocked": overage_blocked,
            "assigned_editor_id": r.get("assigned_editor_id"),
            "editor_name": r.get("editor_name") or "Unassigned",
            "client_id": int(r["client_id"]),
            "company_name": r.get("company_name") or "",
            "project_id": int(r["project_id"]),
            "project_title": r.get("project_title") or "",
            "work_type_key": r.get("work_type_key") or "long_form",
            "estimated_hours": float(r.get("estimated_hours") or 0),
            "tracked_minutes": tracked_map.get(did, 0),
            "subtask_done": sc["done"],
            "subtask_total": sc["total"],
            "overdue_subtasks": sc["overdue"],
            "typed_subtasks": sub_list_map.get(did, []) if deliv_ids else [],
            "checklist_done": cc["done"],
            "checklist_total": cc["total"],
            "tags": it_tags,
            "running_timer_mine": did in my_running_deliv_ids,
            "board_rank": float(r["board_rank"]) if r.get("board_rank") is not None else float(did * 1000),
            "updated_at": r["updated_at"].isoformat() if isinstance(r.get("updated_at"), datetime) else None,
        })

    refs = load_board_reference_data()
    wip_limits = get_setting("production", "wip_limits", {}) or {}
    saved_views = query_all(
        """
        SELECT * FROM saved_views
        WHERE module_key = 'production'
          AND (owner_user_id = %s OR visibility = 'everyone' OR (visibility = 'role' AND shared_role_id = %s))
        ORDER BY is_default_for_owner DESC, id DESC
        """,
        (user["id"], user.get("role_id")),
    )
    return jsonify({
        "ok": True,
        "statuses": refs["work_statuses"],
        "work_types": refs["work_types"],
        "subtask_types": refs["subtask_types"],
        "tags": refs["tags"],
        "items": items,
        "wip_limits": wip_limits,
        "transition_rules": user_transition_rules(user),
        "saved_views": jsonable(saved_views),
    })


@production_bp.route("/production/api/v3/deliverables/<int:deliv_id>/transition", methods=["POST"])
@require_module("production", "edit")
def api_v3_transition_deliverable(deliv_id: int):
    data = get_json_object()
    payload, code = execute_v3_transition(
        deliv_id=deliv_id,
        to_status=clean_text(data.get("to_status") or "", 40, keep_newlines=False),
        actor_user_id=g.current_user["id"],
        note=clean_text(data.get("note") or "", 500),
        reason=clean_text(data.get("reason") or "", 500),
        link_url=clean_text(data.get("link_url") or "", 2048, keep_newlines=False),
        version_label=clean_text(data.get("version_label") or "", 40, keep_newlines=False),
        qc_override_reason=clean_text(data.get("qc_override_reason") or "", 500),
        revision_cause=clean_text(data.get("revision_cause") or "", 40, keep_newlines=False),
        fault_scope=data.get("fault_scope") if isinstance(data.get("fault_scope"), dict) else None,
    )
    return jsonify(payload), code


@production_bp.route("/production/api/v3/quick-add", methods=["POST"])
@require_module("production", "create")
def api_v3_quick_add():
    data = get_json_object()
    title = clean_text(data.get("title"), 200, keep_newlines=False)
    if not title:
        return jsonify({"error": "title is required", "code": "validation_error"}), 400

    project_id_in = bounded_int(data.get("project_id"), 1, 2**31 - 1, default=0) if data.get("project_id") else None
    client_id_in = bounded_int(data.get("client_id"), 1, 2**31 - 1, default=0) if data.get("client_id") else None
    if not client_id_in and not project_id_in:
        return jsonify({"error": "client_id (or project_id) is required", "code": "validation_error"}), 400

    wt_key = (clean_text(data.get("work_type_key") or "long_form", 40, keep_newlines=False) or "long_form").lower()
    wt = query_one("SELECT * FROM work_types WHERE key = %s AND is_active = TRUE", (wt_key,))
    if not wt:
        return jsonify({"error": f"Unknown work_type_key '{wt_key}'", "code": "validation_error"}), 400

    target_status = (clean_text(data.get("status") or "to_do", 40, keep_newlines=False) or "to_do").lower()
    if not query_one("SELECT 1 FROM work_statuses WHERE key = %s AND is_active = TRUE", (target_status,)):
        return jsonify({"error": f"Unknown status '{target_status}'", "code": "validation_error"}), 400

    editor_id = bounded_int(data.get("assigned_editor_id"), 1, 2**31 - 1) if data.get("assigned_editor_id") not in (None, "", 0) else None
    if editor_id is not None and not query_one("SELECT id FROM employees WHERE id = %s AND status = 'active'", (editor_id,)):
        return jsonify({"error": "assigned_editor_id does not match an active employee", "code": "validation_error"}), 400

    priority = bounded_int(data.get("priority", 3), 1, 4)
    now = utc_now()

    with db_cursor(commit=True) as cur:
        if project_id_in:
            cur.execute(
                """
                SELECT p.*, c.company_name, c.task_prefix, cv.included_revisions, cv.sla_turnaround_hours
                FROM projects p
                JOIN clients c ON c.id = p.client_id
                LEFT JOIN contracts ctr ON ctr.id = p.contract_id
                LEFT JOIN contract_versions cv ON cv.contract_id = ctr.id AND cv.version_number = ctr.current_version
                WHERE p.id = %s
                """,
                (project_id_in,),
            )
            proj = cur.fetchone()
            if not proj:
                return jsonify({"error": "Project not found", "code": "not_found"}), 404
            client_id = int(proj["client_id"])
            task_prefix = proj.get("task_prefix")
        else:
            cur.execute("SELECT id, company_name, task_prefix FROM clients WHERE id = %s", (client_id_in,))
            cl = cur.fetchone()
            if not cl:
                return jsonify({"error": "Client not found", "code": "not_found"}), 404
            client_id = int(cl["id"])
            task_prefix = cl.get("task_prefix")
            cur.execute(
                """
                SELECT p.*, cv.included_revisions, cv.sla_turnaround_hours
                FROM projects p
                LEFT JOIN contracts ctr ON ctr.id = p.contract_id
                LEFT JOIN contract_versions cv ON cv.contract_id = ctr.id AND cv.version_number = ctr.current_version
                WHERE p.client_id = %s
                ORDER BY (p.status = 'active') DESC, p.id DESC
                LIMIT 1
                """,
                (client_id,),
            )
            proj = cur.fetchone()
            if not proj:
                cur.execute(
                    """
                    INSERT INTO projects (client_id, title, project_type, status, pm_id)
                    VALUES (%s, %s, 'YouTube Long-Form', 'active', %s)
                    RETURNING *, NULL::INTEGER AS included_revisions, NULL::INTEGER AS sla_turnaround_hours
                    """,
                    (client_id, f"{cl['company_name']} — Production", g.current_user["id"]),
                )
                proj = cur.fetchone()

        sla_hours = int(wt.get("default_sla_hours") or proj.get("sla_turnaround_hours") or 48)
        if data.get("due_at"):
            try:
                due_at = _v_due_at(str(data["due_at"]), {})
            except ValidationError as exc:
                return jsonify({"error": str(exc), "code": "validation_error"}), 400
        else:
            due_at = now + timedelta(hours=sla_hours)
        est_minutes = wt.get("default_estimate_minutes")
        est_hours = (Decimal(int(est_minutes)) / Decimal("60")).quantize(Decimal("0.01")) if est_minutes is not None else Decimal("0.00")
        included_revs = int(proj.get("included_revisions") if proj.get("included_revisions") is not None else 2)
        mapped_stage = legacy_stage_for_status(target_status, "footage_received")

        cur.execute(
            """
            INSERT INTO deliverables
                (project_id, client_id, title, deliverable_type, work_type_key, stage, status,
                 assigned_editor_id, priority, estimated_hours, finished_minutes, sla_hours,
                 footage_received_at, due_at, sla_status, included_revisions_snapshot,
                 checklist_template_id, brief_notes)
            VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, 15.00, %s, %s, %s, 'on_track', %s, %s, %s)
            RETURNING *
            """,
            (
                proj["id"],
                client_id,
                title,
                wt["label"],
                wt_key,
                mapped_stage,
                target_status,
                editor_id,
                priority,
                est_hours,
                sla_hours,
                now,
                due_at,
                included_revs,
                wt.get("checklist_template_id"),
                clean_text(data.get("brief_notes") or "", 2000),
            ),
        )
        deliv = cur.fetchone()
        if wt.get("checklist_template_id"):
            ensure_deliverable_checklist_for_round(cur, deliv["id"], 0, wt["checklist_template_id"])
        cur.execute(
            """
            INSERT INTO deliverable_stages (deliverable_id, from_stage, to_stage, from_status, to_status, changed_by, note)
            VALUES (%s, NULL, %s, NULL, %s, %s, 'Quick-added')
            """,
            (deliv["id"], mapped_stage, target_status, g.current_user["id"]),
        )
        log_audit(
            "deliverable_created",
            "deliverable",
            deliv["id"],
            new_data={"title": title, "status": target_status, "work_type_key": wt_key, "sla_hours": sla_hours},
            cur=cur,
        )

    out = jsonable(deliv)
    out["task_code"] = _format_task_code(task_prefix, deliv.get("seq"))
    return jsonify({"ok": True, "deliverable": out}), 201


@production_bp.route("/production/api/v3/deliverables/<int:deliv_id>/detail", methods=["GET"])
@require_module("production", "view")
def api_v3_deliverable_detail(deliv_id: int):
    deliv = query_one(
        """
        SELECT d.*, p.title AS project_title, c.company_name, c.task_prefix,
               e.full_name AS editor_name, wt.label AS work_type_label,
               ws.label AS status_label, ws.color_dark AS status_color_dark, ws.color_light AS status_color_light
        FROM deliverables d
        JOIN projects p ON p.id = d.project_id
        JOIN clients c ON c.id = d.client_id
        LEFT JOIN employees e ON e.id = d.assigned_editor_id
        LEFT JOIN work_types wt ON wt.key = d.work_type_key
        LEFT JOIN work_statuses ws ON ws.key = d.status
        WHERE d.id = %s
        """,
        (deliv_id,),
    )
    if not deliv:
        return jsonify({"error": "Deliverable not found", "code": "not_found"}), 404
    if not can_access_entity(g.current_user, "deliverable", deliv_id):
        return jsonify({"error": "Forbidden: record is outside your assigned scope", "code": "forbidden_scope"}), 403

    links = query_all(
        """
        SELECT al.*, u.full_name AS added_by_name
        FROM asset_links al
        LEFT JOIN users u ON u.id = al.added_by
        WHERE al.deliverable_id = %s
        ORDER BY al.created_at DESC, al.id DESC
        """,
        (deliv_id,),
    )
    subtasks = query_all(
        """
        SELECT ds.*, st.label AS subtask_type_label, st.points AS type_points, e.full_name AS assignee_name,
               COALESCE((
                   SELECT SUM(te.duration_seconds)
                   FROM time_entries te
                   WHERE te.subtask_id = ds.id AND te.status = 'active' AND te.ended_at IS NOT NULL
               ), 0) AS tracked_seconds
        FROM deliverable_subtasks ds
        LEFT JOIN subtask_types st ON st.key = ds.subtask_type_key
        LEFT JOIN employees e ON e.id = ds.assignee_employee_id
        WHERE ds.deliverable_id = %s
        ORDER BY ds.sort_order ASC, ds.id ASC
        """,
        (deliv_id,),
    )
    with db_cursor(commit=True) as cur:
        checklist_items = ensure_deliverable_checklist_for_round(
            cur, deliv_id, int(deliv.get("revision_count") or 0), deliv.get("checklist_template_id")
        )
    revisions = query_all(
        """
        SELECT r.*, u.full_name AS requested_by_name, pu.full_name AS pm_approver_name,
               cb.full_name AS cause_set_by_name
        FROM revisions r
        LEFT JOIN users u ON u.id = r.requested_by_id
        LEFT JOIN users pu ON pu.id = r.pm_approver_id
        LEFT JOIN users cb ON cb.id = r.cause_set_by
        WHERE r.deliverable_id = %s
        ORDER BY r.round_number DESC, r.id DESC
        """,
        (deliv_id,),
    )
    tags = query_all(
        """
        SELECT t.id, t.name, t.slug, t.color
        FROM deliverable_tags dt
        JOIN tags t ON t.id = dt.tag_id
        WHERE dt.deliverable_id = %s
        ORDER BY LOWER(t.name), t.id
        """,
        (deliv_id,),
    )
    cf_defs = get_custom_fields("deliverable")
    cf_vals = get_custom_values("deliverable", deliv_id)

    tracked_row = query_one(
        """
        SELECT COALESCE(SUM(duration_seconds) FILTER (WHERE ended_at IS NOT NULL), 0) AS total_sec
        FROM time_entries
        WHERE deliverable_id = %s AND status = 'active'
        """,
        (deliv_id,),
    )
    tracked_minutes = int((tracked_row["total_sec"] or 0) // 60) if tracked_row else 0

    # Unified Activity stream
    activity: list[dict[str, Any]] = []
    for ds in query_all(
        """
        SELECT ds.*, u.full_name AS actor_name
        FROM deliverable_stages ds
        LEFT JOIN users u ON u.id = ds.changed_by
        WHERE ds.deliverable_id = %s
        ORDER BY ds.created_at DESC, ds.id DESC
        LIMIT 100
        """,
        (deliv_id,),
    ):
        activity.append({
            "id": f"stage:{ds['id']}",
            "kind": "status",
            "category": "history",
            "actor_name": ds.get("actor_name") or "System",
            "title": f"{ds.get('from_status') or ds.get('from_stage') or 'created'} -> {ds.get('to_status') or ds['to_stage']}",
            "body": ds.get("note") or "",
            "created_at": ds["created_at"].isoformat() if ds.get("created_at") else None,
        })
    for al in query_all(
        """
        SELECT id, actor_email, action, old_data, new_data, created_at
        FROM audit_log
        WHERE entity_type = 'deliverable' AND entity_id = %s
        ORDER BY created_at DESC, id DESC
        LIMIT 100
        """,
        (str(deliv_id),),
    ):
        activity.append({
            "id": f"audit:{al['id']}",
            "kind": "audit",
            "category": "history",
            "actor_name": al.get("actor_email") or "system",
            "title": al["action"].replace("_", " "),
            "body": "",
            "metadata": jsonable({"old": al.get("old_data"), "new": al.get("new_data")}),
            "created_at": al["created_at"].isoformat() if al.get("created_at") else None,
        })
    for cm in query_all(
        """
        SELECT cm.id, cm.body, cm.message_type, cm.created_at, u.full_name AS actor_name
        FROM chatter_messages cm
        LEFT JOIN users u ON u.id = cm.author_id
        WHERE cm.entity_type = 'deliverable' AND cm.entity_id = %s
        ORDER BY cm.created_at DESC, cm.id DESC
        LIMIT 100
        """,
        (deliv_id,),
    ):
        activity.append({
            "id": f"comment:{cm['id']}",
            "kind": "comment",
            "category": "comment",
            "actor_name": cm.get("actor_name") or "User",
            "title": "Comment",
            "body": cm.get("body") or "",
            "created_at": cm["created_at"].isoformat() if cm.get("created_at") else None,
        })
    for rc in query_all(
        """
        SELECT id, timecode_label, category, author_name, body, resolved, created_at
        FROM review_comments
        WHERE deliverable_id = %s
        ORDER BY created_at DESC, id DESC
        LIMIT 100
        """,
        (deliv_id,),
    ):
        activity.append({
            "id": f"review:{rc['id']}",
            "kind": "review_comment",
            "category": "comment",
            "actor_name": rc.get("author_name") or "Reviewer",
            "title": f"Review [{rc.get('timecode_label') or '00:00'} · {rc.get('category') or 'general'}]",
            "body": rc.get("body") or "",
            "metadata": {"resolved": bool(rc.get("resolved"))},
            "created_at": rc["created_at"].isoformat() if rc.get("created_at") else None,
        })
    for te in query_all(
        """
        SELECT te.id, te.duration_seconds, te.source, te.note, te.started_at, te.ended_at, e.full_name AS actor_name
        FROM time_entries te
        JOIN employees e ON e.id = te.employee_id
        WHERE te.deliverable_id = %s AND te.status = 'active'
        ORDER BY te.started_at DESC, te.id DESC
        LIMIT 100
        """,
        (deliv_id,),
    ):
        mins = int((te["duration_seconds"] or 0) // 60) if te.get("duration_seconds") is not None else None
        activity.append({
            "id": f"time:{te['id']}",
            "kind": "time_entry",
            "category": "history",
            "actor_name": te.get("actor_name") or "Editor",
            "title": f"Time ({te['source']}): {mins}m" if mins is not None else f"Timer running ({te['source']})",
            "body": te.get("note") or "",
            "created_at": te["started_at"].isoformat() if te.get("started_at") else None,
        })

    activity.sort(key=lambda x: x.get("created_at") or "", reverse=True)

    ed_fields = editable_fields(DELIVERABLE_SPEC, deliv, deliv_id, g.current_user)
    deliv_out = jsonable(deliv)
    deliv_out["task_code"] = _format_task_code(deliv.get("task_prefix"), deliv.get("seq"))
    deliv_out["tracked_minutes"] = tracked_minutes
    deliv_out["overage_blocked"] = bool(deliv.get("extra_revision_overage_flagged") and not deliv.get("extra_revision_approved"))
    deliv_out["editable_fields"] = ed_fields

    cur_status = deliv.get("status") or v3_status_for_stage(deliv["stage"])
    rules = user_transition_rules(g.current_user)
    return jsonify({
        "ok": True,
        "deliverable": deliv_out,
        "editable_fields": ed_fields,
        "allowed_transitions": rules.get(cur_status, []),
        "links": jsonable(links),
        "subtasks": jsonable(subtasks),
        "checklists": {
            "items": jsonable(checklist_items),
            "checked_count": sum(1 for c in checklist_items if c.get("checked_at") is not None),
            "total_count": len(checklist_items),
        },
        "revisions": jsonable(revisions),
        "custom_fields": {"fields": jsonable(cf_defs), "values": jsonable(cf_vals)},
        "tags": jsonable(tags),
        "activity": activity,
    })


@production_bp.route("/production/api/v3/deliverables/<int:deliv_id>", methods=["PATCH"])
@require_module("production", "edit")
def api_v3_patch_deliverable(deliv_id: int):
    try:
        body, status = patch_entity(DELIVERABLE_SPEC, deliv_id, get_json_object(), g.current_user)
    except EditError as exc:
        return exc.response()
    return jsonify(body), status


@production_bp.route("/production/api/v3/tags", methods=["GET"])
@require_module("production", "view")
def api_v3_list_tags():
    rows = query_all("SELECT id, name, slug, color FROM tags ORDER BY LOWER(name), id")
    return jsonify({"ok": True, "tags": rows})


@production_bp.route("/production/api/v3/deliverables/<int:deliv_id>/tags", methods=["POST"])
@require_module("production", "edit")
def api_v3_add_deliverable_tag(deliv_id: int):
    if not query_one("SELECT id FROM deliverables WHERE id = %s", (deliv_id,)):
        return jsonify({"error": "Deliverable not found", "code": "not_found"}), 404
    if not can_access_entity(g.current_user, "deliverable", deliv_id):
        return jsonify({"error": "Forbidden: record is outside your assigned scope"}), 403
    data = get_json_object()
    tag_id = bounded_int(data["tag_id"], 1, 2**31 - 1) if data.get("tag_id") else None
    name = clean_text(data.get("name") or "", 60, keep_newlines=False)
    color = clean_text(data.get("color") or "#64748B", 7, keep_newlines=False) or "#64748B"
    if not _HEX_RE.fullmatch(color):
        return jsonify({"error": "color must be a 6-digit hex color like #64748B"}), 400
    if not tag_id and not name:
        return jsonify({"error": "Provide tag_id or name"}), 400

    with db_cursor(commit=True) as cur:
        if tag_id:
            cur.execute("SELECT id, name, slug, color FROM tags WHERE id = %s", (tag_id,))
            tag = cur.fetchone()
            if not tag:
                return jsonify({"error": "Tag not found", "code": "not_found"}), 404
        else:
            slug = re.sub(r"[^a-z0-9_-]+", "-", name.lower()).strip("-_")[:60]
            if not _TAG_SLUG_RE.fullmatch(slug):
                return jsonify({"error": "Tag name must produce a valid alphanumeric slug"}), 400
            cur.execute(
                """
                INSERT INTO tags (name, slug, color, created_by)
                VALUES (%s, %s, %s, %s)
                ON CONFLICT (slug) DO UPDATE SET name = EXCLUDED.name
                RETURNING id, name, slug, color
                """,
                (name, slug, color, g.current_user["id"]),
            )
            tag = cur.fetchone()
        cur.execute(
            """
            INSERT INTO deliverable_tags (deliverable_id, tag_id, created_by)
            VALUES (%s, %s, %s)
            ON CONFLICT (deliverable_id, tag_id) DO NOTHING
            """,
            (deliv_id, tag["id"], g.current_user["id"]),
        )
        log_audit("deliverable_tag_added", "deliverable", deliv_id, new_data={"tag_id": tag["id"], "name": tag["name"]}, cur=cur)
        tags = _deliverable_tags(cur, deliv_id)
    return jsonify({"ok": True, "tag": tag, "tags": tags}), 201


@production_bp.route("/production/api/v3/deliverables/<int:deliv_id>/tags", methods=["DELETE"])
@production_bp.route("/production/api/v3/deliverables/<int:deliv_id>/tags/<int:tag_id>", methods=["DELETE"])
@require_module("production", "edit")
def api_v3_remove_deliverable_tag(deliv_id: int, tag_id: int | None = None):
    if not query_one("SELECT id FROM deliverables WHERE id = %s", (deliv_id,)):
        return jsonify({"error": "Deliverable not found", "code": "not_found"}), 404
    if not can_access_entity(g.current_user, "deliverable", deliv_id):
        return jsonify({"error": "Forbidden: record is outside your assigned scope"}), 403
    if tag_id is None:
        raw_tid = request.args.get("tag_id")
        if not raw_tid:
            body = request.get_json(silent=True) or {}
            raw_tid = body.get("tag_id") if isinstance(body, dict) else None
        if not raw_tid:
            return jsonify({"error": "tag_id is required"}), 400
        tag_id = bounded_int(raw_tid, 1, 2**31 - 1)

    with db_cursor(commit=True) as cur:
        cur.execute("DELETE FROM deliverable_tags WHERE deliverable_id = %s AND tag_id = %s RETURNING tag_id", (deliv_id, tag_id))
        removed = cur.fetchone()
        if removed:
            log_audit("deliverable_tag_removed", "deliverable", deliv_id, old_data={"tag_id": tag_id}, cur=cur)
        tags = _deliverable_tags(cur, deliv_id)
    return jsonify({"ok": True, "removed": bool(removed), "tags": tags})
