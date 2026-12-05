"""Production Pipeline blueprint: 7-stage Kanban, Revision Overage Guard, SLA Timers, Links-Only Assets."""
from __future__ import annotations

from datetime import timedelta
from decimal import Decimal, InvalidOperation
from typing import Any
import uuid

from flask import Blueprint, g, jsonify, render_template, request

from app.audit import log_audit, push_notification
from app.db import db_cursor, query_all, query_one
from app.rbac import has_permission, require_module
from app.settings_engine import get_setting
from app.utils import d2, d4, is_valid_external_link, utc_now

production_bp = Blueprint("production", __name__)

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
    "client_review": {"revisions"},
    "revisions": {"internal_qc", "client_review", "final_delivery"},
    "final_delivery": set(),
}


def can_access_deliverable(user: dict[str, Any] | None, deliv: dict[str, Any] | None) -> bool:
    """Enforce assignment scoping for editors and client scoping for portal users."""
    if not user or not deliv:
        return False
    role = user.get("designation_code")
    if role == "editor":
        emp = query_one("SELECT id FROM employees WHERE user_id = %s", (user["id"],))
        return bool(emp and deliv.get("assigned_editor_id") == emp["id"])
    if role == "client":
        return bool(user.get("client_id") and deliv.get("client_id") == user["client_id"])
    return True


