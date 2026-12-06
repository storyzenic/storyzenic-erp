"""Round-2 remediation tests for audit area B (R-B-01 .. R-B-37): accounting, payroll, enterprise, clients, assets, BI."""
from __future__ import annotations

from contextlib import contextmanager
from datetime import date, timedelta
from decimal import Decimal
import inspect
import re

import psycopg
import pytest

from app.auth import hash_password
from app.blueprints.accounting import MissingFXRateError, resolve_fx_rate
from app.db import db_cursor, query_all, query_one
from app.utils import today_dhaka
from tests.conftest import login_as

OWNER = ("owner@storyzenic.com", "StoryZenic!2026")
ACCOUNTS = ("accounts@storyzenic.com", "Accounts!2026")
PM = ("pm@storyzenic.com", "PM!2026")
CLIENT_USER = ("client@creatorhub.example", "Client!2026")
R2_PASSWORD = "R2-Test-Passw0rd!"
R2_ACC_A = ("r2-acc-a@example.test", R2_PASSWORD)
R2_ACC_B = ("r2-acc-b@example.test", R2_PASSWORD)


def _login(client, who):
    return {"X-CSRF-Token": login_as(client, *who)}


def _ensure_user(app, who, designation="accounts") -> int:
    email = who[0]
    with app.app_context(), db_cursor(commit=True) as cur:
        cur.execute("SELECT id FROM users WHERE email = %s", (email,))
        row = cur.fetchone()
        if row:
            return row["id"]
        cur.execute("SELECT id FROM designations WHERE code = %s", (designation,))
        did = cur.fetchone()["id"]
        cur.execute(
            "INSERT INTO users (email, password_hash, full_name, designation_id) VALUES (%s, %s, %s, %s) RETURNING id",
            (email, hash_password(who[1]), f"R2 {email.split('@')[0]}", did),
        )
        return cur.fetchone()["id"]


def _user_id(app, email) -> int:
    with app.app_context():
        return query_one("SELECT id FROM users WHERE email = %s", (email,))["id"]


def _first_client_id(app) -> int:
    with app.app_context():
        return query_one("SELECT id FROM clients ORDER BY id LIMIT 1")["id"]


def _make_invoice(client, hdr, app, amount=1000, currency="USD", **extra) -> dict:
    body = {"client_id": _first_client_id(app), "currency": currency, "total_amount": amount, "description": "R2 test", **extra}
    if currency == "USD" and "fx_rate_to_bdt" not in body:
        body["fx_rate_to_bdt"] = 120.0
    r = client.post("/accounting/api/invoices", headers=hdr, json=body)
    assert r.status_code == 201, r.get_json()
    return r.get_json()["invoice"]


def _tb_diff(client) -> str:
    return client.get("/accounting/api/trial-balance").get_json()["difference"]


def _exec(app, sql, params=()):
    with app.app_context(), db_cursor(commit=True) as cur:
        cur.execute(sql, params)


def _one(app, sql, params=()):
    with app.app_context():
        return query_one(sql, params)


def _all(app, sql, params=()):
    with app.app_context():
        return query_all(sql, params)


def _decide(client, hdr, approval_id, decision="approved"):
    return client.post(f"/admin/api/approvals/{approval_id}/decide", headers=hdr, json={"decision": decision})


def _insert_fx(app, currency, rate, on_date, source="manual"):
    _exec(app, "INSERT INTO fx_rates (currency, rate_to_bdt, effective_date, source) VALUES (%s, %s, %s, %s)", (currency, rate, on_date, source))


def _delete_fx(app, currency, dates):
    with app.app_context(), db_cursor(commit=True) as cur:
        cur.execute("ALTER TABLE fx_rates DISABLE TRIGGER trg_fx_rates_immutable")
        cur.execute("DELETE FROM fx_rates WHERE currency = %s AND effective_date = ANY(%s)", (currency, list(dates)))
        cur.execute("ALTER TABLE fx_rates ENABLE TRIGGER trg_fx_rates_immutable")


@contextmanager
def _fx_sandbox(app, currency):
    """Temporarily replace every stored rate of one currency (the table is append-only, so the trigger is paused)."""
    with app.app_context(), db_cursor(commit=True) as cur:
        cur.execute("SELECT * FROM fx_rates WHERE currency = %s", (currency,))
        saved = cur.fetchall()
        cur.execute("ALTER TABLE fx_rates DISABLE TRIGGER trg_fx_rates_immutable")
        cur.execute("DELETE FROM fx_rates WHERE currency = %s", (currency,))
        cur.execute("ALTER TABLE fx_rates ENABLE TRIGGER trg_fx_rates_immutable")
    try:
        yield
    finally:
        with app.app_context(), db_cursor(commit=True) as cur:
            cur.execute("ALTER TABLE fx_rates DISABLE TRIGGER trg_fx_rates_immutable")
            cur.execute("DELETE FROM fx_rates WHERE currency = %s", (currency,))
            for r in saved:
                cur.execute(
                    "INSERT INTO fx_rates (currency, rate_to_bdt, effective_date, source, created_by) VALUES (%s, %s, %s, %s, %s)",
                    (r["currency"], r["rate_to_bdt"], r["effective_date"], r["source"], r.get("created_by")),
                )
            cur.execute("ALTER TABLE fx_rates ENABLE TRIGGER trg_fx_rates_immutable")


def _clear_setting(app, module, key):
    _exec(app, "DELETE FROM module_settings WHERE module_key = %s AND setting_key = %s", (module, key))


def _insert_draft_invoice(app, number, currency="BDT", amount="1000.00", fx="1.0000", issue=None, client_id=None, milestone="retainer") -> int:
    issue = issue or today_dhaka()
    cid = client_id or _first_client_id(app)
    with app.app_context(), db_cursor(commit=True) as cur:
        cur.execute(
            """
            INSERT INTO invoices (invoice_number, client_id, milestone_type, currency, subtotal, total_amount, fx_rate_to_bdt,
                                  total_bdt_invoice_date, issue_date, due_date, status)
            VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, 'draft') RETURNING id
            """,
            (number, cid, milestone, currency, amount, amount, fx, Decimal(amount) * Decimal(fx), issue, issue + timedelta(days=7)),
        )
        return cur.fetchone()["id"]


@pytest.fixture(scope="module", autouse=True)
def _r2_users(app):
    _ensure_user(app, R2_ACC_A)
    _ensure_user(app, R2_ACC_B)


# ================================================================ R-B-01 control parameters are dual-controlled and bounded
def test_r_b_01_control_settings_are_financial_bounded_and_owner_paired(app, client):
    from app.approvals import create_approval_request, decide_approval
    from app.settings_engine import (
        APPROVAL_THRESHOLD_HARD_CAP_BDT,
        FINANCIAL_MODULE_SETTINGS,
        OWNER_ONLY_MODULE_SETTINGS,
        validate_module_settings,
    )

    for key in (
        "max_fx_variance_percent", "fx_override_tolerance_percent", "fx_rate_max_change_percent", "gateway_fee_tolerance_percent",
        "credit_note_approval_threshold_bdt", "expense_approval_threshold_bdt", "payment_channels", "fx_rate_max_age_days",
    ):
        assert ("accounting", key) in FINANCIAL_MODULE_SETTINGS and ("accounting", key) in OWNER_ONLY_MODULE_SETTINGS
    assert ("payroll", "payout_ceiling_blocks") in FINANCIAL_MODULE_SETTINGS

    with app.app_context():
        for key, bad in (
            ("expense_approval_threshold_bdt", 1_000_000_000),
            ("credit_note_approval_threshold_bdt", APPROVAL_THRESHOLD_HARD_CAP_BDT + 1),
            ("fx_rate_max_change_percent", 1_000_000_000),
            ("fx_override_tolerance_percent", 100),
            ("max_fx_variance_percent", 21),
            ("gateway_fee_tolerance_percent", 50),
        ):
            with pytest.raises(ValueError):
                validate_module_settings("accounting", {key: bad})
        with pytest.raises(ValueError):
            validate_module_settings("accounting", {"payment_channels": [{"name": "Wise", "fee_percent": 100}]})
        assert validate_module_settings("accounting", {"expense_approval_threshold_bdt": 25000})["expense_approval_threshold_bdt"] == 25000

    hdr_a = _login(client, R2_ACC_A)
    r = client.post("/settings/api/accounting", headers=hdr_a, json={"settings": {"expense_approval_threshold_bdt": 400000, "invoice_prefix": "INV"}})
    assert r.status_code == 202
    body = r.get_json()
    assert "expense_approval_threshold_bdt" in body["pending_settings"]
    assert body["settings"]["expense_approval_threshold_bdt"] != 400000
    appr = body["pending_approval_id"]

    # a second non-owner cannot approve a control-parameter change; the Owner can
    hdr_b = _login(client, R2_ACC_B)
    r_b = _decide(client, hdr_b, appr)
    assert r_b.status_code == 400 and "Owner" in r_b.get_json()["error"]
    hdr_o = _login(client, OWNER)
    assert _decide(client, hdr_o, appr).status_code == 200
    assert client.get("/settings/api/accounting").get_json()["settings"]["expense_approval_threshold_bdt"] == 400000
    _clear_setting(app, "accounting", "expense_approval_threshold_bdt")

    # an Owner-initiated change may be approved by a non-owner (two people, one of them the Owner)
    r_o = client.post("/settings/api/accounting", headers=hdr_o, json={"settings": {"max_fx_variance_percent": 12}})
    assert r_o.status_code == 202
    hdr_b = _login(client, R2_ACC_B)
    assert _decide(client, hdr_b, r_o.get_json()["pending_approval_id"]).status_code == 200
    _clear_setting(app, "accounting", "max_fx_variance_percent")

    # even a stored out-of-range value is clamped when consumed
    from app.blueprints.accounting import approval_threshold_bdt

    _exec(app, "INSERT INTO module_settings (module_key, setting_key, value_json) VALUES ('accounting', 'expense_approval_threshold_bdt', '{\"value\": 1000000000}'::jsonb) ON CONFLICT (module_key, setting_key) DO UPDATE SET value_json = EXCLUDED.value_json")
    with app.app_context():
        assert approval_threshold_bdt("expense_approval_threshold_bdt") == Decimal(APPROVAL_THRESHOLD_HARD_CAP_BDT)
    _clear_setting(app, "accounting", "expense_approval_threshold_bdt")

    # system settings that are financial need an Owner in the pair as well
    with app.app_context(), db_cursor(commit=True) as cur:
        aid = create_approval_request(
            "system_setting", None, "setting_change", {"key": "tax_withholding_percent", "value": {"percent": 3}}, "r2", _user_id(app, R2_ACC_A[0]), cur=cur,
        )
    with app.app_context(), pytest.raises(ValueError, match="Owner"):
        decide_approval(aid, _user_id(app, R2_ACC_B[0]), "approved")
    with app.app_context():
        decide_approval(aid, _user_id(app, OWNER[0]), "rejected")


