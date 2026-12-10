"""Phase 2 Exit Test: Late streak worked example 3.2.4, cross-month streaks, leave/holiday/absence rules & retroactive excuse."""
from __future__ import annotations

from datetime import date
from zoneinfo import ZoneInfo

import psycopg

from app.attendance_engine import (
    decide_late_explanation,
    submit_late_explanation,
    sync_late_streak_penalties,
)
from tests.conftest import login_as

DHAKA = ZoneInfo("Asia/Dhaka")


def _ins_day(conn, emp_id: int, wd: date, status: str, late_min: int, *, expected: bool = True, locked: bool = False) -> int:
    return conn.execute(
        """
        INSERT INTO attendance_days (employee_id, work_date, worked_minutes, late_minutes, ot_minutes, status, source, expected_working_day, locked_by_payroll)
        VALUES (%s, %s, %s, %s, 0, %s, 'schedule', %s, %s)
        ON CONFLICT (employee_id, work_date) DO UPDATE SET
            status = EXCLUDED.status, late_minutes = EXCLUDED.late_minutes, expected_working_day = EXCLUDED.expected_working_day, locked_by_payroll = EXCLUDED.locked_by_payroll
        RETURNING id
        """,
        (emp_id, wd, 480 if status in ("present", "late") else 0, late_min, status, expected, locked),
    ).fetchone()[0]


def _setup_emp(conn, code: str = "SZ-LS01") -> tuple[int, int]:
    row = conn.execute("SELECT id, user_id FROM employees WHERE employee_code = %s", (code,)).fetchone()
    if row:
        eid = row[0]
        conn.execute("UPDATE late_explanations SET status = 'withdrawn' WHERE employee_id = %s AND status = 'pending'", (eid,))
        conn.execute("DELETE FROM attendance_days WHERE employee_id = %s", (eid,))
        conn.execute("DELETE FROM payroll_runs WHERE month_key IN ('2099-01', '2025-12')")
        return eid, row[1]
    u_row = conn.execute("SELECT id FROM users WHERE email = 'editor@storyzenic.com'").fetchone()
    eid = conn.execute(
        "INSERT INTO employees (user_id, employee_code, full_name, status, start_date) VALUES (%s, %s, 'Late Streak Tester', 'active', DATE '2026-01-01') RETURNING id",
        (None, code),
    ).fetchone()[0]
    return eid, u_row[0]


def _setup_isolated_emp(conn, code: str, email: str) -> tuple[int, int]:
    u_row = conn.execute("SELECT id FROM users WHERE email = %s", (email,)).fetchone()
    if not u_row:
        rid, did = conn.execute("SELECT role_id, designation_id FROM users WHERE email = 'editor@storyzenic.com'").fetchone()
        uid = conn.execute(
            "INSERT INTO users (email, password_hash, full_name, status, role_id, designation_id) VALUES (%s, 'x', %s, 'active', %s, %s) RETURNING id",
            (email, f"User {code}", rid, did),
        ).fetchone()[0]
    else:
        uid = u_row[0]
    e_row = conn.execute("SELECT id FROM employees WHERE employee_code = %s", (code,)).fetchone()
    if not e_row:
        eid = conn.execute(
            "INSERT INTO employees (user_id, employee_code, full_name, work_email, status, start_date) VALUES (%s, %s, %s, %s, 'active', DATE '2026-01-01') RETURNING id",
            (uid, code, f"Tester {code}", email),
        ).fetchone()[0]
    else:
        eid = e_row[0]
    for tbl, trg in (
        ("late_explanations", "trg_late_explanations_no_delete"),
        ("overtime_candidates", "trg_overtime_candidates_no_delete"),
        ("off_day_work_awards", "trg_off_day_work_awards_no_delete"),
        ("late_streak_penalties", "trg_late_streak_penalties_no_delete"),
    ):
        conn.execute(f"ALTER TABLE {tbl} DISABLE TRIGGER {trg}")
    conn.execute("DELETE FROM late_explanations WHERE employee_id = %s", (eid,))
    conn.execute("DELETE FROM overtime_candidates WHERE employee_id = %s", (eid,))
    conn.execute("DELETE FROM off_day_work_awards WHERE employee_id = %s", (eid,))
    conn.execute("DELETE FROM late_streak_penalties WHERE employee_id = %s", (eid,))
    conn.execute("DELETE FROM attendance_days WHERE employee_id = %s", (eid,))
    for tbl, trg in (
        ("late_explanations", "trg_late_explanations_no_delete"),
        ("overtime_candidates", "trg_overtime_candidates_no_delete"),
        ("off_day_work_awards", "trg_off_day_work_awards_no_delete"),
        ("late_streak_penalties", "trg_late_streak_penalties_no_delete"),
    ):
        conn.execute(f"ALTER TABLE {tbl} ENABLE TRIGGER {trg}")
    return eid, uid


