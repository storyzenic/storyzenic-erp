"""Audit remediation round 4, commit 1 (H1, N1): a payroll void releases late penalties and payout holds."""
from __future__ import annotations

from datetime import date, timedelta
from decimal import Decimal

import psycopg
import pytest

from tests.conftest import login_as

ACCOUNTS = ("accounts@storyzenic.com", "Accounts!2026")


@pytest.fixture(autouse=True)
def _payroll_v2(monkeypatch):
    monkeypatch.setenv("PAYROLL_ENGINE", "v2")
    monkeypatch.delenv("GAMIFICATION_ENGINE", raising=False)


@pytest.fixture
def ids(test_db_url):
    with psycopg.connect(test_db_url) as conn:
        return {
            "acc": conn.execute("SELECT id FROM users WHERE email = 'accounts@storyzenic.com'").fetchone()[0],
            "own": conn.execute("SELECT id FROM users WHERE email = 'owner@storyzenic.com'").fetchone()[0],
        }


def _employee(conn, ids, code: str) -> int:
    eid = conn.execute(
        "INSERT INTO employees (employee_code, full_name, work_email, department, employment_type, status) "
        "VALUES (%s, %s, %s, 'Production', 'in_house', 'active') RETURNING id",
        (code, f"Audit4 {code}", f"{code.lower()}@example.test"),
    ).fetchone()[0]
    conn.execute(
        "INSERT INTO pay_profiles (employee_id, pay_type, base_amount, currency, attendance_affects_pay, per_project_rate, earning_trigger, "
        "effective_from, status, created_by, approved_by) VALUES (%s, 'fixed', 30000, 'BDT', TRUE, 0, 'final_delivery', '2026-01-01', 'active', %s, %s)",
        (eid, ids["acc"], ids["own"]),
    )
    conn.execute(
        "UPDATE pay_items SET status = 'voided' WHERE status = 'approved' AND payroll_run_id IS NULL AND source_type = 'deduction' "
        "AND employee_id NOT IN (SELECT employee_id FROM pay_profiles WHERE status = 'active')"
    )
    return eid


def _penalty(conn, eid: int, trigger: date) -> int:
    return conn.execute(
        "INSERT INTO late_streak_penalties (employee_id, streak_dates, trigger_date, penalty_days, policy_version_id, status) "
        "VALUES (%s, %s::date[], %s, 1, (SELECT id FROM hr_policy_versions ORDER BY effective_from LIMIT 1), 'accrued') RETURNING id",
        (eid, [trigger - timedelta(days=2), trigger - timedelta(days=1), trigger], trigger),
    ).fetchone()[0]


def _free_month(conn, offset: int = 0) -> str:
    """A month later than every existing run, so penalties and runs of other tests never mix in."""
    last = conn.execute("SELECT COALESCE(MAX(month_key), '2034-12') FROM payroll_runs").fetchone()[0]
    year = max(int(last[:4]) + 1, 2035)
    return f"{year}-{1 + offset:02d}"


def _finalize(ids, month: str) -> dict:
    from app.db import db_cursor
    from app.payroll_engine import create_or_rebuild_draft_run, finalize_verified_run, verify_draft_run

    with db_cursor(commit=True) as cur:
        run, _, _ = create_or_rebuild_draft_run(cur, month, origin="autodraft", actor_id=None)
        verify_draft_run(cur, run["id"], ids["acc"])
        return finalize_verified_run(cur, run["id"], ids["own"])


def _void(ids, run_id: int) -> None:
    from app.blueprints.payroll import execute_payroll_run_void
    from app.db import db_cursor

    with db_cursor(commit=True) as cur:
        execute_payroll_run_void(cur, run_id, ids["own"], "audit4 test")


def _components(run_id: int, eid: int) -> dict[str, Decimal]:
    from app.db import query_all

    return {
        r["component"]: r["amount_bdt"]
        for r in query_all("SELECT component, amount_bdt FROM payroll_run_lines WHERE payroll_run_id = %s AND employee_id = %s", (run_id, eid))
    }


