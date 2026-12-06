"""Regression tests for every Critical, High, and Medium PoC from the independent audit (SZ-001..SZ-061)."""
from __future__ import annotations

from datetime import datetime, timezone
from unittest.mock import patch

import psycopg
import pytest

from app import create_app
from app.db import db_cursor, query_one
from app.mfa import totp_code
from app.utils import fmt_dhaka
from tests.conftest import get_csrf_from_html, login_as


def test_sz002_fail_closed_secret_key_regardless_of_flask_env(monkeypatch, test_db_url):
    monkeypatch.delenv("SECRET_KEY", raising=False)
    monkeypatch.delenv("FLASK_ENV", raising=False)
    monkeypatch.delenv("ENV", raising=False)
    monkeypatch.delenv("ALLOW_INSECURE_DEV", raising=False)
    monkeypatch.setenv("DATABASE_URL", test_db_url)
    with pytest.raises(RuntimeError, match="SECRET_KEY"):
        create_app()


def test_sz001_seed_refuses_production_and_requires_opt_in(monkeypatch, test_db_url):
    from seed import run_seed

    monkeypatch.setenv("FLASK_ENV", "production")
    monkeypatch.setenv("SEED_DEMO", "1")
    with pytest.raises(RuntimeError, match="production"):
        run_seed(test_db_url)

    monkeypatch.setenv("FLASK_ENV", "development")
    monkeypatch.delenv("SEED_DEMO", raising=False)
    with pytest.raises(RuntimeError, match="SEED_DEMO=1"):
        run_seed(test_db_url)

    from scripts.create_admin import create_owner_account

    uid = create_owner_account("real-admin@example.com", "Real Agency Owner", "VeryStrongAdminPass!2026", test_db_url)
    assert uid > 0
    with psycopg.connect(test_db_url) as conn:
        with conn.cursor() as cur:
            cur.execute("DELETE FROM employees WHERE user_id = %s", (uid,))
            cur.execute("DELETE FROM users WHERE id = %s", (uid,))
        conn.commit()


def test_sz055_and_sz056_mfa_setup_protection_throttle_and_replay(app, client):
    csrf_pm = login_as(client, "pm@storyzenic.com", "PM!2026")

    # 1. Initiate setup & enable MFA
    r_setup = client.post("/api/auth/mfa/setup", headers={"X-CSRF-Token": csrf_pm}, json={"current_password": "PM!2026"})
    assert r_setup.status_code == 200
    secret = r_setup.get_json()["secret"]
    now_ts = int(datetime.now(timezone.utc).timestamp())
    code_enable = totp_code(secret, for_time=now_ts - 30)
    r_en = client.post("/api/auth/mfa/enable", headers={"X-CSRF-Token": csrf_pm}, json={"code": code_enable})
    assert r_en.status_code == 200

    # 2. SZ-055: Re-running /api/auth/mfa/setup with only the session MUST fail (401) and keep totp_enabled=TRUE
    r_bypass = client.post("/api/auth/mfa/setup", headers={"X-CSRF-Token": csrf_pm}, json={})
    assert r_bypass.status_code == 401
    with app.app_context():
        u = query_one("SELECT totp_enabled FROM users WHERE email = 'pm@storyzenic.com'")
        assert u["totp_enabled"] is True

    # 3. SZ-056: Replay of the exact same code in a second login session MUST be rejected
    client.get("/logout")
    pg = client.get("/login")
    c_tok = get_csrf_from_html(pg.get_data(as_text=True))
    r_l1 = client.post("/login", data={"email": "pm@storyzenic.com", "password": "PM!2026", "csrf_token": c_tok})
    assert r_l1.status_code == 302 and "/mfa-verify" in r_l1.headers["Location"]
    pg_mfa = client.get("/mfa-verify")
    mfa_csrf = get_csrf_from_html(pg_mfa.get_data(as_text=True))
    code_login = totp_code(secret, for_time=now_ts)
    r_v1 = client.post("/mfa-verify", data={"code": code_login, "csrf_token": mfa_csrf})
    assert r_v1.status_code == 302

    # Second login trying to replay the exact same code_login -> 401
    client.get("/logout")
    pg2 = client.get("/login")
    c_tok2 = get_csrf_from_html(pg2.get_data(as_text=True))
    client.post("/login", data={"email": "pm@storyzenic.com", "password": "PM!2026", "csrf_token": c_tok2})
    pg_mfa2 = client.get("/mfa-verify")
    mfa_csrf2 = get_csrf_from_html(pg_mfa2.get_data(as_text=True))
    r_replay = client.post("/mfa-verify", data={"code": code_login, "csrf_token": mfa_csrf2})
    assert r_replay.status_code == 401

    # 4. SZ-056: 5 wrong attempts trigger 429 throttle
    statuses = []
    for _ in range(6):
        r_bad = client.post("/mfa-verify", data={"code": "000000", "csrf_token": mfa_csrf2})
        statuses.append(r_bad.status_code)
    assert 429 in statuses

    # Cleanup: disable MFA for pm so other tests aren't affected
    with app.app_context():
        with db_cursor(commit=True) as cur:
            cur.execute("UPDATE users SET totp_enabled = FALSE, totp_secret_encrypted = '', totp_pending_secret_encrypted = '', totp_last_used_step = 0 WHERE email = 'pm@storyzenic.com'")
            cur.execute("DELETE FROM login_attempts WHERE ip LIKE 'mfa|%'")


