"""Goals & OKRs Blueprint (Section 4.2.6)."""
from __future__ import annotations

from decimal import Decimal, InvalidOperation
from typing import Any

from flask import Blueprint, g, jsonify, render_template, request
from psycopg.types.json import Jsonb

from app.audit import log_audit
from app.db import db_cursor, query_all, query_one
from app.edit_framework import (
    EditError,
    EntitySpec,
    FieldSpec,
    check_row_rights,
    editable_fields,
    field_history,
    jsonable,
    patch_entity,
    set_archived,
    v_choice,
    v_decimal,
    v_text,
)
from app.goal_metrics import (
    METRIC_REGISTRY,
    build_goal_tree,
    compute_kr_progress,
    validate_metric_params,
)
from app.entity_access import can_access_entity
from app.permissions import decide
from app.quick_wins import quick_wins_enabled, require_quick_wins
from app.rbac import is_superadmin_user, require_module
from app.safe_input import ValidationError, bounded_int, clean_text, json_body, register_input_error_handlers
from app.utils import fmt_dhaka, get_json_object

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
    """v2 rule (QUICK_WINS_V3=off): owner or Super Admin only. With the flag on, decide(goals, edit) with scope."""
    if quick_wins_enabled():
        return decide(user, "goals", "edit", record={"owner_user_id": goal.get("owner_user_id")}).allowed
    if is_superadmin_user(user):
        return True
    return goal.get("owner_user_id") == user["id"]


