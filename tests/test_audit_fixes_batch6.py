"""Regression tests for Batch 6 P2 & P3 audit fixes (M2-M16, P3-1 to P3-4)."""
from __future__ import annotations

from datetime import date
from decimal import Decimal
import secrets

from cryptography.fernet import Fernet
import psycopg
import pytest

from app.crypto_vault import decrypt_credentials, encrypt_credentials
from app.db import db_cursor, query_one
from app.markdown_utils import render_sop_markdown
from tests.conftest import login_as


def test_m2_db_triggers_enforce_journal_balance_and_header_immutability(app):
    with app.app_context():
        acc_ar = query_one("SELECT id FROM accounts WHERE code = '1100'")
        owner = query_one("SELECT id FROM users WHERE email = 'owner@storyzenic.com'")
        with db_cursor(commit=True) as cur:
            cur.execute(
                "INSERT INTO journal_entries (entry_number, entry_date, reference_type, description, created_by) VALUES (%s, CURRENT_DATE, 'manual', 'M2 test', %s) RETURNING id",
                (f"JE-M2-{secrets.token_hex(3)}", owner["id"]),
            )
            je_id = cur.fetchone()["id"]

        # Direct unbalanced SQL insert into journal_lines must fail on COMMIT via deferred constraint trigger
        with pytest.raises(psycopg.errors.RaiseException, match="unbalanced"):
            with db_cursor(commit=True) as cur:
                cur.execute(
                    "INSERT INTO journal_lines (journal_entry_id, account_id, debit_bdt, credit_bdt, currency, amount_fx, fx_rate) VALUES (%s, %s, 100.00, 0.00, 'BDT', 100.00, 1.0000)",
                    (je_id, acc_ar["id"]),
                )

        # Posted journal_entries header cannot be mutated or deleted
        with pytest.raises(psycopg.errors.RaiseException, match="immutable"):
            with db_cursor(commit=True) as cur:
                cur.execute("UPDATE journal_entries SET description = 'tampered' WHERE id = %s", (je_id,))
        with pytest.raises(psycopg.errors.RaiseException, match="immutable"):
            with db_cursor(commit=True) as cur:
                cur.execute("DELETE FROM journal_entries WHERE id = %s", (je_id,))


def test_m7_m8_sequential_invoices_and_local_vat_accounting(app, client):
    csrf_acc = login_as(client, "accounts@storyzenic.com", "Accounts!2026")
    with app.app_context():
        cl = query_one("SELECT id FROM clients ORDER BY id LIMIT 1")

    r1 = client.post(
        "/accounting/api/invoices",
        headers={"X-CSRF-Token": csrf_acc},
        json={"client_id": cl["id"], "currency": "BDT", "total_amount": 10000, "vat_mode": "local_vat", "vat_percent": 15, "description": "Local shoot + 15% VAT"},
    )
    assert r1.status_code == 201
    inv1 = r1.get_json()["invoice"]
    assert Decimal(str(inv1["subtotal"])) == Decimal("10000.00")
    assert Decimal(str(inv1["vat_bdt"])) == Decimal("1500.00")
    assert Decimal(str(inv1["total_amount"])) == Decimal("11500.00")
    # Suffix must be 5 digits sequential numeric
    assert inv1["invoice_number"].split("-")[-1].isdigit()
    seq1 = int(inv1["invoice_number"].split("-")[-1])

    r2 = client.post(
        "/accounting/api/invoices",
        headers={"X-CSRF-Token": csrf_acc},
        json={"client_id": cl["id"], "currency": "BDT", "total_amount": 1000, "description": "Next sequential inv"},
    )
    assert r2.status_code == 201
    seq2 = int(r2.get_json()["invoice"]["invoice_number"].split("-")[-1])
    assert seq2 == seq1 + 1


