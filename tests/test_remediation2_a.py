"""Round-2 remediation tests for audit area A (R-A-01 .. R-A-24): auth, sessions, MFA, RBAC, crypto, settings."""
from __future__ import annotations

import re
import threading
import uuid
from datetime import datetime, timezone

import pytest
from cryptography.fernet import Fernet

from app import create_app
from app.db import db_cursor, query_all, query_one
from app.mfa import totp_code
from tests.conftest import get_csrf_from_html, login_as

OWNER = ("owner@storyzenic.com", "StoryZenic!2026")
ACCOUNTS = ("accounts@storyzenic.com", "Accounts!2026")
PM = ("pm@storyzenic.com", "PM!2026")
EDITOR = ("editor@storyzenic.com", "Editor!2026")
BD = ("bd@storyzenic.com", "BD!2026")
CLIENT = ("client@creatorhub.example", "Client!2026")
STRONG_KEY = "Zq7LmW2xRt9VbN4dKc6HyPa1JuGe0sFoTi5A"


def _exec(app, sql, params=()):
    with app.app_context():
        with db_cursor(commit=True) as cur:
            cur.execute(sql, params)


def _one(app, sql, params=()):
    with app.app_context():
        return query_one(sql, params)


def _all(app, sql, params=()):
    with app.app_context():
        return query_all(sql, params)


def _uid(app, creds):
    return _one(app, "SELECT id FROM users WHERE email = %s", (creds[0],))["id"]


def _h(csrf):
    return {"X-CSRF-Token": csrf}


def _now() -> int:
    return int(datetime.now(timezone.utc).timestamp())


def _post_login(client, email, password, ip="10.40.0.1"):
    page = client.get("/login", environ_base={"REMOTE_ADDR": ip})
    csrf = get_csrf_from_html(page.get_data(as_text=True))
    return client.post("/login", environ_base={"REMOTE_ADDR": ip}, data={"email": email, "password": password, "csrf_token": csrf})


def _enroll(client, csrf, password):
    r = client.post("/api/auth/mfa/setup", headers=_h(csrf), json={"current_password": password})
    assert r.status_code == 200, r.get_json()
    secret = r.get_json()["secret"]
    r2 = client.post("/api/auth/mfa/enable", headers=_h(csrf), json={"code": totp_code(secret, for_time=_now() - 30)})
    assert r2.status_code == 200, r2.get_json()
    return secret


def _make_stale(client):
    with client.session_transaction() as sess:
        sess["auth_at"] = 0


@pytest.fixture(autouse=True)
def _clean_state(app):
    _exec(app, "DELETE FROM login_attempts")
    yield
    _exec(app, "DELETE FROM login_attempts")
    app.config["DISABLE_IP_RATE_LIMIT"] = True
    _exec(app, "UPDATE users SET totp_enabled = FALSE, totp_secret_encrypted = '', totp_pending_secret_encrypted = '', totp_last_used_step = 0, mfa_enrol_code_hash = '', mfa_enrol_code_expires_at = NULL WHERE totp_enabled OR totp_secret_encrypted <> '' OR mfa_enrol_code_hash <> ''")
    _exec(app, "DELETE FROM mfa_recovery_codes")
    _exec(app, "DELETE FROM notifications WHERE title IN ('Sign-in attempts throttled', 'Two-factor authentication enabled', 'MFA enrolled')")
    _exec(app, "DELETE FROM module_settings WHERE module_key IN ('accounting', 'payroll', 'production', 'portal') OR setting_key = 'followup_sla_days'")


# ---------------------------------------------------------------- R-A-01


def test_r_a_01_every_module_setting_is_classified_and_controls_are_approval_gated(app):
    from app import settings_engine as se

    assert se.unclassified_module_settings() == set()
    assert not (se.FINANCIAL_MODULE_SETTINGS & se.IMMEDIATE_MODULE_SETTINGS)
    for key in (
        ("accounting", "credit_note_approval_threshold_bdt"), ("accounting", "expense_approval_threshold_bdt"),
        ("accounting", "fx_override_tolerance_percent"), ("accounting", "max_fx_variance_percent"),
        ("accounting", "fx_rate_max_change_percent"), ("accounting", "gateway_fee_tolerance_percent"),
        ("accounting", "payment_channels"), ("payroll", "payout_ceiling_blocks"), ("production", "revision_overage_lock"),
    ):
        assert key in se.FINANCIAL_MODULE_SETTINGS, key
    immediate, financial = se.split_financial_settings("accounting", {"quote_prefix": "Q", "expense_approval_threshold_bdt": 5})
    assert immediate == {"quote_prefix": "Q"} and financial == {"expense_approval_threshold_bdt": 5}


def test_r_a_01_threshold_change_needs_a_second_approver_and_applies_after_approval(app):
    from app.settings_engine import get_setting

    accounts = app.test_client()
    csrf_a = login_as(accounts, *ACCOUNTS)
    r = accounts.post(
        "/settings/api/accounting",
        headers=_h(csrf_a),
        json={"expense_approval_threshold_bdt": 400_000, "credit_note_approval_threshold_bdt": 400_000, "quote_prefix": "QQ"},
    )
    assert r.status_code == 202, r.get_json()
    body = r.get_json()
    assert sorted(body["pending_settings"]) == ["credit_note_approval_threshold_bdt", "expense_approval_threshold_bdt"]
    with app.app_context():
        assert get_setting("accounting", "expense_approval_threshold_bdt") == 50000
        assert get_setting("accounting", "quote_prefix") == "QQ"
    assert accounts.post(f"/admin/api/approvals/{body['pending_approval_id']}/decide", headers=_h(csrf_a), json={"decision": "approved"}).status_code == 403

    owner = app.test_client()
    csrf_o = login_as(owner, *OWNER)
    assert owner.post(f"/admin/api/approvals/{body['pending_approval_id']}/decide", headers=_h(csrf_o), json={"decision": "approved"}).status_code == 200
    with app.app_context():
        assert get_setting("accounting", "expense_approval_threshold_bdt") == 400_000


def test_r_a_01_payout_ceiling_and_overage_lock_are_gated(app):
    owner = app.test_client()
    csrf = login_as(owner, *OWNER)
    r = owner.post("/settings/api/payroll", headers=_h(csrf), json={"payout_ceiling_blocks": True})
    assert r.status_code == 202 and r.get_json()["pending_settings"] == ["payout_ceiling_blocks"]
    r = owner.post("/settings/api/production", headers=_h(csrf), json={"revision_overage_lock": False, "sla_warning_percent": 70})
    assert r.status_code == 202 and r.get_json()["pending_settings"] == ["revision_overage_lock"]
    assert owner.post("/settings/api/crm", headers=_h(csrf), json={"followup_sla_days": 4}).status_code == 200


# ---------------------------------------------------------------- R-A-05 / R-A-13


def test_r_a_05_privileged_operations_require_recent_reauth(app):
    owner = app.test_client()
    csrf = login_as(owner, *OWNER)
    editor_id = _uid(app, EDITOR)
    _make_stale(owner)
    for path, body in (
        (f"/admin/api/users/{editor_id}/reset-password", {"temp_password": "Tr4nsient!Pass-77"}),
        (f"/admin/api/users/{editor_id}/reset-mfa", {}),
        (f"/admin/api/users/{editor_id}/deactivate", {}),
        ("/admin/api/access/crm", {"designations": {}}),
        (f"/admin/api/users/{editor_id}/clear-login-throttle", {}),
    ):
        r = owner.post(path, headers=_h(csrf), json=body)
        assert r.status_code == 403 and r.get_json()["reauth_required"] is True, path
    assert _one(app, "SELECT status FROM users WHERE id = %s", (editor_id,))["status"] == "active"

    assert owner.post("/api/auth/reauth", headers=_h(csrf), json={"current_password": "wrong-password-1"}).status_code == 401
    assert owner.post("/api/auth/reauth", headers=_h(csrf), json={"current_password": OWNER[1]}).status_code == 200
    assert owner.post(f"/admin/api/users/{editor_id}/reset-mfa", headers=_h(csrf), json={}).status_code == 200


def test_r_a_05_reauth_requires_totp_for_enrolled_accounts(app):
    c = app.test_client()
    csrf = login_as(c, *ACCOUNTS)
    secret = _enroll(c, csrf, ACCOUNTS[1])
    _make_stale(c)
    r = c.post("/api/auth/reauth", headers=_h(csrf), json={"current_password": ACCOUNTS[1]})
    assert r.status_code == 401
    r = c.post("/api/auth/reauth", headers=_h(csrf), json={"current_password": ACCOUNTS[1], "code": totp_code(secret, for_time=_now())})
    assert r.status_code == 200