# ================================================================ R-B-02 draft invoices can be voided
def test_r_b_02_draft_invoice_void_and_issue_ui(app, client):
    inv_id = _insert_draft_invoice(app, "R2-DRAFT-VOID-1")
    hdr = _login(client, R2_ACC_A)
    r = client.post(f"/accounting/api/invoices/{inv_id}/void-request", headers=hdr, json={"reason": "created by mistake"})
    assert r.status_code == 201
    hdr_o = _login(client, OWNER)
    assert _decide(client, hdr_o, r.get_json()["approval_id"]).status_code == 200
    row = _one(app, "SELECT status, journal_entry_id, void_reason FROM invoices WHERE id = %s", (inv_id,))
    assert row["status"] == "voided" and row["journal_entry_id"] is None and row["void_reason"] == "created by mistake"
    assert _one(app, "SELECT COUNT(*) AS c FROM audit_log WHERE action = 'invoice_voided' AND entity_id = %s", (str(inv_id),))["c"] == 1
    # a voided draft without a journal entry is accepted by the deferred ledger trigger, an issued invoice without one is not
    with app.app_context(), pytest.raises(psycopg.errors.RaiseException), db_cursor(commit=True) as cur:
        cur.execute(
            "INSERT INTO invoices (invoice_number, client_id, milestone_type, currency, subtotal, total_amount, fx_rate_to_bdt, total_bdt_invoice_date, issue_date, due_date, status) "
            "VALUES ('R2-NOJE-SENT', %s, 'one_off', 'BDT', 10, 10, 1, 10, CURRENT_DATE, CURRENT_DATE, 'sent')",
            (_first_client_id(app),),
        )
    html = client.get("/accounting").get_data(as_text=True)
    assert "issueDraft(" in html


# ================================================================ R-B-03 override approvals are pinned to the reviewed state
def test_r_b_03_fx_override_is_bound_to_invoice_balance(app, client):
    hdr_a = _login(client, R2_ACC_A)
    inv = _make_invoice(client, hdr_a, app, amount=1000)
    pay_body = {"channel": "Bank", "actual_bdt_received": 90000, "request_approval": True, "reason": "client short-paid at bank", "reference_code": "R2-03"}
    r = client.post(f"/accounting/api/invoices/{inv['id']}/pay", headers=hdr_a, json=pay_body)
    assert r.status_code == 202
    appr = r.get_json()["approval_id"]
    payload = _one(app, "SELECT payload_json FROM approvals WHERE id = %s", (appr,))["payload_json"]
    assert payload["amount_received_fx"] == "1000.00" and payload["settled_fx_before"] == "0.00"

    # another payment lands before the approver acts -> the approval can no longer be applied
    assert client.post(
        f"/accounting/api/invoices/{inv['id']}/pay", headers=hdr_a,
        json={"channel": "Bank", "amount_received_fx": 400, "actual_bdt_received": 48000, "reference_code": "R2-03-other"},
    ).status_code == 201
    hdr_o = _login(client, OWNER)
    r_dec = _decide(client, hdr_o, appr)
    assert r_dec.status_code == 400 and "balance changed" in r_dec.get_json()["error"]
    assert _one(app, "SELECT COUNT(*) AS c FROM payments WHERE invoice_id = %s AND status = 'posted'", (inv["id"],))["c"] == 1

    # legacy payloads that never pinned the balance are refused
    from app.approvals import create_approval_request

    with app.app_context(), db_cursor(commit=True) as cur:
        legacy = create_approval_request(
            "fx_settlement_override", inv["id"], "fx_settlement_override",
            {"channel": "Bank", "actual_bdt_received": "1000", "amount_received_fx": None, "reference_code": "R2-03-legacy"},
            "legacy", _user_id(app, R2_ACC_A[0]), cur=cur, fingerprint="legacy",
        )
    r_leg = _decide(client, hdr_o, legacy)
    assert r_leg.status_code == 400 and "pin" in r_leg.get_json()["error"]


# ================================================================ R-B-04 concurrent requests are never auto-rejected
def test_r_b_04_sibling_override_requests_coexist_and_conflicts_return_409(app, client):
    hdr_a = _login(client, R2_ACC_A)
    inv = _make_invoice(client, hdr_a, app, amount=1000)
    base = {"channel": "Bank", "request_approval": True, "reason": "bank deduction"}
    r1 = client.post(f"/accounting/api/invoices/{inv['id']}/pay", headers=hdr_a, json={**base, "actual_bdt_received": 40000, "amount_received_fx": 400, "reference_code": "R2-04-A"})
    assert r1.status_code == 202
    hdr_b = _login(client, R2_ACC_B)
    r2 = client.post(f"/accounting/api/invoices/{inv['id']}/pay", headers=hdr_b, json={**base, "actual_bdt_received": 30000, "amount_received_fx": 300, "reference_code": "R2-04-B"})
    assert r2.status_code == 202 and r2.get_json()["approval_id"] != r1.get_json()["approval_id"]
    rows = _all(app, "SELECT status FROM approvals WHERE id = ANY(%s)", ([r1.get_json()["approval_id"], r2.get_json()["approval_id"]],))
    assert [r["status"] for r in rows] == ["pending", "pending"]

    # the very same payment re-requested by another user with different wording is a conflict, not a silent rejection
    r3 = client.post(f"/accounting/api/invoices/{inv['id']}/pay", headers=hdr_b, json={**base, "reason": "different words", "actual_bdt_received": 40000, "amount_received_fx": 400, "reference_code": "R2-04-A"})
    assert r3.status_code == 409 and r3.get_json()["pending_approval_id"] == r1.get_json()["approval_id"]
    assert _one(app, "SELECT status FROM approvals WHERE id = %s", (r1.get_json()["approval_id"],))["status"] == "pending"

    # the creator may still replace their own request
    hdr_a = _login(client, R2_ACC_A)
    r4 = client.post(f"/accounting/api/invoices/{inv['id']}/pay", headers=hdr_a, json={**base, "reason": "reworded", "actual_bdt_received": 40000, "amount_received_fx": 400, "reference_code": "R2-04-A"})
    assert r4.status_code == 202 and r4.get_json()["approval_id"] != r1.get_json()["approval_id"]
    assert _one(app, "SELECT status FROM approvals WHERE id = %s", (r1.get_json()["approval_id"],))["status"] == "rejected"


# ================================================================ R-B-05 splitting cannot bypass thresholds
def test_r_b_05_expense_rolling_window_and_credit_note_cumulative_threshold(app, client):
    hdr_b = _login(client, R2_ACC_B)
    r1 = client.post("/accounting/api/expenses", headers=hdr_b, json={"description": "R2 split A", "amount": 30000, "category": "General"})
    assert r1.status_code == 201 and r1.get_json()["expense"]["status"] == "paid"
    r2 = client.post("/accounting/api/expenses", headers=hdr_b, json={"description": "R2 split B", "amount": 30000, "category": "General"})
    assert r2.status_code == 201 and r2.get_json()["expense"]["status"] == "pending" and r2.get_json()["approval_required"] is True
    # an exact duplicate of a recent expense also needs a second person
    r3 = client.post("/accounting/api/expenses", headers=hdr_b, json={"description": "R2 split A", "amount": 30000, "category": "General"})
    assert r3.get_json()["expense"]["status"] == "pending"
    # the creator cannot approve it, another user can
    assert client.post(f"/accounting/api/expenses/{r2.get_json()['expense']['id']}/approve-pay", headers=hdr_b, json={}).status_code == 403
    hdr_a = _login(client, R2_ACC_A)
    assert client.post(f"/accounting/api/expenses/{r2.get_json()['expense']['id']}/approve-pay", headers=hdr_a, json={}).status_code == 200

    inv = _make_invoice(client, hdr_a, app, amount=1000)
    c1 = client.post("/accounting/api/credit-notes", headers=hdr_a, json={"invoice_id": inv["id"], "amount_fx": 300, "reason": "slice 1", "refund_channel": "ar_credit"})
    assert c1.status_code == 201  # 36,000 BDT
    c2 = client.post("/accounting/api/credit-notes", headers=hdr_a, json={"invoice_id": inv["id"], "amount_fx": 200, "reason": "slice 2", "refund_channel": "ar_credit"})
    assert c2.status_code == 202  # 24,000 BDT is below the threshold alone, but 60,000 cumulative is not
    hdr_b = _login(client, R2_ACC_B)
    assert _decide(client, hdr_b, c2.get_json()["approval_id"]).status_code == 200
    assert _tb_diff(client) == "0.00"


# ================================================================ R-B-06 FX rate controls
def test_r_b_06_first_rate_compounding_backdating_and_staleness(app, client):
    url = "/accounting/api/fx-rates"
    today = today_dhaka()
    with _fx_sandbox(app, "GBP"):
        hdr_a = _login(client, R2_ACC_A)
        # first rate for a currency: reason + Owner approval, never silently inserted
        r = client.post(url, headers=hdr_a, json={"currency": "GBP", "rate_to_bdt": 150})
        assert r.status_code == 400 and r.get_json()["approval_required"] is True and "first rate" in r.get_json()["error"]
        r = client.post(url, headers=hdr_a, json={"currency": "GBP", "rate_to_bdt": 150, "reason": "bootstrap real GBP rate"})
        assert r.status_code == 202
        assert _one(app, "SELECT COUNT(*) AS c FROM fx_rates WHERE currency = 'GBP'")["c"] == 0
        hdr_b = _login(client, R2_ACC_B)
        assert _decide(client, hdr_b, r.get_json()["approval_id"]).status_code == 400  # non-owner
        hdr_o = _login(client, OWNER)
        assert _decide(client, hdr_o, r.get_json()["approval_id"]).status_code == 200
        assert _one(app, "SELECT rate_to_bdt FROM fx_rates WHERE currency = 'GBP'")["rate_to_bdt"] == Decimal("150.0000")

    with _fx_sandbox(app, "GBP"):
        _insert_fx(app, "GBP", 100, today - timedelta(days=40))
        _insert_fx(app, "GBP", 108, today - timedelta(days=20))
        _insert_fx(app, "GBP", 116, today - timedelta(days=10))
        hdr_a = _login(client, R2_ACC_A)
        # +7.3% against the latest rate is within tolerance, but +24.5% against the 30-day reference is not (compounding)
        r = client.post(url, headers=hdr_a, json={"currency": "GBP", "rate_to_bdt": 124.5})
        assert r.status_code == 400 and r.get_json()["approval_required"] is True
        # a backdated rate is compared with the rate in force around that date, not with the latest rate
        r = client.post(url, headers=hdr_a, json={"currency": "GBP", "rate_to_bdt": 116, "effective_date": (today - timedelta(days=30)).isoformat()})
        assert r.status_code == 400 and r.get_json()["approval_required"] is True
        r = client.post(url, headers=hdr_a, json={"currency": "GBP", "rate_to_bdt": 109, "effective_date": (today - timedelta(days=15)).isoformat()})
        assert r.status_code == 200

    with _fx_sandbox(app, "GBP"):
        _insert_fx(app, "GBP", 150, today - timedelta(days=20))
        with app.app_context():
            with pytest.raises(MissingFXRateError, match="days old"):
                resolve_fx_rate("GBP")
            assert resolve_fx_rate("GBP", as_of=today - timedelta(days=19)) == Decimal("150.0000")
        html = _login(client, ACCOUNTS) and client.get("/accounting").get_data(as_text=True)
        assert "Stale FX rate" in html


