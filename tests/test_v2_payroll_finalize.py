"""Phase 3 Exit Test: 8-step atomic finalization under fault injection + DB dual-control & transition checks."""
from __future__ import annotations

import psycopg
import pytest

from app.approvals import DualControlViolation
from app.payroll_engine import create_or_rebuild_draft_run, finalize_verified_run, verify_draft_run
from tests.conftest import login_as


def test_finalization_atomic_under_8_step_fault_injection(app, test_db_url):
    month_key = "2032-04"
    with psycopg.connect(test_db_url, autocommit=True) as conn:
        acc_id = conn.execute("SELECT id FROM users WHERE email = 'accounts@storyzenic.com'").fetchone()[0]
        owner_id = conn.execute("SELECT id FROM users WHERE email = 'owner@storyzenic.com'").fetchone()[0]
        conn.execute("UPDATE pay_items SET status = 'voided' WHERE status = 'approved' AND payroll_run_id IS NULL AND source_type = 'deduction' AND employee_id NOT IN (SELECT employee_id FROM pay_profiles WHERE status = 'active')")

    with app.app_context():
        from app.db import db_cursor, query_one

        with db_cursor(commit=True) as cur:
            run, _, _ = create_or_rebuild_draft_run(cur, month_key, origin="autodraft", actor_id=None)
            run = verify_draft_run(cur, run["id"], acc_id)
            run_id = run["id"]

        for fail_step in range(1, 9):
            def _boom(step: int, target: int = fail_step) -> None:
                if step == target:
                    raise RuntimeError(f"Simulated crash at step {target}")

            with pytest.raises(RuntimeError, match="Simulated crash"):
                with db_cursor(commit=True) as cur:
                    finalize_verified_run(cur, run_id, owner_id, step_hook=_boom)

            # Confirm ZERO partial mutations after rollback
            r_chk = query_one("SELECT status, journal_entry_id, approved_by FROM payroll_runs WHERE id = %s", (run_id,))
            assert r_chk["status"] == "verified"
            assert r_chk["journal_entry_id"] is None
            assert r_chk["approved_by"] is None
            assert query_one("SELECT COUNT(*) AS c FROM payslips WHERE payroll_run_id = %s", (run_id,))["c"] == 0
            assert query_one("SELECT COUNT(*) AS c FROM payroll_payout_holds WHERE payroll_run_id = %s", (run_id,))["c"] == 0
            assert query_one("SELECT COUNT(*) AS c FROM attendance_days WHERE locked_payroll_run_id = %s", (run_id,))["c"] == 0

        # Complete cleanly without fault injection
        with db_cursor(commit=True) as cur:
            fin = finalize_verified_run(cur, run_id, owner_id)
        assert fin["status"] == "finalized"
        assert fin["journal_entry_id"] is not None
        assert query_one("SELECT COUNT(*) AS c FROM payslips WHERE payroll_run_id = %s", (run_id,))["c"] >= 1


def test_db_dual_control_and_state_transition_constraints(app, client, test_db_url, monkeypatch):
    monkeypatch.setenv("PAYROLL_ENGINE", "v2")
    month_key = "2032-05"
    with psycopg.connect(test_db_url, autocommit=True) as conn:
        acc_id = conn.execute("SELECT id FROM users WHERE email = 'accounts@storyzenic.com'").fetchone()[0]
        owner_id = conn.execute("SELECT id FROM users WHERE email = 'owner@storyzenic.com'").fetchone()[0]
        conn.execute("UPDATE pay_items SET status = 'voided' WHERE status = 'approved' AND payroll_run_id IS NULL AND source_type = 'deduction' AND employee_id NOT IN (SELECT employee_id FROM pay_profiles WHERE status = 'active')")

    with app.app_context():
        from app.db import db_cursor

        with db_cursor(commit=True) as cur:
            run, _, _ = create_or_rebuild_draft_run(cur, month_key, origin="autodraft", actor_id=None)
            run_id = run["id"]

    # Illegal DB transitions & autodraft without verifier must fail at DB layer
    with psycopg.connect(test_db_url) as conn:
        with pytest.raises(psycopg.errors.RaiseException):
            conn.execute("UPDATE payroll_runs SET status = 'finalized' WHERE id = %s", (run_id,))
        conn.rollback()
        with pytest.raises(psycopg.errors.CheckViolation):
            conn.execute("UPDATE payroll_runs SET approved_by = %s WHERE id = %s", (owner_id, run_id))
        conn.rollback()
        with pytest.raises(psycopg.errors.CheckViolation):
            conn.execute("UPDATE payroll_runs SET verified_by = %s, approved_by = %s WHERE id = %s", (owner_id, owner_id, run_id))
        conn.rollback()

    # Non-superadmin cannot approve/finalize verified run (403); self-verifier superadmin fails with 403
    csrf_own = login_as(client, "owner@storyzenic.com", "StoryZenic!2026")
    assert client.post(f"/payroll/api/runs/{run_id}/verify", headers={"X-CSRF-Token": csrf_own}, json={}).status_code == 200
    r_self = client.post(f"/payroll/api/runs/{run_id}/approve", headers={"X-CSRF-Token": csrf_own}, json={})
    assert r_self.status_code == 403

    csrf_acc = login_as(client, "accounts@storyzenic.com", "Accounts!2026")
    r_non_sa = client.post(f"/payroll/api/runs/{run_id}/approve", headers={"X-CSRF-Token": csrf_acc}, json={})
    assert r_non_sa.status_code == 403

    with app.app_context():
        from app.db import db_cursor

        with pytest.raises(DualControlViolation):
            with db_cursor(commit=True) as cur:
                finalize_verified_run(cur, run_id, owner_id)
        # Cleanly confirm verify by accounts + approve by owner works
        with db_cursor(commit=True) as cur:
            cur.execute("UPDATE payroll_runs SET verified_by = %s WHERE id = %s", (acc_id, run_id))
            fin = finalize_verified_run(cur, run_id, owner_id)
        assert fin["status"] == "finalized"
