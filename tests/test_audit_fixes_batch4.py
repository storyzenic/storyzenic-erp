"""Regression tests for Batch 4 audit fixes (P1-4, P1-5, P1-6, P1-8, P1-10, P1-11, P1-12)."""
from __future__ import annotations

from datetime import date, datetime, timezone
from decimal import Decimal

from app.blueprints.payroll import _compute_bd_monthly_tax
from app.db import db_cursor, query_all, query_one
from tests.conftest import get_csrf_from_html, login_as


def test_p1_4_payroll_accrued_lifecycle_deduction_gl_tax_slabs_and_approval_sync(app, client):
    csrf_acc = login_as(client, "accounts@storyzenic.com", "Accounts!2026")

    with app.app_context():
        # Top tax slab > 750k BDT/yr (100k/mo -> 1.2M/yr) must tax top 450k at 15% instead of stopping at 750k
        tax = _compute_bd_monthly_tax(Decimal("100000"), Decimal("0"))
        # 350k*0 + 100k*0.05 (5k) + 300k*0.10 (30k) + 450k*0.15 (67.5k) = 102500 / 12 = 8541.67
        assert tax == Decimal("8541.67")

        emp = query_one(
            """
            SELECT e.id FROM employees e
            JOIN pay_profiles pp ON pp.employee_id = e.id AND pp.status = 'active'
            WHERE e.status = 'active' AND pp.pay_type IN ('fixed', 'hybrid') AND pp.base_amount > 0
            ORDER BY e.id LIMIT 1
            """
        )
        assert emp is not None

    # Invalid month_key rejected cleanly
    r_bad_mk = client.post(
        "/payroll/api/runs",
        headers={"X-CSRF-Token": csrf_acc},
        json={"month_key": "2026-13"},
    )
    assert r_bad_mk.status_code == 400

    # Create a deduction pay_item as Accounts, then approve as Owner via payroll endpoint
    r_item = client.post(
        "/payroll/api/items",
        headers={"X-CSRF-Token": csrf_acc},
        json={"employee_id": emp["id"], "source_type": "deduction", "amount": 5000, "currency": "BDT", "kind": "staff_advance", "description": "Gear Advance Recovery"},
    )
    assert r_item.status_code == 201
    item_id = r_item.get_json()["pay_item"]["id"]

    csrf_own = login_as(client, "owner@storyzenic.com", "StoryZenic!2026")
    r_app_item = client.post(f"/payroll/api/items/{item_id}/approve", headers={"X-CSRF-Token": csrf_own})
    assert r_app_item.status_code == 200
    assert r_app_item.get_json()["pay_item"]["status"] == "approved"

    with app.app_context():
        appr = query_one("SELECT status FROM approvals WHERE entity_type = 'pay_item' AND entity_id = %s ORDER BY id DESC LIMIT 1", (item_id,))
        assert appr is not None and appr["status"] == "approved"

    # A staff_advance recovery credits 1300 only up to the account's posted net debit.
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
        shortfall = Decimal("5000.00") - Decimal(str(cur.fetchone()["net"]))
        if shortfall > 0:
            cur.execute("SELECT id, code FROM accounts WHERE code IN ('1300', '3000')")
            acc = {r["code"]: r["id"] for r in cur.fetchall()}
            post_balanced_journal(
                cur, date(2026, 1, 15), "b4_test", None, "Fund staff advance",
                [
                    {"account_id": acc["1300"], "debit_bdt": shortfall, "credit_bdt": 0, "currency": "BDT", "amount_fx": shortfall, "fx_rate": 1},
                    {"account_id": acc["3000"], "debit_bdt": 0, "credit_bdt": shortfall, "currency": "BDT", "amount_fx": shortfall, "fx_rate": 1},
                ],
                None,
            )

    # Run payroll for isolated future month 2099-03: pay_item must move to 'accrued', NOT 'paid'
    csrf_acc = login_as(client, "accounts@storyzenic.com", "Accounts!2026")
    r_run = client.post("/payroll/api/runs", headers={"X-CSRF-Token": csrf_acc}, json={"month_key": "2099-03", "allow_future_month": True})
    assert r_run.status_code == 201
    run = r_run.get_json()["payroll_run"]
    assert run["status"] == "finalized"

    with app.app_context():
        pi_mid = query_one("SELECT status, paid_at, payroll_run_id FROM pay_items WHERE id = %s", (item_id,))
        assert pi_mid["payroll_run_id"] == run["id"]
        assert pi_mid["status"] == "accrued"
        assert pi_mid["paid_at"] is None

        # Verify balanced GL credits include 1300 Staff Deduction Recovery for 5000.00
        jl = query_all(
            """
            SELECT a.code, jl.debit_bdt, jl.credit_bdt
            FROM journal_lines jl
            JOIN accounts a ON a.id = jl.account_id
            WHERE jl.journal_entry_id = %s
            """,
            (run["journal_entry_id"],),
        )
        total_dr = sum(Decimal(str(r["debit_bdt"])) for r in jl)
        total_cr = sum(Decimal(str(r["credit_bdt"])) for r in jl)
        assert total_dr == total_cr > Decimal("0.00")
        cr_1300 = sum(Decimal(str(r["credit_bdt"])) for r in jl if r["code"] == "1300")
        assert cr_1300 == Decimal("5000.00")

    # Approve & Disburse payroll run as Owner -> now pay_item flips from 'accrued' to 'paid' with paid_at
    csrf_own = login_as(client, "owner@storyzenic.com", "StoryZenic!2026")
    r_app_run = client.post(f"/payroll/api/runs/{run['id']}/approve", headers={"X-CSRF-Token": csrf_own})
    assert r_app_run.status_code == 200
    r_disb = client.post(f"/payroll/api/runs/{run['id']}/disburse", headers={"X-CSRF-Token": csrf_own}, json={"account_code": "1010"})
    assert r_disb.status_code == 200

    with app.app_context():
        pi_end = query_one("SELECT status, paid_at FROM pay_items WHERE id = %s", (item_id,))
        assert pi_end["status"] == "paid"
        assert pi_end["paid_at"] is not None


