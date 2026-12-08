"""Goals & OKRs Blueprint (Section 4.2.6)."""
from __future__ import annotations

from decimal import Decimal, InvalidOperation
from typing import Any

from flask import Blueprint, g, jsonify, render_template, request
from psycopg.types.json import Jsonb

from app.audit import log_audit
from app.db import db_cursor, query_all, query_one
from app.goal_metrics import (
    METRIC_REGISTRY,
    build_goal_tree,
    compute_kr_progress,
    validate_metric_params,
)
from app.rbac import is_superadmin_user, require_module
from app.safe_input import bounded_int, clean_text, json_body, register_input_error_handlers

goals_bp = Blueprint("goals", __name__)
register_input_error_handlers(goals_bp)

VALID_CATEGORIES = ("sales", "operations", "department", "people")
VALID_VISIBILITIES = ("company", "department", "private")
VALID_STATUSES = ("draft", "active", "achieved", "missed", "archived")
VALID_UNITS = ("count", "percent", "bdt", "usd", "hours", "minutes")
VALID_DIRECTIONS = ("increase", "decrease", "maintain")


def _can_see_goal(user: dict[str, Any], goal: dict[str, Any], viewer_dept_id: int | None) -> bool:
    if is_superadmin_user(user):
        return True
    vis = goal.get("visibility") or "company"
    if vis == "company":
        return True
    if goal.get("owner_user_id") == user["id"] or goal.get("created_by") == user["id"]:
        return True
    if vis == "department" and viewer_dept_id is not None and goal.get("department_id") == viewer_dept_id:
        return True
    return False


def _can_edit_goal(user: dict[str, Any], goal: dict[str, Any]) -> bool:
    if is_superadmin_user(user):
        return True
    return goal.get("owner_user_id") == user["id"]


@goals_bp.route("/goals")
@require_module("goals", "view")
def goals_home():
    user = g.current_user
    periods = query_all("SELECT * FROM goal_periods ORDER BY starts_on DESC, id DESC")
    period_id = bounded_int(request.args.get("period_id"), 1, 10_000_000) if request.args.get("period_id") else None
    if period_id is None and periods:
        active = next((p for p in periods if p["status"] == "active"), periods[0])
        period_id = active["id"]

    emp_row = query_one("SELECT department_id FROM employees WHERE user_id = %s", (user["id"],))
    viewer_dept_id = emp_row["department_id"] if emp_row else None

    if period_id is not None:
        goals_rows = query_all(
            """
            SELECT g.*, u.full_name AS owner_name, d.name AS department_name
            FROM goals g
            LEFT JOIN users u ON u.id = g.owner_user_id
            LEFT JOIN departments d ON d.id = g.department_id
            WHERE g.period_id = %s
            ORDER BY g.id
            """,
            (period_id,),
        )
    else:
        goals_rows = []
    visible_goals = [g_row for g_row in goals_rows if _can_see_goal(user, g_row, viewer_dept_id)]
    gids = [int(x["id"]) for x in visible_goals]
    krs = (
        query_all("SELECT * FROM goal_key_results WHERE goal_id = ANY(%s) ORDER BY id", (gids,))
        if gids
        else []
    )
    tree = build_goal_tree(visible_goals, krs)
    users_list = query_all("SELECT id, full_name FROM users WHERE status = 'active' ORDER BY full_name")
    depts_list = query_all("SELECT id, name FROM departments WHERE is_active = TRUE ORDER BY name")

    if request.args.get("format") == "json":
        return jsonify({"ok": True, "period_id": period_id, "periods": periods, "goals": tree})
    return render_template(
        "goals.html",
        periods=periods,
        active_period_id=period_id,
        goal_tree=tree,
        metrics=METRIC_REGISTRY,
        users=users_list,
        departments=depts_list,
    )


@goals_bp.route("/goals/api/metrics", methods=["GET"])
@require_module("goals", "view")
def api_goal_metrics():
    return jsonify({"ok": True, "metrics": METRIC_REGISTRY})


