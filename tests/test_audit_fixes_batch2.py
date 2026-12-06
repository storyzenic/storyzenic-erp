"""Regression tests for Batch 2 audit fixes (P0-2, P0-3, P0-4, P1-3, M1)."""
from __future__ import annotations

from datetime import datetime, timezone
from decimal import Decimal

from app.db import db_cursor, query_one
from tests.conftest import login_as


def test_missing_fx_rate_rejected_never_defaults_to_one(app, client):
    csrf_acc = login_as(client, "accounts@storyzenic.com", "Accounts!2026")
    with app.app_context():
        cl = query_one("SELECT id FROM clients ORDER BY id LIMIT 1")
        before_cnt = query_one("SELECT COUNT(*) AS c FROM invoices")["c"]

    # Backdated USD invoice before any FX row exists on or before 2020-01-01 must fail 422
    r_inv = client.post(
        "/accounting/api/invoices",
        headers={"X-CSRF-Token": csrf_acc},
        json={"client_id": cl["id"], "currency": "USD", "issue_date": "2020-01-01", "total_amount": 5000, "description": "Backdated FX test"},
    )
    assert r_inv.status_code == 422
    with app.app_context():
        assert query_one("SELECT COUNT(*) AS c FROM invoices")["c"] == before_cnt

    # Manual override to 1.0 when reference rate is 120.0 must be rejected (400)
    r_bad_ov = client.post(
        "/accounting/api/invoices",
        headers={"X-CSRF-Token": csrf_acc},
        json={"client_id": cl["id"], "currency": "USD", "total_amount": 5000, "fx_rate_to_bdt": 1.0, "description": "Bad override"},
    )
    assert r_bad_ov.status_code == 400


def test_fx_settlement_tolerance_and_dual_control_override(app, client):
    csrf_acc = login_as(client, "accounts@storyzenic.com", "Accounts!2026")
    with app.app_context():
        cl = query_one("SELECT id FROM clients ORDER BY id LIMIT 1")

    r_inv = client.post(
        "/accounting/api/invoices",
        headers={"X-CSRF-Token": csrf_acc},
        json={"client_id": cl["id"], "currency": "USD", "total_amount": 1000, "fx_rate_to_bdt": 120.0, "description": "FX Loss Guard"},
    )
    assert r_inv.status_code == 201
    inv_id = r_inv.get_json()["invoice"]["id"]

    # Settling $1000 USD for 1 BDT (-99.999% loss) must be rejected (422) without dual-control
    r_wipe = client.post(
        f"/accounting/api/invoices/{inv_id}/pay",
        headers={"X-CSRF-Token": csrf_acc},
        json={"channel": "Wise", "amount_received_fx": 1000, "actual_bdt_received": 1},
    )
    assert r_wipe.status_code == 422
    assert r_wipe.get_json()["approval_required"] is True
    with app.app_context():
        assert query_one("SELECT status FROM invoices WHERE id = %s", (inv_id,))["status"] == "sent"

    # Submitting with request_approval=True queues approval; creator cannot self-approve
    r_req = client.post(
        f"/accounting/api/invoices/{inv_id}/pay",
        headers={"X-CSRF-Token": csrf_acc},
        json={"channel": "Wise", "amount_received_fx": 1000, "actual_bdt_received": 90000, "request_approval": True, "reason": "Distressed client settlement agreement"},
    )
    assert r_req.status_code == 202
    appr_id = r_req.get_json()["approval_id"]
    assert client.post(f"/admin/api/approvals/{appr_id}/decide", headers={"X-CSRF-Token": csrf_acc}, json={"decision": "approved"}).status_code == 403

    csrf_own = login_as(client, "owner@storyzenic.com", "StoryZenic!2026")
    r_dec = client.post(f"/admin/api/approvals/{appr_id}/decide", headers={"X-CSRF-Token": csrf_own}, json={"decision": "approved"})
    assert r_dec.status_code == 200
    with app.app_context():
        assert query_one("SELECT status FROM invoices WHERE id = %s", (inv_id,))["status"] == "paid"
    assert client.get("/accounting/api/trial-balance").get_json()["difference"] == "0.00"


def test_payroll_disbursement_rejects_revenue_account_and_allows_cash(app, client):
    csrf_acc = login_as(client, "accounts@storyzenic.com", "Accounts!2026")
    r_run = client.post(
        "/payroll/api/runs",
        headers={"X-CSRF-Token": csrf_acc},
        json={"month_key": "2027-02", "allow_future_month": True},
    )
    assert r_run.status_code == 201
    run_id = r_run.get_json()["payroll_run"]["id"]

    # Crediting Revenue account 4000 instead of Cash/Bank MUST be rejected (400)
    r_bad = client.post(
        f"/payroll/api/runs/{run_id}/disburse",
        headers={"X-CSRF-Token": csrf_acc},
        json={"account_code": "4000"},
    )
    assert r_bad.status_code == 400
    with app.app_context():
        assert query_one("SELECT status FROM payroll_runs WHERE id = %s", (run_id,))["status"] == "finalized"

    # Owner approves and disburses via 1010 Cash & Bank -> succeeds and keeps TB zero
    csrf_own = login_as(client, "owner@storyzenic.com", "StoryZenic!2026")
    assert client.post(f"/payroll/api/runs/{run_id}/approve", headers={"X-CSRF-Token": csrf_own}, json={}).status_code == 200
    r_ok = client.post(
        f"/payroll/api/runs/{run_id}/disburse",
        headers={"X-CSRF-Token": csrf_own},
        json={"account_code": "1010"},
    )
    assert r_ok.status_code == 200
    assert r_ok.get_json()["payroll_run"]["status"] == "paid"
    assert client.get("/accounting/api/trial-balance").get_json()["difference"] == "0.00"