# ================================================================ R-B-11 refunds at actual BDT paid out
def test_r_b_11_cash_refund_books_actual_bdt_and_fx_difference(app, client):
    hdr_a = _login(client, R2_ACC_A)
    inv = _make_invoice(client, hdr_a, app, amount=1000)
    assert client.post(
        f"/accounting/api/invoices/{inv['id']}/pay", headers=hdr_a,
        json={"channel": "Bank", "actual_bdt_received": 118000, "reference_code": "R2-11"},
    ).status_code == 201
    body = {"invoice_id": inv["id"], "amount_fx": 500, "reason": "partial refund", "refund_channel": "Bank", "refund_reference": "BANK-R2-11"}
    # more than 10% away from the BDT originally received is rejected
    assert client.post("/accounting/api/credit-notes", headers=hdr_a, json={**body, "actual_bdt_refunded": 30000}).status_code == 400
    r = client.post("/accounting/api/credit-notes", headers=hdr_a, json={**body, "actual_bdt_refunded": 58000})
    assert r.status_code == 202
    hdr_o = _login(client, OWNER)
    assert _decide(client, hdr_o, r.get_json()["approval_id"]).status_code == 200
    cn = _one(app, "SELECT * FROM credit_notes WHERE invoice_id = %s AND refund_channel = 'Bank'", (inv["id"],))
    assert cn["amount_bdt"] == Decimal("60000.00") and cn["refund_actual_bdt"] == Decimal("58000.00") and cn["refund_fx_diff_bdt"] == Decimal("2000.00")
    lines = {r["code"]: r for r in _all(
        app, "SELECT a.code, jl.debit_bdt, jl.credit_bdt FROM journal_lines jl JOIN accounts a ON a.id = jl.account_id WHERE jl.journal_entry_id = %s", (cn["journal_entry_id"],),
    )}
    assert lines["1010"]["credit_bdt"] == Decimal("58000.00") and lines["4200"]["credit_bdt"] == Decimal("2000.00") and lines["4010"]["debit_bdt"] == Decimal("60000.00")

    # default: refund at the BDT rate the cash was actually received at (118,000 / 1,000)
    hdr_a = _login(client, R2_ACC_A)
    r2 = client.post("/accounting/api/credit-notes", headers=hdr_a, json={**body, "amount_fx": 100, "refund_reference": "BANK-R2-11b"})
    assert r2.status_code == 202
    hdr_o = _login(client, OWNER)
    assert _decide(client, hdr_o, r2.get_json()["approval_id"]).status_code == 200
    cn2 = _one(app, "SELECT refund_actual_bdt, refund_fx_diff_bdt FROM credit_notes WHERE invoice_id = %s AND refund_reference = 'BANK-R2-11b'", (inv["id"],))
    assert cn2["refund_actual_bdt"] == Decimal("11800.00") and cn2["refund_fx_diff_bdt"] == Decimal("200.00")
    assert _tb_diff(client) == "0.00"


# ================================================================ R-B-12 / R-B-13 / R-B-32 / R-B-34 input validation
def test_r_b_12_future_dated_invoices_rejected(app, client):
    hdr = _login(client, R2_ACC_A)
    fut = (today_dhaka() + timedelta(days=30)).isoformat()
    r = client.post("/accounting/api/invoices", headers=hdr, json={"client_id": _first_client_id(app), "currency": "BDT", "total_amount": 100, "issue_date": fut})
    assert r.status_code == 400 and "future" in r.get_json()["error"]
    ok = client.post("/accounting/api/invoices", headers=hdr, json={"client_id": _first_client_id(app), "currency": "BDT", "total_amount": 100, "due_date": fut})
    assert ok.status_code == 201


def test_r_b_13_backdated_expense_uses_rate_in_force_on_its_date(app, client):
    today = today_dhaka()
    # The rate has to sit inside fx_rate_max_age_days of the document date (R3-B-03). 40 days
    # before today is 10 days before a document dated 30 days ago, so this still proves the
    # backdated expense uses that rate rather than today's rate.
    _insert_fx(app, "EUR", 100, today - timedelta(days=40), source="manual")
    try:
        hdr = _login(client, R2_ACC_A)
        d = (today - timedelta(days=30)).isoformat()
        r = client.post("/accounting/api/expenses", headers=hdr, json={"description": "R2 backdated EUR", "amount": 10, "currency": "EUR", "expense_date": d})
        assert r.status_code == 201, r.get_json()
        exp = r.get_json()["expense"]
        assert Decimal(str(exp["fx_rate_to_bdt"])) == Decimal("100.0000") and Decimal(str(exp["amount_bdt"])) == Decimal("1000.00")
        je = _one(app, "SELECT entry_date FROM journal_entries WHERE id = %s", (exp["journal_entry_id"],))
        assert je["entry_date"].isoformat() == d
        audit = _one(app, "SELECT new_data FROM audit_log WHERE action = 'expense_recorded' AND entity_id = %s ORDER BY id DESC LIMIT 1", (str(exp["id"]),))
        assert audit["new_data"]["fx_rate"] == "100.0000"
    finally:
        _delete_fx(app, "EUR", [today - timedelta(days=40)])


def test_r_b_32_input_validation_gaps(app, client):
    hdr = _login(client, R2_ACC_A)
    cid = _first_client_id(app)
    url = "/accounting/api/invoices"
    assert client.post(url, headers=hdr, json={"client_id": cid, "currency": "BDT"}).status_code == 400  # no lines, no amount: no silent USD 1000
    assert client.post(url, headers=hdr, json={"client_id": cid, "currency": 123, "total_amount": 5}).status_code == 400
    assert client.post(url, headers=hdr, json={"client_id": cid, "currency": "BDT", "lines": [{"description": "x", "qty": 100000000, "unit_price": 1}]}).status_code == 400
    r = client.post(url, headers=hdr, json={"client_id": cid, "currency": "BDT", "total_amount": 100, "vat_mode": "export_zero_rated", "vat_percent": 15})
    assert r.status_code == 201 and Decimal(str(r.get_json()["invoice"]["vat_percent"])) == Decimal("0")
    assert client.post("/accounting/api/expenses", headers=hdr, json={"description": "x", "amount": 5, "currency": ["BDT"]}).status_code == 400


def test_r_b_34_payment_date_window(app, client):
    hdr = _login(client, R2_ACC_A)
    old_issue = (today_dhaka() - timedelta(days=200)).isoformat()
    inv = _make_invoice(client, hdr, app, amount=500, currency="BDT", issue_date=old_issue)
    pay = {"channel": "Bank", "actual_bdt_received": 500}
    too_early = (today_dhaka() - timedelta(days=201)).isoformat()
    r = client.post(f"/accounting/api/invoices/{inv['id']}/pay", headers=hdr, json={**pay, "payment_date": too_early})
    assert r.status_code == 400 and "precedes" in r.get_json()["error"]
    too_old = (today_dhaka() - timedelta(days=150)).isoformat()
    r = client.post(f"/accounting/api/invoices/{inv['id']}/pay", headers=hdr, json={**pay, "payment_date": too_old})
    assert r.status_code == 400 and "days in the past" in r.get_json()["error"]
    ok = client.post(f"/accounting/api/invoices/{inv['id']}/pay", headers=hdr, json={**pay, "payment_date": (today_dhaka() - timedelta(days=30)).isoformat()})
    assert ok.status_code == 201


# ================================================================ R-B-16 credit note rounding true-up
def test_r_b_16_closing_credit_note_leaves_no_ar_vat_or_revenue_residue(app, client):
    hdr = _login(client, R2_ACC_A)
    inv = _make_invoice(
        client, hdr, app, amount=333.33, vat_mode="local_vat", vat_percent=7.5, fx_rate_to_bdt=121.4567,
        lines=[{"description": "VAT line", "qty": 1, "unit_price": 333.33}],
    )
    assert Decimal(str(inv["vat_bdt"])) > 0
    remaining = Decimal(str(inv["total_amount"]))
    for part in (Decimal("100.00"), Decimal("100.00")):
        r_part = client.post("/accounting/api/credit-notes", headers=hdr, json={"invoice_id": inv["id"], "amount_fx": str(part), "reason": "slice", "refund_channel": "ar_credit"})
        assert r_part.status_code == 201, r_part.get_json()
        remaining -= part
    r = client.post("/accounting/api/credit-notes", headers=hdr, json={"invoice_id": inv["id"], "amount_fx": str(remaining), "reason": "closing", "refund_channel": "ar_credit"})
    assert r.status_code == 201, r.get_json()
    assert _one(app, "SELECT status FROM invoices WHERE id = %s", (inv["id"],))["status"] == "paid"
    net = {
        r["code"]: Decimal(str(r["net"]))
        for r in _all(
            app,
            """
            SELECT a.code, SUM(jl.debit_bdt - jl.credit_bdt) AS net
            FROM journal_entries je JOIN journal_lines jl ON jl.journal_entry_id = je.id JOIN accounts a ON a.id = jl.account_id
            WHERE je.reference_id = %s AND je.reference_type IN ('invoice', 'credit_note')
            GROUP BY a.code
            """,
            (inv["id"],),
        )
    }
    assert net.get("1100", Decimal("0")) == Decimal("0.00")
    assert net.get("2210", Decimal("0")) == Decimal("0.00")
    assert net.get("4010", Decimal("0")) == Decimal("0.00")
    assert _tb_diff(client) == "0.00"


