"""ERP v3 Phase 1 tests: Auto-timer lifecycle, check-out stop hook, 19:00/21:00 nudges, My Week/Team/Reports, atomic void+replace."""
from __future__ import annotations

from datetime import datetime, timedelta

from tests.conftest import login_as

OWNER = ("owner@storyzenic.com", "StoryZenic!2026")
PM = ("pm@storyzenic.com", "PM!2026")
EDITOR = ("editor@storyzenic.com", "Editor!2026")


def _h(csrf: str) -> dict[str, str]:
    return {"X-CSRF-Token": csrf}


def _ctx(app) -> dict[str, int]:
    with app.app_context():
        from app.db import query_one

        proj = query_one("SELECT id, client_id FROM projects ORDER BY id LIMIT 1")
        ed = query_one("SELECT id, user_id FROM employees WHERE employee_code = 'SZ-004'")
        return {
            "project_id": int(proj["id"]),
            "client_id": int(proj["client_id"]),
            "editor_emp_id": int(ed["id"]),
            "editor_user_id": int(ed["user_id"]),
        }


def _clear_leave_today(app, editor_emp_id: int) -> None:
    """Auto-timer skips employees on approved leave today; another suite's leave must not leak into these tests."""
    with app.app_context():
        from app.db import db_cursor
        from app.utils import today_dhaka

        with db_cursor(commit=True) as cur:
            cur.execute(
                "DELETE FROM leave_requests WHERE employee_id = %s AND leave_date = %s AND status = 'approved'",
                (editor_emp_id, today_dhaka()),
            )


def _make_deliv(app, editor_emp_id: int, status: str = "to_do") -> int:
    with app.app_context():
        from app.db import db_cursor, query_one
        from app.utils import utc_now

        proj = query_one("SELECT id, client_id FROM projects ORDER BY id LIMIT 1")
        now = utc_now()
        with db_cursor(commit=True) as cur:
            cur.execute(
                """
                INSERT INTO deliverables
                    (project_id, client_id, title, stage, status, assigned_editor_id, estimated_hours, footage_received_at, due_at)
                VALUES (%s, %s, 'Timer Test Video', 'footage_received', %s, %s, 6.00, %s, %s)
                RETURNING id
                """,
                (proj["id"], proj["client_id"], status, editor_emp_id, now, now + timedelta(days=2)),
            )
            return int(cur.fetchone()["id"])


def test_auto_timer_start_stop_one_running_and_pm_nudge(app, client, monkeypatch):
    monkeypatch.setenv("BOARD_STATUS_MODEL", "v3")
    ctx = _ctx(app)
    ed_emp = ctx["editor_emp_id"]
    ed_uid = ctx["editor_user_id"]

    _clear_leave_today(app, ed_emp)
    # Clean any running timers for editor
    with app.app_context():
        from app.db import db_cursor

        with db_cursor(commit=True) as cur:
            cur.execute("UPDATE time_entries SET ended_at = NOW(), status = 'voided', voided_reason = 'test setup' WHERE employee_id = %s AND ended_at IS NULL", (ed_emp,))

    d1 = _make_deliv(app, ed_emp, status="to_do")
    d2 = _make_deliv(app, ed_emp, status="to_do")

    # 1. PM dragging editor's card to in_progress does NOT start timer; sends notification instead
    csrf_pm = login_as(client, *PM)
    r_pm = client.post(f"/production/api/v3/deliverables/{d1}/transition", headers=_h(csrf_pm), json={"to_status": "in_progress"})
    assert r_pm.status_code == 200
    assert r_pm.get_json()["auto_timer"] == "notified"
    with app.app_context():
        from app.db import query_one

        assert query_one("SELECT id FROM time_entries WHERE employee_id = %s AND ended_at IS NULL AND status = 'active'", (ed_emp,)) is None
        notif = query_one("SELECT title, link FROM notifications WHERE user_id = %s ORDER BY id DESC LIMIT 1", (ed_uid,))
        assert notif is not None and f"highlight={d1}" in notif["link"]

    # 2. Editor moving d2 to in_progress auto-starts timer with source='auto'
    csrf_ed = login_as(client, *EDITOR)
    r_ed = client.post(f"/production/api/v3/deliverables/{d2}/transition", headers=_h(csrf_ed), json={"to_status": "in_progress"})
    assert r_ed.status_code == 200
    assert r_ed.get_json()["auto_timer"] == "started"
    with app.app_context():
        from app.db import query_one

        t_run = query_one("SELECT id, deliverable_id, source FROM time_entries WHERE employee_id = %s AND ended_at IS NULL AND status = 'active'", (ed_emp,))
        assert t_run is not None and t_run["deliverable_id"] == d2 and t_run["source"] == "auto"

    # 3. Leaving in_progress -> in_review auto-stops running timer
    r_rev = client.post(f"/production/api/v3/deliverables/{d2}/transition", headers=_h(csrf_ed), json={"to_status": "in_review"})
    assert r_rev.status_code == 200
    assert r_rev.get_json()["auto_timer"] == "stopped"
    with app.app_context():
        from app.db import query_one

        t_stopped = query_one("SELECT ended_at, auto_stopped FROM time_entries WHERE id = %s", (t_run["id"],))
        assert t_stopped["ended_at"] is not None and t_stopped["auto_stopped"] is True

    # 4. Moving to in_progress on d3 while d4 is running stops d4 so only one running timer exists
    d3 = _make_deliv(app, ed_emp, status="to_do")
    d4 = _make_deliv(app, ed_emp, status="to_do")
    assert client.post(f"/production/api/v3/deliverables/{d3}/transition", headers=_h(csrf_ed), json={"to_status": "in_progress"}).status_code == 200
    assert client.post(f"/production/api/v3/deliverables/{d4}/transition", headers=_h(csrf_ed), json={"to_status": "in_progress"}).status_code == 200
    with app.app_context():
        from app.db import query_one

        cnt = query_one("SELECT COUNT(*) AS c FROM time_entries WHERE employee_id = %s AND ended_at IS NULL AND status = 'active'", (ed_emp,))["c"]
        assert cnt == 1

    # 5. Reassigning d4 via workload/reassign stops the running timer
    csrf_pm = login_as(client, *PM)
    r_reas = client.post("/capacity/api/v3/workload/reassign", headers=_h(csrf_pm), json={"deliverable_id": d4, "employee_id": None})
    assert r_reas.status_code == 200
    assert r_reas.get_json()["stopped_timer_id"] is not None
    with app.app_context():
        from app.db import query_one

        assert query_one("SELECT id FROM time_entries WHERE employee_id = %s AND ended_at IS NULL AND status = 'active'", (ed_emp,)) is None


