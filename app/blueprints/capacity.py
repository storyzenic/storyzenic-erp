"""Team & Capacity blueprint: 4-week heatmap and smart editor assignment suggestions."""
from __future__ import annotations

from datetime import date, datetime, time, timedelta
from decimal import Decimal, InvalidOperation
from typing import Any

from flask import Blueprint, g, jsonify, render_template, request

from app.audit import log_audit, push_notification
from app.board_v3 import load_board_reference_data
from app.db import db_cursor, query_all, query_one
from app.rbac import require_module
from app.safe_input import bounded_int, clean_text
from app.utils import DHAKA_TZ, d2, get_json_object, today_dhaka, utc_now
from app.work_service import add_working_days, auto_stop_employee_timer, is_working_day, load_holiday_dates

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
    v3_refs = load_board_reference_data()
    return render_template("capacity.html", weeks=weeks, heatmap=heatmap, deliverables=unassigned, **v3_refs)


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


# ---------------------------------------------------------------------------
# ERP v3 Phase 1: Workload (replaces Team & Capacity heatmap data source, spec 06 §6.6)
# ---------------------------------------------------------------------------

def _workload_band(load_min: float, cap_min: float) -> tuple[float, str]:
    if cap_min <= 0:
        return (100.0, "overloaded") if load_min > 0 else (0.0, "off")
    pct = round((load_min / cap_min) * 100.0, 1)
    if pct < 50.0:
        return pct, "under"
    if pct <= 90.0:
        return pct, "healthy"
    if pct <= 110.0:
        return pct, "warn"
    return pct, "overloaded"