# ================================================================ R-B-17 / R-B-18 draft invoice issue flow
def test_r_b_17_issue_draft_revalues_at_issue_date_and_reports_closed_period(app, client):
    hdr = _login(client, R2_ACC_A)
    stale_issue = today_dhaka() - timedelta(days=20)
    inv_id = _insert_draft_invoice(app, "R2-DRAFT-ISSUE-1", currency="USD", amount="100.00", fx="90.0000", issue=stale_issue)
    r = client.post(f"/accounting/api/invoices/{inv_id}/issue", headers=hdr, json={})
    assert r.status_code == 200, r.get_json()
    inv = r.get_json()["invoice"]
    assert Decimal(str(inv["fx_rate_to_bdt"])) == Decimal("120.0000") and Decimal(str(inv["total_bdt_invoice_date"])) == Decimal("12000.00")
    row = _one(app, "SELECT issue_date, due_date, status FROM invoices WHERE id = %s", (inv_id,))
    assert row["issue_date"] == today_dhaka() and row["status"] == "sent" and (row["due_date"] - row["issue_date"]).days == 7
    assert client.post(f"/accounting/api/invoices/{inv_id}/issue", headers=hdr, json={}).status_code == 409

    assert client.post(f"/accounting/api/invoices/{_insert_draft_invoice(app, 'R2-DRAFT-FUT')}/issue", headers=hdr, json={"issue_date": (today_dhaka() + timedelta(days=3)).isoformat()}).status_code == 400

    month_start = (today_dhaka() - timedelta(days=100)).replace(day=1)
    next_month = (month_start + timedelta(days=32)).replace(day=1)
    key = month_start.strftime("%Y-%m")
    _exec(
        app,
        "INSERT INTO accounting_periods (period_key, fiscal_year, start_date, end_date, status) VALUES (%s, 'FYR2', %s, %s, 'closed') ON CONFLICT DO NOTHING",
        (key, month_start, next_month - timedelta(days=1)),
    )
    try:
        d_id = _insert_draft_invoice(app, "R2-DRAFT-CLOSED", issue=month_start + timedelta(days=5))
        r = client.post(f"/accounting/api/invoices/{d_id}/issue", headers=hdr, json={"issue_date": (month_start + timedelta(days=5)).isoformat()})
        assert r.status_code == 409 and "open fiscal period" in r.get_json()["error"]
        assert _one(app, "SELECT status FROM invoices WHERE id = %s", (d_id,))["status"] == "draft"
    finally:
        _exec(app, "DELETE FROM accounting_periods WHERE period_key = %s", (key,))


def test_r_b_18_fx_form_reports_pending_and_errors(app, client):
    _login(client, ACCOUNTS)
    html = client.get("/accounting").get_data(as_text=True)
    assert 'name="reason"' in html and 'name="effective_date"' in html
    assert "pending Owner approval" in html and "res.j.error" in html


# ================================================================ R-B-07 single payout TDS stacks on the employee's salary
def _new_employee(app, tag: str, user_id: int | None = None, bank: bool = False) -> int:
    with app.app_context(), db_cursor(commit=True) as cur:
        cur.execute(
            "INSERT INTO employees (employee_code, full_name, work_email, department, user_id, bank_account_number) VALUES (%s, %s, %s, 'Production', %s, %s) RETURNING id",
            (f"R2-{tag}", f"R2 {tag}", f"r2-{tag.lower()}@example.test", user_id, "1234567890" if bank else ""),
        )
        return cur.fetchone()["id"]


def _archive_employee(app, emp_id: int) -> None:
    _exec(app, "UPDATE employees SET status = 'archived' WHERE id = %s", (emp_id,))


def _add_profile(app, emp_id, base, start, end=None, status="active", currency="BDT") -> int:
    with app.app_context(), db_cursor(commit=True) as cur:
        cur.execute(
            """
            INSERT INTO pay_profiles (employee_id, pay_type, base_amount, currency, attendance_affects_pay, effective_from, effective_to, status)
            VALUES (%s, 'fixed', %s, %s, TRUE, %s, %s, %s) RETURNING id
            """,
            (emp_id, base, currency, start, end, status),
        )
        return cur.fetchone()["id"]


def _add_item(app, emp_id, amount, source="bonus", status="approved", description=None, creator_id=None, kind="") -> int:
    with app.app_context(), db_cursor(commit=True) as cur:
        cur.execute(
            """
            INSERT INTO pay_items (employee_id, source_type, bonus_or_deduction_kind, description, amount, currency, fx_rate_to_bdt, amount_bdt, status, creator_id)
            VALUES (%s, %s, %s, %s, %s, 'BDT', 1, %s, %s, %s) RETURNING id
            """,
            (emp_id, source, kind, description or f"R2 {source}", amount, amount, status, creator_id),
        )
        return cur.fetchone()["id"]


def _ensure_staff_advance_capacity(app, needed: Decimal) -> None:
    """Give account 1300 enough posted net debit that a recovery of `needed` can credit it."""
    from app.blueprints.accounting import post_balanced_journal

    with app.app_context(), db_cursor(commit=True) as cur:
        cur.execute(
            """
            SELECT COALESCE(SUM(jl.debit_bdt - jl.credit_bdt), 0) AS net
            FROM journal_lines jl
            JOIN journal_entries je ON je.id = jl.journal_entry_id
            JOIN accounts a ON a.id = jl.account_id
            WHERE a.code = '1300' AND je.status = 'posted'
            """
        )
        shortfall = needed - Decimal(str(cur.fetchone()["net"]))
        if shortfall <= Decimal("0.00"):
            return
        cur.execute("SELECT id, code FROM accounts WHERE code IN ('1300', '3000')")
        acc = {r["code"]: r["id"] for r in cur.fetchall()}
        post_balanced_journal(
            cur, today_dhaka(), "r3_test", None, "Fund staff advance capacity",
            [
                {"account_id": acc["1300"], "debit_bdt": shortfall, "credit_bdt": 0, "currency": "BDT", "amount_fx": shortfall, "fx_rate": 1},
                {"account_id": acc["3000"], "debit_bdt": 0, "credit_bdt": shortfall, "currency": "BDT", "amount_fx": shortfall, "fx_rate": 1},
            ],
            None,
        )


def _set_flat_tax(app, percent):
    _exec(
        app,
        "INSERT INTO system_settings (key, value_json) VALUES ('tax_withholding_percent', %s::jsonb) ON CONFLICT (key) DO UPDATE SET value_json = EXCLUDED.value_json",
        (f'{{"percent": {percent}, "note": "Confirm with company accountant"}}',),
    )


def test_r_b_07_single_payout_tds_uses_salary_as_base(app, client):
    _set_flat_tax(app, 0)
    emp = _new_employee(app, "TDS07", bank=True)
    _add_profile(app, emp, 100000, "2023-01-01")
    item = _add_item(app, emp, 10000, creator_id=_user_id(app, R2_ACC_A[0]))
    hdr_o = _login(client, OWNER)
    r = client.post(f"/payroll/api/items/{item}/pay", headers=hdr_o, json={})
    assert r.status_code == 200, r.get_json()
    # annual salary 1.2M sits in the 15% band: a 10,000 bonus carries 1,500 TDS (it used to be 0 because the salary was ignored)
    assert r.get_json()["tax_bdt"] == "1500.00" and r.get_json()["net_bdt"] == "8500.00"
    # a second payout stacks on the one-offs already paid this fiscal year
    item2 = _add_item(app, emp, 20000, creator_id=_user_id(app, R2_ACC_A[0]))
    r2 = client.post(f"/payroll/api/items/{item2}/pay", headers=hdr_o, json={})
    assert r2.status_code == 200 and r2.get_json()["tax_bdt"] == "3000.00"
    _archive_employee(app, emp)
    assert _tb_diff(client) == "0.00"


# ================================================================ R-B-08 open month payroll guard
def test_r_b_08_open_month_requires_explicit_flag_and_is_voidable(app, client):
    from app.blueprints.payroll import execute_payroll_run_void

    month = today_dhaka().strftime("%Y-%m")
    hdr = _login(client, R2_ACC_A)
    r = client.post("/payroll/api/runs", headers=hdr, json={"month_key": month})
    assert r.status_code == 400 and r.get_json()["open_month"] is True
    assert _one(app, "SELECT COUNT(*) AS c FROM payroll_runs WHERE month_key = %s AND status <> 'voided'", (month,))["c"] == 0

    emp = _new_employee(app, "OPEN08")
    _add_profile(app, emp, 12000, "2023-01-01")
    r_denied = client.post("/payroll/api/runs", headers=hdr, json={"month_key": month, "allow_open_month": True})
    assert r_denied.status_code == 403 and r_denied.get_json()["open_month"] is True
    hdr_o = _login(client, OWNER)
    r2 = client.post("/payroll/api/runs", headers=hdr_o, json={"month_key": month, "allow_open_month": True})
    assert r2.status_code == 201 and "warning" in r2.get_json()
    run_id = r2.get_json()["payroll_run"]["id"]
    assert _one(app, "SELECT new_data FROM audit_log WHERE action = 'payroll_run_finalized' AND entity_id = %s", (str(run_id),))["new_data"]["open_month"] is True
    with app.app_context(), db_cursor(commit=True) as cur:
        execute_payroll_run_void(cur, run_id, _user_id(app, OWNER[0]), "r2 test cleanup")
    _archive_employee(app, emp)
    assert _tb_diff(client) == "0.00"


# ================================================================ R-B-09 legacy attendance locks
def test_r_b_09_legacy_locks_are_backfilled_and_released_on_void(app, client):
    from app.blueprints.payroll import execute_payroll_run_void

    emp = _new_employee(app, "LOCK09")
    _add_profile(app, emp, 10000, "2023-01-01")
    for d in ("2024-02-05", "2024-02-06"):
        _exec(app, "INSERT INTO attendance_days (employee_id, work_date, status) VALUES (%s, %s, 'present')", (emp, d))
    hdr = _login(client, R2_ACC_A)
    r = client.post("/payroll/api/runs", headers=hdr, json={"month_key": "2024-02"})
    assert r.status_code == 201, r.get_json()
    run_id = r.get_json()["payroll_run"]["id"]
    q = "SELECT locked_by_payroll, locked_payroll_run_id FROM attendance_days WHERE employee_id = %s ORDER BY work_date"
    assert [x["locked_payroll_run_id"] for x in _all(app, q, (emp,))] == [run_id, run_id]

    migration = open("migrations/031_b2_accounting_round2.sql", encoding="utf-8").read()
    backfill = migration.split("-- 6.")[1].split("-- 7.")[0]
    backfill = backfill[backfill.index("UPDATE attendance_days"):]
    _exec(app, "UPDATE attendance_days SET locked_payroll_run_id = NULL WHERE employee_id = %s", (emp,))
    _exec(app, backfill)
    assert [x["locked_payroll_run_id"] for x in _all(app, q, (emp,))] == [run_id, run_id]

    _exec(app, "UPDATE attendance_days SET locked_payroll_run_id = NULL WHERE employee_id = %s", (emp,))
    with app.app_context(), db_cursor(commit=True) as cur:
        execute_payroll_run_void(cur, run_id, _user_id(app, OWNER[0]), "r2 legacy unlock")
    assert [x["locked_by_payroll"] for x in _all(app, q, (emp,))] == [False, False]
    _archive_employee(app, emp)


