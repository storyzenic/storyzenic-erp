"""ERP v3 Phase 6: /api/v1 Mobile & Native App Readiness Blueprint."""
from __future__ import annotations

import hashlib
import uuid
from datetime import date, datetime, timezone
from typing import Any

from flask import Blueprint, current_app, g, jsonify, request
from psycopg.types.json import Jsonb

from app.api_v1_auth import (
    VALID_PLATFORMS,
    api_v1_error,
    bearer_step_up_ok,
    check_optimistic_updated_at,
    encode_cursor,
    issue_api_v1_tokens,
    parse_cursor_params,
    parse_updated_since,
    refresh_api_v1_tokens,
    require_api_v1_login,
    require_api_v1_module,
    revoke_api_v1_tokens,
    run_idempotent_post,
)
from app.approvals import APPROVAL_ENTITY_MODULE, DualControlViolation, decide_approval, list_pending_approvals
from app.audit import log_audit
from app.board_v3 import load_board_reference_data, user_transition_rules, v3_status_for_stage
from app.crypto_vault import encrypt_sensitive_field
from app.db import db_cursor, query_all, query_one
from app.edit_framework import EditError, jsonable, patch_entity
from app.entity_access import can_access_entity
from app.i18n import t
from app.permissions import _team_employee_ids, _team_user_ids, decide
from app.rbac import has_permission, is_pipeline_admin_user, is_superadmin_user
from app.safe_input import ValidationError, bounded_decimal, bounded_int, clean_text
from app.utils import DHAKA_TZ, get_json_object, utc_now

api_v1_bp = Blueprint("api_v1", __name__, url_prefix="/api/v1")

_VALID_SUBTASK_STATUSES = frozenset({"todo", "in_progress", "done", "cancelled"})
_VALID_LEAVE_TYPES = frozenset({"casual", "sick", "annual", "unpaid"})
_VALID_THEMES = frozenset({"dark", "light"})
_VALID_DENSITIES = frozenset({"comfortable", "compact"})


def _get_json_body_v1() -> dict[str, Any]:
    """Read a JSON object body via app.utils.get_json_object, mapping empty body to {} when needed."""
    if not request.get_data(cache=True):
        return {}
    return get_json_object()


def _viewer_employee(user: dict[str, Any]) -> dict[str, Any] | None:
    return query_one(
        "SELECT id, user_id, full_name, preferred_language, status FROM employees WHERE user_id = %s",
        (user["id"],),
    )


def _production_scope_params(user: dict[str, Any]) -> tuple[bool, list[int], bool, int]:
    """Compute static-SQL filter params matching app.permissions.scope_sql(user, 'production', 'view')."""
    dec = decide(user, "production", "view")
    emp = _viewer_employee(user)
    my_emp_id = int(emp["id"]) if emp else -1
    if not dec.allowed:
        return False, [-1], False, -1
    if dec.scope == "all":
        return True, [-1], False, int(user["id"])
    if dec.scope == "team":
        team_eids = _team_employee_ids(user) or [-1]
        return False, [int(x) for x in team_eids], True, int(user["id"])
    return False, [my_emp_id], False, int(user["id"])


def _format_task_code(prefix: str | None, seq: int | None) -> str:
    if prefix and seq:
        return f"{prefix}-{int(seq)}"
    return ""


def _serialize_deliverable_row(r: dict[str, Any], running_ids: set[int] | None = None) -> dict[str, Any]:
    st = r.get("status") or v3_status_for_stage(r["stage"])
    due_at = r.get("due_at")
    due_d = due_at.astimezone(DHAKA_TZ).date() if isinstance(due_at, datetime) else None
    return {
        "id": int(r["id"]),
        "task_code": _format_task_code(r.get("task_prefix"), r.get("seq")),
        "title": r["title"],
        "status": st,
        "stage": r["stage"],
        "priority": int(r.get("priority") or 3),
        "due_at": due_at.isoformat() if isinstance(due_at, datetime) else None,
        "due_on": due_d.isoformat() if due_d else None,
        "sla_status": r.get("sla_status") or "on_track",
        "assigned_editor_id": r.get("assigned_editor_id"),
        "editor_name": r.get("editor_name") or "Unassigned",
        "client_id": int(r["client_id"]),
        "company_name": r.get("company_name") or "",
        "project_id": int(r["project_id"]),
        "project_title": r.get("project_title") or "",
        "work_type_key": r.get("work_type_key") or "long_form",
        "estimated_hours": float(r.get("estimated_hours") or 0),
        "running_timer_mine": int(r["id"]) in (running_ids or set()),
        "updated_at": r["updated_at"].isoformat() if isinstance(r.get("updated_at"), datetime) else None,
    }


def _running_deliverable_ids(emp_id: int | None) -> set[int]:
    if not emp_id:
        return set()
    rows = query_all(
        "SELECT deliverable_id FROM time_entries WHERE employee_id = %s AND deliverable_id IS NOT NULL AND ended_at IS NULL AND status = 'active'",
        (emp_id,),
    )
    return {int(r["deliverable_id"]) for r in rows}


def _normalize_v1_payload_error(payload: dict[str, Any], status: int, default_code: str = "request_failed"):
    if isinstance(payload.get("error"), dict):
        err = payload["error"]
        return api_v1_error(
            status,
            str(err.get("code") or default_code),
            str(err.get("message") or "Request failed."),
            err.get("fields") if isinstance(err.get("fields"), dict) else {},
        )
    msg = str(payload.get("error") or "Request failed.")
    code = str(payload.get("code") or default_code)
    extra = {k: v for k, v in payload.items() if k not in ("error", "code", "ok")}
    return api_v1_error(status, code, msg, {}, **extra)


# ============================================================================================================
# Auth & OpenAPI
# ============================================================================================================


@api_v1_bp.route("/auth/token", methods=["POST"])
def api_v1_auth_token():
    """Issue a short-lived Bearer access token and revocable DB-backed refresh token."""
    data = _get_json_body_v1()
    payload, status = issue_api_v1_tokens(data)
    if status != 200:
        return _normalize_v1_payload_error(payload, status, "auth_failed")
    return jsonify(payload), 200


@api_v1_bp.route("/auth/refresh", methods=["POST"])
def api_v1_auth_refresh():
    """Rotate a refresh token and issue a fresh Bearer access token."""
    data = _get_json_body_v1()
    raw_tok = str(data.get("refresh_token") or "").strip()
    if not raw_tok:
        auth = request.headers.get("Authorization", "")
        if auth.startswith("Bearer "):
            raw_tok = auth[7:].strip()
    payload, status = refresh_api_v1_tokens(raw_tok)
    if status != 200:
        return _normalize_v1_payload_error(payload, status, "invalid_refresh_token")
    return jsonify(payload), 200


@api_v1_bp.route("/auth/revoke", methods=["POST"])
@require_api_v1_login
def api_v1_auth_revoke():
    """Revoke API refresh tokens and bound device access for a device, token, or all devices."""
    data = _get_json_body_v1()
    claims = getattr(g, "api_v1_token_claims", None) or {}
    device_id = clean_text(data.get("device_id") or claims.get("did") or "", 128, keep_newlines=False)
    refresh_token = str(data.get("refresh_token") or "").strip()
    all_devices = bool(data.get("all_devices", False))
    res = revoke_api_v1_tokens(
        g.current_user,
        device_id=device_id if not refresh_token else "",
        refresh_token=refresh_token,
        all_devices=all_devices,
    )
    return jsonify(res), 200


