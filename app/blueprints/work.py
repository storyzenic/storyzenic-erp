"""Work Management Blueprint (Phase 4): 5 Views Query Layer, Saved Views, Tasks, Subtasks, Bulk, Dependencies/Cascade, QC Checklists, Templates, Timer & Time Tracking."""
from __future__ import annotations

from datetime import date, datetime, timedelta
from decimal import Decimal
from typing import Any

from flask import Blueprint, g, jsonify, render_template, request
from psycopg import errors as pg_errors
from psycopg.types.json import Jsonb

from app.audit import log_audit
from app.db import db_cursor, query_all, query_one
from app.permissions import decide, scope_sql
from app.rbac import require_module
from app.safe_input import bounded_int, clean_text, json_body, register_input_error_handlers
from app.utils import utc_now
from app.work_service import (
    DHAKA,
    CascadeConfirmationRequired,
    TimerConflictError,
    add_working_days,
    apply_cascade,
    compute_time_in_status,
    create_manual_time_entry,
    ensure_deliverable_checklist_for_round,
    instantiate_work_template,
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
    delivs = query_all("SELECT id, title FROM deliverables WHERE stage <> 'final_delivery' ORDER BY id DESC LIMIT 100")
    tasks = query_all("SELECT id, title FROM internal_tasks WHERE status NOT IN ('done', 'cancelled') ORDER BY id DESC LIMIT 100")
    return render_template("time.html", entries=entries, running_timer=running, deliverables=delivs, tasks=tasks, employee_id=emp_id)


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
    with db_cursor(commit=True) as cur:
        cur.execute(
            """
            INSERT INTO deliverable_subtasks (deliverable_id, internal_task_id, title, assignee_employee_id, due_on, created_by)
            VALUES (%s, %s, %s, %s, %s, %s)
            RETURNING *
            """,
            (deliv_id, task_id, title, assignee, due_on, g.current_user["id"]),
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
    completed_at = utc_now() if status == "done" and not sub.get("completed_at") else (sub["completed_at"] if status == "done" else None)
    with db_cursor(commit=True) as cur:
        cur.execute("UPDATE deliverable_subtasks SET status = %s, completed_at = %s WHERE id = %s RETURNING *", (status, completed_at, sub_id))
        updated = cur.fetchone()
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
    try:
        row = start_timer(emp_id, g.current_user["id"], deliverable_id=deliv_id, internal_task_id=task_id, is_billable=bool(data.get("is_billable", True)), note=clean_text(data.get("note") or "", 500))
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
