"""Round-3 remediation tests for audit area B (R3-B-01 .. R3-B-11)."""
from __future__ import annotations

from datetime import timedelta
from decimal import Decimal

import pytest

from app.blueprints.accounting import MissingFXRateError, resolve_fx_rate
from app.db import db_cursor
from app.utils import today_dhaka
from tests.test_remediation2_b import (
    OWNER,
    R2_ACC_A,
    R2_ACC_B,
    _add_item,
    _add_profile,
    _all,
    _archive_employee,
    _decide,
    _delete_fx,
    _ensure_staff_advance_capacity,
    _ensure_user,
    _exec,
    _fx_sandbox,
    _insert_fx,
    _login,
    _make_invoice,
    _new_employee,
    _one,
    _set_flat_tax,
    _tb_diff,
    _user_id,
)

R3_PASSWORD = "R3-Test-Passw0rd!"
R3_ACC = ("r3-acc@example.test", R3_PASSWORD)
R3_ACC_B = ("r3-acc-b@example.test", R3_PASSWORD)


@pytest.fixture(autouse=True)
def _r3_users(app):
    _ensure_user(app, R2_ACC_A)
    _ensure_user(app, R2_ACC_B)
    _ensure_user(app, R3_ACC)
    _ensure_user(app, R3_ACC_B)


def _account_id(app, code: str) -> int:
    return _one(app, "SELECT id FROM accounts WHERE code = %s", (code,))["id"]


def _sub_body(**extra):
    body = {
        "vendor_name": "R3 SaaS",
        "domain": "r3-saas.example",
        "cost": 10,
        "currency": "USD",
        "billing_cycle": "monthly",
        "renewal_date": (today_dhaka() + timedelta(days=12)).isoformat(),
        "seats_total": 1,
    }
    body.update(extra)
    return body


def test_r3_b_01_subscription_terms_need_approval_and_cash_accounts_only(app, client):
    hdr_a = _login(client, R2_ACC_A)
    ar_id = _account_id(app, "1100")
    cash_id = _account_id(app, "1010")
    assert client.post("/accounting/api/subscriptions", headers=hdr_a, json=_sub_body(payment_account_id=ar_id)).status_code == 400

    created = client.post("/accounting/api/subscriptions", headers=hdr_a, json=_sub_body(payment_account_id=cash_id, domain="r3-saas-cash.example"))
    assert created.status_code == 201, created.get_json()
    sub_id = created.get_json()["subscription"]["id"]
    assert created.get_json()["approval_required"] is True
    assert _one(app, "SELECT terms_approved FROM subscriptions WHERE id = %s", (sub_id,))["terms_approved"] is False
    blocked = client.post(f"/accounting/api/subscriptions/{sub_id}/pay", headers=hdr_a, json={})
    assert blocked.status_code == 409 and "approved" in blocked.get_json()["error"]

    assert _decide(client, hdr_a, created.get_json()["approval_id"]).status_code == 403
    hdr_b = _login(client, R2_ACC_B)
    assert _decide(client, hdr_b, created.get_json()["approval_id"]).status_code == 200
    assert _one(app, "SELECT terms_approved, cost FROM subscriptions WHERE id = %s", (sub_id,))["terms_approved"] is True

    hdr_fresh = _login(client, R3_ACC)
    paid = client.post(f"/accounting/api/subscriptions/{sub_id}/pay", headers=hdr_fresh, json={})
    assert paid.status_code == 200, paid.get_json()
    lines = {
        r["code"]: r
        for r in _all(
            app,
            """
            SELECT a.code, jl.credit_bdt FROM journal_lines jl
            JOIN accounts a ON a.id = jl.account_id
            WHERE jl.journal_entry_id = %s AND jl.credit_bdt > 0
            """,
            (paid.get_json()["journal_entry_id"],),
        )
    }
    assert "1010" in lines and "1100" not in lines
    assert _one(app, "SELECT source FROM expenses WHERE id = %s", (paid.get_json()["expense_id"],))["source"] == "subscription_renewal"

    # A renewal above the expense threshold (or on top of the rolling window) waits for a second person,
    # and apply refuses if the locked cost is no longer the cost that was reviewed.
    hdr_a = _login(client, R2_ACC_A)
    big = client.post(
        "/accounting/api/subscriptions",
        headers=hdr_a,
        json=_sub_body(cost=1000, currency="USD", domain="r3-saas-big.example", vendor_name="R3 Big"),
    )
    assert big.status_code == 201
    big_id = big.get_json()["subscription"]["id"]
    hdr_o = _login(client, OWNER)
    assert _decide(client, hdr_o, big.get_json()["approval_id"]).status_code == 200
    hdr_a = _login(client, R2_ACC_A)
    queued = client.post(f"/accounting/api/subscriptions/{big_id}/pay", headers=hdr_a, json={})
    assert queued.status_code == 202 and queued.get_json()["approval_required"] is True
    _exec(app, "UPDATE subscriptions SET cost = 10 WHERE id = %s", (big_id,))
    hdr_b = _login(client, R2_ACC_B)
    refused = _decide(client, hdr_b, queued.get_json()["approval_id"])
    assert refused.status_code == 400 and "changed" in refused.get_json()["error"]
    assert _one(app, "SELECT COUNT(*) AS c FROM journal_entries WHERE reference_type = 'subscription' AND reference_id = %s", (big_id,))["c"] == 0
    assert _tb_diff(client) == "0.00"


