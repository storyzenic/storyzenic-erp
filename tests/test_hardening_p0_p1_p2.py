"""Regression tests for the industrial-grade hardening sprints (P0 / P1 / P2)."""
from __future__ import annotations

import hashlib
import hmac
import json
import time

from app.db import query_one
from tests.conftest import login_as


def test_worker_run_once_inside_app_context(app):
    import worker

    with app.app_context():
        stats = worker.run_once()  # must not raise "Working outside of application context"
    assert stats is None or stats["ok"] > 0, f"every worker step failed: {stats}"


def test_worker_heartbeat_written(tmp_path, monkeypatch):
    import worker

    hb = tmp_path / "hb"
    monkeypatch.setattr(worker, "HEARTBEAT_FILE", str(hb))
    worker.write_heartbeat()
    assert hb.exists()


def test_webhooks_fail_closed_without_secrets(app, client, monkeypatch):
    monkeypatch.delenv("SLACK_SIGNING_SECRET", raising=False)
    monkeypatch.delenv("FRAMEIO_WEBHOOK_SECRET", raising=False)
    with app.app_context():
        from app.db import db_cursor
        with db_cursor(commit=True) as cur:
            cur.execute("UPDATE integration_connections SET credentials_encrypted = '' WHERE provider IN ('slack','frameio')")
    assert client.post("/api/v1/webhooks/slack/actions", json={"action": "sla_status"}).status_code == 503
    assert client.post("/api/v1/webhooks/review", json={"deliverable_id": 1}).status_code == 503


def test_slack_replay_and_unlinked_user_rejected(client, monkeypatch):
    monkeypatch.setenv("SLACK_SIGNING_SECRET", "s3cret")
    raw = json.dumps({"action": "sla_status", "slack_user_id": "U_UNLINKED"}).encode()

    def post(ts):
        sig = "v0=" + hmac.new(b"s3cret", f"v0:{ts}:".encode() + raw, hashlib.sha256).hexdigest()
        return client.post("/api/v1/webhooks/slack/actions", data=raw, content_type="application/json",
                           headers={"X-Slack-Request-Timestamp": ts, "X-Slack-Signature": sig})

    assert post(str(int(time.time()) - 3600)).status_code == 401  # replay window
    assert post(str(int(time.time()))).status_code == 403  # valid signature, unlinked identity


def test_non_owner_cannot_mint_mcp_token_or_bind_telegram_for_others(app, client):
    csrf = login_as(client, "pm@storyzenic.com", "PM!2026")
    with app.app_context():
        owner = query_one("SELECT id FROM users WHERE email = 'owner@storyzenic.com'")
        pm = query_one("SELECT id FROM users WHERE email = 'pm@storyzenic.com'")
    r = client.post("/integrations/api/mcp-tokens", headers={"X-CSRF-Token": csrf}, json={"label": "x", "user_id": owner["id"]})
    if r.status_code == 201:  # PM may hold integrations.edit in this seed; identity must still be forced
        assert r.get_json()["record"]["user_id"] == pm["id"]
    r2 = client.post("/integrations/api/telegram-links", headers={"X-CSRF-Token": csrf}, json={"user_id": owner["id"], "telegram_user_id": "tg-esc-1"})
    if r2.status_code == 201:
        assert r2.get_json()["link"]["user_id"] == pm["id"]




def test_login_open_redirect_blocked_and_uniform_errors(app, client):
    from tests.conftest import get_csrf_from_html

    def attempt(email, pw, nxt):
        page = client.get("/login")
        csrf = get_csrf_from_html(page.get_data(as_text=True))
        return client.post(f"/login?next={nxt}", data={"email": email, "password": pw, "csrf_token": csrf})

    client.get("/logout")
    r = attempt("owner@storyzenic.com", "StoryZenic!2026", "//evil.example")
    assert r.status_code == 302 and r.headers["Location"] == "/"
    client.get("/logout")
    r = attempt("owner@storyzenic.com", "StoryZenic!2026", "/bi")
    assert r.headers["Location"] == "/bi"
    client.get("/logout")
    unknown = attempt("nobody@example.com", "x", "/")
    wrong = attempt("owner@storyzenic.com", "wrong", "/")
    assert unknown.status_code == wrong.status_code == 401
    assert b"Invalid email or password." in unknown.data and b"Invalid email or password." in wrong.data