def test_credit_notes_reconcile_open_ar_and_trial_balance_ignores_voided_entries(app, client):
    csrf_own = login_as(client, "owner@storyzenic.com", "StoryZenic!2026")
    with app.app_context():
        cl = query_one("SELECT id FROM clients ORDER BY id LIMIT 1")
        acc_ret = query_one("SELECT id FROM accounts WHERE code = '4000'")
        acc_ar = query_one("SELECT id FROM accounts WHERE code = '1100'")

    # Issue $1,000 retainer invoice @ 120 = 120,000 BDT
    r_inv = client.post(
        "/accounting/api/invoices",
        headers={"X-CSRF-Token": csrf_own},
        json={"client_id": cl["id"], "currency": "USD", "total_amount": 1000, "fx_rate_to_bdt": 120.0, "milestone_type": "retainer", "description": "CN AR Rec"},
    )
    assert r_inv.status_code == 201
    inv_id = r_inv.get_json()["invoice"]["id"]

    # Partial settlement: $400 USD (48,000 BDT) -> remaining AR = $600 (72,000 BDT)
    assert client.post(
        f"/accounting/api/invoices/{inv_id}/pay",
        headers={"X-CSRF-Token": csrf_own},
        json={"channel": "Wise", "amount_received_fx": 400, "actual_bdt_received": 48000},
    ).status_code == 201

    # Credit note for $200 USD (24,000 BDT) -> must debit 4000 (not 4010) and leave $400 (48,000 BDT) open
    r_cn1 = client.post(
        "/accounting/api/credit-notes",
        headers={"X-CSRF-Token": csrf_own},
        json={"invoice_id": inv_id, "amount_fx": 200, "refund_channel": "ar_credit", "reason": "Scope reduction"},
    )
    assert r_cn1.status_code == 201
    cn1_je = r_cn1.get_json()["credit_note"]["journal_entry_id"]
    with app.app_context():
        dr_line = query_one("SELECT account_id FROM journal_lines WHERE journal_entry_id = %s AND debit_bdt > 0", (cn1_je,))
        assert dr_line["account_id"] == acc_ret["id"]

    # Over-credit ($500 > $400 remaining) must be rejected 400
    assert client.post(
        "/accounting/api/credit-notes",
        headers={"X-CSRF-Token": csrf_own},
        json={"invoice_id": inv_id, "amount_fx": 500, "refund_channel": "ar_credit", "reason": "Too big"},
    ).status_code == 400

    # Settle exact Open AR before and after final credit note
    bi_before = client.get("/bi/api/summary?currency=BDT").get_json()
    open_ar_before = Decimal(str(bi_before["kpis"]["open_ar_bdt"]))

    # Final credit note $400 -> closes invoice status to 'paid' and reduces Open AR by 48,000 BDT
    r_cn2 = client.post(
        "/accounting/api/credit-notes",
        headers={"X-CSRF-Token": csrf_own},
        json={"invoice_id": inv_id, "amount_fx": 400, "refund_channel": "ar_credit", "reason": "Close remainder"},
    )
    # cumulative credits on the invoice (72,000 BDT) exceed the approval threshold: a second person must approve (R-B-05)
    assert r_cn2.status_code == 202
    csrf_acc2 = login_as(client, "accounts@storyzenic.com", "Accounts!2026")
    assert client.post(
        f"/admin/api/approvals/{r_cn2.get_json()['approval_id']}/decide",
        headers={"X-CSRF-Token": csrf_acc2},
        json={"decision": "approved"},
    ).status_code == 200
    csrf_own = login_as(client, "owner@storyzenic.com", "StoryZenic!2026")
    with app.app_context():
        assert query_one("SELECT status FROM invoices WHERE id = %s", (inv_id,))["status"] == "paid"

    bi_after = client.get("/bi/api/summary?currency=BDT").get_json()
    open_ar_after = Decimal(str(bi_after["kpis"]["open_ar_bdt"]))
    assert open_ar_before - open_ar_after == Decimal("48000.00")

    # M1: Trial Balance must ignore 'voided' journal_entries lines
    tb_before = client.get("/accounting/api/trial-balance").get_json()
    with app.app_context(), db_cursor(commit=True) as cur:
        cur.execute(
            "INSERT INTO journal_entries (entry_number, entry_date, reference_type, description, status) VALUES ('JE-VOIDED-M1', %s, 'test_void', 'Voided test JE', 'voided') RETURNING id",
            (datetime.now(timezone.utc).date(),),
        )
        vje_id = cur.fetchone()["id"]
        cur.execute(
            "INSERT INTO journal_lines (journal_entry_id, account_id, debit_bdt, credit_bdt, currency, amount_fx, fx_rate) VALUES (%s, %s, 999999.00, 0, 'BDT', 999999.00, 1), (%s, %s, 0, 999999.00, 'BDT', 999999.00, 1)",
            (vje_id, acc_ar["id"], vje_id, acc_ret["id"]),
        )
    tb_after = client.get("/accounting/api/trial-balance").get_json()
    assert tb_after["total_debit"] == tb_before["total_debit"]
    assert tb_after["total_credit"] == tb_before["total_credit"]