# ================================================================ R-B-14 beneficiary cannot approve their own pay
def test_r_b_14_payee_cannot_approve_own_pay_item_or_payroll_run(app, client):
    from app.blueprints.payroll import execute_payroll_run_void

    uid_b = _user_id(app, R2_ACC_B[0])
    emp = _new_employee(app, "SELF14", user_id=uid_b)
    _add_profile(app, emp, 7000, "2023-01-01")
    hdr_o = _login(client, OWNER)
    item = client.post("/payroll/api/items", headers=hdr_o, json={"employee_id": emp, "source_type": "bonus", "amount": 500, "currency": "BDT", "description": "R2 self bonus"}).get_json()
    hdr_b = _login(client, R2_ACC_B)
    assert client.post(f"/payroll/api/items/{item['pay_item']['id']}/approve", headers=hdr_b, json={}).status_code == 403
    assert _decide(client, hdr_b, item["approval_id"]).status_code == 403
    assert _one(app, "SELECT status FROM pay_items WHERE id = %s", (item["pay_item"]["id"],))["status"] == "pending"
    hdr_a = _login(client, R2_ACC_A)
    assert client.post(f"/payroll/api/items/{item['pay_item']['id']}/approve", headers=hdr_a, json={}).status_code == 200

    hdr_o = _login(client, OWNER)
    run = client.post("/payroll/api/runs", headers=hdr_o, json={"month_key": "2024-03"})
    assert run.status_code == 201, run.get_json()
    run_id = run.get_json()["payroll_run"]["id"]
    hdr_b = _login(client, R2_ACC_B)
    r_self = client.post(f"/payroll/api/runs/{run_id}/approve", headers=hdr_b, json={})
    assert r_self.status_code == 403 and "paid by this payroll run" in r_self.get_json()["error"]
    assert client.post(f"/payroll/api/runs/{run_id}/disburse", headers=hdr_b, json={}).status_code == 403
    hdr_a = _login(client, R2_ACC_A)
    assert client.post(f"/payroll/api/runs/{run_id}/approve", headers=hdr_a, json={}).status_code == 200
    with app.app_context(), db_cursor(commit=True) as cur:
        execute_payroll_run_void(cur, run_id, uid_b, "r2 cleanup")

    # profile changes: the payee cannot approve their own raise either
    hdr_o = _login(client, OWNER)
    prof = client.post("/payroll/api/profiles", headers=hdr_o, json={"employee_id": emp, "base_amount": 9000, "currency": "BDT", "effective_from": today_dhaka().isoformat()}).get_json()
    hdr_b = _login(client, R2_ACC_B)
    assert _decide(client, hdr_b, prof["approval_id"]).status_code == 403
    assert _one(app, "SELECT status FROM pay_profiles WHERE id = %s", (prof["pay_profile"]["id"],))["status"] == "pending"
    _archive_employee(app, emp)


# ================================================================ R-B-15 TDS remittance and PO payment controls
def test_r_b_15_tds_remittance_unique_reference_and_threshold_approval(app, client):
    from app.blueprints.accounting import post_balanced_journal

    with app.app_context(), db_cursor(commit=True) as cur:
        cur.execute("SELECT id, code FROM accounts WHERE code IN ('5000', '2200')")
        acc = {r["code"]: r["id"] for r in cur.fetchall()}
        post_balanced_journal(
            cur, today_dhaka(), "r2_test", None, "R2 seed TDS payable",
            [
                {"account_id": acc["5000"], "debit_bdt": 300000, "credit_bdt": 0, "currency": "BDT", "amount_fx": 300000, "fx_rate": 1},
                {"account_id": acc["2200"], "debit_bdt": 0, "credit_bdt": 300000, "currency": "BDT", "amount_fx": 300000, "fx_rate": 1},
            ],
            None,
        )
    hdr_a = _login(client, R2_ACC_A)
    r = client.post("/payroll/api/tds/remit", headers=hdr_a, json={"amount_bdt": 1000, "reference": "R2-CH-1"})
    assert r.status_code == 201
    dup = client.post("/payroll/api/tds/remit", headers=hdr_a, json={"amount_bdt": 500, "reference": "r2-ch-1"})
    assert dup.status_code == 409 and "already recorded" in dup.get_json()["error"]
    big = client.post("/payroll/api/tds/remit", headers=hdr_a, json={"amount_bdt": 60000, "reference": "R2-CH-2"})
    assert big.status_code == 202 and big.get_json()["approval_required"] is True
    assert _one(app, "SELECT COUNT(*) AS c FROM tds_remittances WHERE reference = 'R2-CH-2'")["c"] == 0
    assert _decide(client, hdr_a, big.get_json()["approval_id"]).status_code == 403  # creator
    hdr_b = _login(client, R2_ACC_B)
    assert _decide(client, hdr_b, big.get_json()["approval_id"]).status_code == 200
    row = _one(app, "SELECT amount_bdt, created_by, approved_by FROM tds_remittances WHERE reference = 'R2-CH-2'")
    assert row["amount_bdt"] == Decimal("60000.00") and row["created_by"] == _user_id(app, R2_ACC_A[0]) and row["approved_by"] == _user_id(app, R2_ACC_B[0])
    assert client.post("/payroll/api/tds/remit", headers=hdr_b, json={"amount_bdt": 70000, "reference": "R2-CH-2"}).status_code == 409
    assert _tb_diff(client) == "0.00"


# ================================================================ R-B-29 backdated pay profile
def test_r_b_29_backdated_profile_rejected(app, client):
    from app.approvals import create_approval_request

    emp = _new_employee(app, "BACK29")
    _add_profile(app, emp, 5000, today_dhaka() - timedelta(days=10))
    hdr = _login(client, R2_ACC_A)
    body = {"employee_id": emp, "base_amount": 6000, "currency": "BDT"}
    r = client.post("/payroll/api/profiles", headers=hdr, json={**body, "effective_from": (today_dhaka() - timedelta(days=30)).isoformat()})
    assert r.status_code == 409 and "unpaid days" in r.get_json()["error"]
    ok = client.post("/payroll/api/profiles", headers=hdr, json={**body, "effective_from": (today_dhaka() - timedelta(days=10)).isoformat()})
    assert ok.status_code == 201

    pid = _add_profile(app, emp, 7000, today_dhaka() - timedelta(days=40), status="pending")
    with app.app_context(), db_cursor(commit=True) as cur:
        aid = create_approval_request("pay_profile", pid, "pay_profile_change", {"employee_id": emp}, "r2 legacy backdate", _user_id(app, R2_ACC_A[0]), cur=cur)
    hdr_o = _login(client, OWNER)
    r = _decide(client, hdr_o, aid)
    assert r.status_code == 400 and "earlier" in r.get_json()["error"]
    _archive_employee(app, emp)


# ================================================================ R-B-30 fail closed and deduction accounts
def test_r_b_30_deductions_do_not_pile_up_in_1300_and_missing_accounts_fail_closed(app, client):
    from app.blueprints.payroll import execute_payroll_run_void

    emp = _new_employee(app, "DED30")
    _add_profile(app, emp, 20000, "2023-01-01")
    _add_item(app, emp, 500, source="deduction", description="Equipment damage")
    _ensure_staff_advance_capacity(app, Decimal("300.00"))
    _add_item(app, emp, 300, source="deduction", description="Advance recovery R2", kind="staff_advance")
    hdr_o = _login(client, OWNER)
    r = client.post("/payroll/api/runs", headers=hdr_o, json={"month_key": "2024-04"})
    assert r.status_code == 201, r.get_json()
    run = r.get_json()["payroll_run"]
    snap = _one(app, "SELECT snapshot_json FROM payslips WHERE payroll_run_id = %s AND employee_id = %s", (run["id"], emp))["snapshot_json"]
    deductions = [(ln["description"], Decimal(ln["amount_bdt"])) for ln in snap["lines"] if ln["kind"] == "deduction"]
    assert sorted(deductions) == [("Advance recovery R2", Decimal("300.00")), ("Equipment damage", Decimal("500.00"))]
    lines = {r["code"]: r for r in _all(
        app,
        """
        SELECT a.code, SUM(jl.debit_bdt) AS debit_bdt, SUM(jl.credit_bdt) AS credit_bdt
        FROM journal_lines jl JOIN accounts a ON a.id = jl.account_id WHERE jl.journal_entry_id = %s GROUP BY a.code
        """,
        (run["journal_entry_id"],),
    )}
    assert lines["1300"]["credit_bdt"] >= Decimal("300.00")
    assert lines["5000"]["credit_bdt"] >= Decimal("500.00")  # fines/damage reduce payroll cost instead of an asset that nothing ever debits
    assert lines["1300"]["credit_bdt"] + lines["5000"]["credit_bdt"] >= Decimal("800.00")

    _exec(app, "UPDATE accounts SET code = '2100-X' WHERE code = '2100'")
    try:
        r_d = client.post(f"/payroll/api/runs/{run['id']}/disburse", headers=hdr_o, json={"account_code": "1010"})
        assert r_d.status_code == 409 and "2100" in r_d.get_json()["error"]
    finally:
        _exec(app, "UPDATE accounts SET code = '2100' WHERE code = '2100-X'")
    with app.app_context(), db_cursor(commit=True) as cur:
        execute_payroll_run_void(cur, run["id"], _user_id(app, R2_ACC_A[0]), "r2 cleanup")
    _archive_employee(app, emp)

    hdr_pm = _login(client, PM)
    vid = client.post("/vendors/api/vendors", headers=hdr_pm, json={"name": "R2 AP vendor", "currency": "BDT"}).get_json()["vendor"]["id"]
    po = client.post("/vendors/api/purchase-orders", headers=hdr_pm, json={"vendor_id": vid, "description": "R2 PO", "amount": 1000}).get_json()["purchase_order"]
    hdr_a = _login(client, R2_ACC_A)
    _exec(app, "UPDATE accounts SET code = '2010-X' WHERE code = '2010'")
    try:
        rb = client.post(f"/vendors/api/purchase-orders/{po['id']}/post-bill", headers=hdr_a, json={})
        assert rb.status_code == 409 and "2010" in rb.get_json()["error"]
    finally:
        _exec(app, "UPDATE accounts SET code = '2010' WHERE code = '2010-X'")
    assert _one(app, "SELECT status FROM purchase_orders WHERE id = %s", (po["id"],))["status"] == "draft"
    assert client.post(f"/vendors/api/purchase-orders/{po['id']}/post-bill", headers=hdr_a, json={}).status_code == 200
    assert _tb_diff(client) == "0.00"