def test_r_a_05_bank_and_setting_approvals_need_fresh_reauth(app):
    editor = app.test_client()
    csrf_e = login_as(editor, *EDITOR)
    r = editor.post("/admin/api/profile/bank-change", headers=_h(csrf_e), json={"bank_name": "R-A-05 Bank", "bank_account_number": "55556666"})
    assert r.status_code == 201
    appr = r.get_json()["approval_id"]
    owner = app.test_client()
    csrf_o = login_as(owner, *OWNER)
    _make_stale(owner)
    r = owner.post(f"/admin/api/approvals/{appr}/decide", headers=_h(csrf_o), json={"decision": "rejected"})
    assert r.status_code == 403 and r.get_json()["reauth_required"] is True
    assert owner.post("/api/auth/reauth", headers=_h(csrf_o), json={"current_password": OWNER[1]}).status_code == 200
    assert owner.post(f"/admin/api/approvals/{appr}/decide", headers=_h(csrf_o), json={"decision": "rejected"}).status_code == 200


def test_r_a_05_mfa_reset_issues_one_time_enrolment_code_and_enrolment_needs_password(app):
    pm_id = _uid(app, PM)
    owner = app.test_client()
    csrf_o = login_as(owner, *OWNER)
    r = owner.post(f"/admin/api/users/{pm_id}/reset-mfa", headers=_h(csrf_o), json={})
    assert r.status_code == 200
    code = r.get_json()["enrolment_code"]
    assert re.fullmatch(r"[A-Z2-7]{5}-[A-Z2-7]{5}", code)
    assert _one(app, "SELECT mfa_enrol_code_hash FROM users WHERE id = %s", (pm_id,))["mfa_enrol_code_hash"] not in ("", code)

    pm = app.test_client()
    csrf = login_as(pm, *PM)
    assert pm.post("/api/auth/mfa/setup", headers=_h(csrf), json={}).status_code == 401  # R-A-13: password required
    r = pm.post("/api/auth/mfa/setup", headers=_h(csrf), json={"current_password": PM[1]})
    assert r.status_code == 403 and r.get_json()["enrolment_code_required"] is True
    r = pm.post("/api/auth/mfa/setup", headers=_h(csrf), json={"current_password": PM[1], "enrolment_code": "AAAAA-AAAAA"})
    assert r.status_code == 403
    r = pm.post("/api/auth/mfa/setup", headers=_h(csrf), json={"current_password": PM[1], "enrolment_code": code.lower()})
    assert r.status_code == 200
    secret = r.get_json()["secret"]
    r = pm.post("/api/auth/mfa/enable", headers=_h(csrf), json={"code": totp_code(secret, for_time=_now() - 30)})
    assert r.status_code == 200
    row = _one(app, "SELECT mfa_enrol_code_hash, totp_enabled FROM users WHERE id = %s", (pm_id,))
    assert row["mfa_enrol_code_hash"] == "" and row["totp_enabled"] is True
    assert _one(app, "SELECT id FROM notifications WHERE user_id = %s AND title = 'Two-factor authentication enabled'", (pm_id,)) is not None
    assert _one(app, "SELECT id FROM notifications WHERE role_code = 'owner' AND title = 'MFA enrolled' AND body LIKE %s", (f"{PM[0]}%",)) is not None


def test_r_a_05_expired_enrolment_code_is_rejected(app):
    pm_id = _uid(app, PM)
    owner = app.test_client()
    csrf_o = login_as(owner, *OWNER)
    code = owner.post(f"/admin/api/users/{pm_id}/reset-mfa", headers=_h(csrf_o), json={}).get_json()["enrolment_code"]
    _exec(app, "UPDATE users SET mfa_enrol_code_expires_at = NOW() - INTERVAL '1 minute' WHERE id = %s", (pm_id,))
    pm = app.test_client()
    csrf = login_as(pm, *PM)
    r = pm.post("/api/auth/mfa/setup", headers=_h(csrf), json={"current_password": PM[1], "enrolment_code": code})
    assert r.status_code == 403


# ---------------------------------------------------------------- R-A-06 / R-A-10 / R-A-12


def _fill_account_bucket(app, email, n=15):
    with app.app_context():
        with db_cursor(commit=True) as cur:
            for _ in range(n):
                cur.execute("INSERT INTO login_attempts (ip) VALUES (%s)", (f"acct|{email}",))


def test_r_a_06_account_bucket_does_not_lock_out_mfa_protected_accounts(app):
    c = app.test_client()
    csrf = login_as(c, *ACCOUNTS)
    _enroll(c, csrf, ACCOUNTS[1])
    app.config["DISABLE_IP_RATE_LIMIT"] = False
    _fill_account_bucket(app, ACCOUNTS[0])
    fresh = app.test_client()
    r = _post_login(fresh, *ACCOUNTS, ip="10.41.0.1")
    assert r.status_code == 302 and r.headers["Location"].endswith("/mfa-verify")
    wrong = _post_login(app.test_client(), ACCOUNTS[0], "not-the-password", ip="10.41.0.2")
    assert wrong.status_code == 401
    assert _one(app, "SELECT COUNT(*) AS c FROM login_attempts WHERE ip = %s", (f"acct|{ACCOUNTS[0]}",))["c"] == 15


def test_r_a_06_account_bucket_still_blocks_non_mfa_untrusted_clients_without_recording_hits(app):
    app.config["DISABLE_IP_RATE_LIMIT"] = False
    _fill_account_bucket(app, EDITOR[0])
    for _ in range(3):
        assert _post_login(app.test_client(), *EDITOR, ip="10.41.1.1").status_code == 401
    assert _one(app, "SELECT COUNT(*) AS c FROM login_attempts WHERE ip = %s", (f"acct|{EDITOR[0]}",))["c"] == 15
    assert _one(app, "SELECT COUNT(*) AS c FROM login_attempts WHERE ip = '10.41.1.1'")["c"] == 3


def test_r_a_06_owner_can_clear_login_throttle(app):
    app.config["DISABLE_IP_RATE_LIMIT"] = False
    _fill_account_bucket(app, EDITOR[0])
    editor_id = _uid(app, EDITOR)
    _exec(app, "INSERT INTO login_attempts (ip) VALUES (%s), (%s), (%s)", (f"reauth|{editor_id}", f"mfa|{editor_id}", f"10.9.9.9|{EDITOR[0]}"))
    assert _post_login(app.test_client(), *EDITOR, ip="10.41.2.1").status_code == 401
    owner = app.test_client()
    csrf = login_as(owner, *OWNER)
    assert app.test_client().post(f"/admin/api/users/{editor_id}/clear-login-throttle", headers=_h("x"), json={}).status_code in (401, 403)
    r = owner.post(f"/admin/api/users/{editor_id}/clear-login-throttle", headers=_h(csrf), json={})
    assert r.status_code == 200 and r.get_json()["rows_cleared"] >= 18
    assert _post_login(app.test_client(), *EDITOR, ip="10.41.2.2").status_code == 302
    assert owner.post("/admin/api/users/99999999/clear-login-throttle", headers=_h(csrf), json={}).status_code == 404


