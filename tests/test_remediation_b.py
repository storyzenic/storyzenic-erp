"""Remediation tests for audit area B (accounting, payroll, enterprise, approvals, PDF, BI, assets, capacity, clients)."""
from __future__ import annotations

from datetime import timedelta
from decimal import Decimal
import re

import psycopg
import pytest

from app.blueprints.accounting import (
    JournalPostingError,
    derive_period_range,
    execute_invoice_void,
    post_balanced_journal,
    resolve_fx_rate,
)
from app.db import db_cursor, query_all, query_one
from app.utils import today_dhaka
from tests.conftest import login_as

OWNER = ("owner@storyzenic.com", "StoryZenic!2026")
ACCOUNTS = ("accounts@storyzenic.com", "Accounts!2026")
PM = ("pm@storyzenic.com", "PM!2026")
EDITOR = ("editor@storyzenic.com", "Editor!2026")


def _login(client, who):
    return {"X-CSRF-Token": login_as(client, *who)}


def _first_client_id(app) -> int:
    with app.app_context():
        return query_one("SELECT id FROM clients ORDER BY id LIMIT 1")["id"]


def _make_invoice(client, hdr, app, amount=1000, currency="USD", **extra) -> dict:
    body = {"client_id": _first_client_id(app), "currency": currency, "total_amount": amount, "description": "B remediation", **extra}
    if currency == "USD" and "fx_rate_to_bdt" not in body:
        body["fx_rate_to_bdt"] = 120.0
    r = client.post("/accounting/api/invoices", headers=hdr, json=body)
    assert r.status_code == 201, r.get_json()
    return r.get_json()["invoice"]


def _pay(client, hdr, inv_id, **kw):
    body = {"channel": "Bank", "actual_bdt_received": 120000, **kw}
    return client.post(f"/accounting/api/invoices/{inv_id}/pay", headers=hdr, json=body)


def _tb_diff(client) -> str:
    return client.get("/accounting/api/trial-balance").get_json()["difference"]


# ---------------------------------------------------------------- B-02 invoice void vs credit notes
def test_b02_void_blocked_when_credit_note_exists_and_commission_cancelled(app, client):
    hdr = _login(client, ACCOUNTS)
    inv = _make_invoice(client, hdr, app, amount=100)
    r_cn = client.post("/accounting/api/credit-notes", headers=hdr, json={"invoice_id": inv["id"], "amount_fx": 10, "reason": "scope", "refund_channel": "ar_credit"})
    assert r_cn.status_code == 201
    r_void = client.post(f"/accounting/api/invoices/{inv['id']}/void-request", headers=hdr, json={"reason": "dup"})
    assert r_void.status_code == 409 and "credit note" in r_void.get_json()["error"].lower()
    with app.app_context(), db_cursor(commit=True) as cur:
        with pytest.raises(ValueError, match="credit notes"):
            execute_invoice_void(cur, inv["id"], 1, "x")

    inv2 = _make_invoice(client, hdr, app, amount=100)
    with app.app_context(), db_cursor(commit=True) as cur:
        cur.execute("SELECT id FROM users WHERE email = 'owner@storyzenic.com'")
        owner_id = cur.fetchone()["id"]
        cur.execute(
            "INSERT INTO commissions (invoice_id, bd_user_id, base_amount, commission_amount, status) VALUES (%s, %s, 100, 10, 'pending') RETURNING id",
            (inv2["id"], owner_id),
        )
        comm_id = cur.fetchone()["id"]
    appr = client.post(f"/accounting/api/invoices/{inv2['id']}/void-request", headers=hdr, json={"reason": "dup"}).get_json()["approval_id"]
    hdr_o = _login(client, OWNER)
    assert client.post(f"/admin/api/approvals/{appr}/decide", headers=hdr_o, json={"decision": "approved"}).status_code == 200
    with app.app_context():
        assert query_one("SELECT status FROM commissions WHERE id = %s", (comm_id,))["status"] == "cancelled"
        je = query_one("SELECT id FROM journal_entries WHERE reference_type = 'invoice_void' AND reference_id = %s", (inv2["id"],))
        orig = query_one("SELECT journal_entry_id FROM invoices WHERE id = %s", (inv2["id"],))["journal_entry_id"]
        assert je is not None
        with pytest.raises(psycopg.errors.UniqueViolation), db_cursor(commit=True) as cur:
            cur.execute(
                "INSERT INTO journal_entries (entry_number, entry_date, reference_type, description, reversed_entry_id) VALUES ('JE-DUP-REV-B02', CURRENT_DATE, 'x', 'dup reversal', %s)",
                (orig,),
            )


# ---------------------------------------------------------------- B-03 FX rate endpoint
def test_b03_fx_rate_validation_and_append_only(app, client):
    hdr = _login(client, ACCOUNTS)
    today = today_dhaka()
    url = "/accounting/api/fx-rates"
    assert client.post(url, headers=hdr, json={"currency": "EUR"}).status_code == 400
    assert client.post(url, headers=hdr, json={"currency": "EUR", "rate_to_bdt": ""}).status_code == 400
    assert client.post(url, headers=hdr, json={"currency": "BDT", "rate_to_bdt": 5}).status_code == 400
    assert client.post(url, headers=hdr, json={"currency": "EUR", "rate_to_bdt": "abc"}).status_code == 400
    fut = (today + timedelta(days=2)).isoformat()
    assert client.post(url, headers=hdr, json={"currency": "EUR", "rate_to_bdt": 131, "effective_date": fut}).status_code == 400

    back = (today - timedelta(days=5)).isoformat()
    r_ok = client.post(url, headers=hdr, json={"currency": "EUR", "rate_to_bdt": 131, "effective_date": back})
    assert r_ok.status_code == 200
    # same dated rate again -> needs reason + approval, never silently overwritten
    r_dup = client.post(url, headers=hdr, json={"currency": "EUR", "rate_to_bdt": 132, "effective_date": back})
    assert r_dup.status_code == 400 and r_dup.get_json()["approval_required"] is True
    r_dup2 = client.post(url, headers=hdr, json={"currency": "EUR", "rate_to_bdt": 132, "effective_date": back, "reason": "typo fix"})
    assert r_dup2.status_code == 202
    with app.app_context():
        assert query_one("SELECT rate_to_bdt FROM fx_rates WHERE currency = 'EUR' AND effective_date = %s", (back,))["rate_to_bdt"] == Decimal("131.0000")
    # accounts cannot approve own request; owner approval supersedes with provenance
    appr = r_dup2.get_json()["approval_id"]
    assert client.post(f"/admin/api/approvals/{appr}/decide", headers=hdr, json={"decision": "approved"}).status_code == 403
    hdr_o = _login(client, OWNER)
    assert client.post(f"/admin/api/approvals/{appr}/decide", headers=hdr_o, json={"decision": "approved"}).status_code == 200
    with app.app_context():
        row = query_one("SELECT rate_to_bdt, previous_rate_to_bdt, source FROM fx_rates WHERE currency = 'EUR' AND effective_date = %s", (back,))
        assert row["rate_to_bdt"] == Decimal("132.0000") and row["previous_rate_to_bdt"] == Decimal("131.0000") and row["source"] == "manual-corrected"
        audit = query_one("SELECT old_data FROM audit_log WHERE action = 'fx_rate_updated' ORDER BY id DESC LIMIT 1")
        assert audit["old_data"] is not None


def test_b03_large_fx_move_needs_approval_and_history_is_immutable(app, client):
    hdr = _login(client, ACCOUNTS)
    back = (today_dhaka() - timedelta(days=7)).isoformat()
    r = client.post("/accounting/api/fx-rates", headers=hdr, json={"currency": "GBP", "rate_to_bdt": 400, "effective_date": back, "reason": "market spike"})
    assert r.status_code == 202
    with app.app_context():
        assert query_one("SELECT 1 AS x FROM fx_rates WHERE currency = 'GBP' AND effective_date = %s", (back,)) is None
        with pytest.raises(psycopg.errors.RaiseException), db_cursor(commit=True) as cur:
            cur.execute("UPDATE fx_rates SET rate_to_bdt = 1 WHERE currency = 'USD'")
        with pytest.raises(psycopg.errors.RaiseException), db_cursor(commit=True) as cur:
            cur.execute("DELETE FROM fx_rates WHERE currency = 'USD'")


def test_b03_future_dated_rates_are_ignored_by_resolver(app):
    with app.app_context():
        assert resolve_fx_rate("USD") == resolve_fx_rate("USD", as_of=today_dhaka())


# ---------------------------------------------------------------- B-04 credit notes dual control + B-12 VAT
def test_b04_cash_refund_requires_second_approver_reference_and_matching_channel(app, client):
    hdr = _login(client, ACCOUNTS)
    inv = _make_invoice(client, hdr, app, amount=100)
    assert _pay(client, hdr, inv["id"], actual_bdt_received=12000, reference_code="B04-PAY").status_code == 201
    body = {"invoice_id": inv["id"], "amount_fx": 20, "reason": "client refund", "refund_channel": "Bank"}
    assert client.post("/accounting/api/credit-notes", headers=hdr, json=body).status_code == 400  # no bank reference
    assert client.post("/accounting/api/credit-notes", headers=hdr, json={**body, "refund_channel": "Wise", "refund_reference": "X1"}).status_code == 400
    r = client.post("/accounting/api/credit-notes", headers=hdr, json={**body, "refund_reference": "BANK-TRX-1"})
    assert r.status_code == 202 and r.get_json()["approval_required"] is True
    appr = r.get_json()["approval_id"]
    with app.app_context():
        assert query_one("SELECT COUNT(*) AS c FROM credit_notes WHERE invoice_id = %s", (inv["id"],))["c"] == 0
    assert client.post(f"/admin/api/approvals/{appr}/decide", headers=hdr, json={"decision": "approved"}).status_code == 403
    hdr_o = _login(client, OWNER)
    assert client.post(f"/admin/api/approvals/{appr}/decide", headers=hdr_o, json={"decision": "approved"}).status_code == 200
    with app.app_context():
        cn = query_one("SELECT c.*, a.email AS creator FROM credit_notes c JOIN users a ON a.id = c.created_by WHERE c.invoice_id = %s", (inv["id"],))
        assert cn["creator"] == "accounts@storyzenic.com" and cn["approved_by"] != cn["created_by"] and cn["refund_reference"] == "BANK-TRX-1"
    assert _tb_diff(client) == "0.00"


def test_b04_large_ar_credit_needs_approval_small_posts_immediately(app, client):
    hdr = _login(client, ACCOUNTS)
    inv = _make_invoice(client, hdr, app, amount=1000)
    big = client.post("/accounting/api/credit-notes", headers=hdr, json={"invoice_id": inv["id"], "amount_fx": 500, "reason": "big", "refund_channel": "ar_credit"})
    assert big.status_code == 202
    small = client.post("/accounting/api/credit-notes", headers=hdr, json={"invoice_id": inv["id"], "amount_fx": 5, "reason": "small", "refund_channel": "ar_credit"})
    assert small.status_code == 201