def test_sz059_login_throttle_does_not_count_successful_logins(app, client):
    prev = app.config.get("DISABLE_IP_RATE_LIMIT")
    app.config["DISABLE_IP_RATE_LIMIT"] = False
    try:
        with app.app_context():
            with db_cursor(commit=True) as cur:
                cur.execute("DELETE FROM login_attempts")
        statuses = []
        for _ in range(7):
            client.get("/logout")
            pg = client.get("/login")
            csrf = get_csrf_from_html(pg.get_data(as_text=True))
            r = client.post("/login", data={"email": "owner@storyzenic.com", "password": "StoryZenic!2026", "csrf_token": csrf})
            statuses.append(r.status_code)
        assert statuses == [302] * 7
    finally:
        app.config["DISABLE_IP_RATE_LIMIT"] = prev


def test_sz004_draft_invoice_cannot_be_settled_until_issued(app, client):
    csrf_acc = login_as(client, "accounts@storyzenic.com", "Accounts!2026")
    with app.app_context():
        c = query_one("SELECT id FROM clients ORDER BY id ASC LIMIT 1")
        with db_cursor(commit=True) as cur:
            cur.execute(
                """
                INSERT INTO invoices (invoice_number, client_id, milestone_type, currency, total_amount, fx_rate_to_bdt, total_bdt_invoice_date, issue_date, due_date, status)
                VALUES ('RET-TEST-DRAFT-001', %s, 'retainer', 'BDT', 10000.00, 1.0000, 10000.00, CURRENT_DATE, CURRENT_DATE + 7, 'draft')
                RETURNING id
                """,
                (c["id"],),
            )
            inv_id = cur.fetchone()["id"]

    # Settling draft MUST fail with 409
    r_pay_draft = client.post(
        f"/accounting/api/invoices/{inv_id}/pay",
        headers={"X-CSRF-Token": csrf_acc},
        json={"channel": "Bank", "actual_bdt_received": 10000},
    )
    assert r_pay_draft.status_code == 409

    # Issuing draft posts AR/Revenue JE and transitions draft -> sent
    r_issue = client.post(f"/accounting/api/invoices/{inv_id}/issue", headers={"X-CSRF-Token": csrf_acc}, json={})
    assert r_issue.status_code == 200
    assert r_issue.get_json()["invoice"]["status"] == "sent"
    assert r_issue.get_json()["journal_entry_id"] is not None

    # Now settling succeeds and TB remains balanced
    r_pay_ok = client.post(
        f"/accounting/api/invoices/{inv_id}/pay",
        headers={"X-CSRF-Token": csrf_acc},
        json={"channel": "Bank", "actual_bdt_received": 10000},
    )
    assert r_pay_ok.status_code == 201
    tb = client.get("/accounting/api/trial-balance").get_json()
    assert tb["difference"] == "0.00"


def test_sz003_cash_refund_credit_note_blocked_on_unpaid_invoice(app, client):
    csrf_acc = login_as(client, "accounts@storyzenic.com", "Accounts!2026")
    r_inv = client.post(
        "/accounting/api/invoices",
        headers={"X-CSRF-Token": csrf_acc},
        json={"client_id": 1, "currency": "USD", "total_amount": 500, "milestone_type": "one_off"},
    )
    assert r_inv.status_code == 201
    inv_id = r_inv.get_json()["invoice"]["id"]

    # Cash refund on unpaid invoice MUST be rejected (400)
    r_cn = client.post(
        "/accounting/api/credit-notes",
        headers={"X-CSRF-Token": csrf_acc},
        json={"invoice_id": inv_id, "amount_fx": 500, "reason": "Cash refund on unpaid", "refund_channel": "Bank"},
    )
    assert r_cn.status_code == 400