def test_p1_5_worker_materializes_absent_and_missing_out(app):
    from app.blueprints.attendance import recompute_attendance_day
    from worker import run_daily_absent_materialization

    target_day = date(2026, 11, 18)  # Wednesday (non-holiday past workday)
    with app.app_context():
        emps = query_all(
            "SELECT id, device_user_id, start_date FROM employees WHERE status = 'active' AND attendance_mode = 'device' AND device_user_id IS NOT NULL ORDER BY id LIMIT 2"
        )
        assert len(emps) >= 1
        emp = emps[0]
        orig_start = emp["start_date"]
        with db_cursor(commit=True) as cur:
            cur.execute("UPDATE employees SET start_date = '2026-01-01' WHERE id = %s", (emp["id"],))
            cur.execute("DELETE FROM attendance_days WHERE work_date = %s", (target_day,))
            cur.execute("DELETE FROM raw_punches WHERE device_user_id = %s AND punch_time_utc::date = %s", (emp["device_user_id"], target_day))

        mat = run_daily_absent_materialization(target_day)
        assert mat >= 1
        ad = query_one("SELECT status FROM attendance_days WHERE employee_id = %s AND work_date = %s", (emp["id"], target_day))
        assert ad is not None and ad["status"] == "absent"

        # Single punch on a past day (no check-out) must resolve to 'missing_out'
        dev = query_one("SELECT id FROM devices ORDER BY id LIMIT 1")
        assert dev is not None
        with db_cursor(commit=True) as cur:
            cur.execute(
                """
                INSERT INTO raw_punches (device_id, device_user_id, punch_time_utc, punch_time_local, raw_status, source)
                VALUES (%s, %s, %s, %s, 0, 'zk_k40')
                ON CONFLICT DO NOTHING
                """,
                (
                    dev["id"],
                    emp["device_user_id"],
                    datetime(2026, 11, 18, 4, 5, tzinfo=timezone.utc),
                    datetime(2026, 11, 18, 10, 5),
                ),
            )
            res = recompute_attendance_day(cur, emp["id"], target_day)
            assert res["status"] == "missing_out"

        with db_cursor(commit=True) as cur:
            cur.execute("DELETE FROM attendance_days WHERE work_date = %s", (target_day,))
            cur.execute("DELETE FROM raw_punches WHERE device_user_id = %s AND punch_time_utc::date = %s", (emp["device_user_id"], target_day))
            cur.execute("UPDATE employees SET start_date = %s WHERE id = %s", (orig_start, emp["id"]))