def test_r3_b_02_subscription_category_cannot_skip_the_rolling_cap(app, client):
    hdr = _login(client, R3_ACC_B)
    first = client.post(
        "/accounting/api/expenses",
        headers=hdr,
        json={"description": "R3 cat bypass A", "amount": 40000, "category": "subscription"},
    )
    assert first.status_code == 201 and first.get_json()["expense"]["status"] == "paid"
    assert first.get_json()["expense"]["source"] == "manual"
    second = client.post(
        "/accounting/api/expenses",
        headers=hdr,
        json={"description": "R3 cat bypass B", "amount": 40000, "category": "Subscription"},
    )
    assert second.status_code == 201
    body = second.get_json()
    assert body["approval_required"] is True and body["expense"]["status"] == "pending"
    assert _tb_diff(client) == "0.00"


def test_r3_b_03_fx_max_age_applies_to_backdated_documents(app, client):
    today = today_dhaka()
    with _fx_sandbox(app, "GBP"):
        _insert_fx(app, "GBP", 150, today - timedelta(days=20))
        with app.app_context():
            with pytest.raises(MissingFXRateError, match="days old"):
                resolve_fx_rate("GBP")
            with pytest.raises(MissingFXRateError, match="days old"):
                resolve_fx_rate("GBP", as_of=today - timedelta(days=1))
        hdr = _login(client, R2_ACC_A)
        stale = client.post(
            "/accounting/api/expenses",
            headers=hdr,
            json={"description": "R3 stale yesterday", "amount": 5, "currency": "GBP", "expense_date": (today - timedelta(days=1)).isoformat()},
        )
        assert stale.status_code == 422 and "days old" in stale.get_json()["error"]

    with _fx_sandbox(app, "GBP"):
        _insert_fx(app, "GBP", 140, today - timedelta(days=45))
        with app.app_context():
            assert resolve_fx_rate("GBP", as_of=today - timedelta(days=40)) == Decimal("140.0000")
        hdr = _login(client, R2_ACC_A)
        ok = client.post(
            "/accounting/api/expenses",
            headers=hdr,
            json={"description": "R3 historical GBP", "amount": 5, "currency": "GBP", "expense_date": (today - timedelta(days=40)).isoformat()},
        )
        assert ok.status_code == 201, ok.get_json()
        assert Decimal(str(ok.get_json()["expense"]["fx_rate_to_bdt"])) == Decimal("140.0000")
    assert _tb_diff(client) == "0.00"


def test_r3_b_04_fx_approvals_are_deduped_and_rechecked(app, client):
    today = today_dhaka()
    url = "/accounting/api/fx-rates"
    try:
        _fx_rate_dedupe_and_recheck(app, client, today, url)
    finally:
        _exec(
            app,
            """
            UPDATE approvals SET status = 'rejected', decision_note = 'r3 cleanup', decided_at = (NOW() AT TIME ZONE 'UTC')
            WHERE entity_type = 'fx_rate_change' AND status = 'pending'
              AND payload_json->>'currency' = 'GBP'
            """,
        )