def test_sz012_rejected_pay_item_voided_and_deduction_cannot_be_paid(app, client):
    csrf_acc = login_as(client, "accounts@storyzenic.com", "Accounts!2026")
    with app.app_context():
        emp = query_one(
            "SELECT id FROM employees WHERE user_id IS DISTINCT FROM (SELECT id FROM users WHERE email = 'owner@storyzenic.com') ORDER BY id ASC LIMIT 1"
        )

    # 1. Bonus item rejected via approvals -> direct /approve MUST fail (409)
    r_item = client.post(
        "/payroll/api/items",
        headers={"X-CSRF-Token": csrf_acc},
        json={"employee_id": emp["id"], "source_type": "bonus", "description": "Rejected bonus", "amount": 1000, "currency": "BDT"},
    )
    assert r_item.status_code == 201
    item_id = r_item.get_json()["pay_item"]["id"]
    appr_id = r_item.get_json()["approval_id"]

    csrf_own = login_as(client, "owner@storyzenic.com", "StoryZenic!2026")
    r_rej = client.post(
        f"/admin/api/approvals/{appr_id}/decide",
        headers={"X-CSRF-Token": csrf_own},
        json={"decision": "rejected", "decision_note": "Not authorized"},
    )
    assert r_rej.status_code == 200
    r_direct = client.post(f"/payroll/api/items/{item_id}/approve", headers={"X-CSRF-Token": csrf_own}, json={})
    assert r_direct.status_code == 409

    # 2. Deduction item approved -> direct cash /pay MUST be blocked (400)
    csrf_acc = login_as(client, "accounts@storyzenic.com", "Accounts!2026")
    r_ded = client.post(
        "/payroll/api/items",
        headers={"X-CSRF-Token": csrf_acc},
        json={"employee_id": emp["id"], "source_type": "deduction", "description": "Equipment damage", "amount": 500, "currency": "BDT"},
    )
    assert r_ded.status_code == 201
    ded_id = r_ded.get_json()["pay_item"]["id"]
    csrf_own = login_as(client, "owner@storyzenic.com", "StoryZenic!2026")
    assert client.post(f"/payroll/api/items/{ded_id}/approve", headers={"X-CSRF-Token": csrf_own}, json={}).status_code == 200
    r_pay_ded = client.post(f"/payroll/api/items/{ded_id}/pay", headers={"X-CSRF-Token": csrf_own}, json={})
    assert r_pay_ded.status_code == 400


def test_sz007_audit_log_truncate_is_blocked(app):
    with app.app_context():
        with pytest.raises(psycopg.errors.RaiseException, match="immutable"):
            with db_cursor(commit=True) as cur:
                cur.execute("TRUNCATE audit_log")


def test_sz010_editor_cannot_edit_module_settings_and_bad_tax_slabs_rejected(app, client):
    csrf_ed = login_as(client, "editor@storyzenic.com", "Editor!2026")
    r_ed = client.post(
        "/settings/api/production",
        headers={"X-CSRF-Token": csrf_ed},
        json={"settings": {"revision_overage_lock": False}},
    )
    assert r_ed.status_code == 403

    csrf_own = login_as(client, "owner@storyzenic.com", "StoryZenic!2026")
    r_slabs = client.post(
        "/settings/api/payroll",
        headers={"X-CSRF-Token": csrf_own},
        json={"settings": {"tax_slabs_bdt": [{"up_to": "abc", "percent": "x"}]}},
    )
    assert r_slabs.status_code == 400


def test_sz015_numeric_overflow_returns_400_not_500(app, client):
    csrf_acc = login_as(client, "accounts@storyzenic.com", "Accounts!2026")
    r = client.post(
        "/accounting/api/expenses",
        headers={"X-CSRF-Token": csrf_acc},
        json={"category": "Software", "description": "Overflow test", "currency": "BDT", "amount": "99999999999999"},
    )
    assert r.status_code == 400


def test_sz019_subscription_double_pay_blocked(app, client):
    csrf_acc = login_as(client, "accounts@storyzenic.com", "Accounts!2026")
    with app.app_context():
        sub = query_one("SELECT id FROM subscriptions ORDER BY id ASC LIMIT 1")
        with db_cursor(commit=True) as cur:
            cur.execute("UPDATE subscriptions SET last_paid_at = NULL WHERE id = %s", (sub["id"],))
    r1 = client.post(f"/accounting/api/subscriptions/{sub['id']}/pay", headers={"X-CSRF-Token": csrf_acc}, json={})
    if r1.status_code == 202:
        csrf_own = login_as(client, "owner@storyzenic.com", "StoryZenic!2026")
        assert client.post(
            f"/admin/api/approvals/{r1.get_json()['approval_id']}/decide",
            headers={"X-CSRF-Token": csrf_own},
            json={"decision": "approved"},
        ).status_code == 200
    else:
        assert r1.status_code == 200
    r2 = client.post(f"/accounting/api/subscriptions/{sub['id']}/pay", headers={"X-CSRF-Token": csrf_acc}, json={})
    assert r2.status_code == 409
    with app.app_context():
        with db_cursor(commit=True) as cur:
            cur.execute("UPDATE subscriptions SET last_paid_at = NULL WHERE id = %s", (sub["id"],))