def goal_visible_to(user: dict[str, Any], goal: dict[str, Any]) -> bool:
    """Row visibility for goal / key_result records (app.entity_access): the v2 visibility rule, plus a manager
    always sees the goals their reports own (the team that goals.edit `team` scope lets them edit)."""
    emp_row = query_one("SELECT department_id FROM employees WHERE user_id = %s", (user["id"],))
    if _can_see_goal(user, goal, emp_row["department_id"] if emp_row else None):
        return True
    from app.permissions import _team_user_ids

    return goal.get("owner_user_id") is not None and int(goal["owner_user_id"]) in set(_team_user_ids(user))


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

    v3 = quick_wins_enabled()
    include_archived = v3 and request.args.get("include_archived") == "1"
    hide_archived = v3 and not include_archived
    if period_id is not None:
        goals_rows = query_all(
            """
            SELECT g.*, u.full_name AS owner_name, d.name AS department_name
            FROM goals g
            LEFT JOIN users u ON u.id = g.owner_user_id
            LEFT JOIN departments d ON d.id = g.department_id
            WHERE g.period_id = %s AND (%s = FALSE OR g.archived_at IS NULL)
            ORDER BY g.id
            """,
            (period_id, hide_archived),
        )
    else:
        goals_rows = []
    if v3:
        visible_goals = [g_row for g_row in goals_rows if goal_visible_to(user, g_row)]
    else:
        visible_goals = [g_row for g_row in goals_rows if _can_see_goal(user, g_row, viewer_dept_id)]
    gids = [int(x["id"]) for x in visible_goals]
    krs = (
        query_all(
            """
            SELECT kr.*, ku.full_name AS owner_name
            FROM goal_key_results kr
            LEFT JOIN users ku ON ku.id = kr.owner_user_id
            WHERE kr.goal_id = ANY(%s) AND (%s = FALSE OR kr.archived_at IS NULL)
            ORDER BY kr.id
            """,
            (gids, hide_archived),
        )
        if gids
        else []
    )
    if v3:
        goal_owner_by_id = {int(g_row["id"]): g_row.get("owner_user_id") for g_row in visible_goals}
        for g_row in visible_goals:
            g_row["can_edit"] = decide(user, "goals", "edit", record={"owner_user_id": g_row.get("owner_user_id")}).allowed
        hist_by_kr = _batch_target_history([int(kr["id"]) for kr in krs])
        for kr in krs:
            meta = METRIC_REGISTRY.get(kr["metric_key"]) or {}
            kr["metric_label"] = meta.get("label", kr["metric_key"])
            kr["metric_auto"] = bool(meta.get("auto"))
            kr["can_edit"] = decide(
                user,
                "goals",
                "edit",
                record={"owner_user_id": goal_owner_by_id.get(int(kr["goal_id"])), "kr_owner_user_id": kr.get("owner_user_id")},
            ).allowed
            kr["target_history"] = hist_by_kr.get(int(kr["id"]), [])
    tree = build_goal_tree(visible_goals, krs)
    users_list = query_all("SELECT id, full_name FROM users WHERE status = 'active' ORDER BY full_name")
    depts_list = query_all("SELECT id, name FROM departments WHERE is_active = TRUE ORDER BY name")

    if request.args.get("format") == "json":
        return jsonify({"ok": True, "period_id": period_id, "periods": periods, "goals": tree})
    return render_template(
        "goals.html",
        periods=periods,
        active_period_id=period_id,
        include_archived=include_archived,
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
    if quick_wins_enabled():
        try:
            body, status = patch_entity(GOAL_SPEC, goal_id, get_json_object(), g.current_user)
        except EditError as exc:
            return exc.response()
        return jsonify(body), status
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
    v3 = quick_wins_enabled()
    if v3 and goal.get("archived_at") is not None:
        return jsonify({"error": "Archived goals are read-only; restore it first", "code": "archived"}), 409
    data = get_json_object() if v3 else json_body()
    title = clean_text(data.get("title"), 200, keep_newlines=False)
    if len(title) < 2:
        return jsonify({"error": "Key Result title required"}), 400
    kr_owner = None
    if v3 and data.get("owner_user_id") not in (None, ""):
        try:
            kr_owner = _v_user(data.get("owner_user_id"), {})
        except ValidationError as exc:
            return jsonify({"error": f"owner_user_id {exc}", "code": "validation_error"}), 400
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
                (goal_id, title, metric_key, metric_params, unit, direction, baseline_value, target_value, current_value, weight, owner_user_id)
            VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
            RETURNING *
            """,
            (goal_id, title, metric_key, Jsonb(params), unit, direction, baseline, target, current_val, weight, kr_owner),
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
    if quick_wins_enabled():
        kr_row = query_one("SELECT * FROM goal_key_results WHERE id = %s", (kr_id,))
        try:
            check_row_rights(KR_SPEC, kr_row, kr_id, g.current_user)
        except EditError as exc:
            return exc.response()
        if kr_row.get("archived_at") is not None:
            return jsonify({"error": "Archived key results are read-only; restore it first", "code": "archived"}), 409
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


# ---------------------------------------------------------------------------
# ERP v3 Phase 0: goal and key result edit, archive, copy (QUICK_WINS_V3=on)
# ---------------------------------------------------------------------------

def _v_user(value: Any, _row: dict[str, Any]) -> int | None:
    if value is None:
        return None
    uid = bounded_int(value, 1, 2_147_483_647)
    if not query_one("SELECT id FROM users WHERE id = %s AND status = 'active' AND client_id IS NULL", (uid,)):
        raise ValidationError("must be an active staff user")
    return uid


def _v_period(value: Any, _row: dict[str, Any]) -> int:
    pid = bounded_int(value, 1, 2_147_483_647)
    if not query_one("SELECT id FROM goal_periods WHERE id = %s", (pid,)):
        raise ValidationError("goal period not found")
    return pid


def _v_department(value: Any, _row: dict[str, Any]) -> int | None:
    if value is None:
        return None
    did = bounded_int(value, 1, 2_147_483_647)
    if not query_one("SELECT id FROM departments WHERE id = %s", (did,)):
        raise ValidationError("department not found")
    return did


def _v_parent_goal(value: Any, row: dict[str, Any]) -> int | None:
    if value is None:
        return None
    pid = bounded_int(value, 1, 2_147_483_647)
    if pid == row.get("id"):
        raise ValidationError("a goal cannot be its own parent")
    seen: set[int] = set()
    cursor_id: int | None = pid
    while cursor_id is not None:
        if cursor_id in seen or len(seen) > 50:
            raise ValidationError("parent chain is too deep or cyclic")
        seen.add(cursor_id)
        parent = query_one("SELECT id, parent_goal_id FROM goals WHERE id = %s", (cursor_id,))
        if parent is None:
            raise ValidationError("parent goal not found")
        if parent["parent_goal_id"] == row.get("id"):
            raise ValidationError("this parent would create a cycle")
        cursor_id = parent["parent_goal_id"]
    return pid


def _v_metric_key(value: Any, _row: dict[str, Any]) -> str:
    key = str(value or "").strip()
    if key not in METRIC_REGISTRY:
        raise ValidationError("unknown metric")
    return key


def _v_metric_params(value: Any, _row: dict[str, Any]) -> dict[str, Any]:
    if not isinstance(value, dict):
        raise ValidationError("must be a JSON object")
    return value


def _finalize_goal(cur: Any, row: dict[str, Any], changes: dict[str, Any], _cleaned: dict[str, Any], user: dict[str, Any]) -> dict[str, Any]:
    if "visibility" in changes or "parent_goal_id" in changes:
        visibility = changes.get("visibility", row.get("visibility"))
        parent = changes.get("parent_goal_id", row.get("parent_goal_id"))
        if visibility == "company" and parent is None and not is_superadmin_user(user):
            raise EditError(403, "field_forbidden", "Only Super Admin can make a top-level company goal", fields=sorted({"visibility", "parent_goal_id"} & set(changes)))
    return changes


def _kr_scope_record(row: dict[str, Any]) -> dict[str, Any]:
    goal = query_one("SELECT owner_user_id FROM goals WHERE id = %s", (row["goal_id"],))
    return {"owner_user_id": goal["owner_user_id"] if goal else None, "kr_owner_user_id": row.get("owner_user_id")}


def _finalize_kr(cur: Any, row: dict[str, Any], changes: dict[str, Any], cleaned: dict[str, Any], _user: dict[str, Any]) -> dict[str, Any]:
    if "metric_key" in changes or "metric_params" in cleaned:
        key = changes.get("metric_key", row["metric_key"])
        raw_params = cleaned.get("metric_params", {} if "metric_key" in changes else row.get("metric_params") or {})
        try:
            params = validate_metric_params(key, raw_params)
        except ValueError as exc:
            raise EditError(400, "validation_error", "Some fields are invalid", fields={"metric_params": str(exc)}) from None
        if params != (row.get("metric_params") or {}):
            changes["metric_params"] = params
        else:
            changes.pop("metric_params", None)
    direction = changes.get("direction", row["direction"])
    baseline = changes.get("baseline_value", row["baseline_value"])
    target = changes.get("target_value", row["target_value"])
    if direction != "maintain" and Decimal(str(target)) == Decimal(str(baseline)):
        raise EditError(400, "validation_error", "Some fields are invalid", fields={"target_value": "must differ from the start value unless the direction is maintain"})
    return changes


def _after_kr_update(cur: Any, old: dict[str, Any], new: dict[str, Any], columns: list[str], reason: str) -> None:
    if "target_value" in columns:
        log_audit(
            "key_result_target_changed",
            "key_result",
            new["id"],
            old_data={"target_value": str(old["target_value"])},
            new_data={"target_value": str(new["target_value"]), "reason": reason},
            cur=cur,
        )


GOAL_SPEC = EntitySpec(
    entity_type="goal",
    table="goals",
    module="goals",
    access_type="goal",
    scope_record=lambda row: {"owner_user_id": row.get("owner_user_id")},
    response_key="goal",
    archivable=True,
    finalize=_finalize_goal,
    fields={
        "title": FieldSpec(v_text(3, 200)),
        "description": FieldSpec(v_text(0, 4000, multiline=True)),
        "owner_user_id": FieldSpec(_v_user),
        "period_id": FieldSpec(_v_period),
        "parent_goal_id": FieldSpec(_v_parent_goal),
        "status": FieldSpec(v_choice(VALID_STATUSES)),
        "category": FieldSpec(v_choice(VALID_CATEGORIES)),
        "visibility": FieldSpec(v_choice(VALID_VISIBILITIES)),
        "department_id": FieldSpec(_v_department),
    },
)

KR_SPEC = EntitySpec(
    entity_type="key_result",
    table="goal_key_results",
    module="goals",
    access_type="key_result",
    scope_record=_kr_scope_record,
    response_key="key_result",
    archivable=True,
    finalize=_finalize_kr,
    after_update=_after_kr_update,
    fields={
        "title": FieldSpec(v_text(2, 200)),
        "metric_key": FieldSpec(_v_metric_key),
        "metric_params": FieldSpec(_v_metric_params),
        "baseline_value": FieldSpec(v_decimal(Decimal("-999999999999"), Decimal("999999999999"), places=4)),
        "target_value": FieldSpec(v_decimal(Decimal("-999999999999"), Decimal("999999999999"), places=4), controlled=True),
        "unit": FieldSpec(v_choice(VALID_UNITS)),
        "direction": FieldSpec(v_choice(VALID_DIRECTIONS)),
        "owner_user_id": FieldSpec(_v_user),
        "weight": FieldSpec(v_decimal(Decimal("0.01"), Decimal("999.99"))),
    },
)


def _batch_target_history(kr_ids: list[int]) -> dict[int, list[dict[str, Any]]]:
    if not kr_ids:
        return {}
    rows = query_all(
        """
        SELECT a.entity_id, a.old_data, a.new_data, a.created_at, a.actor_email, u.full_name AS actor_name
        FROM audit_log a LEFT JOIN users u ON u.id = a.actor_id
        WHERE a.entity_type = 'key_result' AND a.entity_id = ANY(%s) AND a.action = 'key_result_target_changed'
        ORDER BY a.created_at DESC, a.id DESC
        LIMIT 200
        """,
        ([str(kid) for kid in kr_ids],),
    )
    out: dict[int, list[dict[str, Any]]] = {}
    for r in rows:
        kid = int(r["entity_id"])
        out.setdefault(kid, []).append({
            "from": (r["old_data"] or {}).get("target_value"),
            "to": (r["new_data"] or {}).get("target_value"),
            "reason": (r["new_data"] or {}).get("reason", ""),
            "by": r["actor_name"] or r["actor_email"],
            "at": jsonable(r["created_at"]),
            "at_dhaka": fmt_dhaka(r["created_at"]),
        })
    return out


def _active_staff_options() -> list[dict[str, Any]]:
    rows = query_all("SELECT id, full_name FROM users WHERE status = 'active' AND client_id IS NULL ORDER BY full_name")
    return [{"value": r["id"], "label": r["full_name"]} for r in rows]


def _goal_options_and_labels(goal: dict[str, Any], user: dict[str, Any]) -> tuple[dict[str, list[dict[str, Any]]], dict[str, str]]:
    periods = query_all("SELECT id, label FROM goal_periods ORDER BY starts_on DESC, id DESC")
    depts = query_all("SELECT id, name FROM departments WHERE is_active = TRUE ORDER BY name")
    parents = [
        p
        for p in query_all(
            "SELECT id, title, visibility, department_id, owner_user_id, created_by FROM goals WHERE id <> %s AND archived_at IS NULL ORDER BY id",
            (goal["id"],),
        )
        if goal_visible_to(user, p)
    ]
    options = {
        "owner_user_id": _active_staff_options(),
        "period_id": [{"value": p["id"], "label": p["label"]} for p in periods],
        "parent_goal_id": [{"value": p["id"], "label": p["title"]} for p in parents],
        "department_id": [{"value": d["id"], "label": d["name"]} for d in depts],
    }
    labels: dict[str, str] = {}
    if goal.get("owner_user_id"):
        u = query_one("SELECT full_name FROM users WHERE id = %s", (goal["owner_user_id"],))
        if u:
            labels["owner_user_id"] = u["full_name"]
    if goal.get("parent_goal_id"):
        pg = query_one("SELECT title FROM goals WHERE id = %s", (goal["parent_goal_id"],))
        if pg:
            labels["parent_goal_id"] = pg["title"]
    if goal.get("department_id"):
        dp = query_one("SELECT name FROM departments WHERE id = %s", (goal["department_id"],))
        if dp:
            labels["department_id"] = dp["name"]
    return options, labels


def _target_history(kr_id: int) -> list[dict[str, Any]]:
    rows = query_all(
        """
        SELECT a.old_data, a.new_data, a.created_at, a.actor_email, u.full_name AS actor_name
        FROM audit_log a LEFT JOIN users u ON u.id = a.actor_id
        WHERE a.entity_type = 'key_result' AND a.entity_id = %s AND a.action = 'key_result_target_changed'
        ORDER BY a.created_at DESC, a.id DESC
        LIMIT 50
        """,
        (str(kr_id),),
    )
    return [
        {
            "from": (r["old_data"] or {}).get("target_value"),
            "to": (r["new_data"] or {}).get("target_value"),
            "reason": (r["new_data"] or {}).get("reason", ""),
            "by": r["actor_name"] or r["actor_email"],
            "at": jsonable(r["created_at"]),
        }
        for r in rows
    ]


def _kr_payload(kr: dict[str, Any]) -> dict[str, Any]:
    prog = compute_kr_progress(kr["direction"], kr["baseline_value"], kr["target_value"], kr.get("current_value"), kr.get("metric_params") or {})
    meta = METRIC_REGISTRY.get(kr["metric_key"]) or {}
    return {
        **jsonable(kr),
        "progress_pct": round(prog * 100.0, 1),
        "metric_label": meta.get("label", kr["metric_key"]),
        "metric_auto": bool(meta.get("auto")),
    }


@goals_bp.route("/goals/api/goals/<int:goal_id>", methods=["GET"])
@require_module("goals", "view")
@require_quick_wins
def api_get_goal(goal_id: int):
    goal = query_one("SELECT * FROM goals WHERE id = %s", (goal_id,))
    if not goal:
        return jsonify({"error": "Goal not found", "code": "not_found"}), 404
    if not can_access_entity(g.current_user, "goal", goal_id):
        return jsonify({"error": "Forbidden: record is outside your assigned scope", "code": "forbidden_scope"}), 403
    krs = query_all("SELECT * FROM goal_key_results WHERE goal_id = %s ORDER BY id", (goal_id,))
    options, labels = _goal_options_and_labels(goal, g.current_user)
    return jsonify({
        "ok": True,
        "goal": jsonable(goal),
        "editable_fields": editable_fields(GOAL_SPEC, goal, goal_id, g.current_user),
        "options": options,
        "labels": labels,
        "key_results": [
            {**_kr_payload(kr), "editable_fields": editable_fields(KR_SPEC, kr, kr["id"], g.current_user)} for kr in krs
        ],
        "history": field_history("goal", goal_id),
    })


@goals_bp.route("/goals/api/goals/<int:goal_id>/archive", methods=["POST"])
@require_module("goals", "edit")
@require_quick_wins
def api_archive_goal(goal_id: int):
    try:
        body, status = set_archived(GOAL_SPEC, goal_id, g.current_user, archive=True, data=get_json_object())
    except EditError as exc:
        return exc.response()
    return jsonify(body), status


@goals_bp.route("/goals/api/goals/<int:goal_id>/restore", methods=["POST"])
@require_module("goals", "edit")
@require_quick_wins
def api_restore_goal(goal_id: int):
    try:
        body, status = set_archived(GOAL_SPEC, goal_id, g.current_user, archive=False, data=get_json_object())
    except EditError as exc:
        return exc.response()
    return jsonify(body), status


@goals_bp.route("/goals/api/goals/<int:goal_id>/copy", methods=["POST"])
@require_module("goals", "create")
@require_quick_wins
def api_copy_goal(goal_id: int):
    """Copy a goal and its live key results into another period (default: the next period by start date)."""
    data = get_json_object()
    unknown = sorted(set(data) - {"period_id", "include_key_results"})
    if unknown:
        return jsonify({"error": f"Unknown fields: {', '.join(unknown)}", "code": "unknown_fields", "fields": unknown}), 400
    user = g.current_user
    goal = query_one("SELECT * FROM goals WHERE id = %s", (goal_id,))
    if not goal:
        return jsonify({"error": "Goal not found", "code": "not_found"}), 404
    if not can_access_entity(user, "goal", goal_id):
        return jsonify({"error": "Forbidden: record is outside your assigned scope", "code": "forbidden_scope"}), 403
    if data.get("period_id") is not None:
        try:
            target_period = _v_period(data["period_id"], {})
        except ValidationError as exc:
            return jsonify({"error": f"period_id {exc}", "code": "validation_error"}), 400
    else:
        nxt = query_one(
            """
            SELECT p.id FROM goal_periods p, goal_periods cur
            WHERE cur.id = %s AND p.starts_on > cur.starts_on
            ORDER BY p.starts_on, p.id LIMIT 1
            """,
            (goal["period_id"],),
        )
        if not nxt:
            return jsonify({"error": "No later goal period exists; create the next period first", "code": "no_next_period"}), 422
        target_period = int(nxt["id"])
    if target_period == goal["period_id"]:
        return jsonify({"error": "Choose a different period to copy into", "code": "validation_error"}), 400
    parent_id = goal.get("parent_goal_id")
    if parent_id is not None:
        parent = query_one("SELECT period_id FROM goals WHERE id = %s", (parent_id,))
        if not parent or parent["period_id"] != target_period:
            parent_id = None
    if goal["visibility"] == "company" and parent_id is None and not is_superadmin_user(user):
        return jsonify({"error": "Only Super Admin can create top-level company goals", "code": "forbidden"}), 403
    include_krs = data.get("include_key_results", True)
    if not isinstance(include_krs, bool):
        return jsonify({"error": "include_key_results must be true or false", "code": "validation_error"}), 400

    with db_cursor(commit=True) as cur:
        cur.execute(
            """
            INSERT INTO goals (period_id, parent_goal_id, category, title, description, owner_user_id, department_id, visibility, status, created_by)
            VALUES (%s, %s, %s, %s, %s, %s, %s, %s, 'active', %s)
            RETURNING *
            """,
            (target_period, parent_id, goal["category"], goal["title"], goal.get("description") or "", goal["owner_user_id"], goal["department_id"], goal["visibility"], user["id"]),
        )
        new_goal = cur.fetchone()
        copied = 0
        if include_krs:
            cur.execute(
                """
                INSERT INTO goal_key_results
                    (goal_id, title, metric_key, metric_params, unit, direction, baseline_value, target_value, weight, owner_user_id)
                SELECT %s, title, metric_key, metric_params, unit, direction, baseline_value, target_value, weight, owner_user_id
                FROM goal_key_results WHERE goal_id = %s AND archived_at IS NULL
                ORDER BY id
                """,
                (new_goal["id"], goal_id),
            )
            copied = cur.rowcount or 0
        log_audit("goal_copied", "goal", new_goal["id"], new_data={"from_goal_id": goal_id, "period_id": target_period, "key_results": copied}, cur=cur)
    return jsonify({"ok": True, "goal": jsonable(new_goal), "key_results_copied": copied}), 201


@goals_bp.route("/goals/api/key-results/<int:kr_id>", methods=["GET"])
@require_module("goals", "view")
@require_quick_wins
def api_get_key_result(kr_id: int):
    kr = query_one("SELECT * FROM goal_key_results WHERE id = %s", (kr_id,))
    if not kr:
        return jsonify({"error": "Key Result not found", "code": "not_found"}), 404
    if not can_access_entity(g.current_user, "key_result", kr_id):
        return jsonify({"error": "Forbidden: record is outside your assigned scope", "code": "forbidden_scope"}), 403
    labels: dict[str, str] = {}
    meta = METRIC_REGISTRY.get(kr["metric_key"])
    if meta:
        labels["metric_key"] = f"{meta['label']} ({kr['metric_key']})"
    if kr.get("owner_user_id"):
        u = query_one("SELECT full_name FROM users WHERE id = %s", (kr["owner_user_id"],))
        if u:
            labels["owner_user_id"] = u["full_name"]
    return jsonify({
        "ok": True,
        "key_result": _kr_payload(kr),
        "editable_fields": editable_fields(KR_SPEC, kr, kr_id, g.current_user),
        "options": {
            "metric_key": [{"value": k, "label": f"{m['label']} ({k})"} for k, m in METRIC_REGISTRY.items()],
            "owner_user_id": _active_staff_options(),
        },
        "labels": labels,
        "target_history": _target_history(kr_id),
        "history": field_history("key_result", kr_id),
    })


@goals_bp.route("/goals/api/key-results/<int:kr_id>", methods=["PATCH"])
@require_module("goals", "edit")
@require_quick_wins
def api_update_key_result(kr_id: int):
    try:
        body, status = patch_entity(KR_SPEC, kr_id, get_json_object(), g.current_user)
    except EditError as exc:
        return exc.response()
    if status == 200 and "target_value" in body.get("changed", []):
        body["target_history"] = _target_history(kr_id)
    return jsonify(body), status


@goals_bp.route("/goals/api/key-results/<int:kr_id>/archive", methods=["POST"])
@require_module("goals", "edit")
@require_quick_wins
def api_archive_key_result(kr_id: int):
    try:
        body, status = set_archived(KR_SPEC, kr_id, g.current_user, archive=True, data=get_json_object())
    except EditError as exc:
        return exc.response()
    return jsonify(body), status


@goals_bp.route("/goals/api/key-results/<int:kr_id>/restore", methods=["POST"])
@require_module("goals", "edit")
@require_quick_wins
def api_restore_key_result(kr_id: int):
    try:
        body, status = set_archived(KR_SPEC, kr_id, g.current_user, archive=False, data=get_json_object())
    except EditError as exc:
        return exc.response()
    return jsonify(body), status
