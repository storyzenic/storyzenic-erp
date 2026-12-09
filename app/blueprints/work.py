"""Work Management Blueprint (Phase 4): 5 Views Query Layer, Saved Views, Tasks, Subtasks, Bulk, Dependencies/Cascade, QC Checklists, Templates, Timer & Time Tracking."""
from __future__ import annotations

import csv
from datetime import date, datetime, timedelta
from decimal import Decimal
import io
from typing import Any

from flask import Blueprint, Response, g, jsonify, render_template, request
from psycopg import errors as pg_errors
from psycopg.types.json import Jsonb

from app.approvals import create_approval_request, forbid_beneficiary_approval
from app.audit import log_audit, push_notification
from app.board_v3 import load_board_reference_data
from app.db import db_cursor, query_all, query_one
from app.permissions import _team_employee_ids, decide, in_scope, scope_sql
from app.rbac import require_module
from app.safe_input import bounded_decimal, bounded_int, clean_text, json_body, register_input_error_handlers
from app.utils import get_json_object, today_dhaka, utc_now
from app.work_service import (
    DHAKA,
    CascadeConfirmationRequired,
    TimerConflictError,
    add_working_days,
    apply_cascade,
    compute_time_in_status,
    create_manual_time_entry,
    ensure_deliverable_checklist_for_round,
    execute_time_entry_replace,
    instantiate_work_template,
    is_working_day,
    load_holiday_dates,
    preview_cascade,
    query_work_items,
    start_timer,
    stop_timer,
    update_board_rank,
)

work_bp = Blueprint("work", __name__)
register_input_error_handlers(work_bp)

VALID_VIEW_TYPES = ("board", "list", "table", "gantt", "calendar")
VALID_TASK_STATUSES = ("todo", "in_progress", "blocked", "done", "cancelled")
VALID_SUBTASK_STATUSES = ("todo", "in_progress", "done", "cancelled")


def _viewer_employee_id(user: dict[str, Any]) -> int | None:
    row = query_one("SELECT id FROM employees WHERE user_id = %s", (user["id"],))
    return int(row["id"]) if row else None


@work_bp.route("/time")
@require_module("time", "view")
def time_sheet_page():
    user = g.current_user
    emp_id = _viewer_employee_id(user)
    pred, params = scope_sql(user, "time", "view", alias="te")
    entries = query_all(
        f"""
        SELECT te.*, e.full_name AS employee_name, d.title AS deliverable_title, it.title AS task_title
        FROM time_entries te
        JOIN employees e ON e.id = te.employee_id
        LEFT JOIN deliverables d ON d.id = te.deliverable_id
        LEFT JOIN internal_tasks it ON it.id = te.internal_task_id
        WHERE {pred}
        ORDER BY te.started_at DESC, te.id DESC
        LIMIT 200
        """,  # nosec B608  # pred from literal scope_sql allow-list
        params,
    )
    running = (
        query_one("SELECT * FROM time_entries WHERE employee_id = %s AND ended_at IS NULL AND status = 'active'", (emp_id,))
        if emp_id
        else None
    )
    delivs = query_all("SELECT id, title FROM deliverables WHERE stage <> 'final_delivery' AND status NOT IN ('completed', 'rejected') ORDER BY id DESC LIMIT 100")
    tasks = query_all("SELECT id, title FROM internal_tasks WHERE status NOT IN ('done', 'cancelled') ORDER BY id DESC LIMIT 100")
    v3_refs = load_board_reference_data()
    return render_template("time.html", entries=entries, running_timer=running, deliverables=delivs, tasks=tasks, employee_id=emp_id, **v3_refs)


@work_bp.route("/work/api/items", methods=["GET"])
@require_module("production", "view")
def api_work_items():
    filters = {
        "stage": request.args.get("stage", ""),
        "assignee": request.args.get("assignee"),
        "client": request.args.get("client"),
        "project": request.args.get("project"),
        "priority": request.args.get("priority"),
        "type": request.args.get("type", ""),
        "due_from": request.args.get("due_from", ""),
        "due_to": request.args.get("due_to", ""),
        "q": request.args.get("q", ""),
        "sort": request.args.get("sort", "rank"),
        "group": request.args.get("group", "stage"),
        "include_tasks": request.args.get("include_tasks", "1") not in ("0", "false", "no"),
    }
    res = query_work_items(g.current_user, filters)
    return jsonify({"ok": True, **res})


@work_bp.route("/work/api/saved-views", methods=["GET"])
@require_module("production", "view")
def api_list_saved_views():
    user = g.current_user
    role_id = user.get("role_id")
    rows = query_all(
        """
        SELECT * FROM saved_views
        WHERE owner_user_id = %s
           OR visibility = 'everyone'
           OR (visibility = 'role' AND shared_role_id = %s)
        ORDER BY is_default_for_owner DESC, id DESC
        """,
        (user["id"], role_id),
    )
    return jsonify({"ok": True, "views": rows})


@work_bp.route("/work/api/saved-views", methods=["POST"])
@require_module("production", "view")
def api_create_saved_view():
    user = g.current_user
    data = json_body()
    name = clean_text(data.get("name"), 80, keep_newlines=False)
    if not name:
        return jsonify({"error": "View name is required"}), 400
    view_type = (data.get("view_type") or "board").strip().lower()
    if view_type not in VALID_VIEW_TYPES:
        return jsonify({"error": f"view_type must be one of {VALID_VIEW_TYPES}"}), 400
    mod_key = (data.get("module_key") or "production").strip()
    if mod_key not in ("production", "calendar", "time"):
        return jsonify({"error": "Unsupported module_key"}), 400
    vis = (data.get("visibility") or "private").strip().lower()
    if vis not in ("private", "role", "everyone"):
        return jsonify({"error": "Invalid visibility"}), 400
    if vis in ("role", "everyone") and not decide(user, "production", "manage_settings").allowed:
        return jsonify({"error": "Sharing views with roles or everyone requires production.manage_settings"}), 403
    shared_role_id = bounded_int(data.get("shared_role_id"), 1, 1_000_000) if vis == "role" else None
    if vis == "role" and not shared_role_id:
        return jsonify({"error": "shared_role_id required for role visibility"}), 400
    cfg = data.get("config_json") or {}
    if not isinstance(cfg, dict):
        return jsonify({"error": "config_json must be an object"}), 400
    is_def = bool(data.get("is_default_for_owner", False))

    with db_cursor(commit=True) as cur:
        if is_def:
            cur.execute("UPDATE saved_views SET is_default_for_owner = FALSE WHERE owner_user_id = %s AND module_key = %s AND view_type = %s", (user["id"], mod_key, view_type))
        cur.execute(
            """
            INSERT INTO saved_views (module_key, view_type, name, owner_user_id, visibility, shared_role_id, config_json, is_default_for_owner)
            VALUES (%s, %s, %s, %s, %s, %s, %s, %s)
            RETURNING *
            """,
            (mod_key, view_type, name, user["id"], vis, shared_role_id, Jsonb(cfg), is_def),
        )
        sv = cur.fetchone()
    return jsonify({"ok": True, "view": sv}), 201


@work_bp.route("/work/api/saved-views/<int:view_id>", methods=["PATCH", "DELETE"])
@require_module("production", "view")
def api_modify_saved_view(view_id: int):
    sv = query_one("SELECT * FROM saved_views WHERE id = %s", (view_id,))
    if not sv:
        return jsonify({"error": "Saved view not found"}), 404
    user = g.current_user
    if sv["owner_user_id"] != user["id"] and not decide(user, "production", "manage_settings").allowed:
        return jsonify({"error": "Only the owner or settings manager can modify this view"}), 403
    if request.method == "DELETE":
        with db_cursor(commit=True) as cur:
            cur.execute("DELETE FROM saved_views WHERE id = %s", (view_id,))
        return jsonify({"ok": True})
    data = json_body()
    name = clean_text(data["name"], 80, keep_newlines=False) if "name" in data else sv["name"]
    cfg = data["config_json"] if isinstance(data.get("config_json"), dict) else sv["config_json"]
    with db_cursor(commit=True) as cur:
        cur.execute(
            "UPDATE saved_views SET name = %s, config_json = %s, updated_at = NOW() WHERE id = %s RETURNING *",
            (name or sv["name"], Jsonb(cfg), view_id),
        )
        updated = cur.fetchone()
    return jsonify({"ok": True, "view": updated})