def test_worked_example_3_2_4_and_retroactive_excuse_reversal(app, test_db_url):
    dsn = test_db_url
    # Week Sat 2026-08-01 .. Tue 2026-08-11
    with psycopg.connect(dsn) as conn:
        owner_id = conn.execute("SELECT id FROM users WHERE email = 'owner@storyzenic.com'").fetchone()[0]
        emp_id, ed_uid = _setup_isolated_emp(conn, "SZ-LS324", "ls324@storyzenic.com")

        # 1..3: Sat late 22, Sun late 31, Mon on time (reset)
        _ins_day(conn, emp_id, date(2026, 8, 1), "late", 22)
        _ins_day(conn, emp_id, date(2026, 8, 2), "late", 31)
        _ins_day(conn, emp_id, date(2026, 8, 3), "present", 0)
        # 4..6: Tue late 18, Wed late 40, Thu late 16 -> Penalty P1 (4, 5, 6)
        _ins_day(conn, emp_id, date(2026, 8, 4), "late", 18)
        _ins_day(conn, emp_id, date(2026, 8, 5), "late", 40)
        _ins_day(conn, emp_id, date(2026, 8, 6), "late", 16)
        # 7: Friday weekly holiday (not counted)
        _ins_day(conn, emp_id, date(2026, 8, 7), "weekend", 0, expected=False)
        # 8..11: Sat late 25, Sun late 19, Mon public holiday (not counted), Tue late 21 -> Penalty P2 (8, 9, 11)
        _ins_day(conn, emp_id, date(2026, 8, 8), "late", 25)
        _ins_day(conn, emp_id, date(2026, 8, 9), "late", 19)
        _ins_day(conn, emp_id, date(2026, 8, 10), "holiday", 0, expected=False)
        _ins_day(conn, emp_id, date(2026, 8, 11), "late", 21)
        conn.commit()

    with app.app_context():
        from app.db import db_cursor, query_all

        with db_cursor(commit=True) as cur:
            res = sync_late_streak_penalties(cur, emp_id, scan_to=date(2026, 8, 31))
        assert len(res["desired"]) == 2
        assert res["desired"][0]["streak_dates"] == [date(2026, 8, 4), date(2026, 8, 5), date(2026, 8, 6)]
        assert res["desired"][1]["streak_dates"] == [date(2026, 8, 8), date(2026, 8, 9), date(2026, 8, 11)]

        # Submit explanation for Aug 9 and mark excused -> P2 is voided while accrued
        le = submit_late_explanation(emp_id, date(2026, 8, 9), "traffic", "Heavy bridge closure for VIP convoy", "", ed_uid)
        decided = decide_late_explanation(le["id"], "excused", "Verified closure", owner_id)
        assert len(decided["streak"]["desired"]) == 1
        assert decided["streak"]["counter"] == 1  # Aug 11 counts 1

        stored = query_all("SELECT trigger_date, status FROM late_streak_penalties WHERE employee_id = %s AND trigger_date >= DATE '2026-08-01' ORDER BY trigger_date", (emp_id,))
        by_trig = {r["trigger_date"]: r["status"] for r in stored}
        assert by_trig[date(2026, 8, 6)] == "accrued"
        assert by_trig[date(2026, 8, 11)] == "voided"

    with psycopg.connect(dsn, autocommit=True) as conn:
        conn.execute("UPDATE late_streak_penalties SET status = 'voided', status_reason = 'Test cleanup' WHERE employee_id = %s AND status = 'accrued'", (emp_id,))
        conn.execute("UPDATE employees SET status = 'archived' WHERE id = %s", (emp_id,))


