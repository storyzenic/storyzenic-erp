"""ERP v3 Phase 1 tests: Workload v3 capacity/load math, holidays/leave/meetings exclusions, reassign/reschedule, capacity edit & settings."""
from __future__ import annotations

from datetime import date, datetime, time, timedelta

from tests.conftest import login_as

OWNER = ("owner@storyzenic.com", "StoryZenic!2026")
PM = ("pm@storyzenic.com", "PM!2026")


def _h(csrf: str) -> dict[str, str]:
    return {"X-CSRF-Token": csrf}


def _next_non_friday_monday() -> date:
    from app.utils import today_dhaka

    base = today_dhaka() + timedelta(days=7)
    return base + timedelta(days=(7 - base.weekday()) % 7)


def test_workload_capacity_exclusions_load_spread_and_actions(app, client):
    start_d = _next_non_friday_monday()  # 2027-01-11 (Mon) .. 2027-01-24 (Sun)
    hol_d = start_d + timedelta(days=1)    # Tue 2027-01-12
    leave_d = start_d + timedelta(days=2)  # Wed 2027-01-13
    mtg_d = start_d + timedelta(days=3)    # Thu 2027-01-14
    fri_d = start_d + timedelta(days=4)    # Fri 2027-01-15

    with app.app_context():
        from app.db import db_cursor, query_one
        from app.work_service import DHAKA

        ed = query_one("SELECT id, user_id FROM employees WHERE employee_code = 'SZ-004'")
        ed_id, ed_uid = int(ed["id"]), int(ed["user_id"])
        pm_emp = query_one("SELECT id FROM employees WHERE employee_code = 'SZ-003'")
        pm_emp_id = int(pm_emp["id"])
        proj = query_one("SELECT id, client_id FROM projects ORDER BY id LIMIT 1")

        with db_cursor(commit=True) as cur:
            # Close existing open deliverables and clear window calendar fixtures so load/capacity math is deterministic
            cur.execute("UPDATE deliverables SET status = 'completed', stage = 'final_delivery' WHERE status NOT IN ('completed', 'rejected')")
            cur.execute("UPDATE internal_tasks SET status = 'done', completed_at = NOW() WHERE status NOT IN ('done', 'cancelled')")
            win_end = start_d + timedelta(days=14)
            cur.execute("DELETE FROM holidays WHERE holiday_date BETWEEN %s AND %s", (start_d, win_end))
            cur.execute("DELETE FROM leave_requests WHERE employee_id = %s AND leave_date BETWEEN %s AND %s", (ed_id, start_d, win_end))
            cur.execute("DELETE FROM capacity_overrides WHERE employee_id = %s AND on_date BETWEEN %s AND %s", (ed_id, start_d, win_end))
            cur.execute(
                "DELETE FROM calendar_events WHERE start_at < %s AND end_at > %s",
                (datetime.combine(win_end + timedelta(days=1), time.min, tzinfo=DHAKA), datetime.combine(start_d, time.min, tzinfo=DHAKA)),
            )
            # Set uniform 8h (480m) per working day (Friday = 0) for SZ-004
            for wd in range(7):
                mins = 0 if wd == 4 else 480
                cur.execute(
                    """
                    INSERT INTO employee_capacity (employee_id, weekday, minutes, effective_from)
                    VALUES (%s, %s, %s, DATE '2020-01-01')
                    ON CONFLICT (employee_id, weekday, effective_from) DO UPDATE SET minutes = EXCLUDED.minutes
                    """,
                    (ed_id, wd, mins),
                )
            cur.execute("INSERT INTO holidays (holiday_date, name, holiday_type) VALUES (%s, 'Test National Holiday', 'public') ON CONFLICT (holiday_date) DO NOTHING", (hol_d,))
            cur.execute("INSERT INTO leave_requests (employee_id, leave_date, leave_type, reason, status) VALUES (%s, %s, 'casual', 'Personal', 'approved')", (ed_id, leave_d))
            cur.execute(
                """
                INSERT INTO calendar_events (title, category, start_at, end_at, all_day, attendee_ids)
                VALUES ('Weekly Standup', 'team_standup', %s, %s, FALSE, %s::jsonb)
                """,
                (
                    datetime.combine(mtg_d, time(11, 0), tzinfo=DHAKA),
                    datetime.combine(mtg_d, time(13, 0), tzinfo=DHAKA),
                    f"[{ed_id}]",
                ),
            )
            # Deliverable spanning Mon 2027-01-11 .. Mon 2027-01-18 with 10h estimate and 2h tracked -> 8h remaining
            # Working days in [2027-01-11 .. 2027-01-18] excluding Fri (Jan 15) and hol_d (Jan 12):
            # Mon 11, Wed 13, Thu 14, Sat 16, Sun 17, Mon 18 = 6 working days -> 8h / 6 = 1.33h/day
            cur.execute(
                """
                INSERT INTO deliverables (project_id, client_id, title, stage, status, assigned_editor_id, estimated_hours, start_on, due_at, footage_received_at)
                VALUES (%s, %s, 'Workload Spread Cut', 'rough_cut', 'in_progress', %s, 10.00, %s, %s, NOW())
                RETURNING id
                """,
                (proj["id"], proj["client_id"], ed_id, start_d, datetime.combine(start_d + timedelta(days=7), time(18, 0), tzinfo=DHAKA)),
            )
            deliv_id = int(cur.fetchone()["id"])
            cur.execute(
                """
                INSERT INTO time_entries (employee_id, deliverable_id, started_at, ended_at, source, status, created_by)
                VALUES (%s, %s, NOW() - INTERVAL '2 hours', NOW(), 'manual', 'active', %s)
                """,
                (ed_id, deliv_id, ed_uid),
            )
            # Also create an unassigned deliverable for the right tray
            cur.execute(
                """
                INSERT INTO deliverables (project_id, client_id, title, stage, status, assigned_editor_id, estimated_hours, work_type_key, due_at, footage_received_at)
                VALUES (%s, %s, 'Unassigned Tray Cut', 'footage_received', 'to_do', NULL, 12.00, 'long_form', %s, NOW())
                RETURNING id
                """,
                (proj["id"], proj["client_id"], datetime.combine(start_d + timedelta(days=6), time(18, 0), tzinfo=DHAKA)),
            )
            unass_id = int(cur.fetchone()["id"])

    csrf_pm = login_as(client, *PM)
    r_2w = client.get(f"/capacity/api/v3/workload?start={start_d.isoformat()}&mode=2w")
    assert r_2w.status_code == 200, r_2w.get_json()
    data = r_2w.get_json()

    # Friday excluded from 2w columns
    col_keys = [c["key"] for c in data["columns"]]
    assert fri_d.isoformat() not in col_keys

    ed_row = next(r for r in data["rows"] if r["employee_id"] == ed_id)
    cells_by_day = {c["key"]: c for c in ed_row["cells"]}

    assert cells_by_day[start_d.isoformat()]["capacity_hours"] == 8.0
    assert cells_by_day[hol_d.isoformat()]["capacity_hours"] == 0.0
    assert cells_by_day[leave_d.isoformat()]["capacity_hours"] == 0.0
    assert cells_by_day[mtg_d.isoformat()]["capacity_hours"] == 6.0  # 8h - 2h meeting
    # Load spread: 8h remaining across 6 working days = 1.33h per day on Mon 11
    assert 1.30 <= cells_by_day[start_d.isoformat()]["load_hours"] <= 1.36

    # Unassigned tray + 4-week summary present
    assert any(u["id"] == unass_id and u["suggested_employee"] is not None for u in data["unassigned_tray"])
    assert "Free capacity next 4 weeks" in data["four_week_summary"]["text"]

    # 8w mode returns 8 weekly columns
    r_8w = client.get(f"/capacity/api/v3/workload?start={start_d.isoformat()}&mode=8w")
    assert r_8w.status_code == 200 and len(r_8w.get_json()["columns"]) == 8

    # Inline capacity override & update
    r_cap = client.patch(
        f"/capacity/api/v3/capacity/{ed_id}",
        headers=_h(csrf_pm),
        json={"override": {"on_date": start_d.isoformat(), "minutes": 240, "reason": "Half-day shoot"}},
    )
    assert r_cap.status_code == 200
    r_2w_after = client.get(f"/capacity/api/v3/workload?start={start_d.isoformat()}&mode=2w").get_json()
    ed_row_after = next(r for r in r_2w_after["rows"] if r["employee_id"] == ed_id)
    assert next(c for c in ed_row_after["cells"] if c["key"] == start_d.isoformat())["capacity_hours"] == 4.0

    # Reassign stops running timer, audits, notifies both
    with app.app_context():
        from app.db import db_cursor
        from app.work_service import start_timer

        with db_cursor(commit=True) as cur:
            cur.execute("UPDATE time_entries SET ended_at = NOW(), status = 'voided', voided_reason = 'test cleanup' WHERE employee_id = %s AND ended_at IS NULL", (ed_id,))
        start_timer(ed_id, ed_uid, deliverable_id=deliv_id, note="active before reassign")
    r_reas = client.post(
        "/capacity/api/v3/workload/reassign",
        headers=_h(csrf_pm),
        json={"deliverable_id": deliv_id, "employee_id": pm_emp_id, "reason": "Rebalance sprint"},
    )
    assert r_reas.status_code == 200 and r_reas.get_json()["stopped_timer_id"] is not None

    # Reschedule
    r_resc = client.post(
        "/capacity/api/v3/workload/reschedule",
        headers=_h(csrf_pm),
        json={"deliverable_id": deliv_id, "due_on": (start_d + timedelta(days=9)).isoformat()},
    )
    assert r_resc.status_code == 200


def test_settings_work_config_and_points_approval(app, client):
    csrf_owner = login_as(client, *OWNER)
    r_cfg = client.get("/settings/api/work-config")
    assert r_cfg.status_code == 200
    cfg = r_cfg.get_json()
    assert len(cfg["work_statuses"]) == 10
    assert len(cfg["work_types"]) >= 5
    assert len(cfg["subtask_types"]) >= 8

    # Update status label/color immediately
    r_st = client.patch(
        "/settings/api/work-statuses/to_do",
        headers=_h(csrf_owner),
        json={"label": "TO DO", "color_dark": "#F2C94C", "color_light": "#EAB308"},
    )
    assert r_st.status_code == 200

    # Changing work type points requires dual-control approval (202)
    r_wt = client.patch(
        "/settings/api/work-types/long_form",
        headers=_h(csrf_owner),
        json={"label": "Long form video", "points": "5.00", "reason": "Adjust long-form point weight"},
    )
    assert r_wt.status_code == 202 and r_wt.get_json().get("pending_approval_id") is not None