def test_r_a_10_reservations_are_atomic_under_concurrency(app):
    from app.auth import _reserve_attempt

    results: list[bool] = []
    barrier = threading.Barrier(8)

    def worker():
        with app.app_context():
            barrier.wait()
            blocked, _ = _reserve_attempt("r-a-10|race", 3)
            results.append(blocked)

    threads = [threading.Thread(target=worker) for _ in range(8)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert results.count(False) == 3 and results.count(True) == 5


def test_r_a_10_ipv6_addresses_in_one_prefix_share_the_login_buckets(app):
    from app.auth import IP_MAX_ATTEMPTS

    app.config["DISABLE_IP_RATE_LIMIT"] = False
    for i in range(IP_MAX_ATTEMPTS + 3):
        _post_login(app.test_client(), f"nobody{i}@example.com", "x", ip=f"2001:db8:1:2::{i + 1:x}")
    assert _one(app, "SELECT COUNT(*) AS c FROM login_attempts WHERE ip = '2001:db8:1:2::/64'")["c"] == IP_MAX_ATTEMPTS
    assert _one(app, "SELECT COUNT(*) AS c FROM login_attempts WHERE ip LIKE '2001:%%' AND ip NOT LIKE '2001:db8:1:2::/64%%'")["c"] == 0


def test_r_a_12_trusted_device_cookie_is_bound_to_session_version(app):
    app.config["DISABLE_IP_RATE_LIMIT"] = False
    c = app.test_client()
    login_as(c, *OWNER)
    assert c.get_cookie("sz_trusted") is not None
    c.get("/logout")
    _fill_account_bucket(app, OWNER[0])
    assert _post_login(c, *OWNER, ip="10.42.0.1").status_code == 302
    c.get("/logout")
    owner_id = _uid(app, OWNER)
    _exec(app, "UPDATE users SET session_version = session_version + 1 WHERE id = %s", (owner_id,))
    try:
        assert _post_login(c, *OWNER, ip="10.42.0.2").status_code == 401
    finally:
        _exec(app, "UPDATE users SET session_version = GREATEST(session_version - 1, 1) WHERE id = %s", (owner_id,))


# ---------------------------------------------------------------- R-A-08 / R-A-09


def test_r_a_08_admin_approve_does_not_override_the_entity_modules_approve_right(app):
    entity_id = 900000 + uuid.uuid4().int % 90000
    pm_id = _uid(app, PM)
    with app.app_context():
        with db_cursor(commit=True) as cur:
            cur.execute(
                "INSERT INTO approvals (entity_type, entity_id, action_type, payload_json, creator_id) VALUES ('retainer_adjustment', %s, 'adjust', '{}', %s) RETURNING id",
                (entity_id, pm_id),
            )
            appr = cur.fetchone()["id"]
    accounts = app.test_client()
    csrf = login_as(accounts, *ACCOUNTS)
    r = accounts.post(f"/admin/api/approvals/{appr}/decide", headers=_h(csrf), json={"decision": "approved"})
    assert r.status_code == 403 and "clients.approve" in r.get_json()["error"]
    owner = app.test_client()
    csrf_o = login_as(owner, *OWNER)
    r = owner.post(f"/admin/api/approvals/{appr}/decide", headers=_h(csrf_o), json={"decision": "rejected"})
    assert r.status_code == 200


def test_r_a_09_live_mode_password_check_uses_the_reauth_throttle(app):
    owner = app.test_client()
    csrf = login_as(owner, *OWNER)
    url = "/integrations/api/connections/vercel"
    body = {"is_enabled": True, "sandbox_mode": False, "secrets": {"deploy_hook_url": "https://api.vercel.com/v1/integrations/deploy/x"}}
    _exec(app, "UPDATE integration_connections SET sandbox_mode = TRUE WHERE provider = 'vercel'")
    codes = [owner.post(url, headers=_h(csrf), json={**body, "confirm_password": f"wrong-guess-{i}"}).status_code for i in range(7)]
    assert codes[:5] == [403] * 5 and codes[5:] == [429, 429]
    assert owner.post(url, headers=_h(csrf), json={**body, "confirm_password": OWNER[1]}).status_code == 429


# ---------------------------------------------------------------- R-A-11


def test_r_a_11_failure_throttle_evicts_lru_and_buckets_ipv6():
    from app.throttle import FailureThrottle

    t = FailureThrottle(max_failures=2, window_seconds=60, max_keys=3)
    t.record_failure("2001:db8::1")
    t.record_failure("2001:db8::ffff")
    assert t.blocked("2001:db8::abcd")
    for key in ("a", "b"):
        t.record_failure(key)
    t.record_failure("2001:db8::2")  # touch -> most recently used
    t.record_failure("c")  # evicts the least recently used key ("a"), not the blocked IPv6 prefix
    assert t.blocked("2001:db8::7")
    assert not t.blocked("a")
    t.reset()
    assert not t.blocked("2001:db8::1")


# ---------------------------------------------------------------- R-A-14


def test_r_a_14_encryption_prefix_is_reserved_and_decrypt_failures_raise_when_strict(monkeypatch):
    from app import crypto_vault as cv

    with pytest.raises(cv.SensitiveFieldError):
        cv.encrypt_sensitive_field("enc:v1:forged")
    with pytest.raises(cv.SensitiveFieldError):
        cv.decrypt_sensitive_field("enc:v1:junk", strict=True)
    assert cv.decrypt_sensitive_field("enc:v1:junk") == ""
    token = cv.encrypt_sensitive_field("1234567890", force=True)
    assert cv.decrypt_sensitive_field(token, strict=True) == "1234567890"


def test_r_a_14_bank_change_payload_is_validated(app):
    c = app.test_client()
    csrf = login_as(c, *EDITOR)
    h = _h(csrf)
    url = "/admin/api/profile/bank-change"
    assert c.post(url, headers=h, json={"bank_account_number": "enc:v1:abcd"}).status_code == 400
    assert c.post(url, headers=h, json={"bank_account_number": {"x": 1}}).status_code == 400
    assert c.post(url, headers=h, json={"bank_name": ["a"]}).status_code == 400
    assert c.post(url, headers=h, json={"bank_name": "B" * 101}).status_code == 400
    assert c.post(url, headers=h, json={"bank_name": "Bank", "reason": "R" * 501}).status_code == 400
    assert c.post(url, headers=h, json={}).status_code == 400
    assert c.post(url, headers=h, json={"bank_name": "Bank", "reason": 5}).status_code == 400


def test_r_a_14_undecryptable_ciphertext_never_overwrites_the_stored_bank_number(app):
    emp = _one(app, "SELECT id, bank_account_number FROM employees WHERE work_email = %s", (EDITOR[0],))
    editor_id = _uid(app, EDITOR)
    _exec(app, "UPDATE employees SET bank_account_number = 'REAL-ACCT-1' WHERE id = %s", (emp["id"],))
    with app.app_context():
        with db_cursor(commit=True) as cur:
            cur.execute("UPDATE approvals SET status = 'rejected' WHERE entity_type = 'employee_bank' AND entity_id = %s AND status = 'pending'", (emp["id"],))
            cur.execute(
                "INSERT INTO approvals (entity_type, entity_id, action_type, payload_json, creator_id) VALUES ('employee_bank', %s, 'bank_detail_update', %s::jsonb, %s) RETURNING id",
                (emp["id"], '{"bank_account_number": "enc:v1:rotated-out-junk", "bank_name": "Junk Bank"}', editor_id),
            )
            appr = cur.fetchone()["id"]
    owner = app.test_client()
    csrf = login_as(owner, *OWNER)
    try:
        r = owner.post(f"/admin/api/approvals/{appr}/decide", headers=_h(csrf), json={"decision": "approved"})
        assert r.status_code == 400
        row = _one(app, "SELECT bank_account_number, bank_name FROM employees WHERE id = %s", (emp["id"],))
        assert row["bank_account_number"] == "REAL-ACCT-1" and row["bank_name"] != "Junk Bank"
        assert _one(app, "SELECT status FROM approvals WHERE id = %s", (appr,))["status"] == "pending"
    finally:
        _exec(app, "UPDATE approvals SET status = 'rejected' WHERE id = %s", (appr,))
        _exec(app, "UPDATE employees SET bank_account_number = %s WHERE id = %s", (emp["bank_account_number"], emp["id"]))


def test_r_a_14_empty_values_do_not_blank_existing_bank_data(app):
    emp = _one(app, "SELECT id, bank_account_number FROM employees WHERE work_email = %s", (EDITOR[0],))
    _exec(app, "UPDATE employees SET bank_account_number = 'KEEP-ME-9' WHERE id = %s", (emp["id"],))
    editor = app.test_client()
    csrf_e = login_as(editor, *EDITOR)
    r = editor.post("/admin/api/profile/bank-change", headers=_h(csrf_e), json={"bank_name": "Only Name Bank", "bank_account_number": ""})
    assert r.status_code == 201
    owner = app.test_client()
    csrf_o = login_as(owner, *OWNER)
    try:
        assert owner.post(f"/admin/api/approvals/{r.get_json()['approval_id']}/decide", headers=_h(csrf_o), json={"decision": "approved"}).status_code == 200
        row = _one(app, "SELECT bank_account_number, bank_name FROM employees WHERE id = %s", (emp["id"],))
        assert row["bank_account_number"] == "KEEP-ME-9" and row["bank_name"] == "Only Name Bank"
    finally:
        _exec(app, "UPDATE employees SET bank_account_number = %s WHERE id = %s", (emp["bank_account_number"], emp["id"]))


# ---------------------------------------------------------------- R-A-15


def test_r_a_15_passphrase_entropy_rejects_short_alphabets_and_repetition():
    from app.crypto_vault import passphrase_has_enough_entropy as ok
    from app.crypto_vault import vault_key_is_strong

    assert not ok("abcdefghij" * 4)
    assert not ok("a1b2c3d4e5" * 4)
    assert not ok("x" * 40)
    assert not ok("short-but-diverse-key")
    assert ok(STRONG_KEY)
    assert vault_key_is_strong(Fernet.generate_key().decode())
    assert not vault_key_is_strong("e" * 40)


def test_r_a_15_per_deployment_salt_keeps_legacy_ciphertexts_readable_until_dropped(monkeypatch):
    from app import crypto_vault as cv

    monkeypatch.setenv("INTEGRATION_ENCRYPTION_KEY", STRONG_KEY)
    monkeypatch.delenv("INTEGRATION_ENCRYPTION_PREVIOUS_KEYS", raising=False)
    monkeypatch.delenv("INTEGRATION_ENCRYPTION_SALT", raising=False)
    monkeypatch.delenv("INTEGRATION_ENCRYPTION_DROP_LEGACY", raising=False)
    unsalted = cv.encrypt_credentials({"k": "v1"}, purpose=cv.PURPOSE_TOTP)
    legacy = Fernet(cv._legacy_key(STRONG_KEY)).encrypt(b'{"k":"old"}').decode()

    monkeypatch.setenv("INTEGRATION_ENCRYPTION_SALT", "per-deployment-random-salt-9f3b2c71")
    assert cv._base_key(STRONG_KEY, b"per-deployment-random-salt-9f3b2c71") != cv._base_key(STRONG_KEY)
    salted = cv.encrypt_credentials({"k": "v2"}, purpose=cv.PURPOSE_TOTP)
    assert cv.decrypt_credentials(salted, purpose=cv.PURPOSE_TOTP) == {"k": "v2"}
    assert cv.decrypt_credentials(unsalted, purpose=cv.PURPOSE_TOTP) == {"k": "v1"}
    assert cv.decrypt_credentials(legacy, purpose=cv.PURPOSE_TOTP) == {"k": "old"}

    monkeypatch.setenv("INTEGRATION_ENCRYPTION_DROP_LEGACY", "1")
    assert cv.decrypt_credentials(salted, purpose=cv.PURPOSE_TOTP) == {"k": "v2"}
    assert cv.decrypt_credentials(unsalted, purpose=cv.PURPOSE_TOTP) == {}
    assert cv.decrypt_credentials(legacy, purpose=cv.PURPOSE_TOTP) == {}


def test_r_a_15_reencrypt_script_moves_rows_onto_the_primary_key(app, test_db_url, monkeypatch):
    import psycopg
    from psycopg.rows import dict_row

    from app import crypto_vault as cv
    from scripts.reencrypt_vault import process

    old_key = "Vb3NdKc8HyPq1JuGe5sFoTi2AzXw7LmW9xRt"
    monkeypatch.setenv("INTEGRATION_ENCRYPTION_KEY", old_key)
    monkeypatch.delenv("INTEGRATION_ENCRYPTION_PREVIOUS_KEYS", raising=False)
    monkeypatch.delenv("INTEGRATION_ENCRYPTION_SALT", raising=False)
    monkeypatch.delenv("INTEGRATION_ENCRYPTION_DROP_LEGACY", raising=False)
    token = cv.encrypt_credentials({"secret": "S3CR3T"}, purpose=cv.PURPOSE_TOTP)
    uid = _uid(app, EDITOR)
    _exec(app, "UPDATE users SET totp_pending_secret_encrypted = %s WHERE id = %s", (token, uid))
    monkeypatch.setenv("INTEGRATION_ENCRYPTION_KEY", STRONG_KEY)
    monkeypatch.setenv("INTEGRATION_ENCRYPTION_PREVIOUS_KEYS", old_key)
    with psycopg.connect(test_db_url, row_factory=dict_row) as conn:
        dry = process(conn, apply=False)["users.totp_pending_secret_encrypted"]
        assert dry["fallback"] >= 1 and dry["rewritten"] == 0
        done = process(conn, apply=True)["users.totp_pending_secret_encrypted"]
        conn.commit()
        assert done["rewritten"] >= 1
    stored = _one(app, "SELECT totp_pending_secret_encrypted AS t FROM users WHERE id = %s", (uid,))["t"]
    monkeypatch.delenv("INTEGRATION_ENCRYPTION_PREVIOUS_KEYS")
    # R3-A-05: rotation binds the blob to the row's user id instead of keeping an unbound secret.
    assert cv.decrypt_credentials(stored, purpose=cv.PURPOSE_TOTP) == {"secret": "S3CR3T", "uid": str(uid)}


def test_r_a_15_totp_secret_is_bound_to_its_user(app):
    from app import crypto_vault as cv
    from app.auth import _totp_secret

    with app.app_context():
        blob = cv.encrypt_credentials({"secret": "JBSWY3DPEHPK3PXP", "uid": 42}, purpose=cv.PURPOSE_TOTP)
        assert _totp_secret(42, blob) == "JBSWY3DPEHPK3PXP"
        assert _totp_secret(43, blob) == ""
        legacy_blob = cv.encrypt_credentials({"secret": "JBSWY3DPEHPK3PXP"}, purpose=cv.PURPOSE_TOTP)
        assert _totp_secret(43, legacy_blob) == "JBSWY3DPEHPK3PXP"


# ---------------------------------------------------------------- R-A-16


def test_r_a_16_secret_key_entropy_is_checked_at_boot_and_in_preflight(test_db_url, monkeypatch):
    from scripts.preflight_env import check_environment

    for k, v in {
        "SECRET_KEY": STRONG_KEY, "INTEGRATION_ENCRYPTION_KEY": "Vb3NdKc8HyPq1JuGe5sFoTi2AzXw7LmW9xRt", "DEVICE_PUSH_SHARED_SALT": "d" * 20,
        "APP_BASE_URL": "https://app.example.test", "PUBLIC_SITE_URL": "https://www.example.test", "ALLOW_INSECURE_DEV": "0", "DATABASE_URL": test_db_url,
    }.items():
        monkeypatch.setenv(k, v)
    monkeypatch.delenv("FLASK_ENV", raising=False)
    monkeypatch.setenv("SECRET_KEY", "a" * 32)
    with pytest.raises(RuntimeError, match="entropy"):
        create_app({"DATABASE_URL": test_db_url})
    monkeypatch.setenv("SECRET_KEY", STRONG_KEY)
    monkeypatch.setenv("INTEGRATION_ENCRYPTION_KEY", "e" * 40)
    with pytest.raises(RuntimeError, match="INTEGRATION_ENCRYPTION_KEY"):
        create_app({"DATABASE_URL": test_db_url})

    good = {
        "POSTGRES_USER": "storyzenic", "POSTGRES_PASSWORD": "Owner-Pass_0123456789", "APP_DB_PASSWORD": "App-Pass_0123456789x",
        "SECRET_KEY": STRONG_KEY, "INTEGRATION_ENCRYPTION_KEY": "Vb3NdKc8HyPq1JuGe5sFoTi2AzXw7LmW9xRt", "DEVICE_PUSH_SHARED_SALT": "d" * 20,
        "APP_BASE_URL": "https://app.example.test", "PUBLIC_SITE_URL": "https://www.example.test",
    }
    assert check_environment(good) == []
    assert any("SECRET_KEY" in p and "entropy" in p for p in check_environment({**good, "SECRET_KEY": "a" * 40}))
    assert any("INTEGRATION_ENCRYPTION_KEY" in p and "entropy" in p for p in check_environment({**good, "INTEGRATION_ENCRYPTION_KEY": "e" * 40}))


def test_r_a_16_recovery_codes_survive_secret_key_rotation_with_a_dedicated_pepper_and_legacy_hashes_still_work(app, monkeypatch):
    from app import auth

    monkeypatch.setenv("MFA_RECOVERY_PEPPER", "dedicated-recovery-pepper-7f21c9a0b3d4")
    uid = _uid(app, PM)
    with app.app_context():
        with db_cursor(commit=True) as cur:
            codes = auth.generate_recovery_codes(cur, uid)
        raw = codes[0].replace("-", "")
        original_key = app.config["SECRET_KEY"]
        app.config["SECRET_KEY"] = "rotated-secret-key-" + original_key
        try:
            assert auth._consume_recovery_code(uid, raw) is True
            assert auth._consume_recovery_code(uid, raw) is False
        finally:
            app.config["SECRET_KEY"] = original_key
        monkeypatch.delenv("MFA_RECOVERY_PEPPER")
        legacy_code = "ABCDEABCDE"
        with db_cursor(commit=True) as cur:
            cur.execute("INSERT INTO mfa_recovery_codes (user_id, code_hash) VALUES (%s, %s)", (uid, auth._legacy_recovery_hash(uid, legacy_code)))
        assert auth._consume_recovery_code(uid, "ABCDE-ABCDE") is True


# ---------------------------------------------------------------- R-A-17


def test_r_a_17_external_link_validator_rejects_numeric_host_shorthand_and_plain_http():
    from app.utils import is_valid_external_link as ok

    for bad in (
        "https://127.1/", "https://0177.0.0.1/", "https://0x7f.0.0.1/", "https://10.1/", "https://2130706433/", "https://1.2.3.4.5/",
        "http://drive.google.com/x", "https://localhost/", "https://a_b.example.com/", "https://foo.123/", "ftp://example.com/x",
    ):
        assert not ok(bad), bad
    for good in ("https://drive.google.com/x", "https://8.8.8.8/x", "https://xn--bcher-kva.example/x", "https://example.com./a"):
        assert ok(good), good


# ---------------------------------------------------------------- R-A-18


def _client_context(app):
    with app.app_context():
        user = query_one("SELECT id, client_id FROM users WHERE email = %s", (CLIENT[0],))
        return user["client_id"]


def test_r_a_18_clients_do_not_see_draft_invoices(app):
    client_id = _client_context(app)
    number = f"R-A-18-{uuid.uuid4().hex[:6]}"
    with app.app_context():
        with db_cursor(commit=True) as cur:
            cur.execute(
                """
                INSERT INTO invoices (invoice_number, client_id, milestone_type, currency, total_amount, fx_rate_to_bdt, total_bdt_invoice_date, issue_date, due_date, status)
                VALUES (%s, %s, 'retainer', 'BDT', 1000.00, 1.0000, 1000.00, CURRENT_DATE, CURRENT_DATE + 7, 'draft') RETURNING id
                """,
                (number, client_id),
            )
            inv_id = cur.fetchone()["id"]
    issued = _one(app, "SELECT id, invoice_number FROM invoices WHERE client_id = %s AND status IN ('sent', 'partial', 'paid') ORDER BY id LIMIT 1", (client_id,))
    c = app.test_client()
    login_as(c, *CLIENT)
    portal = c.get("/portal").get_data(as_text=True)
    assert number not in portal
    assert c.get(f"/print/invoice/{inv_id}").status_code in (403, 404)
    assert c.get(f"/pdf/invoice/{inv_id}.pdf").status_code in (403, 404)
    if issued:
        assert issued["invoice_number"] in portal
        assert c.get(f"/print/invoice/{issued['id']}").status_code == 200
    from app.blueprints.enterprise import CLIENT_VISIBLE_INVOICE_STATUSES

    assert "draft" not in CLIENT_VISIBLE_INVOICE_STATUSES and "voided" not in CLIENT_VISIBLE_INVOICE_STATUSES


# ---------------------------------------------------------------- R-A-04 / R-A-19


@pytest.fixture()
def foreign_lead(app):
    owner_id = _uid(app, ACCOUNTS)
    with app.app_context():
        with db_cursor(commit=True) as cur:
            cur.execute("INSERT INTO leads (lead_name, brand_name, owner_id) VALUES ('R-A-04 Secret Lead', 'RA04Brand', %s) RETURNING id", (owner_id,))
            lead_id = cur.fetchone()["id"]
            cur.execute("INSERT INTO leads (lead_name, brand_name, owner_id) VALUES ('R-A-04 Shared Lead', 'RA04Shared', NULL) RETURNING id")
            shared_id = cur.fetchone()["id"]
    yield {"foreign": lead_id, "shared": shared_id}
    with app.app_context():
        with db_cursor(commit=True) as cur:
            cur.execute("DELETE FROM chatter_messages WHERE entity_type = 'lead' AND entity_id = ANY(%s)", ([lead_id, shared_id],))
            cur.execute("DELETE FROM scheduled_activities WHERE entity_type = 'lead' AND entity_id = ANY(%s)", ([lead_id, shared_id],))
            cur.execute("DELETE FROM custom_field_values WHERE entity_type = 'lead' AND entity_id = ANY(%s)", ([lead_id, shared_id],))
            cur.execute("DELETE FROM leads WHERE id = ANY(%s)", ([lead_id, shared_id],))


def test_r_a_04_bd_cannot_reach_other_users_leads_through_chatter_search_or_custom_fields(app, foreign_lead):
    bd = app.test_client()
    csrf = login_as(bd, *BD)
    h = _h(csrf)
    lid, sid = foreign_lead["foreign"], foreign_lead["shared"]
    assert bd.get(f"/api/chatter/lead/{lid}").status_code == 403
    assert bd.post(f"/api/chatter/lead/{lid}/message", headers=h, json={"body": "snoop"}).status_code == 403
    assert bd.post(f"/api/chatter/lead/{lid}/activity", headers=h, json={"summary": "snoop"}).status_code == 403
    assert bd.get(f"/settings/api/custom-fields/lead/{lid}").status_code == 403
    assert bd.post(f"/settings/api/custom-fields/lead/{lid}", headers=h, json={"values": {}}).status_code == 403
    assert bd.get(f"/api/chatter/lead/{sid}").status_code == 200
    assert bd.post(f"/api/chatter/lead/{sid}/message", headers=h, json={"body": "ok"}).status_code == 201
    labels = " ".join(r["label"] for r in bd.get("/api/command/search?q=RA04").get_json()["results"])
    assert "RA04Shared" in labels and "RA04Brand" not in labels

    acc = app.test_client()
    login_as(acc, *ACCOUNTS)
    assert acc.get(f"/api/chatter/lead/{lid}").status_code == 403  # accounts has no crm.view in the seed matrix
    owner = app.test_client()
    login_as(owner, *OWNER)
    assert owner.get(f"/api/chatter/lead/{lid}").status_code == 200
    labels = " ".join(r["label"] for r in owner.get("/api/command/search?q=RA04").get_json()["results"])
    assert "RA04Brand" in labels


def test_r_a_04_custom_field_search_is_lead_scoped_for_bd(app, foreign_lead):
    _exec(app, "DELETE FROM custom_field_definitions WHERE field_key = 'ra04_note'")
    with app.app_context():
        with db_cursor(commit=True) as cur:
            cur.execute(
                "INSERT INTO custom_field_definitions (entity_type, field_key, label, field_type) VALUES ('lead', 'ra04_note', 'RA04 Note', 'text')"
            )
            for lead_id in foreign_lead.values():
                cur.execute(
                    "INSERT INTO custom_field_values (entity_type, entity_id, field_key, value_text) VALUES ('lead', %s, 'ra04_note', %s)",
                    (lead_id, f"zz-ra04-marker-{lead_id}"),
                )
    try:
        bd = app.test_client()
        login_as(bd, *BD)
        hits = " ".join(r["label"] for r in bd.get("/api/command/search?q=zz-ra04-marker").get_json()["results"])
        assert f"#{foreign_lead['shared']} " in hits and f"#{foreign_lead['foreign']} " not in hits
    finally:
        _exec(app, "DELETE FROM custom_field_values WHERE field_key = 'ra04_note'")
        _exec(app, "DELETE FROM custom_field_definitions WHERE field_key = 'ra04_note'")


def test_r_a_04_editor_cannot_reach_other_editors_deliverables_via_chatter(app):
    with app.app_context():
        proj = query_one("SELECT id, client_id FROM projects ORDER BY id LIMIT 1")
        emp = query_one("SELECT id FROM employees WHERE work_email = %s", (EDITOR[0],))
        ids = {}
        with db_cursor(commit=True) as cur:
            for key, editor in (("mine", emp["id"]), ("other", None)):
                cur.execute(
                    "INSERT INTO deliverables (project_id, client_id, title, stage, sla_hours, due_at, sla_status, assigned_editor_id) VALUES (%s, %s, %s, 'rough_cut', 48, NOW() + INTERVAL '1 day', 'on_track', %s) RETURNING id",
                    (proj["id"], proj["client_id"], f"R-A-04 {key}", editor),
                )
                ids[key] = cur.fetchone()["id"]
    try:
        ed = app.test_client()
        csrf = login_as(ed, *EDITOR)
        assert ed.get(f"/api/chatter/deliverable/{ids['mine']}").status_code == 200
        assert ed.get(f"/api/chatter/deliverable/{ids['other']}").status_code == 403
        assert ed.post(f"/api/chatter/deliverable/{ids['other']}/message", headers=_h(csrf), json={"body": "x"}).status_code == 403
        assert ed.post(f"/api/chatter/deliverable/{ids['mine']}/message", headers=_h(csrf), json={"body": "x"}).status_code == 201
        pm = app.test_client()
        login_as(pm, *PM)
        assert pm.get(f"/api/chatter/deliverable/{ids['other']}").status_code == 200
    finally:
        with app.app_context():
            with db_cursor(commit=True) as cur:
                cur.execute("DELETE FROM chatter_messages WHERE entity_type = 'deliverable' AND entity_id = ANY(%s)", (list(ids.values()),))
                cur.execute("DELETE FROM deliverables WHERE id = ANY(%s)", (list(ids.values()),))


def test_r_a_19_dashboard_activities_are_module_and_scope_filtered(app, foreign_lead, monkeypatch):
    import app.blueprints.core as core_mod

    with app.app_context():
        with db_cursor(commit=True) as cur:
            cur.execute("INSERT INTO scheduled_activities (entity_type, entity_id, activity_type, summary, due_date, assigned_to) VALUES ('lead', %s, 'call', 'RA19 foreign lead call', CURRENT_DATE, NULL)", (foreign_lead["foreign"],))
            cur.execute("INSERT INTO scheduled_activities (entity_type, entity_id, activity_type, summary, due_date, assigned_to) VALUES ('invoice', 1, 'call', 'RA19 invoice call', CURRENT_DATE, NULL)")
    captured: dict = {}
    monkeypatch.setattr(core_mod, "render_template", lambda tpl, **kw: captured.update(kw) or "ok")
    try:
        for creds, expect in ((EDITOR, set()), (BD, set()), (OWNER, {"RA19 foreign lead call", "RA19 invoice call"})):
            captured.clear()
            c = app.test_client()
            _post_login(c, *creds)
            assert c.get("/").status_code == 200
            summaries = {a["summary"] for a in captured["my_activities"]} & {"RA19 foreign lead call", "RA19 invoice call"}
            assert summaries == expect, (creds[0], summaries)
    finally:
        _exec(app, "DELETE FROM scheduled_activities WHERE summary LIKE 'RA19 %%'")


# ---------------------------------------------------------------- R-A-20 / R-A-23


def test_r_a_20_settings_hub_follows_the_access_matrix(app, monkeypatch):
    import app.blueprints.settings_hub as hub

    captured: dict = {}
    monkeypatch.setattr(hub, "render_template", lambda tpl, **kw: captured.update(kw) or "ok")
    pm = app.test_client()
    login_as(pm, *PM)
    assert pm.get("/settings").status_code == 200
    assert captured["recent_audit"] == [] and "accounting" not in captured["module_configs"] and "clients" in captured["module_configs"]
    owner = app.test_client()
    login_as(owner, *OWNER)
    owner.get("/settings")
    assert captured["recent_audit"] and "accounting" in captured["module_configs"]
    monkeypatch.undo()
    assert pm.get("/settings/api/accounting").status_code == 403
    assert pm.get("/settings/api/clients").status_code == 200
    ed = app.test_client()
    login_as(ed, *EDITOR)
    assert ed.get("/settings").status_code == 403
    assert ed.post("/settings/api/custom-fields", headers=_h(_csrf(ed)), json={"entity_type": "lead", "label": "x"}).status_code == 403

    _exec(app, "UPDATE access_rules SET can_create = FALSE WHERE module_key = 'admin' AND designation_id = (SELECT id FROM designations WHERE code = 'pm')")
    try:
        pm2 = app.test_client()
        csrf = login_as(pm2, *PM)
        assert pm2.post("/settings/api/custom-fields", headers=_h(csrf), json={"entity_type": "lead", "label": "RA20 Field"}).status_code == 403
    finally:
        _exec(app, "UPDATE access_rules SET can_create = TRUE WHERE module_key = 'admin' AND designation_id = (SELECT id FROM designations WHERE code = 'pm')")


def _csrf(client):
    return get_csrf_from_html(client.get("/").get_data(as_text=True))


def test_r_a_20_dead_portal_settings_are_enforced(app):
    client_id = _client_context(app)
    with app.app_context():
        proj = query_one("SELECT id FROM projects WHERE client_id = %s ORDER BY id LIMIT 1", (client_id,))
    owner = app.test_client()
    csrf_o = login_as(owner, *OWNER)
    assert owner.post("/settings/api/portal", headers=_h(csrf_o), json={"allow_brief_submissions": False}).status_code == 200
    c = app.test_client()
    csrf = login_as(c, *CLIENT)
    r = c.post("/portal/api/briefs", headers=_h(csrf), json={"project_id": proj["id"], "title": "T", "raw_footage_url": "https://drive.google.com/x"})
    assert r.status_code == 403
    assert owner.post("/settings/api/portal", headers=_h(csrf_o), json={"hide_editor_names_default": False}).status_code == 200
    r = owner.post("/clients/api/clients", headers=_h(csrf_o), json={"company_name": f"RA20 Co {uuid.uuid4().hex[:5]}"})
    assert r.status_code == 201 and r.get_json()["client"]["hide_editor_names"] is False


def test_r_a_23_custom_values_reject_non_finite_numbers_and_oversized_text(app):
    owner = app.test_client()
    csrf = login_as(owner, *OWNER)
    h = _h(csrf)
    made = []
    for label, ftype in (("RA23 Num", "number"), ("RA23 Txt", "text")):
        r = owner.post("/settings/api/custom-fields", headers=h, json={"entity_type": "lead", "label": label, "field_type": ftype})
        assert r.status_code == 201
        made.append(r.get_json()["field"]["field_key"])
    with app.app_context():
        lead_id = query_one("SELECT id FROM leads ORDER BY id LIMIT 1")["id"]
    url = f"/settings/api/custom-fields/lead/{lead_id}"
    try:
        for bad in ("NaN", "Infinity", "-Infinity", "sNaN"):
            assert owner.post(url, headers=h, json={"values": {made[0]: bad}}).status_code == 400, bad
        assert owner.post(url, headers=h, json={"values": {made[0]: "12.5"}}).status_code == 200
        assert owner.post(url, headers=h, json={"values": {made[1]: "x" * 2001}}).status_code == 400
        assert owner.post(url, headers=h, json={"values": {made[1]: "x" * 2000}}).status_code == 200
    finally:
        _exec(app, "DELETE FROM custom_field_values WHERE field_key = ANY(%s)", (made,))
        _exec(app, "UPDATE custom_field_definitions SET is_active = FALSE WHERE field_key = ANY(%s)", (made,))


def test_r_a_23_brief_rate_limit_holds_under_concurrency(app):
    uid = _uid(app, CLIENT)
    client_id = _client_context(app)
    with app.app_context():
        proj = query_one("SELECT id, contract_id FROM projects WHERE client_id = %s ORDER BY id LIMIT 1", (client_id,))
        if proj["contract_id"]:
            with db_cursor(commit=True) as cur:
                cur.execute(
                    "UPDATE contract_versions cv SET retainer_credits_remaining = 500 FROM contracts c WHERE cv.contract_id = c.id AND c.id = %s AND cv.version_number = c.current_version",
                    (proj["contract_id"],),
                )
    key = f"brief|{uid}"
    _exec(app, "DELETE FROM login_attempts WHERE ip = %s", (key,))
    _exec(app, "INSERT INTO login_attempts (ip) SELECT %s FROM generate_series(1, 18)", (key,))
    statuses: list[int] = []
    barrier = threading.Barrier(6)

    def worker():
        c = app.test_client()
        csrf = login_as(c, *CLIENT)
        barrier.wait()
        statuses.append(c.post("/portal/api/briefs", headers=_h(csrf), json={"project_id": proj["id"], "title": "R-A-23 race", "raw_footage_url": "https://drive.google.com/race"}).status_code)

    threads = [threading.Thread(target=worker) for _ in range(6)]
    try:
        for t in threads:
            t.start()
        for t in threads:
            t.join()
        assert statuses.count(201) == 2 and statuses.count(429) == 4, statuses
    finally:
        _exec(app, "DELETE FROM login_attempts WHERE ip = %s", (key,))


# ---------------------------------------------------------------- R-A-21


def test_r_a_21_access_log_scrubs_every_token_route_and_sanitises_headers():
    import importlib.util
    from pathlib import Path

    spec = importlib.util.spec_from_file_location("sz_gunicorn_conf", Path(__file__).resolve().parent.parent / "gunicorn.conf.py")
    conf = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(conf)

    app = create_app({"TESTING": True, "DATABASE_URL": __import__("os").environ["TEST_DATABASE_URL"]})
    for rule in app.url_map.iter_rules():
        if re.search(r"<(?:[^>:]+:)?(?:raw_)?token>", rule.rule):
            sample = re.sub(r"<(?:[^>:]+:)?(?:raw_)?token>", "SECRETVALUE123", rule.rule)
            sample = re.sub(r"<[^>]+>", "kind", sample)
            assert "SECRETVALUE123" not in conf.scrub_path(sample), rule.rule
    assert "SECRETVALUE123" not in conf.scrub_path("/api/v1/webhooks/email/unsubscribe/SECRETVALUE123")

    forged = conf._SAFE_XFF.sub("", "1.2.3.4\r\n127.0.0.1 - - [x] \"GET /admin\" 200")
    assert "\n" not in forged and "\r" not in forged and '"' not in forged and "[" not in forged
    assert conf._VALID_REQUEST_ID.match("abcd-1234") and not conf._VALID_REQUEST_ID.match("bad id\r\nforged")


def test_r_a_21_request_id_header_is_validated(app):
    c = app.test_client()
    r = c.get("/healthz", headers={"X-Request-ID": "good-id-12345"})
    assert r.headers["X-Request-ID"] == "good-id-12345"
    r = c.get("/healthz", headers={"X-Request-ID": "bad id with spaces <script>"})
    assert re.fullmatch(r"[0-9a-f]{16}", r.headers["X-Request-ID"])
    r = c.get("/healthz", headers={"X-Request-ID": "x" * 80})
    assert re.fullmatch(r"[0-9a-f]{16}", r.headers["X-Request-ID"])


# ---------------------------------------------------------------- R-A-22


def test_r_a_22_password_policy():
    from app.password_policy import validate_password as v

    assert v("Tr4nsient!Pass-77") is None
    assert v("short") and v("x" * 257) and v("a" * 20) and v("1234567890") and v("password123")
    assert v("StoryZenic!2026") is not None
    assert v("Zz9!pass\x00word-ok") is not None
    assert "email" in v("johnsmith-Secure1!", email="johnsmith@example.com")
    assert "name" in v("Extraordinary-Pw-9!", full_name="Extra Ordinary")
    assert v("Abcdefgh-9!xYz", min_length=12) is None and v("Abcdefg-9!x", min_length=12)
    assert v(None) and v(12345678901)


def test_r_a_22_policy_is_enforced_on_change_reset_and_bootstrap(app, test_db_url):
    from scripts.create_admin import create_owner_account

    c = app.test_client()
    csrf = login_as(c, *EDITOR)
    for bad in ("password123", "x" * 300, "1234567890", "My-Editor-Login-9!"):
        r = c.post("/api/auth/change-password", headers=_h(csrf), json={"current_password": EDITOR[1], "new_password": bad})
        assert r.status_code == 400, bad
    owner = app.test_client()
    csrf_o = login_as(owner, *OWNER)
    editor_id = _uid(app, EDITOR)
    for bad in ("password123", "editor@storyzenic.com", "1234567890", "x" * 300):
        r = owner.post(f"/admin/api/users/{editor_id}/reset-password", headers=_h(csrf_o), json={"temp_password": bad})
        assert r.status_code == 400, bad
    assert owner.post("/admin/api/users/99999999/reset-password", headers=_h(csrf_o), json={"temp_password": "Tr4nsient!Pass-77"}).status_code == 404
    with pytest.raises(ValueError, match="rejected"):
        create_owner_account("ra22@example.com", "R A", "password12345", test_db_url)


# ---------------------------------------------------------------- R-A-24


def test_r_a_24_dedupe_works_for_sensitive_payloads_and_ciphertext_is_scrubbed(app):
    editor = app.test_client()
    csrf = login_as(editor, *EDITOR)
    h = _h(csrf)
    body = {"bank_name": "RA24 Bank", "bank_account_number": "24242424", "reason": "r-a-24"}
    first = editor.post("/admin/api/profile/bank-change", headers=h, json=body)
    again = editor.post("/admin/api/profile/bank-change", headers=h, json=body)
    assert first.status_code == again.status_code == 201
    assert first.get_json()["approval_id"] == again.get_json()["approval_id"]
    notes = _one(app, "SELECT COUNT(*) AS c FROM notifications WHERE role_code = 'owner' AND body = 'r-a-24'")["c"]
    assert notes == 1

    changed = editor.post("/admin/api/profile/bank-change", headers=h, json={**body, "bank_account_number": "35353535"})
    assert changed.status_code == 201 and changed.get_json()["approval_id"] != first.get_json()["approval_id"]
    old = _one(app, "SELECT status, payload_json FROM approvals WHERE id = %s", (first.get_json()["approval_id"],))
    assert old["status"] == "rejected" and "bank_account_number" not in old["payload_json"]
    _exec(app, "UPDATE approvals SET status = 'rejected' WHERE id = %s", (changed.get_json()["approval_id"],))


def test_r_a_24_another_creator_cannot_supersede_a_pending_request(app):
    from app.approvals import PendingApprovalConflict, create_approval_request

    entity = 800000 + uuid.uuid4().int % 90000
    pm_id, acc_id = _uid(app, PM), _uid(app, ACCOUNTS)
    with app.app_context():
        first = create_approval_request("retainer_adjustment", entity, "adjust", {"delta_credits": 1}, "first", pm_id)
        assert create_approval_request("retainer_adjustment", entity, "adjust", {"delta_credits": 1}, "first", acc_id) == first
        with pytest.raises(PendingApprovalConflict):
            create_approval_request("retainer_adjustment", entity, "adjust", {"delta_credits": 99}, "hijack", acc_id)
        second = create_approval_request("retainer_adjustment", entity, "adjust", {"delta_credits": 2}, "second", pm_id)
        assert second != first
    assert _one(app, "SELECT status FROM approvals WHERE id = %s", (first,))["status"] == "rejected"
    _exec(app, "UPDATE approvals SET status = 'rejected' WHERE id = %s", (second,))


def test_r_a_24_pending_conflict_maps_to_http_409(app):
    from app.approvals import PendingApprovalConflict

    with app.test_request_context("/api/anything", headers={"Accept": "application/json"}):
        resp = app.make_response(app.handle_user_exception(PendingApprovalConflict("different pending approval")))
    assert resp.status_code == 409 and "different pending approval" in resp.get_json()["error"]


def test_r_a_24_expired_pending_rows_lose_their_ciphertext(app):
    editor = app.test_client()
    csrf = login_as(editor, *EDITOR)
    appr = editor.post("/admin/api/profile/bank-change", headers=_h(csrf), json={"bank_account_number": "77889900", "reason": "r-a-24 expiry"}).get_json()["approval_id"]
    assert "bank_account_number" in _one(app, "SELECT payload_json FROM approvals WHERE id = %s", (appr,))["payload_json"]
    _exec(app, "UPDATE approvals SET expires_at = NOW() - INTERVAL '1 day' WHERE id = %s", (appr,))
    owner = app.test_client()
    login_as(owner, *OWNER)
    row = _one(app, "SELECT status, payload_json FROM approvals WHERE id = %s", (appr,))
    assert row["status"] == "pending" and "bank_account_number" not in row["payload_json"]
    _exec(app, "UPDATE approvals SET status = 'rejected' WHERE id = %s", (appr,))


# ---------------------------------------------------------------- R-A-07


def test_r_a_07_strict_boot_requires_real_https_urls_and_derives_hosts(test_db_url, monkeypatch):
    base = {
        "SECRET_KEY": STRONG_KEY, "INTEGRATION_ENCRYPTION_KEY": "Vb3NdKc8HyPq1JuGe5sFoTi2AzXw7LmW9xRt", "DEVICE_PUSH_SHARED_SALT": "d" * 20,
        "ALLOW_INSECURE_DEV": "0", "DATABASE_URL": test_db_url, "APP_BASE_URL": "https://erp.studio.example", "PUBLIC_SITE_URL": "https://www.studio.example",
    }
    for k, v in base.items():
        monkeypatch.setenv(k, v)
    for k in ("FLASK_ENV", "ALLOWED_APP_HOSTS", "ALLOWED_ORIGINS", "FRAMER_WEBHOOK_SECRET"):
        monkeypatch.delenv(k, raising=False)
    strict = create_app({"DATABASE_URL": test_db_url})
    assert strict.test_client().get("/login", headers={"Host": "erp.studio.example"}).status_code == 200
    assert strict.test_client().get("/login", headers={"Host": "app.storyzenic.com"}).status_code == 404
    from app.db import init_pool

    init_pool(test_db_url)
    for name, value in (("APP_BASE_URL", ""), ("APP_BASE_URL", "http://localhost:5050"), ("PUBLIC_SITE_URL", "http://www.studio.example"), ("ALLOWED_ORIGINS", "http://evil.example")):
        monkeypatch.setenv(name, value) if value else monkeypatch.delenv(name)
        with pytest.raises(RuntimeError):
            create_app({"DATABASE_URL": test_db_url})
        monkeypatch.setenv(name, base.get(name, "")) if name in base else monkeypatch.delenv(name, raising=False)


def test_r_a_07_public_host_check_is_normalised_and_config_driven(app):
    hosts = app.config["PUBLIC_SITE_HOSTS"]
    assert hosts and all(h == h.lower() and not h.endswith(".") for h in hosts)
    host = sorted(hosts)[0]
    root = app.test_client().get("/", headers={"Host": host + "."})
    assert root.status_code == 200 and 'name="password"' not in root.get_data(as_text=True)


# ---------------------------------------------------------------- R-A-02 / R-A-03


def _repo_path(*parts):
    from pathlib import Path

    return Path(__file__).resolve().parent.parent.joinpath(*parts)


_ACTION_ATTR_RE = re.compile(r"""\sdata-(?:click|change|input|submit)\s*=\s*(?:"([^"]*)"|'([^']*)')""")
_ARG = r"""(?:-?\d+(?:\.\d+)?|true|false|null|'(?:[^'\\]|\\.)*'|"(?:[^"\\]|\\.)*"|(?:this|event)(?:\.(?:value|checked|form|dataset\.\w+))?)"""
_STATEMENT_RE = re.compile(rf"^(?:return\s+)?[A-Za-z_$][\w$]*(?:\.[A-Za-z_$][\w$]*)*\(\s*(?:{_ARG}(?:\s*,\s*{_ARG})*)?\s*\)$")


def _template_actions():
    """(template, action text) with Jinja expressions and JS string-concatenated numbers replaced by plain literals."""
    for path in sorted(_repo_path("templates").rglob("*.html")):
        for m in _ACTION_ATTR_RE.finditer(path.read_text(encoding="utf-8")):
            value = m.group(1) if m.group(1) is not None else m.group(2)
            value = re.sub(r"\{\{[^}]*\|\s*tojson[^}]*\}\}", '"x"', value)
            value = re.sub(r"\{\{[^}]*\}\}", "1", value)
            value = re.sub(r"'\s*\+\s*.*?\s*\+\s*'", "1", value, flags=re.S).replace("&quot;", '"').replace("&#39;", "'")
            yield path.name, value


def test_r_a_02_templates_contain_no_inline_event_handler_attributes():
    offenders = []
    handler = re.compile(r"""(?<=[\s'"])on(?:click|change|input|submit|load|error|focus|blur|keydown|keyup|keypress|mouse\w+|dblclick)=\\?["']""", re.I)
    for path in sorted(_repo_path("templates").rglob("*.html")) + sorted(_repo_path("static", "js").glob("brand.js")):
        for lineno, line in enumerate(path.read_text(encoding="utf-8").splitlines(), 1):
            if handler.search(line):
                offenders.append(f"{path.name}:{lineno}")
    assert offenders == []


def test_r_a_02_declared_actions_use_the_safe_grammar_and_existing_functions():
    known_js = ""
    for path in list(_repo_path("templates").rglob("*.html")) + list(_repo_path("static", "js").glob("*.js")):
        known_js += path.read_text(encoding="utf-8") + "\n"
    seen = 0
    for name, raw in _template_actions():
        seen += 1
        normalised = raw
        for stmt in [s.strip() for s in normalised.split(";") if s.strip()]:
            assert _STATEMENT_RE.match(stmt), (name, raw)
            fn = re.match(r"(?:return\s+)?([\w$.]+)\(", stmt).group(1)
            leaf = fn.split(".")[-1]
            if fn.startswith("window.") and leaf in ("print",):
                continue
            assert re.search(rf"(?:function\s+{re.escape(leaf)}\s*\(|window\.{re.escape(leaf)}\s*=|\b{re.escape(leaf)}\s*=\s*function)", known_js), (name, fn)
    assert seen > 100


def test_r_a_02_action_dispatcher_parses_every_template_action_with_node():
    import shutil
    import subprocess
    import json as _json

    node = shutil.which("node")
    if node is None:
        pytest.skip("node is not installed; the Python grammar check above covers the same attributes")
    actions = []
    for name, raw in _template_actions():
        actions.append([name, raw])
    script = """
    const fs = require('fs');
    global.window = {}; global.document = {addEventListener(){}, readyState: 'complete', querySelectorAll(){ return []; }};
    eval(fs.readFileSync(process.argv[1], 'utf8'));
    const actions = JSON.parse(fs.readFileSync(0, 'utf8'));
    const bad = [];
    for (const [name, src] of actions) {
      const expected = src.split(';').map(s => s.trim()).filter(Boolean).length;
      const parsed = window.szParseActions(src);
      if (parsed.length !== expected) bad.push(name + ': ' + src);
    }
    const demo = window.szParseActions("f('a, (b)', \\"c\\\\u003cd\\", 3, true, this, this.value, event); return g(1)");
    if (demo.length !== 2 || demo[0].args.length !== 7 || demo[0].args[0].v !== 'a, (b)' || demo[0].args[1].v !== 'c<d' || !demo[1].returns) bad.push('demo');
    console.log(JSON.stringify(bad));
    """
    out = subprocess.run([node, "-e", script, str(_repo_path("static", "js", "csp-actions.js"))], input=_json.dumps(actions), capture_output=True, text=True, check=True)
    assert _json.loads(out.stdout.strip().splitlines()[-1]) == []


def test_r_a_02_csp_forbids_inline_handlers_and_remote_images_outside_the_public_site(app):
    c = app.test_client()
    csp = c.get("/login").headers["Content-Security-Policy"]
    assert "script-src-attr 'none'" in csp and "'unsafe-inline'" not in csp.split("script-src-attr")[1].split(";")[0]
    assert "script-src 'self' 'nonce-" in csp
    img = re.search(r"img-src ([^;]+)", csp).group(1)
    assert "https:" not in img and "'self'" in img
    site_csp = c.get("/site").headers["Content-Security-Policy"]
    assert "img-src 'self' data: https:" in site_csp


def test_r_a_02_offboard_button_passes_names_as_json_not_as_javascript(app):
    from app.settings_engine import MODULE_DEFAULTS  # noqa: F401 - ensure app import side effects are loaded

    evil = "x'); alert(1);//"
    emp = _one(app, "SELECT id, full_name FROM employees WHERE work_email = %s", (EDITOR[0],))
    _exec(app, "UPDATE employees SET full_name = %s WHERE id = %s", (evil, emp["id"]))
    try:
        owner = app.test_client()
        login_as(owner, *OWNER)
        html = owner.get("/admin").get_data(as_text=True)
        assert "alert(1)" in html  # the text is rendered, but only inside a JSON string in a data attribute
        assert re.search(r"""data-click='deactivateUser\(\d+, "x\\u0027\); alert\(1\);//"\)'""", html)
        assert "onclick=" not in html
    finally:
        _exec(app, "UPDATE employees SET full_name = %s WHERE id = %s", (emp["full_name"], emp["id"]))


def test_r_a_02_font_stylesheet_loads_without_inline_handler(app):
    html = app.test_client().get("/login").get_data(as_text=True)
    assert "data-async-css" in html and "onload=" not in html and "csp-actions.js" in html
    js = _repo_path("static", "js", "csp-actions.js").read_text(encoding="utf-8")
    assert "link[data-async-css]" in js and "eval(" not in js and "new Function" not in js


def test_r_a_03_public_site_is_not_cached_with_a_stale_nonce_and_form_has_no_get_fallback(app):
    from app.blueprints import website as website_mod

    website_mod._invalidate_site_cache()
    c = app.test_client()
    first = c.get("/site")
    second = c.get("/site")
    for resp in (first, second):
        nonces = set(re.findall(r'nonce="([^"]+)"', resp.get_data(as_text=True)))
        header_nonce = re.search(r"'nonce-([^']+)'", resp.headers["Content-Security-Policy"]).group(1)
        assert nonces <= {header_nonce}, "inline markup must only carry the nonce announced in the same response"
    body = first.get_data(as_text=True)
    assert 'id="site-contact-form"' in body and 'method="post"' in body and 'action="/api/public/v1/website/contact"' in body
    assert "js/site.js" in body and "fetch('/api/public/v1/website/contact'" not in body
    assert "no-store" not in first.headers.get("Cache-Control", "") and "public" in second.headers.get("Cache-Control", "")


def test_r_a_03_contact_form_post_without_javascript_redirects_and_stores_the_lead(app):
    c = app.test_client()
    marker = f"R-A-03 {uuid.uuid4().hex[:6]}"
    r = c.post(
        "/api/public/v1/website/contact",
        data={"name": marker, "email": "ra03@example.com", "brief": "Need a monthly retainer for shorts editing."},
    )
    assert r.status_code == 303 and r.headers["Location"].endswith("/site#contact")
    assert _one(app, "SELECT id FROM website_submissions WHERE name = %s", (marker,)) is not None
    _exec(app, "DELETE FROM website_submissions WHERE name = %s", (marker,))
    j = c.post("/api/public/v1/website/contact", json={"name": "R-A-03 json", "email": "ra03@example.com", "brief": "Need a monthly retainer for shorts."})
    assert j.status_code == 201 and j.get_json()["ok"] is True
    _exec(app, "DELETE FROM website_submissions WHERE name = 'R-A-03 json'")


def test_r_a_07_organisation_profile_defaults_come_from_the_environment(app, monkeypatch):
    import app.blueprints.settings_hub as hub

    saved = _one(app, "SELECT value_json FROM system_settings WHERE key = 'organization_profile'")
    _exec(app, "DELETE FROM system_settings WHERE key = 'organization_profile'")
    monkeypatch.setenv("APP_BASE_URL", "https://erp.studio.example")
    monkeypatch.setenv("PUBLIC_SITE_URL", "https://www.studio.example")
    captured: dict = {}
    monkeypatch.setattr(hub, "render_template", lambda tpl, **kw: captured.update(kw) or "ok")
    try:
        owner = app.test_client()
        login_as(owner, *OWNER)
        assert owner.get("/settings").status_code == 200
        assert captured["org_profile"]["primary_domain"] == "studio.example"
        assert captured["org_profile"]["app_domain"] == "erp.studio.example"
    finally:
        if saved:
            from psycopg.types.json import Jsonb

            with app.app_context():
                with db_cursor(commit=True) as cur:
                    cur.execute(
                        "INSERT INTO system_settings (key, value_json, description) VALUES ('organization_profile', %s, 'Organization branding & legal details') ON CONFLICT (key) DO UPDATE SET value_json = EXCLUDED.value_json",
                        (Jsonb(saved["value_json"]),),
                    )
    monkeypatch.undo()