@goals_bp.route("/goals/api/goals", methods=["POST"])
@require_module("goals", "create")
def api_create_goal():
    data = json_body()
    user = g.current_user
    title = clean_text(data.get("title"), 200, keep_newlines=False)
    if len(title) < 3:
        return jsonify({"error": "Title must be at least 3 characters"}), 400
    category = (data.get("category") or "operations").strip().lower()
    if category not in VALID_CATEGORIES:
        return jsonify({"error": f"category must be one of {VALID_CATEGORIES}"}), 400
    visibility = (data.get("visibility") or "company").strip().lower()
    if visibility not in VALID_VISIBILITIES:
        return jsonify({"error": f"visibility must be one of {VALID_VISIBILITIES}"}), 400
    parent_id = bounded_int(data.get("parent_goal_id"), 1, 10_000_000) if data.get("parent_goal_id") else None
    if visibility == "company" and parent_id is None and not is_superadmin_user(user):
        return jsonify({"error": "Only Super Admin can create top-level company goals"}), 403

    period_id = bounded_int(data.get("period_id"), 1, 10_000_000) if data.get("period_id") else None
    if period_id is None:
        p = query_one("SELECT id FROM goal_periods WHERE status = 'active' ORDER BY starts_on DESC LIMIT 1")
        if not p:
            return jsonify({"error": "No active goal_periods found"}), 422
        period_id = p["id"]
    elif not query_one("SELECT id FROM goal_periods WHERE id = %s", (period_id,)):
        return jsonify({"error": "Goal period not found"}), 404

    owner_uid = bounded_int(data.get("owner_user_id"), 1, 10_000_000) if data.get("owner_user_id") else user["id"]
    dept_id = bounded_int(data.get("department_id"), 1, 10_000_000) if data.get("department_id") else None
    status = (data.get("status") or "active").strip().lower()
    if status not in VALID_STATUSES:
        return jsonify({"error": "Invalid goal status"}), 400

    with db_cursor(commit=True) as cur:
        cur.execute(
            """
            INSERT INTO goals (period_id, parent_goal_id, category, title, owner_user_id, department_id, visibility, status, created_by)
            VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s)
            RETURNING *
            """,
            (period_id, parent_id, category, title, owner_uid, dept_id, visibility, status, user["id"]),
        )
        goal = cur.fetchone()
        log_audit("goal_created", "goal", goal["id"], new_data={"title": title, "category": category, "visibility": visibility}, cur=cur)
    return jsonify({"ok": True, "goal": goal}), 201


@goals_bp.route("/goals/api/goals/<int:goal_id>", methods=["PATCH"])
@require_module("goals", "edit")
def api_update_goal(goal_id: int):
    goal = query_one("SELECT * FROM goals WHERE id = %s", (goal_id,))
    if not goal:
        return jsonify({"error": "Goal not found"}), 404
    if not _can_edit_goal(g.current_user, goal):
        return jsonify({"error": "Only the goal owner or Super Admin can edit this goal"}), 403
    data = json_body()
    title = clean_text(data["title"], 200, keep_newlines=False) if "title" in data else goal["title"]
    if len(title) < 3:
        return jsonify({"error": "Title must be at least 3 characters"}), 400
    status = (data.get("status") or goal["status"]).strip().lower()
    if status not in VALID_STATUSES:
        return jsonify({"error": "Invalid goal status"}), 400
    owner_uid = bounded_int(data.get("owner_user_id"), 1, 10_000_000) if data.get("owner_user_id") else goal["owner_user_id"]

    with db_cursor(commit=True) as cur:
        cur.execute(
            """
            UPDATE goals
            SET title = %s, status = %s, owner_user_id = %s, updated_at = NOW()
            WHERE id = %s
            RETURNING *
            """,
            (title, status, owner_uid, goal_id),
        )
        updated = cur.fetchone()
        log_audit("goal_updated", "goal", goal_id, old_data={"status": goal["status"]}, new_data={"title": title, "status": status}, cur=cur)
    return jsonify({"ok": True, "goal": updated})