def test_b12_credit_note_reverses_vat_pro_rata(app, client):
    hdr = _login(client, ACCOUNTS)
    inv = _make_invoice(client, hdr, app, amount=1000, vat_mode="local_vat", vat_percent=10)
    assert Decimal(str(inv["total_amount"])) == Decimal("1100.00")
    r = client.post("/accounting/api/credit-notes", headers=hdr, json={"invoice_id": inv["id"], "amount_fx": 110, "reason": "vat split", "refund_channel": "ar_credit"})
    assert r.status_code == 201
    cn = r.get_json()["credit_note"]
    assert Decimal(str(cn["vat_bdt"])) == Decimal("1200.00") and Decimal(str(cn["amount_bdt"])) == Decimal("13200.00")
    with app.app_context():
        lines = query_all(
            "SELECT a.code, jl.debit_bdt, jl.credit_bdt FROM journal_lines jl JOIN accounts a ON a.id = jl.account_id WHERE jl.journal_entry_id = %s",
            (cn["journal_entry_id"],),
        )
        by_code = {ln["code"]: ln for ln in lines}
        assert by_code["2210"]["debit_bdt"] == Decimal("1200.00")
        assert by_code["4010"]["debit_bdt"] == Decimal("12000.00") and by_code["1100"]["credit_bdt"] == Decimal("13200.00")
    assert _tb_diff(client) == "0.00"


# ---------------------------------------------------------------- B-05 / B-06 settlement guards
def test_b05_gateway_fee_cap_blocks_cash_relabelled_as_fee(app, client):
    hdr = _login(client, ACCOUNTS)
    inv = _make_invoice(client, hdr, app, amount=1000)
    r = _pay(client, hdr, inv["id"], channel="Wise", actual_bdt_received=1000, gateway_fee_bdt=119000)
    assert r.status_code == 422 and r.get_json()["approval_required"] is True and "fee" in r.get_json()["error"].lower()
    ok = _pay(client, hdr, inv["id"], channel="Wise", actual_bdt_received=118800, gateway_fee_bdt=1200, reference_code="B05-OK")
    assert ok.status_code == 201


def test_b06_variance_guard_not_skipped_when_ar_relief_is_zero(app, client):
    hdr = _login(client, ACCOUNTS)
    inv = _make_invoice(client, hdr, app, amount=100)
    with app.app_context(), db_cursor(commit=True) as cur:
        cur.execute("SELECT id FROM accounts WHERE code = '1010'")
        cash = cur.fetchone()["id"]
        cur.execute("SELECT id FROM accounts WHERE code = '1100'")
        ar = cur.fetchone()["id"]
        je = post_balanced_journal(
            cur, today_dhaka(), "payment", inv["id"], "over-relief fixture",
            [{"account_id": cash, "debit_bdt": 20000}, {"account_id": ar, "credit_bdt": 20000}],
            1,
        )
        cur.execute(
            """
            INSERT INTO payments (invoice_id, payment_date, channel, currency_received, amount_received_fx, actual_bdt_received, journal_entry_id)
            VALUES (%s, CURRENT_DATE, 'Bank', 'USD', 0.01, 20000, %s)
            """,
            (inv["id"], je),
        )
    r = _pay(client, hdr, inv["id"], actual_bdt_received=5000)
    assert r.status_code == 422 and r.get_json()["approval_required"] is True


# ---------------------------------------------------------------- B-07 idempotency
def test_b07_idempotency_replay_and_body_mismatch(app, client):
    hdr = _login(client, ACCOUNTS)
    body = {"client_id": _first_client_id(app), "currency": "BDT", "total_amount": 777, "description": "idem"}
    h = {**hdr, "Idempotency-Key": "b07-invoice-key-1"}
    r1 = client.post("/accounting/api/invoices", headers=h, json=body)
    r2 = client.post("/accounting/api/invoices", headers=h, json=body)
    assert r1.status_code == r2.status_code == 201
    assert r1.get_json()["invoice"]["id"] == r2.get_json()["invoice"]["id"]
    r3 = client.post("/accounting/api/invoices", headers=h, json={**body, "total_amount": 778})
    assert r3.status_code == 422
    with app.app_context():
        assert query_one("SELECT COUNT(*) AS c FROM invoices WHERE invoice_number = %s", (r1.get_json()["invoice"]["invoice_number"],))["c"] == 1


def test_b07_unique_payment_reference_per_invoice(app, client):
    hdr = _login(client, ACCOUNTS)
    inv = _make_invoice(client, hdr, app, amount=100)
    assert _pay(client, hdr, inv["id"], amount_received_fx=40, actual_bdt_received=4800, reference_code="DUP-REF").status_code == 201
    assert _pay(client, hdr, inv["id"], amount_received_fx=40, actual_bdt_received=4800, reference_code="DUP-REF").status_code == 409
    with app.app_context(), pytest.raises(psycopg.errors.UniqueViolation), db_cursor(commit=True) as cur:
        cur.execute(
            "INSERT INTO payments (invoice_id, channel, currency_received, amount_received_fx, actual_bdt_received, reference_code) VALUES (%s, 'Bank', 'USD', 1, 120, 'DUP-REF')",
            (inv["id"],),
        )


# ---------------------------------------------------------------- B-08 transaction currency balance
def test_b08_single_currency_entries_must_balance_in_transaction_currency(app):
    with app.app_context(), db_cursor(commit=True) as cur:
        cur.execute("SELECT id FROM accounts WHERE code = '1100'")
        ar = cur.fetchone()["id"]
        cur.execute("SELECT id FROM accounts WHERE code = '4010'")
        rev = cur.fetchone()["id"]
        with pytest.raises(JournalPostingError, match="transaction currency"):
            post_balanced_journal(
                cur, today_dhaka(), "test", None, "fx imbalance",
                [
                    {"account_id": ar, "debit_bdt": 12000, "currency": "USD", "amount_fx": 100, "fx_rate": 120},
                    {"account_id": rev, "credit_bdt": 12000, "currency": "USD", "amount_fx": 90, "fx_rate": "133.3333"},
                ],
                1,
            )
        with pytest.raises(JournalPostingError, match="does not match base"):
            post_balanced_journal(
                cur, today_dhaka(), "test", None, "line mismatch",
                [
                    {"account_id": ar, "debit_bdt": 12000, "currency": "USD", "amount_fx": 100, "fx_rate": 120},
                    {"account_id": rev, "credit_bdt": 12000, "currency": "BDT", "amount_fx": 5, "fx_rate": 1},
                ],
                1,
            )
    with app.app_context(), pytest.raises(psycopg.errors.RaiseException, match="transaction currency"), db_cursor(commit=True) as cur:
        cur.execute("SELECT id FROM accounts WHERE code = '1100'")
        ar = cur.fetchone()["id"]
        cur.execute("SELECT id FROM accounts WHERE code = '4010'")
        rev = cur.fetchone()["id"]
        cur.execute("INSERT INTO journal_entries (entry_number, entry_date, reference_type, description) VALUES ('JE-B08-TRIG', CURRENT_DATE, 'test', 't') RETURNING id")
        je = cur.fetchone()["id"]
        cur.execute("INSERT INTO journal_lines (journal_entry_id, account_id, debit_bdt, currency, amount_fx, fx_rate) VALUES (%s, %s, 12000, 'USD', 100, 120)", (je, ar))
        cur.execute("INSERT INTO journal_lines (journal_entry_id, account_id, credit_bdt, currency, amount_fx, fx_rate) VALUES (%s, %s, 12000, 'USD', 50, 240)", (je, rev))


def test_b08_draft_issue_with_vat_posts_consistent_currency_lines(app, client):
    hdr = _login(client, ACCOUNTS)
    with app.app_context(), db_cursor(commit=True) as cur:
        cur.execute(
            """
            INSERT INTO invoices (invoice_number, client_id, milestone_type, currency, subtotal, total_amount, fx_rate_to_bdt,
                                  total_bdt_invoice_date, vat_mode, vat_percent, vat_bdt, status, issue_date, due_date)
            VALUES ('B08-DRAFT-VAT', %s, 'one_off', 'USD', 100, 110, 120, 13200, 'local_vat', 10, 1200, 'draft', CURRENT_DATE, CURRENT_DATE)
            RETURNING id
            """,
            (_first_client_id(app),),
        )
        inv_id = cur.fetchone()["id"]
    r = client.post(f"/accounting/api/invoices/{inv_id}/issue", headers=hdr, json={})
    assert r.status_code == 200
    with app.app_context():
        vat_line = query_one("SELECT jl.currency, jl.amount_fx FROM journal_lines jl JOIN accounts a ON a.id = jl.account_id WHERE jl.journal_entry_id = %s AND a.code = '2210'", (r.get_json()["journal_entry_id"],))
        assert vat_line["currency"] == "USD" and vat_line["amount_fx"] == Decimal("10.00")


# ---------------------------------------------------------------- B-09 audit inside txn (approvals + fx)
def test_b09_approval_request_and_audit_share_one_transaction(app, client):
    hdr = _login(client, ACCOUNTS)
    inv = _make_invoice(client, hdr, app, amount=50)
    r = client.post(f"/accounting/api/invoices/{inv['id']}/void-request", headers=hdr, json={"reason": "audit tx"})
    appr = r.get_json()["approval_id"]
    with app.app_context():
        a = query_one("SELECT id FROM audit_log WHERE action = 'approval_requested' AND (new_data->>'approval_id')::int = %s", (appr,))
        n = query_one("SELECT id FROM notifications WHERE title LIKE 'Approval Needed: Void Invoice%' ORDER BY id DESC LIMIT 1")
        assert a is not None and n is not None
    # identical re-request dedupes onto the same pending approval; a different one supersedes it
    again = client.post(f"/accounting/api/invoices/{inv['id']}/void-request", headers=hdr, json={"reason": "audit tx"}).get_json()["approval_id"]
    assert again == appr
    newer = client.post(f"/accounting/api/invoices/{inv['id']}/void-request", headers=hdr, json={"reason": "changed"}).get_json()["approval_id"]
    assert newer != appr
    with app.app_context():
        assert query_one("SELECT status FROM approvals WHERE id = %s", (appr,))["status"] == "rejected"
        assert query_one("SELECT COUNT(*) AS c FROM approvals WHERE entity_type = 'invoice_void' AND entity_id = %s AND status = 'pending'", (inv["id"],))["c"] == 1


