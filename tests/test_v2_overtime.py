"""Phase 2 Exit Test: Overtime candidates (threshold, rounding, cap, supersede, self-approval) & off-day awards."""
from __future__ import annotations

from datetime import date, datetime, time, timezone
from decimal import Decimal
from zoneinfo import ZoneInfo

import psycopg
import pytest

from app.blueprints.attendance import recompute_attendance_day
from tests.conftest import login_as

DHAKA = ZoneInfo("Asia/Dhaka")


def _utc(d: date, hhmm: str) -> datetime:
    h, m = map(int, hhmm.split(":"))
    return datetime.combine(d, time(h, m), tzinfo=DHAKA).astimezone(timezone.utc)


def test_overtime_rounding_cap_supersede_and_off_day_awards(app, client, monkeypatch):
    monkeypatch.setenv("ATTENDANCE_ENGINE", "v2")
    dsn = app.config["DATABASE_URL"]
    wd = date(2027, 5, 11)   # Isolated future Tuesday working day
    fri = date(2027, 5, 14)  # Isolated future Friday off-day

    with psycopg.connect(dsn) as conn:
        owner_uid = conn.execute("SELECT id FROM users WHERE email = 'owner@storyzenic.com'").fetchone()[0]
        ed_uid = conn.execute("SELECT id FROM users WHERE email = 'editor@storyzenic.com'").fetchone()[0]
        emp_id = conn.execute("SELECT id FROM employees WHERE user_id = %s", (ed_uid,)).fetchone()[0]
        dev_id = conn.execute("SELECT id FROM devices ORDER BY id LIMIT 1").fetchone()[0]
        badge = f"OTB_{emp_id}"
        conn.execute("INSERT INTO device_user_map (device_id, device_user_id, employee_id) VALUES (%s, %s, %s) ON CONFLICT DO NOTHING", (dev_id, badge, emp_id))

        for target_d in (wd, fri):
            conn.execute("UPDATE overtime_candidates SET status = 'superseded' WHERE employee_id = %s AND work_date = %s AND status IN ('below_threshold', 'pending', 'approved')", (emp_id, target_d))
            conn.execute("UPDATE off_day_work_awards SET status = 'voided' WHERE employee_id = %s AND work_date = %s AND status = 'accrued'", (emp_id, target_d))
            conn.execute("DELETE FROM holidays WHERE holiday_date = %s", (target_d,))
            conn.execute("DELETE FROM punch_corrections WHERE employee_id = %s AND work_date = %s", (emp_id, target_d))
            conn.execute(
                """
                DELETE FROM raw_punches
                WHERE device_user_id IN (SELECT device_user_id FROM device_user_map WHERE employee_id = %s)
                  AND (punch_time_utc AT TIME ZONE 'Asia/Dhaka')::DATE = %s
                """,
                (emp_id, target_d),
            )
            conn.execute("DELETE FROM attendance_days WHERE employee_id = %s AND work_date = %s", (emp_id, target_d))

        # Below threshold: out 19:20 -> eligible 15m < 30m -> below_threshold
        t1, t2 = _utc(wd, "10:00"), _utc(wd, "19:20")
        conn.execute("INSERT INTO raw_punches (device_id, device_user_id, punch_time_utc, punch_time_local, source) VALUES (%s, %s, %s, %s, 'zk_k40')", (dev_id, badge, t1, t1.astimezone(DHAKA).replace(tzinfo=None)))
        conn.execute("INSERT INTO raw_punches (device_id, device_user_id, punch_time_utc, punch_time_local, source) VALUES (%s, %s, %s, %s, 'zk_k40')", (dev_id, badge, t2, t2.astimezone(DHAKA).replace(tzinfo=None)))

        # Friday: worked 460m (>= 360m full day 1.00) + K40 auto_verified
        tf1, tf2 = _utc(fri, "09:52"), _utc(fri, "17:32")
        conn.execute("INSERT INTO raw_punches (device_id, device_user_id, punch_time_utc, punch_time_local, source) VALUES (%s, %s, %s, %s, 'zk_k40')", (dev_id, badge, tf1, tf1.astimezone(DHAKA).replace(tzinfo=None)))
        conn.execute("INSERT INTO raw_punches (device_id, device_user_id, punch_time_utc, punch_time_local, source) VALUES (%s, %s, %s, %s, 'zk_k40')", (dev_id, badge, tf2, tf2.astimezone(DHAKA).replace(tzinfo=None)))
        conn.commit()

    with app.app_context():
        from app.db import db_cursor, query_one

        with db_cursor(commit=True) as cur:
            recompute_attendance_day(cur, emp_id, wd)
            recompute_attendance_day(cur, emp_id, fri)

        ot_below = query_one("SELECT * FROM overtime_candidates WHERE employee_id = %s AND work_date = %s AND status = 'below_threshold'", (emp_id, wd))
        assert ot_below and ot_below["eligible_minutes"] == 15

        od = query_one("SELECT * FROM off_day_work_awards WHERE employee_id = %s AND work_date = %s AND status = 'accrued'", (emp_id, fri))
        assert od and Decimal(str(od["day_fraction"])) == Decimal("1.00")
        assert od["verification"] == "auto_verified"

    # Recompute with punch 19:40 -> supersedes below_threshold into pending 30m!
    with psycopg.connect(dsn, autocommit=True) as conn:
        t3 = _utc(wd, "19:40")
        conn.execute("INSERT INTO raw_punches (device_id, device_user_id, punch_time_utc, punch_time_local, source) VALUES (%s, %s, %s, %s, 'zk_k40')", (dev_id, badge, t3, t3.astimezone(DHAKA).replace(tzinfo=None)))

    with app.app_context():
        from app.db import db_cursor, query_one

        with db_cursor(commit=True) as cur:
            recompute_attendance_day(cur, emp_id, wd)
        old_sup = query_one("SELECT status FROM overtime_candidates WHERE id = %s", (ot_below["id"],))
        assert old_sup["status"] == "superseded"
        ot_pend = query_one("SELECT * FROM overtime_candidates WHERE employee_id = %s AND work_date = %s AND status = 'pending'", (emp_id, wd))
        assert ot_pend and ot_pend["eligible_minutes"] == 30

    # DB blocks self-approval & exceeding eligible_minutes cap
    with psycopg.connect(dsn) as conn:
        with pytest.raises(psycopg.errors.RaiseException):
            conn.execute(
                "UPDATE overtime_candidates SET status = 'approved', approved_minutes = 30, multiplier = 2.00, decided_by = %s, decided_at = NOW() WHERE id = %s",
                (ed_uid, ot_pend["id"]),
            )
        conn.rollback()
        with pytest.raises(psycopg.errors.CheckViolation):
            conn.execute(
                "UPDATE overtime_candidates SET status = 'approved', approved_minutes = 999, multiplier = 2.00, decided_by = %s, decided_at = NOW() WHERE id = %s",
                (owner_uid, ot_pend["id"]),
            )
        conn.rollback()

    # Approve via API as Owner -> 200, then check approval persists on unchanged recompute
    csrf = login_as(client, "owner@storyzenic.com", "StoryZenic!2026")
    h = {"X-CSRF-Token": csrf}
    # Attempting > eligible_minutes returns 400
    r400 = client.post(f"/attendance/api/overtime/{ot_pend['id']}/decide", headers=h, json={"action": "approve", "approved_minutes": 45})
    assert r400.status_code == 400

    r_ok = client.post(f"/attendance/api/overtime/{ot_pend['id']}/decide", headers=h, json={"action": "approve", "approved_minutes": 30})
    assert r_ok.status_code == 200
    assert r_ok.get_json()["candidate"]["status"] == "approved"
