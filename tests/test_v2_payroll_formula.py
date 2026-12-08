"""Phase 3 Exit Test: Worked example 3.3.3, Friday additional/total modes, negative net & lunch blockers, legacy parallel parity."""
from __future__ import annotations

from datetime import date
from decimal import Decimal
import json
from zoneinfo import ZoneInfo

import psycopg

from app.payroll_engine import compute_month_plan
from tests.conftest import login_as

DHAKA = ZoneInfo("Asia/Dhaka")


def _setup_isolated_employee(conn, code: str, base_bdt: Decimal) -> tuple[int, int]:
    rid, did = conn.execute("SELECT role_id, designation_id FROM users WHERE email = 'editor@storyzenic.com'").fetchone()
    owner_uid = conn.execute("SELECT id FROM users WHERE email = 'owner@storyzenic.com'").fetchone()[0]
    email = f"{code.lower()}@example.test"
    u = conn.execute("SELECT id FROM users WHERE email = %s", (email,)).fetchone()
    uid = u[0] if u else conn.execute(
        "INSERT INTO users (email, password_hash, full_name, status, role_id, designation_id) VALUES (%s, 'x', %s, 'active', %s, %s) RETURNING id",
        (email, f"User {code}", rid, did),
    ).fetchone()[0]
    emp = conn.execute("SELECT id FROM employees WHERE employee_code = %s", (code,)).fetchone()
    eid = emp[0] if emp else conn.execute(
        "INSERT INTO employees (user_id, employee_code, full_name, work_email, department, employment_type, attendance_mode, status, start_date) VALUES (%s, %s, %s, %s, 'Production', 'in_house', 'device', 'active', DATE '2026-01-01') RETURNING id",
        (uid, code, f"Formula {code}", email),
    ).fetchone()[0]
    conn.execute("UPDATE pay_profiles SET status = 'superseded' WHERE employee_id = %s AND status = 'active'", (eid,))
    conn.execute(
        """
        INSERT INTO pay_profiles (employee_id, pay_type, base_amount, currency, attendance_affects_pay, effective_from, status, created_by, approved_by)
        VALUES (%s, 'fixed', %s, 'BDT', TRUE, DATE '2026-01-01', 'active', %s, %s)
        """,
        (eid, base_bdt, uid, owner_uid),
    )
    return eid, uid


def _insert_policy(conn, eff_from: date, overrides: dict) -> int:
    from app.policy import DEFAULT_POLICY_JSON, canonical_policy_sha256
    import copy

    p = copy.deepcopy(DEFAULT_POLICY_JSON)
    for sect, vals in overrides.items():
        p[sect].update(vals)
    sha = canonical_policy_sha256(p)
    conn.execute("ALTER TABLE hr_policy_versions DISABLE TRIGGER trg_hr_policy_versions_no_delete")
    conn.execute("DELETE FROM hr_policy_versions WHERE effective_from = %s", (eff_from,))
    conn.execute("ALTER TABLE hr_policy_versions ENABLE TRIGGER trg_hr_policy_versions_no_delete")
    return conn.execute(
        "INSERT INTO hr_policy_versions (effective_from, policy_json, policy_sha256) VALUES (%s, %s::jsonb, %s) RETURNING id",
        (eff_from, json.dumps(p), sha),
    ).fetchone()[0]


def _next_unlocked_year(conn) -> int:
    r1 = conn.execute("SELECT COALESCE(MAX(LEFT(month_key, 4)::INT), 2035) FROM payroll_runs").fetchone()[0]
    r2 = conn.execute("SELECT COALESCE(MAX(EXTRACT(YEAR FROM effective_from)::INT), 2035) FROM hr_policy_versions").fetchone()[0]
    return max(2036, int(r1) + 1, int(r2) + 1)