def test_auto_timer_skips_employee_on_leave_and_stops_on_checkout(app, client, monkeypatch):
    monkeypatch.setenv("BOARD_STATUS_MODEL", "v3")
    ctx = _ctx(app)
    ed_emp = ctx["editor_emp_id"]
    _clear_leave_today(app, ed_emp)
    d1 = _make_deliv(app, ed_emp, status="to_do")
    d2 = _make_deliv(app, ed_emp, status="to_do")

    with app.app_context():
        from app.db import db_cursor, query_one
        from app.utils import today_dhaka

        today_d = today_dhaka()
        with db_cursor(commit=True) as cur:
            cur.execute(
                "INSERT INTO leave_requests (employee_id, leave_date, leave_type, reason, status) VALUES (%s, %s, 'casual', 'Sick leave', 'approved')",
                (ed_emp, today_d),
            )
            leave_id = cur.fetchone() if False else query_one("SELECT id FROM leave_requests WHERE employee_id = %s AND leave_date = %s ORDER BY id DESC LIMIT 1", (ed_emp, today_d))["id"]

    csrf_ed = login_as(client, *EDITOR)
    r_on_leave = client.post(f"/production/api/v3/deliverables/{d1}/transition", headers=_h(csrf_ed), json={"to_status": "in_progress"})
    assert r_on_leave.status_code == 200
    assert r_on_leave.get_json()["auto_timer"] is None

    # Remove leave, start timer via d2, then web check-out stops it
    with app.app_context():
        from app.db import db_cursor

        with db_cursor(commit=True) as cur:
            cur.execute("DELETE FROM leave_requests WHERE id = %s", (leave_id,))
            cur.execute("UPDATE attendance_channels SET is_enabled = TRUE, role = 'corroborating' WHERE channel_key = 'web'")

    assert client.post(f"/production/api/v3/deliverables/{d2}/transition", headers=_h(csrf_ed), json={"to_status": "in_progress"}).get_json()["auto_timer"] == "started"
    r_out = client.post("/attendance/api/check", headers=_h(csrf_ed), json={"kind": "check_out"})
    assert r_out.status_code == 201, r_out.get_json()

    with app.app_context():
        from app.db import query_one

        running = query_one("SELECT id FROM time_entries WHERE employee_id = %s AND ended_at IS NULL AND status = 'active'", (ed_emp,))
        assert running is None
        last = query_one("SELECT auto_stopped, ended_at FROM time_entries WHERE employee_id = %s AND deliverable_id = %s ORDER BY id DESC LIMIT 1", (ed_emp, d2))
        assert last["ended_at"] is not None and last["auto_stopped"] is True