def test_login_rate_limit_is_postgres_backed_and_uniform(app, client):
    from app.db import db_cursor
    from tests.conftest import get_csrf_from_html

    app.config["DISABLE_IP_RATE_LIMIT"] = False
    ctx = app.app_context()
    ctx.push()
    try:
        with db_cursor(commit=True) as cur:
            cur.execute("DELETE FROM login_attempts")
        client.get("/logout")
        statuses = set()
        for _ in range(17):
            csrf = get_csrf_from_html(client.get("/login").get_data(as_text=True))
            r = client.post("/login", data={"email": "nobody@example.com", "password": "x", "csrf_token": csrf})
            statuses.add(r.status_code)
        assert statuses == {401}  # throttled responses are indistinguishable from bad-credential ones
        assert query_one("SELECT COUNT(*) AS c FROM login_attempts")["c"] >= 15
    finally:
        app.config["DISABLE_IP_RATE_LIMIT"] = True
        with db_cursor(commit=True) as cur:
            cur.execute("DELETE FROM login_attempts")
        ctx.pop()


def test_proxyfix_wraps_wsgi_app(app, monkeypatch):
    from werkzeug.middleware.proxy_fix import ProxyFix
    from app import create_app

    db_url = app.config["DATABASE_URL"]
    monkeypatch.delenv("TRUST_PROXY", raising=False)
    app_default = create_app({"TESTING": True, "DATABASE_URL": db_url})
    assert not isinstance(app_default.wsgi_app, ProxyFix)

    monkeypatch.setenv("TRUST_PROXY", "1")
    app_proxied = create_app({"TESTING": True, "DATABASE_URL": db_url})
    assert isinstance(app_proxied.wsgi_app, ProxyFix)
    assert app_proxied.wsgi_app.x_for == 1 and app_proxied.wsgi_app.x_proto == 1 and app_proxied.wsgi_app.x_host == 1


def test_crypto_vault_multifernet_rotation(monkeypatch):
    from app.crypto_vault import decrypt_credentials, encrypt_credentials, rotate_credentials

    monkeypatch.setenv("INTEGRATION_ENCRYPTION_KEY", "key-v1-very-strong-secret-000001")
    monkeypatch.delenv("INTEGRATION_ENCRYPTION_PREVIOUS_KEYS", raising=False)
    ct = encrypt_credentials({"api_key": "tok_123"})
    assert decrypt_credentials(ct) == {"api_key": "tok_123"}

    # Rotate to v2 while keeping v1 in previous keys
    monkeypatch.setenv("INTEGRATION_ENCRYPTION_KEY", "key-v2-very-strong-secret-000002")
    monkeypatch.setenv("INTEGRATION_ENCRYPTION_PREVIOUS_KEYS", "key-v1-very-strong-secret-000001")
    assert decrypt_credentials(ct) == {"api_key": "tok_123"}
    ct2 = rotate_credentials(ct)
    monkeypatch.delenv("INTEGRATION_ENCRYPTION_PREVIOUS_KEYS", raising=False)
    assert decrypt_credentials(ct2) == {"api_key": "tok_123"}


def test_production_boot_fails_fast_without_secrets(monkeypatch):
    from app import create_app

    monkeypatch.setenv("FLASK_ENV", "production")
    monkeypatch.setenv("SECRET_KEY", "dev-insecure-change-me")
    monkeypatch.delenv("INTEGRATION_ENCRYPTION_KEY", raising=False)
    try:
        create_app({"TESTING": False})
        raise AssertionError("Expected RuntimeError in production with default secrets")
    except RuntimeError:
        pass


def test_invoice_overpayment_rejected(app, client):
    csrf = login_as(client, "accounts@storyzenic.com", "Accounts!2026")
    with app.app_context():
        cl = query_one("SELECT id FROM clients LIMIT 1")
    r_inv = client.post(
        "/accounting/api/invoices",
        headers={"X-CSRF-Token": csrf},
        json={
            "client_id": cl["id"],
            "currency": "USD",
            "fx_rate_to_bdt": 120.0,
            "lines": [{"description": "Overpay Test", "qty": 1, "unit_price": 100.0}],
        },
    )
    assert r_inv.status_code == 201
    inv_id = r_inv.get_json()["invoice"]["id"]

    # Overpayment of 150 USD on a 100 USD invoice must be rejected with 400
    r_over = client.post(
        f"/accounting/api/invoices/{inv_id}/pay",
        headers={"X-CSRF-Token": csrf},
        json={"channel": "Wise", "amount_received_fx": 150.0, "actual_bdt_received": 18000.0},
    )
    assert r_over.status_code == 400
    assert "Overpayment rejected" in r_over.get_json()["error"]