def test_sz020_fiscal_period_reopen_dual_control_and_db_trigger(app, client):
    csrf_own = login_as(client, "owner@storyzenic.com", "StoryZenic!2026")
    r_close = client.post(
        "/accounting/api/periods",
        headers={"X-CSRF-Token": csrf_own},
        json={"period_key": "FY2023-24", "fiscal_year": "FY2023-24", "start_date": "2023-07-01", "end_date": "2024-06-30", "status": "closed"},
    )
    assert r_close.status_code == 201

    # Same user reopening MUST fail (403)
    r_reopen = client.post(
        "/accounting/api/periods",
        headers={"X-CSRF-Token": csrf_own},
        json={"period_key": "FY2023-24", "fiscal_year": "FY2023-24", "start_date": "2023-07-01", "end_date": "2024-06-30", "status": "open", "reason": "Test reopen"},
    )
    assert r_reopen.status_code == 403

    # Direct SQL insert into closed period MUST be blocked by DB trigger
    with app.app_context():
        with pytest.raises(psycopg.errors.RaiseException, match="closed"):
            with db_cursor(commit=True) as cur:
                cur.execute(
                    """
                    INSERT INTO journal_entries (entry_number, entry_date, reference_type, reference_id, description, created_by)
                    VALUES ('JE-CLOSED-DB-TEST', '2024-01-15', 'manual', 1, 'Bypass test', 1)
                    """
                )


def test_sz024_idempotency_key_deduplicates_payment(app, client):
    csrf_acc = login_as(client, "accounts@storyzenic.com", "Accounts!2026")
    r_inv = client.post(
        "/accounting/api/invoices",
        headers={"X-CSRF-Token": csrf_acc},
        json={"client_id": 1, "currency": "BDT", "total_amount": 5000, "milestone_type": "one_off"},
    )
    inv_id = r_inv.get_json()["invoice"]["id"]

    headers = {"X-CSRF-Token": csrf_acc, "Idempotency-Key": f"idem-pay-{inv_id}"}
    payload = {"channel": "Bank", "actual_bdt_received": 2000, "amount_received_fx": 2000}
    r1 = client.post(f"/accounting/api/invoices/{inv_id}/pay", headers=headers, json=payload)
    r2 = client.post(f"/accounting/api/invoices/{inv_id}/pay", headers=headers, json=payload)
    assert r1.status_code == 201 and r2.status_code == 201
    assert r1.get_json()["payment"]["id"] == r2.get_json()["payment"]["id"]
    with app.app_context():
        cnt = query_one("SELECT COUNT(*) AS c FROM payments WHERE invoice_id = %s", (inv_id,))["c"]
        assert cnt == 1


def test_sz025_editor_dashboard_hides_invoice_chatter(app, client):
    csrf_own = login_as(client, "owner@storyzenic.com", "StoryZenic!2026")
    secret_marker = "CONFIDENTIAL_FINANCE_CHATTER_998877"
    r_post = client.post(
        "/api/chatter/invoice/1/message",
        headers={"X-CSRF-Token": csrf_own},
        json={"body": secret_marker},
    )
    assert r_post.status_code in (200, 201)

    login_as(client, "editor@storyzenic.com", "Editor!2026")
    html = client.get("/").get_data(as_text=True)
    assert secret_marker not in html


def test_sz057_k40_sync_agent_converts_local_dhaka_time_to_utc_watermark(tmp_path, monkeypatch):
    from sync_agent import agent

    monkeypatch.setattr(agent, "STATE_FILE", tmp_path / "sync_state.json")
    monkeypatch.setattr(agent, "QUEUE_FILE", tmp_path / "pending_queue.json")
    monkeypatch.setenv("DEVICE_TIMEZONE", "Asia/Dhaka")

    pulled_10am = {
        "punches": [{"device_user_id": "101", "punch_time_local": "2026-12-05T10:00:00", "punch_type": "in"}],
        "clock_drift_seconds": 0,
        "record_count": 1,
    }
    with patch.object(agent, "pull_punches_from_k40", return_value=pulled_10am), patch.object(
        agent, "push_to_erp", return_value={"ok": True, "ingested": 1}
    ):
        res = agent.run_sync_cycle("http://127.0.0.1:5000", "tok", "192.168.1.201")
    assert res["ok"] is True
    saved = agent.load_since_utc()
    # 10:00 Asia/Dhaka == 04:00 UTC (NOT 10:00 UTC)
    assert saved is not None
    assert saved.hour == 4 and saved.tzinfo == timezone.utc


def test_sz051_fmt_dhaka_uses_bdt_label():
    out = fmt_dhaka(datetime(2026, 12, 5, 6, 0, tzinfo=timezone.utc))
    assert "BDT (UTC+6)" in out
    assert "BST" not in out