def test_worker_running_timer_nudges_19_and_21_dhaka(app):
    ctx = _ctx(app)
    ed_emp = ctx["editor_emp_id"]
    ed_uid = ctx["editor_user_id"]
    d1 = _make_deliv(app, ed_emp, status="in_progress")

    with app.app_context():
        from app.db import db_cursor, query_all
        from app.utils import today_dhaka
        from app.work_service import DHAKA, run_running_timer_nudges, start_timer

        today_d = today_dhaka()
        with db_cursor(commit=True) as cur:
            cur.execute("UPDATE time_entries SET ended_at = started_at + INTERVAL '1 hour', status = 'voided', voided_reason = 'cleanup' WHERE employee_id = %s AND ended_at IS NULL", (ed_emp,))
            cur.execute("DELETE FROM notifications WHERE user_id = %s AND link LIKE '%%nudge=%%'", (ed_uid,))
        t = start_timer(ed_emp, ed_uid, deliverable_id=d1, note="evening cut")
        with db_cursor(commit=True) as cur:
            cur.execute(
                "UPDATE time_entries SET started_at = %s WHERE id = %s",
                (datetime(today_d.year, today_d.month, today_d.day, 10, 0, tzinfo=DHAKA), t["id"]),
            )

        # 18:30 Dhaka -> 0 nudges
        assert run_running_timer_nudges(datetime(today_d.year, today_d.month, today_d.day, 18, 30, tzinfo=DHAKA)) == 0
        # 19:05 Dhaka -> 1 nudge, idempotent on second run
        assert run_running_timer_nudges(datetime(today_d.year, today_d.month, today_d.day, 19, 5, tzinfo=DHAKA)) >= 1
        assert run_running_timer_nudges(datetime(today_d.year, today_d.month, today_d.day, 19, 15, tzinfo=DHAKA)) == 0
        # 21:05 Dhaka -> 1 more nudge, idempotent on second run
        assert run_running_timer_nudges(datetime(today_d.year, today_d.month, today_d.day, 21, 5, tzinfo=DHAKA)) >= 1
        assert run_running_timer_nudges(datetime(today_d.year, today_d.month, today_d.day, 21, 15, tzinfo=DHAKA)) == 0

        notifs = query_all("SELECT body, link FROM notifications WHERE user_id = %s AND link LIKE %s ORDER BY id", (ed_uid, f"/time?timer={t['id']}&nudge={today_d.isoformat()}-%"))
        assert len(notifs) == 2
        assert "overtime" in notifs[0]["body"].lower()
        with db_cursor(commit=True) as cur:
            cur.execute("UPDATE time_entries SET ended_at = started_at + INTERVAL '1 hour', status = 'voided', voided_reason = 'test cleanup' WHERE id = %s AND ended_at IS NULL", (t["id"],))