@production_bp.route("/production")
@require_module("production", "view")
def production_board():
    user = g.current_user
    emp = query_one("SELECT id FROM employees WHERE user_id = %s", (user["id"],))
    where_clause = ""
    params: tuple = ()
    if user["designation_code"] == "editor":
        where_clause = "WHERE d.assigned_editor_id = %s"
        params = (emp["id"] if emp else -1,)

    try:
        page = max(1, int(request.args.get("page", 1)))
    except (TypeError, ValueError):
        page = 1
    try:
        per_page = min(200, max(10, int(request.args.get("per_page", 100))))
    except (TypeError, ValueError):
        per_page = 100
    offset = (page - 1) * per_page

    cnt_row = query_one(f"SELECT COUNT(*) AS c FROM deliverables d {where_clause}", params)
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
        """,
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

    projects = query_all("SELECT p.id, p.title, c.company_name FROM projects p JOIN clients c ON c.id = p.client_id WHERE p.status = 'active' ORDER BY p.id DESC")
    editors = query_all("SELECT id, full_name, skill_tags FROM employees WHERE status = 'active' ORDER BY full_name")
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
    packages = query_all("SELECT * FROM packages WHERE is_active = TRUE ORDER BY id")
    clients_list = query_all("SELECT id, company_name FROM clients ORDER BY company_name")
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
    )


@production_bp.route("/production/api/deliverables", methods=["POST"])
@require_module("production", "create")
def api_create_deliverable():
    data = request.get_json(silent=True) or {}
    project_id = data.get("project_id")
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

    title = (data.get("title") or "").strip()
    if not title:
        return jsonify({"error": "title is required"}), 400

    raw_url = (data.get("raw_footage_url") or "").strip()
    if raw_url and not is_valid_external_link(raw_url):
        return jsonify({"error": "raw_footage_url must be an http/https link (no file uploads)"}), 400

    dtype = data.get("deliverable_type", "YouTube Video")
    turnaround_map = get_setting("production", "default_turnaround_hours", {}) or {}
    default_tat = turnaround_map.get(dtype, 48) if isinstance(turnaround_map, dict) else 48
    sla_hours = int(data.get("sla_hours") or proj["sla_turnaround_hours"] or default_tat)
    included_revs = int(data.get("included_revisions") if data.get("included_revisions") is not None else (proj["included_revisions"] or 2))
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
                data.get("deliverable_type", "YouTube Video"),
                data.get("assigned_editor_id") or None,
                d2(data.get("estimated_hours", 12)),
                d2(data.get("finished_minutes", 15)),
                sla_hours,
                now,
                due_at,
                included_revs,
                (data.get("brief_notes") or "").strip(),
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
    role = actor.get("designation_code")
    if role == "client":
        if not can_access_deliverable(actor, deliv):
            return {"error": "Forbidden: deliverable belongs to another client"}, 403
        if from_stage != "client_review" or to_stage not in ("final_delivery", "revisions"):
            return {"error": f"Clients can only decide deliverables during 'client_review' (currently '{from_stage}')."}, 409
        return None
    if has_permission(actor, "production", "approve"):
        return None
    if not can_access_deliverable(actor, deliv):
        return {"error": "Forbidden: deliverable is not assigned to you"}, 403
    allowed_targets = _EDITOR_STAGE_TRANSITIONS.get(from_stage, set())
    if to_stage not in allowed_targets:
        return {"error": f"Stage transition from '{from_stage}' to '{to_stage}' requires PM/Owner approval."}, 409
    if to_stage == "final_delivery" and not (deliv.get("client_approved_at") or deliv.get("extra_revision_approved")):
        return {"error": "Client approval or PM sign-off required before final delivery."}, 409
    return None


def execute_stage_transition(
    deliv_id: int,
    to_stage: str,
    actor_user_id: int,
    note: str = "",
    link_url: str = "",
    version_label: str = "",
) -> tuple[dict, int]:
    """Perform deliverable stage transition with state machine, RBAC, SLA pause/resume & revision overage guard."""
    if to_stage not in STAGE_KEYS:
        return {"error": "Invalid target stage"}, 400

    actor = query_one(
        """
        SELECT u.id, u.designation_id, u.client_id, d.code AS designation_code
        FROM users u
        JOIN designations d ON d.id = u.designation_id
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
        gate_err_locked = _validate_stage_transition_for_actor(actor, locked_d, from_stage, to_stage)
        if gate_err_locked:
            return gate_err_locked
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
            if not is_valid_external_link(link_url):
                raise ValueError("Invalid external link URL")
            kind = "final_delivery" if to_stage == "final_delivery" else "review_v"
            cur.execute(
                "INSERT INTO asset_links (deliverable_id, link_kind, version_label, url, access_note, added_by) VALUES (%s, %s, %s, %s, %s, %s)",
                (deliv_id, kind, version_label or f"v{new_rev_count + 1}", link_url, note, actor_user_id),
            )

        if to_stage == "final_delivery":
            _maybe_generate_editor_pay_item(cur, updated, "final_delivery", actor_user_id)

    log_audit(
        "deliverable_stage_changed",
        "deliverable",
        deliv_id,
        old_data={"stage": from_stage, "revision_count": locked_d["revision_count"]},
        new_data={"stage": to_stage, "revision_count": new_rev_count, "overage_triggered": overage_triggered, "sla_paused_seconds": new_paused_seconds},
    )
    from app.automation_engine import trigger_automations
    trigger_automations(
        "deliverable.stage_changed",
        {"entity_type": "deliverable", "entity_id": deliv_id, "deliverable_id": deliv_id, "title": updated["title"], "from_stage": from_stage, "stage": to_stage, "to_stage": to_stage, "owner_id": proj_meta.get("pm_id")},
        idempotency_key_base=f"deliv.stage:{deliv_id}:{to_stage}:{new_rev_count}",
    )
    return {"ok": True, "deliverable": updated, "overage_triggered": overage_triggered, "sla_paused_seconds": new_paused_seconds}, 200


@production_bp.route("/production/api/deliverables/<int:deliv_id>/transition", methods=["POST"])
@require_module("production", "edit")
def api_transition_deliverable(deliv_id: int):
    data = request.get_json(silent=True) or {}
    payload, code = execute_stage_transition(
        deliv_id=deliv_id,
        to_stage=data.get("to_stage") or "",
        actor_user_id=g.current_user["id"],
        note=(data.get("note") or "").strip(),
        link_url=(data.get("link_url") or "").strip(),
        version_label=(data.get("version_label") or "").strip(),
    )
    return jsonify(payload), code