# ---------------------------------------------------------------- B-10 / B-33 invoice validation
def test_b10_invoice_lines_rounded_per_line_and_validated(app, client):
    hdr = _login(client, ACCOUNTS)
    cid = _first_client_id(app)
    base = {"client_id": cid, "currency": "BDT"}
    lines = [{"description": "a", "qty": "1.50", "unit_price": "0.33"}, {"description": "b", "qty": "1.50", "unit_price": "0.33"}]
    r = client.post("/accounting/api/invoices", headers=hdr, json={**base, "lines": lines})
    assert r.status_code == 201
    inv = r.get_json()["invoice"]
    assert Decimal(str(inv["subtotal"])) == Decimal("1.00") and Decimal(str(inv["total_amount"])) == Decimal("1.00")
    r2 = client.post("/accounting/api/invoices", headers=hdr, json={**base, "lines": [{"description": "hrs", "qty": "0.125", "unit_price": "80"}]})
    with app.app_context():
        q = query_one("SELECT qty, line_total FROM invoice_lines WHERE invoice_id = %s", (r2.get_json()["invoice"]["id"],))
        assert q["qty"] == Decimal("0.1250") and q["line_total"] == Decimal("10.00")
    assert client.post("/accounting/api/invoices", headers=hdr, json={**base, "lines": [{"qty": -1, "unit_price": 10}, {"qty": 3, "unit_price": 10}]}).status_code == 400
    assert client.post("/accounting/api/invoices", headers=hdr, json={**base, "lines": [{"qty": 1, "unit_price": 0}]}).status_code == 400
    assert client.post("/accounting/api/invoices", headers=hdr, json={**base, "lines": [{"qty": 1, "unit_price": 1}] * 201}).status_code == 400
    assert client.post("/accounting/api/invoices", headers=hdr, json={**base, "lines": ["bad"]}).status_code == 400


def test_b33_invoice_ownership_dates_and_terms(app, client):
    hdr = _login(client, ACCOUNTS)
    with app.app_context():
        other = query_one("SELECT p.id AS pid, p.client_id FROM projects p ORDER BY p.id LIMIT 1")
        other_client = query_one("SELECT id FROM clients WHERE id <> %s ORDER BY id LIMIT 1", (other["client_id"],))
    base = {"currency": "BDT", "total_amount": 10}
    assert client.post("/accounting/api/invoices", headers=hdr, json={**base, "client_id": "abc"}).status_code == 400
    if other_client:
        assert client.post("/accounting/api/invoices", headers=hdr, json={**base, "client_id": other_client["id"], "project_id": other["pid"]}).status_code == 400
    today = today_dhaka()
    assert client.post("/accounting/api/invoices", headers=hdr, json={**base, "client_id": other["client_id"], "issue_date": today.isoformat(), "due_date": (today - timedelta(days=1)).isoformat()}).status_code == 400
    assert client.post("/accounting/api/invoices", headers=hdr, json={**base, "client_id": other["client_id"], "issue_date": (today + timedelta(days=900)).isoformat()}).status_code == 400
    assert client.post("/accounting/api/invoices", headers=hdr, json={**base, "client_id": other["client_id"], "milestone_type": "bogus"}).status_code == 400
    with app.app_context(), db_cursor(commit=True) as cur:
        cur.execute("UPDATE clients SET payment_terms_days = 21 WHERE id = %s RETURNING payment_terms_days", (other["client_id"],))
    r = client.post("/accounting/api/invoices", headers=hdr, json={**base, "client_id": other["client_id"], "issue_date": today.isoformat()})
    assert r.status_code == 201
    with app.app_context():
        due = query_one("SELECT due_date FROM invoices WHERE id = %s", (r.get_json()["invoice"]["id"],))["due_date"]
    assert due == today + timedelta(days=21)


# ---------------------------------------------------------------- B-11 FX override window
def test_b11_override_window_is_narrow_and_audited(app, client):
    hdr = _login(client, ACCOUNTS)
    cid = _first_client_id(app)
    body = {"client_id": cid, "currency": "USD", "total_amount": 10}
    assert client.post("/accounting/api/invoices", headers=hdr, json={**body, "fx_rate_to_bdt": 200}).status_code == 400
    assert client.post("/accounting/api/invoices", headers=hdr, json={**body, "fx_rate_to_bdt": 130}).status_code == 400
    r = client.post("/accounting/api/invoices", headers=hdr, json={**body, "fx_rate_to_bdt": 123})
    assert r.status_code == 201
    with app.app_context():
        a = query_one("SELECT new_data FROM audit_log WHERE action = 'invoice_created' AND entity_id = %s", (str(r.get_json()["invoice"]["id"]),))
        assert a["new_data"]["fx_source"] == "override" and a["new_data"]["fx_reference_rate"] == "120.0000"


# ---------------------------------------------------------------- B-13 expenses
def test_b13_large_expense_needs_second_approver(app, client):
    hdr = _login(client, ACCOUNTS)
    small = client.post("/accounting/api/expenses", headers=hdr, json={"description": "small", "amount": 1000, "currency": "BDT"})
    assert small.status_code == 201 and small.get_json()["expense"]["status"] == "paid"
    big = client.post("/accounting/api/expenses", headers=hdr, json={"description": "gear", "amount": 90000, "currency": "BDT"})
    assert big.status_code == 201 and big.get_json()["expense"]["status"] == "pending" and big.get_json()["expense"]["journal_entry_id"] is None
    eid = big.get_json()["expense"]["id"]
    assert client.post(f"/accounting/api/expenses/{eid}/approve-pay", headers=hdr, json={}).status_code == 403
    hdr_o = _login(client, OWNER)
    r = client.post(f"/accounting/api/expenses/{eid}/approve-pay", headers=hdr_o, json={"account_code": "1010"})
    assert r.status_code == 200 and r.get_json()["expense"]["status"] == "paid"
    assert client.post(f"/accounting/api/expenses/{eid}/approve-pay", headers=hdr_o, json={}).status_code == 409
    hdr = _login(client, ACCOUNTS)
    assert client.post("/accounting/api/expenses", headers=hdr, json={"description": "x", "amount": 5, "project_id": 99999999}).status_code == 404
    assert client.post("/accounting/api/expenses", headers=hdr, json={"description": "x", "amount": 5, "expense_date": (today_dhaka() + timedelta(days=3)).isoformat()}).status_code == 400
    assert _tb_diff(client) == "0.00"


# ---------------------------------------------------------------- B-14 / B-29 / B-32 periods
def test_b14_period_derivation_overlap_and_idempotent_close(app, client):
    assert derive_period_range("2026-02")[:2] == (derive_period_range("2026-02")[0], derive_period_range("2026-02")[1])
    assert derive_period_range("FY2026-27")[2] == "FY2026-27" and derive_period_range("FY2026-28") is None and derive_period_range("junk") is None
    hdr = _login(client, ACCOUNTS)
    url = "/accounting/api/periods"
    assert client.post(url, headers=hdr, json={"period_key": "junk", "status": "closed"}).status_code == 400
    assert client.post(url, headers=hdr, json={"period_key": "2017-05", "start_date": "1900-01-01", "end_date": "2999-12-31", "status": "closed"}).status_code == 400
    assert client.post(url, headers=hdr, json={"period_key": "FY2017-18", "status": "closed"}).status_code == 201
    assert client.post(url, headers=hdr, json={"period_key": "2017-10", "status": "closed"}).status_code == 409  # overlaps FY2017-18
    hdr_o = _login(client, OWNER)
    again = client.post(url, headers=hdr_o, json={"period_key": "FY2017-18", "status": "closed"})
    assert again.status_code == 200 and again.get_json()["unchanged"] is True
    with app.app_context():
        row = query_one("SELECT p.closed_by, u.email FROM accounting_periods p JOIN users u ON u.id = p.closed_by WHERE period_key = 'FY2017-18'")
        assert row["email"] == "accounts@storyzenic.com"
    r_open = client.post(url, headers=hdr_o, json={"period_key": "FY2017-18", "status": "open", "reason": "audit adjustment"})
    assert r_open.status_code == 201
    with app.app_context():
        row = query_one("SELECT reopen_reason, reopened_by FROM accounting_periods WHERE period_key = 'FY2017-18'")
        assert row["reopen_reason"] == "audit adjustment" and row["reopened_by"] is not None


def test_b29_b32_closed_period_returns_409_and_blocks_late_lines(app, client):
    from datetime import date

    hdr = _login(client, ACCOUNTS)
    with app.app_context(), db_cursor(commit=True) as cur:
        cur.execute("SELECT id FROM accounts WHERE code = '1010'")
        cash = cur.fetchone()["id"]
        cur.execute("SELECT id FROM accounts WHERE code = '3000'")
        equity = cur.fetchone()["id"]
        je_id = post_balanced_journal(
            cur, date(2026, 2, 10), "test", None, "pre-close fixture",
            [{"account_id": cash, "debit_bdt": 5}, {"account_id": equity, "credit_bdt": 5}], 1,
        )
    assert client.post("/accounting/api/periods", headers=hdr, json={"period_key": "2026-02", "status": "closed"}).status_code == 201
    try:
        r = client.post("/accounting/api/invoices", headers=hdr, json={"client_id": _first_client_id(app), "currency": "BDT", "total_amount": 10, "issue_date": "2026-02-10"})
        assert r.status_code == 409 and "closed" in r.get_json()["error"].lower()
        with app.app_context(), pytest.raises(psycopg.errors.RaiseException, match="closed"), db_cursor(commit=True) as cur:
            cur.execute("INSERT INTO journal_lines (journal_entry_id, account_id, debit_bdt) VALUES (%s, %s, 1)", (je_id, cash))
    finally:
        hdr_o = _login(client, OWNER)
        assert client.post("/accounting/api/periods", headers=hdr_o, json={"period_key": "2026-02", "status": "open", "reason": "test cleanup"}).status_code == 201


# ---------------------------------------------------------------- B-26 subscriptions
def test_b26_subscription_status_cost_and_account_checks(app, client):
    hdr = _login(client, ACCOUNTS)
    with app.app_context():
        sub = query_one("SELECT * FROM subscriptions ORDER BY id LIMIT 1")
    sid = sub["id"]

    def _set(**cols):
        sets = ", ".join(f"{k} = %s" for k in cols)
        with app.app_context(), db_cursor(commit=True) as cur:
            cur.execute(f"UPDATE subscriptions SET {sets} WHERE id = %s", (*cols.values(), sid))

    try:
        _set(status="paused", last_paid_at=None)
        assert client.post(f"/accounting/api/subscriptions/{sid}/pay", headers=hdr, json={}).status_code == 409
        _set(status="active", cost=0)
        assert client.post(f"/accounting/api/subscriptions/{sid}/pay", headers=hdr, json={}).status_code == 409
        with app.app_context():
            rev_acc = query_one("SELECT id FROM accounts WHERE code = '4010'")["id"]
        _set(cost=sub["cost"], payment_account_id=rev_acc)
        assert client.post(f"/accounting/api/subscriptions/{sid}/pay", headers=hdr, json={}).status_code == 400
        _set(payment_account_id=sub["payment_account_id"], last_paid_at=None)
        r = client.post(f"/accounting/api/subscriptions/{sid}/pay", headers=hdr, json={})
        if r.status_code == 202:
            hdr_o = _login(client, OWNER)
            assert client.post(
                f"/admin/api/approvals/{r.get_json()['approval_id']}/decide",
                headers=hdr_o,
                json={"decision": "approved"},
            ).status_code == 200
            with app.app_context():
                exp = query_one(
                    "SELECT status FROM expenses WHERE category = 'subscription' ORDER BY id DESC LIMIT 1"
                )
                assert exp["status"] == "paid"
        else:
            assert r.status_code == 200, r.get_json()
            with app.app_context():
                assert query_one("SELECT status FROM expenses WHERE id = %s", (r.get_json()["expense_id"],))["status"] == "paid"
    finally:
        _set(status=sub["status"], cost=sub["cost"], payment_account_id=sub["payment_account_id"], last_paid_at=None)