def _fx_rate_dedupe_and_recheck(app, client, today, url):
    with _fx_sandbox(app, "GBP"):
        hdr_a = _login(client, R2_ACC_A)
        first = client.post(url, headers=hdr_a, json={"currency": "GBP", "rate_to_bdt": 150, "reason": "first GBP"})
        assert first.status_code == 202
        other = client.post(url, headers=hdr_a, json={"currency": "GBP", "rate_to_bdt": 500, "reason": "also first"})
        assert other.status_code == 409
        other_day = client.post(
            url,
            headers=hdr_a,
            json={"currency": "GBP", "rate_to_bdt": 500, "effective_date": (today - timedelta(days=1)).isoformat(), "reason": "first on another day"},
        )
        assert other_day.status_code == 202 and other_day.get_json()["approval_id"] != first.get_json()["approval_id"]
        hdr_o = _login(client, OWNER)
        assert _decide(client, hdr_o, first.get_json()["approval_id"]).status_code == 200
        stale = _decide(client, hdr_o, other_day.get_json()["approval_id"])
        assert stale.status_code == 400 and "first rate" in stale.get_json()["error"]
        assert _one(app, "SELECT COUNT(*) AS c FROM fx_rates WHERE currency = 'GBP'")["c"] == 1

    with _fx_sandbox(app, "GBP"):
        _insert_fx(app, "GBP", 100, today - timedelta(days=10))
        hdr_a = _login(client, R2_ACC_A)
        queued = client.post(
            url,
            headers=hdr_a,
            json={"currency": "GBP", "rate_to_bdt": 112, "reason": "twelve percent move"},
        )
        assert queued.status_code == 202, queued.get_json()
        _insert_fx(app, "GBP", 90, today - timedelta(days=1))
        hdr_o = _login(client, OWNER)
        refused = _decide(client, hdr_o, queued.get_json()["approval_id"])
        assert refused.status_code == 400 and "neighbours" in refused.get_json()["error"]
        assert _one(app, "SELECT rate_to_bdt FROM fx_rates WHERE currency = 'GBP' AND effective_date = %s", (today,)) is None
        _delete_fx(app, "GBP", [today - timedelta(days=1)])


def test_r3_b_05_payroll_accrual_uses_month_end(app, client):
    from app.blueprints.payroll import execute_payroll_run_void

    emp = _new_employee(app, "FX305")
    _add_profile(app, emp, 100, "2024-01-01", "2024-12-31", currency="EUR")
    _insert_fx(app, "EUR", 100, today_dhaka().replace(year=2024, month=8, day=20))
    hdr = _login(client, R2_ACC_A)
    try:
        run = client.post("/payroll/api/runs", headers=hdr, json={"month_key": "2024-08"})
        assert run.status_code == 201, run.get_json()
        run_id = run.get_json()["payroll_run"]["id"]
        je = _one(app, "SELECT entry_date FROM journal_entries WHERE id = %s", (run.get_json()["payroll_run"]["journal_entry_id"],))
        assert je["entry_date"].isoformat() == "2024-08-31"
        slip = _one(app, "SELECT gross_bdt FROM payslips WHERE payroll_run_id = %s AND employee_id = %s", (run_id, emp))
        assert slip["gross_bdt"] == Decimal("10000.00")
        _exec(app, "UPDATE pay_profiles SET effective_to = '2024-08-31' WHERE employee_id = %s", (emp,))
        _exec(
            app,
            """
            INSERT INTO accounting_periods (period_key, fiscal_year, start_date, end_date, status)
            VALUES ('FY2024-25', 'FY2024-25', '2024-07-01', '2025-06-30', 'closed')
            ON CONFLICT (period_key) DO UPDATE SET status = 'closed'
            """,
        )
        emp2 = _new_employee(app, "FX305B")
        _add_profile(app, emp2, 5000, "2024-09-01", "2024-09-30")
        closed = client.post("/payroll/api/runs", headers=hdr, json={"month_key": "2024-09"})
        assert closed.status_code == 409 and "closed" in closed.get_json()["error"].lower()
        assert _one(app, "SELECT COUNT(*) AS c FROM payroll_runs WHERE month_key = '2024-09' AND status <> 'voided'")["c"] == 0
    finally:
        _delete_fx(app, "EUR", [today_dhaka().replace(year=2024, month=8, day=20)])
        _exec(app, "UPDATE accounting_periods SET status = 'open' WHERE period_key = 'FY2024-25'")
        row = _one(app, "SELECT id FROM payroll_runs WHERE month_key = '2024-08' AND status <> 'voided'")
        if row:
            with app.app_context(), db_cursor(commit=True) as cur:
                execute_payroll_run_void(cur, row["id"], _user_id(app, OWNER[0]), "r3 cleanup")
        _archive_employee(app, emp)
        leftover = _one(app, "SELECT id FROM employees WHERE employee_code = 'R2-FX305B' AND status = 'active'")
        if leftover:
            _archive_employee(app, leftover["id"])
    assert _tb_diff(client) == "0.00"