def _excuse(pid: int) -> None:
    from app.db import db_cursor

    with db_cursor(commit=True) as cur:
        cur.execute("UPDATE late_streak_penalties SET status = 'reversal_pending', status_reason = 'excused' WHERE id = %s AND status = 'locked'", (pid,))


def test_rerun_after_void_charges_the_same_penalty(app, test_db_url, ids):
    with psycopg.connect(test_db_url, autocommit=True) as conn:
        eid = _employee(conn, ids, "A4-RERUN")
        month = _free_month(conn)
        pid = _penalty(conn, eid, date(int(month[:4]), 1, 18))
    with app.app_context():
        from app.db import query_one

        first = _finalize(ids, month)
        before = _components(first["id"], eid)
        assert before["late_penalty"] == Decimal("1000.00")
        _void(ids, first["id"])
        row = query_one("SELECT status, payroll_run_id FROM late_streak_penalties WHERE id = %s", (pid,))
        assert (row["status"], row["payroll_run_id"]) == ("accrued", None)

        second = _finalize(ids, month)
        assert _components(second["id"], eid) == before
        row = query_one("SELECT status, payroll_run_id FROM late_streak_penalties WHERE id = %s", (pid,))
        assert (row["status"], row["payroll_run_id"]) == ("locked", second["id"])


def test_penalty_excused_before_void_is_not_refunded(app, test_db_url, ids):
    with psycopg.connect(test_db_url, autocommit=True) as conn:
        eid = _employee(conn, ids, "A4-EXCUSE")
        month = _free_month(conn)
        pid = _penalty(conn, eid, date(int(month[:4]), 1, 18))
    with app.app_context():
        from app.db import query_one

        first = _finalize(ids, month)
        _excuse(pid)
        _void(ids, first["id"])
        assert query_one("SELECT status FROM late_streak_penalties WHERE id = %s", (pid,))["status"] == "voided"
        lines = _components(_finalize(ids, month)["id"], eid)
        assert "late_penalty" not in lines and "late_penalty_reversal" not in lines


def test_void_is_refused_until_the_refunding_run_is_voided(app, client, test_db_url, ids):
    with psycopg.connect(test_db_url, autocommit=True) as conn:
        eid = _employee(conn, ids, "A4-REFUND")
        month, following = _free_month(conn), _free_month(conn, 1)
        pid = _penalty(conn, eid, date(int(month[:4]), 1, 18))
    with app.app_context():
        from app.db import query_one

        first = _finalize(ids, month)
        _excuse(pid)
        second = _finalize(ids, following)
        assert _components(second["id"], eid)["late_penalty_reversal"] == Decimal("1000.00")
        with pytest.raises(ValueError, match="refunded by"):
            _void(ids, first["id"])

    csrf = login_as(client, *ACCOUNTS)
    res = client.post(f"/payroll/api/runs/{first['id']}/void-request", headers={"X-CSRF-Token": csrf}, json={"reason": "audit4"})
    assert res.status_code == 409 and following in res.get_json()["error"]

    with app.app_context():
        _void(ids, second["id"])
        row = query_one("SELECT status, reversed_in_run_id FROM late_streak_penalties WHERE id = %s", (pid,))
        assert (row["status"], row["reversed_in_run_id"]) == ("reversal_pending", None)
        _void(ids, first["id"])
        assert query_one("SELECT status FROM late_streak_penalties WHERE id = %s", (pid,))["status"] == "voided"


def _held_run(conn_url, ids, code):
    from app.red_flags import create_manual_red_flag

    with psycopg.connect(conn_url, autocommit=True) as conn:
        eid = _employee(conn, ids, code)
        month = _free_month(conn)
    flag = create_manual_red_flag(eid, "manual_hr", "audit4 hold", ids["own"], work_date=date(int(month[:4]), 1, 10), blocks_salary=True)
    return eid, month, flag.get("id") or flag["flag"]["id"], _finalize(ids, month)