def test_retroactive_excuse_on_locked_penalty_sets_reversal_pending_and_cross_month(app, test_db_url):
    dsn = test_db_url
    with psycopg.connect(dsn) as conn:
        owner_id = conn.execute("SELECT id FROM users WHERE email = 'owner@storyzenic.com'").fetchone()[0]
        pm_uid = conn.execute("SELECT id FROM users WHERE email = 'pm@storyzenic.com'").fetchone()[0]
        emp_id = conn.execute("SELECT id FROM employees WHERE user_id = %s", (pm_uid,)).fetchone()[0]
        conn.execute("UPDATE employees SET start_date = DATE '2026-01-01' WHERE id = %s", (emp_id,))
        run_row = conn.execute("SELECT id FROM payroll_runs ORDER BY id LIMIT 1").fetchone()
        created_synthetic_run = False
        if run_row:
            run_id = run_row[0]
        else:
            run_id = conn.execute(
                "INSERT INTO payroll_runs (month_key, total_bdt, status, created_by) VALUES ('2025-12', 0.00, 'finalized', %s) RETURNING id",
                (owner_id,),
            ).fetchone()[0]
            created_synthetic_run = True

        for tbl, trg in (
            ("late_explanations", "trg_late_explanations_no_delete"),
            ("overtime_candidates", "trg_overtime_candidates_no_delete"),
            ("off_day_work_awards", "trg_off_day_work_awards_no_delete"),
            ("late_streak_penalties", "trg_late_streak_penalties_no_delete"),
        ):
            conn.execute(f"ALTER TABLE {tbl} DISABLE TRIGGER {trg}")
        conn.execute("DELETE FROM late_explanations WHERE employee_id = %s AND work_date BETWEEN DATE '2026-09-29' AND DATE '2026-10-10'", (emp_id,))
        conn.execute("DELETE FROM overtime_candidates WHERE employee_id = %s AND work_date BETWEEN DATE '2026-09-29' AND DATE '2026-10-10'", (emp_id,))
        conn.execute("DELETE FROM off_day_work_awards WHERE employee_id = %s AND work_date BETWEEN DATE '2026-09-29' AND DATE '2026-10-10'", (emp_id,))
        conn.execute("DELETE FROM late_streak_penalties WHERE employee_id = %s AND trigger_date BETWEEN DATE '2026-09-29' AND DATE '2026-10-10'", (emp_id,))
        conn.execute("DELETE FROM attendance_days WHERE employee_id = %s AND work_date BETWEEN DATE '2026-09-29' AND DATE '2026-10-10'", (emp_id,))
        for tbl, trg in (
            ("late_explanations", "trg_late_explanations_no_delete"),
            ("overtime_candidates", "trg_overtime_candidates_no_delete"),
            ("off_day_work_awards", "trg_off_day_work_awards_no_delete"),
            ("late_streak_penalties", "trg_late_streak_penalties_no_delete"),
        ):
            conn.execute(f"ALTER TABLE {tbl} ENABLE TRIGGER {trg}")

        # Cross-month streak: Sep 29 (late), Sep 30 (on_leave skipped), Oct 1 (late), Oct 2 (Friday skipped), Oct 3 (late -> trigger in Oct!)
        _ins_day(conn, emp_id, date(2026, 9, 29), "late", 25)
        _ins_day(conn, emp_id, date(2026, 9, 30), "on_leave", 0, expected=False)
        _ins_day(conn, emp_id, date(2026, 10, 1), "late", 20)
        _ins_day(conn, emp_id, date(2026, 10, 2), "weekend", 0, expected=False)
        _ins_day(conn, emp_id, date(2026, 10, 3), "late", 22)
        conn.commit()

    with app.app_context():
        from app.db import db_cursor, query_one

        with db_cursor(commit=True) as cur:
            res = sync_late_streak_penalties(cur, emp_id, scan_to=date(2026, 10, 10))
        assert len(res["desired"]) == 1
        assert res["desired"][0]["trigger_date"] == date(2026, 10, 3)
        assert res["desired"][0]["streak_dates"] == [date(2026, 9, 29), date(2026, 10, 1), date(2026, 10, 3)]

        # Lock penalty row to simulate finalized payroll month
        with psycopg.connect(test_db_url, autocommit=True) as conn:
            conn.execute(
                "UPDATE late_streak_penalties SET status = 'locked', payroll_run_id = %s WHERE employee_id = %s AND trigger_date = DATE '2026-10-03'",
                (run_id, emp_id),
            )

        le = submit_late_explanation(emp_id, date(2026, 10, 1), "health", "Medical emergency clinic visit receipt attached", "https://drive.google.com/file/d/med123", pm_uid)
        decide_late_explanation(le["id"], "excused", "Approved medical", owner_id)
        row = query_one("SELECT status, status_reason FROM late_streak_penalties WHERE employee_id = %s AND trigger_date = DATE '2026-10-03'", (emp_id,))
        assert row["status"] == "reversal_pending"
        assert "retroactive" in row["status_reason"]

    with psycopg.connect(test_db_url, autocommit=True) as conn:
        conn.execute("ALTER TABLE late_streak_penalties DISABLE TRIGGER trg_late_streak_penalties_no_delete")
        conn.execute("DELETE FROM late_streak_penalties WHERE employee_id = %s AND trigger_date = DATE '2026-10-03'", (emp_id,))
        conn.execute("ALTER TABLE late_streak_penalties ENABLE TRIGGER trg_late_streak_penalties_no_delete")
        if created_synthetic_run:
            conn.execute("ALTER TABLE payroll_runs DISABLE TRIGGER trg_payroll_runs_no_delete")
            conn.execute("DELETE FROM payroll_runs WHERE id = %s", (run_id,))
            conn.execute("ALTER TABLE payroll_runs ENABLE TRIGGER trg_payroll_runs_no_delete")