@goals_bp.route("/goals/api/goals/<int:goal_id>/key-results", methods=["POST"])
@require_module("goals", "edit")
def api_add_key_result(goal_id: int):
    goal = query_one("SELECT * FROM goals WHERE id = %s", (goal_id,))
    if not goal:
        return jsonify({"error": "Goal not found"}), 404
    if not _can_edit_goal(g.current_user, goal):
        return jsonify({"error": "Only the goal owner or Super Admin can add key results"}), 403
    data = json_body()
    title = clean_text(data.get("title"), 200, keep_newlines=False)
    if len(title) < 2:
        return jsonify({"error": "Key Result title required"}), 400
    metric_key = (data.get("metric_key") or "manual").strip()
    try:
        params = validate_metric_params(metric_key, data.get("metric_params") or {})
    except ValueError as exc:
        return jsonify({"error": str(exc)}), 422
    unit = (data.get("unit") or METRIC_REGISTRY[metric_key]["unit"]).strip().lower()
    if unit not in VALID_UNITS:
        return jsonify({"error": f"unit must be one of {VALID_UNITS}"}), 400
    direction = (data.get("direction") or "increase").strip().lower()
    if direction not in VALID_DIRECTIONS:
        return jsonify({"error": f"direction must be one of {VALID_DIRECTIONS}"}), 400
    try:
        baseline = Decimal(str(data.get("baseline_value", 0)))
        target = Decimal(str(data.get("target_value")))
        weight = Decimal(str(data.get("weight", 1)))
    except (InvalidOperation, ValueError, TypeError):
        return jsonify({"error": "baseline_value, target_value, and weight must be numeric"}), 400
    if weight <= Decimal("0"):
        return jsonify({"error": "weight must be > 0"}), 400
    if direction != "maintain" and target == baseline:
        return jsonify({"error": "target_value must differ from baseline_value"}), 422

    current_val = None
    if data.get("current_value") is not None and data.get("current_value") != "":
        try:
            current_val = Decimal(str(data["current_value"]))
        except (InvalidOperation, ValueError, TypeError):
            return jsonify({"error": "current_value must be numeric"}), 400

    with db_cursor(commit=True) as cur:
        cur.execute(
            """
            INSERT INTO goal_key_results
                (goal_id, title, metric_key, metric_params, unit, direction, baseline_value, target_value, current_value, weight)
            VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
            RETURNING *
            """,
            (goal_id, title, metric_key, Jsonb(params), unit, direction, baseline, target, current_val, weight),
        )
        kr = cur.fetchone()
        log_audit("key_result_created", "goal", goal_id, new_data={"kr_id": kr["id"], "metric_key": metric_key}, cur=cur)
    prog = compute_kr_progress(direction, baseline, target, current_val, params)
    return jsonify({"ok": True, "key_result": {**kr, "progress": prog, "progress_pct": round(prog * 100.0, 1)}}), 201


@goals_bp.route("/goals/api/key-results/<int:kr_id>/checkins", methods=["POST"])
@require_module("goals", "edit")
def api_kr_checkin(kr_id: int):
    kr = query_one("SELECT kr.*, g.owner_user_id FROM goal_key_results kr JOIN goals g ON g.id = kr.goal_id WHERE kr.id = %s", (kr_id,))
    if not kr:
        return jsonify({"error": "Key Result not found"}), 404
    meta = METRIC_REGISTRY.get(kr["metric_key"])
    if meta and meta.get("auto"):
        return jsonify({"error": f"Automatic metric '{kr['metric_key']}' cannot receive manual check-ins"}), 409
    data = json_body()
    try:
        val = Decimal(str(data.get("value")))
    except (InvalidOperation, ValueError, TypeError):
        return jsonify({"error": "Numeric value required"}), 400
    note = clean_text(data.get("note") or "", 2000)
    conf = bounded_int(data.get("confidence"), 1, 10) if data.get("confidence") is not None else None

    with db_cursor(commit=True) as cur:
        cur.execute(
            """
            INSERT INTO goal_checkins (key_result_id, value, source, note, confidence, created_by)
            VALUES (%s, %s, 'manual', %s, %s, %s)
            RETURNING *
            """,
            (kr_id, val, note, conf, g.current_user["id"]),
        )
        chk = cur.fetchone()
        cur.execute(
            "UPDATE goal_key_results SET current_value = %s, current_computed_at = NOW() WHERE id = %s RETURNING *",
            (val, kr_id),
        )
        updated_kr = cur.fetchone()
        log_audit("key_result_checkin", "goal", kr["goal_id"], new_data={"kr_id": kr_id, "value": str(val)}, cur=cur)
    prog = compute_kr_progress(updated_kr["direction"], updated_kr["baseline_value"], updated_kr["target_value"], val, updated_kr.get("metric_params") or {})
    return jsonify({"ok": True, "checkin": chk, "key_result": {**updated_kr, "progress": prog, "progress_pct": round(prog * 100.0, 1)}}), 201