@work_bp.route("/work/api/tasks", methods=["POST"])
@require_module("production", "create")
def api_create_internal_task():
    data = json_body()
    title = clean_text(data.get("title"), 300, keep_newlines=False)
    if len(title) < 2:
        return jsonify({"error": "Title must be at least 2 characters"}), 400
    proj_id = bounded_int(data.get("project_id"), 1, 10_000_000) if data.get("project_id") else None
    ms_id = bounded_int(data.get("milestone_id"), 1, 10_000_000) if data.get("milestone_id") else None
    assignee = bounded_int(data.get("assignee_employee_id"), 1, 10_000_000) if data.get("assignee_employee_id") else None
    priority = bounded_int(data.get("priority", 3), 1, 4)
    start_on = date.fromisoformat(data["start_on"]) if data.get("start_on") else None
    due_on = date.fromisoformat(data["due_on"]) if data.get("due_on") else None
    est_min = bounded_int(data["estimate_minutes"], 0, 100_000) if data.get("estimate_minutes") is not None else None
    desc = clean_text(data.get("description_md") or "", 20000)
    with db_cursor(commit=True) as cur:
        cur.execute(
            """
            INSERT INTO internal_tasks
                (project_id, milestone_id, title, description_md, status, priority, assignee_employee_id, start_on, due_on, estimate_minutes, is_billable, created_by)
            VALUES (%s, %s, %s, %s, 'todo', %s, %s, %s, %s, %s, %s, %s)
            RETURNING *
            """,
            (proj_id, ms_id, title, desc, priority, assignee, start_on, due_on, est_min, bool(data.get("is_billable", False)), g.current_user["id"]),
        )
        task = cur.fetchone()
        log_audit("internal_task_created", "internal_task", task["id"], new_data={"title": title}, cur=cur)
    return jsonify({"ok": True, "task": task}), 201


@work_bp.route("/work/api/tasks/<int:task_id>", methods=["PATCH"])
@require_module("production", "edit")
def api_update_internal_task(task_id: int):
    task = query_one("SELECT * FROM internal_tasks WHERE id = %s", (task_id,))
    if not task:
        return jsonify({"error": "Task not found"}), 404
    data = json_body()
    status = (data.get("status") or task["status"]).strip().lower()
    if status not in VALID_TASK_STATUSES:
        return jsonify({"error": "Invalid task status"}), 400
    priority = bounded_int(data.get("priority", task["priority"]), 1, 4)
    title = clean_text(data["title"], 300, keep_newlines=False) if "title" in data else task["title"]
    assignee = bounded_int(data["assignee_employee_id"], 1, 10_000_000) if data.get("assignee_employee_id") else (None if "assignee_employee_id" in data else task["assignee_employee_id"])
    start_on = date.fromisoformat(data["start_on"]) if data.get("start_on") else (None if "start_on" in data else task["start_on"])
    due_on = date.fromisoformat(data["due_on"]) if data.get("due_on") else (None if "due_on" in data else task["due_on"])
    completed_at = utc_now() if status == "done" and not task.get("completed_at") else (task["completed_at"] if status == "done" else None)

    with db_cursor(commit=True) as cur:
        cur.execute(
            """
            UPDATE internal_tasks
            SET title = %s, status = %s, priority = %s, assignee_employee_id = %s,
                start_on = %s, due_on = %s, completed_at = %s, updated_at = NOW()
            WHERE id = %s
            RETURNING *
            """,
            (title, status, priority, assignee, start_on, due_on, completed_at, task_id),
        )
        updated = cur.fetchone()
        log_audit("internal_task_updated", "internal_task", task_id, old_data={"status": task["status"]}, new_data={"status": status}, cur=cur)
    return jsonify({"ok": True, "task": updated})


@work_bp.route("/work/api/subtasks", methods=["POST"])
@require_module("production", "edit")
def api_create_subtask():
    data = json_body()
    title = clean_text(data.get("title"), 300, keep_newlines=False)
    if len(title) < 2:
        return jsonify({"error": "Subtask title required"}), 400
    deliv_id = bounded_int(data.get("deliverable_id"), 1, 10_000_000) if data.get("deliverable_id") else None
    task_id = bounded_int(data.get("internal_task_id"), 1, 10_000_000) if data.get("internal_task_id") else None
    if (deliv_id is None) == (task_id is None):
        return jsonify({"error": "Provide exactly one of deliverable_id or internal_task_id"}), 400
    assignee = bounded_int(data.get("assignee_employee_id"), 1, 10_000_000) if data.get("assignee_employee_id") else None
    due_on = date.fromisoformat(data["due_on"]) if data.get("due_on") else None
    sub_type = clean_text(data.get("subtask_type_key") or "", 40, keep_newlines=False).lower() or None
    if sub_type and not query_one("SELECT 1 FROM subtask_types WHERE key = %s AND is_active = TRUE", (sub_type,)):
        return jsonify({"error": f"Unknown subtask_type_key '{sub_type}'"}), 400
    est_min = bounded_int(data["estimate_minutes"], 0, 100_000) if data.get("estimate_minutes") is not None else None
    points_ov = None
    if data.get("points_override") is not None:
        if not decide(g.current_user, "people", "approve").allowed:
            return jsonify({"error": "Setting subtask points_override requires people.approve permission"}), 403
        points_ov = bounded_decimal(data["points_override"], Decimal("0"), Decimal("1000"))

    with db_cursor(commit=True) as cur:
        cur.execute(
            """
            INSERT INTO deliverable_subtasks
                (deliverable_id, internal_task_id, title, assignee_employee_id, due_on,
                 subtask_type_key, estimate_minutes, points_override, created_by)
            VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s)
            RETURNING *
            """,
            (deliv_id, task_id, title, assignee, due_on, sub_type, est_min, points_ov, g.current_user["id"]),
        )
        sub = cur.fetchone()
    return jsonify({"ok": True, "subtask": sub}), 201


@work_bp.route("/work/api/subtasks/<int:sub_id>", methods=["PATCH"])
@require_module("production", "edit")
def api_update_subtask(sub_id: int):
    sub = query_one("SELECT * FROM deliverable_subtasks WHERE id = %s", (sub_id,))
    if not sub:
        return jsonify({"error": "Subtask not found"}), 404
    data = json_body()
    status = (data.get("status") or sub["status"]).strip().lower()
    if status not in VALID_SUBTASK_STATUSES:
        return jsonify({"error": "Invalid subtask status"}), 400
    title = clean_text(data["title"], 300, keep_newlines=False) if "title" in data else sub["title"]
    if len(title) < 2:
        return jsonify({"error": "Subtask title must be at least 2 characters"}), 400
    assignee = bounded_int(data["assignee_employee_id"], 1, 10_000_000) if data.get("assignee_employee_id") else (None if "assignee_employee_id" in data else sub["assignee_employee_id"])
    due_on = date.fromisoformat(data["due_on"]) if data.get("due_on") else (None if "due_on" in data else sub["due_on"])
    if "subtask_type_key" in data:
        sub_type = clean_text(data.get("subtask_type_key") or "", 40, keep_newlines=False).lower() or None
        if sub_type and not query_one("SELECT 1 FROM subtask_types WHERE key = %s AND is_active = TRUE", (sub_type,)):
            return jsonify({"error": f"Unknown subtask_type_key '{sub_type}'"}), 400
    else:
        sub_type = sub.get("subtask_type_key")
    est_min = bounded_int(data["estimate_minutes"], 0, 100_000) if ("estimate_minutes" in data and data["estimate_minutes"] is not None) else (None if "estimate_minutes" in data else sub.get("estimate_minutes"))
    sort_ord = bounded_int(data["sort_order"], 0, 1_000_000) if "sort_order" in data and data["sort_order"] is not None else sub.get("sort_order", 100)
    points_ov = sub.get("points_override")
    if "points_override" in data:
        if not decide(g.current_user, "people", "approve").allowed:
            return jsonify({"error": "Changing subtask points_override requires people.approve permission"}), 403
        points_ov = bounded_decimal(data["points_override"], Decimal("0"), Decimal("1000")) if data["points_override"] is not None else None

    completed_at = utc_now() if status == "done" and not sub.get("completed_at") else (sub["completed_at"] if status == "done" else None)
    with db_cursor(commit=True) as cur:
        cur.execute(
            """
            UPDATE deliverable_subtasks
            SET title = %s, status = %s, assignee_employee_id = %s, due_on = %s,
                subtask_type_key = %s, estimate_minutes = %s, sort_order = %s,
                points_override = %s, completed_at = %s
            WHERE id = %s
            RETURNING *
            """,
            (title, status, assignee, due_on, sub_type, est_min, sort_ord, points_ov, completed_at, sub_id),
        )
        updated = cur.fetchone()
        if status == "done" and updated:
            from app.gamification import on_subtask_done

            on_subtask_done(cur, updated, g.current_user["id"])
    return jsonify({"ok": True, "subtask": updated})