@production_bp.route("/production/api/deliverables/<int:deliv_id>/approve-overage", methods=["POST"])
@require_module("production", "approve")
def api_approve_overage(deliv_id: int):
    """PM approves or waives an extra revision overage flag so editing can proceed."""
    data = request.get_json(silent=True) or {}
    bill_client = bool(data.get("bill_client", True))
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

    try:
        raw_fee = data.get("overage_fee")
        fee = d2(raw_fee if raw_fee not in (None, "") else (deliv.get("extra_revision_fee") or 150)) if bill_client else Decimal("0.00")
    except (InvalidOperation, ValueError, TypeError):
        return jsonify({"error": "Invalid numeric overage_fee"}), 400
    if fee < Decimal("0.00"):
        return jsonify({"error": "overage_fee must be non-negative"}), 400

    with db_cursor(commit=True) as cur:
        cur.execute(
            """
            UPDATE deliverables
            SET extra_revision_approved = TRUE,
                extra_revision_fee_applied = extra_revision_fee_applied + %s,
                updated_at = (NOW() AT TIME ZONE 'UTC')
            WHERE id = %s
            """,
            (fee, deliv_id),
        )
        cur.execute(
            """
            UPDATE revisions
            SET pm_approved = TRUE, pm_approver_id = %s, overage_fee = %s
            WHERE id = (SELECT id FROM revisions WHERE deliverable_id = %s ORDER BY id DESC LIMIT 1)
            """,
            (g.current_user["id"], fee, deliv_id),
        )
    log_audit("revision_overage_approved", "deliverable", deliv_id, new_data={"bill_client": bill_client, "fee": str(fee)})
    return jsonify({"ok": True, "fee_applied": str(fee)})


@production_bp.route("/production/api/deliverables/<int:deliv_id>/links", methods=["POST"])
@require_module("production", "edit")
def api_add_asset_link(deliv_id: int):
    """Links-only policy: strictly forbid binary video file uploads and store validated external URLs."""
    if request.files:
        return jsonify({"error": "Links-only policy: binary file uploads are forbidden. Paste a Drive/Dropbox/Frame.io URL."}), 400
    deliv = query_one("SELECT id, assigned_editor_id, client_id FROM deliverables WHERE id = %s", (deliv_id,))
    if not deliv:
        return jsonify({"error": "Deliverable not found"}), 404
    if not can_access_deliverable(g.current_user, deliv):
        return jsonify({"error": "Forbidden: deliverable is not assigned to you"}), 403
    data = request.get_json(silent=True) or {}
    url = (data.get("url") or "").strip()
    kind = data.get("link_kind", "review_v")
    if kind not in ("raw_footage", "working_project", "review_v", "final_delivery"):
        return jsonify({"error": "Invalid link_kind"}), 400
    if not is_valid_external_link(url):
        return jsonify({"error": "Valid http/https URL required"}), 400

    with db_cursor(commit=True) as cur:
        cur.execute(
            """
            INSERT INTO asset_links (deliverable_id, link_kind, version_label, url, access_note, added_by)
            VALUES (%s, %s, %s, %s, %s, %s)
            RETURNING *
            """,
            (deliv_id, kind, (data.get("version_label") or "v1").strip(), url, (data.get("access_note") or "").strip(), g.current_user["id"]),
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
    data = request.get_json(silent=True) or {}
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
        "SELECT id, category, rule_title, content FROM client_style_memory WHERE client_id = %s AND is_active = TRUE ORDER BY id DESC LIMIT 12",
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
    data = request.get_json(silent=True) or {}
    body = (data.get("body") or "").strip()
    if not body:
        return jsonify({"error": "Comment body is required"}), 400
    tc_sec, tc_lbl = parse_timecode_sec(data.get("timecode") or data.get("timecode_sec") or "00:00")
    cat = data.get("category", "cut")
    if cat not in ("cut", "color", "sound", "vfx", "caption", "general"):
        cat = "general"
    with db_cursor(commit=True) as cur:
        cur.execute(
            """
            INSERT INTO review_comments (deliverable_id, asset_link_id, timecode_sec, timecode_label, author_type, author_id, author_name, body, category)
            VALUES (%s, %s, %s, %s, 'internal', %s, %s, %s, %s)
            RETURNING *
            """,
            (deliv_id, data.get("asset_link_id") or None, tc_sec, tc_lbl, g.current_user["id"], g.current_user["full_name"], body, cat),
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
    data = request.get_json(silent=True) or {}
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