# ---------------------------------------------------------------- B-28 numbering / dates
def test_b28_journal_numbers_are_sequential_and_use_dhaka_date(app):
    with app.app_context(), db_cursor(commit=True) as cur:
        cur.execute("SELECT id FROM accounts WHERE code = '1010'")
        a = cur.fetchone()["id"]
        cur.execute("SELECT id FROM accounts WHERE code = '3000'")
        b = cur.fetchone()["id"]
        nums = []
        for _ in range(2):
            je = post_balanced_journal(cur, today_dhaka(), "test", None, "seq", [{"account_id": a, "debit_bdt": 1}, {"account_id": b, "credit_bdt": 1}], 1)
            cur.execute("SELECT entry_number FROM journal_entries WHERE id = %s", (je,))
            nums.append(cur.fetchone()["entry_number"])
    pat = re.compile(r"JE-(\d{8})-(\d{7})")
    m0, m1 = pat.fullmatch(nums[0]), pat.fullmatch(nums[1])
    assert m0 and m1 and int(m1.group(2)) == int(m0.group(2)) + 1
    assert m0.group(1) == today_dhaka().strftime("%Y%m%d")


# ---------------------------------------------------------------- B-30 / B-31 DB constraints
def test_b30_money_check_constraints(app):
    cid = _first_client_id(app)
    with app.app_context():
        for sql, params in [
            ("INSERT INTO invoices (invoice_number, client_id, total_amount) VALUES ('B30-NEG', %s, -1)", (cid,)),
            ("INSERT INTO invoices (invoice_number, client_id, fx_rate_to_bdt) VALUES ('B30-FX', %s, 0)", (cid,)),
            ("INSERT INTO invoices (invoice_number, client_id, vat_percent) VALUES ('B30-VAT', %s, 150)", (cid,)),
            ("INSERT INTO expenses (category, description, amount, amount_bdt) VALUES ('c', 'd', 0, 0)", ()),
            ("INSERT INTO pay_profiles (employee_id, pay_type, currency, status) SELECT id, 'fixed', 'XXX', 'pending' FROM employees LIMIT 1", ()),
            ("INSERT INTO hardware_assets (asset_tag, category, brand_model, purchase_cost_bdt) VALUES ('B30-HW', 'x', 'y', -5)", ()),
        ]:
            with pytest.raises(psycopg.errors.CheckViolation), db_cursor(commit=True) as cur:
                cur.execute(sql, params)


def test_b31_ledger_history_cannot_be_truncated_deleted_or_edited(app, client):
    hdr = _login(client, ACCOUNTS)
    inv = _make_invoice(client, hdr, app, amount=100)
    assert _pay(client, hdr, inv["id"], actual_bdt_received=12000, reference_code="B31-PAY").status_code == 201
    r_cn = client.post("/accounting/api/credit-notes", headers=hdr, json={"invoice_id": _make_invoice(client, hdr, app, amount=100)["id"], "amount_fx": 1, "reason": "b31", "refund_channel": "ar_credit"})
    cn_id = r_cn.get_json()["credit_note"]["id"]
    with app.app_context():
        for sql, params in [
            ("TRUNCATE journal_lines", ()),
            ("TRUNCATE journal_entries CASCADE", ()),
            ("TRUNCATE payslips", ()),
            ("DELETE FROM payments WHERE invoice_id = %s", (inv["id"],)),
            ("DELETE FROM invoices WHERE id = %s", (inv["id"],)),
            ("UPDATE payments SET actual_bdt_received = 1 WHERE invoice_id = %s", (inv["id"],)),
            ("UPDATE invoices SET total_amount = 1 WHERE id = %s", (inv["id"],)),
            ("UPDATE credit_notes SET amount_bdt = 1 WHERE id = %s", (cn_id,)),
            ("DELETE FROM credit_notes WHERE id = %s", (cn_id,)),
        ]:
            with pytest.raises((psycopg.errors.RaiseException, psycopg.errors.FeatureNotSupported)), db_cursor(commit=True) as cur:
                cur.execute(sql, params)
        with pytest.raises(psycopg.errors.CheckViolation), db_cursor(commit=True) as cur:
            cur.execute("UPDATE credit_notes SET approved_by = created_by WHERE id = %s", (cn_id,))


# ---------------------------------------------------------------- B-34 reconcile
def test_b34_reconcile_is_audited_and_not_silently_overwritten(app, client):
    hdr = _login(client, ACCOUNTS)
    inv = _make_invoice(client, hdr, app, amount=100)
    pid = _pay(client, hdr, inv["id"], actual_bdt_received=12000, reference_code="B34-PAY").get_json()["payment"]["id"]
    url = f"/accounting/api/payments/{pid}/reconcile"
    assert client.post(url, headers=hdr, json={"statement_ref": "STMT-1"}).status_code == 200
    assert client.post(url, headers=hdr, json={"statement_ref": "STMT-2"}).status_code == 409
    r = client.post(url, headers=hdr, json={"statement_ref": "STMT-2", "re_reconcile_reason": "bank corrected the line"})
    assert r.status_code == 200
    with app.app_context():
        a = query_one("SELECT old_data, new_data FROM audit_log WHERE action = 'payment_reconciled' AND entity_id = %s ORDER BY id DESC LIMIT 1", (str(pid),))
        assert a["old_data"]["statement_ref"] == "STMT-1" and a["new_data"]["statement_ref"] == "STMT-2"
        with db_cursor(commit=True) as cur:
            cur.execute("UPDATE payments SET status = 'voided' WHERE id = %s", (pid,))
    assert client.post(url, headers=hdr, json={"statement_ref": "STMT-3", "re_reconcile_reason": "x"}).status_code == 409


# ---------------------------------------------------------------- B-35 pagination
def test_b35_ledger_and_home_pagination(app, client):
    _login(client, ACCOUNTS)
    with app.app_context():
        acc = query_one("SELECT id FROM accounts WHERE code = '1100'")["id"]
    r = client.get(f"/accounting/api/ledger/{acc}?limit=3&offset=0")
    j = r.get_json()
    assert r.status_code == 200 and len(j["lines"]) <= 3 and j["total_count"] >= len(j["lines"]) and "next_offset" in j
    assert client.get(f"/accounting/api/ledger/{acc}?limit=abc").status_code == 400
    assert client.get(f"/accounting/api/ledger/{acc}?from=bad").status_code == 400
    page = client.get("/accounting?per_page=10&pay_page=2&exp_page=2&proj_page=2&je_page=2")
    assert page.status_code == 200


# ---------------------------------------------------------------- B-36 settings validation
def test_b36_vat_setting_is_decimal_and_prefix_validated(app, client):
    hdr = _login(client, OWNER)
    r = client.post("/settings/api/accounting", headers=hdr, json={"settings": {"tax_vat_percent": 7.5}})
    assert r.status_code in (200, 202)
    with app.app_context():
        from app.settings_engine import validate_module_settings

        assert float(validate_module_settings("accounting", {"tax_vat_percent": 7.5})["tax_vat_percent"]) == 7.5
    assert client.post("/settings/api/accounting", headers=hdr, json={"settings": {"tax_vat_percent": 120}}).status_code == 400
    assert client.post("/settings/api/accounting", headers=hdr, json={"settings": {"invoice_prefix": 'IN"V\r\n'}}).status_code == 400
    assert client.post("/settings/api/accounting", headers=hdr, json={"settings": {"invoice_prefix": "INV"}}).status_code in (200, 202)


# =====================================================================================================
# Part 2: payroll, enterprise, clients, BI, assets, capacity, approvals
# =====================================================================================================
def _new_employee(app, tag: str) -> int:
    with app.app_context(), db_cursor(commit=True) as cur:
        cur.execute(
            "INSERT INTO employees (employee_code, full_name, work_email, department) VALUES (%s, %s, %s, 'Production') RETURNING id",
            (f"RB-{tag}", f"Remediation {tag}", f"rb-{tag.lower()}@example.test"),
        )
        return cur.fetchone()["id"]


def _archive_employee(app, emp_id: int) -> None:
    with app.app_context(), db_cursor(commit=True) as cur:
        cur.execute("UPDATE employees SET status = 'archived' WHERE id = %s", (emp_id,))


def _add_profile(app, emp_id, base, start, end=None, status="superseded", currency="BDT", pay_type="fixed") -> int:
    with app.app_context(), db_cursor(commit=True) as cur:
        cur.execute(
            """
            INSERT INTO pay_profiles (employee_id, pay_type, base_amount, currency, attendance_affects_pay, effective_from, effective_to, status)
            VALUES (%s, %s, %s, %s, TRUE, %s, %s, %s) RETURNING id
            """,
            (emp_id, pay_type, base, currency, start, end, status),
        )
        return cur.fetchone()["id"]


def _add_item(app, emp_id, amount, source="bonus", status="approved") -> int:
    with app.app_context(), db_cursor(commit=True) as cur:
        cur.execute(
            """
            INSERT INTO pay_items (employee_id, source_type, description, amount, currency, fx_rate_to_bdt, amount_bdt, status)
            VALUES (%s, %s, %s, %s, 'BDT', 1, %s, %s) RETURNING id
            """,
            (emp_id, source, f"B-test {source}", amount, amount, status),
        )
        return cur.fetchone()["id"]


def _set_system_setting(app, key, value) -> None:
    from psycopg.types.json import Jsonb

    with app.app_context(), db_cursor(commit=True) as cur:
        cur.execute(
            "INSERT INTO system_settings (key, value_json) VALUES (%s, %s) ON CONFLICT (key) DO UPDATE SET value_json = EXCLUDED.value_json",
            (key, Jsonb(value)),
        )


def _payslip(app, month, emp_id):
    with app.app_context():
        return query_one("SELECT * FROM payslips WHERE month_key = %s AND employee_id = %s ORDER BY id DESC LIMIT 1", (month, emp_id))


def _run(client, hdr, month, **extra):
    return client.post("/payroll/api/runs", headers=hdr, json={"month_key": month, **extra})