@work_bp.route("/work/api/rank", methods=["PATCH"])
@require_module("production", "edit")
def api_update_rank():
    data = json_body()
    kind = (data.get("kind") or "deliverable").strip()
    item_id = bounded_int(data.get("id"), 1, 10_000_000)
    before_id = bounded_int(data["before_id"], 1, 10_000_000) if data.get("before_id") is not None else None
    after_id = bounded_int(data["after_id"], 1, 10_000_000) if data.get("after_id") is not None else None
    with db_cursor(commit=True) as cur:
        rank = update_board_rank(cur, kind, item_id, before_id, after_id)
    return jsonify({"ok": True, "kind": kind, "id": item_id, "board_rank": str(rank)})


@work_bp.route("/work/api/bulk", methods=["POST"])
@require_module("production", "edit")
def api_bulk_work_action():
    data = json_body()
    action = (data.get("action") or "").strip()
    if action not in ("assign", "set_priority", "set_due", "shift_working_days", "add_tag"):
        return jsonify({"error": "Unsupported bulk action (stage moves must run individually)"}), 400
    raw_ids = data.get("ids") or []
    if not isinstance(raw_ids, list) or not raw_ids or len(raw_ids) > 200:
        return jsonify({"error": "ids must be a list of 1..200 IDs"}), 400
    ids = [bounded_int(x, 1, 10_000_000) for x in raw_ids]
    kind = (data.get("kind") or "deliverable").strip()
    if kind not in ("deliverable", "internal_task"):
        return jsonify({"error": "Invalid kind"}), 400
    value = data.get("value")

    updated_count = 0
    with db_cursor(commit=True) as cur:
        holidays = load_holiday_dates(cur) if action == "shift_working_days" else set()
        for iid in ids:
            if kind == "deliverable":
                cur.execute("SELECT id, stage, due_at, priority, assigned_editor_id FROM deliverables WHERE id = %s FOR UPDATE", (iid,))
                row = cur.fetchone()
                if not row:
                    continue
                if action == "assign":
                    emp_id = bounded_int(value, 1, 10_000_000) if value is not None else None
                    cur.execute("UPDATE deliverables SET assigned_editor_id = %s, updated_at = NOW() WHERE id = %s", (emp_id, iid))
                elif action == "set_priority":
                    pri = bounded_int(value, 1, 4)
                    cur.execute("UPDATE deliverables SET priority = %s, updated_at = NOW() WHERE id = %s", (pri, iid))
                elif action == "set_due":
                    nd = date.fromisoformat(str(value))
                    dt = datetime.combine(nd, row["due_at"].astimezone(DHAKA).time() if isinstance(row.get("due_at"), datetime) else datetime.now(DHAKA).time(), tzinfo=DHAKA)
                    cur.execute("UPDATE deliverables SET due_at = %s, updated_at = NOW() WHERE id = %s", (dt, iid))
                elif action == "shift_working_days":
                    if row["stage"] == "final_delivery":
                        continue
                    shift = bounded_int(value, -365, 365)
                    old_d = row["due_at"].astimezone(DHAKA).date()
                    nd = add_working_days(old_d, shift, holidays)
                    dt = datetime.combine(nd, row["due_at"].astimezone(DHAKA).time(), tzinfo=DHAKA)
                    cur.execute("UPDATE deliverables SET due_at = %s, updated_at = NOW() WHERE id = %s", (dt, iid))
                elif action == "add_tag":
                    tag = clean_text(value, 60, keep_newlines=False)
                    cur.execute("UPDATE deliverables SET notes = trim(both ' ' from concat(notes, ' [', %s, ']')), updated_at = NOW() WHERE id = %s", (tag, iid))
            else:
                cur.execute("SELECT id, due_on FROM internal_tasks WHERE id = %s FOR UPDATE", (iid,))
                row = cur.fetchone()
                if not row:
                    continue
                if action == "assign":
                    emp_id = bounded_int(value, 1, 10_000_000) if value is not None else None
                    cur.execute("UPDATE internal_tasks SET assignee_employee_id = %s, updated_at = NOW() WHERE id = %s", (emp_id, iid))
                elif action == "set_priority":
                    pri = bounded_int(value, 1, 4)
                    cur.execute("UPDATE internal_tasks SET priority = %s, updated_at = NOW() WHERE id = %s", (pri, iid))
                elif action == "set_due":
                    nd = date.fromisoformat(str(value))
                    cur.execute("UPDATE internal_tasks SET due_on = %s, updated_at = NOW() WHERE id = %s", (nd, iid))
                elif action == "shift_working_days":
                    shift = bounded_int(value, -365, 365)
                    old_d = row["due_on"] or date.today()
                    nd = add_working_days(old_d, shift, holidays)
                    cur.execute("UPDATE internal_tasks SET due_on = %s, updated_at = NOW() WHERE id = %s", (nd, iid))
                elif action == "add_tag":
                    tag = clean_text(value, 60, keep_newlines=False)
                    cur.execute("UPDATE internal_tasks SET description_md = concat(description_md, ' #', %s), updated_at = NOW() WHERE id = %s", (tag, iid))
            updated_count += 1
            log_audit(f"work_bulk_{action}", kind, iid, new_data={"value": value}, cur=cur)
    return jsonify({"ok": True, "updated": updated_count})


@work_bp.route("/work/api/dependencies", methods=["GET", "POST"])
@require_module("production", "view")
def api_dependencies():
    if request.method == "GET":
        rows = query_all("SELECT * FROM task_dependencies ORDER BY id DESC LIMIT 500")
        return jsonify({"ok": True, "dependencies": rows})
    if not decide(g.current_user, "production", "edit").allowed:
        return jsonify({"error": "production.edit required"}), 403
    data = json_body()
    bk_kind = (data.get("blocker_kind") or "").strip()
    bk_id = bounded_int(data.get("blocker_id"), 1, 10_000_000)
    bd_kind = (data.get("blocked_kind") or "").strip()
    bd_id = bounded_int(data.get("blocked_id"), 1, 10_000_000)
    lag = bounded_int(data.get("lag_working_days", 0), 0, 60)
    if bk_kind not in ("deliverable", "internal_task", "milestone") or bd_kind not in ("deliverable", "internal_task", "milestone"):
        return jsonify({"error": "Invalid blocker_kind or blocked_kind"}), 400
    try:
        with db_cursor(commit=True) as cur:
            cur.execute(
                """
                INSERT INTO task_dependencies (blocker_kind, blocker_id, blocked_kind, blocked_id, lag_working_days, created_by)
                VALUES (%s, %s, %s, %s, %s, %s)
                RETURNING *
                """,
                (bk_kind, bk_id, bd_kind, bd_id, lag, g.current_user["id"]),
            )
            dep = cur.fetchone()
    except pg_errors.RaiseException as exc:
        msg = str(exc).splitlines()[0]
        return jsonify({"error": msg, "cycle_detected": "cycle" in msg.lower()}), 422
    return jsonify({"ok": True, "dependency": dep}), 201


@work_bp.route("/work/api/dependencies/<int:dep_id>", methods=["DELETE"])
@require_module("production", "edit")
def api_delete_dependency(dep_id: int):
    with db_cursor(commit=True) as cur:
        cur.execute("DELETE FROM task_dependencies WHERE id = %s RETURNING id", (dep_id,))
        row = cur.fetchone()
    if not row:
        return jsonify({"error": "Dependency not found"}), 404
    return jsonify({"ok": True})


@work_bp.route("/work/api/dependencies/preview-cascade", methods=["POST"])
@require_module("production", "edit")
def api_preview_cascade():
    data = json_body()
    kind = (data.get("kind") or "deliverable").strip()
    item_id = bounded_int(data.get("id"), 1, 10_000_000)
    new_due = date.fromisoformat(data["new_due_on"]) if data.get("new_due_on") else None
    delta = bounded_int(data["delta_working_days"], -365, 365) if data.get("delta_working_days") is not None else None
    try:
        with db_cursor() as cur:
            preview = preview_cascade(cur, kind, item_id, delta_working_days=delta, new_due_on=new_due)
    except LookupError as exc:
        return jsonify({"error": str(exc)}), 404
    except ValueError as exc:
        return jsonify({"error": str(exc)}), 400
    return jsonify({"ok": True, **preview})