def test_asset_booking_db_exclude_prevents_overlap(app):
    from datetime import datetime, timedelta, timezone
    from psycopg import errors as pg_errors
    from app.db import db_cursor

    with app.app_context():
        hw = query_one("SELECT id FROM hardware_assets LIMIT 1")
        emp = query_one("SELECT id FROM employees LIMIT 1")
        owner = query_one("SELECT id FROM users WHERE email = 'owner@storyzenic.com'")
        t0 = datetime.now(timezone.utc) + timedelta(days=30)
        t1 = t0 + timedelta(hours=4)
        with db_cursor(commit=True) as cur:
            cur.execute(
                "INSERT INTO asset_bookings (asset_id, employee_id, project_title, start_at, end_at, status, booked_by) VALUES (%s,%s,'T1',%s,%s,'confirmed',%s)",
                (hw["id"], emp["id"], t0, t1, owner["id"]),
            )
        try:
            with db_cursor(commit=True) as cur:
                cur.execute(
                    "INSERT INTO asset_bookings (asset_id, employee_id, project_title, start_at, end_at, status, booked_by) VALUES (%s,%s,'T2',%s,%s,'confirmed',%s)",
                    (hw["id"], emp["id"], t0 + timedelta(hours=1), t1 + timedelta(hours=1), owner["id"]),
                )
            raise AssertionError("Expected ExclusionViolation from btree_gist EXCLUDE constraint")
        except pg_errors.ExclusionViolation:
            pass


def test_payslip_snapshot_lines_and_custom_fields_all_7_entities(app, client):
    csrf = login_as(client, "owner@storyzenic.com", "StoryZenic!2026")
    # Verify payslip snapshot_json emits lines[]
    r_run = client.post("/payroll/api/runs", headers={"X-CSRF-Token": csrf}, json={"month_key": "2026-11"})
    assert r_run.status_code in (201, 409)
    with app.app_context():
        ps = query_one("SELECT id, snapshot_json FROM payslips ORDER BY id DESC LIMIT 1")
        assert ps and "lines" in (ps["snapshot_json"] or {})

    # Custom fields across all 7 entities + validation + search
    for etype in ("lead", "client", "contract", "project", "deliverable", "asset", "ticket"):
        r_def = client.post(
            "/settings/api/custom-fields",
            headers={"X-CSRF-Token": csrf},
            json={"entity_type": etype, "label": f"Test Num {etype}", "field_key": f"num_{etype}", "field_type": "number", "is_required": True},
        )
        assert r_def.status_code == 201
        # Invalid number rejected with 400
        r_bad = client.post(
            f"/settings/api/custom-fields/{etype}/1",
            headers={"X-CSRF-Token": csrf},
            json={"values": {f"num_{etype}": "not-a-number"}},
        )
        assert r_bad.status_code == 400
        # Valid number accepted
        r_ok = client.post(
            f"/settings/api/custom-fields/{etype}/1",
            headers={"X-CSRF-Token": csrf},
            json={"values": {f"num_{etype}": "42999"}},
        )
        assert r_ok.status_code == 200
    r_srch = client.get("/api/command/search?q=42999")
    assert r_srch.status_code == 200
    assert any("42999" in x["label"] for x in r_srch.get_json()["results"])


def test_journal_lines_and_payslips_immutable_triggers(app):
    from psycopg import errors as pg_errors
    from app.db import db_cursor

    with app.app_context():
        jl = query_one("SELECT id FROM journal_lines LIMIT 1")
        assert jl
        try:
            with db_cursor(commit=True) as cur:
                cur.execute("UPDATE journal_lines SET debit_bdt = 999999 WHERE id = %s", (jl["id"],))
            raise AssertionError("Expected RaiseException from journal_lines immutability trigger")
        except pg_errors.RaiseException:
            pass
        ps = query_one("SELECT id FROM payslips LIMIT 1")
        if ps:
            try:
                with db_cursor(commit=True) as cur:
                    cur.execute("DELETE FROM payslips WHERE id = %s", (ps["id"],))
                raise AssertionError("Expected RaiseException from payslips immutability trigger")
            except pg_errors.RaiseException:
                pass


