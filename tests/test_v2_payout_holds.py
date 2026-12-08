"""Phase 3 Exit Test: Payout holds never forfeit net, skipped on run disbursement, released & paid via separate journal."""
from __future__ import annotations

from decimal import Decimal

import psycopg

from app.red_flags import unblock_red_flag
from tests.conftest import login_as


def test_payout_holds_equal_net_skipped_on_disburse_and_separate_release_journal(app, client, test_db_url, monkeypatch):
    monkeypatch.setenv("PAYROLL_ENGINE", "v2")
    month_key = "2032-08"

    with psycopg.connect(test_db_url) as conn:
        acc_id = conn.execute("SELECT id FROM users WHERE email = 'accounts@storyzenic.com'").fetchone()[0]
        ed_uid = conn.execute("SELECT id FROM users WHERE email = 'editor@storyzenic.com'").fetchone()[0]
        ed_emp = conn.execute("SELECT id FROM employees WHERE user_id = %s", (ed_uid,)).fetchone()[0]
        pm_uid = conn.execute("SELECT id FROM users WHERE email = 'pm@storyzenic.com'").fetchone()[0]
        pm_emp = conn.execute("SELECT id FROM employees WHERE user_id = %s", (pm_uid,)).fetchone()[0]
        conn.execute("UPDATE pay_items SET status = 'voided' WHERE status = 'approved' AND payroll_run_id IS NULL AND source_type = 'deduction' AND employee_id NOT IN (SELECT employee_id FROM pay_profiles WHERE status = 'active')")

        conn.execute("ALTER TABLE employee_red_flags DISABLE TRIGGER trg_employee_red_flags_no_delete")
        conn.execute("DELETE FROM employee_red_flags WHERE employee_id = %s AND work_date = DATE '2032-08-15'", (ed_emp,))
        conn.execute("ALTER TABLE employee_red_flags ENABLE TRIGGER trg_employee_red_flags_no_delete")
        rf_id = conn.execute(
            "INSERT INTO employee_red_flags (employee_id, flag_type, work_date, blocks_salary, status, created_by) VALUES (%s, 'unnotified_absence', DATE '2032-08-15', TRUE, 'open', %s) RETURNING id",
            (ed_emp, acc_id),
        ).fetchone()[0]
        conn.commit()

    csrf_acc = login_as(client, "accounts@storyzenic.com", "Accounts!2026")
    h_acc = {"X-CSRF-Token": csrf_acc}
    r_d = client.post("/payroll/api/runs", headers=h_acc, json={"month_key": month_key, "allow_future_month": True})
    assert r_d.status_code in (200, 201), r_d.get_json()
    run_id = r_d.get_json()["payroll_run"]["id"]
    assert client.post(f"/payroll/api/runs/{run_id}/verify", headers=h_acc, json={}).status_code == 200

    csrf_own = login_as(client, "owner@storyzenic.com", "StoryZenic!2026")
    h_own = {"X-CSRF-Token": csrf_own}
    r_fin = client.post(f"/payroll/api/runs/{run_id}/approve", headers=h_own, json={})
    assert r_fin.status_code == 200, r_fin.get_json()
    run_fin = r_fin.get_json()["payroll_run"]

    with app.app_context():
        from app.db import query_one

        ps_held = query_one("SELECT * FROM payslips WHERE payroll_run_id = %s AND employee_id = %s", (run_id, ed_emp))
        ps_clear = query_one("SELECT * FROM payslips WHERE payroll_run_id = %s AND employee_id = %s", (run_id, pm_emp))
        assert ps_held["payout_held"] is True
        assert ps_clear["payout_held"] is False
        # D4: Hold never forfeits earned net (SZ-004 base is 35,000.00)
        assert Decimal(str(ps_held["net_bdt"])) > Decimal("0.00")
        assert Decimal(str(run_fin["held_net_bdt"])) == Decimal(str(ps_held["net_bdt"]))

        hold = query_one("SELECT * FROM payroll_payout_holds WHERE payroll_run_id = %s AND employee_id = %s", (run_id, ed_emp))
        assert hold and hold["status"] == "held"
        assert Decimal(str(hold["held_net_bdt"])) == Decimal(str(ps_held["net_bdt"]))
        hold_id = hold["id"]

    # Paying held payout while still 'held' -> 409
    assert client.post(f"/payroll/api/holds/{hold_id}/pay", headers=h_own, json={"account_code": "1010"}).status_code == 409

    # Run disbursement pays ONLY non-held net (trial balance stays 0.00; held net stays in 2100 Payable)
    r_disb = client.post(f"/payroll/api/runs/{run_id}/disburse", headers=h_own, json={"account_code": "1010"})
    assert r_disb.status_code == 200, r_disb.get_json()
    disb_je = r_disb.get_json()["disbursement_journal_entry_id"]
    with app.app_context():
        from app.db import query_one

        jl = query_one("SELECT SUM(debit_bdt) AS dr FROM journal_lines WHERE journal_entry_id = %s", (disb_je,))
        expected_unheld = Decimal(str(run_fin["total_bdt"])) - Decimal(str(run_fin["held_net_bdt"]))
        assert Decimal(str(jl["dr"])) == expected_unheld

    assert client.get("/accounting/api/trial-balance").get_json()["difference"] == "0.00"

    # Unblock red flag -> hold status flips to 'released' -> pay hold via separate journal entry
    with app.app_context():
        unblock_red_flag(rf_id, acc_id, "valid_reason_documented", "unpaid_absence", "Verified late medical report with HR sign-off")

    r_pay_hold = client.post(f"/payroll/api/holds/{hold_id}/pay", headers=h_own, json={"account_code": "1010"})
    assert r_pay_hold.status_code == 200, r_pay_hold.get_json()
    hold_res = r_pay_hold.get_json()
    assert hold_res["hold"]["status"] == "paid"
    assert hold_res["disbursement_journal_entry_id"] != disb_je
    assert client.get("/accounting/api/trial-balance").get_json()["difference"] == "0.00"