# ---------------------------------------------------------------- B-01 / B-09 atomic payroll run
def test_b01_missing_fx_rolls_back_whole_run_and_run_can_be_retried(app, client, monkeypatch):
    from app.blueprints import payroll as payroll_mod

    emp = _new_employee(app, "FX01")
    _add_profile(app, emp, 100, "2025-01-01", "2025-12-31", currency="EUR")
    item = _add_item(app, emp, 500)
    hdr = _login(client, ACCOUNTS)
    real = payroll_mod.resolve_fx_rate

    def _fail_eur(currency, *a, **kw):
        if currency == "EUR":
            raise payroll_mod.MissingFXRateError("No FX rate configured for EUR")
        return real(currency, *a, **kw)

    monkeypatch.setattr(payroll_mod, "resolve_fx_rate", _fail_eur)
    r = _run(client, hdr, "2025-04")
    assert r.status_code == 422 and "EUR" in r.get_json()["error"]
    with app.app_context():
        assert query_one("SELECT COUNT(*) AS c FROM payroll_runs WHERE month_key = '2025-04'")["c"] == 0
        assert query_one("SELECT status, payroll_run_id FROM pay_items WHERE id = %s", (item,)) == {"status": "approved", "payroll_run_id": None}
    monkeypatch.setattr(payroll_mod, "resolve_fx_rate", real)
    # Accrual FX is the rate in force on month end, not today's rate (R3-B-05).
    with app.app_context(), db_cursor(commit=True) as cur:
        cur.execute(
            "INSERT INTO fx_rates (currency, rate_to_bdt, effective_date, source) VALUES ('EUR', 130, '2025-04-30', 'manual') ON CONFLICT (currency, effective_date) DO NOTHING"
        )
    r2 = _run(client, hdr, "2025-04")
    assert r2.status_code == 201, r2.get_json()
    assert _payslip(app, "2025-04", emp)["gross_bdt"] == Decimal("13500.00")
    with app.app_context(), pytest.raises(psycopg.errors.CheckViolation), db_cursor(commit=True) as cur:
        cur.execute("INSERT INTO payroll_runs (month_key, total_bdt, status) VALUES ('2025-99', 100, 'finalized')")
    _archive_employee(app, emp)


def test_b09_payroll_audit_failure_rolls_back_run(app, client, monkeypatch):
    from app.blueprints import payroll as payroll_mod

    emp = _new_employee(app, "AUD09")
    _add_profile(app, emp, 8000, "2025-01-01", "2025-12-31")
    hdr = _login(client, ACCOUNTS)

    def _boom(*a, **kw):
        raise RuntimeError("audit store unavailable")

    monkeypatch.setattr(payroll_mod, "log_audit", _boom)
    client.application.config["PROPAGATE_EXCEPTIONS"] = False
    r = _run(client, hdr, "2025-07")
    assert r.status_code == 500
    with app.app_context():
        assert query_one("SELECT COUNT(*) AS c FROM payroll_runs WHERE month_key = '2025-07'")["c"] == 0
    _archive_employee(app, emp)


def test_b18_b17_b24_profiles_proration_deductions_and_attendance_lock(app, client):
    hdr = _login(client, ACCOUNTS)
    assert _run(client, hdr, "2099-01").status_code == 400  # future month needs explicit flag
    emp = _new_employee(app, "PRO18")
    _add_profile(app, emp, 30000, "2025-08-01", "2025-08-15")
    _add_profile(app, emp, 60000, "2025-08-16", "2025-12-31")
    r = _run(client, hdr, "2025-08")
    assert r.status_code == 201
    ps = _payslip(app, "2025-08", emp)
    assert ps["gross_bdt"] == Decimal("45483.87")  # 15/31 * 30000 + 16/31 * 60000

    emp2 = _new_employee(app, "DED17")
    _add_profile(app, emp2, 10000, "2025-01-01", "2025-12-31")
    big = _add_item(app, emp2, 50000, source="deduction")
    small = _add_item(app, emp2, 2000, source="deduction")
    with app.app_context(), db_cursor(commit=True) as cur:
        for d in ("2025-05-12", "2025-05-13"):
            cur.execute("INSERT INTO attendance_days (employee_id, work_date, status) VALUES (%s, %s, 'absent')", (emp2, d))
    emp_nogross = _new_employee(app, "NOG17")
    orphan = _add_item(app, emp_nogross, 700, source="deduction")
    assert _run(client, hdr, "2025-05").status_code == 201
    ps2 = _payslip(app, "2025-05", emp2)
    # 26 working days in May 2025 (31 days - 5 Fridays): 2 absences = 2/26 of base
    assert ps2["gross_bdt"] == Decimal("9230.77") and ps2["deductions_bdt"] == Decimal("2000.00") and ps2["net_bdt"] == Decimal("7230.77")
    assert Decimal(str(ps2["gross_bdt"])) - Decimal(str(ps2["deductions_bdt"])) == Decimal(str(ps2["net_bdt"]))
    assert _payslip(app, "2025-05", emp_nogross) is None
    with app.app_context():
        rows = {r["id"]: r for r in query_all("SELECT id, status, payroll_run_id FROM pay_items WHERE id = ANY(%s)", ([big, small, orphan],))}
        assert rows[small]["status"] == "accrued" and rows[big]["status"] == "approved" and rows[big]["payroll_run_id"] is None
        assert rows[orphan]["status"] == "approved"
        assert query_one("SELECT locked_by_payroll FROM attendance_days WHERE employee_id = %s AND work_date = '2025-05-12'", (emp2,))["locked_by_payroll"] is True
    with app.app_context(), db_cursor(commit=True) as cur:
        cur.execute("INSERT INTO leave_requests (employee_id, leave_date, leave_type, status) VALUES (%s, '2025-05-12', 'casual', 'pending') RETURNING id", (emp2,))
        leave_id = cur.fetchone()["id"]
    hdr_o = _login(client, OWNER)
    r_leave = client.post(f"/leave-calendar/api/leaves/{leave_id}/decide", headers=hdr_o, json={"decision": "approved"})
    assert r_leave.status_code == 409 and "locked" in r_leave.get_json()["error"].lower()
    for e in (emp, emp2, emp_nogross):
        _archive_employee(app, e)


def test_b24_leave_cannot_be_self_approved(app, client):
    hdr = _login(client, PM)
    with app.app_context():
        pm_emp = query_one("SELECT e.id FROM employees e JOIN users u ON u.id = e.user_id WHERE u.email = 'pm@storyzenic.com'")
    r = client.post("/leave-calendar/api/leaves", headers=hdr, json={"employee_id": pm_emp["id"], "leave_date": "2027-03-04", "leave_type": "casual"})
    assert r.status_code == 201
    lid = r.get_json()["leave_request"]["id"]
    assert client.post(f"/leave-calendar/api/leaves/{lid}/decide", headers=hdr, json={"decision": "approved"}).status_code == 403
    hdr_o = _login(client, OWNER)
    assert client.post(f"/leave-calendar/api/leaves/{lid}/decide", headers=hdr_o, json={"decision": "approved"}).status_code == 200


# ---------------------------------------------------------------- B-16 void run
def test_b16_payroll_run_void_reverses_journals_and_frees_month(app, client):
    emp = _new_employee(app, "VOID16")
    _add_profile(app, emp, 20000, "2025-01-01", "2025-12-31")
    item = _add_item(app, emp, 3000)
    hdr = _login(client, ACCOUNTS)
    r = _run(client, hdr, "2025-06")
    assert r.status_code == 201
    run = r.get_json()["payroll_run"]
    hdr_o = _login(client, OWNER)
    assert client.post(f"/payroll/api/runs/{run['id']}/approve", headers=hdr_o, json={}).status_code == 200
    assert client.post(f"/payroll/api/runs/{run['id']}/disburse", headers=hdr_o, json={"account_code": "1010"}).status_code == 200
    hdr = _login(client, ACCOUNTS)
    assert client.post(f"/payroll/api/runs/{run['id']}/void-request", headers=hdr, json={}).status_code == 400
    rv = client.post(f"/payroll/api/runs/{run['id']}/void-request", headers=hdr, json={"reason": "wrong attendance data"})
    assert rv.status_code == 201
    appr = rv.get_json()["approval_id"]
    assert client.post(f"/admin/api/approvals/{appr}/decide", headers=hdr, json={"decision": "approved"}).status_code == 403
    hdr_o = _login(client, OWNER)
    assert client.post(f"/admin/api/approvals/{appr}/decide", headers=hdr_o, json={"decision": "approved"}).status_code == 200
    with app.app_context():
        row = query_one("SELECT status, void_reason, disbursement_journal_entry_id, journal_entry_id FROM payroll_runs WHERE id = %s", (run["id"],))
        assert row["status"] == "voided" and row["void_reason"] == "wrong attendance data"
        revs = query_all("SELECT reversed_entry_id FROM journal_entries WHERE reversed_entry_id = ANY(%s)", ([row["journal_entry_id"], row["disbursement_journal_entry_id"]],))
        assert len(revs) == 2
        assert query_one("SELECT status, payroll_run_id FROM pay_items WHERE id = %s", (item,)) == {"status": "approved", "payroll_run_id": None}
    assert _tb_diff(client) == "0.00"
    hdr = _login(client, ACCOUNTS)
    assert _run(client, hdr, "2025-06").status_code == 201  # month key released after void
    _archive_employee(app, emp)


# ---------------------------------------------------------------- B-15 / B-25 / B-45 TDS + settings
def test_b25_slab_tax_treats_bonus_as_marginal_not_annualised(app):
    from app.blueprints.payroll import _compute_bd_monthly_tax

    with app.app_context():
        base = Decimal("100000")
        assert _compute_bd_monthly_tax(base, Decimal("0")) == Decimal("8541.67")
        assert _compute_bd_monthly_tax(base, Decimal("0"), Decimal("100000")) == Decimal("23541.67")
        assert _compute_bd_monthly_tax(base, Decimal("10"), Decimal("20000")) == Decimal("12000.00")