@work_bp.route("/work/api/dependencies/apply-cascade", methods=["POST"])
@require_module("production", "edit")
def api_apply_cascade():
    data = json_body()
    kind = (data.get("kind") or "deliverable").strip()
    item_id = bounded_int(data.get("id"), 1, 10_000_000)
    new_due = date.fromisoformat(data["new_due_on"]) if data.get("new_due_on") else None
    delta = bounded_int(data["delta_working_days"], -365, 365) if data.get("delta_working_days") is not None else None
    confirm = bool(data.get("confirm", False))
    try:
        with db_cursor(commit=True) as cur:
            preview = preview_cascade(cur, kind, item_id, delta_working_days=delta, new_due_on=new_due)
            applied = apply_cascade(cur, preview, g.current_user["id"], confirm=confirm)
    except LookupError as exc:
        return jsonify({"error": str(exc)}), 404
    except CascadeConfirmationRequired as exc:
        return jsonify({"error": str(exc), "confirmation_required": True, **exc.preview}), 409
    return jsonify({"ok": True, "applied": applied, **preview})


@work_bp.route("/work/api/checklists/<int:deliv_id>", methods=["GET"])
@require_module("production", "view")
def api_get_deliverable_checklist(deliv_id: int):
    drow = query_one("SELECT id, revision_count, checklist_template_id FROM deliverables WHERE id = %s", (deliv_id,))
    if not drow:
        return jsonify({"error": "Deliverable not found"}), 404
    with db_cursor(commit=True) as cur:
        items = ensure_deliverable_checklist_for_round(cur, deliv_id, int(drow.get("revision_count") or 0), drow.get("checklist_template_id"))
    done_cnt = sum(1 for i in items if i.get("checked_at") is not None)
    return jsonify({"ok": True, "items": items, "checked_count": done_cnt, "total_count": len(items)})


@work_bp.route("/work/api/checklists/<int:deliv_id>/items/<int:item_id>/toggle", methods=["POST"])
@require_module("production", "edit")
def api_toggle_checklist_item(deliv_id: int, item_id: int):
    with db_cursor(commit=True) as cur:
        cur.execute("SELECT * FROM deliverable_checklist_items WHERE id = %s AND deliverable_id = %s FOR UPDATE", (item_id, deliv_id))
        item = cur.fetchone()
        if not item:
            return jsonify({"error": "Checklist item not found"}), 404
        if item.get("checked_at"):
            cur.execute("UPDATE deliverable_checklist_items SET checked_by = NULL, checked_at = NULL WHERE id = %s RETURNING *", (item_id,))
        else:
            cur.execute("UPDATE deliverable_checklist_items SET checked_by = %s, checked_at = NOW() WHERE id = %s RETURNING *", (g.current_user["id"], item_id))
        updated = cur.fetchone()
    return jsonify({"ok": True, "item": updated})


@work_bp.route("/work/api/templates", methods=["GET"])
@require_module("production", "view")
def api_list_work_templates():
    rows = query_all("SELECT * FROM work_templates WHERE is_active = TRUE ORDER BY id")
    return jsonify({"ok": True, "templates": rows})


@work_bp.route("/work/api/templates/<int:tpl_id>/instantiate", methods=["POST"])
@require_module("production", "create")
def api_instantiate_work_template(tpl_id: int):
    data = json_body()
    project_id = bounded_int(data.get("project_id"), 1, 10_000_000)
    start_d = date.fromisoformat(data["start_date"]) if data.get("start_date") else date.today()
    try:
        with db_cursor(commit=True) as cur:
            res = instantiate_work_template(cur, tpl_id, project_id, start_d, g.current_user["id"])
    except LookupError as exc:
        return jsonify({"error": str(exc)}), 404
    return jsonify({"ok": True, **res}), 201


@work_bp.route("/work/api/timer/start", methods=["POST"])
@require_module("time", "create")
def api_start_timer():
    emp_id = _viewer_employee_id(g.current_user)
    if not emp_id:
        return jsonify({"error": "Employee record required to track time"}), 422
    data = json_body()
    deliv_id = bounded_int(data["deliverable_id"], 1, 10_000_000) if data.get("deliverable_id") else None
    task_id = bounded_int(data["internal_task_id"], 1, 10_000_000) if data.get("internal_task_id") else None
    sub_id = bounded_int(data["subtask_id"], 1, 10_000_000) if data.get("subtask_id") else None
    if bool(data.get("switch")):
        try:
            stop_timer(emp_id, g.current_user["id"], note="Switched timer")
        except LookupError:
            pass
    try:
        row = start_timer(
            emp_id,
            g.current_user["id"],
            deliverable_id=deliv_id,
            internal_task_id=task_id,
            subtask_id=sub_id,
            is_billable=bool(data.get("is_billable", True)),
            note=clean_text(data.get("note") or "", 500),
        )
    except TimerConflictError as exc:
        return jsonify({"error": str(exc)}), 409
    except ValueError as exc:
        return jsonify({"error": str(exc)}), 400
    return jsonify({"ok": True, "time_entry": row}), 201


@work_bp.route("/work/api/timer/stop", methods=["POST"])
@require_module("time", "create")
def api_stop_timer():
    emp_id = _viewer_employee_id(g.current_user)
    if not emp_id:
        return jsonify({"error": "Employee record required"}), 422
    data = json_body()
    eid = bounded_int(data["time_entry_id"], 1, 10_000_000_000) if data.get("time_entry_id") else None
    note = clean_text(data["note"], 500) if "note" in data else None
    try:
        row = stop_timer(emp_id, g.current_user["id"], entry_id=eid, note=note)
    except LookupError as exc:
        return jsonify({"error": str(exc)}), 404
    return jsonify({"ok": True, "time_entry": row})


@work_bp.route("/work/api/time-entries", methods=["POST"])
@require_module("time", "create")
def api_manual_time_entry():
    emp_id = _viewer_employee_id(g.current_user)
    if not emp_id:
        return jsonify({"error": "Employee record required"}), 422
    data = json_body()
    if not data.get("started_at") or not data.get("ended_at"):
        return jsonify({"error": "started_at and ended_at ISO timestamps are required"}), 400
    try:
        st = datetime.fromisoformat(str(data["started_at"]))
        en = datetime.fromisoformat(str(data["ended_at"]))
        if st.tzinfo is None:
            st = st.replace(tzinfo=DHAKA)
        if en.tzinfo is None:
            en = en.replace(tzinfo=DHAKA)
        row = create_manual_time_entry(
            emp_id,
            g.current_user["id"],
            st,
            en,
            deliverable_id=bounded_int(data["deliverable_id"], 1, 10_000_000) if data.get("deliverable_id") else None,
            internal_task_id=bounded_int(data["internal_task_id"], 1, 10_000_000) if data.get("internal_task_id") else None,
            subtask_id=bounded_int(data["subtask_id"], 1, 10_000_000) if data.get("subtask_id") else None,
            is_billable=bool(data.get("is_billable", True)),
            note=clean_text(data.get("note") or "", 500),
        )
    except ValueError as exc:
        return jsonify({"error": str(exc)}), 400
    return jsonify({"ok": True, "time_entry": row}), 201


@work_bp.route("/work/api/time-entries/<int:entry_id>/void", methods=["POST"])
@require_module("time", "create")
def api_void_time_entry(entry_id: int):
    entry = query_one("SELECT * FROM time_entries WHERE id = %s", (entry_id,))
    if not entry:
        return jsonify({"error": "Time entry not found"}), 404
    if entry["status"] == "voided":
        return jsonify({"error": "Time entry already voided"}), 409
    user = g.current_user
    emp_id = _viewer_employee_id(user)
    is_approver = decide(user, "time", "approve").allowed
    is_own_recent = emp_id == entry["employee_id"] and (utc_now() - entry["created_at"]) <= timedelta(hours=24)
    if not (is_approver or is_own_recent):
        return jsonify({"error": "Void requires time.approve or owner within 24 hours"}), 403
    data = json_body()
    reason = clean_text(data.get("reason") or "", 500, keep_newlines=False)
    if len(reason) < 5:
        return jsonify({"error": "Void reason of at least 5 characters is required"}), 400
    with db_cursor(commit=True) as cur:
        cur.execute("UPDATE time_entries SET status = 'voided', voided_reason = %s WHERE id = %s RETURNING *", (reason, entry_id))
        updated = cur.fetchone()
        if updated.get("deliverable_id") and updated.get("duration_seconds"):
            hrs = (Decimal(int(updated["duration_seconds"])) / Decimal("3600")).quantize(Decimal("0.01"))
            cur.execute("UPDATE deliverables SET logged_hours = GREATEST(0, logged_hours - %s) WHERE id = %s", (hrs, updated["deliverable_id"]))
        log_audit("time_entry_voided", "time_entry", entry_id, new_data={"reason": reason}, cur=cur)
    return jsonify({"ok": True, "time_entry": updated})