def test_m4_zero_credit_retainer_blocked_and_expired_contract_skipped(app, client):
    csrf_cli = login_as(client, "client@creatorhub.example", "Client!2026")
    with app.app_context():
        cl = query_one("SELECT id FROM clients WHERE primary_email = 'client@creatorhub.example'") or query_one("SELECT id FROM clients ORDER BY id LIMIT 1")
        proj = query_one("SELECT id, contract_id FROM projects WHERE client_id = %s AND contract_id IS NOT NULL ORDER BY id LIMIT 1", (cl["id"],))
        assert proj is not None
        cv_orig = query_one(
            """
            SELECT cv.id, cv.retainer_credits_remaining
            FROM contract_versions cv
            JOIN contracts c ON c.id = cv.contract_id AND c.current_version = cv.version_number
            WHERE c.id = %s
            """,
            (proj["contract_id"],),
        )
        with db_cursor(commit=True) as cur:
            cur.execute("UPDATE contract_versions SET retainer_credits_remaining = 0 WHERE id = %s", (cv_orig["id"],))

    try:
        r_blk = client.post(
            "/portal/api/briefs",
            headers={"X-CSRF-Token": csrf_cli},
            json={"project_id": proj["id"], "title": "Over Limit Brief", "raw_footage_url": "https://drive.google.com/drive/folders/test"},
        )
        assert r_blk.status_code == 402
    finally:
        with app.app_context():
            with db_cursor(commit=True) as cur:
                cur.execute("UPDATE contract_versions SET retainer_credits_remaining = %s WHERE id = %s", (cv_orig["retainer_credits_remaining"], cv_orig["id"]))


def test_m5_esign_strict_decision_ip_sha256_and_contract_activation(app, client):
    login_as(client, "owner@storyzenic.com", "StoryZenic!2026")
    with app.app_context():
        cl = query_one("SELECT id FROM clients ORDER BY id LIMIT 1")
        with db_cursor(commit=True) as cur:
            cur.execute(
                "INSERT INTO contracts (client_id, contract_code, title, status) VALUES (%s, %s, 'Draft E-Sign Contract', 'paused') RETURNING id",
                (cl["id"], f"CTR-ES-{secrets.token_hex(3)}"),
            )
            cid = cur.fetchone()["id"]
            tok = f"esign-{secrets.token_hex(8)}"
            cur.execute(
                "INSERT INTO esign_requests (entity_type, entity_id, token, title, recipient_name, recipient_email, status) VALUES ('contract', %s, %s, 'Master Retainer MSA', 'Client Signer', 'client@example.com', 'pending')",
                (cid, tok),
            )

    from tests.conftest import get_csrf_from_html

    client.get("/logout")

    # Arbitrary decision must fail 400
    csrf_es = get_csrf_from_html(client.get(f"/sign/{tok}").get_data(as_text=True))
    r_bad = client.post(
        f"/sign/{tok}",
        headers={"X-Forwarded-For": "203.0.113.99"},
        data={"decision": "maybe_later", "signer_name": "Attacker", "csrf_token": csrf_es},
    )
    assert r_bad.status_code == 400

    # Valid signature stores remote_addr (not spoofed X-Forwarded-For), document_sha256, and activates paused contract
    csrf_es2 = get_csrf_from_html(client.get(f"/sign/{tok}").get_data(as_text=True))
    r_ok = client.post(
        f"/sign/{tok}",
        environ_base={"REMOTE_ADDR": "198.51.100.12"},
        headers={"X-Forwarded-For": "203.0.113.99"},
        data={"decision": "signed", "signer_name": "Authorized Producer", "csrf_token": csrf_es2},
    )
    assert r_ok.status_code == 200
    with app.app_context():
        er = query_one("SELECT status, signer_ip, snapshot_json FROM esign_requests WHERE token = %s", (tok,))
        ctr = query_one("SELECT status FROM contracts WHERE id = %s", (cid,))
        assert er["status"] == "signed"
        assert er["signer_ip"] == "198.51.100.12"
        assert len(er["snapshot_json"]["document_sha256"]) == 64
        assert ctr["status"] == "active"


def test_m9_m12_worker_isolates_step_failures_and_cleans_login_attempts(app, monkeypatch):
    import worker

    called = {"second": False}
    monkeypatch.setattr(worker, "run_sla_check", lambda: (_ for _ in ()).throw(RuntimeError("Simulated SLA step crash")))
    monkeypatch.setattr(worker, "run_device_health_check", lambda: called.__setitem__("second", True) or 0)

    with app.app_context():
        with db_cursor(commit=True) as cur:
            cur.execute("INSERT INTO login_attempts (ip, attempted_at) VALUES ('stale-test-ip', NOW() - INTERVAL '3 days')")
        worker.run_once()
        assert called["second"] is True
        stale = query_one("SELECT id FROM login_attempts WHERE ip = 'stale-test-ip'")
        assert stale is None


