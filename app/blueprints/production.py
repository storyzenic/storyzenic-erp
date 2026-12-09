"""Production Pipeline blueprint: 7-stage Kanban, Revision Overage Guard, SLA Timers, Links-Only Assets."""
from __future__ import annotations

from datetime import timedelta
from decimal import Decimal, InvalidOperation
from typing import Any

from flask import Blueprint, g, jsonify, render_template, request

from app.audit import log_audit, push_notification
from app.db import db_cursor, query_all, query_one
from app.rbac import editor_scope_employee_id, has_permission, is_superadmin_user, require_module
from app.safe_input import bounded_decimal, bounded_int, clean_text, json_body, register_input_error_handlers, validate_asset_link
from app.settings_engine import get_setting
from app.utils import d2, utc_now
from app.work_service import check_or_override_qc_gate, compute_time_in_status, load_holiday_dates, query_work_items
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
                (project_id, client_id, title, deliverable_type, stage, assigned_editor_id,
                 estimated_hours, finished_minutes, sla_hours, footage_received_at, due_at,
                 sla_status, included_revisions_snapshot, brief_notes)
            VALUES (%s, %s, %s, %s, 'footage_received', %s, %s, %s, %s, %s, %s, 'on_track', %s, %s)
            RETURNING *
            """,
            (
                project_id,
                proj["client_id"],
                title,
                dtype,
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
            "INSERT INTO deliverable_stages (deliverable_id, from_stage, to_stage, changed_by, note) VALUES (%s, NULL, 'footage_received', %s, 'Deliverable created')",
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
            new_rev_count = (locked_d["revision_count"] or 0) + 1
            if new_rev_count > (locked_d["included_revisions_snapshot"] or 0):
                overage_triggered = True
                overage_flagged = True
                overage_approved = False
                fee = d2(proj_meta.get("extra_revision_fee") or 150)
                cur.execute(
                    """
                    INSERT INTO revisions (deliverable_id, round_number, requested_by_type, requested_by_id, notes, is_overage, overage_fee)
                    VALUES (%s, %s, 'client', %s, %s, TRUE, %s)
                    """,
                    (deliv_id, new_rev_count, actor_user_id, note or "Extra revision round", fee),
                )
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
                    INSERT INTO revisions (deliverable_id, round_number, requested_by_type, requested_by_id, notes, is_overage)
                    VALUES (%s, %s, 'client', %s, %s, FALSE)
                    """,
                    (deliv_id, new_rev_count, actor_user_id, note or f"Revision round {new_rev_count}"),
                )

        cur.execute(
            """
            UPDATE deliverables
            SET stage = %s,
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
            "INSERT INTO deliverable_stages (deliverable_id, from_stage, to_stage, changed_by, note) VALUES (%s, %s, %s, %s, %s)",
            (deliv_id, from_stage, to_stage, actor_user_id, note),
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
        if to_stage == "final_delivery":
            pay_item = _maybe_generate_editor_pay_item(cur, updated, "final_delivery", actor_user_id)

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

def _deliverable_delivered(row: dict[str, Any]) -> bool:
    return row.get("stage") == "final_delivery" or row.get("delivered_at") is not None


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
    return changes


DELIVERABLE_SPEC = EntitySpec(
    entity_type="deliverable",
    table="deliverables",
    module="production",
    access_type="deliverable",
    scope_record=lambda row: {"id": row["id"], "project_id": row["project_id"], "assigned_editor_id": row.get("assigned_editor_id")},
    response_key="deliverable",
    finalize=_finalize_deliverable,
    fields={
        "title": FieldSpec(v_text(1, 200)),
        "brief_notes": FieldSpec(v_text(0, 4000, multiline=True)),
        # Free text until Phase 1 turns it into the controlled work type list.
        "deliverable_type": FieldSpec(v_text(1, 60)),
        "estimated_hours": FieldSpec(v_decimal(Decimal("0"), Decimal("100000"))),
        "priority": FieldSpec(v_int(1, 4)),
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