@work_bp.route("/work/api/time-in-status", methods=["GET"])
@require_module("production", "view")
def api_time_in_status():
    did = bounded_int(request.args.get("deliverable_id"), 1, 10_000_000) if request.args.get("deliverable_id") else None
    return jsonify({"ok": True, **compute_time_in_status(did)})


# ---------------------------------------------------------------------------
# ERP v3 Phase 1: Time Tracking v3 (My Week, Team, Reports, Void+Replace Edit, Timesheet Submit/Approve)
# ---------------------------------------------------------------------------

def _monday_of(d: date) -> date:
    return d - timedelta(days=d.weekday())


def _parse_week_start(raw: str | None) -> date:
    if not raw or not raw.strip():
        return _monday_of(today_dhaka())
    return date.fromisoformat(raw.strip()[:10])


def _payroll_locked_for_dates(dates: list[date]) -> bool:
    months = sorted({d.strftime("%Y-%m") for d in dates})
    if not months:
        return False
    return bool(
        query_one(
            """
            SELECT 1 AS locked
            FROM payroll_runs
            WHERE month_key = ANY(%s)
              AND status NOT IN ('draft', 'voided', 'superseded')
            LIMIT 1
            """,
            (months,),
        )
    )


def _csv_safe(val: Any) -> str:
    s = "" if val is None else str(val)
    if s and s[0] in ("=", "+", "-", "@", "\t", "\r"):
        return "'" + s
    return s