@api_v1_bp.route("/openapi.json", methods=["GET"])
def api_v1_openapi_json():
    """Serve the live OpenAPI 3.1 schema for /api/v1."""
    from app.openapi_gen import generate_openapi_spec

    return jsonify(generate_openapi_spec(current_app)), 200


# ============================================================================================================
# Flow 1 & 2: My Tasks Today & Board / Status Transitions
# ============================================================================================================


@api_v1_bp.route("/tasks/my", methods=["GET"])
@require_api_v1_module("production", "view")
def api_v1_tasks_my():
    """List tasks assigned to the caller (grouped by status) with cursor pagination and updated_since."""
    cursor_id, limit, err = parse_cursor_params()
    if err is not None:
        return err
    updated_since, ts_err = parse_updated_since()
    if ts_err is not None:
        return ts_err

    emp = _viewer_employee(g.current_user)
    if not emp:
        return jsonify({
            "ok": True,
            "items": [],
            "grouped_by_status": {},
            "pagination": {"limit": limit, "next_cursor": None, "has_more": False},
        }), 200

    emp_id = int(emp["id"])
    raw_status = (request.args.get("status") or "").strip()
    statuses = [s.strip().lower() for s in raw_status.split(",") if s.strip()] or None

    rows = query_all(
        """
        SELECT d.*, p.title AS project_title, c.company_name, c.task_prefix,
               e.full_name AS editor_name
        FROM deliverables d
        JOIN projects p ON p.id = d.project_id
        JOIN clients c ON c.id = d.client_id
        LEFT JOIN employees e ON e.id = d.assigned_editor_id
        WHERE d.assigned_editor_id = %s
          AND (%s::text[] IS NULL OR d.status = ANY(%s))
          AND (%s::timestamptz IS NULL OR d.updated_at >= %s)
          AND (%s::bigint IS NULL OR d.id < %s)
        ORDER BY d.id DESC
        LIMIT %s
        """,
        (emp_id, statuses, statuses, updated_since, updated_since, cursor_id, cursor_id, limit + 1),
    )

    has_more = len(rows) > limit
    page_rows = rows[:limit]
    running_ids = _running_deliverable_ids(emp_id)
    items = [_serialize_deliverable_row(r, running_ids) for r in page_rows]
    grouped: dict[str, list[dict[str, Any]]] = {}
    for item in items:
        grouped.setdefault(item["status"], []).append(item)
    next_cursor = encode_cursor(int(page_rows[-1]["id"])) if has_more and page_rows else None

    return jsonify({
        "ok": True,
        "items": items,
        "grouped_by_status": grouped,
        "pagination": {"limit": limit, "next_cursor": next_cursor, "has_more": has_more},
    }), 200


@api_v1_bp.route("/board", methods=["GET"])
@require_api_v1_module("production", "view")
def api_v1_board():
    """Return scoped production board items with cursor pagination and updated_since."""
    cursor_id, limit, err = parse_cursor_params()
    if err is not None:
        return err
    updated_since, ts_err = parse_updated_since()
    if ts_err is not None:
        return ts_err

    user = g.current_user
    emp = _viewer_employee(user)
    my_emp_id = int(emp["id"]) if emp else None
    allow_all, team_eids, allow_pm, pm_uid = _production_scope_params(user)

    raw_status = (request.args.get("status") or "").strip()
    statuses = [s.strip().lower() for s in raw_status.split(",") if s.strip()] or None
    q_filter = (request.args.get("q") or "").strip()
    q_like = f"%{q_filter}%" if q_filter else None

    rows = query_all(
        """
        SELECT d.*, p.title AS project_title, c.company_name, c.task_prefix,
               e.full_name AS editor_name
        FROM deliverables d
        JOIN projects p ON p.id = d.project_id
        JOIN clients c ON c.id = d.client_id
        LEFT JOIN employees e ON e.id = d.assigned_editor_id
        WHERE (%s::boolean OR d.assigned_editor_id = ANY(%s) OR (%s::boolean AND p.pm_id = %s))
          AND (%s::text[] IS NULL OR d.status = ANY(%s))
          AND (%s::timestamptz IS NULL OR d.updated_at >= %s)
          AND (%s::text IS NULL OR d.title ILIKE %s OR c.company_name ILIKE %s)
          AND (%s::bigint IS NULL OR d.id < %s)
        ORDER BY d.id DESC
        LIMIT %s
        """,
        (
            allow_all,
            team_eids,
            allow_pm,
            pm_uid,
            statuses,
            statuses,
            updated_since,
            updated_since,
            q_like,
            q_like,
            q_like,
            cursor_id,
            cursor_id,
            limit + 1,
        ),
    )

    has_more = len(rows) > limit
    page_rows = rows[:limit]
    running_ids = _running_deliverable_ids(my_emp_id)
    items = [_serialize_deliverable_row(r, running_ids) for r in page_rows]
    next_cursor = encode_cursor(int(page_rows[-1]["id"])) if has_more and page_rows else None
    refs = load_board_reference_data()

    return jsonify({
        "ok": True,
        "statuses": refs["work_statuses"],
        "transition_rules": user_transition_rules(user),
        "items": items,
        "pagination": {"limit": limit, "next_cursor": next_cursor, "has_more": has_more},
    }), 200


@api_v1_bp.route("/tasks/<int:task_id>/status", methods=["POST"])
@require_api_v1_module("production", "edit")
def api_v1_task_status(task_id: int):
    """Transition a deliverable status through the v3 status engine with optional concurrency & Idempotency-Key."""
    from app.blueprints.production import execute_v3_transition

    deliv = query_one("SELECT * FROM deliverables WHERE id = %s", (task_id,))
    if not deliv:
        return api_v1_error(404, "not_found", "Task not found.")
    if not can_access_entity(g.current_user, "deliverable", task_id):
        return api_v1_error(403, "forbidden_scope", "Forbidden: record is outside your assigned scope.")

    data = _get_json_body_v1()
    to_status = clean_text(data.get("to_status") or data.get("status") or "", 40, keep_newlines=False).lower()
    if not to_status:
        return api_v1_error(400, "validation_error", "to_status is required.", {"to_status": "required"})

    stale_err = check_optimistic_updated_at(deliv, data.get("updated_at"))
    if stale_err is not None:
        return stale_err

    def _run() -> tuple[dict[str, Any], int]:
        payload, code = execute_v3_transition(
            deliv_id=task_id,
            to_status=to_status,
            actor_user_id=g.current_user["id"],
            note=clean_text(data.get("note") or "", 500),
            reason=clean_text(data.get("reason") or "", 500),
            link_url=clean_text(data.get("link_url") or "", 2048, keep_newlines=False),
            version_label=clean_text(data.get("version_label") or "", 40, keep_newlines=False),
            qc_override_reason=clean_text(data.get("qc_override_reason") or "", 500),
            revision_cause=clean_text(data.get("revision_cause") or "", 40, keep_newlines=False),
            fault_scope=data.get("fault_scope") if isinstance(data.get("fault_scope"), dict) else None,
        )
        if code >= 400:
            err_msg = str(payload.get("error") or "Transition rejected.")
            err_code = str(payload.get("code") or "transition_rejected")
            extra = {k: v for k, v in payload.items() if k not in ("error", "code", "ok")}
            return {"error": {"code": err_code, "message": err_msg, "fields": {}}, "request_id": getattr(g, "request_id", ""), **extra}, code
        return jsonable(payload), code

    return run_idempotent_post(g.current_user["id"], f"POST:/api/v1/tasks/{task_id}/status", data, _run)


# ============================================================================================================
# Flow 3: Task Detail, Patch, Subtasks, Checklists & Comments
# ============================================================================================================