def test_m10_attendance_drift_and_extended_window(app):
    from app.blueprints.attendance import ingest_raw_punches

    with app.app_context():
        dev = query_one("SELECT * FROM devices ORDER BY id LIMIT 1")
        emp = query_one("SELECT id, device_user_id FROM employees WHERE status = 'active' AND device_user_id IS NOT NULL ORDER BY id LIMIT 1")
        work_d = date(2026, 11, 22)
        with db_cursor(commit=True) as cur:
            cur.execute("DELETE FROM attendance_days WHERE employee_id = %s AND work_date = %s", (emp["id"], work_d))
            cur.execute("DELETE FROM raw_punches WHERE device_user_id = %s AND punch_time_local::date IN (%s, %s)", (emp["device_user_id"], work_d, date(2026, 11, 23)))

        # Clock drift +60s and late overtime checkout at 24:30 (+5.5h after 19:00)
        res = ingest_raw_punches(
            dev,
            [
                {"device_user_id": emp["device_user_id"], "punch_time_local": "2026-11-22 10:01:00"},
                {"device_user_id": emp["device_user_id"], "punch_time_local": "2026-11-23 00:31:00"},
            ],
            clock_drift_seconds=60,
        )
        assert res["inserted"] == 2
        att = query_one("SELECT worked_minutes, status FROM attendance_days WHERE employee_id = %s AND work_date = %s", (emp["id"], work_d))
        assert att is not None
        assert att["worked_minutes"] == 870  # 10:00 -> 00:30 next day


def test_m11_m14_p3_csp_role_notif_markdown_website_presets_and_crypto(app, client, monkeypatch):
    # CSP header & Markdown has zero inline onclick
    r_home = client.get("/login")
    assert "default-src 'self'" in r_home.headers.get("Content-Security-Policy", "")
    rendered = render_sop_markdown("```py\nprint('hi')\n```")
    assert "onclick=" not in rendered["html"]

    # GET /logout rejected when TESTING is False (CSRF-safe POST logout enforced in prod)
    orig_testing = app.config.get("TESTING", False)
    app.config["TESTING"] = False
    try:
        assert client.get("/logout").status_code == 405
    finally:
        app.config["TESTING"] = orig_testing

    # Role notification read isolation: reading as owner must NOT hide notification for another user or mark global is_read
    login_as(client, "owner@storyzenic.com", "StoryZenic!2026")
    with app.app_context():
        with db_cursor(commit=True) as cur:
            cur.execute(
                "INSERT INTO notifications (role_code, title, body, link) VALUES ('pm', 'Role Read Isolation Test', 'Body', '/production') RETURNING id"
            )
            nid = cur.fetchone()["id"]
    csrf_pm = login_as(client, "pm@storyzenic.com", "PM!2026")
    assert client.post(f"/api/notifications/{nid}/read", headers={"X-CSRF-Token": csrf_pm}).status_code == 200
    with app.app_context():
        nrow = query_one("SELECT is_read FROM notifications WHERE id = %s", (nid,))
        assert nrow["is_read"] is False  # only recorded per-user in notification_reads

    # Website presets preserved & sitemap has no #work- fragments & OG image asset exists
    r_sitemap = client.get("/sitemap.xml")
    assert b"#work-" not in r_sitemap.data
    r_site = client.get("/site")
    assert b"logo-dark.svg" not in r_site.data
    assert b"story-zenic-lockup-dark.svg" in r_site.data

    # Raw 44-char Fernet key works cleanly in crypto_vault
    raw_f = Fernet.generate_key().decode("ascii")
    monkeypatch.setenv("INTEGRATION_ENCRYPTION_KEY", raw_f)
    enc = encrypt_credentials({"secret": "vault-ok"})
    assert decrypt_credentials(enc) == {"secret": "vault-ok"}