def test_r3_b_06_slab_tds_stacks_one_offs_across_the_fiscal_year(app, client):
    _set_flat_tax(app, 0)
    _exec(app, "DELETE FROM module_settings WHERE module_key = 'payroll' AND setting_key = 'tax_slabs_bdt'")
    emp = _new_employee(app, "TDS306", bank=True)
    _add_profile(app, emp, 50000, "2023-01-01", "2023-12-31")
    hdr_o = _login(client, OWNER)
    try:
        july_item = _add_item(app, emp, 200000, description="July bonus", creator_id=_user_id(app, R2_ACC_A[0]))
        july = client.post("/payroll/api/runs", headers=hdr_o, json={"month_key": "2023-07"})
        assert july.status_code == 201, july.get_json()
        july_tax = Decimal(_one(app, "SELECT snapshot_json FROM payslips WHERE employee_id = %s AND month_key = '2023-07'", (emp,))["snapshot_json"]["tax_bdt"])
        assert july_tax == Decimal("24166.67")
        assert _one(app, "SELECT payroll_run_id FROM pay_items WHERE id = %s", (july_item,))["payroll_run_id"] is not None

        _add_item(app, emp, 200000, description="August bonus", creator_id=_user_id(app, R2_ACC_A[0]))
        august = client.post("/payroll/api/runs", headers=hdr_o, json={"month_key": "2023-08"})
        assert august.status_code == 201, august.get_json()
        august_tax = Decimal(_one(app, "SELECT snapshot_json FROM payslips WHERE employee_id = %s AND month_key = '2023-08'", (emp,))["snapshot_json"]["tax_bdt"])
        assert august_tax == Decimal("31666.67")
    finally:
        for month in ("2023-07", "2023-08"):
            row = _one(app, "SELECT id FROM payroll_runs WHERE month_key = %s AND status <> 'voided'", (month,))
            if row:
                from app.blueprints.payroll import execute_payroll_run_void

                with app.app_context(), db_cursor(commit=True) as cur:
                    execute_payroll_run_void(cur, row["id"], _user_id(app, OWNER[0]), "r3 tds cleanup")
        _archive_employee(app, emp)
    assert _tb_diff(client) == "0.00"


def test_r3_b_07_cash_and_fx_reports_include_refunds(app, client):
    from app.analytics_service import cash_collected_bdt, compute_bi_analytics

    hdr_a = _login(client, R2_ACC_A)
    inv = _make_invoice(client, hdr_a, app, amount=1000)
    assert client.post(
        f"/accounting/api/invoices/{inv['id']}/pay",
        headers=hdr_a,
        json={"channel": "Bank", "actual_bdt_received": 118000, "reference_code": "R3-07"},
    ).status_code == 201
    with app.app_context():
        before_cash = cash_collected_bdt()
        before_bi = compute_bi_analytics("all")
    body = {
        "invoice_id": inv["id"],
        "amount_fx": 500,
        "reason": "r3 refund",
        "refund_channel": "Bank",
        "refund_reference": "R3-07-R",
        "actual_bdt_refunded": 58000,
    }
    queued = client.post("/accounting/api/credit-notes", headers=hdr_a, json=body)
    assert queued.status_code == 202, queued.get_json()
    hdr_o = _login(client, OWNER)
    assert _decide(client, hdr_o, queued.get_json()["approval_id"]).status_code == 200
    ym = today_dhaka().strftime("%Y-%m")
    with app.app_context():
        after_cash = cash_collected_bdt()
        after_bi = compute_bi_analytics("all")
    assert before_cash - after_cash == Decimal("58000.00")
    assert round(before_bi["kpis"]["cash_display"] - after_bi["kpis"]["cash_display"], 2) == 58000.00
    before_month = next(r for r in before_bi["bookings_vs_earned"] if r["period"] == ym and r["kind"] == "actual")
    after_month = next(r for r in after_bi["bookings_vs_earned"] if r["period"] == ym and r["kind"] == "actual")
    assert round(before_month["cash_collected"] - after_month["cash_collected"], 2) == 58000.00
    assert round(before_month["earned"] - after_month["earned"], 2) == 60000.00
    before_fx = next((r["net_fx_bdt"] for r in before_bi["fx_trend"] if r["period"] == ym), 0.0)
    after_fx = next(r["net_fx_bdt"] for r in after_bi["fx_trend"] if r["period"] == ym)
    assert round(after_fx - before_fx, 2) == 2000.00
    assert _tb_diff(client) == "0.00"