def test_host_header_trailing_dot_and_cors_rejection(client):
    # Trailing-dot host isolation must block private ERP routes on public domain
    r_dot = client.get("/accounting", headers={"Host": "storyzenic.com."})
    assert r_dot.status_code == 404
    # Arbitrary Origin must NOT be reflected by CORS
    r_cors = client.get("/api/public/v1/website/settings", headers={"Origin": "https://evil.attacker.example"})
    assert r_cors.status_code == 200
    assert r_cors.headers.get("Access-Control-Allow-Origin") != "https://evil.attacker.example"


def test_seo_routes_and_rfc5545_ics(app, client):
    assert client.get("/robots.txt").status_code == 200
    assert client.get("/sitemap.xml").status_code == 200
    assert client.get("/llms.txt").status_code == 200
    r_site = client.get("/site")
    assert r_site.status_code == 200
    body = r_site.get_data(as_text=True)
    assert 'rel="canonical"' in body and 'application/ld+json' in body and 'og:title' in body

    login_as(client, "owner@storyzenic.com", "StoryZenic!2026")
    r_ics = client.get("/calendar/export.ics")
    assert r_ics.status_code == 200
    ics_txt = r_ics.get_data(as_text=True)
    assert "VALUE=DATE:" in ics_txt


def test_calendar_and_chatter_and_mcp_deny_by_default(app, client):
    csrf_own = login_as(client, "owner@storyzenic.com", "StoryZenic!2026")
    # Owner creates a personal reminder
    r_ev = client.post(
        "/calendar/api/events",
        headers={"X-CSRF-Token": csrf_own},
        json={"title": "Owner Private Note", "category": "personal_reminder", "start_at": "2026-12-10T10:00:00Z", "end_at": "2026-12-10T11:00:00Z"},
    )
    assert r_ev.status_code == 201
    ev_id = r_ev.get_json()["event"]["id"]

    # Editor cannot delete Owner's personal reminder (403)
    csrf_ed = login_as(client, "editor@storyzenic.com", "Editor!2026")
    assert client.post(f"/calendar/api/events/{ev_id}/delete", headers={"X-CSRF-Token": csrf_ed}).status_code == 403
    # Editor cannot read accounting invoice chatter (403)
    assert client.get("/api/chatter/invoice/1").status_code == 403

    # MCP token with empty allowed_tools=[] must deny all tools by default
    csrf_own = login_as(client, "owner@storyzenic.com", "StoryZenic!2026")
    with app.app_context():
        from app.db import db_cursor
        from app.mcp_server import generate_mcp_token
        raw, pref, hsh = generate_mcp_token()
        own = query_one("SELECT id FROM users WHERE email = 'owner@storyzenic.com'")
        with db_cursor(commit=True) as cur:
            cur.execute(
                "INSERT INTO mcp_tokens (label, user_id, token_prefix, token_hash, allowed_tools, created_by) VALUES ('EmptyScope', %s, %s, %s, ARRAY[]::TEXT[], %s)",
                (own["id"], pref, hsh, own["id"]),
            )
    r_mcp = client.post(
        "/api/v1/mcp",
        headers={"Authorization": f"Bearer {raw}"},
        json={"jsonrpc": "2.0", "id": 1, "method": "tools/list"},
    )
    assert r_mcp.status_code == 200
    assert r_mcp.get_json()["result"]["tools"] == []


def test_email_transport_adapters_and_ssrf_guard():
    from app.adapters import EMAIL_PROVIDER_PRESETS, EmailTransportAdapter, is_safe_outbound_url

    for prov in ("gmail", "zoho", "resend", "brevo", "mailjet", "smtp2go"):
        assert prov in EMAIL_PROVIDER_PRESETS
        res = EmailTransportAdapter.send(prov, "test@example.com", "Subj", "Hello", dry_run=True)
        assert res["ok"] is True and res["dry_run"] is True

    assert is_safe_outbound_url("http://127.0.0.1:5000/admin") is False
    assert is_safe_outbound_url("http://169.254.169.254/latest/meta-data/") is False
    assert is_safe_outbound_url("ftp://example.com/file") is False