def test_b15_b25_b45_single_payout_withholds_tds_and_settings_are_guarded(app, client):
    emp = _new_employee(app, "TDS15")
    hdr_acc = _login(client, ACCOUNTS)
    item = client.post("/payroll/api/items", headers=hdr_acc, json={"employee_id": emp, "source_type": "bonus", "amount": 10000, "currency": "BDT", "description": "tds bonus"}).get_json()
    item_id = item["pay_item"]["id"]
    hdr_o = _login(client, OWNER)
    assert client.post(f"/payroll/api/items/{item_id}/approve", headers=hdr_o, json={}).status_code == 200
    # no payout destination -> blocked
    assert client.post(f"/payroll/api/items/{item_id}/pay", headers=hdr_o, json={}).status_code == 409
    with app.app_context(), db_cursor(commit=True) as cur:
        cur.execute("UPDATE employees SET bank_account_number = '1234567890' WHERE id = %s", (emp,))
    # invalid settings are rejected at write time; malformed stored values never crash payroll
    assert client.post("/admin/api/settings", headers=hdr_o, json={"key": "tax_withholding_percent", "value": {"percent": 150}}).status_code == 400
    assert client.post("/admin/api/settings", headers=hdr_o, json={"key": "tax_withholding_percent", "value": "ten"}).status_code == 400
    # accounts (non-owner) changes need owner approval
    hdr_acc = _login(client, ACCOUNTS)
    r_acc = client.post("/admin/api/settings", headers=hdr_acc, json={"key": "tax_withholding_percent", "value": {"percent": 10}, "reason": "BD AIT"})
    assert r_acc.status_code == 202
    appr = r_acc.get_json()["approval_id"]
    hdr_o = _login(client, OWNER)
    assert client.post(f"/admin/api/approvals/{appr}/decide", headers=hdr_o, json={"decision": "approved"}).status_code == 200
    with app.app_context():
        assert query_one("SELECT value_json FROM system_settings WHERE key = 'tax_withholding_percent'")["value_json"]["percent"] == 10.0
    try:
        r_pay = client.post(f"/payroll/api/items/{item_id}/pay", headers=hdr_o, json={"account_code": "1010"})
        assert r_pay.status_code == 200 and r_pay.get_json()["tax_bdt"] == "1000.00" and r_pay.get_json()["net_bdt"] == "9000.00"
        je = r_pay.get_json()["journal_entry_id"]
        with app.app_context():
            codes = {r["code"]: r for r in query_all("SELECT a.code, jl.debit_bdt, jl.credit_bdt FROM journal_lines jl JOIN accounts a ON a.id = jl.account_id WHERE jl.journal_entry_id = %s", (je,))}
            assert codes["5000"]["debit_bdt"] == Decimal("10000.00") and codes["2200"]["credit_bdt"] == Decimal("1000.00") and codes["1010"]["credit_bdt"] == Decimal("9000.00")
        # remittance: reference required, cannot exceed balance
        assert client.post("/payroll/api/tds/remit", headers=hdr_o, json={"amount_bdt": 500}).status_code == 400
        assert client.post("/payroll/api/tds/remit", headers=hdr_o, json={"amount_bdt": 999999999, "reference": "CH-1"}).status_code == 409
        r_rem = client.post("/payroll/api/tds/remit", headers=hdr_o, json={"amount_bdt": 500, "reference": "CHALLAN-77"})
        assert r_rem.status_code == 201
        assert _tb_diff(client) == "0.00"
        # a corrupted stored value must give a clean 409, not a 500
        _set_system_setting(app, "tax_withholding_percent", {"percent": "abc"})
        hdr_acc = _login(client, ACCOUNTS)
        assert _run(client, hdr_acc, "2025-02").status_code == 409
    finally:
        _set_system_setting(app, "tax_withholding_percent", {"percent": 0.0, "note": "Confirm with company accountant"})
        _archive_employee(app, emp)


# ---------------------------------------------------------------- B-19 payroll page scoping
def test_b19_payroll_page_is_scoped_by_permission(app, client):
    _login(client, EDITOR)
    with app.app_context():
        others = [r["full_name"] for r in query_all("SELECT e.full_name FROM employees e JOIN users u ON u.id = e.user_id WHERE u.email <> 'editor@storyzenic.com' AND e.status = 'active'")]
        own = query_one("SELECT e.full_name FROM employees e JOIN users u ON u.id = e.user_id WHERE u.email = 'editor@storyzenic.com'")["full_name"]
    html = client.get("/payroll").get_data(as_text=True)
    assert own in html
    assert all(name not in html for name in others if name != own)
    _login(client, OWNER)
    full = client.get("/payroll").get_data(as_text=True)
    assert any(name in full for name in others)


# ---------------------------------------------------------------- B-20 pay profile reject / supersede
def test_b20_pay_profile_reject_and_effective_dating(app, client):
    emp = _new_employee(app, "PROF20")
    p1 = _add_profile(app, emp, 10000, "2025-01-01", None, status="active")
    hdr = _login(client, ACCOUNTS)
    body = {"employee_id": emp, "pay_type": "fixed", "base_amount": 12000, "currency": "BDT", "effective_from": "2026-01-15", "reason": "raise"}
    assert client.post("/payroll/api/profiles", headers=hdr, json={**body, "currency": "XXX"}).status_code == 400
    assert client.post("/payroll/api/profiles", headers=hdr, json={**body, "base_amount": -5}).status_code == 400
    assert client.post("/payroll/api/profiles", headers=hdr, json={**body, "employee_id": "abc"}).status_code == 400
    r = client.post("/payroll/api/profiles", headers=hdr, json=body)
    assert r.status_code == 201
    p2, appr = r.get_json()["pay_profile"]["id"], r.get_json()["approval_id"]
    hdr_o = _login(client, OWNER)
    assert client.post(f"/admin/api/approvals/{appr}/decide", headers=hdr_o, json={"decision": "rejected", "decision_note": "no"}).status_code == 200
    with app.app_context():
        assert query_one("SELECT status FROM pay_profiles WHERE id = %s", (p2,))["status"] == "rejected"
        assert query_one("SELECT payload_json FROM approvals WHERE id = %s", (appr,))["payload_json"]["effective_from"] == "2026-01-15"
    hdr = _login(client, ACCOUNTS)
    r2 = client.post("/payroll/api/profiles", headers=hdr, json=body)
    p3, appr2 = r2.get_json()["pay_profile"]["id"], r2.get_json()["approval_id"]
    hdr_o = _login(client, OWNER)
    assert client.post(f"/admin/api/approvals/{appr2}/decide", headers=hdr_o, json={"decision": "approved"}).status_code == 200
    with app.app_context():
        old = query_one("SELECT status, effective_to FROM pay_profiles WHERE id = %s", (p1,))
        assert old["status"] == "superseded" and str(old["effective_to"]) == "2026-01-14"
        assert query_one("SELECT status FROM pay_profiles WHERE id = %s", (p3,))["status"] == "active"
    _archive_employee(app, emp)


# ---------------------------------------------------------------- B-44 pay item edge cases
def test_b44_pay_item_validation_atomic_approval_and_null_creator(app, client):
    hdr = _login(client, ACCOUNTS)
    assert client.post("/payroll/api/items", headers=hdr, json={"employee_id": "abc", "amount": 5}).status_code == 400
    assert client.post("/payroll/api/items", headers=hdr, json={"employee_id": 999999, "amount": 5}).status_code == 404
    emp = _new_employee(app, "ITEM44")
    assert client.post("/payroll/api/items", headers=hdr, json={"employee_id": emp, "amount": 5, "project_id": "x"}).status_code == 400
    r = client.post("/payroll/api/items", headers=hdr, json={"employee_id": emp, "amount": 50, "source_type": "bonus"})
    assert r.status_code == 201
    with app.app_context():
        assert query_one("SELECT status FROM approvals WHERE id = %s", (r.get_json()["approval_id"],))["status"] == "pending"
    with app.app_context(), db_cursor(commit=True) as cur:
        cur.execute("INSERT INTO pay_items (employee_id, source_type, description, amount, amount_bdt, status, creator_id) VALUES (%s, 'bonus', 'null creator', 10, 10, 'pending', NULL) RETURNING id", (emp,))
        nid = cur.fetchone()["id"]
    hdr_o = _login(client, OWNER)
    r_ok = client.post(f"/payroll/api/items/{nid}/approve", headers=hdr_o, json={})
    assert r_ok.status_code == 200 and r_ok.get_json()["pay_item"]["status"] == "approved"
    _archive_employee(app, emp)


# ---------------------------------------------------------------- B-22 vendor AIT / payment
def test_b22_po_ait_split_payment_and_currency_check(app, client):
    hdr_o = _login(client, OWNER)
    vid = client.post("/vendors/api/vendors", headers=hdr_o, json={"name": "AIT Vendor", "vendor_type": "freelancer", "currency": "BDT"}).get_json()["vendor"]["id"]
    assert client.post("/vendors/api/purchase-orders", headers=hdr_o, json={"vendor_id": vid, "description": "wrong ccy", "amount": 100, "currency": "USD"}).status_code == 400
    assert client.post("/vendors/api/purchase-orders", headers=hdr_o, json={"vendor_id": vid, "description": "bad ait", "amount": 100, "ait_tds_percent": 120}).status_code == 400
    hdr_pm = _login(client, PM)
    po = client.post("/vendors/api/purchase-orders", headers=hdr_pm, json={"vendor_id": vid, "description": "Voiceover", "amount": 10000, "ait_tds_percent": 10}).get_json()["purchase_order"]
    assert re.fullmatch(r"PO-\d{6}-\d{6}", po["po_number"])
    hdr_a = _login(client, ACCOUNTS)
    rb = client.post(f"/vendors/api/purchase-orders/{po['id']}/post-bill", headers=hdr_a, json={})
    assert rb.status_code == 200 and Decimal(str(rb.get_json()["purchase_order"]["ait_tds_bdt"])) == Decimal("1000.00")
    with app.app_context():
        codes = {r["code"]: r for r in query_all("SELECT a.code, jl.debit_bdt, jl.credit_bdt FROM journal_lines jl JOIN accounts a ON a.id = jl.account_id WHERE jl.journal_entry_id = %s", (rb.get_json()["journal_entry_id"],))}
        assert codes["2010"]["credit_bdt"] == Decimal("9000.00") and codes["2200"]["credit_bdt"] == Decimal("1000.00")
    assert client.post(f"/vendors/api/purchase-orders/{po['id']}/pay", headers=hdr_a, json={"account_code": "1010"}).status_code == 400
    assert client.post(f"/vendors/api/purchase-orders/{po['id']}/pay", headers=hdr_a, json={"reference": "TRX1", "account_code": "1010"}).status_code == 403  # biller cannot also pay (R-B-15)
    hdr_o = _login(client, OWNER)
    rp = client.post(f"/vendors/api/purchase-orders/{po['id']}/pay", headers=hdr_o, json={"reference": "TRX1", "account_code": "1010"})
    assert rp.status_code == 200 and rp.get_json()["purchase_order"]["status"] == "paid"
    with app.app_context():
        assert query_one("SELECT status FROM expenses WHERE id = %s", (po["expense_id"] or rb.get_json()["expense_id"],))["status"] == "paid"
    hdr_a = _login(client, ACCOUNTS)
    assert client.post(f"/vendors/api/purchase-orders/{po['id']}/pay", headers=hdr_a, json={"reference": "TRX2"}).status_code == 409
    assert client.post(f"/vendors/api/purchase-orders/{po['id']}/void", headers=hdr_a, json={"reason": "late"}).status_code == 409
    assert _tb_diff(client) == "0.00"


def test_b27_po_void_links_reversal_and_stores_reason(app, client):
    hdr_o = _login(client, OWNER)
    vid = client.post("/vendors/api/vendors", headers=hdr_o, json={"name": "Void Vendor"}).get_json()["vendor"]["id"]
    po = client.post("/vendors/api/purchase-orders", headers=hdr_o, json={"vendor_id": vid, "description": "x", "amount": 500}).get_json()["purchase_order"]
    hdr_a = _login(client, ACCOUNTS)
    client.post(f"/vendors/api/purchase-orders/{po['id']}/post-bill", headers=hdr_a, json={})
    assert client.post(f"/vendors/api/purchase-orders/{po['id']}/void", headers=hdr_a, json={"reason": "duplicate order"}).status_code == 200
    with app.app_context():
        row = query_one("SELECT status, void_reason, voided_by, journal_entry_id FROM purchase_orders WHERE id = %s", (po["id"],))
        assert row["status"] == "voided" and row["void_reason"] == "duplicate order" and row["voided_by"] is not None
        assert query_one("SELECT id FROM journal_entries WHERE reversed_entry_id = %s", (row["journal_entry_id"],)) is not None