def test_r3_b_08_tds_remittances_use_a_rolling_cap_and_one_pending_challan(app, client):
    from app.blueprints.accounting import post_balanced_journal

    with app.app_context(), db_cursor(commit=True) as cur:
        cur.execute("SELECT id, code FROM accounts WHERE code IN ('5000', '2200')")
        acc = {r["code"]: r["id"] for r in cur.fetchall()}
        post_balanced_journal(
            cur, today_dhaka(), "r3_test", None, "R3 seed TDS payable",
            [
                {"account_id": acc["5000"], "debit_bdt": 200000, "credit_bdt": 0, "currency": "BDT", "amount_fx": 200000, "fx_rate": 1},
                {"account_id": acc["2200"], "debit_bdt": 0, "credit_bdt": 200000, "currency": "BDT", "amount_fx": 200000, "fx_rate": 1},
            ],
            None,
        )
    hdr_a = _login(client, R3_ACC)
    first = client.post("/payroll/api/tds/remit", headers=hdr_a, json={"amount_bdt": 50000, "reference": "R3-CH-1"})
    assert first.status_code == 201, first.get_json()
    second = client.post("/payroll/api/tds/remit", headers=hdr_a, json={"amount_bdt": 50000, "reference": "R3-CH-2"})
    assert second.status_code == 202 and second.get_json()["approval_required"] is True
    dup = client.post("/payroll/api/tds/remit", headers=hdr_a, json={"amount_bdt": 40000, "reference": "R3-CH-2"})
    assert dup.status_code == 409
    balance = Decimal(str(_one(
        app,
        """
        SELECT COALESCE(SUM(jl.credit_bdt - jl.debit_bdt), 0) AS bal
        FROM journal_lines jl
        JOIN journal_entries je ON je.id = jl.journal_entry_id
        JOIN accounts a ON a.id = jl.account_id
        WHERE a.code = '2200' AND je.status = 'posted'
        """,
    )["bal"]))
    too_much = client.post(
        "/payroll/api/tds/remit",
        headers=hdr_a,
        json={"amount_bdt": str(balance), "reference": "R3-CH-3"},
    )
    assert too_much.status_code == 409 and "pending" in too_much.get_json()["error"]
    hdr_b = _login(client, R2_ACC_B)
    assert _decide(client, hdr_b, second.get_json()["approval_id"]).status_code == 200
    assert _one(app, "SELECT amount_bdt FROM tds_remittances WHERE reference = 'R3-CH-2'")["amount_bdt"] == Decimal("50000.00")
    assert _tb_diff(client) == "0.00"