@work_bp.route("/work/api/v3/time/week", methods=["GET"])
@require_module("time", "view")
def api_v3_time_week():
    user = g.current_user
    try:
        week_start = _parse_week_start(request.args.get("week_start"))
    except ValueError:
        return jsonify({"error": "Invalid week_start format; expected YYYY-MM-DD"}), 400
    week_end = week_start + timedelta(days=6)
    days = [(week_start + timedelta(days=i)).isoformat() for i in range(7)]

    viewer_emp_id = _viewer_employee_id(user)
    req_emp = request.args.get("employee_id")
    if req_emp:
        target_emp_id = bounded_int(req_emp, 1, 10_000_000)
        if target_emp_id != viewer_emp_id:
            dec = decide(user, "time", "approve") if decide(user, "time", "approve").allowed else decide(user, "time", "view")
            if not dec.allowed or dec.scope == "own":
                return jsonify({"error": "Forbidden: cannot view another employee's timesheet"}), 403
            if dec.scope == "team" and target_emp_id not in set(_team_employee_ids(user)):
                return jsonify({"error": "Forbidden: employee is outside your team scope"}), 403
    else:
        target_emp_id = viewer_emp_id

    if not target_emp_id:
        return jsonify({
            "ok": True,
            "week_start": week_start.isoformat(),
            "week_end": week_end.isoformat(),
            "days": days,
            "employee_id": None,
            "timesheet_week": None,
            "payroll_locked": False,
            "running_timer": None,
            "entries": [],
            "rows": [],
            "daily_totals": {d: 0 for d in days},
            "week_total_minutes": 0,
        })

    entries = query_all(
        """
        SELECT te.*, d.title AS deliverable_title, d.seq AS deliverable_seq, c.task_prefix,
               it.title AS task_title, ds.title AS subtask_title
        FROM time_entries te
        LEFT JOIN deliverables d ON d.id = te.deliverable_id
        LEFT JOIN clients c ON c.id = d.client_id
        LEFT JOIN internal_tasks it ON it.id = te.internal_task_id
        LEFT JOIN deliverable_subtasks ds ON ds.id = te.subtask_id
        WHERE te.employee_id = %s
          AND te.status = 'active'
          AND (te.started_at AT TIME ZONE 'Asia/Dhaka')::date BETWEEN %s AND %s
        ORDER BY te.started_at ASC, te.id ASC
        """,
        (target_emp_id, week_start, week_end),
    )
    running = query_one(
        """
        SELECT te.*, d.title AS deliverable_title, d.seq AS deliverable_seq, c.task_prefix,
               it.title AS task_title, ds.title AS subtask_title
        FROM time_entries te
        LEFT JOIN deliverables d ON d.id = te.deliverable_id
        LEFT JOIN clients c ON c.id = d.client_id
        LEFT JOIN internal_tasks it ON it.id = te.internal_task_id
        LEFT JOIN deliverable_subtasks ds ON ds.id = te.subtask_id
        WHERE te.employee_id = %s AND te.ended_at IS NULL AND te.status = 'active'
        """,
        (target_emp_id,),
    )
    ts_week = query_one(
        "SELECT * FROM timesheet_weeks WHERE employee_id = %s AND week_start = %s",
        (target_emp_id, week_start),
    )
    cur_monday = _monday_of(today_dhaka())
    prev_monday = cur_monday - timedelta(days=7)
    payroll_locked = _payroll_locked_for_dates([week_start, week_end])
    ts_status = ts_week["status"] if ts_week else "open"

    daily_totals = {d: 0 for d in days}
    grid: dict[tuple[int | None, int | None, int | None], dict[str, Any]] = {}
    out_entries: list[dict[str, Any]] = []
    now_utc = utc_now()

    for e in entries:
        local_date = e["started_at"].astimezone(DHAKA).date()
        d_iso = local_date.isoformat()
        if e.get("duration_seconds") is not None:
            mins = max(0, int(e["duration_seconds"]) // 60)
        elif e.get("ended_at") is None:
            mins = max(0, int((now_utc - e["started_at"]).total_seconds() // 60))
        else:
            mins = 0
        if d_iso in daily_totals:
            daily_totals[d_iso] += mins

        tcode = f"{e['task_prefix']} #{e['deliverable_seq']}" if e.get("task_prefix") and e.get("deliverable_seq") else None
        key = (e.get("deliverable_id"), e.get("internal_task_id"), e.get("subtask_id"))
        if key not in grid:
            label = e.get("deliverable_title") or e.get("task_title") or "Studio work"
            if e.get("subtask_title"):
                label = f"{label} · {e['subtask_title']}"
            grid[key] = {
                "deliverable_id": e.get("deliverable_id"),
                "internal_task_id": e.get("internal_task_id"),
                "subtask_id": e.get("subtask_id"),
                "task_code": tcode,
                "label": label,
                "daily_minutes": {d: 0 for d in days},
                "total_minutes": 0,
            }
        if d_iso in grid[key]["daily_minutes"]:
            grid[key]["daily_minutes"][d_iso] += mins
        grid[key]["total_minutes"] += mins

        e_week = _monday_of(local_date)
        needs_approval = (e_week < prev_monday) or payroll_locked or (ts_status == "approved")
        out_entries.append({
            **e,
            "task_code": tcode,
            "work_date": d_iso,
            "minutes": mins,
            "needs_approval": needs_approval,
        })

    if running and running.get("task_prefix") and running.get("deliverable_seq"):
        running = {**running, "task_code": f"{running['task_prefix']} #{running['deliverable_seq']}"}

    return jsonify({
        "ok": True,
        "employee_id": target_emp_id,
        "week_start": week_start.isoformat(),
        "week_end": week_end.isoformat(),
        "days": days,
        "timesheet_week": ts_week or {"employee_id": target_emp_id, "week_start": week_start.isoformat(), "status": "open"},
        "payroll_locked": payroll_locked,
        "running_timer": running,
        "entries": out_entries,
        "rows": list(grid.values()),
        "daily_totals": daily_totals,
        "week_total_minutes": sum(daily_totals.values()),
    })


@work_bp.route("/work/api/v3/time/team", methods=["GET"])
@require_module("time", "view")
def api_v3_time_team():
    user = g.current_user
    dec_app = decide(user, "time", "approve")
    dec_view = decide(user, "time", "view")
    if not dec_app.allowed and dec_view.scope not in ("all", "team"):
        return jsonify({"error": "Forbidden: team or approve permission required for Team time view"}), 403

    try:
        week_start = _parse_week_start(request.args.get("week_start"))
    except ValueError:
        return jsonify({"error": "Invalid week_start format; expected YYYY-MM-DD"}), 400
    week_end = week_start + timedelta(days=6)
    days = [week_start + timedelta(days=i) for i in range(7)]
    day_isos = [d.isoformat() for d in days]
    today_d = today_dhaka()
    now_utc = utc_now()

    scope = dec_app.scope if dec_app.allowed and dec_app.scope != "none" else dec_view.scope
    if scope == "all":
        emps = query_all(
            """
            SELECT e.id, e.employee_code, e.full_name, e.user_id
            FROM employees e
            WHERE e.status = 'active'
            ORDER BY e.full_name
            """
        )
    else:
        team_eids = _team_employee_ids(user) or [-1]
        emps = query_all(
            """
            SELECT DISTINCT e.id, e.employee_code, e.full_name, e.user_id
            FROM employees e
            LEFT JOIN deliverables d ON d.assigned_editor_id = e.id
            LEFT JOIN projects p ON p.id = d.project_id
            WHERE e.status = 'active' AND (e.id = ANY(%s) OR p.pm_id = %s)
            ORDER BY e.full_name
            """,
            (team_eids, user["id"]),
        )

    emp_ids = [int(e["id"]) for e in emps]
    holidays = load_holiday_dates()
    running_by_emp: dict[int, dict[str, Any]] = {}
    daily_by_emp: dict[int, dict[str, int]] = {eid: {d: 0 for d in day_isos} for eid in emp_ids}
    today_min_by_emp: dict[int, int] = {eid: 0 for eid in emp_ids}
    ts_by_emp: dict[int, dict[str, Any]] = {}
    leaves_by_emp: dict[int, set[date]] = {eid: set() for eid in emp_ids}

    if emp_ids:
        for rr in query_all(
            """
            SELECT te.*, d.title AS deliverable_title, d.seq AS deliverable_seq, c.task_prefix, it.title AS task_title
            FROM time_entries te
            LEFT JOIN deliverables d ON d.id = te.deliverable_id
            LEFT JOIN clients c ON c.id = d.client_id
            LEFT JOIN internal_tasks it ON it.id = te.internal_task_id
            WHERE te.employee_id = ANY(%s) AND te.ended_at IS NULL AND te.status = 'active'
            """,
            (emp_ids,),
        ):
            tcode = f"{rr['task_prefix']} #{rr['deliverable_seq']}" if rr.get("task_prefix") and rr.get("deliverable_seq") else None
            elapsed = max(0, int((now_utc - rr["started_at"]).total_seconds() // 60))
            running_by_emp[int(rr["employee_id"])] = {
                "id": int(rr["id"]),
                "deliverable_id": rr.get("deliverable_id"),
                "deliverable_title": rr.get("deliverable_title"),
                "task_title": rr.get("task_title"),
                "task_code": tcode,
                "started_at": rr["started_at"].isoformat(),
                "elapsed_minutes": elapsed,
            }

        for row in query_all(
            """
            SELECT employee_id,
                   (started_at AT TIME ZONE 'Asia/Dhaka')::date AS work_date,
                   COALESCE(SUM(duration_seconds) FILTER (WHERE ended_at IS NOT NULL), 0) AS total_sec
            FROM time_entries
            WHERE employee_id = ANY(%s)
              AND status = 'active'
              AND (started_at AT TIME ZONE 'Asia/Dhaka')::date BETWEEN %s AND %s
            GROUP BY employee_id, (started_at AT TIME ZONE 'Asia/Dhaka')::date
            """,
            (emp_ids, week_start, week_end),
        ):
            eid = int(row["employee_id"])
            wd = row["work_date"].isoformat()
            if wd in daily_by_emp[eid]:
                daily_by_emp[eid][wd] += int((row["total_sec"] or 0) // 60)

        for row in query_all(
            """
            SELECT employee_id,
                   COALESCE(SUM(duration_seconds) FILTER (WHERE ended_at IS NOT NULL), 0) AS total_sec
            FROM time_entries
            WHERE employee_id = ANY(%s)
              AND status = 'active'
              AND (started_at AT TIME ZONE 'Asia/Dhaka')::date = %s
            GROUP BY employee_id
            """,
            (emp_ids, today_d),
        ):
            today_min_by_emp[int(row["employee_id"])] = int((row["total_sec"] or 0) // 60)

        for ts in query_all(
            "SELECT * FROM timesheet_weeks WHERE employee_id = ANY(%s) AND week_start = %s",
            (emp_ids, week_start),
        ):
            ts_by_emp[int(ts["employee_id"])] = ts

        for lv in query_all(
            """
            SELECT employee_id, leave_date
            FROM leave_requests
            WHERE employee_id = ANY(%s) AND status = 'approved' AND leave_date BETWEEN %s AND %s
            """,
            (emp_ids, week_start, week_end),
        ):
            leaves_by_emp[int(lv["employee_id"])].add(lv["leave_date"])

    team_rows: list[dict[str, Any]] = []
    tracking_now = 0
    unsubmitted_cnt = 0
    for emp in emps:
        eid = int(emp["id"])
        rt = running_by_emp.get(eid)
        if rt:
            tracking_now += 1
        dmap = daily_by_emp[eid]
        min_week = sum(dmap.values())
        min_today = today_min_by_emp[eid] + (rt["elapsed_minutes"] if rt else 0)
        missing = [
            d.isoformat()
            for d in days
            if d <= today_d and is_working_day(d, holidays) and d not in leaves_by_emp[eid] and dmap[d.isoformat()] == 0
        ]
        ts = ts_by_emp.get(eid)
        ts_status = ts["status"] if ts else "open"
        unsub = ts_status in ("open", "reopened")
        if unsub:
            unsubmitted_cnt += 1
        team_rows.append({
            "employee_id": eid,
            "employee_code": emp.get("employee_code"),
            "full_name": emp["full_name"],
            "running_timer": rt,
            "minutes_today": min_today,
            "hours_today": round(min_today / 60.0, 2),
            "minutes_week": min_week,
            "hours_week": round(min_week / 60.0, 2),
            "daily_minutes": dmap,
            "missing_days": missing,
            "timesheet_week_id": ts["id"] if ts else None,
            "timesheet_status": ts_status,
            "unsubmitted": unsub,
        })

    return jsonify({
        "ok": True,
        "week_start": week_start.isoformat(),
        "week_end": week_end.isoformat(),
        "days": day_isos,
        "team": team_rows,
        "tracking_now_count": tracking_now,
        "unsubmitted_count": unsubmitted_cnt,
    })


@work_bp.route("/work/api/v3/time/reports", methods=["GET"])
@require_module("time", "view")
def api_v3_time_reports():
    user = g.current_user
    today_d = today_dhaka()
    try:
        from_d = date.fromisoformat(request.args["from"].strip()[:10]) if request.args.get("from") else (today_d - timedelta(days=29))
        to_d = date.fromisoformat(request.args["to"].strip()[:10]) if request.args.get("to") else today_d
    except ValueError:
        return jsonify({"error": "Invalid from/to date format; expected YYYY-MM-DD"}), 400
    if to_d < from_d:
        return jsonify({"error": "'to' date must be on or after 'from' date"}), 400
    fmt = (request.args.get("format") or "json").strip().lower()
    if fmt not in ("json", "csv"):
        return jsonify({"error": "format must be json or csv"}), 400

    pred, params = scope_sql(user, "time", "view", alias="te")
    rows = query_all(
        f"""
        SELECT te.id, te.employee_id, te.deliverable_id, te.internal_task_id, te.duration_seconds, te.is_billable,
               e.full_name AS employee_name,
               d.title AS deliverable_title, d.seq AS deliverable_seq, d.work_type_key, d.estimated_hours,
               d.client_id, c.company_name, c.task_prefix,
               wt.label AS work_type_label, wt.default_estimate_minutes
        FROM time_entries te
        JOIN employees e ON e.id = te.employee_id
        LEFT JOIN deliverables d ON d.id = te.deliverable_id
        LEFT JOIN clients c ON c.id = d.client_id
        LEFT JOIN work_types wt ON wt.key = d.work_type_key
        WHERE {pred}
          AND te.status = 'active'
          AND te.ended_at IS NOT NULL
          AND (te.started_at AT TIME ZONE 'Asia/Dhaka')::date BETWEEN %s AND %s
        """,  # nosec B608  # pred from literal scope_sql allow-list; values bound, see docs/security/SQL_REVIEW.md
        (*params, from_d, to_d),
    )

    # Revenue by client in window (from non-voided invoices)
    inv_rows = query_all(
        """
        SELECT client_id, COALESCE(SUM(total_bdt_invoice_date), 0) AS rev_bdt
        FROM invoices
        WHERE status NOT IN ('voided', 'draft')
          AND issue_date BETWEEN %s AND %s
        GROUP BY client_id
        """,
        (from_d, to_d),
    )
    rev_by_client = {int(r["client_id"]): float(r["rev_bdt"] or 0) for r in inv_rows}

    # Office hours by employee in window
    att_rows = query_all(
        """
        SELECT employee_id, COALESCE(SUM(worked_minutes), 0) AS office_min
        FROM attendance_days
        WHERE work_date BETWEEN %s AND %s
        GROUP BY employee_id
        """,
        (from_d, to_d),
    )
    office_by_emp = {int(r["employee_id"]): int(r["office_min"] or 0) for r in att_rows}

    by_client_map: dict[int, dict[str, Any]] = {}
    by_wt_map: dict[str, dict[str, Any]] = {}
    by_person_map: dict[int, dict[str, Any]] = {}
    by_deliv_map: dict[int, dict[str, Any]] = {}

    for r in rows:
        mins = max(0, int(r.get("duration_seconds") or 0) // 60)
        bill_mins = mins if r.get("is_billable") else 0
        non_bill_mins = 0 if r.get("is_billable") else mins

        if r.get("client_id"):
            cid = int(r["client_id"])
            c_entry = by_client_map.setdefault(cid, {
                "client_id": cid,
                "company_name": r.get("company_name") or "",
                "billable_minutes": 0,
                "non_billable_minutes": 0,
                "total_minutes": 0,
                "revenue_bdt": round(rev_by_client.get(cid, 0.0), 2),
            })
            c_entry["billable_minutes"] += bill_mins
            c_entry["non_billable_minutes"] += non_bill_mins
            c_entry["total_minutes"] += mins

        wt_key = r.get("work_type_key") or "internal"
        wt_entry = by_wt_map.setdefault(wt_key, {
            "work_type_key": wt_key,
            "work_type_label": r.get("work_type_label") or "Internal / Other",
            "default_estimate_hours": round(float(r["default_estimate_minutes"] or 0) / 60.0, 2) if r.get("default_estimate_minutes") is not None else None,
            "deliverable_ids": set(),
            "total_minutes": 0,
        })
        if r.get("deliverable_id"):
            wt_entry["deliverable_ids"].add(int(r["deliverable_id"]))
        wt_entry["total_minutes"] += mins

        eid = int(r["employee_id"])
        p_entry = by_person_map.setdefault(eid, {
            "employee_id": eid,
            "full_name": r.get("employee_name") or "",
            "tracked_minutes": 0,
            "billable_minutes": 0,
            "office_minutes": office_by_emp.get(eid, 0),
        })
        p_entry["tracked_minutes"] += mins
        p_entry["billable_minutes"] += bill_mins

        if r.get("deliverable_id"):
            did = int(r["deliverable_id"])
            tcode = f"{r['task_prefix']} #{r['deliverable_seq']}" if r.get("task_prefix") and r.get("deliverable_seq") else f"DELIV #{did}"
            d_entry = by_deliv_map.setdefault(did, {
                "deliverable_id": did,
                "task_code": tcode,
                "title": r.get("deliverable_title") or "",
                "company_name": r.get("company_name") or "",
                "work_type_key": wt_key,
                "estimated_hours": round(float(r.get("estimated_hours") or 0), 2),
                "actual_minutes": 0,
            })
            d_entry["actual_minutes"] += mins

    by_client = []
    for c in sorted(by_client_map.values(), key=lambda x: x["total_minutes"], reverse=True):
        bh = round(c["billable_minutes"] / 60.0, 2)
        c["billable_hours"] = bh
        c["total_hours"] = round(c["total_minutes"] / 60.0, 2)
        c["revenue_per_hour_bdt"] = round(c["revenue_bdt"] / bh, 2) if bh > 0 else 0.0
        by_client.append(c)

    by_work_type = []
    for wt in sorted(by_wt_map.values(), key=lambda x: x["total_minutes"], reverse=True):
        cnt = len(wt["deliverable_ids"])
        tot_h = round(wt["total_minutes"] / 60.0, 2)
        by_work_type.append({
            "work_type_key": wt["work_type_key"],
            "work_type_label": wt["work_type_label"],
            "task_count": cnt,
            "total_minutes": wt["total_minutes"],
            "total_hours": tot_h,
            "avg_actual_hours": round(tot_h / cnt, 2) if cnt > 0 else tot_h,
            "default_estimate_hours": wt["default_estimate_hours"],
        })

    by_person = []
    for p in sorted(by_person_map.values(), key=lambda x: x["tracked_minutes"], reverse=True):
        p["tracked_hours"] = round(p["tracked_minutes"] / 60.0, 2)
        p["billable_hours"] = round(p["billable_minutes"] / 60.0, 2)
        p["office_hours"] = round(p["office_minutes"] / 60.0, 2)
        by_person.append(p)

    estimate_vs_actual = []
    for d in sorted(by_deliv_map.values(), key=lambda x: x["actual_minutes"], reverse=True):
        ah = round(d["actual_minutes"] / 60.0, 2)
        d["actual_hours"] = ah
        d["variance_hours"] = round(ah - d["estimated_hours"], 2)
        estimate_vs_actual.append(d)

    if fmt == "csv":
        buf = io.StringIO()
        writer = csv.writer(buf)
        writer.writerow(["Section", "Name / Code", "Client / Label", "Estimated Hours", "Actual / Tracked Hours", "Billable / Office Hours", "Revenue BDT"])
        for c in by_client:
            writer.writerow([
                "Client",
                _csv_safe(c["company_name"]),
                f"{c['billable_hours']}h billable",
                "",
                c["total_hours"],
                c["billable_hours"],
                c["revenue_bdt"],
            ])
        for wt in by_work_type:
            writer.writerow([
                "Work Type",
                _csv_safe(wt["work_type_label"]),
                f"{wt['task_count']} tasks",
                wt["default_estimate_hours"] if wt["default_estimate_hours"] is not None else "",
                wt["avg_actual_hours"],
                wt["total_hours"],
                "",
            ])
        for p in by_person:
            writer.writerow([
                "Person",
                _csv_safe(p["full_name"]),
                "",
                "",
                p["tracked_hours"],
                p["office_hours"],
                "",
            ])
        for d in estimate_vs_actual:
            writer.writerow([
                "Estimate vs Actual",
                _csv_safe(f"{d['task_code']} {d['title']}"),
                _csv_safe(d["company_name"]),
                d["estimated_hours"],
                d["actual_hours"],
                d["variance_hours"],
                "",
            ])
        fname = f"time-report-{from_d.isoformat()}-to-{to_d.isoformat()}.csv"
        return Response(
            buf.getvalue(),
            mimetype="text/csv; charset=utf-8",
            headers={"Content-Disposition": f"attachment; filename={fname}"},
        )

    return jsonify({
        "ok": True,
        "from": from_d.isoformat(),
        "to": to_d.isoformat(),
        "by_client": by_client,
        "by_work_type": by_work_type,
        "by_person": by_person,
        "estimate_vs_actual": estimate_vs_actual,
    })


@work_bp.route("/work/api/v3/time/entries/<int:entry_id>", methods=["PATCH"])
@require_module("time", "view")
def api_v3_edit_time_entry(entry_id: int):
    user = g.current_user
    data = get_json_object()
    reason = clean_text(data.get("reason") or "", 500, keep_newlines=False)
    if len(reason) < 5:
        return jsonify({"error": "An edit reason of at least 5 characters is required", "code": "reason_required"}), 400

    with db_cursor(commit=True) as cur:
        cur.execute("SELECT * FROM time_entries WHERE id = %s FOR UPDATE", (entry_id,))
        entry = cur.fetchone()
        if not entry:
            return jsonify({"error": "Time entry not found", "code": "not_found"}), 404
        if entry["status"] != "active":
            return jsonify({"error": "Voided time entries cannot be edited", "code": "conflict"}), 409
        if entry["ended_at"] is None:
            return jsonify({"error": "Stop the running timer before editing it", "code": "conflict"}), 409

        my_emp_id = _viewer_employee_id(user)
        is_own = my_emp_id is not None and entry["employee_id"] == my_emp_id
        dec_edit = decide(user, "time", "edit")
        dec_create = decide(user, "time", "create")
        dec_app = decide(user, "time", "approve")
        if is_own:
            if not (dec_edit.allowed or dec_create.allowed or dec_app.allowed):
                return jsonify({"error": "Forbidden: missing time.edit or time.create"}), 403
        else:
            best = dec_app if dec_app.allowed else dec_edit
            if not best.allowed or not in_scope(user, "time", best.scope, entry):
                return jsonify({"error": "Forbidden: cannot edit another employee's time entry"}), 403

        try:
            st = datetime.fromisoformat(str(data["started_at"])) if data.get("started_at") else entry["started_at"]
            en = datetime.fromisoformat(str(data["ended_at"])) if data.get("ended_at") else entry["ended_at"]
            if st.tzinfo is None:
                st = st.replace(tzinfo=DHAKA)
            if en.tzinfo is None:
                en = en.replace(tzinfo=DHAKA)
        except ValueError:
            return jsonify({"error": "started_at and ended_at must be valid ISO timestamps"}), 400

        deliv_id = bounded_int(data["deliverable_id"], 1, 10_000_000) if data.get("deliverable_id") else (None if "deliverable_id" in data else entry.get("deliverable_id"))
        task_id = bounded_int(data["internal_task_id"], 1, 10_000_000) if data.get("internal_task_id") else (None if "internal_task_id" in data else entry.get("internal_task_id"))
        sub_id = bounded_int(data["subtask_id"], 1, 10_000_000) if data.get("subtask_id") else (None if "subtask_id" in data else entry.get("subtask_id"))
        is_billable = bool(data["is_billable"]) if "is_billable" in data else bool(entry.get("is_billable", True))
        note = clean_text(data["note"], 500) if "note" in data else (entry.get("note") or "")

        if en <= st or (en - st) > timedelta(hours=16) or en > utc_now() + timedelta(minutes=2):
            return jsonify({"error": "Invalid time range (must be 1s..16h and not in the future)"}), 400
        if deliv_id is not None and task_id is not None:
            return jsonify({"error": "Specify either deliverable_id or internal_task_id, not both"}), 400
        if sub_id is not None and deliv_id is None:
            return jsonify({"error": "subtask_id requires deliverable_id"}), 400

        entry_date = entry["started_at"].astimezone(DHAKA).date()
        new_date = st.astimezone(DHAKA).date()
        entry_week_start = _monday_of(entry_date)
        cur_week_start = _monday_of(today_dhaka())
        prev_week_start = cur_week_start - timedelta(days=7)

        cur.execute("SELECT status FROM timesheet_weeks WHERE employee_id = %s AND week_start = %s", (entry["employee_id"], entry_week_start))
        ts_row = cur.fetchone()
        ts_approved = bool(ts_row and ts_row["status"] == "approved")
        payroll_locked = _payroll_locked_for_dates([entry_date, new_date])
        needs_approval = (entry_week_start < prev_week_start) or payroll_locked or ts_approved

        if needs_approval:
            aid = create_approval_request(
                entity_type="time_entry_edit",
                entity_id=entry_id,
                action_type="edit",
                payload={
                    "entry_id": entry_id,
                    "employee_id": entry["employee_id"],
                    "started_at": st.isoformat(),
                    "ended_at": en.isoformat(),
                    "deliverable_id": deliv_id,
                    "internal_task_id": task_id,
                    "subtask_id": sub_id,
                    "is_billable": is_billable,
                    "note": note,
                    "reason": reason,
                },
                reason=reason,
                creator_id=user["id"],
                cur=cur,
            )
            return jsonify({
                "ok": True,
                "pending_approval": True,
                "approval_id": aid,
                "entry_id": entry_id,
            }), 202

        try:
            voided, replaced = execute_time_entry_replace(
                cur,
                entry,
                started_at=st,
                ended_at=en,
                deliverable_id=deliv_id,
                internal_task_id=task_id,
                subtask_id=sub_id,
                is_billable=is_billable,
                note=note,
                reason=reason,
                actor_id=user["id"],
            )
        except ValueError as exc:
            return jsonify({"error": str(exc)}), 400

    return jsonify({"ok": True, "voided_entry": voided, "time_entry": replaced}), 200


@work_bp.route("/work/api/v3/timesheets/submit", methods=["POST"])
@require_module("time", "create")
def api_v3_submit_timesheet():
    user = g.current_user
    emp_id = _viewer_employee_id(user)
    if not emp_id:
        return jsonify({"error": "Employee record required"}), 422
    data = get_json_object()
    try:
        week_start = _parse_week_start(data.get("week_start"))
    except ValueError:
        return jsonify({"error": "Invalid week_start format; expected YYYY-MM-DD"}), 400

    with db_cursor(commit=True) as cur:
        cur.execute("SELECT * FROM timesheet_weeks WHERE employee_id = %s AND week_start = %s FOR UPDATE", (emp_id, week_start))
        existing = cur.fetchone()
        if existing and existing["status"] == "approved":
            return jsonify({"error": "Timesheet week is already approved"}), 409
        cur.execute(
            """
            INSERT INTO timesheet_weeks (employee_id, week_start, status, submitted_at, updated_at)
            VALUES (%s, %s, 'submitted', NOW(), NOW())
            ON CONFLICT (employee_id, week_start) DO UPDATE SET
                status = 'submitted',
                submitted_at = NOW(),
                updated_at = NOW()
            RETURNING *
            """,
            (emp_id, week_start),
        )
        row = cur.fetchone()
        log_audit("timesheet_submitted", "timesheet_week", row["id"], new_data={"week_start": week_start.isoformat()}, cur=cur)
        push_notification(
            title=f"Timesheet submitted ({week_start.isoformat()})",
            body=f"{user['full_name']} submitted timesheet for week of {week_start.isoformat()}.",
            link="/time",
            severity="info",
            role_code="pm",
            commit=False,
        )
    return jsonify({"ok": True, "timesheet_week": row}), 200


@work_bp.route("/work/api/v3/timesheets/<int:week_id>/approve", methods=["POST"])
@require_module("time", "approve")
def api_v3_approve_timesheet(week_id: int):
    user = g.current_user
    data = get_json_object()
    action = (data.get("action") or "approve").strip().lower()
    if action not in ("approve", "reopen"):
        return jsonify({"error": "action must be approve or reopen"}), 400

    with db_cursor(commit=True) as cur:
        cur.execute("SELECT * FROM timesheet_weeks WHERE id = %s FOR UPDATE", (week_id,))
        row = cur.fetchone()
        if not row:
            return jsonify({"error": "Timesheet week not found"}), 404
        dec = decide(user, "time", "approve")
        if not dec.allowed or dec.scope == "own":
            return jsonify({"error": "Forbidden: cannot approve timesheets"}), 403
        if dec.scope == "team":
            in_team = row["employee_id"] in set(_team_employee_ids(user))
            if not in_team:
                cur.execute(
                    """
                    SELECT 1 FROM deliverables d
                    JOIN projects p ON p.id = d.project_id
                    WHERE d.assigned_editor_id = %s AND p.pm_id = %s
                    LIMIT 1
                    """,
                    (row["employee_id"], user["id"]),
                )
                in_team = bool(cur.fetchone())
            if not in_team:
                return jsonify({"error": "Forbidden: outside your team scope"}), 403
        try:
            forbid_beneficiary_approval(cur, row["employee_id"], user["id"], "your own timesheet")
        except Exception as exc:
            return jsonify({"error": str(exc)}), 403

        if action == "approve":
            if row["status"] not in ("submitted", "reopened", "open"):
                return jsonify({"error": f"Timesheet is already {row['status']}"}), 409
            cur.execute(
                """
                UPDATE timesheet_weeks
                SET status = 'approved', approved_by = %s, approved_at = NOW(), updated_at = NOW()
                WHERE id = %s
                RETURNING *
                """,
                (user["id"], week_id),
            )
        else:
            cur.execute(
                """
                UPDATE timesheet_weeks
                SET status = 'reopened', updated_at = NOW()
                WHERE id = %s
                RETURNING *
                """,
                (week_id,),
            )
        updated = cur.fetchone()
        log_audit(f"timesheet_{action}d", "timesheet_week", week_id, old_data={"status": row["status"]}, new_data={"status": updated["status"]}, cur=cur)
    return jsonify({"ok": True, "timesheet_week": updated}), 200