def test_worked_example_3_3_3_both_friday_modes_and_reversal(app, test_db_url):
    lunch_amt = Decimal("350.00")

    with psycopg.connect(test_db_url) as conn:
        yr = _next_unlocked_year(conn)
        month_key = f"{yr}-05"  # isolated unlocked future month
        owner_id = conn.execute("SELECT id FROM users WHERE email = 'owner@storyzenic.com'").fetchone()[0]
        eid, uid = _setup_isolated_employee(conn, "SZ-F333", Decimal("30000.00"))
        pol_add_id = _insert_policy(conn, date(yr, 5, 1), {
            "overtime": {"multiplier": "2.00", "hourly_basis_hours": "8.00", "wage_base": "gross_monthly"},
            "off_day": {"pay_multiplier": "2.00", "pay_mode": "additional", "lunch_mode": "fixed", "lunch_amount_bdt": "350.00"},
            "salary": {"daily_rate_divisor_mode": "fixed_30"},
        })
        # Clear any stale data for this isolated employee
        for tbl, trg in (
            ("late_streak_penalties", "trg_late_streak_penalties_no_delete"),
            ("overtime_candidates", "trg_overtime_candidates_no_delete"),
            ("off_day_work_awards", "trg_off_day_work_awards_no_delete"),
        ):
            conn.execute(f"ALTER TABLE {tbl} DISABLE TRIGGER {trg}")
        conn.execute("DELETE FROM late_streak_penalties WHERE employee_id = %s", (eid,))
        conn.execute("DELETE FROM overtime_candidates WHERE employee_id = %s", (eid,))
        conn.execute("DELETE FROM off_day_work_awards WHERE employee_id = %s", (eid,))
        for tbl, trg in (
            ("late_streak_penalties", "trg_late_streak_penalties_no_delete"),
            ("overtime_candidates", "trg_overtime_candidates_no_delete"),
            ("off_day_work_awards", "trg_off_day_work_awards_no_delete"),
        ):
            conn.execute(f"ALTER TABLE {tbl} ENABLE TRIGGER {trg}")
        conn.execute("DELETE FROM attendance_days WHERE employee_id = %s", (eid,))

        # 1. Absence day (1,000 deduction)
        conn.execute(
            "INSERT INTO attendance_days (employee_id, work_date, status, source, expected_working_day, verification_state) VALUES (%s, %s, 'absent', 'schedule', TRUE, 'verified')",
            (eid, date(yr, 5, 5)),
        )
        # 2. Overtime day: 90 approved minutes -> 1.5 * 125 * 2 = 375.00
        d_ot = conn.execute(
            "INSERT INTO attendance_days (employee_id, work_date, worked_minutes, ot_minutes, status, source, expected_working_day, verification_state) VALUES (%s, %s, 570, 90, 'present', 'slack', TRUE, 'verified') RETURNING id",
            (eid, date(yr, 5, 6)),
        ).fetchone()[0]
        conn.execute(
            """
            INSERT INTO overtime_candidates (attendance_day_id, employee_id, work_date, detected_minutes, eligible_minutes, approved_minutes, multiplier, policy_version_id, status, decided_by, decided_at)
            VALUES (%s, %s, %s, 90, 90, 90, 2.00, %s, 'approved', %s, NOW())
            """,
            (d_ot, eid, date(yr, 5, 6), pol_add_id, owner_id),
        )
        # 3. Friday full day work (1.00 * 1,000 * 2 = 2,000.00 + 350.00 lunch)
        d_fri = conn.execute(
            "INSERT INTO attendance_days (employee_id, work_date, worked_minutes, status, source, expected_working_day, off_day_kind, verification_state) VALUES (%s, %s, 420, 'weekend', 'zk_k40', FALSE, 'friday', 'verified') RETURNING id",
            (eid, date(yr, 5, 9)),
        ).fetchone()[0]
        od_id = conn.execute(
            """
            INSERT INTO off_day_work_awards (attendance_day_id, employee_id, work_date, off_day_kind, worked_minutes, day_fraction, pay_multiplier, pay_mode, lunch_mode, lunch_amount_bdt, verification, policy_version_id, status)
            VALUES (%s, %s, %s, 'friday', 420, 1.00, 2.00, 'additional', 'fixed', %s, 'auto_verified', %s, 'accrued')
            RETURNING id
            """,
            (d_fri, eid, date(yr, 5, 9), lunch_amt, pol_add_id),
        ).fetchone()[0]
        # 4. Late penalty 1 day (1,000 deduction)
        conn.execute(
            """
            INSERT INTO late_streak_penalties (employee_id, streak_dates, trigger_date, penalty_days, policy_version_id, status)
            VALUES (%s, %s::DATE[], %s, 1.00, %s, 'accrued')
            """,
            (eid, [date(yr, 5, 10), date(yr, 5, 11), date(yr, 5, 12)], date(yr, 5, 12), pol_add_id),
        )
        conn.commit()

    with app.app_context():
        from app.db import db_cursor

        with db_cursor() as cur:
            plan_add = compute_month_plan(cur, month_key)
        bundle = next(b for b in plan_add["employees"] if b["employee"]["id"] == eid)
        by_comp = {ln["component"]: ln["amount_bdt"] for ln in bundle["lines"]}
        assert by_comp["base_salary"] == Decimal("30000.00")
        assert by_comp["overtime"] == Decimal("375.00")
        assert by_comp["off_day_premium"] == Decimal("2000.00")
        assert by_comp["off_day_lunch"] == Decimal("350.00")
        assert by_comp["late_penalty"] == Decimal("1000.00")
        assert by_comp["absence_deduction"] == Decimal("1000.00")
        # Pre-tax net = 30,000 + 375 + 2,000 + 350 - 1,000 - 1,000 = 30,725.00 (minus BD slab TDS if configured)
        assert bundle["gross_bdt"] - bundle["deductions_only_bdt"] == Decimal("30725.00")
        assert bundle["net_bdt"] == Decimal("30725.00") - bundle["tax_bdt"]

        # Test Friday pay_mode = 'total' (D7) -> off_day_premium becomes 1,000.00 -> pre-tax net 29,725.00
        with psycopg.connect(test_db_url, autocommit=True) as conn:
            conn.execute("UPDATE off_day_work_awards SET pay_mode = 'total' WHERE id = %s", (od_id,))
        with db_cursor() as cur:
            plan_tot = compute_month_plan(cur, month_key)
        bundle_tot = next(b for b in plan_tot["employees"] if b["employee"]["id"] == eid)
        assert {ln["component"]: ln["amount_bdt"] for ln in bundle_tot["lines"]}["off_day_premium"] == Decimal("1000.00")
        assert bundle_tot["gross_bdt"] - bundle_tot["deductions_only_bdt"] == Decimal("29725.00")
        assert bundle_tot["net_bdt"] == Decimal("29725.00") - bundle_tot["tax_bdt"]

        # Clean up isolated SZ-F333 artifacts so later parallel-run checks operate on clean baseline
        with psycopg.connect(test_db_url, autocommit=True) as conn:
            conn.execute("UPDATE late_streak_penalties SET status = 'voided', status_reason = 'Test cleanup' WHERE employee_id = %s", (eid,))
            conn.execute("UPDATE overtime_candidates SET status = 'superseded' WHERE employee_id = %s", (eid,))
            conn.execute("UPDATE off_day_work_awards SET status = 'voided' WHERE employee_id = %s", (eid,))
            conn.execute("UPDATE pay_profiles SET status = 'superseded' WHERE employee_id = %s", (eid,))
            conn.execute("UPDATE employees SET status = 'archived' WHERE id = %s", (eid,))


