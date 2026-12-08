"""Phase 3 Exit Test: 7th expected working day statutory deadline (skipping Fridays & holidays) & daily escalation."""
from __future__ import annotations

from datetime import date, timedelta

import psycopg

from app.payroll_engine import compute_statutory_deadline, run_payout_hold_escalation
from app.utils import today_dhaka


def test_statutory_deadline_skips_fridays_and_holidays(app, test_db_url):
    month_end = date(2033, 10, 31)  # Oct 31 2033 is Monday -> Nov 1 Tue(1), 2 Wed(2), 3 Thu(3), 4 Fri(skip), 5 Sat(4), 6 Sun(5), 7 Mon(6), 8 Tue(7)
    with psycopg.connect(test_db_url, autocommit=True) as conn:
        conn.execute("DELETE FROM holidays WHERE holiday_date BETWEEN DATE '2033-11-01' AND DATE '2033-11-15'")

    with app.app_context():
        from app.db import db_cursor

        with db_cursor() as cur:
            assert compute_statutory_deadline(cur, month_end) == date(2033, 11, 8)

    # Add public holiday on Nov 2 -> pushes 7th working day to Nov 9
    with psycopg.connect(test_db_url, autocommit=True) as conn:
        conn.execute("INSERT INTO holidays (holiday_date, name) VALUES (DATE '2033-11-02', 'National Holiday Test') ON CONFLICT DO NOTHING")
    try:
        with app.app_context():
            from app.db import db_cursor

            with db_cursor() as cur:
                assert compute_statutory_deadline(cur, month_end) == date(2033, 11, 9)
    finally:
        with psycopg.connect(test_db_url, autocommit=True) as conn:
            conn.execute("DELETE FROM holidays WHERE holiday_date = DATE '2033-11-02'")


def test_payout_hold_escalation_worker_alerts_near_deadline_idempotently(app, test_db_url):
    today = today_dhaka()
    with psycopg.connect(test_db_url, autocommit=True) as conn:
        acc_id = conn.execute("SELECT id FROM users WHERE email = 'accounts@storyzenic.com'").fetchone()[0]
        ed_emp = conn.execute("SELECT id FROM employees WHERE employee_code = 'SZ-004'").fetchone()[0]
        run_id = conn.execute(
            "INSERT INTO payroll_runs (month_key, total_bdt, status, created_by) VALUES ('2033-01', 0.00, 'finalized', %s) ON CONFLICT DO NOTHING RETURNING id",
            (acc_id,),
        ).fetchone()
        if not run_id:
            run_id = conn.execute("SELECT id FROM payroll_runs WHERE month_key = '2033-01' ORDER BY id DESC LIMIT 1").fetchone()[0]
        else:
            run_id = run_id[0]

        conn.execute("ALTER TABLE payroll_payout_holds DISABLE TRIGGER trg_payroll_payout_holds_no_delete")
        conn.execute("DELETE FROM payroll_payout_holds WHERE payroll_run_id = %s", (run_id,))
        conn.execute("ALTER TABLE payroll_payout_holds ENABLE TRIGGER trg_payroll_payout_holds_no_delete")

        hold_id = conn.execute(
            """
            INSERT INTO payroll_payout_holds (payroll_run_id, employee_id, held_net_bdt, statutory_deadline, status)
            VALUES (%s, %s, 15000.00, %s, 'held')
            RETURNING id
            """,
            (run_id, ed_emp, today + timedelta(days=1)),
        ).fetchone()[0]

    with app.app_context():
        r1 = run_payout_hold_escalation()
        assert r1["escalated"] >= 1
        # Second pass same day is idempotent
        r2 = run_payout_hold_escalation()
        assert r2["escalated"] == 0

    with psycopg.connect(test_db_url, autocommit=True) as conn:
        conn.execute("ALTER TABLE payroll_payout_holds DISABLE TRIGGER trg_payroll_payout_holds_no_delete")
        conn.execute("DELETE FROM payroll_payout_holds WHERE id = %s", (hold_id,))
        conn.execute("ALTER TABLE payroll_payout_holds ENABLE TRIGGER trg_payroll_payout_holds_no_delete")