@api_v1_bp.route("/tasks/<int:task_id>", methods=["GET", "PATCH"])
@require_api_v1_module("production", "view")
def api_v1_task_detail(task_id: int):
    """Get full task detail or PATCH editable deliverable fields with optimistic concurrency."""
    from app.blueprints.production import DELIVERABLE_SPEC, ensure_deliverable_checklist_for_round

    if request.method == "PATCH":
        if not decide(g.current_user, "production", "edit").allowed:
            return api_v1_error(403, "forbidden", "Forbidden: missing production.edit permission.")
        try:
            body, status = patch_entity(DELIVERABLE_SPEC, task_id, _get_json_body_v1(), g.current_user)
        except EditError as exc:
            return api_v1_error(exc.status, exc.code, exc.message, {}, **exc.extra)
        return jsonify(body), status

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
        (task_id,),
    )
    if not deliv:
        return api_v1_error(404, "not_found", "Task not found.")
    if not can_access_entity(g.current_user, "deliverable", task_id):
        return api_v1_error(403, "forbidden_scope", "Forbidden: record is outside your assigned scope.")

    subtasks = query_all(
        """
        SELECT ds.*, st.label AS subtask_type_label, e.full_name AS assignee_name
        FROM deliverable_subtasks ds
        LEFT JOIN subtask_types st ON st.key = ds.subtask_type_key
        LEFT JOIN employees e ON e.id = ds.assignee_employee_id
        WHERE ds.deliverable_id = %s
        ORDER BY ds.sort_order ASC, ds.id ASC
        """,
        (task_id,),
    )
    with db_cursor(commit=True) as cur:
        checklist_items = ensure_deliverable_checklist_for_round(
            cur, task_id, int(deliv.get("revision_count") or 0), deliv.get("checklist_template_id")
        )
    comments = query_all(
        """
        SELECT cm.id, cm.body, cm.message_type, cm.created_at, u.full_name AS author_name
        FROM chatter_messages cm
        LEFT JOIN users u ON u.id = cm.author_id
        WHERE cm.entity_type = 'deliverable' AND cm.entity_id = %s
        ORDER BY cm.created_at DESC, cm.id DESC
        LIMIT 50
        """,
        (task_id,),
    )
    links = query_all("SELECT * FROM asset_links WHERE deliverable_id = %s ORDER BY id DESC", (task_id,))
    cur_status = deliv.get("status") or v3_status_for_stage(deliv["stage"])
    rules = user_transition_rules(g.current_user)
    out = jsonable(deliv)
    out["task_code"] = _format_task_code(deliv.get("task_prefix"), deliv.get("seq"))
    return jsonify({
        "ok": True,
        "task": out,
        "allowed_transitions": rules.get(cur_status, []),
        "subtasks": jsonable(subtasks),
        "checklists": jsonable(checklist_items),
        "comments": jsonable(comments),
        "links": jsonable(links),
    }), 200


@api_v1_bp.route("/tasks/<int:task_id>/subtasks/<int:sub_id>", methods=["PATCH"])
@require_api_v1_module("production", "edit")
def api_v1_patch_subtask(task_id: int, sub_id: int):
    """Update a deliverable subtask (status, title, assignee, due_on, estimate_minutes)."""
    if not can_access_entity(g.current_user, "deliverable", task_id):
        return api_v1_error(403, "forbidden_scope", "Forbidden: task is outside your assigned scope.")

    data = _get_json_body_v1()
    with db_cursor(commit=True) as cur:
        cur.execute("SELECT * FROM deliverable_subtasks WHERE id = %s AND deliverable_id = %s FOR UPDATE", (sub_id, task_id))
        sub = cur.fetchone()
        if not sub:
            return api_v1_error(404, "not_found", "Subtask not found.")
        if "expected_status" in data and str(data["expected_status"]).strip().lower() != sub["status"]:
            return api_v1_error(409, "stale", "Subtask status changed concurrently.", {"expected_status": "stale"}, current=jsonable(sub))

        status = str(data.get("status") or sub["status"]).strip().lower()
        if status not in _VALID_SUBTASK_STATUSES:
            return api_v1_error(400, "validation_error", "Invalid subtask status.", {"status": "invalid"})
        title = clean_text(data["title"], 300, keep_newlines=False) if "title" in data else sub["title"]
        if len(title) < 2:
            return api_v1_error(400, "validation_error", "Subtask title must be at least 2 characters.", {"title": "too_short"})

        assignee = sub["assignee_employee_id"]
        if "assignee_employee_id" in data:
            assignee = bounded_int(data["assignee_employee_id"], 1, 10_000_000) if data["assignee_employee_id"] else None
        due_on = sub["due_on"]
        if "due_on" in data:
            try:
                due_on = date.fromisoformat(str(data["due_on"])) if data["due_on"] else None
            except ValueError:
                return api_v1_error(400, "validation_error", "due_on must be YYYY-MM-DD.", {"due_on": "invalid"})

        est_min = sub.get("estimate_minutes")
        if "estimate_minutes" in data:
            est_min = bounded_int(data["estimate_minutes"], 0, 100_000) if data["estimate_minutes"] is not None else None

        points_ov = sub.get("points_override")
        if "points_override" in data:
            if not decide(g.current_user, "people", "approve").allowed:
                return api_v1_error(403, "forbidden", "Changing points_override requires people.approve.")
            points_ov = bounded_decimal(data["points_override"], 0, 1000) if data["points_override"] is not None else None

        completed_at = utc_now() if status == "done" and not sub.get("completed_at") else (sub["completed_at"] if status == "done" else None)
        cur.execute(
            """
            UPDATE deliverable_subtasks
            SET title = %s, status = %s, assignee_employee_id = %s, due_on = %s,
                estimate_minutes = %s, points_override = %s, completed_at = %s
            WHERE id = %s
            RETURNING *
            """,
            (title, status, assignee, due_on, est_min, points_ov, completed_at, sub_id),
        )
        updated = cur.fetchone()
        if status == "done" and updated:
            from app.gamification import on_subtask_done

            on_subtask_done(cur, updated, g.current_user["id"])
        log_audit(
            "subtask_updated",
            "deliverable_subtask",
            sub_id,
            old_data={"status": sub["status"], "title": sub["title"]},
            new_data={"status": status, "title": title},
            cur=cur,
        )
    return jsonify({"ok": True, "subtask": jsonable(updated)}), 200


@api_v1_bp.route("/tasks/<int:task_id>/checklists/<int:item_id>", methods=["PATCH"])
@require_api_v1_module("production", "edit")
def api_v1_patch_checklist_item(task_id: int, item_id: int):
    """Toggle or explicitly check/uncheck a deliverable checklist item."""
    if not can_access_entity(g.current_user, "deliverable", task_id):
        return api_v1_error(403, "forbidden_scope", "Forbidden: task is outside your assigned scope.")

    data = _get_json_body_v1()
    with db_cursor(commit=True) as cur:
        cur.execute(
            "SELECT * FROM deliverable_checklist_items WHERE id = %s AND deliverable_id = %s FOR UPDATE",
            (item_id, task_id),
        )
        item = cur.fetchone()
        if not item:
            return api_v1_error(404, "not_found", "Checklist item not found.")

        currently_checked = item.get("checked_at") is not None
        target_checked = bool(data["checked"]) if "checked" in data else (not currently_checked)
        if target_checked:
            cur.execute(
                "UPDATE deliverable_checklist_items SET checked_by = %s, checked_at = COALESCE(checked_at, NOW()) WHERE id = %s RETURNING *",
                (g.current_user["id"], item_id),
            )
        else:
            cur.execute(
                "UPDATE deliverable_checklist_items SET checked_by = NULL, checked_at = NULL WHERE id = %s RETURNING *",
                (item_id,),
            )
        updated = cur.fetchone()
        log_audit(
            "checklist_item_updated",
            "deliverable_checklist_item",
            item_id,
            old_data={"checked": currently_checked},
            new_data={"checked": target_checked, "deliverable_id": task_id},
            cur=cur,
        )
    return jsonify({"ok": True, "item": jsonable(updated)}), 200