def test_r_b_30_single_payout_without_tds_account_fails_closed(app, client):
    _set_flat_tax(app, 10)
    try:
        emp = _new_employee(app, "TDS30", bank=True)
        item = _add_item(app, emp, 1000, creator_id=_user_id(app, R2_ACC_A[0]))
        hdr_o = _login(client, OWNER)
        _exec(app, "UPDATE accounts SET code = '2200-X' WHERE code = '2200'")
        try:
            r = client.post(f"/payroll/api/items/{item}/pay", headers=hdr_o, json={})
            assert r.status_code == 409 and "2200" in r.get_json()["error"]
        finally:
            _exec(app, "UPDATE accounts SET code = '2200' WHERE code = '2200-X'")
        assert _one(app, "SELECT status FROM pay_items WHERE id = %s", (item,))["status"] == "approved"
        assert client.post(f"/payroll/api/items/{item}/pay", headers=hdr_o, json={}).status_code == 200
        _archive_employee(app, emp)
    finally:
        _set_flat_tax(app, 0)


# ================================================================ R-B-10 PO void uses the locked row
def test_r_b_10_po_void_ignores_stale_unlocked_reads(app, client, monkeypatch):
    from app.blueprints import enterprise

    hdr_pm = _login(client, PM)
    vid = client.post("/vendors/api/vendors", headers=hdr_pm, json={"name": "R2 stale vendor", "currency": "BDT"}).get_json()["vendor"]["id"]
    po = client.post("/vendors/api/purchase-orders", headers=hdr_pm, json={"vendor_id": vid, "description": "R2 stale", "amount": 2500}).get_json()["purchase_order"]
    stale = dict(_one(app, "SELECT * FROM purchase_orders WHERE id = %s", (po["id"],)))
    hdr_a = _login(client, R2_ACC_A)
    rb = client.post(f"/vendors/api/purchase-orders/{po['id']}/post-bill", headers=hdr_a, json={})
    assert rb.status_code == 200 and stale["journal_entry_id"] is None

    real = enterprise.query_one

    def stale_query_one(sql, params=None):
        if "FROM purchase_orders" in sql:
            return stale
        return real(sql, params)

    monkeypatch.setattr(enterprise, "query_one", stale_query_one)
    hdr_o = _login(client, OWNER)
    r = client.post(f"/vendors/api/purchase-orders/{po['id']}/void", headers=hdr_o, json={"reason": "r2 race"})
    assert r.status_code == 200
    row = _one(app, "SELECT status FROM purchase_orders WHERE id = %s", (po["id"],))
    assert row["status"] == "voided"
    assert _one(app, "SELECT COUNT(*) AS c FROM journal_entries WHERE reference_type = 'purchase_order_void' AND reference_id = %s", (po["id"],))["c"] == 1
    assert _one(app, "SELECT status FROM expenses WHERE id = %s", (rb.get_json()["expense_id"],))["status"] == "voided"
    assert "FOR UPDATE" in inspect.getsource(enterprise.api_void_po).split("with db_cursor")[1].split("cur.fetchone()")[0]
    assert _tb_diff(client) == "0.00"


# ================================================================ R-B-20 subscriptions can be created and edited
def test_r_b_20_subscription_create_and_dual_control_edit(app, client):
    hdr_a = _login(client, R2_ACC_A)
    body = {"vendor_name": "R2 SaaS", "domain": "r2-saas.example", "cost": 49.5, "currency": "USD", "billing_cycle": "monthly", "renewal_date": (today_dhaka() + timedelta(days=10)).isoformat(), "seats_total": 3}
    assert client.post("/accounting/api/subscriptions", headers=hdr_a, json={**body, "cost": -1}).status_code == 400
    assert client.post("/accounting/api/subscriptions", headers=hdr_a, json={**body, "renewal_date": "soon"}).status_code == 400
    r = client.post("/accounting/api/subscriptions", headers=hdr_a, json=body)
    assert r.status_code == 201
    sub_id = r.get_json()["subscription"]["id"]
    assert _one(app, "SELECT COUNT(*) AS c FROM audit_log WHERE action = 'subscription_created' AND entity_id = %s", (str(sub_id),))["c"] == 1

    r_seats = client.post(f"/accounting/api/subscriptions/{sub_id}/edit", headers=hdr_a, json={"seats_total": 5})
    assert r_seats.status_code == 200 and _one(app, "SELECT seats_total FROM subscriptions WHERE id = %s", (sub_id,))["seats_total"] == 5
    assert client.post(f"/accounting/api/subscriptions/{sub_id}/edit", headers=hdr_a, json={"cost": 5000}).status_code == 400  # reason needed
    r_cost = client.post(f"/accounting/api/subscriptions/{sub_id}/edit", headers=hdr_a, json={"cost": 5000, "reason": "price increase"})
    assert r_cost.status_code == 202
    assert _one(app, "SELECT cost FROM subscriptions WHERE id = %s", (sub_id,))["cost"] == Decimal("49.50")
    assert _decide(client, hdr_a, r_cost.get_json()["approval_id"]).status_code == 403
    hdr_o = _login(client, OWNER)
    assert _decide(client, hdr_o, r_cost.get_json()["approval_id"]).status_code == 200
    assert _one(app, "SELECT cost FROM subscriptions WHERE id = %s", (sub_id,))["cost"] == Decimal("5000.00")
    hdr_pm = _login(client, PM)
    assert client.post("/accounting/api/subscriptions", headers=hdr_pm, json=body).status_code == 403
    _login(client, R2_ACC_A)
    assert "sub-form" in client.get("/accounting/subscriptions").get_data(as_text=True)


# ================================================================ R-B-24 clients only see issued invoices
def test_r_b_24_client_cannot_view_drafts_or_internal_credit_note_reasons(app, client):
    cid = _one(app, "SELECT client_id FROM users WHERE email = %s", (CLIENT_USER[0],))["client_id"]
    inv_id = _insert_draft_invoice(app, "R2-CLIENT-DRAFT", currency="BDT", amount="800.00", client_id=cid)
    _login(client, CLIENT_USER)
    assert client.get(f"/print/invoice/{inv_id}").status_code == 403
    assert client.get(f"/pdf/invoice/{inv_id}.pdf").status_code == 403
    hdr_a = _login(client, R2_ACC_A)
    assert client.post(f"/accounting/api/invoices/{inv_id}/issue", headers=hdr_a, json={}).status_code == 200
    assert client.post(
        "/accounting/api/credit-notes", headers=hdr_a,
        json={"invoice_id": inv_id, "amount_fx": 100, "reason": "internal-secret-reason-r2", "refund_channel": "ar_credit"},
    ).status_code == 201
    staff_html = client.get(f"/print/invoice/{inv_id}").get_data(as_text=True)
    assert "internal-secret-reason-r2" in staff_html
    _login(client, CLIENT_USER)
    r = client.get(f"/print/invoice/{inv_id}")
    assert r.status_code == 200 and "internal-secret-reason-r2" not in r.get_data(as_text=True)
    assert client.get(f"/pdf/invoice/{inv_id}.pdf").status_code == 200


# ================================================================ R-B-25 audit rows share the business transaction
def test_r_b_25_audit_failure_rolls_back_client_and_vendor_creation(app, client, monkeypatch):
    from app.blueprints import clients as clients_mod
    from app.blueprints import enterprise as enterprise_mod

    def _boom(*a, **kw):
        raise RuntimeError("audit store unavailable")

    previous = app.config.get("PROPAGATE_EXCEPTIONS")
    app.config["PROPAGATE_EXCEPTIONS"] = False
    try:
        hdr_o = _login(client, OWNER)
        monkeypatch.setattr(clients_mod, "log_audit", _boom)
        assert client.post("/clients/api/clients", headers=hdr_o, json={"company_name": "R2 Audit Atomic Client"}).status_code == 500
        monkeypatch.setattr(enterprise_mod, "log_audit", _boom)
        assert client.post("/vendors/api/vendors", headers=hdr_o, json={"name": "R2 Audit Atomic Vendor"}).status_code == 500
    finally:
        app.config["PROPAGATE_EXCEPTIONS"] = previous
    assert _one(app, "SELECT COUNT(*) AS c FROM clients WHERE company_name = 'R2 Audit Atomic Client'")["c"] == 0
    assert _one(app, "SELECT COUNT(*) AS c FROM vendors WHERE name = 'R2 Audit Atomic Vendor'")["c"] == 0


# ================================================================ R-B-26 lock timeouts surface as 503 + Retry-After
def test_r_b_26_lock_timeout_is_a_retryable_503(app, client, monkeypatch):
    from app.blueprints import accounting as accounting_mod

    def _locked():
        raise psycopg.errors.LockNotAvailable("canceling statement due to lock timeout")

    monkeypatch.setattr(accounting_mod, "compute_trial_balance", _locked)
    _login(client, OWNER)
    r = client.get("/accounting/api/trial-balance")
    assert r.status_code == 503 and r.headers["Retry-After"] == "2" and "busy" in r.get_json()["error"]


# ================================================================ R-B-27 single gapless invoice sequence
def test_r_b_27_retainer_drafts_use_the_invoice_counter(app, client):
    import worker

    hdr = _login(client, R2_ACC_A)
    first = _make_invoice(client, hdr, app, amount=10, currency="BDT")
    with app.app_context():
        created = worker.run_monthly_retainer_drafts(date(2027, 2, 1))
        again = worker.run_monthly_retainer_drafts(date(2027, 2, 1))
    assert created >= 1 and again == 0
    last = _make_invoice(client, hdr, app, amount=10, currency="BDT")
    seq = lambda number: int(number.rsplit("-", 1)[1])  # noqa: E731
    assert seq(last["invoice_number"]) - seq(first["invoice_number"]) == created + 1
    drafts = _all(app, "SELECT invoice_number FROM invoices WHERE status = 'draft' AND issue_date = '2027-02-01' AND milestone_type = 'retainer'")
    assert len(drafts) == created and all(re.fullmatch(r"INV-202702-\d{5}", d["invoice_number"]) for d in drafts)


# ================================================================ R-B-31 idempotency keys are per user
def test_r_b_31_idempotency_replays_never_cross_users(app, client):
    body = {"client_id": _first_client_id(app), "currency": "BDT", "total_amount": 77, "description": "R2 idem"}
    key = {"Idempotency-Key": "r2-shared-key-31"}
    hdr_a = {**_login(client, R2_ACC_A), **key}
    r1 = client.post("/accounting/api/invoices", headers=hdr_a, json=body)
    assert r1.status_code == 201
    assert client.post("/accounting/api/invoices", headers=hdr_a, json=body).get_json()["invoice"]["id"] == r1.get_json()["invoice"]["id"]
    hdr_b = {**_login(client, R2_ACC_B), **key}
    r2 = client.post("/accounting/api/invoices", headers=hdr_b, json=body)
    assert r2.status_code == 201 and r2.get_json()["invoice"]["id"] != r1.get_json()["invoice"]["id"]
    scopes = [r["scope"] for r in _all(app, "SELECT scope FROM api_idempotency_keys WHERE idempotency_key = 'r2-shared-key-31'")]
    assert len(scopes) == 2 and all(re.fullmatch(r"invoice_create:u\d+", s) for s in scopes)


