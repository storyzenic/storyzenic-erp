"""Regression tests for Batch 7 final polish (TOTP MFA, Bank PII encryption, Analytics, Live Drive/HubSpot, UI)."""
from __future__ import annotations

import json

from app.adapters import GoogleDriveAdapter, HubSpotAdapter, upsert_connection
from app.analytics_service import compute_bi_analytics
from app.crypto_vault import decrypt_sensitive_field
from app.db import query_one
from app.mfa import totp_code
from tests.conftest import get_csrf_from_html, login_as


def test_totp_mfa_setup_enable_login_challenge_and_disable(app, client):
    csrf_own = login_as(client, "owner@storyzenic.com", "StoryZenic!2026")

    r_setup = client.post("/api/auth/mfa/setup", headers={"X-CSRF-Token": csrf_own}, json={"current_password": "StoryZenic!2026"})
    assert r_setup.status_code == 200
    secret = r_setup.get_json()["secret"]
    assert "otpauth://totp/" in r_setup.get_json()["otpauth_uri"]

    # Wrong code rejected
    assert client.post("/api/auth/mfa/enable", headers={"X-CSRF-Token": csrf_own}, json={"code": "000000"}).status_code == 400

    # Valid code activates 2FA (use step -1 so login can use step 0 and disable step +1 under replay protection)
    import time as _time
    now_ts = int(_time.time())
    valid_code = totp_code(secret, for_time=now_ts - 30)
    r_en = client.post("/api/auth/mfa/enable", headers={"X-CSRF-Token": csrf_own}, json={"code": valid_code})
    assert r_en.status_code == 200 and r_en.get_json()["totp_enabled"] is True

    try:
        # Logging in now redirects to /mfa-verify instead of granting session directly
        client.get("/logout")
        csrf_login = get_csrf_from_html(client.get("/login").get_data(as_text=True))
        r_login = client.post(
            "/login",
            data={"email": "owner@storyzenic.com", "password": "StoryZenic!2026", "csrf_token": csrf_login},
            follow_redirects=False,
        )
        assert r_login.status_code == 302
        assert "/mfa-verify" in r_login.headers["Location"]

        # Unverified session cannot access protected pages
        assert client.get("/admin", follow_redirects=False).status_code == 302

        # Wrong TOTP code rejected 401
        csrf_mfa = get_csrf_from_html(client.get("/mfa-verify").get_data(as_text=True))
        assert client.post("/mfa-verify", data={"code": "000000", "csrf_token": csrf_mfa}).status_code == 401

        # Valid TOTP code (step 0) completes login
        csrf_mfa2 = get_csrf_from_html(client.get("/mfa-verify").get_data(as_text=True))
        r_ok = client.post("/mfa-verify", data={"code": totp_code(secret, for_time=now_ts), "csrf_token": csrf_mfa2}, follow_redirects=False)
        assert r_ok.status_code == 302
        assert r_ok.headers["Location"].endswith("/")

        # Cleanly disable MFA using next step (+1)
        csrf_after = get_csrf_from_html(client.get("/admin").get_data(as_text=True))
        r_dis = client.post(
            "/api/auth/mfa/disable",
            headers={"X-CSRF-Token": csrf_after},
            json={"current_password": "StoryZenic!2026", "code": totp_code(secret, for_time=now_ts + 30)},
        )
        assert r_dis.status_code == 200
    finally:
        from app.db import db_cursor
        with app.app_context():
            with db_cursor(commit=True) as cur:
                cur.execute("UPDATE users SET totp_enabled = FALSE, totp_secret_encrypted = '', totp_pending_secret_encrypted = '', totp_last_used_step = 0 WHERE email = 'owner@storyzenic.com'")
                cur.execute("DELETE FROM login_attempts WHERE ip LIKE 'mfa|%'")


def test_bank_pii_encrypted_at_rest_when_enabled(app, client, monkeypatch):
    monkeypatch.setenv("ENCRYPT_EMPLOYEE_BANK_PII", "1")
    csrf_ed = login_as(client, "editor@storyzenic.com", "Editor!2026")
    raw_acct = "776655443322"

    r_req = client.post(
        "/admin/api/profile/bank-change",
        headers={"X-CSRF-Token": csrf_ed},
        json={"bank_name": "EBL", "bank_account_number": raw_acct, "reason": "Encrypted storage test"},
    )
    assert r_req.status_code == 201
    appr_id = r_req.get_json()["approval_id"]

    csrf_own = login_as(client, "owner@storyzenic.com", "StoryZenic!2026")
    r_app = client.post(f"/admin/api/approvals/{appr_id}/decide", headers={"X-CSRF-Token": csrf_own}, json={"decision": "approved"})
    assert r_app.status_code == 200

    with app.app_context():
        emp = query_one("SELECT bank_account_number FROM employees WHERE work_email = 'editor@storyzenic.com'")
        assert emp["bank_account_number"].startswith("enc:v1:")
        assert raw_acct not in emp["bank_account_number"]
        assert decrypt_sensitive_field(emp["bank_account_number"]) == raw_acct


def test_analytics_and_live_drive_hubspot_dispatchers(app, monkeypatch):
    import app.adapters as adapters_mod

    with app.app_context():
        bi = compute_bi_analytics("30d", "USD")
        forecasts = [x for x in bi["bookings_vs_earned"] if x["kind"] == "forecast"]
        assert len(forecasts) == 3
        for f in forecasts:
            assert f["bookings"] == f["earned"]

        upsert_connection("google_drive", True, False, {}, {"access_token": "ya29.live-test-token"}, None)
        upsert_connection("hubspot", True, False, {"portal_id": "12345"}, {"private_app_token": "pat-live-test-token"}, None)

        def fake_http(url, **kwargs):
            if "googleapis.com/drive" in url:
                return 200, json.dumps({"id": "drv_live_999", "webViewLink": "https://drive.google.com/drive/folders/drv_live_999"}).encode("utf-8")
            if "api.hubapi.com" in url:
                return 200, b'{"status":"COMPLETE"}'
            return 200, b"{}"

        monkeypatch.setattr(adapters_mod, "safe_http_request", fake_http)

        gd = GoogleDriveAdapter.ensure_client_folder("LiveClient", "DocuCut")
        assert gd["simulated"] is False and gd["status"] == "sent"
        assert gd["folder_url"] == "https://drive.google.com/drive/folders/drv_live_999"

        hs = HubSpotAdapter.sync_leads(dry_run=False)
        assert hs["simulated"] is False and hs["status"] == "sent"


def test_new_ui_controls_render_cleanly(client):
    login_as(client, "owner@storyzenic.com", "StoryZenic!2026")

    r_acc = client.get("/accounting")
    assert r_acc.status_code == 200
    assert b"issueCreditNote" in r_acc.data and b"reconcilePayment" in r_acc.data and b"closeFiscalPeriod" in r_acc.data

    r_lv = client.get("/leave-calendar")
    assert r_lv.status_code == 200
    assert b"leave-form" in r_lv.data

    r_adm = client.get("/admin")
    assert r_adm.status_code == 200
    assert b"setupMfa" in r_adm.data and b"deactivateUser" in r_adm.data