# ---------------------------------------------------------------- B-21 contract versions / retainer
def test_b21_contract_versions_cannot_mint_credits_or_change_terms_without_approval(app, client):
    hdr = _login(client, PM)
    with app.app_context():
        ctr = query_one("SELECT c.id, cv.id AS vid, cv.retainer_credits_remaining AS credits, cv.monthly_fee, cv.version_number FROM contracts c JOIN contract_versions cv ON cv.contract_id = c.id AND cv.version_number = c.current_version ORDER BY c.id LIMIT 1")
    r = client.post(f"/clients/api/contracts/{ctr['id']}/versions", headers=hdr, json={"retainer_credits_remaining": 9999, "terms_notes": "notes only"})
    assert r.status_code == 201 and r.get_json()["version"]["retainer_credits_remaining"] == ctr["credits"]
    new_vid = r.get_json()["version"]["id"]
    r_fee = client.post(f"/clients/api/contracts/{ctr['id']}/versions", headers=hdr, json={"monthly_fee": 99999})
    assert r_fee.status_code == 400  # reason required
    r_fee = client.post(f"/clients/api/contracts/{ctr['id']}/versions", headers=hdr, json={"monthly_fee": 99999, "reason": "renegotiated"})
    assert r_fee.status_code == 202
    appr = r_fee.get_json()["approval_id"]
    with app.app_context():
        assert query_one("SELECT current_version FROM contracts WHERE id = %s", (ctr["id"],))["current_version"] == ctr["version_number"] + 1
    hdr_o = _login(client, OWNER)
    assert client.post(f"/admin/api/approvals/{appr}/decide", headers=hdr_o, json={"decision": "approved"}).status_code == 200
    with app.app_context():
        cur_v = query_one("SELECT cv.monthly_fee, cv.retainer_credits_remaining, cv.created_by FROM contracts c JOIN contract_versions cv ON cv.contract_id = c.id AND cv.version_number = c.current_version WHERE c.id = %s", (ctr["id"],))
        assert cur_v["monthly_fee"] == Decimal("99999.00") and cur_v["retainer_credits_remaining"] == ctr["credits"]
    hdr = _login(client, PM)
    assert client.post(f"/clients/api/contract-versions/{ctr['vid']}/retainer-adjust", headers=hdr, json={"delta_credits": 1, "reason": "old version"}).status_code == 409
    assert client.post(f"/clients/api/contract-versions/{new_vid}/retainer-adjust", headers=hdr, json={"delta_credits": 1, "reason": "stale"}).status_code == 409
    assert client.post("/clients/api/contract-versions/99999999/retainer-adjust", headers=hdr, json={"delta_credits": 1, "reason": "x"}).status_code == 404
    assert client.post(f"/clients/api/contract-versions/{new_vid}/retainer-adjust", headers=hdr, json={"delta_credits": "x", "reason": "x"}).status_code == 400
    assert client.post(f"/clients/api/contract-versions/{new_vid}/retainer-adjust", headers=hdr, json={"delta_credits": 5000, "reason": "x"}).status_code == 400


# ---------------------------------------------------------------- B-43 approvals engine
def test_b43_approvals_expire_and_unknown_types_cannot_be_approved(app, client):
    hdr = _login(client, ACCOUNTS)
    inv = _make_invoice(client, hdr, app, amount=20)
    appr = client.post(f"/accounting/api/invoices/{inv['id']}/void-request", headers=hdr, json={"reason": "stale"}).get_json()["approval_id"]
    with app.app_context(), db_cursor(commit=True) as cur:
        cur.execute("UPDATE approvals SET expires_at = NOW() - INTERVAL '1 day' WHERE id = %s", (appr,))
        cur.execute("SELECT id FROM users WHERE email = 'accounts@storyzenic.com'")
        acc_id = cur.fetchone()["id"]
        cur.execute("INSERT INTO approvals (entity_type, entity_id, action_type, payload_json, creator_id) VALUES ('mystery', 1, 'noop', '{}', %s) RETURNING id", (acc_id,))
        weird = cur.fetchone()["id"]
    hdr_o = _login(client, OWNER)
    r = client.post(f"/admin/api/approvals/{appr}/decide", headers=hdr_o, json={"decision": "approved"})
    assert r.status_code == 400 and "expired" in r.get_json()["error"].lower()
    r2 = client.post(f"/admin/api/approvals/{weird}/decide", headers=hdr_o, json={"decision": "approved"})
    assert r2.status_code == 400 and "handler" in r2.get_json()["error"].lower()
    with app.app_context():
        assert query_one("SELECT status FROM invoices WHERE id = %s", (inv["id"],))["status"] == "sent"
    assert client.post(f"/admin/api/approvals/{weird}/decide", headers=hdr_o, json={"decision": "rejected"}).status_code == 200


def test_b43_fx_settlement_override_keeps_requester_on_payment(app, client):
    hdr = _login(client, ACCOUNTS)
    inv = _make_invoice(client, hdr, app, amount=1000)
    r = _pay(client, hdr, inv["id"], amount_received_fx=1000, actual_bdt_received=90000, request_approval=True, reason="client settlement agreement")
    assert r.status_code == 202
    hdr_o = _login(client, OWNER)
    assert client.post(f"/admin/api/approvals/{r.get_json()['approval_id']}/decide", headers=hdr_o, json={"decision": "approved"}).status_code == 200
    with app.app_context():
        pay = query_one("SELECT u.email FROM payments p JOIN users u ON u.id = p.created_by WHERE p.invoice_id = %s", (inv["id"],))
        assert pay["email"] == "accounts@storyzenic.com"


# ---------------------------------------------------------------- B-37 / B-38 PDF + print
def test_b37_invoice_documents_show_vat_credit_notes_and_proposal_pdf_survives_bad_items(app, client):
    from app.pdf_engine import build_invoice_pdf, build_proposal_pdf

    hdr = _login(client, ACCOUNTS)
    inv = _make_invoice(client, hdr, app, amount=1000, vat_mode="local_vat", vat_percent=10)
    assert client.post("/accounting/api/credit-notes", headers=hdr, json={"invoice_id": inv["id"], "amount_fx": 11, "reason": "rounding", "refund_channel": "ar_credit"}).status_code == 201
    html = client.get(f"/print/invoice/{inv['id']}").get_data(as_text=True)
    assert "VAT 10.00%" in html and "Credit Notes" in html and "Subtotal" in html
    pdf = client.get(f"/pdf/invoice/{inv['id']}.pdf")
    assert pdf.status_code == 200 and pdf.data.startswith(b"%PDF")
    with app.app_context():
        inv_row = query_one("SELECT * FROM invoices WHERE id = %s", (inv["id"],))
        assert build_invoice_pdf(inv_row, {"company_name": "X" * 400}, [], [], []).startswith(b"%PDF")
        items = [{"description": "ok", "qty": "1.005", "unit_price": "2"}, {"description": "nan", "qty": "nan", "unit_price": "inf"}, "garbage"]
        assert build_proposal_pdf({"id": 1, "title": "T" * 500, "currency": "USD"}, {}, items).startswith(b"%PDF")


def test_b38_pdf_filename_sanitised_and_throttled(app, client):
    from app.blueprints.enterprise import _PDF_HITS, _pdf_response

    with app.test_request_context():
        resp = _pdf_response(b"%PDF", 'IN"V\r\nSet-Cookie: x=1/../../a.pdf')
        disp = resp.headers["Content-Disposition"]
        assert "\r" not in disp and "\n" not in disp and disp.count('"') == 2
    hdr = _login(client, OWNER)
    with app.app_context():
        inv_id = query_one("SELECT id FROM invoices ORDER BY id LIMIT 1")["id"]
    app.config["DISABLE_IP_RATE_LIMIT"] = False
    _PDF_HITS.clear()
    try:
        codes = [client.get(f"/pdf/invoice/{inv_id}.pdf").status_code for _ in range(22)]
    finally:
        app.config["DISABLE_IP_RATE_LIMIT"] = True
        _PDF_HITS.clear()
    assert codes.count(429) >= 1 and codes[0] == 200
    assert hdr


# ---------------------------------------------------------------- B-39 BI
def test_b39_bi_params_csv_numbers_and_lightweight_clients_page(app, client, monkeypatch):
    from app.blueprints.bi import _csv_safe

    assert _csv_safe(-1234.5) == -1234.5 and _csv_safe(Decimal("-3")) == Decimal("-3")
    assert _csv_safe("=1+1") == "'=1+1" and _csv_safe("-cmd") == "'-cmd" and _csv_safe(None) == ""
    _login(client, OWNER)
    j = client.get("/bi/api/summary?range=%0d%0aevil&currency=JPY").get_json()
    assert j["date_range"] == "90d" and j["currency"] == "BDT"
    r = client.get("/bi/export.csv?range=junk&currency=zzz")
    assert r.status_code == 200 and "storyzenic-bi-90d-bdt.csv" in r.headers["Content-Disposition"]
    assert "CUSTOM_FIELD" not in r.get_data(as_text=True)
    import app.analytics_service as analytics

    def _boom(*a, **kw):
        raise AssertionError("clients page must not run the full BI computation")

    monkeypatch.setattr(analytics, "compute_bi_analytics", _boom)
    assert client.get("/clients").status_code == 200


def test_b23_bi_revenue_excludes_vat_and_drafts_and_flags_missing_fx(app, client):
    from app.analytics_service import compute_bi_analytics

    hdr = _login(client, ACCOUNTS)
    with app.app_context():
        before = compute_bi_analytics("all", "BDT")["kpis"]["rev_bdt"]
    _make_invoice(client, hdr, app, amount=1000, vat_mode="local_vat", vat_percent=10)
    with app.app_context(), db_cursor(commit=True) as cur:
        cur.execute(
            "INSERT INTO invoices (invoice_number, client_id, currency, subtotal, total_amount, fx_rate_to_bdt, total_bdt_invoice_date, status) VALUES ('B23-DRAFT', %s, 'USD', 500, 500, 120, 60000, 'draft')",
            (_first_client_id(app),),
        )
        after = compute_bi_analytics("all", "BDT")
    assert Decimal(str(after["kpis"]["rev_bdt"])) - Decimal(str(before)) == Decimal("120000.00")  # net of VAT, draft excluded
    assert "fx_warnings" in after


