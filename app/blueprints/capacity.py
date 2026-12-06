"""Team & Capacity blueprint: 4-week heatmap and smart editor assignment suggestions."""
from __future__ import annotations

from datetime import date, timedelta
from decimal import Decimal, InvalidOperation

from flask import Blueprint, g, jsonify, render_template, request

from app.audit import log_audit
from app.db import db_cursor, query_all, query_one
from app.rbac import require_module
from app.utils import d2, today_dhaka

capacity_bp = Blueprint("capacity", __name__)


def _four_week_starts() -> list[date]:
    today = today_dhaka()
    monday = today - timedelta(days=today.weekday())
    return [monday + timedelta(weeks=i) for i in range(4)]


@capacity_bp.route("/capacity")
@require_module("capacity", "view")
def capacity_view():
    weeks = _four_week_starts()
    editors = query_all(
        """
        SELECT e.id, e.employee_code, e.full_name, e.weekly_capacity_hours, e.skill_tags, e.employment_type
        FROM employees e
        JOIN users u ON u.id = e.user_id
        JOIN designations d ON d.id = u.designation_id
        WHERE e.status = 'active' AND d.code IN ('editor', 'pm')
        ORDER BY e.full_name
        """
    )
    allocs = query_all(
        """
        SELECT employee_id, week_start, COALESCE(SUM(allocated_hours), 0) AS hours
        FROM assignments
        WHERE status = 'active' AND week_start >= %s AND week_start <= %s
        GROUP BY employee_id, week_start
        """,
        (weeks[0], weeks[-1]),
    )
    alloc_map = {(a["employee_id"], a["week_start"]): float(a["hours"]) for a in allocs}

    heatmap = []
    for ed in editors:
        cap = float(ed["weekly_capacity_hours"] or 40)
        row_weeks = []
        for w in weeks:
            used = alloc_map.get((ed["id"], w), 0.0)
            pct = round((used / cap) * 100, 1) if cap > 0 else 0.0
            band = "overloaded" if pct > 100 else ("healthy" if pct >= 50 else "idle")
            row_weeks.append({"week": w.isoformat(), "used": used, "cap": cap, "free": max(0.0, cap - used), "pct": pct, "band": band})
        heatmap.append({"editor": ed, "weeks": row_weeks})

    unassigned = query_all(
        """
        SELECT d.id, d.title, d.estimated_hours, p.title AS project_title
        FROM deliverables d
        JOIN projects p ON p.id = d.project_id
        WHERE d.stage <> 'final_delivery'
        ORDER BY d.due_at ASC
        LIMIT 300
        """
    )
    return render_template("capacity.html", weeks=weeks, heatmap=heatmap, deliverables=unassigned)


@capacity_bp.route("/capacity/api/suggest", methods=["GET"])
@require_module("capacity", "view")
def api_suggest_editors():
    skill = (request.args.get("skill") or "").strip().lower()
    week_str = request.args.get("week_start") or _four_week_starts()[0].isoformat()
    try:
        week = date.fromisoformat(week_str)
    except ValueError:
        return jsonify({"error": "Invalid week_start format; expected YYYY-MM-DD"}), 400

    editors = query_all(
        """
        SELECT e.id, e.full_name, e.weekly_capacity_hours, e.skill_tags,
               COALESCE((SELECT SUM(a.allocated_hours) FROM assignments a WHERE a.employee_id = e.id AND a.week_start = %s AND a.status = 'active'), 0) AS allocated
        FROM employees e
        JOIN users u ON u.id = e.user_id
        JOIN designations d ON d.id = u.designation_id
        WHERE e.status = 'active' AND d.code = 'editor'
        """,
        (week,),
    )
    suggestions = []
    for ed in editors:
        cap = float(ed["weekly_capacity_hours"] or 40)
        used = float(ed["allocated"] or 0)
        free = round(cap - used, 2)
        tags = [t.lower() for t in (ed["skill_tags"] or [])]
        skill_match = bool(skill and skill in tags)
        suggestions.append(
            {
                "employee_id": ed["id"],
                "full_name": ed["full_name"],
                "free_hours": free,
                "skill_tags": ed["skill_tags"],
                "skill_match": skill_match,
            }
        )
    suggestions.sort(key=lambda s: (s["skill_match"], s["free_hours"]), reverse=True)
    return jsonify({"week_start": week.isoformat(), "suggestions": suggestions})


@capacity_bp.route("/capacity/api/assign", methods=["POST"])
@require_module("capacity", "edit")
def api_assign_editor():
    data = request.get_json(silent=True) or {}
    try:
        deliv_id = int(data.get("deliverable_id"))
        emp_id = int(data.get("employee_id"))
        raw_week = data.get("week_start")
        week_dt = date.fromisoformat(str(raw_week)) if raw_week else _four_week_starts()[0]
    except (TypeError, ValueError):
        return jsonify({"error": "deliverable_id, employee_id (integers) and week_start (YYYY-MM-DD) are required"}), 400
    week_start = week_dt - timedelta(days=week_dt.weekday())
    emp = query_one("SELECT id, status FROM employees WHERE id = %s", (emp_id,))
    if not emp or emp["status"] != "active":
        return jsonify({"error": "Employee not found or inactive"}), 404

    with db_cursor(commit=True) as cur:
        cur.execute("SELECT * FROM deliverables WHERE id = %s FOR UPDATE", (deliv_id,))
        deliv = cur.fetchone()
        if not deliv:
            return jsonify({"error": "Deliverable not found"}), 404
        try:
            hours = d2(data.get("allocated_hours") or deliv["estimated_hours"] or 10)
        except (InvalidOperation, ValueError, TypeError):
            return jsonify({"error": "allocated_hours must be numeric"}), 400
        if hours <= 0 or hours > Decimal("168"):
            return jsonify({"error": "allocated_hours must be between 0 and 168"}), 400
        cur.execute("UPDATE assignments SET status = 'reassigned' WHERE deliverable_id = %s AND status = 'active'", (deliv_id,))
        cur.execute("UPDATE deliverables SET assigned_editor_id = %s, updated_at = (NOW() AT TIME ZONE 'UTC') WHERE id = %s", (emp_id, deliv_id))
        cur.execute(
            """
            INSERT INTO assignments (deliverable_id, employee_id, week_start, allocated_hours, assigned_by)
            VALUES (%s, %s, %s, %s, %s)
            RETURNING *
            """,
            (deliv_id, emp_id, week_start, hours, g.current_user["id"]),
        )
        asgn = cur.fetchone()
        log_audit("editor_assigned", "deliverable", deliv_id, old_data={"assigned_editor_id": deliv.get("assigned_editor_id")}, new_data={"employee_id": emp_id, "hours": str(hours), "week_start": week_start.isoformat()}, cur=cur)
    return jsonify({"ok": True, "assignment": asgn}), 201