def test_r3_b_09_open_month_is_owner_only_and_locks_missing_days(app, client):
    from app.blueprints.payroll import execute_payroll_run_void

    month = today_dhaka().strftime("%Y-%m")
    emp = _new_employee(app, "OPEN309")
    _add_profile(app, emp, 8000, "2023-01-01")
    hdr_a = _login(client, R2_ACC_A)
    denied = client.post("/payroll/api/runs", headers=hdr_a, json={"month_key": month, "allow_open_month": True})
    assert denied.status_code == 403
    hdr_o = _login(client, OWNER)
    run_id = None
    try:
        created = client.post("/payroll/api/runs", headers=hdr_o, json={"month_key": month, "allow_open_month": True})
        assert created.status_code == 201, created.get_json()
        run_id = created.get_json()["payroll_run"]["id"]
        held = _all(
            app,
            "SELECT locked_by_payroll, status FROM attendance_days WHERE employee_id = %s AND status = 'payroll_hold'",
            (emp,),
        )
        assert held and all(row["locked_by_payroll"] is True for row in held)
    finally:
        if run_id:
            with app.app_context(), db_cursor(commit=True) as cur:
                execute_payroll_run_void(cur, run_id, _user_id(app, OWNER[0]), "r3 open month cleanup")
        _archive_employee(app, emp)
    assert _one(app, "SELECT COUNT(*) AS c FROM attendance_days WHERE employee_id = %s AND status = 'payroll_hold'", (emp,))["c"] == 0
    assert _tb_diff(client) == "0.00"


def test_r3_b_10_payee_cannot_disburse_after_someone_else_approves(app, client):
    from app.blueprints.payroll import execute_payroll_run_void

    uid_b = _user_id(app, R3_ACC_B[0])
    emp = _new_employee(app, "PAY310", user_id=uid_b)
    _add_profile(app, emp, 9000, "2024-01-01", "2024-12-31")
    hdr_a = _login(client, R2_ACC_A)
    created = client.post("/payroll/api/runs", headers=hdr_a, json={"month_key": "2024-11"})
    assert created.status_code == 201, created.get_json()
    run_id = created.get_json()["payroll_run"]["id"]
    try:
        hdr_o = _login(client, OWNER)
        assert client.post(f"/payroll/api/runs/{run_id}/approve", headers=hdr_o, json={}).status_code == 200
        hdr_b = _login(client, R3_ACC_B)
        denied = client.post(f"/payroll/api/runs/{run_id}/disburse", headers=hdr_b, json={})
        assert denied.status_code == 403 and "disburse" in denied.get_json()["error"]
        assert _one(app, "SELECT status FROM payroll_runs WHERE id = %s", (run_id,))["status"] == "finalized"
        hdr_a = _login(client, R2_ACC_A)
        assert client.post(f"/payroll/api/runs/{run_id}/disburse", headers=hdr_a, json={}).status_code == 200
    finally:
        with app.app_context(), db_cursor(commit=True) as cur:
            execute_payroll_run_void(cur, run_id, _user_id(app, OWNER[0]), "r3 payee cleanup")
        _archive_employee(app, emp)
    assert _tb_diff(client) == "0.00"


def test_r3_b_11_advance_recovery_uses_a_closed_kind_and_debit_capacity(app, client):
    from app.blueprints.payroll import execute_payroll_run_void

    emp = _new_employee(app, "ADV311")
    _add_profile(app, emp, 20000, "2024-01-01", "2024-12-31")
    _add_item(app, emp, 400, source="deduction", description="loaner laptop deduction", kind="equipment")
    _add_item(app, emp, 250, source="deduction", description="advanced overtime clawback", kind="")
    _ensure_staff_advance_capacity(app, Decimal("300.00"))
    _add_item(app, emp, 300, source="deduction", description="Salary recovery", kind="staff_advance")
    hdr = _login(client, OWNER)
    created = client.post("/payroll/api/runs", headers=hdr, json={"month_key": "2024-10"})
    assert created.status_code == 201, created.get_json()
    run_id = created.get_json()["payroll_run"]["id"]
    try:
        lines = {
            r["code"]: r
            for r in _all(
                app,
                """
                SELECT a.code, SUM(jl.credit_bdt) AS credit_bdt
                FROM journal_lines jl JOIN accounts a ON a.id = jl.account_id
                WHERE jl.journal_entry_id = %s GROUP BY a.code
                """,
                (created.get_json()["payroll_run"]["journal_entry_id"],),
            )
        }
        assert lines["1300"]["credit_bdt"] == Decimal("300.00")
        assert lines["5000"]["credit_bdt"] >= Decimal("650.00")
    finally:
        with app.app_context(), db_cursor(commit=True) as cur:
            execute_payroll_run_void(cur, run_id, _user_id(app, OWNER[0]), "r3 advance cleanup")
        _archive_employee(app, emp)
    assert _tb_diff(client) == "0.00"