@capacity_bp.route("/capacity/api/v3/workload", methods=["GET"])
@require_module("capacity", "view")
def api_v3_workload():
    mode = (request.args.get("mode") or "2w").strip().lower()
    if mode not in ("2w", "8w"):
        return jsonify({"error": "mode must be 2w or 8w"}), 400
    today_d = today_dhaka()
    try:
        start_d = date.fromisoformat(request.args["start"].strip()[:10]) if request.args.get("start") else today_d
    except ValueError:
        return jsonify({"error": "Invalid start date; expected YYYY-MM-DD"}), 400

    if mode == "8w":
        grid_start = start_d - timedelta(days=start_d.weekday())
        grid_end = grid_start + timedelta(days=55)
    else:
        grid_start = start_d
        grid_end = start_d + timedelta(days=13)

    fw_start = today_d
    fw_end = today_d + timedelta(days=27)
    calc_start = min(grid_start, fw_start, today_d)
    calc_end = max(grid_end, fw_end)

    holidays = load_holiday_dates()
    people = query_all(
        """
        SELECT DISTINCT e.id, e.employee_code, e.full_name, e.department, e.employment_type,
               e.weekly_capacity_hours, e.skill_tags, e.user_id,
               r.code AS role_code
        FROM employees e
        JOIN users u ON u.id = e.user_id
        JOIN designations d ON d.id = u.designation_id
        LEFT JOIN roles r ON r.id = u.role_id
        WHERE e.status = 'active'
          AND (d.code IN ('editor', 'pm') OR r.code IN ('editor', 'project_manager'))
        ORDER BY e.department, e.full_name
        """
    )
    emp_ids = [int(p["id"]) for p in people]

    cap_rules: dict[tuple[int, int], list[tuple[date, int]]] = {}
    overrides: dict[tuple[int, date], int] = {}
    leaves: dict[int, set[date]] = {eid: set() for eid in emp_ids}
    meeting_min_by_emp_day: dict[tuple[int, date], float] = {}

    if emp_ids:
        for cr in query_all(
            """
            SELECT employee_id, weekday, minutes, effective_from
            FROM employee_capacity
            WHERE employee_id = ANY(%s)
            ORDER BY employee_id, weekday, effective_from DESC
            """,
            (emp_ids,),
        ):
            cap_rules.setdefault((int(cr["employee_id"]), int(cr["weekday"])), []).append((cr["effective_from"], int(cr["minutes"])))

        for ov in query_all(
            """
            SELECT employee_id, on_date, minutes
            FROM capacity_overrides
            WHERE employee_id = ANY(%s) AND on_date BETWEEN %s AND %s
            """,
            (emp_ids, calc_start, calc_end),
        ):
            overrides[(int(ov["employee_id"]), ov["on_date"])] = int(ov["minutes"])

        for lv in query_all(
            """
            SELECT employee_id, leave_date
            FROM leave_requests
            WHERE employee_id = ANY(%s) AND status = 'approved' AND leave_date BETWEEN %s AND %s
            """,
            (emp_ids, calc_start, calc_end),
        ):
            leaves[int(lv["employee_id"])].add(lv["leave_date"])

        win_start_utc = datetime.combine(calc_start, time.min, tzinfo=DHAKA_TZ)
        win_end_utc = datetime.combine(calc_end + timedelta(days=1), time.min, tzinfo=DHAKA_TZ)
        emp_id_set = set(emp_ids)
        for ev in query_all(
            """
            SELECT start_at, end_at, all_day, attendee_ids
            FROM calendar_events
            WHERE start_at < %s AND end_at > %s
              AND category <> 'payment_milestone'
              AND jsonb_array_length(attendee_ids) > 0
            """,
            (win_end_utc, win_start_utc),
        ):
            atts = [int(a) for a in (ev.get("attendee_ids") or []) if str(a).isdigit() and int(a) in emp_id_set]
            if not atts:
                continue
            ev_s = ev["start_at"].astimezone(DHAKA_TZ)
            ev_e = ev["end_at"].astimezone(DHAKA_TZ)
            cur_day = max(calc_start, ev_s.date())
            last_day = min(calc_end, ev_e.date())
            while cur_day <= last_day:
                if ev.get("all_day"):
                    ov_min = 480.0
                else:
                    d_s = max(ev_s, datetime.combine(cur_day, time.min, tzinfo=DHAKA_TZ))
                    d_e = min(ev_e, datetime.combine(cur_day + timedelta(days=1), time.min, tzinfo=DHAKA_TZ))
                    ov_min = max(0.0, (d_e - d_s).total_seconds() / 60.0)
                if ov_min > 0:
                    for eid in atts:
                        meeting_min_by_emp_day[(eid, cur_day)] = meeting_min_by_emp_day.get((eid, cur_day), 0.0) + ov_min
                cur_day += timedelta(days=1)

        from app.scheduling_service import get_employee_meeting_minutes_by_day

        for (eid, m_day), m_mins in get_employee_meeting_minutes_by_day(emp_ids, calc_start, calc_end).items():
            meeting_min_by_emp_day[(eid, m_day)] = meeting_min_by_emp_day.get((eid, m_day), 0.0) + m_mins

    def _day_capacity_minutes(emp: dict[str, Any], d: date) -> int:
        eid = int(emp["id"])
        if d.weekday() == 4 or d in holidays or d in leaves.get(eid, set()):
            return 0
        if (eid, d) in overrides:
            base = overrides[(eid, d)]
        else:
            base = None
            for eff_d, mins in cap_rules.get((eid, d.weekday()), []):
                if eff_d <= d:
                    base = mins
                    break
            if base is None:
                base = max(0, min(1440, round((float(emp.get("weekly_capacity_hours") or 40.0) * 60.0) / 6.0)))
        mtg = meeting_min_by_emp_day.get((eid, d), 0.0)
        return max(0, int(round(base - mtg)))

    # Open deliverables, subtasks & internal tasks for load
    open_delivs = query_all(
        """
        SELECT d.id, d.title, d.seq, d.status, d.stage, d.priority, d.assigned_editor_id,
               d.estimated_hours, d.start_on, d.due_at, d.work_type_key,
               c.company_name, c.task_prefix, p.title AS project_title
        FROM deliverables d
        JOIN clients c ON c.id = d.client_id
        JOIN projects p ON p.id = d.project_id
        WHERE d.status NOT IN ('completed', 'rejected')
          AND d.stage <> 'final_delivery'
        ORDER BY d.due_at ASC NULLS LAST, d.id ASC
        """
    )
    open_subtasks = query_all(
        """
        SELECT ds.id, ds.deliverable_id, ds.internal_task_id, ds.title, ds.assignee_employee_id,
               ds.due_on, ds.estimate_minutes, d.start_on AS parent_start_on, d.due_at AS parent_due_at
        FROM deliverable_subtasks ds
        LEFT JOIN deliverables d ON d.id = ds.deliverable_id
        WHERE ds.status NOT IN ('done', 'cancelled')
          AND ds.assignee_employee_id IS NOT NULL
          AND COALESCE(ds.estimate_minutes, 0) > 0
          AND (ds.deliverable_id IS NULL OR d.status NOT IN ('completed', 'rejected'))
        """
    )
    open_itasks = query_all(
        """
        SELECT id, title, assignee_employee_id, start_on, due_on, estimate_minutes, priority
        FROM internal_tasks
        WHERE status NOT IN ('done', 'cancelled')
          AND assignee_employee_id IS NOT NULL
          AND COALESCE(estimate_minutes, 0) > 0
        """
    )

    now_utc = utc_now()
    deliv_tracked_min: dict[int, float] = {}
    for tr in query_all(
        """
        SELECT deliverable_id,
               COALESCE(SUM(duration_seconds) FILTER (WHERE ended_at IS NOT NULL), 0) AS sec
        FROM time_entries
        WHERE deliverable_id IS NOT NULL AND status = 'active'
        GROUP BY deliverable_id
        """
    ):
        deliv_tracked_min[int(tr["deliverable_id"])] = float(tr["sec"] or 0) / 60.0
    for tr in query_all(
        "SELECT deliverable_id, started_at FROM time_entries WHERE deliverable_id IS NOT NULL AND ended_at IS NULL AND status = 'active'"
    ):
        did = int(tr["deliverable_id"])
        deliv_tracked_min[did] = deliv_tracked_min.get(did, 0.0) + max(0.0, (now_utc - tr["started_at"]).total_seconds() / 60.0)

    sub_tracked_min: dict[int, float] = {}
    for tr in query_all(
        """
        SELECT subtask_id,
               COALESCE(SUM(duration_seconds) FILTER (WHERE ended_at IS NOT NULL), 0) AS sec
        FROM time_entries
        WHERE subtask_id IS NOT NULL AND status = 'active'
        GROUP BY subtask_id
        """
    ):
        sub_tracked_min[int(tr["subtask_id"])] = float(tr["sec"] or 0) / 60.0

    it_tracked_min: dict[int, float] = {}
    for tr in query_all(
        """
        SELECT internal_task_id,
               COALESCE(SUM(duration_seconds) FILTER (WHERE ended_at IS NOT NULL), 0) AS sec
        FROM time_entries
        WHERE internal_task_id IS NOT NULL AND status = 'active'
        GROUP BY internal_task_id
        """
    ):
        it_tracked_min[int(tr["internal_task_id"])] = float(tr["sec"] or 0) / 60.0

    load_min_by_emp_day: dict[tuple[int, date], float] = {}
    day_tasks_by_emp_day: dict[tuple[int, date], list[dict[str, Any]]] = {}
    next_working_today = add_working_days(today_d, 0, holidays)

    def _spread_load(emp_id: int, rem_min: float, start_on: date | None, due_on: date | None, task_meta: dict[str, Any]) -> None:
        if rem_min <= 0:
            return
        s_d = max(today_d, start_on or today_d)
        e_d = due_on or s_d
        if e_d < s_d:
            target_days = [next_working_today]
        else:
            target_days = []
            cd = s_d
            while cd <= e_d and len(target_days) < 365:
                if is_working_day(cd, holidays):
                    target_days.append(cd)
                cd += timedelta(days=1)
            if not target_days:
                target_days = [next_working_today]
        per_day = rem_min / len(target_days)
        for td in target_days:
            if calc_start <= td <= calc_end:
                load_min_by_emp_day[(emp_id, td)] = load_min_by_emp_day.get((emp_id, td), 0.0) + per_day
                day_tasks_by_emp_day.setdefault((emp_id, td), []).append({
                    **task_meta,
                    "allocated_hours": round(per_day / 60.0, 2),
                })

    unassigned_raw: list[dict[str, Any]] = []
    for d in open_delivs:
        did = int(d["id"])
        est_min = float(d.get("estimated_hours") or 0) * 60.0
        tracked = deliv_tracked_min.get(did, 0.0)
        rem_min = max(0.25 * est_min, est_min - tracked) if est_min > 0 else 0.0
        due_d = d["due_at"].astimezone(DHAKA_TZ).date() if isinstance(d.get("due_at"), datetime) else None
        tcode = f"{d.get('task_prefix') or 'TASK'} #{d['seq']}" if d.get("seq") else f"#{did}"
        if d.get("assigned_editor_id"):
            _spread_load(
                int(d["assigned_editor_id"]),
                rem_min,
                d.get("start_on"),
                due_d,
                {
                    "kind": "deliverable",
                    "id": did,
                    "task_code": tcode,
                    "title": d["title"],
                    "company_name": d.get("company_name") or "",
                    "status": d.get("status") or "to_do",
                    "due_on": due_d.isoformat() if due_d else None,
                    "remaining_hours": round(rem_min / 60.0, 2),
                },
            )
        else:
            unassigned_raw.append({
                "kind": "deliverable",
                "id": did,
                "task_code": tcode,
                "title": d["title"],
                "company_name": d.get("company_name") or "",
                "project_title": d.get("project_title") or "",
                "work_type_key": d.get("work_type_key") or "long_form",
                "priority": int(d.get("priority") or 3),
                "estimated_hours": float(d.get("estimated_hours") or 0),
                "due_at": d["due_at"].isoformat() if isinstance(d.get("due_at"), datetime) else None,
                "due_on": due_d.isoformat() if due_d else None,
            })

    for s in open_subtasks:
        sid = int(s["id"])
        est_min = float(s["estimate_minutes"] or 0)
        rem_min = max(0.25 * est_min, est_min - sub_tracked_min.get(sid, 0.0))
        due_d = s.get("due_on") or (s["parent_due_at"].astimezone(DHAKA_TZ).date() if isinstance(s.get("parent_due_at"), datetime) else None)
        _spread_load(
            int(s["assignee_employee_id"]),
            rem_min,
            s.get("parent_start_on"),
            due_d,
            {
                "kind": "subtask",
                "id": sid,
                "deliverable_id": s.get("deliverable_id"),
                "title": s["title"],
                "due_on": due_d.isoformat() if due_d else None,
                "remaining_hours": round(rem_min / 60.0, 2),
            },
        )

    for it in open_itasks:
        iid = int(it["id"])
        est_min = float(it["estimate_minutes"] or 0)
        rem_min = max(0.25 * est_min, est_min - it_tracked_min.get(iid, 0.0))
        _spread_load(
            int(it["assignee_employee_id"]),
            rem_min,
            it.get("start_on"),
            it.get("due_on"),
            {
                "kind": "internal_task",
                "id": iid,
                "title": it["title"],
                "due_on": it["due_on"].isoformat() if it.get("due_on") else None,
                "remaining_hours": round(rem_min / 60.0, 2),
            },
        )

    # Tracked this week per employee
    cur_monday = today_d - timedelta(days=today_d.weekday())
    cur_sunday = cur_monday + timedelta(days=6)
    tracked_week_map: dict[int, float] = {}
    if emp_ids:
        for tr in query_all(
            """
            SELECT employee_id,
                   COALESCE(SUM(duration_seconds) FILTER (WHERE ended_at IS NOT NULL), 0) AS sec
            FROM time_entries
            WHERE employee_id = ANY(%s) AND status = 'active'
              AND (started_at AT TIME ZONE 'Asia/Dhaka')::date BETWEEN %s AND %s
            GROUP BY employee_id
            """,
            (emp_ids, cur_monday, cur_sunday),
        ):
            tracked_week_map[int(tr["employee_id"])] = round(float(tr["sec"] or 0) / 3600.0, 2)

    # Columns for requested mode
    columns: list[dict[str, Any]] = []
    if mode == "2w":
        d = grid_start
        while d <= grid_end:
            if d.weekday() != 4:
                columns.append({
                    "key": d.isoformat(),
                    "date": d.isoformat(),
                    "label": d.strftime("%a %d"),
                    "is_holiday": d in holidays,
                })
            d += timedelta(days=1)
    else:
        for w_idx in range(8):
            ws = grid_start + timedelta(weeks=w_idx)
            we = ws + timedelta(days=6)
            columns.append({
                "key": ws.isoformat(),
                "start": ws.isoformat(),
                "end": we.isoformat(),
                "label": f"Wk {ws.strftime('%b %d')}",
            })

    rows: list[dict[str, Any]] = []
    free_2w_by_emp: dict[int, float] = {}
    total_4w_free_min = 0.0

    for emp in people:
        eid = int(emp["id"])
        cells: list[dict[str, Any]] = []
        if mode == "2w":
            for col in columns:
                cd = date.fromisoformat(col["date"])
                cap_m = float(_day_capacity_minutes(emp, cd))
                load_m = load_min_by_emp_day.get((eid, cd), 0.0)
                pct, band = _workload_band(load_m, cap_m)
                cells.append({
                    "key": col["key"],
                    "capacity_minutes": int(round(cap_m)),
                    "load_minutes": int(round(load_m)),
                    "capacity_hours": round(cap_m / 60.0, 2),
                    "load_hours": round(load_m / 60.0, 2),
                    "pct": pct,
                    "band": band,
                    "tasks": day_tasks_by_emp_day.get((eid, cd), []),
                })
        else:
            for col in columns:
                ws = date.fromisoformat(col["start"])
                cap_m = 0.0
                load_m = 0.0
                wk_tasks: list[dict[str, Any]] = []
                seen_keys: set[tuple[str, int]] = set()
                for i in range(7):
                    cd = ws + timedelta(days=i)
                    cap_m += float(_day_capacity_minutes(emp, cd))
                    load_m += load_min_by_emp_day.get((eid, cd), 0.0)
                    for t in day_tasks_by_emp_day.get((eid, cd), []):
                        tk = (t["kind"], t["id"])
                        if tk not in seen_keys:
                            seen_keys.add(tk)
                            wk_tasks.append(t)
                pct, band = _workload_band(load_m, cap_m)
                cells.append({
                    "key": col["key"],
                    "capacity_minutes": int(round(cap_m)),
                    "load_minutes": int(round(load_m)),
                    "capacity_hours": round(cap_m / 60.0, 2),
                    "load_hours": round(load_m / 60.0, 2),
                    "pct": pct,
                    "band": band,
                    "tasks": wk_tasks,
                })

        # 2-week free capacity (for unassigned suggestions) & 4-week free capacity
        cap_2w = 0.0
        load_2w = 0.0
        for i in range(14):
            cd = today_d + timedelta(days=i)
            cap_2w += float(_day_capacity_minutes(emp, cd))
            load_2w += load_min_by_emp_day.get((eid, cd), 0.0)
        free_2w_by_emp[eid] = round(max(0.0, cap_2w - load_2w) / 60.0, 2)

        cap_4w = 0.0
        load_4w = 0.0
        est_this_week = 0.0
        for i in range(28):
            cd = fw_start + timedelta(days=i)
            cap_4w += float(_day_capacity_minutes(emp, cd))
            load_4w += load_min_by_emp_day.get((eid, cd), 0.0)
        total_4w_free_min += max(0.0, cap_4w - load_4w)
        for i in range(7):
            cd = cur_monday + timedelta(days=i)
            est_this_week += load_min_by_emp_day.get((eid, cd), 0.0)

        rows.append({
            "employee_id": eid,
            "employee_code": emp.get("employee_code"),
            "full_name": emp["full_name"],
            "department": emp.get("department") or "Production",
            "employment_type": emp.get("employment_type") or "full_time",
            "weekly_capacity_hours": float(emp.get("weekly_capacity_hours") or 40.0),
            "skill_tags": emp.get("skill_tags") or [],
            "tracked_this_week_hours": tracked_week_map.get(eid, 0.0),
            "estimated_this_week_hours": round(est_this_week / 60.0, 2),
            "free_2w_hours": free_2w_by_emp[eid],
            "cells": cells,
        })

    # Suggest person for each unassigned task
    unassigned_tray: list[dict[str, Any]] = []
    for item in unassigned_raw:
        wt_key = item["work_type_key"].lower()
        best = None
        for emp in people:
            eid = int(emp["id"])
            tags = [str(t).lower() for t in (emp.get("skill_tags") or [])]
            match = wt_key in tags
            score = (1 if match else 0, free_2w_by_emp.get(eid, 0.0))
            if best is None or score > best[0]:
                best = (score, {
                    "employee_id": eid,
                    "full_name": emp["full_name"],
                    "free_hours": free_2w_by_emp.get(eid, 0.0),
                    "skill_match": match,
                })
        unassigned_tray.append({**item, "suggested_employee": best[1] if best else None})

    lf_wt = query_one("SELECT default_estimate_minutes FROM work_types WHERE key = 'long_form'")
    lf_hours = float(lf_wt["default_estimate_minutes"] or 720) / 60.0 if lf_wt else 12.0
    free_4w_hours = round(total_4w_free_min / 60.0, 1)
    lf_count = int(free_4w_hours // lf_hours) if lf_hours > 0 else 0

    return jsonify({
        "ok": True,
        "mode": mode,
        "start": grid_start.isoformat(),
        "end": grid_end.isoformat(),
        "columns": columns,
        "rows": rows,
        "unassigned_tray": unassigned_tray,
        "four_week_summary": {
            "free_hours": free_4w_hours,
            "long_form_estimate_hours": lf_hours,
            "long_form_videos": lf_count,
            "text": f"Free capacity next 4 weeks: {free_4w_hours} h, about {lf_count} long form videos",
        },
    })


@capacity_bp.route("/capacity/api/v3/workload/reassign", methods=["POST"])
@require_module("capacity", "edit")
def api_v3_workload_reassign():
    data = get_json_object()
    kind = (data.get("kind") or "deliverable").strip().lower()
    if kind not in ("deliverable", "internal_task"):
        return jsonify({"error": "kind must be deliverable or internal_task"}), 400
    raw_id = data.get("id") or data.get("deliverable_id")
    item_id = bounded_int(raw_id, 1, 10_000_000)
    raw_emp = data.get("employee_id")
    new_emp_id = bounded_int(raw_emp, 1, 10_000_000) if raw_emp not in (None, "", 0) else None
    reason = clean_text(data.get("reason") or "", 500, keep_newlines=False)

    new_emp = None
    if new_emp_id is not None:
        new_emp = query_one("SELECT id, full_name, user_id, status FROM employees WHERE id = %s AND status = 'active'", (new_emp_id,))
        if not new_emp:
            return jsonify({"error": "Employee not found or inactive"}), 404

    stopped_timer_id = None
    with db_cursor(commit=True) as cur:
        if kind == "deliverable":
            cur.execute("SELECT * FROM deliverables WHERE id = %s FOR UPDATE", (item_id,))
            row = cur.fetchone()
            if not row:
                return jsonify({"error": "Deliverable not found"}), 404
            old_emp_id = row.get("assigned_editor_id")
            if old_emp_id and old_emp_id != new_emp_id:
                stopped = auto_stop_employee_timer(cur, int(old_emp_id), g.current_user["id"], deliverable_id=item_id, auto_stopped=True, reason="workload_reassigned")
                if stopped:
                    stopped_timer_id = int(stopped["id"])
            cur.execute("UPDATE deliverables SET assigned_editor_id = %s, updated_at = NOW() WHERE id = %s RETURNING *", (new_emp_id, item_id))
            updated = cur.fetchone()
        else:
            cur.execute("SELECT * FROM internal_tasks WHERE id = %s FOR UPDATE", (item_id,))
            row = cur.fetchone()
            if not row:
                return jsonify({"error": "Internal task not found"}), 404
            old_emp_id = row.get("assignee_employee_id")
            if old_emp_id and old_emp_id != new_emp_id:
                cur.execute(
                    "SELECT id, started_at FROM time_entries WHERE employee_id = %s AND internal_task_id = %s AND ended_at IS NULL AND status = 'active' FOR UPDATE",
                    (old_emp_id, item_id),
                )
                tr = cur.fetchone()
                if tr:
                    stopped = auto_stop_employee_timer(cur, int(old_emp_id), g.current_user["id"], auto_stopped=True, reason="workload_reassigned")
                    if stopped:
                        stopped_timer_id = int(stopped["id"])
            cur.execute("UPDATE internal_tasks SET assignee_employee_id = %s, updated_at = NOW() WHERE id = %s RETURNING *", (new_emp_id, item_id))
            updated = cur.fetchone()

        log_audit(
            "workload_reassigned",
            kind,
            item_id,
            old_data={"employee_id": old_emp_id},
            new_data={"employee_id": new_emp_id, "stopped_timer_id": stopped_timer_id, "reason": reason or None},
            cur=cur,
        )

        if old_emp_id and old_emp_id != new_emp_id:
            cur.execute("SELECT user_id FROM employees WHERE id = %s", (old_emp_id,))
            old_emp = cur.fetchone()
            if old_emp and old_emp.get("user_id"):
                push_notification(
                    title=f"Reassigned: {row['title']}",
                    body="This task has been reassigned from you.",
                    link="/production",
                    severity="info",
                    user_id=old_emp["user_id"],
                    commit=False,
                )
        if new_emp and new_emp.get("user_id") and new_emp_id != old_emp_id:
            push_notification(
                title=f"Assigned to you: {row['title']}",
                body=f"{g.current_user['full_name']} assigned this task to you.",
                link="/production",
                severity="info",
                user_id=new_emp["user_id"],
                commit=False,
            )

    return jsonify({"ok": True, "item": updated, "stopped_timer_id": stopped_timer_id}), 200


@capacity_bp.route("/capacity/api/v3/workload/reschedule", methods=["POST"])
@require_module("capacity", "edit")
def api_v3_workload_reschedule():
    data = get_json_object()
    kind = (data.get("kind") or "deliverable").strip().lower()
    if kind not in ("deliverable", "internal_task"):
        return jsonify({"error": "kind must be deliverable or internal_task"}), 400
    raw_id = data.get("id") or data.get("deliverable_id")
    item_id = bounded_int(raw_id, 1, 10_000_000)
    reason = clean_text(data.get("reason") or "", 500, keep_newlines=False)

    try:
        start_on = date.fromisoformat(str(data["start_on"])[:10]) if data.get("start_on") else None
        raw_due = data.get("due_on") or data.get("due_at")
        due_d = date.fromisoformat(str(raw_due)[:10]) if raw_due else None
    except ValueError:
        return jsonify({"error": "Dates must be YYYY-MM-DD"}), 400

    with db_cursor(commit=True) as cur:
        if kind == "deliverable":
            cur.execute("SELECT * FROM deliverables WHERE id = %s FOR UPDATE", (item_id,))
            row = cur.fetchone()
            if not row:
                return jsonify({"error": "Deliverable not found"}), 404
            is_delivered = row.get("status") in ("delivered", "client_feedback", "completed") or row.get("delivered_at") is not None
            if is_delivered and len(reason) < 5:
                return jsonify({"error": "A reason (5+ chars) is required to reschedule a delivered deliverable", "code": "reason_required"}), 400
            new_start = start_on if "start_on" in data else row.get("start_on")
            if due_d is not None:
                tod = row["due_at"].astimezone(DHAKA_TZ).time() if isinstance(row.get("due_at"), datetime) else time(18, 0)
                new_due_at = datetime.combine(due_d, tod, tzinfo=DHAKA_TZ)
            else:
                new_due_at = row["due_at"]
            cur.execute(
                "UPDATE deliverables SET start_on = %s, due_at = %s, updated_at = NOW() WHERE id = %s RETURNING *",
                (new_start, new_due_at, item_id),
            )
            updated = cur.fetchone()
            log_audit(
                "workload_rescheduled",
                "deliverable",
                item_id,
                old_data={"start_on": str(row.get("start_on")), "due_at": row["due_at"].isoformat() if row.get("due_at") else None},
                new_data={"start_on": str(new_start), "due_at": new_due_at.isoformat() if new_due_at else None, "reason": reason or None},
                cur=cur,
            )
        else:
            cur.execute("SELECT * FROM internal_tasks WHERE id = %s FOR UPDATE", (item_id,))
            row = cur.fetchone()
            if not row:
                return jsonify({"error": "Internal task not found"}), 404
            new_start = start_on if "start_on" in data else row.get("start_on")
            new_due = due_d if ("due_on" in data or "due_at" in data) else row.get("due_on")
            cur.execute(
                "UPDATE internal_tasks SET start_on = %s, due_on = %s, updated_at = NOW() WHERE id = %s RETURNING *",
                (new_start, new_due, item_id),
            )
            updated = cur.fetchone()
            log_audit(
                "workload_rescheduled",
                "internal_task",
                item_id,
                old_data={"start_on": str(row.get("start_on")), "due_on": str(row.get("due_on"))},
                new_data={"start_on": str(new_start), "due_on": str(new_due), "reason": reason or None},
                cur=cur,
            )
    return jsonify({"ok": True, "item": updated}), 200


@capacity_bp.route("/capacity/api/v3/capacity/<int:employee_id>", methods=["PATCH"])
@require_module("capacity", "edit")
def api_v3_update_employee_capacity(employee_id: int):
    emp = query_one("SELECT id, weekly_capacity_hours FROM employees WHERE id = %s", (employee_id,))
    if not emp:
        return jsonify({"error": "Employee not found"}), 404
    data = get_json_object()
    today_d = today_dhaka()

    with db_cursor(commit=True) as cur:
        if "weekly_capacity_hours" in data:
            try:
                w_hrs = d2(data["weekly_capacity_hours"])
            except (InvalidOperation, ValueError, TypeError):
                return jsonify({"error": "weekly_capacity_hours must be numeric"}), 400
            if w_hrs < Decimal("0") or w_hrs > Decimal("168"):
                return jsonify({"error": "weekly_capacity_hours must be 0..168"}), 400
            cur.execute("UPDATE employees SET weekly_capacity_hours = %s WHERE id = %s", (w_hrs, employee_id))

        if isinstance(data.get("weekday_minutes"), dict):
            eff_from = date.fromisoformat(str(data["effective_from"])[:10]) if data.get("effective_from") else today_d
            for wd_key, mins_val in data["weekday_minutes"].items():
                wd = bounded_int(wd_key, 0, 6)
                mins = bounded_int(mins_val, 0, 1440)
                cur.execute(
                    """
                    INSERT INTO employee_capacity (employee_id, weekday, minutes, effective_from, created_by)
                    VALUES (%s, %s, %s, %s, %s)
                    ON CONFLICT (employee_id, weekday, effective_from) DO UPDATE SET
                        minutes = EXCLUDED.minutes,
                        updated_at = NOW()
                    """,
                    (employee_id, wd, mins, eff_from, g.current_user["id"]),
                )

        if isinstance(data.get("override"), dict):
            ov = data["override"]
            try:
                on_date = date.fromisoformat(str(ov.get("on_date") or "")[:10])
            except ValueError:
                return jsonify({"error": "override.on_date must be YYYY-MM-DD"}), 400
            mins = bounded_int(ov.get("minutes"), 0, 1440)
            ov_reason = clean_text(ov.get("reason") or "", 500, keep_newlines=False)
            cur.execute(
                """
                INSERT INTO capacity_overrides (employee_id, on_date, minutes, reason, created_by)
                VALUES (%s, %s, %s, %s, %s)
                ON CONFLICT (employee_id, on_date) DO UPDATE SET
                    minutes = EXCLUDED.minutes,
                    reason = EXCLUDED.reason
                """,
                (employee_id, on_date, mins, ov_reason, g.current_user["id"]),
            )

        log_audit("employee_capacity_updated", "employee", employee_id, new_data=data, cur=cur)

    return jsonify({"ok": True, "employee_id": employee_id}), 200