@api_v1_bp.route("/tasks/<int:task_id>/comments", methods=["POST"])
@require_api_v1_module("production", "edit")
def api_v1_post_task_comment(task_id: int):
    """Post a comment on a task (supports Idempotency-Key)."""
    deliv = query_one("SELECT id FROM deliverables WHERE id = %s", (task_id,))
    if not deliv:
        return api_v1_error(404, "not_found", "Task not found.")
    if not can_access_entity(g.current_user, "deliverable", task_id):
        return api_v1_error(403, "forbidden_scope", "Forbidden: task is outside your assigned scope.")

    data = _get_json_body_v1()
    body = clean_text(data.get("body") or "", 4000)
    if not body:
        return api_v1_error(400, "validation_error", "Comment body is required.", {"body": "required"})

    def _run() -> tuple[dict[str, Any], int]:
        with db_cursor(commit=True) as cur:
            cur.execute(
                """
                INSERT INTO chatter_messages (entity_type, entity_id, author_id, message_type, body)
                VALUES ('deliverable', %s, %s, 'note', %s)
                RETURNING *
                """,
                (task_id, g.current_user["id"], body),
            )
            msg = cur.fetchone()
            log_audit(
                "task_comment_posted",
                "deliverable",
                task_id,
                new_data={"message_id": msg["id"]},
                cur=cur,
            )
        return {"ok": True, "comment": jsonable(msg)}, 201

    return run_idempotent_post(g.current_user["id"], f"POST:/api/v1/tasks/{task_id}/comments", data, _run)


# ============================================================================================================
# Flow 4: Time Tracking
# ============================================================================================================