def test_late_explanation_api_not_late_422_and_withdraw_and_absence_breaks(app, client):
    csrf = login_as(client, "editor2@storyzenic.com", "Editor!2026")
    dsn = app.config["DATABASE_URL"]
    with psycopg.connect(dsn) as conn:
        u = conn.execute("SELECT id FROM users WHERE email = 'editor2@storyzenic.com'").fetchone()[0]
        eid = conn.execute("SELECT id FROM employees WHERE user_id = %s", (u,)).fetchone()[0]
        _ins_day(conn, eid, date(2026, 10, 20), "present", 0)
        _ins_day(conn, eid, date(2026, 10, 21), "late", 30)
        _ins_day(conn, eid, date(2026, 10, 22), "absent", 0)  # resets streak
        _ins_day(conn, eid, date(2026, 10, 23), "late", 20)
        conn.commit()

    # Non-late day -> 422
    h = {"X-CSRF-Token": csrf}
    r422 = client.post(
        "/attendance/api/late-explanations",
        headers=h,
        json={"work_date": "2026-10-20", "reason_code": "traffic", "reason_text": "Tried explaining an on-time day"},
    )
    assert r422.status_code == 422

    # Late day -> 201, then withdraw
    r201 = client.post(
        "/attendance/api/late-explanations",
        headers=h,
        json={"work_date": "2026-10-21", "reason_code": "traffic", "reason_text": "Roadblock at Mohakhali Flyover"},
    )
    assert r201.status_code == 201
    le_id = r201.get_json()["explanation"]["id"]

    rw = client.post(f"/attendance/api/late-explanations/{le_id}/withdraw", headers=h, json={})
    assert rw.status_code == 200
    assert rw.get_json()["explanation"]["status"] == "withdrawn"

    # Streak check: absence on 22nd reset 21st, so 23rd starts at counter=1
    rs = client.get(f"/attendance/api/streaks/{eid}")
    assert rs.status_code == 200
    assert rs.get_json()["counter"] == 1