# ================================================================ R-B-33 commissions follow credit notes
def test_r_b_33_commissions_scale_and_cancel_with_credit_notes(app, client):
    hdr = _login(client, R2_ACC_A)
    inv = _make_invoice(client, hdr, app, amount=100)
    bd = _user_id(app, "bd@storyzenic.com")
    with app.app_context(), db_cursor(commit=True) as cur:
        cur.execute("INSERT INTO commissions (invoice_id, bd_user_id, base_amount, commission_amount, status) VALUES (%s, %s, 100, 10, 'pending') RETURNING id", (inv["id"], bd))
        cid = cur.fetchone()["id"]
    assert client.post("/accounting/api/credit-notes", headers=hdr, json={"invoice_id": inv["id"], "amount_fx": 40, "reason": "scope", "refund_channel": "ar_credit"}).status_code == 201
    row = _one(app, "SELECT base_amount, commission_amount, status FROM commissions WHERE id = %s", (cid,))
    assert row["base_amount"] == Decimal("60.00") and row["commission_amount"] == Decimal("6.00") and row["status"] == "pending"
    assert client.post("/accounting/api/credit-notes", headers=hdr, json={"invoice_id": inv["id"], "amount_fx": 60, "reason": "rest", "refund_channel": "ar_credit"}).status_code == 201
    assert _one(app, "SELECT status FROM commissions WHERE id = %s", (cid,))["status"] == "cancelled"
    assert _one(app, "SELECT COUNT(*) AS c FROM audit_log WHERE action = 'commission_adjusted_for_credit' AND entity_id = %s", (str(cid),))["c"] == 2


# ================================================================ R-B-36 approval lifecycle and void audit
def test_r_b_36_cancel_expire_paginate_and_void_audit(app, client):
    from app.approvals import expire_stale_approvals

    d1 = _insert_draft_invoice(app, "R2-CANCEL-1")
    hdr_a = _login(client, R2_ACC_A)
    first = client.post(f"/accounting/api/invoices/{d1}/void-request", headers=hdr_a, json={"reason": "r2 cancel"}).get_json()["approval_id"]
    hdr_b = _login(client, R2_ACC_B)
    assert client.post(f"/admin/api/approvals/{first}/cancel", headers=hdr_b, json={}).status_code == 403
    hdr_a = _login(client, R2_ACC_A)
    r = client.post(f"/admin/api/approvals/{first}/cancel", headers=hdr_a, json={"note": "changed my mind"})
    assert r.status_code == 200 and r.get_json()["approval"]["status"] == "cancelled"
    assert client.post(f"/admin/api/approvals/{first}/cancel", headers=hdr_a, json={}).status_code == 400

    again = client.post(f"/accounting/api/invoices/{d1}/void-request", headers=hdr_a, json={"reason": "r2 cancel again"}).get_json()["approval_id"]
    assert again != first
    _exec(app, "UPDATE approvals SET expires_at = NOW() - INTERVAL '1 day' WHERE id = %s", (again,))
    hdr_o = _login(client, OWNER)
    listed = client.get("/admin/api/approvals?limit=500").get_json()["approvals"]
    assert again not in [a["id"] for a in listed]
    assert len(client.get("/admin/api/approvals?limit=1").get_json()["approvals"]) <= 1
    assert client.get("/admin/api/approvals?limit=abc").status_code == 400
    assert _decide(client, hdr_o, again).status_code == 400  # expired
    hdr_a = _login(client, R2_ACC_A)
    third = client.post(f"/accounting/api/invoices/{d1}/void-request", headers=hdr_a, json={"reason": "r2 renewed request"})
    assert third.status_code == 201
    assert _one(app, "SELECT status FROM approvals WHERE id = %s", (again,))["status"] == "expired"
    _exec(app, "UPDATE approvals SET expires_at = NOW() - INTERVAL '1 day' WHERE id = %s", (third.get_json()["approval_id"],))
    with app.app_context(), db_cursor(commit=True) as cur:
        assert expire_stale_approvals(cur) >= 1
    assert _one(app, "SELECT status FROM approvals WHERE id = %s", (third.get_json()["approval_id"],))["status"] == "expired"

    # invoice void writes a dedicated audit record carrying the reversal journal entry
    inv = _make_invoice(client, hdr_a, app, amount=50, currency="BDT")
    vr = client.post(f"/accounting/api/invoices/{inv['id']}/void-request", headers=hdr_a, json={"reason": "r2 audit"}).get_json()["approval_id"]
    hdr_o = _login(client, OWNER)
    assert _decide(client, hdr_o, vr).status_code == 200
    audit = _one(app, "SELECT new_data, actor_id FROM audit_log WHERE action = 'invoice_voided' AND entity_id = %s", (str(inv["id"]),))
    rev = _one(app, "SELECT id FROM journal_entries WHERE reference_type = 'invoice_void' AND reference_id = %s", (inv["id"],))
    assert audit["new_data"]["reversal_journal_entry_id"] == rev["id"] and audit["actor_id"] == _user_id(app, OWNER[0])


# ================================================================ R-B-21 BI cost metrics
def test_r_b_21_bi_pay_cost_counts_only_project_and_bonus_items(app):
    from app.analytics_service import compute_bi_analytics

    with app.app_context():
        cid = query_one("SELECT id FROM clients ORDER BY id LIMIT 1")["id"]
        with db_cursor(commit=True) as cur:
            cur.execute("INSERT INTO projects (client_id, title, budget_amount, currency) VALUES (%s, 'R2 BI project', 100, 'USD') RETURNING id", (cid,))
            pid = cur.fetchone()["id"]
        before = {r["client_id"]: r["cost"] for r in compute_bi_analytics("all", "BDT")["client_profitability"]}[cid]
        emp = _new_employee(app, "BI21")
        for source, amount in (("bonus", 1000), ("project", 400), ("deduction", 700), ("salary", 500)):
            with db_cursor(commit=True) as cur:
                cur.execute(
                    """
                    INSERT INTO pay_items (employee_id, project_id, source_type, description, amount, amount_bdt, status, approved_at)
                    VALUES (%s, %s, %s, 'R2 BI', %s, %s, 'approved', NOW())
                    """,
                    (emp, pid, source, amount, amount),
                )
        after = {r["client_id"]: r["cost"] for r in compute_bi_analytics("all", "BDT")["client_profitability"]}[cid]
    assert round(after - before, 2) == 1400.0
    _archive_employee(app, emp)


# ================================================================ R-B-22 / R-B-23 business date and decimal display math
def test_r_b_22_business_dates_are_dhaka_not_utc(app):
    from app import analytics_service
    from app.blueprints import accounting as accounting_mod

    assert "CURRENT_DATE" not in inspect.getsource(analytics_service)
    assert "CURRENT_DATE" not in inspect.getsource(accounting_mod.subscriptions_view)
    assert "CURRENT_DATE" not in inspect.getsource(__import__("worker").run_subscription_alerts)
    assert "CURRENT_DATE" not in inspect.getsource(__import__("worker").run_overdue_invoice_automations)
    assert "CURRENT_DATE" not in inspect.getsource(__import__("app.blueprints.core", fromlist=["x"]))
    with app.app_context():
        assert query_one("SELECT (NOW() AT TIME ZONE 'Asia/Dhaka')::date AS d")["d"] == today_dhaka()
        defaults = {
            (r["table_name"], r["column_name"]): r["column_default"]
            for r in query_all(
                "SELECT table_name, column_name, column_default FROM information_schema.columns "
                "WHERE table_schema = 'public' AND table_name IN ('invoices', 'payments', 'expenses', 'fx_rates') "
                "AND column_name IN ('issue_date', 'payment_date', 'expense_date', 'effective_date')"
            )
        }
        assert len(defaults) == 4 and all("Asia/Dhaka" in d for d in defaults.values())
        assert analytics_service.compute_bi_analytics("30d", "USD")["currency"] in ("USD", "BDT")


def test_r_b_23_bi_currency_conversion_uses_decimals():
    from app.analytics_service import _conv

    assert _conv(120, "USD", Decimal("0.5")) == 240.0  # a rate below 1 is no longer clamped to 1.0
    assert _conv(100, "USD", Decimal("3")) == 33.33
    assert _conv(Decimal("1.005"), "BDT", Decimal("1")) == 1.01  # half-up on the decimal value, not binary float
    assert _conv(50, "USD", 0) == 50.0 and _conv(None, "BDT", 1) == 0.0
    import worker

    assert "float(inv" not in inspect.getsource(worker.run_overdue_invoice_automations)


# ================================================================ R-B-35 bounded lists and an index-only ledger path
def test_r_b_35_bounded_pages_and_ledger_index(app, client):
    _login(client, OWNER)
    for path in ("/clients", "/accounting", "/accounting/api/trial-balance"):
        assert client.get(path).status_code == 200
    from app.blueprints import clients as clients_mod

    assert "LIMIT" in inspect.getsource(clients_mod.clients_home)
    idx = _one(app, "SELECT indexdef FROM pg_indexes WHERE indexname = 'idx_journal_lines_account_amounts'")
    assert idx and "INCLUDE" in idx["indexdef"]