def test_p1_6_auth_dummy_scrypt_and_per_pair_throttle_without_global_lockout(app, client, monkeypatch):
    import app.auth as auth_mod

    verify_calls: list[str] = []
    orig_verify = auth_mod.verify_password

    def spy_verify(h, pw):
        verify_calls.append(h)
        return orig_verify(h, pw)

    monkeypatch.setattr(auth_mod, "verify_password", spy_verify)
    client.get("/logout")

    # 1. Unknown email still pays scrypt cost via _DUMMY_SCRYPT_HASH (constant-time guard)
    csrf0 = get_csrf_from_html(client.get("/login").get_data(as_text=True))
    r_unk = client.post("/login", data={"email": "nonexistent-user@example.com", "password": "wrong-password", "csrf_token": csrf0})
    assert r_unk.status_code == 401
    assert len(verify_calls) == 1

    # 2. Brute force from IP1 blocks IP1+owner after 5 tries, but IP2 can STILL log into owner!
    app.config["DISABLE_IP_RATE_LIMIT"] = False
    try:
        with app.app_context():
            with db_cursor(commit=True) as cur:
                cur.execute("DELETE FROM login_attempts")
                cur.execute("UPDATE users SET failed_login_attempts = 0, locked_until = NULL WHERE email = 'owner@storyzenic.com'")

        for _ in range(5):
            csrf = get_csrf_from_html(client.get("/login", environ_base={"REMOTE_ADDR": "10.10.0.1"}).get_data(as_text=True))
            r_fail = client.post(
                "/login",
                environ_base={"REMOTE_ADDR": "10.10.0.1"},
                data={"email": "owner@storyzenic.com", "password": "bad-guess", "csrf_token": csrf},
            )
            assert r_fail.status_code == 401

        # 6th attempt from attacker IP1 with right password is still blocked (401)
        csrf_ip1 = get_csrf_from_html(client.get("/login", environ_base={"REMOTE_ADDR": "10.10.0.1"}).get_data(as_text=True))
        r_blocked = client.post(
            "/login",
            environ_base={"REMOTE_ADDR": "10.10.0.1"},
            data={"email": "owner@storyzenic.com", "password": "StoryZenic!2026", "csrf_token": csrf_ip1},
        )
        assert r_blocked.status_code == 401

        # Legitimate owner on IP2 is NOT locked out!
        csrf_ip2 = get_csrf_from_html(client.get("/login", environ_base={"REMOTE_ADDR": "10.10.0.2"}).get_data(as_text=True))
        r_ok = client.post(
            "/login",
            environ_base={"REMOTE_ADDR": "10.10.0.2"},
            data={"email": "owner@storyzenic.com", "password": "StoryZenic!2026", "csrf_token": csrf_ip2},
        )
        assert r_ok.status_code in (302, 200)
    finally:
        app.config["DISABLE_IP_RATE_LIMIT"] = True
        with app.app_context():
            with db_cursor(commit=True) as cur:
                cur.execute("DELETE FROM login_attempts")


def test_p1_8_audit_log_redacts_bank_and_wallet_pii(app, client):
    csrf_ed = login_as(client, "editor@storyzenic.com", "Editor!2026")
    secret_acct = "998877665544"
    secret_routing = "123456789"
    secret_wallet = "01711223344"

    r = client.post(
        "/admin/api/profile/bank-change",
        headers={"X-CSRF-Token": csrf_ed},
        json={
            "bank_name": "City Bank",
            "bank_account_name": "Rafiq Editor",
            "bank_account_number": secret_acct,
            "bank_routing_number": secret_routing,
            "wallet_provider": "bKash",
            "wallet_number": secret_wallet,
            "reason": "Batch 4 PII audit test",
        },
    )
    assert r.status_code == 201
    appr_id = r.get_json()["approval_id"]

    with app.app_context():
        aud = query_one(
            "SELECT new_data FROM audit_log WHERE entity_type = 'employee_bank' ORDER BY id DESC LIMIT 1"
        )
        assert aud is not None
        payload_logged = (aud["new_data"] or {}).get("payload") or {}
        raw_str = str(aud["new_data"])
        assert secret_acct not in raw_str
        assert secret_routing not in raw_str
        assert secret_wallet not in raw_str
        assert payload_logged.get("bank_account_number") == "****5544"
        assert payload_logged.get("bank_routing_number") == "****6789"
        assert payload_logged.get("wallet_number") == "****3344"

        appr = query_one("SELECT payload_json FROM approvals WHERE id = %s", (appr_id,))
        from app.crypto_vault import decrypt_sensitive_field

        stored = appr["payload_json"]["bank_account_number"]
        assert stored != secret_acct and stored.startswith("enc:v1:")
        assert decrypt_sensitive_field(stored) == secret_acct