@api_v1_bp.route("/time", methods=["GET"])
@require_api_v1_module("time", "view")
def api_v1_time_summary():
    """Return active running timer and recent time entries with cursor pagination and updated_since."""
    cursor_id, limit, err = parse_cursor_params()
    if err is not None:
        return err
    updated_since, ts_err = parse_updated_since()
    if ts_err is not None:
        return ts_err

    emp = _viewer_employee(g.current_user)
    if not emp:
        return jsonify({
            "ok": True,
            "running_timer": None,
            "today_minutes": 0,
            "items": [],
            "pagination": {"limit": limit, "next_cursor": None, "has_more": False},
        }), 200

    emp_id = int(emp["id"])
    running = query_one(
        """
        SELECT te.*, d.title AS deliverable_title
        FROM time_entries te
        LEFT JOIN deliverables d ON d.id = te.deliverable_id
        WHERE te.employee_id = %s AND te.ended_at IS NULL AND te.status = 'active'
        ORDER BY te.started_at DESC LIMIT 1
        """,
        (emp_id,),
    )
    rows = query_all(
        """
        SELECT te.*, d.title AS deliverable_title, it.title AS task_title
        FROM time_entries te
        LEFT JOIN deliverables d ON d.id = te.deliverable_id
        LEFT JOIN internal_tasks it ON it.id = te.internal_task_id
        WHERE te.employee_id = %s AND te.status = 'active'
          AND (%s::timestamptz IS NULL OR COALESCE(te.ended_at, te.started_at) >= %s)
          AND (%s::bigint IS NULL OR te.id < %s)
        ORDER BY te.id DESC
        LIMIT %s
        """,
        (emp_id, updated_since, updated_since, cursor_id, cursor_id, limit + 1),
    )
    has_more = len(rows) > limit
    page_rows = rows[:limit]
    today_d = datetime.now(DHAKA_TZ).date()
    today_row = query_one(
        """
        SELECT COALESCE(SUM(duration_seconds) FILTER (WHERE ended_at IS NOT NULL), 0) AS sec
        FROM time_entries
        WHERE employee_id = %s AND status = 'active' AND (started_at AT TIME ZONE 'Asia/Dhaka')::date = %s
        """,
        (emp_id, today_d),
    )
    today_minutes = int((today_row["sec"] or 0) // 60) if today_row else 0
    next_cursor = encode_cursor(int(page_rows[-1]["id"])) if has_more and page_rows else None

    return jsonify({
        "ok": True,
        "running_timer": jsonable(running) if running else None,
        "today_minutes": today_minutes,
        "items": jsonable(page_rows),
        "pagination": {"limit": limit, "next_cursor": next_cursor, "has_more": has_more},
    }), 200


@api_v1_bp.route("/time/start", methods=["POST"])
@require_api_v1_module("time", "create")
def api_v1_time_start():
    """Start a timer for a deliverable, internal task, or subtask (supports Idempotency-Key)."""
    from app.work_service import TimerConflictError, start_timer, stop_timer

    emp = _viewer_employee(g.current_user)
    if not emp:
        return api_v1_error(422, "employee_required", "Employee profile required to track time.")

    data = _get_json_body_v1()
    deliv_id = bounded_int(data["deliverable_id"], 1, 10_000_000) if data.get("deliverable_id") else None
    task_id = bounded_int(data["internal_task_id"], 1, 10_000_000) if data.get("internal_task_id") else None
    sub_id = bounded_int(data["subtask_id"], 1, 10_000_000) if data.get("subtask_id") else None

    if deliv_id and not can_access_entity(g.current_user, "deliverable", deliv_id):
        return api_v1_error(403, "forbidden_scope", "Forbidden: deliverable is outside your assigned scope.")

    def _run() -> tuple[dict[str, Any], int]:
        if bool(data.get("switch")):
            try:
                stop_timer(int(emp["id"]), g.current_user["id"], note="Switched timer")
            except LookupError:
                pass
        try:
            row = start_timer(
                int(emp["id"]),
                g.current_user["id"],
                deliverable_id=deliv_id,
                internal_task_id=task_id,
                subtask_id=sub_id,
                is_billable=bool(data.get("is_billable", True)),
                note=clean_text(data.get("note") or "", 500),
            )
        except TimerConflictError as exc:
            return {"error": {"code": "timer_conflict", "message": str(exc), "fields": {}}}, 409
        except ValueError as exc:
            return {"error": {"code": "validation_error", "message": str(exc), "fields": {}}}, 400
        return {"ok": True, "time_entry": jsonable(row)}, 201

    return run_idempotent_post(g.current_user["id"], "POST:/api/v1/time/start", data, _run)


@api_v1_bp.route("/time/stop", methods=["POST"])
@require_api_v1_module("time", "create")
def api_v1_time_stop():
    """Stop the caller's active running timer."""
    from app.work_service import stop_timer

    emp = _viewer_employee(g.current_user)
    if not emp:
        return api_v1_error(422, "employee_required", "Employee profile required.")
    data = _get_json_body_v1()
    eid = bounded_int(data["time_entry_id"], 1, 10_000_000_000) if data.get("time_entry_id") else None
    note = clean_text(data["note"], 500) if "note" in data else None
    try:
        row = stop_timer(int(emp["id"]), g.current_user["id"], entry_id=eid, note=note)
    except LookupError as exc:
        return api_v1_error(404, "no_running_timer", str(exc))
    return jsonify({"ok": True, "time_entry": jsonable(row)}), 200


@api_v1_bp.route("/time/entries", methods=["POST"])
@require_api_v1_module("time", "create")
def api_v1_time_create_entry():
    """Log a manual time entry (supports Idempotency-Key)."""
    from app.work_service import create_manual_time_entry

    emp = _viewer_employee(g.current_user)
    if not emp:
        return api_v1_error(422, "employee_required", "Employee profile required.")
    data = _get_json_body_v1()
    if not data.get("started_at") or not data.get("ended_at"):
        return api_v1_error(
            400,
            "validation_error",
            "started_at and ended_at ISO timestamps are required.",
            {"started_at": "required", "ended_at": "required"},
        )
    deliv_id = bounded_int(data["deliverable_id"], 1, 10_000_000) if data.get("deliverable_id") else None
    task_id = bounded_int(data["internal_task_id"], 1, 10_000_000) if data.get("internal_task_id") else None
    sub_id = bounded_int(data["subtask_id"], 1, 10_000_000) if data.get("subtask_id") else None
    if deliv_id and not can_access_entity(g.current_user, "deliverable", deliv_id):
        return api_v1_error(403, "forbidden_scope", "Forbidden: deliverable is outside your assigned scope.")

    def _run() -> tuple[dict[str, Any], int]:
        try:
            st = datetime.fromisoformat(str(data["started_at"]).replace("Z", "+00:00"))
            en = datetime.fromisoformat(str(data["ended_at"]).replace("Z", "+00:00"))
            if st.tzinfo is None:
                st = st.replace(tzinfo=DHAKA_TZ)
            if en.tzinfo is None:
                en = en.replace(tzinfo=DHAKA_TZ)
            row = create_manual_time_entry(
                int(emp["id"]),
                g.current_user["id"],
                st,
                en,
                deliverable_id=deliv_id,
                internal_task_id=task_id,
                subtask_id=sub_id,
                is_billable=bool(data.get("is_billable", True)),
                note=clean_text(data.get("note") or "", 500),
            )
        except ValueError as exc:
            return {"error": {"code": "validation_error", "message": str(exc), "fields": {}}}, 400
        return {"ok": True, "time_entry": jsonable(row)}, 201

    return run_idempotent_post(g.current_user["id"], "POST:/api/v1/time/entries", data, _run)


# ============================================================================================================
# Flow 5: Approvals
# ============================================================================================================


@api_v1_bp.route("/approvals", methods=["GET"])
@require_api_v1_login
def api_v1_approvals_list():
    """List pending approvals visible to the current user with cursor pagination and updated_since."""
    user = g.current_user
    can_view = (
        is_superadmin_user(user)
        or has_permission(user, "admin", "view")
        or any(has_permission(user, mod, "approve") for mod in set(APPROVAL_ENTITY_MODULE.values()))
    )
    if not can_view:
        return api_v1_error(403, "forbidden", "Forbidden: missing approval visibility.")

    cursor_id, limit, err = parse_cursor_params()
    if err is not None:
        return err
    updated_since, ts_err = parse_updated_since()
    if ts_err is not None:
        return ts_err

    rows = list_pending_approvals(user, limit=500, offset=0)
    filtered: list[dict[str, Any]] = []
    for row in rows:
        rid = int(row["id"])
        if cursor_id is not None and rid >= cursor_id:
            continue
        if updated_since is not None:
            ts = row.get("created_at")
            if isinstance(ts, datetime):
                ts_utc = ts.astimezone(timezone.utc) if ts.tzinfo else ts.replace(tzinfo=timezone.utc)
                if ts_utc < updated_since:
                    continue
        filtered.append(row)

    filtered.sort(key=lambda x: int(x["id"]), reverse=True)
    has_more = len(filtered) > limit
    page_rows = filtered[:limit]
    next_cursor = encode_cursor(int(page_rows[-1]["id"])) if has_more and page_rows else None

    return jsonify({
        "ok": True,
        "items": jsonable(page_rows),
        "pagination": {"limit": limit, "next_cursor": next_cursor, "has_more": has_more},
    }), 200


@api_v1_bp.route("/approvals/<int:approval_id>/decide", methods=["POST"])
@require_api_v1_login
def api_v1_approvals_decide(approval_id: int):
    """Approve or reject a pending dual-control approval."""
    from app.auth import recent_auth_ok
    from app.blueprints.core import STEP_UP_APPROVAL_ENTITIES

    appr_row = query_one("SELECT id, entity_type, action_type FROM approvals WHERE id = %s", (approval_id,))
    if not appr_row:
        return api_v1_error(404, "not_found", "Approval request not found.")
    req_mod = APPROVAL_ENTITY_MODULE.get(appr_row["entity_type"], "admin")
    user = g.current_user
    if not is_superadmin_user(user) and not has_permission(user, req_mod, "approve"):
        return api_v1_error(403, "forbidden", f"Forbidden: {req_mod}.approve permission required.")

    if appr_row["entity_type"] in STEP_UP_APPROVAL_ENTITIES:
        if getattr(g, "auth_via", None) == "bearer":
            max_min = float(current_app.config.get("STEP_UP_MAX_AGE_MINUTES", 15))
            if not bearer_step_up_ok(user, max_min):
                return api_v1_error(403, "step_up_required", "Recent MFA authentication required for this approval.")
        elif not recent_auth_ok():
            return api_v1_error(403, "step_up_required", "Recent step-up authentication required for this approval.")

    data = _get_json_body_v1()
    decision = str(data.get("decision") or "").strip().lower()
    note = clean_text(data.get("decision_note") or data.get("note") or "", 2000)

    def _run() -> tuple[dict[str, Any], int]:
        try:
            updated = decide_approval(approval_id, user["id"], decision, note)
        except DualControlViolation as exc:
            return {"error": {"code": "dual_control_violation", "message": str(exc), "fields": {}}}, 403
        except ValueError as exc:
            return {"error": {"code": "validation_error", "message": str(exc), "fields": {}}}, 400
        return {"ok": True, "approval": jsonable(updated)}, 200

    return run_idempotent_post(user["id"], f"POST:/api/v1/approvals/{approval_id}/decide", data, _run)


# ============================================================================================================
# Flow 6: Attendance
# ============================================================================================================


@api_v1_bp.route("/attendance/today", methods=["GET"])
@require_api_v1_module("attendance", "view")
def api_v1_attendance_today():
    """Return today's attendance summary, web channel status, late explanation, and open leaves for caller."""
    emp = _viewer_employee(g.current_user)
    if not emp:
        return api_v1_error(404, "not_found", "No employee profile linked to this account.")

    today_d = utc_now().astimezone(DHAKA_TZ).date()
    day_row = query_one(
        "SELECT * FROM attendance_days WHERE employee_id = %s AND work_date = %s",
        (emp["id"], today_d),
    )
    events = query_all(
        """
        SELECT id, event_kind, occurred_at_utc, clock_source
        FROM attendance_raw_events
        WHERE external_subject = %s AND (occurred_at_utc AT TIME ZONE 'Asia/Dhaka')::date = %s
        ORDER BY occurred_at_utc DESC LIMIT 20
        """,
        (str(g.current_user["id"]), today_d),
    )
    late_exp = query_one(
        "SELECT * FROM late_explanations WHERE employee_id = %s AND work_date = %s",
        (emp["id"], today_d),
    )
    leaves = query_all(
        "SELECT * FROM leave_requests WHERE employee_id = %s AND leave_date >= %s ORDER BY leave_date ASC LIMIT 10",
        (emp["id"], today_d),
    )
    web_chan = query_one("SELECT is_enabled, role FROM attendance_channels WHERE channel_key = 'web'")
    return jsonify({
        "ok": True,
        "work_date": today_d.isoformat(),
        "employee_id": int(emp["id"]),
        "web_check_enabled": bool(web_chan and web_chan["is_enabled"] and web_chan["role"] != "disabled"),
        "day": jsonable(day_row) if day_row else None,
        "events": jsonable(events),
        "late_explanation": jsonable(late_exp) if late_exp else None,
        "upcoming_leaves": jsonable(leaves),
    }), 200


@api_v1_bp.route("/attendance/check", methods=["POST"])
@require_api_v1_module("attendance", "create")
def api_v1_attendance_check():
    """Record a web/mobile check-in or check-out (respects attendance_channels 'web' toggle and Idempotency-Key)."""
    from app.attendance_engine import get_adapter
    from app.blueprints.attendance import recompute_attendance_day
    from app.work_service import auto_stop_employee_timer

    chan = query_one("SELECT * FROM attendance_channels WHERE channel_key = 'web'")
    if not chan or not chan["is_enabled"] or chan["role"] == "disabled":
        return api_v1_error(404, "web_channel_disabled", "Web check-in channel is disabled.")
    ok, err = get_adapter("web").verify(request, chan)
    if not ok:
        return api_v1_error(403, "forbidden", err)

    data = _get_json_body_v1()
    kind = str(data.get("kind") or "check_in").strip().lower()
    if kind not in ("check_in", "check_out"):
        return api_v1_error(400, "validation_error", "kind must be check_in or check_out.", {"kind": "invalid"})

    emp = _viewer_employee(g.current_user)
    if not emp or emp.get("status") != "active":
        return api_v1_error(404, "not_found", "No active employee profile found.")

    def _run() -> tuple[dict[str, Any], int]:
        now_utc = utc_now()
        work_date = now_utc.astimezone(DHAKA_TZ).date()
        ext_id = f"apiv1:{g.current_user['id']}:{uuid.uuid4().hex}"
        psha = hashlib.sha256(f"{ext_id}:{kind}:{now_utc.isoformat()}".encode()).hexdigest()
        with db_cursor(commit=True) as cur:
            cur.execute(
                """
                INSERT INTO attendance_channel_identities (
                    channel_id, employee_id, external_subject, external_tenant,
                    valid_from, verification_method, verified_by, is_active
                )
                VALUES (%s, %s, %s, '', %s, 'admin_link', %s, TRUE)
                ON CONFLICT DO NOTHING
                """,
                (chan["id"], emp["id"], str(g.current_user["id"]), date(2000, 1, 1), g.current_user["id"]),
            )
            cur.execute(
                """
                INSERT INTO attendance_raw_events (
                    channel_id, external_event_id, external_subject, external_tenant,
                    event_kind, occurred_at_utc, clock_source, raw_text,
                    payload_sha256, source_ip, entered_by
                )
                VALUES (%s, %s, %s, '', %s, %s, 'server', %s, %s, %s, %s)
                RETURNING id, channel_id, external_event_id, external_subject, event_kind, occurred_at_utc, clock_source
                """,
                (chan["id"], ext_id, str(g.current_user["id"]), kind, now_utc, kind, psha, request.remote_addr or None, g.current_user["id"]),
            )
            ev = cur.fetchone()
            cur.execute("UPDATE attendance_channels SET last_event_at = NOW(), health_status = 'healthy', last_health_at = NOW() WHERE id = %s", (chan["id"],))
            day_row = recompute_attendance_day(cur, emp["id"], work_date)
            if kind == "check_out":
                auto_stop_employee_timer(cur, emp["id"], g.current_user["id"], end_at=now_utc, auto_stopped=True, reason="mobile_check_out")
            log_audit("api_v1_attendance_check", "attendance_raw_event", ev["id"], new_data={"kind": kind, "work_date": work_date.isoformat()}, cur=cur)

        lang = emp.get("preferred_language") or "en"
        local_time = now_utc.astimezone(DHAKA_TZ).strftime("%H:%M")
        msg = t("att.checked_out" if kind == "check_out" else "att.checked_in", lang, time=local_time, channel="Mobile")
        return {"ok": True, "event": jsonable(ev), "day": jsonable(day_row), "message": msg}, 201

    return run_idempotent_post(g.current_user["id"], "POST:/api/v1/attendance/check", data, _run)


@api_v1_bp.route("/attendance/late-explanation", methods=["POST"])
@require_api_v1_module("attendance", "create")
def api_v1_attendance_late_explanation():
    """Submit a late explanation for an attendance day (supports Idempotency-Key)."""
    from app.attendance_engine import submit_late_explanation

    emp = _viewer_employee(g.current_user)
    if not emp:
        return api_v1_error(404, "not_found", "Employee profile required.")
    data = _get_json_body_v1()
    allowed = {"work_date", "reason_code", "reason_text", "evidence_url"}
    unknown = sorted(set(data.keys()) - allowed)
    if unknown:
        return api_v1_error(400, "unknown_fields", f"Unknown fields: {', '.join(unknown)}")
    try:
        wd = date.fromisoformat(str(data.get("work_date") or ""))
    except ValueError:
        return api_v1_error(400, "validation_error", "Valid work_date (YYYY-MM-DD) is required.", {"work_date": "invalid"})

    def _run() -> tuple[dict[str, Any], int]:
        try:
            row = submit_late_explanation(
                emp["id"],
                wd,
                str(data.get("reason_code") or "").strip(),
                str(data.get("reason_text") or ""),
                str(data.get("evidence_url") or "").strip(),
                g.current_user["id"],
            )
        except LookupError as exc:
            return {"error": {"code": "not_late_day", "message": str(exc), "fields": {}}}, 422
        except ValueError as exc:
            is_conflict = "already exists" in str(exc)
            return {"error": {"code": "conflict" if is_conflict else "validation_error", "message": str(exc), "fields": {}}}, 409 if is_conflict else 400
        return {"ok": True, "explanation": jsonable(row)}, 201

    return run_idempotent_post(g.current_user["id"], "POST:/api/v1/attendance/late-explanation", data, _run)


@api_v1_bp.route("/attendance/leave-request", methods=["POST"])
@require_api_v1_module("attendance", "create")
def api_v1_attendance_leave_request():
    """Create a pending leave request (supports Idempotency-Key)."""
    emp = _viewer_employee(g.current_user)
    can_proxy = is_superadmin_user(g.current_user) or has_permission(g.current_user, "attendance", "approve")
    data = _get_json_body_v1()
    emp_id = bounded_int(data["employee_id"], 1, 10_000_000) if can_proxy and data.get("employee_id") else (int(emp["id"]) if emp else None)
    leave_date = str(data.get("leave_date") or "").strip()
    leave_type = str(data.get("leave_type") or "casual").strip().lower()
    if leave_type not in _VALID_LEAVE_TYPES:
        return api_v1_error(400, "validation_error", "leave_type must be casual, sick, annual, or unpaid.", {"leave_type": "invalid"})
    if not emp_id or not leave_date:
        return api_v1_error(400, "validation_error", "leave_date and employee profile are required.", {"leave_date": "required"})
    try:
        date.fromisoformat(leave_date)
    except ValueError:
        return api_v1_error(400, "validation_error", "leave_date must be YYYY-MM-DD.", {"leave_date": "invalid"})
    if not query_one("SELECT id FROM employees WHERE id = %s", (emp_id,)):
        return api_v1_error(404, "not_found", "Employee not found.")

    def _run() -> tuple[dict[str, Any], int]:
        reason = clean_text(data.get("reason") or "", 500)
        with db_cursor(commit=True) as cur:
            cur.execute(
                """
                INSERT INTO leave_requests (employee_id, leave_date, leave_type, reason, status)
                VALUES (%s, %s, %s, %s, 'pending')
                RETURNING *
                """,
                (emp_id, leave_date, leave_type, reason),
            )
            row = cur.fetchone()
            log_audit(
                "leave_requested",
                "leave_request",
                row["id"],
                new_data={"employee_id": emp_id, "leave_date": leave_date, "leave_type": leave_type},
                cur=cur,
            )
        return {"ok": True, "leave_request": jsonable(row)}, 201

    return run_idempotent_post(g.current_user["id"], "POST:/api/v1/attendance/leave-request", data, _run)


# ============================================================================================================
# Flow 7: Deals (CRM)
# ============================================================================================================


@api_v1_bp.route("/deals", methods=["GET"])
@require_api_v1_module("crm", "view")
def api_v1_deals_list():
    """List scoped CRM deals with cursor pagination and updated_since."""
    cursor_id, limit, err = parse_cursor_params()
    if err is not None:
        return err
    updated_since, ts_err = parse_updated_since()
    if ts_err is not None:
        return ts_err

    user = g.current_user
    dec = decide(user, "crm", "view")
    allow_all = is_pipeline_admin_user(user) or dec.scope == "all"
    if dec.scope == "own":
        owner_uids = [int(user["id"])]
    else:
        owner_uids = [int(x) for x in (_team_user_ids(user) or [user["id"]])]

    stage = (request.args.get("stage") or "").strip().lower() or None
    include_archived = (request.args.get("include_archived") or "").strip() in ("1", "true")
    q_filter = (request.args.get("q") or "").strip()
    q_like = f"%{q_filter}%" if q_filter else None

    rows = query_all(
        """
        SELECT l.id, l.lead_name, l.brand_name, l.contact_email, l.stage, l.estimated_budget, l.currency,
               l.next_action, l.next_action_due, l.owner_id, l.organization_id, l.primary_person_id,
               l.archived_at, l.updated_at, u.full_name AS owner_name, o.name AS organization_name
        FROM leads l
        LEFT JOIN users u ON u.id = l.owner_id
        LEFT JOIN organizations o ON o.id = l.organization_id
        WHERE (%s::boolean OR l.owner_id = ANY(%s) OR l.owner_id IS NULL)
          AND (%s::boolean OR l.archived_at IS NULL)
          AND (%s::text IS NULL OR l.stage = %s)
          AND (%s::timestamptz IS NULL OR l.updated_at >= %s)
          AND (%s::text IS NULL OR l.lead_name ILIKE %s OR l.brand_name ILIKE %s)
          AND (%s::bigint IS NULL OR l.id < %s)
        ORDER BY l.id DESC
        LIMIT %s
        """,
        (
            allow_all,
            owner_uids,
            include_archived,
            stage,
            stage,
            updated_since,
            updated_since,
            q_like,
            q_like,
            q_like,
            cursor_id,
            cursor_id,
            limit + 1,
        ),
    )

    has_more = len(rows) > limit
    page_rows = rows[:limit]
    next_cursor = encode_cursor(int(page_rows[-1]["id"])) if has_more and page_rows else None

    return jsonify({
        "ok": True,
        "items": jsonable(page_rows),
        "pagination": {"limit": limit, "next_cursor": next_cursor, "has_more": has_more},
    }), 200


@api_v1_bp.route("/deals/<int:deal_id>", methods=["PATCH"])
@require_api_v1_module("crm", "edit")
def api_v1_deal_patch(deal_id: int):
    """Update editable deal fields with optimistic concurrency (409 on stale updated_at)."""
    from app.crm_service import patch_record_v3

    lead = query_one("SELECT * FROM leads WHERE id = %s", (deal_id,))
    if not lead:
        return api_v1_error(404, "not_found", "Deal not found.")
    if not can_access_entity(g.current_user, "lead", deal_id):
        return api_v1_error(403, "forbidden_scope", "Forbidden: deal is outside your assigned scope.")

    data = _get_json_body_v1()
    stale_err = check_optimistic_updated_at(lead, data.get("updated_at"))
    if stale_err is not None:
        return stale_err

    patch_data = {k: v for k, v in data.items() if k != "updated_at"}
    try:
        updated = patch_record_v3(g.current_user, "deal", deal_id, patch_data)
    except LookupError as exc:
        return api_v1_error(404, "not_found", str(exc))
    except ValidationError as exc:
        return api_v1_error(400, "validation_error", str(exc))
    return jsonify({"ok": True, "deal": jsonable(updated)}), 200


@api_v1_bp.route("/deals/<int:deal_id>/log-call", methods=["POST"])
@require_api_v1_module("crm", "edit")
def api_v1_deal_log_call(deal_id: int):
    """Log a completed call activity on a deal (supports Idempotency-Key)."""
    from app.crm_service import log_record_call

    lead = query_one("SELECT id FROM leads WHERE id = %s", (deal_id,))
    if not lead:
        return api_v1_error(404, "not_found", "Deal not found.")
    if not can_access_entity(g.current_user, "lead", deal_id):
        return api_v1_error(403, "forbidden_scope", "Forbidden: deal is outside your assigned scope.")

    data = _get_json_body_v1()

    def _run() -> tuple[dict[str, Any], int]:
        try:
            act = log_record_call(g.current_user, "deal", deal_id, data)
        except LookupError as exc:
            return {"error": {"code": "not_found", "message": str(exc), "fields": {}}}, 404
        except ValidationError as exc:
            return {"error": {"code": "validation_error", "message": str(exc), "fields": {}}}, 400
        return {"ok": True, "activity": jsonable(act)}, 201

    return run_idempotent_post(g.current_user["id"], f"POST:/api/v1/deals/{deal_id}/log-call", data, _run)


@api_v1_bp.route("/deals/<int:deal_id>/stage", methods=["POST"])
@require_api_v1_module("crm", "edit")
def api_v1_deal_stage(deal_id: int):
    """Move a CRM deal to a pipeline stage enforcing stage guardrails and optional optimistic concurrency."""
    from app.crm_service import check_deal_move_requirements, move_lead

    lead = query_one("SELECT * FROM leads WHERE id = %s", (deal_id,))
    if not lead:
        return api_v1_error(404, "not_found", "Deal not found.")
    if not can_access_entity(g.current_user, "lead", deal_id):
        return api_v1_error(403, "forbidden_scope", "Forbidden: deal is outside your assigned scope.")

    data = _get_json_body_v1()
    stale_err = check_optimistic_updated_at(lead, data.get("updated_at"))
    if stale_err is not None:
        return stale_err

    to_stage = clean_text(data.get("stage") or data.get("to_stage") or "", 40, keep_newlines=False).lower()
    if not to_stage:
        return api_v1_error(400, "validation_error", "stage is required.", {"stage": "required"})

    def _run() -> tuple[dict[str, Any], int]:
        try:
            missing_fields, needs_next = check_deal_move_requirements(deal_id, to_stage, data)
        except LookupError as exc:
            return {"error": {"code": "not_found", "message": str(exc), "fields": {}}}, 404
        except ValidationError as exc:
            return {"error": {"code": "validation_error", "message": str(exc), "fields": {}}}, 400

        if missing_fields or needs_next:
            fields_err = {f: "required" for f in missing_fields}
            if needs_next:
                fields_err["next_action"] = "required"
            return {
                "error": {
                    "code": "missing_required_fields",
                    "message": f"Stage '{to_stage}' requires additional fields.",
                    "fields": fields_err,
                },
                "missing_fields": missing_fields,
                "requires_next_action": needs_next,
            }, 422

        updates = dict(data.get("fields") if isinstance(data.get("fields"), dict) else {})
        for k in ("organization_id", "estimated_budget", "lost_reason", "primary_person_id"):
            if k in data and k not in updates:
                updates[k] = data[k]
        try:
            moved = move_lead(
                deal_id,
                to_stage,
                g.current_user["id"],
                next_action=data.get("next_action"),
                next_action_due=data.get("next_action_due"),
                field_updates=updates,
            )
        except LookupError as exc:
            return {"error": {"code": "not_found", "message": str(exc), "fields": {}}}, 404
        except ValidationError as exc:
            return {"error": {"code": "stage_guardrail", "message": str(exc), "fields": {}}}, 422
        return {"ok": True, "deal": jsonable(moved)}, 200

    return run_idempotent_post(g.current_user["id"], f"POST:/api/v1/deals/{deal_id}/stage", data, _run)


# ============================================================================================================
# Flow 8: Overview, User Preferences & Device Registration
# ============================================================================================================


@api_v1_bp.route("/overview", methods=["GET"])
@require_api_v1_module("overview", "view")
def api_v1_overview():
    """Return role-scoped overview tiles and cockpit summary (money tiles omitted without accounting.view)."""
    from app.blueprints.bi import _bi_params, compute_overview_summary

    _, currency = _bi_params()
    data = compute_overview_summary(g.current_user, currency=currency)
    return jsonify({"ok": True, **jsonable(data)}), 200


@api_v1_bp.route("/preferences", methods=["GET", "PATCH"])
@require_api_v1_login
def api_v1_preferences():
    """Read or update server-side user preferences (theme, density, pinned_items, default_views)."""
    uid = int(g.current_user["id"])
    if request.method == "GET":
        row = query_one("SELECT * FROM user_preferences WHERE user_id = %s", (uid,))
        if not row:
            prefs = {
                "user_id": uid,
                "theme": "dark",
                "density": "comfortable",
                "pinned_items": [],
                "default_views": {},
                "updated_at": None,
            }
        else:
            prefs = jsonable(row)
        return jsonify({"ok": True, "preferences": prefs}), 200

    data = _get_json_body_v1()
    allowed = {"theme", "density", "pinned_items", "default_views", "updated_at"}
    unknown = sorted(set(data.keys()) - allowed)
    if unknown:
        return api_v1_error(400, "unknown_fields", f"Unknown fields: {', '.join(unknown)}")

    with db_cursor(commit=True) as cur:
        cur.execute("SELECT * FROM user_preferences WHERE user_id = %s FOR UPDATE", (uid,))
        existing = cur.fetchone()
        if existing:
            stale_err = check_optimistic_updated_at(existing, data.get("updated_at"))
            if stale_err is not None:
                return stale_err

        theme = str(data.get("theme") if "theme" in data else (existing["theme"] if existing else "dark")).strip().lower()
        if theme not in _VALID_THEMES:
            return api_v1_error(400, "validation_error", "theme must be dark or light.", {"theme": "invalid"})

        density = str(data.get("density") if "density" in data else (existing["density"] if existing else "comfortable")).strip().lower()
        if density not in _VALID_DENSITIES:
            return api_v1_error(400, "validation_error", "density must be comfortable or compact.", {"density": "invalid"})

        pinned = data.get("pinned_items") if "pinned_items" in data else (existing["pinned_items"] if existing else [])
        if not isinstance(pinned, list) or len(pinned) > 20:
            return api_v1_error(400, "validation_error", "pinned_items must be an array of up to 20 items.", {"pinned_items": "invalid"})

        default_views = data.get("default_views") if "default_views" in data else (existing["default_views"] if existing else {})
        if not isinstance(default_views, dict):
            return api_v1_error(400, "validation_error", "default_views must be an object.", {"default_views": "invalid"})

        now_utc = utc_now()
        cur.execute(
            """
            INSERT INTO user_preferences (user_id, theme, density, pinned_items, default_views, updated_at)
            VALUES (%s, %s, %s, %s, %s, %s)
            ON CONFLICT (user_id) DO UPDATE SET
                theme = EXCLUDED.theme,
                density = EXCLUDED.density,
                pinned_items = EXCLUDED.pinned_items,
                default_views = EXCLUDED.default_views,
                updated_at = EXCLUDED.updated_at
            RETURNING *
            """,
            (uid, theme, density, Jsonb(pinned), Jsonb(default_views), now_utc),
        )
        saved = cur.fetchone()
        log_audit(
            "user_preferences_updated",
            "user_preferences",
            uid,
            old_data=jsonable(existing) if existing else None,
            new_data={"theme": theme, "density": density},
            cur=cur,
        )
    return jsonify({"ok": True, "preferences": jsonable(saved)}), 200


@api_v1_bp.route("/devices/register", methods=["POST"])
@require_api_v1_login
def api_v1_devices_register():
    """Register or update a mobile/web push device with encrypted push token (supports Idempotency-Key)."""
    data = _get_json_body_v1()
    device_id = clean_text(data.get("device_id") or "", 128, keep_newlines=False)
    platform = str(data.get("platform") or "").strip().lower()
    device_name = clean_text(data.get("device_name") or "", 160, keep_newlines=False)
    push_token = clean_text(data.get("push_token") or "", 4096, keep_newlines=False)

    fields_err: dict[str, str] = {}
    if not device_id:
        fields_err["device_id"] = "required"
    if platform not in VALID_PLATFORMS:
        fields_err["platform"] = "must be android, ios, or web"
    if fields_err:
        return api_v1_error(400, "validation_error", "Invalid device registration payload.", fields_err)

    def _run() -> tuple[dict[str, Any], int]:
        push_enc = encrypt_sensitive_field(push_token, force=True) if push_token else ""
        now_utc = utc_now()
        with db_cursor(commit=True) as cur:
            cur.execute(
                """
                INSERT INTO api_devices (user_id, device_id, platform, device_name, push_token_encrypted, last_seen_at, revoked_at)
                VALUES (%s, %s, %s, %s, %s, %s, NULL)
                ON CONFLICT (user_id, device_id) DO UPDATE SET
                    platform = EXCLUDED.platform,
                    device_name = COALESCE(NULLIF(EXCLUDED.device_name, ''), api_devices.device_name),
                    push_token_encrypted = CASE
                        WHEN EXCLUDED.push_token_encrypted <> '' THEN EXCLUDED.push_token_encrypted
                        ELSE api_devices.push_token_encrypted
                    END,
                    last_seen_at = EXCLUDED.last_seen_at,
                    revoked_at = NULL
                RETURNING id, user_id, device_id, platform, device_name,
                          (push_token_encrypted <> '') AS has_push_token,
                          last_seen_at, revoked_at, created_at
                """,
                (g.current_user["id"], device_id, platform, device_name, push_enc or "", now_utc),
            )
            dev = cur.fetchone()
            log_audit(
                "api_device_registered",
                "api_device",
                dev["id"],
                new_data={"device_id": device_id, "platform": platform, "has_push_token": bool(dev["has_push_token"])},
                cur=cur,
            )
        return {"ok": True, "device": jsonable(dev)}, 201

    return run_idempotent_post(g.current_user["id"], "POST:/api/v1/devices/register", data, _run)