# ================================================================ R-B-37 optional ledger posting of asset costs
def test_r_b_37_asset_costs_can_be_posted_to_the_ledger(app, client):
    hdr_a = _login(client, R2_ACC_A)
    r = client.post("/assets/api/hardware", headers=hdr_a, json={"asset_tag": "R2-HW-1", "brand_model": "R2 GPU", "purchase_cost_bdt": 20000, "post_to_ledger": True, "payment_account_code": "1020"})
    assert r.status_code == 201, r.get_json()
    hw = r.get_json()["hardware"]
    lines = {x["code"]: x for x in _all(app, "SELECT a.code, jl.debit_bdt, jl.credit_bdt FROM journal_lines jl JOIN accounts a ON a.id = jl.account_id WHERE jl.journal_entry_id = %s", (hw["journal_entry_id"],))}
    assert lines["1500"]["debit_bdt"] == Decimal("20000.00") and lines["1020"]["credit_bdt"] == Decimal("20000.00")

    memo = client.post("/assets/api/hardware", headers=hdr_a, json={"asset_tag": "R2-HW-3", "brand_model": "R2 memo", "purchase_cost_bdt": 5000})
    assert memo.status_code == 201 and memo.get_json()["hardware"]["journal_entry_id"] is None

    big = client.post("/assets/api/hardware", headers=hdr_a, json={"asset_tag": "R2-HW-2", "brand_model": "R2 big", "purchase_cost_bdt": 600000, "post_to_ledger": True})
    assert big.status_code == 409 and "purchase order" in big.get_json()["error"]
    assert _one(app, "SELECT COUNT(*) AS c FROM hardware_assets WHERE asset_tag = 'R2-HW-2'")["c"] == 0

    hdr_pm = _login(client, PM)
    denied = client.post("/assets/api/hardware", headers=hdr_pm, json={"asset_tag": "R2-HW-4", "brand_model": "R2 pm", "purchase_cost_bdt": 100, "post_to_ledger": True})
    assert denied.status_code == 403 and _one(app, "SELECT COUNT(*) AS c FROM hardware_assets WHERE asset_tag = 'R2-HW-4'")["c"] == 0

    hdr_a = _login(client, R2_ACC_A)
    m = client.post(f"/assets/api/hardware/{hw['id']}/maintenance", headers=hdr_a, json={"issue_description": "fan", "cost_bdt": 1500, "post_to_ledger": True})
    assert m.status_code == 201
    mlines = {x["code"]: x for x in _all(app, "SELECT a.code, jl.debit_bdt, jl.credit_bdt FROM journal_lines jl JOIN accounts a ON a.id = jl.account_id WHERE jl.journal_entry_id = %s", (m.get_json()["maintenance"]["journal_entry_id"],))}
    assert mlines["5400"]["debit_bdt"] == Decimal("1500.00") and mlines["1010"]["credit_bdt"] == Decimal("1500.00")
    assert _tb_diff(client) == "0.00"


# ================================================================ R-B-32 (clients) payment terms validation
def test_r_b_32_client_payment_terms_and_currency_validation(app, client):
    hdr_o = _login(client, OWNER)
    for terms in ("abc", -5, 400):
        r = client.post("/clients/api/clients", headers=hdr_o, json={"company_name": "R2 Terms", "payment_terms_days": terms})
        assert r.status_code == 400, terms
    assert client.post("/clients/api/clients", headers=hdr_o, json={"company_name": "R2 Terms", "billing_currency": "XXX"}).status_code == 400
    ok = client.post("/clients/api/clients", headers=hdr_o, json={"company_name": "R2 Terms OK", "payment_terms_days": 30})
    assert ok.status_code == 201


# ================================================================ R-B-19 bootstrap FX rates never outlive operator rates
def test_r_b_19_bootstrap_rates_removed_and_documents_flagged(app):
    today = today_dhaka()
    migration = open("migrations/031_b2_accounting_round2.sql", encoding="utf-8").read()
    section = migration.split("-- 7.")[1].split("-- 8.")[0]
    section = section[section.index("CREATE TABLE IF NOT EXISTS fx_rate_review_flags"):]
    with _fx_sandbox(app, "GBP"):
        _insert_fx(app, "GBP", 140, today - timedelta(days=12), source="manual")
        _insert_fx(app, "GBP", 152, today - timedelta(days=10), source="bootstrap")
        inv_id = _insert_draft_invoice(app, "R2-BOOT-FLAG", currency="GBP", amount="10.00", fx="152.0000", issue=today - timedelta(days=5))
        _exec(app, section)
        rows = _all(app, "SELECT source FROM fx_rates WHERE currency = 'GBP' ORDER BY effective_date")
        assert [r["source"] for r in rows] == ["manual"]
        with app.app_context():
            assert resolve_fx_rate("GBP", as_of=today - timedelta(days=5)) == Decimal("140.0000")
        flag = _one(app, "SELECT rate_to_bdt, note FROM fx_rate_review_flags WHERE document_type = 'invoice' AND document_id = %s", (inv_id,))
        assert flag["rate_to_bdt"] == Decimal("152.0000") and "bootstrap" in flag["note"]


# ================================================================ R-B-28 privileged functions, role script, migration idempotency
def test_r_b_28_functions_and_role_script_protect_counters_and_fx_history(app):
    script = open("scripts/setup_dml_role.sql", encoding="utf-8").read()
    for table in ("fx_rates", "document_counters", "accounts", "commission_rules", "tds_remittances"):
        assert f"'{table}'" in script
    assert "REVOKE UPDATE ON" in script and "sz_fx_correct_rate" in script

    with app.app_context(), db_cursor(commit=True) as cur:
        cur.execute("SELECT COALESCE((SELECT last_value FROM document_counters WHERE counter_key = 'support_ticket'), 0) AS n")
        base = int(cur.fetchone()["n"])
        cur.execute("SELECT sz_next_document_number('support_ticket') AS n")
        assert cur.fetchone()["n"] == base + 1
        cur.execute("SELECT sz_next_document_number('support_ticket') AS n")
        assert cur.fetchone()["n"] == base + 2
    with app.app_context(), pytest.raises(psycopg.errors.RaiseException, match="unexpected document counter key"), db_cursor(commit=True) as cur:
        cur.execute("SELECT sz_next_document_number('r2_test_counter')")
    today = today_dhaka()
    with _fx_sandbox(app, "GBP"):
        _insert_fx(app, "GBP", 100, today - timedelta(days=3))
        with app.app_context():
            with pytest.raises(psycopg.errors.RaiseException), db_cursor(commit=True) as cur:
                cur.execute("UPDATE fx_rates SET rate_to_bdt = 1 WHERE currency = 'GBP'")
            with db_cursor(commit=True) as cur:
                cur.execute("SELECT * FROM sz_fx_correct_rate('GBP', %s, 101, NULL)", (today - timedelta(days=3),))
                row = cur.fetchone()
                assert row["rate_to_bdt"] == Decimal("101.0000") and row["previous_rate_to_bdt"] == Decimal("100.0000") and row["source"] == "manual-corrected"
                cur.execute("SELECT * FROM sz_fx_correct_rate('GBP', %s, 5, NULL)", (today - timedelta(days=99),))
                assert cur.fetchone()["id"] is None


@pytest.fixture(scope="module")
def _b2_scratch_db(test_db_url):
    from urllib.parse import urlparse, urlunparse

    from migrate import run_migrations
    from tests.conftest import assert_safe_test_database

    parsed = urlparse(test_db_url)
    name = f"{parsed.path.lstrip('/')}_b2_scratch"
    dsn = urlunparse(parsed._replace(path=f"/{name}"))
    admin = urlunparse(parsed._replace(path="/postgres"))
    assert_safe_test_database(dsn)
    with psycopg.connect(admin, autocommit=True) as conn:
        conn.execute("SELECT pg_terminate_backend(pid) FROM pg_stat_activity WHERE datname = %s AND pid <> pg_backend_pid()", (name,))
        conn.execute(f'DROP DATABASE IF EXISTS "{name}"')
        conn.execute(f'CREATE DATABASE "{name}"')
    run_migrations(dsn)
    yield dsn, admin
    with psycopg.connect(admin, autocommit=True) as conn:
        conn.execute("SELECT pg_terminate_backend(pid) FROM pg_stat_activity WHERE datname = %s AND pid <> pg_backend_pid()", (name,))
        conn.execute(f'DROP DATABASE IF EXISTS "{name}"')


def test_r_b_28_031_is_idempotent_and_runtime_role_cannot_touch_counters_or_fx(_b2_scratch_db):
    import os
    import shutil
    import subprocess
    from pathlib import Path
    from urllib.parse import urlparse, urlunparse

    dsn, admin = _b2_scratch_db
    sql = Path("migrations/031_b2_accounting_round2.sql").read_text(encoding="utf-8")
    with psycopg.connect(dsn, autocommit=True) as conn:
        conn.execute(sql)  # applying it a second time must not fail
        conn.execute("INSERT INTO fx_rates (currency, rate_to_bdt, effective_date, source) VALUES ('USD', 100, '2024-01-01', 'manual')")
    if shutil.which("psql") is None:
        pytest.skip("psql client not installed")
    role, password = "sz_app_b2_test_role", "B2RolePassw0rd-ok"
    env = {**os.environ, "APP_DB_PASSWORD": password, "APP_DB_USER": role}
    cmd = ["psql", dsn, "-v", "ON_ERROR_STOP=1", "-q", "-f", "scripts/setup_dml_role.sql"]
    try:
        for _ in range(2):
            subprocess.run(cmd, env=env, check=True, capture_output=True, text=True)
        parsed = urlparse(dsn)
        app_dsn = urlunparse(parsed._replace(netloc=f"{role}:{password}@{parsed.hostname}:{parsed.port or 5432}"))
        with psycopg.connect(app_dsn, autocommit=True) as conn:
            assert conn.execute("SELECT sz_next_document_number('b2-role-check')").fetchone()[0] == 1
            assert conn.execute("SELECT sz_next_document_number('b2-role-check')").fetchone()[0] == 2
            row = conn.execute("SELECT rate_to_bdt, source FROM sz_fx_correct_rate('USD', '2024-01-01', 101, NULL)").fetchone()
            assert row == (Decimal("101.0000"), "manual-corrected")
            for stmt in (
                "UPDATE document_counters SET last_value = 0",
                "DELETE FROM document_counters",
                "DELETE FROM fx_rates",
                "UPDATE fx_rates SET rate_to_bdt = 1",
                "DELETE FROM accounts",
                "DELETE FROM commission_rules",
            ):
                with pytest.raises(psycopg.errors.InsufficientPrivilege):
                    conn.execute(stmt)
            conn.execute("SELECT set_config('sz.fx_correction', '1', false)")
            with pytest.raises(psycopg.errors.InsufficientPrivilege):
                conn.execute("UPDATE fx_rates SET rate_to_bdt = 1")
    finally:
        with psycopg.connect(dsn, autocommit=True) as conn:
            conn.execute(f'REVOKE ALL ON ALL TABLES IN SCHEMA public FROM "{role}"')
            conn.execute(f'REVOKE ALL ON ALL SEQUENCES IN SCHEMA public FROM "{role}"')
            conn.execute(f'ALTER DEFAULT PRIVILEGES IN SCHEMA public REVOKE ALL ON TABLES FROM "{role}"')
            conn.execute(f'ALTER DEFAULT PRIVILEGES IN SCHEMA public REVOKE ALL ON SEQUENCES FROM "{role}"')
            conn.execute(f'REVOKE ALL ON SCHEMA public FROM "{role}"')
            conn.execute(f'REVOKE ALL ON DATABASE "{urlparse(dsn).path.lstrip("/")}" FROM "{role}"')
            conn.execute(f'REVOKE ALL ON ALL FUNCTIONS IN SCHEMA public FROM "{role}"')
        with psycopg.connect(admin, autocommit=True) as conn:
            conn.execute(f'DROP ROLE IF EXISTS "{role}"')