def _unblock(ids, flag_id):
    from app.red_flags import ABSENCE_TREATMENTS, RED_FLAG_CATEGORIES, unblock_red_flag

    treatment = next((t for t in sorted(ABSENCE_TREATMENTS) if "unpaid" in t), sorted(ABSENCE_TREATMENTS)[0])
    return unblock_red_flag(flag_id, ids["acc"], sorted(RED_FLAG_CATEGORIES)[0], treatment, "audit4 regression hold release")


def _pay(ids, hold_id):
    from app.db import db_cursor, query_one
    from app.payroll_engine import pay_released_hold

    cash, payable = (query_one("SELECT * FROM accounts WHERE code = %s", (c,)) for c in ("1010", "2100"))
    with db_cursor(commit=True) as cur:
        return pay_released_hold(cur, hold_id, cash, payable, ids["own"])


def test_hold_of_a_voided_run_can_never_be_paid(app, test_db_url, ids):
    with app.app_context():
        from app.db import query_one
        from app.payroll_engine import PayrollDraftConflict

        eid, month, flag_id, first = _held_run(test_db_url, ids, "A4-HOLD")
        _void(ids, first["id"])
        second = _finalize(ids, month)
        assert _unblock(ids, flag_id)["holds_released"] == 1

        def hold(run):
            return query_one("SELECT id, status FROM payroll_payout_holds WHERE payroll_run_id = %s AND employee_id = %s", (run["id"], eid))

        assert (hold(first)["status"], hold(second)["status"]) == ("voided", "released")
        with pytest.raises(PayrollDraftConflict):
            _pay(ids, hold(first)["id"])
        _pay(ids, hold(second)["id"])


def test_void_is_refused_after_a_hold_was_paid(app, test_db_url, ids):
    with app.app_context():
        from app.db import query_one

        eid, _, flag_id, run = _held_run(test_db_url, ids, "A4-PAID")
        _unblock(ids, flag_id)
        _pay(ids, query_one("SELECT id FROM payroll_payout_holds WHERE payroll_run_id = %s AND employee_id = %s", (run["id"], eid))["id"])
        with pytest.raises(ValueError, match="already paid out"):
            _void(ids, run["id"])
        assert query_one("SELECT status FROM payroll_runs WHERE id = %s", (run["id"],))["status"] == "finalized"


def test_penalty_release_needs_the_void_flag(app, test_db_url, ids):
    with psycopg.connect(test_db_url, autocommit=True) as conn:
        eid = _employee(conn, ids, "A4-GUARD")
        month = _free_month(conn)
        pid = _penalty(conn, eid, date(int(month[:4]), 1, 18))
    with app.app_context():
        _finalize(ids, month)
    with psycopg.connect(test_db_url) as conn, pytest.raises(psycopg.errors.RaiseException, match="Illegal late penalty transition"):
        conn.execute("UPDATE late_streak_penalties SET status = 'accrued', payroll_run_id = NULL WHERE id = %s", (pid,))


def test_migration_062_repairs_rows_of_earlier_voids(app, test_db_url, ids):
    from migrate import MIGRATIONS_DIR

    with psycopg.connect(test_db_url, autocommit=True) as conn:
        eid = _employee(conn, ids, "A4-BACKFILL")
        month = _free_month(conn)
        pid = _penalty(conn, eid, date(int(month[:4]), 1, 18))
    with app.app_context():
        run = _finalize(ids, month)
    sql = (MIGRATIONS_DIR / "062_payroll_void_integrity.sql").read_text(encoding="utf-8")
    with psycopg.connect(test_db_url) as conn:
        conn.execute("UPDATE payroll_runs SET status = 'voided', voided_by = %s, voided_at = NOW(), void_reason = 'pre-062 void' WHERE id = %s", (ids["own"], run["id"]))
        conn.execute(sql)
        conn.execute(sql)
        assert conn.execute("SELECT status FROM late_streak_penalties WHERE id = %s", (pid,)).fetchone()[0] == "accrued"
        conn.rollback()