def test_fiscal_period_lock_credit_notes_and_reconciliation(app, client):
    csrf = login_as(client, "owner@storyzenic.com", "StoryZenic!2026")
    with app.app_context():
        inv = query_one("SELECT id, total_amount FROM invoices WHERE status <> 'voided' ORDER BY id DESC LIMIT 1")
    # Issue a credit note
    r_cn = client.post(
        "/accounting/api/credit-notes",
        headers={"X-CSRF-Token": csrf},
        json={"invoice_id": inv["id"], "amount_fx": 10.0, "reason": "Scope adjustment credit", "refund_channel": "ar_credit"},
    )
    assert r_cn.status_code == 201
    assert r_cn.get_json()["credit_note"]["credit_note_number"].startswith("CN-")

    # Reconcile a payment with statement_ref + BD PRC reference
    with app.app_context():
        pay = query_one("SELECT id FROM payments ORDER BY id DESC LIMIT 1")
    if pay:
        r_rec = client.post(
            f"/accounting/api/payments/{pay['id']}/reconcile",
            headers={"X-CSRF-Token": csrf},
            json={"statement_ref": "WISE-STMT-2026-001", "prc_reference": "PRC-BD-9910"},
        )
        assert r_rec.status_code == 200
        assert r_rec.get_json()["payment"]["prc_reference"] == "PRC-BD-9910"

    # Close a past fiscal period and verify posting into that closed date is blocked
    r_p = client.post(
        "/accounting/api/periods",
        headers={"X-CSRF-Token": csrf},
        json={"period_key": "FY2024-25", "fiscal_year": "FY2024-25", "start_date": "2024-07-01", "end_date": "2025-06-30", "status": "closed"},
    )
    assert r_p.status_code == 201
    with app.app_context():
        from datetime import date
        from app.blueprints.accounting import post_balanced_journal
        from app.db import db_cursor
        acc1 = query_one("SELECT id FROM accounts WHERE code = '1010'")
        acc2 = query_one("SELECT id FROM accounts WHERE code = '4010'")
        try:
            with db_cursor(commit=True) as cur:
                post_balanced_journal(
                    cur, date(2025, 1, 15), "test", 1, "Blocked closed period",
                    [
                        {"account_id": acc1["id"], "debit_bdt": 100, "credit_bdt": 0},
                        {"account_id": acc2["id"], "debit_bdt": 0, "credit_bdt": 100},
                    ],
                    1,
                )
            raise AssertionError("Expected ValueError when posting to closed fiscal period")
        except ValueError as exc:
            assert "closed" in str(exc).lower()


def test_user_deactivation_revokes_mcp_telegram_slack_calendar_tokens(app, client):
    csrf = login_as(client, "owner@storyzenic.com", "StoryZenic!2026")
    with app.app_context():
        from app.auth import hash_password
        from app.db import db_cursor
        from app.mcp_server import generate_mcp_token
        des = query_one("SELECT id FROM designations WHERE code = 'editor'")
        with db_cursor(commit=True) as cur:
            cur.execute(
                "INSERT INTO users (email, password_hash, full_name, designation_id, status) VALUES ('temp_offboard@storyzenic.com', %s, 'Temp Offboard', %s, 'active') RETURNING id",
                (hash_password("TempPass!2026"), des["id"]),
            )
            uid = cur.fetchone()["id"]
            raw, pref, hsh = generate_mcp_token()
            cur.execute(
                "INSERT INTO mcp_tokens (label, user_id, token_prefix, token_hash, allowed_tools, created_by) VALUES ('OffboardTok', %s, %s, %s, ARRAY['get_production_board'], %s)",
                (uid, pref, hsh, uid),
            )
            cur.execute("INSERT INTO telegram_user_links (user_id, telegram_user_id) VALUES (%s, 'tg_offboard_99')", (uid,))
            cur.execute("INSERT INTO slack_user_links (user_id, slack_user_id) VALUES (%s, 'U_OFFBOARD_99')", (uid,))

    r_deact = client.post(f"/admin/api/users/{uid}/deactivate", headers={"X-CSRF-Token": csrf})
    assert r_deact.status_code == 200
    with app.app_context():
        assert query_one("SELECT is_active FROM mcp_tokens WHERE user_id = %s", (uid,))["is_active"] is False
        assert query_one("SELECT is_active FROM telegram_user_links WHERE user_id = %s", (uid,))["is_active"] is False
        assert query_one("SELECT is_active FROM slack_user_links WHERE user_id = %s", (uid,))["is_active"] is False