def test_time_week_team_reports_edit_void_replace_and_timesheets(app, client):
    ctx = _ctx(app)
    ed_emp = ctx["editor_emp_id"]
    ed_uid = ctx["editor_user_id"]
    d1 = _make_deliv(app, ed_emp, status="in_progress")

    with app.app_context():
        from app.db import db_cursor
        from app.utils import today_dhaka
        from app.work_service import DHAKA

        today_d = today_dhaka()
        cur_monday = today_d - timedelta(days=today_d.weekday())
        old_day = cur_monday - timedelta(days=21)  # 3 weeks ago -> requires approval
        with db_cursor(commit=True) as cur:
            cur.execute(
                """
                INSERT INTO time_entries (employee_id, deliverable_id, started_at, ended_at, source, is_billable, note, status, created_by)
                VALUES (%s, %s, %s, %s, 'manual', TRUE, 'Current week edit target', 'active', %s)
                RETURNING id
                """,
                (ed_emp, d1, datetime.combine(cur_monday, datetime.min.time(), tzinfo=DHAKA) + timedelta(hours=10), datetime.combine(cur_monday, datetime.min.time(), tzinfo=DHAKA) + timedelta(hours=12), ed_uid),
            )
            cur_eid = int(cur.fetchone()["id"])
            cur.execute(
                """
                INSERT INTO time_entries (employee_id, deliverable_id, started_at, ended_at, source, is_billable, note, status, created_by)
                VALUES (%s, %s, %s, %s, 'manual', TRUE, 'Old week edit target', 'active', %s)
                RETURNING id
                """,
                (ed_emp, d1, datetime.combine(old_day, datetime.min.time(), tzinfo=DHAKA) + timedelta(hours=10), datetime.combine(old_day, datetime.min.time(), tzinfo=DHAKA) + timedelta(hours=11), ed_uid),
            )
            old_eid = int(cur.fetchone()["id"])

    csrf_ed = login_as(client, *EDITOR)

    # 1. My Week GET
    r_wk = client.get(f"/work/api/v3/time/week?week_start={cur_monday.isoformat()}")
    assert r_wk.status_code == 200
    wk = r_wk.get_json()
    assert wk["week_total_minutes"] >= 120
    assert len(wk["rows"]) >= 1

    # 2. Editor cannot access /time/team
    assert client.get("/work/api/v3/time/team").status_code == 403

    # 3. Current week edit -> atomic void + replacement (200)
    new_start = (datetime.combine(cur_monday, datetime.min.time(), tzinfo=DHAKA) + timedelta(hours=10)).isoformat()
    new_end = (datetime.combine(cur_monday, datetime.min.time(), tzinfo=DHAKA) + timedelta(hours=13)).isoformat()
    r_edit_cur = client.patch(
        f"/work/api/v3/time/entries/{cur_eid}",
        headers=_h(csrf_ed),
        json={"started_at": new_start, "ended_at": new_end, "reason": "Forgot to include render export hour", "note": "Updated note"},
    )
    assert r_edit_cur.status_code == 200, r_edit_cur.get_json()
    res_cur = r_edit_cur.get_json()
    assert res_cur["voided_entry"]["status"] == "voided"
    assert res_cur["time_entry"]["replaces_entry_id"] == cur_eid
    assert int(res_cur["time_entry"]["duration_seconds"]) == 10800

    # 4. Old week edit (> previous week) -> creates approval (202)
    old_start = (datetime.combine(old_day, datetime.min.time(), tzinfo=DHAKA) + timedelta(hours=10)).isoformat()
    old_end = (datetime.combine(old_day, datetime.min.time(), tzinfo=DHAKA) + timedelta(hours=12, minutes=30)).isoformat()
    r_edit_old = client.patch(
        f"/work/api/v3/time/entries/{old_eid}",
        headers=_h(csrf_ed),
        json={"started_at": old_start, "ended_at": old_end, "reason": "Backfill missed sound mix session"},
    )
    assert r_edit_old.status_code == 202, r_edit_old.get_json()
    aid = r_edit_old.get_json()["approval_id"]

    # Creator cannot self-approve; PM approves -> atomic void + replace executes
    assert client.post(f"/admin/api/approvals/{aid}/decide", headers=_h(csrf_ed), json={"decision": "approved"}).status_code == 403
    csrf_pm = login_as(client, *PM)
    r_app = client.post(f"/admin/api/approvals/{aid}/decide", headers=_h(csrf_pm), json={"decision": "approved"})
    assert r_app.status_code == 200, r_app.get_json()
    with app.app_context():
        from app.db import query_one

        old_row = query_one("SELECT status FROM time_entries WHERE id = %s", (old_eid,))
        rep_row = query_one("SELECT id, duration_seconds, replaces_entry_id FROM time_entries WHERE replaces_entry_id = %s", (old_eid,))
        assert old_row["status"] == "voided"
        assert rep_row is not None and int(rep_row["duration_seconds"]) == 9000

    # 5. Team view & Reports (JSON + CSV) as PM
    r_team = client.get(f"/work/api/v3/time/team?week_start={cur_monday.isoformat()}")
    assert r_team.status_code == 200 and len(r_team.get_json()["team"]) >= 1
    r_rep_json = client.get("/work/api/v3/time/reports?format=json")
    assert r_rep_json.status_code == 200 and "by_client" in r_rep_json.get_json()
    r_rep_csv = client.get("/work/api/v3/time/reports?format=csv")
    assert r_rep_csv.status_code == 200 and "text/csv" in r_rep_csv.content_type

    # 6. Timesheet submit (editor) & approve (PM)
    csrf_ed = login_as(client, *EDITOR)
    r_sub = client.post("/work/api/v3/timesheets/submit", headers=_h(csrf_ed), json={"week_start": cur_monday.isoformat()})
    assert r_sub.status_code == 200
    week_id = r_sub.get_json()["timesheet_week"]["id"]
    assert client.post(f"/work/api/v3/timesheets/{week_id}/approve", headers=_h(csrf_ed), json={"action": "approve"}).status_code == 403

    csrf_pm = login_as(client, *PM)
    r_ts_app = client.post(f"/work/api/v3/timesheets/{week_id}/approve", headers=_h(csrf_pm), json={"action": "approve"})
    assert r_ts_app.status_code == 200 and r_ts_app.get_json()["timesheet_week"]["status"] == "approved"