def test_negative_net_and_null_lunch_blockers_and_legacy_parallel_run(app, client, test_db_url, monkeypatch):
    with psycopg.connect(test_db_url) as conn:
        yr = _next_unlocked_year(conn)
        month_key = f"{yr}-07"
        owner_id = conn.execute("SELECT id FROM users WHERE email = 'owner@storyzenic.com'").fetchone()[0]
        acc_id = conn.execute("SELECT id FROM users WHERE email = 'accounts@storyzenic.com'").fetchone()[0]
        eid, uid = _setup_isolated_employee(conn, "SZ-BLK", Decimal("10000.00"))
        pol_null_lunch = _insert_policy(conn, date(yr, 7, 1), {
            "off_day": {"lunch_mode": "fixed", "lunch_amount_bdt": None},
        })
        d_fri = conn.execute(
            "INSERT INTO attendance_days (employee_id, work_date, worked_minutes, status, source, expected_working_day, off_day_kind, verification_state) VALUES (%s, %s, 400, 'weekend', 'zk_k40', FALSE, 'friday', 'verified') ON CONFLICT (employee_id, work_date) DO UPDATE SET worked_minutes = 400 RETURNING id",
            (eid, date(yr, 7, 4)),
        ).fetchone()[0]
        conn.execute("ALTER TABLE off_day_work_awards DISABLE TRIGGER trg_off_day_work_awards_no_delete")
        conn.execute("DELETE FROM off_day_work_awards WHERE employee_id = %s AND work_date = %s", (eid, date(yr, 7, 4)))
        conn.execute("ALTER TABLE off_day_work_awards ENABLE TRIGGER trg_off_day_work_awards_no_delete")
        conn.execute(
            """
            INSERT INTO off_day_work_awards (attendance_day_id, employee_id, work_date, off_day_kind, worked_minutes, day_fraction, pay_multiplier, pay_mode, lunch_mode, lunch_amount_bdt, verification, policy_version_id, status)
            VALUES (%s, %s, %s, 'friday', 400, 1.00, 2.00, 'additional', 'fixed', 0.00, 'auto_verified', %s, 'accrued')
            """,
            (d_fri, eid, date(yr, 7, 4), pol_null_lunch),
        )
        # Deduction > Base triggers negative_net
        conn.execute(
            "INSERT INTO pay_items (employee_id, source_type, description, amount, currency, fx_rate_to_bdt, amount_bdt, status, creator_id, approver_id, approved_at) VALUES (%s, 'deduction', 'Excess deduction', 25000.00, 'BDT', 1, 25000.00, 'approved', %s, %s, NOW())",
            (eid, acc_id, owner_id),
        )
        conn.commit()

    csrf_acc = login_as(client, "accounts@storyzenic.com", "Accounts!2026")
    monkeypatch.setenv("PAYROLL_ENGINE", "v2")
    r_draft = client.post(
        "/payroll/api/runs",
        headers={"X-CSRF-Token": csrf_acc},
        json={"month_key": month_key, "allow_future_month": True},
    )
    assert r_draft.status_code in (200, 201)
    run_id = r_draft.get_json()["payroll_run"]["id"]
    warn_codes = {w["code"] for w in r_draft.get_json()["warnings"]}
    assert "missing_lunch_amount" in warn_codes
    assert "negative_net" in warn_codes

    # Verify must refuse with 422 while blockers remain
    r_ver = client.post(f"/payroll/api/runs/{run_id}/verify", headers={"X-CSRF-Token": csrf_acc}, json={})
    assert r_ver.status_code == 422

    # Clean up test blockers and test Parallel Run parity on an untouched month (2031-09)
    with psycopg.connect(test_db_url, autocommit=True) as conn:
        conn.execute("UPDATE payroll_runs SET status = 'voided' WHERE id = %s", (run_id,)) if False else None
        conn.execute("UPDATE off_day_work_awards SET status = 'voided' WHERE employee_id = %s", (eid,))
        conn.execute("UPDATE pay_items SET status = 'voided' WHERE employee_id = %s AND status = 'approved'", (eid,))
        conn.execute("UPDATE pay_profiles SET status = 'superseded' WHERE employee_id = %s", (eid,))
        conn.execute("UPDATE employees SET status = 'archived' WHERE id = %s", (eid,))

    # Parallel Run check (6.5): compare legacy engine total on clean_month against v2 plan on identical clean baseline
    clean_month = f"{yr}-09"
    with app.app_context():
        from app.db import db_cursor

        with db_cursor() as cur:
            v2_plan = compute_month_plan(cur, clean_month)
    monkeypatch.setenv("PAYROLL_ENGINE", "legacy")
    r_leg = client.post("/payroll/api/runs", headers={"X-CSRF-Token": csrf_acc}, json={"month_key": clean_month, "allow_future_month": True})
    assert r_leg.status_code == 201
    leg_run = r_leg.get_json()["payroll_run"]
    assert Decimal(str(leg_run["total_bdt"])) == v2_plan["total_bdt"]