def test_p1_10_pdf_embeds_unicode_fonts_for_bangla():
    from app.pdf_engine import _StoryZenicPDF, build_invoice_pdf, build_payslip_pdf

    probe = _StoryZenicPDF("CHECK")
    assert probe.unicode_ready is True
    assert probe.base_font == "NotoSans"

    inv_pdf = build_invoice_pdf(
        {"invoice_number": "INV-BN-1", "status": "sent", "currency": "BDT", "fx_rate_to_bdt": "1.0000", "issue_date": "2026-12-05", "due_date": "2026-12-12", "milestone_type": "retainer", "total_amount": "50000.00", "total_bdt_invoice_date": "50000.00"},
        {"company_name": "স্টোরিজেনিক ডিজিটাল লিমিটেড", "primary_email": "client@example.com"},
        [{"description": "ডকুমেন্টারি ভিডিও এডিটিং সার্ভিস", "qty": 1, "unit_price": "50000.00", "line_total": "50000.00"}],
        [],
    )
    assert inv_pdf.startswith(b"%PDF-")

    ps_pdf = build_payslip_pdf(
        {"month_key": "2026-12", "gross_bdt": "60000.00", "deductions_bdt": "0.00", "net_bdt": "60000.00", "snapshot_json": {"lines": [{"kind": "earning", "description": "মূল বেতন", "amount_bdt": "60000.00"}]}},
        {"full_name": "রফিকুল ইসলাম", "employee_code": "EMP-01", "department": "Production", "employment_type": "full_time"},
        {"run_date": "2026-12-05", "status": "finalized"},
    )
    assert ps_pdf.startswith(b"%PDF-")


def test_p1_11_website_creators_no_429_xss_urls_and_calendar_color(app, client):
    csrf_own = login_as(client, "owner@storyzenic.com", "StoryZenic!2026")

    # Save 7 creators even with IP rate limiting active: no false 429 from contact limiter!
    app.config["DISABLE_IP_RATE_LIMIT"] = False
    try:
        for idx in range(7):
            rc = client.post(
                "/website/api/creators",
                headers={"X-CSRF-Token": csrf_own},
                json={
                    "name": f"Creator {idx}",
                    "handle": f"@batch4creator{idx}",
                    "channel_url": "javascript:alert(1)" if idx == 0 else f"https://youtube.com/@c{idx}",
                    "avatar_url": "javascript:alert(2)" if idx == 0 else "",
                    "metric": "1M",
                },
            )
            assert rc.status_code == 201
            if idx == 0:
                cr = rc.get_json()["creator"]
                assert not (cr["channel_url"] or "").startswith("javascript:")
                assert not (cr["avatar_url"] or "").startswith("javascript:")
    finally:
        app.config["DISABLE_IP_RATE_LIMIT"] = True

    rp = client.post(
        "/website/api/projects",
        headers={"X-CSRF-Token": csrf_own},
        json={
            "title": "Batch 4 XSS Guard Cut",
            "slug": "batch4-xss-guard",
            "channel_url": "javascript:alert(3)",
            "video_url": "javascript:alert(4)",
            "thumbnail_url": "data:text/html,<script>alert(5)</script>",
        },
    )
    assert rp.status_code == 201
    proj = rp.get_json()["project"]
    assert proj["channel_url"] == ""
    assert proj["video_url"] == ""
    assert proj["thumbnail_url"] == ""

    r_cal = client.post(
        "/calendar/api/events",
        headers={"X-CSRF-Token": csrf_own},
        json={"title": "CSS Injection Test", "color": "red; background:url(javascript:alert(1))"},
    )
    assert r_cal.status_code == 400


def test_p1_12_boolean_custom_fields_accepted_and_validated(app, client):
    csrf_own = login_as(client, "owner@storyzenic.com", "StoryZenic!2026")
    with app.app_context():
        cl = query_one("SELECT id FROM clients ORDER BY id LIMIT 1")

    rcf = client.post(
        "/settings/api/custom-fields",
        headers={"X-CSRF-Token": csrf_own},
        json={"entity_type": "client", "label": "Priority SLA Flag", "field_type": "boolean"},
    )
    assert rcf.status_code in (200, 201)
    fkey = rcf.get_json()["field"]["field_key"]

    r_good = client.post(
        f"/settings/api/custom-fields/client/{cl['id']}",
        headers={"X-CSRF-Token": csrf_own},
        json={"values": {fkey: "yes"}},
    )
    assert r_good.status_code == 200
    assert r_good.get_json()["values"][fkey] == "true"

    r_bad = client.post(
        f"/settings/api/custom-fields/client/{cl['id']}",
        headers={"X-CSRF-Token": csrf_own},
        json={"values": {fkey: "maybe"}},
    )
    assert r_bad.status_code == 400