# ---------------------------------------------------------------- B-40 assets
def test_b40_assets_state_machine_license_masking_and_limits(app, client):
    hdr = _login(client, OWNER)
    emp_a, emp_b = _new_employee(app, "ASSETA"), _new_employee(app, "ASSETB")
    tag = f"B40-{emp_a}"
    r = client.post("/assets/api/hardware", headers=hdr, json={"asset_tag": tag, "brand_model": "Mac Studio", "purchase_cost_bdt": 100})
    assert r.status_code == 201
    aid = r.get_json()["hardware"]["id"]
    assert client.post("/assets/api/hardware", headers=hdr, json={"asset_tag": tag, "brand_model": "dup"}).status_code == 409
    assert client.post("/assets/api/hardware", headers=hdr, json={"asset_tag": tag + "x", "brand_model": "neg", "purchase_cost_bdt": -1}).status_code == 400
    url = f"/assets/api/hardware/{aid}/assign"
    assert client.post(url, headers=hdr, json={"action": "return", "employee_id": emp_a}).status_code == 409  # not assigned
    assert client.post(url, headers=hdr, json={"action": "handover", "employee_id": emp_a}).status_code == 200
    assert client.post(url, headers=hdr, json={"action": "handover", "employee_id": emp_b}).status_code == 409  # already assigned
    assert client.post(url, headers=hdr, json={"action": "return", "employee_id": emp_b}).status_code == 409  # not the holder
    assert client.post(url, headers=hdr, json={"action": "return", "employee_id": emp_a}).status_code == 200
    with app.app_context(), db_cursor(commit=True) as cur:
        cur.execute("UPDATE hardware_assets SET status = 'retired' WHERE id = %s", (aid,))
    assert client.post(url, headers=hdr, json={"action": "handover", "employee_id": emp_a}).status_code == 409

    with app.app_context(), db_cursor(commit=True) as cur:
        cur.execute("INSERT INTO subscriptions (vendor_name, domain, renewal_date, seats_total) VALUES ('B40 Soft', 'b40.test', CURRENT_DATE + 30, 1) RETURNING id")
        sub_id = cur.fetchone()["id"]
    secret = "SERIAL-KEY-1234-ABCD-9876"
    rl = client.post("/assets/api/licenses", headers=hdr, json={"subscription_id": sub_id, "seat_email_or_key": secret})
    assert rl.status_code == 201 and secret not in rl.get_data(as_text=True)
    with app.app_context():
        stored = query_one("SELECT seat_email_or_key FROM licenses WHERE id = %s", (rl.get_json()["license"]["id"],))["seat_email_or_key"]
        assert stored.startswith("enc:v1:") and secret not in stored
    assert client.post("/assets/api/licenses", headers=hdr, json={"subscription_id": sub_id, "seat_email_or_key": "second"}).status_code == 409  # seat limit
    assert secret not in client.get("/assets").get_data(as_text=True)

    with app.app_context(), db_cursor(commit=True) as cur:
        cur.execute("UPDATE hardware_assets SET status = 'available' WHERE id = %s", (aid,))
    book = {"asset_id": aid, "employee_id": emp_a, "start_at": "2031-01-01T10:00:00Z", "end_at": "2031-01-01T12:00:00Z"}
    b1 = client.post("/assets/api/bookings", headers=hdr, json=book)
    assert b1.status_code == 201
    long = client.post("/assets/api/bookings", headers=hdr, json={**book, "start_at": "2032-01-01T10:00:00Z", "end_at": "2032-06-01T10:00:00Z"})
    assert long.status_code == 400
    assert client.post(f"/assets/api/bookings/{b1.get_json()['booking']['id']}/status", headers=hdr, json={"status": "cancelled"}).status_code == 200
    b2 = client.post("/assets/api/bookings", headers=hdr, json=book)
    assert b2.status_code == 201
    react = client.post(f"/assets/api/bookings/{b1.get_json()['booking']['id']}/status", headers=hdr, json={"status": "confirmed"})
    assert react.status_code == 409
    for e in (emp_a, emp_b):
        _archive_employee(app, e)


# ---------------------------------------------------------------- B-41 capacity
def test_b41_capacity_assign_validates_input_and_keeps_one_active_assignment(app, client):
    hdr = _login(client, PM)
    with app.app_context():
        deliv = query_one("SELECT id FROM deliverables ORDER BY id LIMIT 1")
        emp = query_one("SELECT id FROM employees WHERE status = 'active' ORDER BY id LIMIT 1")
    url = "/capacity/api/assign"
    assert client.post(url, headers=hdr, json={"deliverable_id": deliv["id"], "employee_id": 99999999}).status_code == 404
    assert client.post(url, headers=hdr, json={"deliverable_id": deliv["id"], "employee_id": emp["id"], "week_start": "garbage"}).status_code == 400
    assert client.post(url, headers=hdr, json={"deliverable_id": deliv["id"], "employee_id": emp["id"], "allocated_hours": 5000}).status_code == 400
    assert client.post(url, headers=hdr, json={"deliverable_id": deliv["id"], "employee_id": emp["id"], "allocated_hours": -3}).status_code == 400
    r = client.post(url, headers=hdr, json={"deliverable_id": deliv["id"], "employee_id": emp["id"], "week_start": "2031-03-06", "allocated_hours": 6})
    assert r.status_code == 201 and r.get_json()["assignment"]["week_start"] == "Mon, 03 Mar 2031 00:00:00 GMT"
    r2 = client.post(url, headers=hdr, json={"deliverable_id": deliv["id"], "employee_id": emp["id"], "allocated_hours": 4})
    assert r2.status_code == 201
    with app.app_context():
        assert query_one("SELECT COUNT(*) AS c FROM assignments WHERE deliverable_id = %s AND status = 'active'", (deliv["id"],))["c"] == 1
        with pytest.raises(psycopg.errors.UniqueViolation), db_cursor(commit=True) as cur:
            cur.execute("INSERT INTO assignments (deliverable_id, employee_id, week_start, allocated_hours, status) VALUES (%s, %s, CURRENT_DATE, 1, 'active')", (deliv["id"], emp["id"]))


# ---------------------------------------------------------------- B-42 enterprise hygiene
def test_b42_chatter_requires_edit_and_helpdesk_ids_are_validated(app, client):
    with app.app_context():
        inv_id = query_one("SELECT id FROM invoices ORDER BY id LIMIT 1")["id"]
    hdr_pm = _login(client, PM)  # PM has no accounting access at all
    assert client.post(f"/api/chatter/invoice/{inv_id}/message", headers=hdr_pm, json={"body": "hi"}).status_code == 403
    hdr_a = _login(client, ACCOUNTS)
    assert client.post(f"/api/chatter/invoice/{inv_id}/message", headers=hdr_a, json={"body": "x" * 4001}).status_code == 400
    assert client.post(f"/api/chatter/invoice/{inv_id}/message", headers=hdr_a, json={"body": "@owner please look"}).status_code == 201

    hdr_pm = _login(client, PM)
    with app.app_context():
        cl = query_one("SELECT id FROM clients ORDER BY id LIMIT 1")
        other_deliv = query_one("SELECT id FROM deliverables WHERE client_id <> %s ORDER BY id LIMIT 1", (cl["id"],))
        client_user = query_one("SELECT u.id FROM users u JOIN designations d ON d.id = u.designation_id WHERE d.code = 'client' ORDER BY u.id LIMIT 1")
    base = {"client_id": cl["id"], "subject": "Help", "description": "needed"}
    if other_deliv:
        assert client.post("/helpdesk/api/tickets", headers=hdr_pm, json={**base, "deliverable_id": other_deliv["id"]}).status_code == 400
    assert client.post("/helpdesk/api/tickets", headers=hdr_pm, json={**base, "assigned_to": client_user["id"]}).status_code == 400
    assert client.post("/helpdesk/api/tickets", headers=hdr_pm, json={**base, "assigned_to": "zzz"}).status_code == 400
    assert client.post("/helpdesk/api/tickets", headers=hdr_pm, json=base).status_code == 201


def test_b42_esign_race_and_input_limits(app, client):
    hdr = _login(client, OWNER)
    with app.app_context():
        prop = query_one("SELECT id FROM contracts ORDER BY id LIMIT 1")
    r = client.post("/api/esign/create", headers=hdr, json={"entity_type": "contract", "entity_id": prop["id"]})
    assert r.status_code == 201
    token = r.get_json()["sign_url"].rsplit("/", 1)[1]
    mailbox_code = r.get_json()["mailbox_code"]
    anon = app.test_client()
    page = anon.get(f"/sign/{token}")
    csrf = re.search(r'name="csrf_token" value="([^"]+)"', page.get_data(as_text=True)) or re.search(r'csrf-token" content="([^"]+)"', page.get_data(as_text=True))
    form = {"decision": "signed", "signer_name": "S" * 500, "signature_note": "N" * 5000, "mailbox_code": mailbox_code, "csrf_token": csrf.group(1) if csrf else ""}
    ok = anon.post(f"/sign/{token}", data=form)
    assert ok.status_code == 200
    with app.app_context():
        row = query_one("SELECT signer_name, signature_note FROM esign_requests WHERE token = %s", (token,))
        assert len(row["signer_name"]) == 120 and len(row["signature_note"]) == 1000
        assert query_one("SELECT id FROM audit_log WHERE action = 'esign_signed' ORDER BY id DESC LIMIT 1") is not None
    again = anon.post(f"/sign/{token}", data=form)
    assert again.status_code == 409


def test_b42_shift_swaps_are_bounded_and_holidays_not_silently_overwritten(app, client):
    hdr_pm = _login(client, PM)
    today = today_dhaka()
    far = (today + timedelta(days=400)).isoformat()
    assert client.post("/attendance/api/shift-swaps", headers=hdr_pm, json={"requester_id": 1, "swap_date": far}).status_code == 400
    assert client.post("/attendance/api/shift-swaps", headers=hdr_pm, json={"requester_id": 1, "swap_date": "not-a-date"}).status_code == 400
    ok = client.post("/attendance/api/shift-swaps", headers=hdr_pm, json={"requester_id": 1, "swap_date": (today + timedelta(days=5)).isoformat(), "swap_end_date": (today + timedelta(days=6)).isoformat(), "target_shift_id": 1})
    assert ok.status_code == 201 and ok.get_json()["shift_swap"]["swap_end_date"] is not None
    hdr_ed = _login(client, EDITOR)  # no manager rights: only own swaps
    assert client.post("/attendance/api/shift-swaps", headers=hdr_ed, json={"requester_id": 999999, "swap_date": today.isoformat()}).status_code in (403, 404)

    hdr_pm = _login(client, PM)
    hday = (today + timedelta(days=200)).isoformat()
    assert client.post("/leave-calendar/api/holidays", headers=hdr_pm, json={"holiday_date": "bad", "name": "x"}).status_code == 400
    assert client.post("/leave-calendar/api/holidays", headers=hdr_pm, json={"holiday_date": "1999-01-01", "name": "x"}).status_code == 400
    assert client.post("/leave-calendar/api/holidays", headers=hdr_pm, json={"holiday_date": hday, "name": "Victory"}).status_code == 201
    assert client.post("/leave-calendar/api/holidays", headers=hdr_pm, json={"holiday_date": hday, "name": "Renamed"}).status_code == 409
    assert client.post("/leave-calendar/api/holidays", headers=hdr_pm, json={"holiday_date": hday, "name": "Renamed", "overwrite": True}).status_code == 201
