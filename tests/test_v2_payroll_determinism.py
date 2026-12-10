"""Phase 3 Exit Test: Determinism (identical inputs -> identical lines_sha256) & rebuild supersession of verified runs."""
from __future__ import annotations

from decimal import Decimal
from pathlib import Path
import re

import psycopg

from app.payroll_engine import (
    create_or_rebuild_draft_run,
    get_run_detail,
    run_payroll_autodraft,
    verify_draft_run,
)
from tests.conftest import login_as


def test_payroll_determinism_rebuild_and_verified_supersession(app, client, test_db_url, monkeypatch):
    monkeypatch.setenv("PAYROLL_ENGINE", "v2")
    month_key = "2032-02"

    with psycopg.connect(test_db_url, autocommit=True) as conn:
        owner_id = conn.execute("SELECT id FROM users WHERE email = 'owner@storyzenic.com'").fetchone()[0]
        acc_id = conn.execute("SELECT id FROM users WHERE email = 'accounts@storyzenic.com'").fetchone()[0]
        emp_id = conn.execute("SELECT id FROM employees WHERE employee_code = 'SZ-004'").fetchone()[0]
        conn.execute("UPDATE pay_items SET status = 'voided' WHERE status = 'approved' AND payroll_run_id IS NULL AND source_type = 'deduction' AND employee_id NOT IN (SELECT employee_id FROM pay_profiles WHERE status = 'active')")

    with app.app_context():
        from app.db import db_cursor

        with db_cursor(commit=True) as cur:
            run1, rebuilt1, plan1 = create_or_rebuild_draft_run(cur, month_key, origin="autodraft", actor_id=None)
            assert rebuilt1 is True
            assert run1["status"] == "draft"
            sha1 = plan1["lines_sha256"]

            # Re-running autodraft with unchanged inputs returns same draft without creating a second run
            run_same, rebuilt_same, plan_same = create_or_rebuild_draft_run(cur, month_key, origin="autodraft", actor_id=None)
            assert rebuilt_same is False
            assert run_same["id"] == run1["id"]
            assert plan_same["lines_sha256"] == sha1

            # Verify run1
            verified = verify_draft_run(cur, run1["id"], acc_id)
            assert verified["status"] == "verified"

        # Mutate approved pay_item -> run_payroll_autodraft supersedes verified run1 into draft run2 with diff!
        with psycopg.connect(test_db_url, autocommit=True) as conn:
            pi_id = conn.execute(
                """
                INSERT INTO pay_items (employee_id, source_type, description, amount, currency, fx_rate_to_bdt, amount_bdt, status, creator_id, approver_id, approved_at)
                VALUES (%s, 'bonus', 'Determinism bonus', 2500.00, 'BDT', 1, 2500.00, 'approved', %s, %s, NOW())
                RETURNING id
                """,
                (emp_id, acc_id, owner_id),
            ).fetchone()[0]

        try:
            res_auto = run_payroll_autodraft(target_month=month_key)
            assert res_auto["rebuilt"] is True
            run2_id = res_auto["run_id"]
            assert run2_id != run1["id"]

            detail = get_run_detail(run2_id)
            assert detail["run"]["status"] == "draft"
            assert detail["run"]["supersedes_run_id"] == run1["id"]
            emp_delta = next((c for c in detail["changes_since_previous"] if c["employee_id"] == emp_id), None)
            assert emp_delta is not None and Decimal("0.00") < Decimal(emp_delta["delta_bdt"]) <= Decimal("2500.00")
            prev_detail = get_run_detail(run1["id"])
            g_old = Decimal(next(e["gross_bdt"] for e in prev_detail["employees"] if e["employee_id"] == emp_id))
            g_new = Decimal(next(e["gross_bdt"] for e in detail["employees"] if e["employee_id"] == emp_id))
            assert g_new - g_old == Decimal("2500.00")

            with db_cursor() as cur:
                old_row = cur.execute("SELECT status FROM payroll_runs WHERE id = %s", (run1["id"],)).fetchone()
                assert old_row["status"] == "superseded"

            # Stale verified run cannot be finalized via API (409)
            csrf_own = login_as(client, "owner@storyzenic.com", "StoryZenic!2026")
            r_stale = client.post(f"/payroll/api/runs/{run1['id']}/approve", headers={"X-CSRF-Token": csrf_own}, json={})
            assert r_stale.status_code == 409
        finally:
            with psycopg.connect(test_db_url, autocommit=True) as conn:
                conn.execute("UPDATE pay_items SET status = 'voided' WHERE id = %s", (pi_id,))


def test_payroll_engine_only_inserts_draft_runs():
    src = (Path(__file__).resolve().parents[1] / "app" / "payroll_engine.py").read_text(encoding="utf-8")
    inserts = re.findall(r"INSERT\s+INTO\s+payroll_runs[\s\S]*?VALUES[\s\S]*?;", src, flags=re.IGNORECASE)
    for stmt in inserts:
        assert "'draft'" in stmt
        assert "'finalized'" not in stmt
